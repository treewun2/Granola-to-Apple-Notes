# Security Assessment — Granola Sync

**Last full assessment: 2026-11-27** (v2.1.5 code; fixes ship in
v2.1.6 — see [Reassessment 2026-11-27](#reassessment-2026-11-27)).
Previous: 2026-07-12 (v2.1.2, pre-notarization); signing update
2026-07-13 (v2.1.4): Developer ID + notarization live, R2 experiment
resolved and R5 closed — see those entries.
This document is both the current assessment and the template for
repeating it — see [Reassessment process](#reassessment-process) at
the end. Day-to-day automation that keeps the assessment honest is
described in [SECURITY-PROCESS.md](SECURITY-PROCESS.md).

## What we're protecting (assets)

1. **The Granola API key** (`~/.granola-sync/api_key`) — grants read
   access to every AI-summarized meeting note in the user's Granola
   account, including other people's meetings shared with them.
2. **Meeting note content** — business-confidential text, attendee
   names, and (in `--inspect` output) attendee email addresses.
3. **The user's Apple Notes** — integrity of notes the user wrote
   themselves; the tool's core promise is that it never damages them.
4. **The user's Mac** — the app runs unsandboxed with Automation
   (Apple Events) permission over Notes and System Events.
5. **The distribution channel** — the GitHub repo, Actions, and
   release zips; a compromised release is a compromise of every
   user's Mac.

## Trust boundaries and data flows

```
Granola API (remote, attacker-influenceable content)
      │  HTTPS GET only, Bearer grn_ key
      ▼
granola_sync.py (engine) ──── ~/.granola-sync/ (dir 700; key, state,
      │                          config, log 600; sync.lock flock)
      │  osascript, args via argv
      ▼
Apple Notes (iCloud account, folder "Granola")
```

Key observations that shape the threat model:

- **Note content is not fully trusted.** Meeting notes summarize what
  *other people said*; an attacker who attends a meeting (or names a
  calendar event) can inject arbitrary text into the data the engine
  processes. Injection defenses matter even though the API itself is
  official and authenticated.
- The API is **read-only at Granola's end**, which caps blast radius:
  even total compromise of this tool cannot alter or delete Granola
  data.
- Everything else is local. There is no server component, no
  telemetry, no third-party service.

## Findings (2026-07-12)

Severity is judged for this app's actual context: a local, single-user
tool whose worst realistic outcomes are key theft, note disclosure, or
damaging the user's Apple Notes.

### Addressed in this assessment cycle

- **A1 — API key file created non-atomically.** `save_api_key()`
  wrote the file, *then* chmod'd to 600 — a brief window where the
  key was world-readable under the default umask, and the plaintext
  key could land in the file before permissions tightened.
  **Fixed:** the file is now created `0o600` from the first byte
  (`os.open` with mode), with a follow-up chmod to also tighten
  pre-existing files.
- **A2 — `~/.granola-sync/` directory world-readable.** The state
  file and sync log (meeting titles) and the key file's parent dir
  were created with default 755 permissions. **Fixed:** the directory
  is created `0o700` everywhere the engine creates it. Existing
  installs: `chmod 700 ~/.granola-sync` (added to INSTALL.md).
  **Correction (2026-11-27):** this fix was *not* effective for
  existing installs. `mkdir(mode=0o700, exist_ok=True)` never changes
  an existing directory, so every v1 install (755) stayed
  world-readable unless the user ran the manual chmod, and files the
  engine created later followed the umask (644). Fixed for real in
  v2.1.6 — see F6 below.
- **A3 — Build dependencies not pinned/audited.** `build.sh`
  installed an unpinned `pyinstaller` — a compromised or vulnerable
  release would ship inside the app. **Fixed:** exact pins in
  `app/requirements-build.txt`, watched by Dependabot and audited
  weekly by pip-audit in CI.
- **A4 — Bundled Python runtime goes stale silently.** The .app
  freezes CPython + OpenSSL at build time (currently 3.12.7, which is
  already 6 patch releases behind 3.12.13); no scanner watches this.
  **Fixed (process):** `app/BUILD_PYTHON` records the build runtime,
  `build.sh` stamps it, and a weekly workflow opens a GitHub issue
  when it falls behind. **Open (action):** update python.org Python
  and rebuild before the next release — the *current* shipped build
  is stale.

### Verified sound (reviewed, no action needed)

- **HTML injection into Apple Notes:** every path from API text to
  note body goes through `html.escape()` (`_inline()`, title, id/rev
  markers). Unit test `test_html_in_source_is_escaped` pins this.
- **AppleScript injection:** every script receives values via
  `on run argv` / `osascript -e script arg1 arg2...`. Nothing is ever
  string-interpolated into script source. No `shell=True` anywhere.
  (Re-checked 2026-11-27, including the new compare-and-set script and
  the v1 launchd switch-off, which runs `launchctl` with argv lists.)
- **Key never logged:** log lines carry titles/IDs/HTTP codes only;
  error paths reference the key *file path*, never the key. The key
  travels only in the `Authorization` header to the hardcoded
  `https://public-api.granola.ai/v1` — and since v2.1.6 redirects are
  refused, so it can't be forwarded elsewhere (F7).
- **TLS:** `urllib.request` against an https URL verifies
  certificates by default; the URL is a module constant, so no
  scheme/host injection (bandit B310 is a false positive here).
  **Trust anchors (fixed 2026-11-25, v2.1.5):** the frozen app's
  OpenSSL looks for CAs only at Homebrew's path, so on Macs without
  Homebrew it had *zero* trusted roots and every sync failed closed
  with CERTIFICATE_VERIFY_FAILED (it never fell back to insecure).
  `make_ssl_context()` now loads Apple's root-owned `/etc/ssl/cert.pem`
  when the default store is empty. Verification mode and hostname
  checking are unchanged and unit-tested. Residual: corporate
  TLS-inspection roots live in the Keychain, which OpenSSL can't
  read; such users get a plain-English certificate error.
  Reading the Keychain would need `truststore`, a dependency change
  for the maintainer to decide.
- **Destructive-action surface:** there is no delete code path at
  all; in-place edits require a SHA-256 body fingerprint match plus an
  unchanged modification date and attachment count, all recorded from
  the note the tool itself wrote, re-checked inside the same
  AppleScript that writes (`plan_update_action` decision table is
  unit-tested to never resolve an uncertain case to overwrite). The
  2026-11-27 review found two holes in the earlier version of this
  gate (F1, F3/F4); both are fixed in v2.1.6.
- **Repo hygiene:** git history contains source files only (checked
  2026-07-12) — no keys, state files, or build artifacts ever
  committed. `.gitignore` covers `app/dist/`, `HANDOFF.md`, caches.

### Accepted risks (known, deliberate — revisit each assessment)

- **R1 — Marker spoofing via note content.** A meeting participant
  who gets the literal text `granola-id: not_xxx` into a note summary
  could make the dedupe check treat another note as already synced
  (suppressing its sync) or steer update-mode lookups to the wrong
  note. Consequence is capped at *nuisance*: the fingerprint gate
  means it can cause a skipped sync or an extra "(updated)" copy,
  never overwrite or delete. Accepted — defending would complicate
  the marker scheme for an attack with no data-loss payoff.
- **R2 — Hardened-runtime relaxations in `entitlements.plist`.**
  `allow-unsigned-executable-memory` and `disable-library-validation`
  are required for PyInstaller-frozen CPython. Accepted as the cost
  of the packaging choice. **Experiment resolved 2026-07-13:**
  `allow-dyld-environment-variables` was removed for the first
  Developer ID build (v2.1.4) — notarization was accepted and the app
  launches and runs normally without it, so the entitlement is gone
  permanently. Only the two required relaxations remain.
- **R3 — Key on disk rather than macOS Keychain.** A file with 0600
  in a 0700 dir is readable by any process running as the user (macOS
  has no per-app file isolation for unsandboxed apps). Keychain would
  scope reads to the signed app but breaks the stdlib-only rule and
  the CLI/app file-sharing design. Accepted for now; reconsider if
  the user base grows.
- **R4 — `--inspect` prints raw API JSON** (attendee emails, note
  content) to stdout. It's a local, deliberate debug command;
  documented rather than restricted.
- **R5 — Unsigned interim distribution. CLOSED 2026-07-13:** releases
  are Developer ID signed and notarized from v2.1.4 on; the preflight
  gate now fails un-notarized builds. Residual note: the signing key
  lives only in the maintainer's login keychain (backed up as an
  encrypted .p12, never in the repo or CI — deliberate; see the
  distribution-channel asset above).

## Reassessment 2026-11-27

Trigger: periodic review of the v2.1.5 code (an independent code
review, then each finding checked against the source by the
maintainer's session). No injection holes and no way to leak the key
to a third party were found. The findings are **data-safety** bugs:
ways the tool could overwrite a user's edits or silently lose a note,
plus hardening gaps. All fixed in **v2.1.6** with unit tests
(`tests/test_sync_safety.py`, `tests/test_v1_job.py`,
`tests/test_engine.py`).

- **F1 — Update mode adopted another copy as "untouched" (High:
  data loss).** When the "(updated)" copy for a new revision already
  existed — typically created by a second Mac on the same iCloud
  account, then edited by the user — the engine fingerprinted whatever
  was there and recorded it as its own. The next Granola edit then
  replaced that note in place, discarding the user's edits.
  **Fixed:** only a copy created by the current run is fingerprinted;
  a pre-existing copy gets an empty record, so later updates always
  take the keep-both path.
- **F2 — Failed notes were never retried (Medium: silent loss).**
  Pass 1 fetches with `created_after` = newest synced note, and
  failures weren't recorded, so a note that failed while a newer one
  succeeded fell outside every later fetch. Pass 2 likewise advanced
  `update_watermark` past failed updates. **Fixed:** failures are kept
  in `state["retry"]` and re-attempted by id every run (404/410 drops
  the entry; other per-note 4xx count as that note's failure instead
  of aborting the sync). Stats carry `retried` / `retry_pending`; the
  app's "Recent Sync Results" mentions pending retries. The watermark
  and `created_after` math are pure, unit-tested functions.
- **F3 — Read→write gap in in-place updates (Medium).** The
  fingerprint check and the body replacement were separate `osascript`
  calls, so an edit made between them was overwritten. **Fixed:** one
  AppleScript re-reads the note and writes only if body, modification
  date and attachment count still exactly match what was just
  verified (all values via argv; `considering case`). A mismatch
  writes nothing and degrades to a keep-both copy. Output is read as
  raw bytes so CR line endings survive the round trip.
  *Residual:* Notes has no transactions; an edit landing in the
  milliseconds between that script's re-check and its write is still
  possible.
- **F4 — Body fingerprint can miss attachments and checklist ticks
  (Medium).** The AppleScript `body` doesn't necessarily reflect
  attachments or checklist state. **Fixed:** the note's modification
  date (built from date components, locale-independent) and attachment
  count are recorded at write time, read back in the same script that
  wrote the note, and must both be unchanged for an in-place update.
  Entries written before v2.1.6 lack them, so each such note gets one
  keep-both copy on its next update (then the copy is tracked).
  *Verified live 2026-11-28* (iCloud account, throwaway notes in a
  "Granola Test" folder, macOS 27.3): the modification date stayed
  unchanged for 3–4 minutes after create, through the iCloud upload
  and Notes' own re-save (see F11); adding a file attachment changed
  the body, bumped the modification date and moved the attachment
  count 0 → 2 (Notes counts more than one item per file); an
  AppleScript text edit bumped the modification date. The
  compare-and-set script wrote when the note was unchanged and refused
  (writing nothing) on a stale modification date, a stale attachment
  count, and bodies differing only in case or trailing whitespace.
  *Not verified:* checklist ticks (not scriptable; the modification
  date is the safeguard) and edits arriving from another device.
- **F5 — State-file races (Medium).** `save_state` used a fixed
  `state.json.tmp`, and the app wrote `last_auto_sync` from the main
  thread while a sync thread could be writing — a lost update or a
  clobbered temp file. Nothing stopped the legacy CLI and the app
  syncing at once. **Fixed:** unique `mkstemp` temp + `fsync` +
  atomic replace for state and config; a non-blocking `flock` on
  `~/.granola-sync/sync.lock` held for every real sync and for the
  app's state writes (a second sync gets `SyncBusyError`, shown as
  "already running", not as a failure); the app defers schedule
  stamps made mid-sync. *Residual:* pre-2.1.6 copies of the CLI don't
  take the lock.
- **F6 — Permissions on existing installs (Low–Medium).** See the A2
  correction above. **Fixed:** every sync chmods the data dir to 700
  and the key/state/config/log files (and the legacy
  `launchd.*.log`) to 600, without following symlinks; new files are
  created 600 explicitly, and the CLI and app set `umask(0o077)`.
- **F7 — `Authorization` header followed redirects (Low).** urllib
  copies all headers to a redirect target. **Fixed:** the API opener
  refuses every redirect with a `SyncError` (unit-tested against a
  local server: the redirect target never receives a request).
- **F8 — v1 LaunchAgent switch-off failed silently (Low).** The app
  ran `launchctl unload -w`, ignored the result and logged success;
  on the maintainer's Mac the job was still loaded with no disabled
  override months later (confirmed 2026-11-28). **Fixed:**
  `launchctl bootout gui/<uid> <plist>` + `launchctl disable
  gui/<uid>/<label>`, then verified with `launchctl print` /
  `print-disabled`; success is logged only when verified, otherwise
  the user gets the exact Terminal commands. The app re-offers while
  the job is still active unless the user chose "Leave It".
- **F9 — Re-enabling update mode reused a stale watermark (Low).**
  Contradicted the in-app promise that earlier edits aren't
  back-filled. **Fixed:** the app stamps `update_mode_enabled_at` in
  config when the mode is switched on; the engine restarts tracking
  when it differs from state. While fixing this, the arming step was
  found to start below edits made to *older* notes (it only saw
  synced entries and newly listed notes), so first-time enabling
  could back-fill too; it now also asks the API for anything updated
  since and arms at the newest.
- **F10 — Small items.** API-key entry uses a secure text field;
  note ids are fully percent-encoded in the detail URL
  (`quote(safe="")`); API responses over 10 MB are refused; every log
  line is collapsed to one line, so a meeting title can't forge log
  entries; the corrupt-state advice no longer calls deleting
  `state.json` safe (it re-creates notes the user deleted).
- **F11 — Notes rewrites a note's HTML a few seconds after each write
  (Low: safe direction; found by the live check after v2.1.6 was
  merged).** Right after a write, Notes reports emoji and CJK text
  (anything drawn with a fallback font) as separate,
  identically formatted elements, e.g. `<span s>Plain </span><span
  s>✅</span><span s> text</span>`. About 7 s later it re-saves the
  note and reports them merged (`<span s>Plain ✅ text</span>`). The
  note looks the same and the modification date doesn't change. The
  write-time fingerprint therefore never matched again for any note
  containing such characters, so every update to it became a
  keep-both copy. That's never an overwrite, but in-place updates didn't
  work for those notes. This also affected v2.1.5, which fingerprinted the
  immediate read-back too, and is why the July live test (no emoji)
  passed. **Fixed** (unreleased v2.1.6): fingerprints are taken
  over `canonical_body()`, which merges adjacent runs whose formatting
  tags are byte-identical. Text, formatting and structure (`<br>`,
  blocks) still count, so the check is no weaker. Unit tests use the real
  before/after bodies; the live check re-run with the fix passed every
  scenario.

Accepted risks R1–R5 re-judged: unchanged. R1's cap ("an extra copy
or a skipped sync, never an overwrite") now rests on the stronger
gate above.

## Reassessment process

Run a reassessment when **any** of these change (and at least
annually):

- New network endpoint, dependency, or data source
- Any change to `osascript` scripts or how their arguments are built
- Any change to key storage, state files, or file permissions
- Packaging/signing changes (PyInstaller major bump, entitlements,
  notarization setup)
- Granola ships a write API (per project rules this triggers a
  maintainer decision *and* a fresh threat model — write access
  invalidates the "read-only caps the blast radius" assumption)
- A vulnerability report arrives (see SECURITY.md)

Checklist for each pass:

1. Re-read this file's assets/boundaries — still accurate?
2. `grep` audit: every subprocess call still argv-based, no
   `shell=True`; every API-text path still escaped; key still absent
   from all log statements.
3. Run `scripts/release-preflight.sh` — tests, pip-audit, bandit,
   runtime freshness, signature checks.
4. Review open Dependabot/CodeQL/secret-scanning alerts on GitHub.
5. Re-judge each accepted risk above: has its context changed?
6. Update the date at the top and note what changed.
