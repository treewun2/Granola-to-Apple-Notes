# Security & Maintenance Process — Granola Sync

How this project stays up to date and secure with near-zero recurring
effort. Almost everything below is automated; the maintainer's job is
to **respond to notifications**, run one script before releases, and
do a short annual review.

Companion documents: [SECURITY-ASSESSMENT.md](SECURITY-ASSESSMENT.md)
(threat model + findings), [SECURITY.md](../SECURITY.md) (public
reporting policy).

## The coverage map

Each risk class has exactly one owner, so nothing is double-reported
and nothing falls through:

| Risk | Watched by | When | You hear about it via |
|---|---|---|---|
| Bugs/regressions in the code | unit tests (`ci.yml`) | every push & PR | failed check on the commit/PR |
| Insecure code patterns | bandit (`ci.yml`) | every push & PR | failed check |
| Injection/taint flaws | CodeQL (`codeql.yml`) | every push + weekly | Security tab → Code scanning + email |
| Known CVEs in pinned build deps | pip-audit (`security-audit.yml`) | weekly | failed workflow email |
| Tampered or swapped build-dep downloads | hash-locked `app/requirements-build.txt`, installed with `--require-hashes` by `app/build.sh` | every build | build aborts with a hash mismatch |
| New versions of build deps (rumps, PyInstaller, their pinned transitive deps) | Dependabot (pip, grouped) | weekly | automated PR |
| New versions of GitHub Actions (SHA-pinned) | Dependabot (actions) | weekly | automated PR |
| Stale bundled Python in the shipped .app | `scripts/check_build_freshness.py` (`security-audit.yml`) | weekly | auto-filed GitHub issue labeled `security` |
| Bundled OpenSSL series past end of life | `scripts/release-preflight.sh` step 7 (EOL table in the script) | before each release | script output |
| Leaked credentials in the repo | GitHub secret scanning + push protection | every push | email + blocked push |
| Vulnerabilities found by others | private vulnerability reporting | as reported | email (Security tab) |
| Bad release artifacts | `scripts/release-preflight.sh` | before each release | script output |

Single point of attention: **GitHub notifications for this repo**
(plus the auto-filed issues). If notifications are quiet, the project
is current.

## Responding to each alert type

**A CI / bandit / CodeQL check fails on a push or PR**
Fix before merging — these gate code changes. A bandit or CodeQL
false positive gets a targeted suppression with a justification
comment, never a blanket disable.

**pip-audit workflow fails (CVE in a pinned build dep)**
1. Read the advisory — does the CVE affect how *this app* uses the
   dependency? (Most PyInstaller CVEs concern building untrusted
   specs — not this project's situation.)
2. If a fixed version exists: take the Dependabot PR (or regenerate
   `app/requirements-build.txt` by hand, hashes included; the
   file's header says how), then rebuild and release if the
   vulnerable code ships inside the .app (rumps and pyobjc: yes,
   PyInstaller bootloader: yes; PyInstaller build-host-only issues:
   no release needed).
3. If no fix exists yet: note it as an accepted risk in
   SECURITY-ASSESSMENT.md with a revisit date.

**Dependabot PR arrives**
- CI must be green on the PR, then:
- `app/requirements-build.txt` is hash-locked. Dependabot rewrites
  the version and its `--hash` lines together. Transitive deps are
  grouped (`.github/dependabot.yml`), so related packages arrive in
  one PR. CI doesn't install the build deps, so a broken lockfile
  only shows up when `app/build.sh` aborts on the Mac (hash mismatch
  or unresolvable pins). If that happens, regenerate the file as
  its header describes.
- `pyinstaller` group bump: merge; next release picks it up.
- `rumps` bump or `pyobjc` group bump: these ship inside the .app,
  and the app pins a version-specific icon-size workaround (see
  comment in `app/requirements-build.txt`). Build the app and
  smoke-test the menu-bar icon + menus on the Mac before merging.
- GitHub Actions bumps: workflows pin each action to a full commit
  SHA with a `# vX.Y.Z` comment, and Dependabot bumps both. Merge
  when CI is green.

**"Rebuild recommended" issue appears (stale bundled runtime)**
On the build Mac: install the latest python.org Python in that
series → `scripts/release-preflight.sh` → `app/build.sh` → publish a
release → close the issue. Budget ~20 minutes.

**A private vulnerability report arrives**
Acknowledge within 7 days (SECURITY.md promise). Reproduce, fix, run
a reassessment pass (checklist at the end of SECURITY-ASSESSMENT.md),
release, credit the reporter, publish the advisory.

## Release security gate

Before every release, on the Mac:

```bash
scripts/release-preflight.sh   # must end with PREFLIGHT PASSED
app/build.sh                   # then build (stamps app/BUILD_PYTHON)
```

The preflight verifies: clean tree, version numbers consistent
(app ↔ PyInstaller spec), tests green, no known CVEs in pinned deps,
no medium+ bandit findings, bundled runtime current, the built app's
bundled OpenSSL series still supported, and the built app's code
signature **including Gatekeeper acceptance** — since
v2.1.4 every release must be Developer ID signed and notarized
(docs/NOTARIZING.md), so an unsigned build is a preflight failure.
Release builds therefore need `GS_SIGN_IDENTITY` and
`GS_NOTARY_PROFILE` set when running `app/build.sh`.

The OpenSSL check (step 7) reads the version string from the built
app's `libcrypto*.dylib`, then looks its series up in the
`OPENSSL_EOL` table at the top of the script. It fails on or after
that series' end-of-life date, warns within 90 days of it, and also
fails for a series missing from the table. The bundled OpenSSL is
whatever the build Python links: a Homebrew Python links Homebrew's
`openssl@3`, so the step also prints how the bundled version
compares with that formula (a warning only, never a failure). To
fix a failure, rebuild with a build Python that links a supported
series.

`app/build.sh` installs the build deps with `--require-hashes`, and
with `--build-constraint` pointing at the same file. The second flag
extends the hash check to the setuptools pip uses to build rumps'
sdist (rumps publishes no wheel). pip is not upgraded from PyPI.
The venv keeps the pip bundled with the build Python, which needs
to be 25.3 or newer for `--build-constraint`.

Release checklist beyond the script:

1. Bump `APP_VERSION` in `app/granola_sync_app.py` **and** both
   version strings in `app/GranolaSync.spec` (preflight cross-checks).
2. Build; commit the updated `app/BUILD_PYTHON` with the release.
3. Upload `app/dist/Granola-Sync.zip` to a GitHub Release; note the
   Python/rumps/PyInstaller versions in the release notes so users
   and future audits can tell what's inside any given build.
4. After notarization is live: verify `spctl --assess` passes on a
   fresh download, not just the local build.

## Scheduled cadence (all times UTC, all on GitHub's runners)

- **Every push/PR:** tests, bandit, CodeQL
- **Monday 06:24:** CodeQL full re-scan (new queries catch old code)
- **Monday 06:42:** pip-audit + bundled-runtime freshness check
- **Monday:** Dependabot version checks (pip + actions)
- **Annually (or on any trigger listed in SECURITY-ASSESSMENT.md):**
  reassessment pass — ~30 minutes with the checklist

## One-time setup state

Enabled on the GitHub repo (2026-07-12): Dependabot alerts,
Dependabot security updates, secret scanning, push protection,
private vulnerability reporting. If the repo is ever transferred or
recreated, re-enable these under Settings → Advanced Security — the
workflow files alone don't cover them.

### Recommended, not yet enabled

Two repo settings close gaps the workflow files can't. Both are
manual one-time changes in the GitHub UI.

1. **Ruleset protecting `main`.** In Settings → Rules → Rulesets,
   choose New ruleset → New branch ruleset. Set enforcement to
   Active and target the default branch. Then enable:
   - **Restrict deletions** and **Block force pushes**
   - **Require status checks to pass**, with the CI checks
     `test (3.9, ubuntu-24.04)`, `test (3.12, ubuntu-latest)`,
     `test (3.13, ubuntu-latest)` and `bandit`, plus CodeQL's
     `analyze`. Optionally also add **Require code scanning
     results** (CodeQL).

   Leave the bypass list empty unless you want an emergency
   direct-push escape hatch. The required check names come from
   the CI job matrix, so update the ruleset whenever `ci.yml`'s
   matrix changes. Otherwise PRs wait forever on a check that no
   longer runs.

2. **Custom secret-scanning pattern for Granola keys.** GitHub's
   built-in patterns don't recognise Granola's `grn_` API keys, so
   push protection won't stop one being committed. Go to Settings →
   Advanced Security → Secret Protection → Custom patterns → New
   pattern, and use:
   - Pattern name: `Granola API key`
   - Secret format: `grn_[A-Za-z0-9]{20,}`. Tighten the character
     set and length to match a real key. The repo's placeholders
     (`grn_YOUR_KEY_HERE`, `grn_...`) must not match.
   - Keep the default before/after-secret boundaries.

   Click **Save and dry run**, confirm there are no hits, and click
   **Publish pattern**. Then click **Enable** next to push
   protection for the pattern. GitHub's docs don't say clearly
   whether personal-account public repos get custom patterns. If
   the option isn't offered here, note that in
   SECURITY-ASSESSMENT.md as an accepted gap.

## Maintaining this process itself

- **Quiet periods switch the automation off.** GitHub disables a
  public repo's scheduled workflows after 60 days without a commit to
  the default branch (it emails a warning first). A disabled workflow
  also skips PR runs, so CodeQL and the weekly Security audit silently
  stop. This happened 2026-11-25 after four quiet months. Re-enable
  with `gh workflow enable CodeQL` and `gh workflow enable "Security
  audit"`. `scripts/release-preflight.sh` (step 9) fails while any
  workflow is disabled.

- If a workflow is renamed/added/removed, update the coverage map
  above — the map is the contract that every risk class has an owner.
- **The OpenSSL end-of-life table needs updating by hand.** It's
  the `OPENSSL_EOL` table at the top of
  `scripts/release-preflight.sh`. Update it when OpenSSL announces
  a new series or changes a date (new series usually land in April
  and October). Sources are linked next to the table. A series
  missing from the table fails the preflight, so a new series can't
  slip through. A changed date for an existing series won't be
  noticed, so check the table at each release and at the annual
  review.
- **New workflow steps pin actions to a full commit SHA** with a
  `# vX.Y.Z` comment, never a tag. Resolve the SHA with
  `gh api repos/<owner>/<repo>/git/ref/tags/<tag>`. If that returns
  `"type": "tag"` (an annotated tag), follow it with
  `gh api repos/<owner>/<repo>/git/tags/<sha>` to reach the commit.
- The freshness checker consumes the free
  [endoflife.date](https://endoflife.date) API; if that service dies,
  the workflow errors loudly (it does not fail silent) — replace the
  data source rather than deleting the check.
- Keep the engine stdlib-only (project ground rule): it means user
  installs have **zero** runtime dependencies to patch — the whole
  supply-chain surface stays confined to build time, which is exactly
  what this process watches.
