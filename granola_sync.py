#!/usr/bin/env python3
"""
granola_sync.py — one-way sync: Granola meeting notes -> Apple Notes (iCloud).

Source:  Granola official public API (https://public-api.granola.ai/v1)
Target:  Apple Notes, folder "Granola" in the iCloud account
Dedupe:  (1) local state file of synced note IDs
         (2) before creating, verify no note in the target folder already
             contains the Granola note ID (embedded in each note's footer)

Design notes:
- One-time sync per note by default: once synced, a note is never
  touched again. The opt-in "update_changed" sync_mode re-syncs notes
  edited in Granola, replacing an Apple note in place only when it's
  provably untouched (see run_sync / plan_update_action).
- Notes that fail are kept in state["retry"] and re-attempted by id on
  later runs; a sync.lock flock keeps the app and CLI from overlapping.
- stdlib only (urllib, subprocess) — no pip installs required.
- Importable as a library: the menu-bar app (app/granola_sync_app.py)
  calls run_sync(). Fatal problems raise SyncError instead of exiting
  so the app stays alive; the CLI catches SyncError and exits 1.
- Fails loudly on unexpected API responses; run with --inspect to see
  the raw API payload if Granola changes their schema.

Usage:
  python3 granola_sync.py --dry-run    # show what would sync, write nothing
  python3 granola_sync.py              # real sync
  python3 granola_sync.py --inspect    # dump raw JSON of first API page

Setup (one time, CLI use — the menu-bar app does this via its UI):
  mkdir -p ~/.granola-sync
  echo 'grn_YOUR_KEY_HERE' > ~/.granola-sync/api_key
  chmod 600 ~/.granola-sync/api_key
"""

import argparse
import contextlib
import datetime
import fcntl
import functools
import hashlib
import html
import json
import os
import re
import ssl
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import NamedTuple, Optional

# ----------------------------- configuration -------------------------------

API_BASE = "https://public-api.granola.ai/v1"
# GRANOLA_SYNC_DIR redirects all runtime files (key, state, config, log) —
# used by the scratch-folder test protocol so tests never touch real state.
APP_DIR = Path(os.environ.get("GRANOLA_SYNC_DIR") or (Path.home() / ".granola-sync"))
API_KEY_FILE = APP_DIR / "api_key"
STATE_FILE = APP_DIR / "state.json"
CONFIG_FILE = APP_DIR / "config.json"
LOG_FILE = APP_DIR / "sync.log"
# flock'd for the whole of every real sync, so the menu-bar app and the
# CLI (or two copies of either) never write state.json at the same time.
LOCK_FILE = APP_DIR / "sync.lock"
# Files in APP_DIR that hold the key or meeting titles. Tightened to 0600
# at the start of each sync (v1 installs created some of them 0644; the
# launchd.*.log files are written by launchd for the legacy CLI job).
PRIVATE_FILES = ("api_key", "state.json", "config.json", "sync.log",
                 "launchd.out.log", "launchd.err.log")

NOTES_ACCOUNT = "iCloud"      # Apple Notes account (must be iCloud to sync)
NOTES_FOLDER = "Granola"      # created automatically if missing

# Set to an integer (e.g. 30) to limit the FIRST run to notes created in the
# last N days. None = sync everything the API returns. Subsequent runs always
# use created_after based on the newest note already synced. The config file
# key "initial_lookback_days" overrides this when set.
INITIAL_LOOKBACK_DAYS = None

HTTP_TIMEOUT = 30             # seconds per request
MAX_RETRIES = 3               # on 429/5xx
# A notes page or one note's detail is tens of KB; anything this big is
# not a real API answer, so refuse it instead of buffering it all.
MAX_RESPONSE_BYTES = 10 * 1024 * 1024

# Present on every Mac and kept current by macOS updates.
MACOS_SYSTEM_CA_FILE = "/etc/ssl/cert.pem"

ID_MARKER_PREFIX = "granola-id:"     # footer marker embedded in each Apple note
REV_MARKER_PREFIX = "granola-rev:"   # content-version marker (update mode
                                     # targets a note by id + rev together)


class SyncError(RuntimeError):
    """Fatal sync problem (bad key, API unreachable, corrupt state).

    The CLI turns this into a logged FATAL + exit(1); the menu-bar app
    shows it in the UI and keeps running.
    """


class AuthError(SyncError):
    """Granola rejected the API key (HTTP 401)."""


class ApiHTTPError(SyncError):
    """The API answered with an HTTP error we don't retry (code in .code)."""

    def __init__(self, message: str, code: int):
        super().__init__(message)
        self.code = code


class SyncBusyError(SyncError):
    """Another sync (menu-bar app or CLI) holds the sync lock right now."""


# ------------------------------- logging -----------------------------------

_LINE_BREAKS = re.compile(r"\s*[\r\n\x0b\x0c\x1c-\x1e\x85  ]+\s*")


def one_line(text) -> str:
    """Collapse line breaks to " | ". Titles, server replies and AppleScript
    errors are attacker-influenceable; without this a meeting title with
    a newline could forge extra lines in sync.log."""
    return _LINE_BREAKS.sub(" | ", str(text).strip())


def ensure_private_dir(path=None) -> None:
    """Create a data dir owner-only AND tighten an existing one. mkdir's
    mode only applies when it creates the dir, so v1 installs (755)
    stayed world-readable until this check existed."""
    p = Path(path or APP_DIR)
    p.mkdir(mode=0o700, parents=True, exist_ok=True)
    if stat.S_IMODE(p.stat().st_mode) & 0o077:
        p.chmod(0o700)


def tighten_permissions(app_dir=None) -> list:
    """Make the data dir 0700 and the key/state/log files in it 0600.
    Returns what was loosened, for the log. Never fatal."""
    d = Path(app_dir or APP_DIR)
    fixed = []
    try:
        d.mkdir(mode=0o700, parents=True, exist_ok=True)
        if stat.S_IMODE(d.stat().st_mode) & 0o077:
            d.chmod(0o700)
            fixed.append(f"{d.name}/")
    except OSError as e:
        log(f"WARNING: couldn't make {d} owner-only: {e}")
    for name in PRIVATE_FILES:
        f = d / name
        try:
            st = os.lstat(f)
            # Regular files only: never follow a symlink out of the dir.
            if stat.S_ISREG(st.st_mode) and stat.S_IMODE(st.st_mode) & 0o077:
                os.chmod(f, 0o600)
                fixed.append(name)
        except FileNotFoundError:
            continue
        except OSError as e:
            log(f"WARNING: couldn't make {f} owner-only: {e}")
    return fixed


def log(msg: str) -> None:
    line = f"{datetime.datetime.now().isoformat(timespec='seconds')}  {one_line(msg)}"
    try:
        print(line)
    except Exception:
        pass  # frozen windowed app may have no usable stdout
    try:
        ensure_private_dir(APP_DIR)
        fd = os.open(LOG_FILE, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass  # logging must never kill the sync


# ------------------------------ Granola API --------------------------------


def load_api_key(path=None) -> str:
    path = path or API_KEY_FILE
    try:
        key = Path(path).read_text().strip()
    except FileNotFoundError:
        raise SyncError(
            f"API key file not found: {path}\n"
            f"  Create it with:  echo 'grn_...' > {path} "
            f"&& chmod 600 {path}")
    if not key.startswith("grn_"):
        raise SyncError(
            f"API key in {path} doesn't look like a Granola key "
            f"(expected it to start with 'grn_').")
    return key


def save_api_key(key: str, path=None) -> None:
    """Store the API key with owner-only permissions (used by the app UI)."""
    key = (key or "").strip()
    if not key.startswith("grn_"):
        raise SyncError("That doesn't look like a Granola API key "
                        "(expected it to start with 'grn_').")
    p = Path(path or API_KEY_FILE)
    ensure_private_dir(p.parent)
    # Owner-only from the first byte — the mode on os.open applies only
    # when the file is created, so chmod covers pre-existing files too.
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(key + "\n")
    p.chmod(0o600)


def make_ssl_context(fallback_cafile: str = MACOS_SYSTEM_CA_FILE) -> ssl.SSLContext:
    """A certificate-verifying TLS context that also works without Homebrew.

    The built app bundles Homebrew's OpenSSL, whose only default CA
    location is /opt/homebrew/etc/openssl@3/cert.pem. On a Mac without
    Homebrew it starts with zero trusted roots and every request fails
    CERTIFICATE_VERIFY_FAILED (python.org Python behaves the same until
    "Install Certificates.command" is run). When the default store is
    empty, trust Apple's system bundle instead. Verification is never
    relaxed; this only supplies the trust anchors.
    """
    ctx = ssl.create_default_context()
    if (ctx.cert_store_stats().get("x509_ca", 0) == 0
            and os.path.isfile(fallback_cafile)):
        ctx.load_verify_locations(cafile=fallback_cafile)
    return ctx


@functools.lru_cache(maxsize=1)
def _tls_context() -> ssl.SSLContext:
    return make_ssl_context()


class _RefuseRedirects(urllib.request.HTTPRedirectHandler):
    """Never follow redirects. urllib copies every request header onto
    the redirect target, Authorization included, so following one would
    hand the API key to whatever host the redirect names. The Granola
    API has no reason to redirect; treat one as a fatal error."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        try:
            fp.close()
        except Exception:
            pass
        target = urllib.parse.urlsplit(newurl).hostname or "another address"
        raise SyncError(
            f"The Granola API answered with a redirect (HTTP {code}) to "
            f"{target}. Refused to follow it, so your API key is never "
            f"sent anywhere but {urllib.parse.urlsplit(API_BASE).hostname}.")


@functools.lru_cache(maxsize=1)
def _opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=_tls_context()),
        _RefuseRedirects())


def api_get(path: str, params: dict, api_key: str) -> dict:
    """GET with retry on 429/5xx. Raises SyncError on anything else
    (ApiHTTPError for non-retryable HTTP errors, AuthError for 401)."""
    qs = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
    url = f"{API_BASE}{path}" + (f"?{qs}" if qs else "")
    req = urllib.request.Request(url, headers={
        "Authorization": f"Bearer {api_key}",
        "Accept": "application/json",
        "User-Agent": "granola-sync/2.0 (personal one-way Apple Notes sync)",
    })
    last_err = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            # url is always built from the constant https API_BASE, and
            # the opener refuses redirects (see _RefuseRedirects).
            with _opener().open(req, timeout=HTTP_TIMEOUT) as resp:
                raw = resp.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise SyncError(
                    f"The Granola API's answer for {path} was over "
                    f"{MAX_RESPONSE_BYTES // (1024 * 1024)} MB; refused to "
                    "process it.")
            try:
                return json.loads(raw.decode("utf-8"))
            except ValueError as e:  # bad JSON or bad UTF-8
                raise SyncError(f"The Granola API sent an unreadable answer "
                                f"for {path}: {e}")
        except urllib.error.HTTPError as e:
            body = e.read(4096).decode("utf-8", errors="replace")[:500]
            if e.code in (429, 500, 502, 503, 504) and attempt < MAX_RETRIES:
                wait = 5 * attempt
                log(f"HTTP {e.code} from API (attempt {attempt}), "
                    f"retrying in {wait}s ...")
                time.sleep(wait)
                last_err = f"HTTP {e.code}: {body}"
                continue
            if e.code == 401:
                raise AuthError(
                    "API returned 401 Unauthorized — the key in "
                    f"{API_KEY_FILE} is invalid, expired, or revoked.")
            raise ApiHTTPError(
                f"API error HTTP {e.code} for {url}\n  Response: {body}", e.code)
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            reason = getattr(e, "reason", None)
            if isinstance(reason, ssl.SSLCertVerificationError):
                detail = getattr(reason, "verify_message", None) or str(reason)
                raise SyncError(
                    "Couldn't verify the security certificate of "
                    f"{urllib.parse.urlsplit(API_BASE).hostname} ({detail}), "
                    "so the connection was stopped before anything was sent. "
                    "Usual causes: a company network or security software "
                    "that inspects secure traffic, or this Mac's date and "
                    "time being wrong.")
            if attempt < MAX_RETRIES:
                wait = 5 * attempt
                log(f"Network error ({e}), retrying in {wait}s ...")
                time.sleep(wait)
                last_err = str(e)
                continue
            raise SyncError(f"Network error talking to Granola API: {e}")
    raise SyncError(f"Giving up after {MAX_RETRIES} attempts. Last error: {last_err}")


def fetch_all_notes(api_key: str, created_after, updated_after=None) -> list:
    """Page through /v1/notes. Returns list of note dicts (metadata level).

    Both filters verified against the live API 2026-07-11: created_after
    and updated_after are honored server-side; list entries carry
    created_at and updated_at.
    """
    notes = []
    cursor = None
    page = 0
    while True:
        page += 1
        data = api_get("/notes", {
            "created_after": created_after,
            "updated_after": updated_after,
            "cursor": cursor,
        }, api_key)
        if not isinstance(data, dict) or "notes" not in data:
            raise SyncError(
                "Unexpected API response shape from /notes — expected a dict "
                "with a 'notes' key. Run with --inspect to see the raw "
                f"payload. Got: {list(data) if isinstance(data, dict) else type(data)}")
        batch = data["notes"]
        if not isinstance(batch, list):
            raise SyncError(
                f"'notes' in API response is not a list (got {type(batch)}). "
                "Run with --inspect.")
        notes.extend(batch)
        log(f"Fetched page {page}: {len(batch)} notes "
            f"(total so far: {len(notes)})")
        if data.get("hasMore") and data.get("cursor"):
            cursor = data["cursor"]
        else:
            break
    return notes


def fetch_note_detail(note_id: str, api_key: str) -> dict:
    # safe="": an id containing "/" or ".." must stay one path segment.
    return api_get(f"/notes/{urllib.parse.quote(note_id, safe='')}", {},
                   api_key)


# --------------------------- content formatting ----------------------------

CONTENT_FIELDS = ("summary_markdown", "summary_text",
                  "notes_markdown", "notes", "content", "summary")


def md_to_html(text: str) -> str:
    """
    Minimal markdown -> HTML for Apple Notes bodies. Handles headings,
    bullet lists, bold/italic, and paragraphs. Everything else passes
    through escaped. Deliberately conservative — Apple Notes' HTML
    support is limited anyway.
    """
    out = []
    in_list = False
    for raw in text.splitlines():
        stripped = raw.strip()
        is_bullet = bool(re.match(r"^[-*+]\s+", stripped))
        if in_list and not is_bullet:
            out.append("</ul>")
            in_list = False
        if not stripped:
            out.append("<div><br></div>")
            continue
        m = re.match(r"^(#{1,6})\s+(.*)$", stripped)
        if m:
            level = min(len(m.group(1)), 3)  # Notes renders h1-h3 well
            out.append(f"<h{level}>{_inline(m.group(2))}</h{level}>")
            continue
        if is_bullet:
            if not in_list:
                out.append("<ul>")
                in_list = True
            # Kept outside the f-string: a backslash inside an f-string
            # expression is a SyntaxError before Python 3.12, and the
            # CLI supports the Xcode CLT Python (3.9).
            item = re.sub(r"^[-*+]\s+", "", stripped)
            out.append(f"<li>{_inline(item)}</li>")
            continue
        out.append(f"<div>{_inline(stripped)}</div>")
    if in_list:
        out.append("</ul>")
    return "".join(out)


def _inline(s: str) -> str:
    s = html.escape(s)
    s = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", s)
    s = re.sub(r"(?<!\*)\*([^*]+)\*(?!\*)", r"<i>\1</i>", s)
    return s


def has_content(note: dict) -> bool:
    return any(isinstance(note.get(f), str) and note.get(f).strip()
               for f in CONTENT_FIELDS)


def note_rev(note: dict) -> str:
    """The content-version stamp for a note (its API updated_at)."""
    return note.get("updated_at") or note.get("created_at") or "0"


def id_marker(note_id: str) -> str:
    return f"{ID_MARKER_PREFIX} {note_id}"


def rev_marker(rev: str) -> str:
    return f"{REV_MARKER_PREFIX} {rev}"


# Right after a write, Notes reports emoji / CJK runs (text drawn with a
# fallback font) as separate, identically formatted elements, e.g.
#   <span s>Plain </span><span s>✅</span><span s> text</span>
# ~7 s later it re-saves the note and reports the same runs merged:
#   <span s>Plain ✅ text</span>
# Same note, same rendering, modification date unchanged (verified live
# on macOS 27.3, 2026-11-28). Fingerprints are taken over a canonical form
# with such adjacent identical runs merged, so both reports hash alike.
# Only boundaries between runs with byte-identical formatting are dropped;
# any change to text or formatting still changes the fingerprint.
_RUN_TAGS = r"(?:b|i|u|s|em|strong|strike|font|span|sub|sup|tt)"
_ADJACENT_RUNS = re.compile(
    r"((?:<" + _RUN_TAGS + r"\b[^<>]*>)+)"   # a run's opening tags
    r"([^<]*)"                                 # its text
    r"((?:</" + _RUN_TAGS + r">)+)"            # its closing tags
    r"\1")                                     # the same opening tags again
_RUN_OPEN_TAG = re.compile(r"<" + _RUN_TAGS + r"\b[^<>]*>")
_TAG_NAME = re.compile(r"</?([A-Za-z]+)")


def _opening_tags_start(body: str, end: int) -> int:
    """Start of the unbroken sequence of run opening tags ending at `end`."""
    start = end
    while start > 0 and body[start - 1] == ">":
        lt = body.rfind("<", 0, start - 1)
        if lt < 0 or not _RUN_OPEN_TAG.fullmatch(body, lt, start):
            break
        start = lt
    return start


def canonical_body(body: str) -> str:
    """Merge adjacent runs whose formatting tags are identical (see above)."""
    pos = 0
    while True:
        m = _ADJACENT_RUNS.search(body, pos)
        if m is None:
            return body
        opens = [t.lower() for t in _TAG_NAME.findall(m.group(1))]
        closes = [t.lower() for t in _TAG_NAME.findall(m.group(3))]
        if closes == opens[::-1]:
            # Drop "</...><same opening tags>" between the two runs. The
            # merged run may now merge with the next one, or (as the text
            # of an enclosing run) let that run merge: rescan from the
            # opening tags just before it.
            body = body[:m.start()] + m.group(1) + m.group(2) + body[m.end():]
            pos = _opening_tags_start(body, m.start())
        else:
            pos = m.start() + 1  # closers don't pair up: not one run


def fingerprint(body: str) -> str:
    """Fingerprint of a note body as READ BACK from Apple Notes (Notes
    normalizes HTML on ingest, so always fingerprint the read-back form,
    never the HTML we wrote), canonicalized by canonical_body()."""
    # surrogateescape: read-back text is decoded the same way, so any
    # stray non-UTF-8 byte from osascript still hashes deterministically.
    return hashlib.sha256(canonical_body(body).encode(
        "utf-8", "surrogateescape")).hexdigest()


class NoteSnapshot(NamedTuple):
    """An Apple note as read back by AppleScript, at one instant.

    The body alone can't prove a note is untouched: attachments and
    checklist ticks may not show up in the AppleScript `body`. Any edit
    does bump the modification date, and attachments are counted, so
    all three are recorded at write time and must all match before an
    in-place replacement. "" means Notes couldn't report that value.
    """
    body: str
    mod: str          # modification date, local time, 1-second resolution
    attachments: str  # count of attachments, as text


def stamp_from_snapshot(snap) -> dict:
    """State-entry fields that let a later update prove the note is the
    one this tool wrote. A None snapshot (we didn't write what's there,
    or couldn't read it back) yields empty fields, which permanently
    route that note's updates to the safe keep-both copy path."""
    if snap is None:
        return {"body_fp": "", "note_mod": "", "note_attachments": ""}
    return {"body_fp": fingerprint(snap.body), "note_mod": snap.mod,
            "note_attachments": snap.attachments}


def build_note_body(note: dict, updated_copy: bool = False):
    """Returns (display_title, html_body) for an Apple note.

    updated_copy=True builds the "keep both" variant created when a
    Granola note changed but the existing Apple note can't be safely
    replaced (user edited it, or it predates fingerprint tracking).
    """
    note_id = note.get("id", "unknown-id")
    title = (note.get("title") or "Untitled Granola note").strip()
    created = note.get("created_at") or note.get("createdAt") or ""
    date_str = created[:10] if created else "undated"
    display_title = f"{title} — {date_str}"
    if updated_copy:
        display_title += f" (updated {datetime.date.today().isoformat()})"

    content = None
    for field in CONTENT_FIELDS:
        val = note.get(field)
        if isinstance(val, str) and val.strip():
            content = val
            break
    if content is None:
        raise ValueError(
            f"Note {note_id} ('{title}') has no usable content field. "
            f"Available keys: {sorted(note.keys())}. "
            "Run with --inspect and adjust CONTENT_FIELDS.")

    body = (
        f"<h1>{html.escape(display_title)}</h1>"
        + md_to_html(content)
        + "<div><br></div>"
        + f"<div><i>{id_marker(html.escape(note_id))}"
        + f" · {rev_marker(html.escape(note_rev(note)))}"
        + f" · synced from Granola {datetime.date.today().isoformat()}</i></div>"
    )
    return display_title, body


def select_update_candidates(notes: list, synced: dict, watermark: str) -> list:
    """Which API notes (metadata level) need an update pass?

    A candidate is already synced, has an updated_at newer than both the
    global watermark and the content revision we last wrote for it.
    ISO-8601 Z strings compare correctly as plain strings.
    """
    out = []
    for n in notes:
        nid = n.get("id")
        up = n.get("updated_at") or ""
        if not nid or nid not in synced or not up:
            continue
        baseline = synced[nid].get("updated_at") or ""
        if up > baseline and (not watermark or up > watermark):
            out.append(n)
    return sorted(out, key=lambda n: n.get("updated_at", ""))


def next_update_watermark(watermark: str, changed: list) -> str:
    """The update watermark after a pass: the newest updated_at seen.
    Safe to advance past notes that failed, because failures are kept
    in state["retry"] and re-attempted by id, outside the watermark."""
    return max([watermark or ""] + [n.get("updated_at") or "" for n in changed])


def initial_created_after(synced: dict, lookback_days, now: datetime.datetime):
    """created_after for the pass-1 list fetch: the newest created_at
    already synced, else the configured first-run lookback (None = all).
    Notes older than this that failed are re-attempted from
    state["retry"], so this may advance past them."""
    if synced:
        newest = max((v.get("created_at") or "") for v in synced.values())
        return newest or None
    if lookback_days is None:
        return None
    cutoff = now - datetime.timedelta(days=int(lookback_days))
    return cutoff.strftime("%Y-%m-%dT%H:%M:%SZ")


def record_failure(retry: dict, note_id: str, kind: str, now: str) -> None:
    """Remember a note that failed so later runs re-attempt it by id.
    kind: "create" (pass 1) or "update" (pass 2)."""
    prev = retry.get(note_id) if isinstance(retry.get(note_id), dict) else {}
    attempts = prev.get("attempts")
    retry[note_id] = {
        "kind": kind,
        # Runs inside error handlers: tolerate a hand-edited entry.
        "attempts": (attempts if isinstance(attempts, int) else 0) + 1,
        "first_failed": prev.get("first_failed") or now,
        "last_failed": now,
    }


def pending_retries(retry: dict, kind: str, exclude=()) -> list:
    """IDs of kind `kind` waiting for a retry, oldest failure first,
    minus `exclude` (notes this run handles anyway)."""
    exclude = set(exclude)
    items = [(v.get("first_failed") or "", k) for k, v in retry.items()
             if isinstance(v, dict) and v.get("kind") == kind
             and k not in exclude]
    return [k for _, k in sorted(items)]


def plan_update_action(entry: dict, lookup_status: str, current) -> str:
    """Decide how to apply a Granola update to an already-synced note.

    entry:         the state entry for the note (may lack body_fp if the
                   note was synced before fingerprint tracking existed,
                   or note_mod/note_attachments if synced before 2.1.6)
    lookup_status: "ok" | "none" | "multi" — result of finding the Apple
                   note by its id+rev markers
    current:       NoteSnapshot read back from Apple Notes (when "ok")

    Returns one of:
      "in_place"       safe to replace the body (body fingerprint,
                       modification date and attachment count all match
                       what this tool recorded when it wrote the note)
      "copy"           keep both: leave the note alone, add updated copy
      "skip_deleted"   user deleted the synced note — respect that
      "skip_ambiguous" multiple marker matches — touch nothing

    Every uncertain case degrades toward "copy" or a skip — never toward
    overwriting something we can't prove the tool wrote.
    """
    if not entry.get("body_fp"):
        # Synced before fingerprints existed (v1 CLI / app 2.0.0), or we
        # didn't write what's there: can't prove it's untouched.
        return "copy"
    if lookup_status == "none":
        return "skip_deleted"
    if lookup_status == "multi":
        return "skip_ambiguous"
    if current is None or fingerprint(current.body) != entry["body_fp"]:
        return "copy"
    # The body matches, but attachments and checklist ticks can change a
    # note without changing its AppleScript body. Entries from before
    # 2.1.6 have no modification date / attachment record: unprovable.
    if not entry.get("note_mod") or current.mod != entry["note_mod"]:
        return "copy"
    if (entry.get("note_attachments") in (None, "")
            or current.attachments != entry["note_attachments"]):
        return "copy"
    return "in_place"


# ------------------------------ Apple Notes --------------------------------


def _run_osascript(script: str, args) -> str:
    """Run AppleScript with arguments passed safely via argv; return its
    output EXACTLY (minus the one newline osascript appends). Bytes are
    decoded by hand: text=True would turn a note's CR line endings into
    LF and break the exact read-back compare in the update scripts."""
    cmd = ["osascript", "-e", script] + list(args)
    result = subprocess.run(cmd, capture_output=True, timeout=120)
    if result.returncode != 0:
        err = result.stderr.decode("utf-8", "replace").strip()
        raise RuntimeError(f"AppleScript failed: {err}")
    out = result.stdout.decode("utf-8", "surrogateescape")
    return out[:-1] if out.endswith("\n") else out


def osascript(script: str, *args: str) -> str:
    """Run AppleScript with arguments passed safely via argv."""
    return _run_osascript(script, args).strip()


ENSURE_FOLDER_SCRIPT = '''
on run argv
    set acctName to item 1 of argv
    set folderName to item 2 of argv
    tell application "Notes"
        tell account acctName
            if not (exists folder folderName) then
                make new folder with properties {name:folderName}
            end if
        end tell
    end tell
    return "ok"
end run
'''

NOTE_EXISTS_SCRIPT = '''
on run argv
    set acctName to item 1 of argv
    set folderName to item 2 of argv
    set marker to item 3 of argv
    tell application "Notes"
        tell folder folderName of account acctName
            set matches to (count of (notes whose body contains marker))
        end tell
    end tell
    return matches as string
end run
'''

# Shared by the scripts that read a note back. Replies are
#   <status line> LF <mod> LF <attachments> LF <body> LF "@@END@@"
# — the end sentinel keeps the body exact (trailing whitespace included).
# The modification date is built from its components so it doesn't
# depend on the Mac's date-format settings. Unreadable values become "",
# which the engine treats as "can't prove untouched" (copy path).
SNAPSHOT_HANDLER = '''
on snapshot(n)
    tell application "Notes" to set b to body of n
    set m to ""
    try
        tell application "Notes" to set d to modification date of n
        set m to ((year of d) as string) & "-" & ((month of d as integer) as string) & "-" & ((day of d) as string) & "T" & ((time of d) as string)
    end try
    set a to ""
    try
        tell application "Notes" to set a to (count of attachments of n) as string
    end try
    return m & linefeed & a & linefeed & b
end snapshot
'''

# Creates the note and reads it back in the same script, from the
# reference `make` returns — so the recorded snapshot is exactly the note
# this run wrote, with no window for an edit or a marker mix-up between
# writing and fingerprinting.
CREATE_NOTE_SCRIPT = SNAPSHOT_HANDLER + '''
on run argv
    set acctName to item 1 of argv
    set folderName to item 2 of argv
    set noteBody to item 3 of argv
    tell application "Notes"
        tell folder folderName of account acctName
            set n to make new note with properties {body:noteBody}
        end tell
    end tell
    try
        set snap to my snapshot(n)
    on error
        return "@@CREATED@@"
    end try
    return "@@OK@@" & linefeed & snap & linefeed & "@@END@@"
end run
'''

# Update-mode scripts target a note by BOTH markers (id + rev) so an
# older "(updated ...)" copy of the same Granola note is never matched.
# They answer with a status line first; "@@" sentinels can't collide with
# real bodies because we check the first line only.
GET_NOTE_STATE_SCRIPT = SNAPSHOT_HANDLER + '''
on run argv
    set acctName to item 1 of argv
    set folderName to item 2 of argv
    set markerA to item 3 of argv
    set markerB to item 4 of argv
    tell application "Notes"
        tell folder folderName of account acctName
            set matches to (notes whose body contains markerA and body contains markerB)
            if (count of matches) is 0 then return "@@NONE@@"
            if (count of matches) > 1 then return "@@MULTI@@"
            set n to item 1 of matches
        end tell
    end tell
    return "@@OK@@" & linefeed & my snapshot(n) & linefeed & "@@END@@"
end run
'''

# Compare-and-set in ONE script: re-reads the note and replaces its body
# only if body, modification date and attachment count are still exactly
# what the engine just verified (argv items 5-7). If the user touched the
# note after the engine's check, nothing is written ("@@CHANGED@@") and
# the engine falls back to a keep-both copy. `considering case` because
# AppleScript text comparison ignores case by default.
SET_NOTE_BODY_IF_UNCHANGED_SCRIPT = SNAPSHOT_HANDLER + '''
on run argv
    set acctName to item 1 of argv
    set folderName to item 2 of argv
    set markerA to item 3 of argv
    set markerB to item 4 of argv
    set expectedMod to item 5 of argv
    set expectedAtt to item 6 of argv
    set expectedBody to item 7 of argv
    set newBody to item 8 of argv
    tell application "Notes"
        tell folder folderName of account acctName
            set matches to (notes whose body contains markerA and body contains markerB)
            if (count of matches) is 0 then return "@@NONE@@"
            if (count of matches) > 1 then return "@@MULTI@@"
            set n to item 1 of matches
        end tell
    end tell
    set expected to expectedMod & linefeed & expectedAtt & linefeed & expectedBody
    considering case, diacriticals, hyphens, punctuation and white space
        if my snapshot(n) is not expected then return "@@CHANGED@@"
    end considering
    tell application "Notes" to set body of n to newBody
    try
        set snap to my snapshot(n)
    on error
        return "@@SET@@"
    end try
    return "@@OK@@" & linefeed & snap & linefeed & "@@END@@"
end run
'''

_REPLY_STATUS = {"@@OK@@": "ok", "@@CREATED@@": "ok", "@@SET@@": "ok",
                 "@@NONE@@": "none", "@@MULTI@@": "multi",
                 "@@CHANGED@@": "changed"}


def parse_note_reply(out: str):
    """Parse a reply from the scripts above into (status, snapshot).

    status: "ok" | "none" | "multi" | "changed"; anything unrecognised is
    "multi" (callers touch nothing). snapshot is a NoteSnapshot only when
    the reply carried a complete one, else None.
    """
    first, _, rest = out.partition("\n")
    status = _REPLY_STATUS.get(first, "multi")
    snap = None
    if first == "@@OK@@" and rest.endswith("\n@@END@@"):
        parts = rest[:-len("\n@@END@@")].split("\n", 2)
        if len(parts) == 3:
            snap = NoteSnapshot(body=parts[2], mod=parts[0],
                                attachments=parts[1])
    return status, snap


def ensure_folder(folder=NOTES_FOLDER) -> None:
    osascript(ENSURE_FOLDER_SCRIPT, NOTES_ACCOUNT, folder)


def note_exists_in_apple_notes(marker: str, folder=NOTES_FOLDER) -> bool:
    count = osascript(NOTE_EXISTS_SCRIPT, NOTES_ACCOUNT, folder, marker)
    return int(count) > 0


def create_apple_note(body_html: str, folder=NOTES_FOLDER):
    """Create the note; return its read-back NoteSnapshot (None if Notes
    created it but couldn't report it back — the note still exists)."""
    out = _run_osascript(CREATE_NOTE_SCRIPT,
                         (NOTES_ACCOUNT, folder, body_html))
    status, snap = parse_note_reply(out)
    if status != "ok":
        raise RuntimeError(f"Unexpected reply from Notes: {out[:40]!r}")
    return snap


def get_note_state(note_id: str, rev: str, folder=NOTES_FOLDER):
    """Find the tool-written note for (id, rev). Returns (status, snapshot)
    where status is "ok" | "none" | "multi"."""
    out = _run_osascript(GET_NOTE_STATE_SCRIPT,
                         (NOTES_ACCOUNT, folder, id_marker(note_id),
                          rev_marker(rev)))
    status, snap = parse_note_reply(out)
    return ("multi" if status == "changed" else status), snap


def set_note_body_if_unchanged(note_id: str, rev: str, expected: NoteSnapshot,
                               new_body: str, folder=NOTES_FOLDER):
    """Replace the body of the tool-written note for (id, rev), but only if
    it still matches `expected` exactly at the moment of writing.
    Returns (status, snapshot-after-write): status is "ok" | "changed" |
    "none" | "multi"; nothing is written unless status is "ok"."""
    out = _run_osascript(SET_NOTE_BODY_IF_UNCHANGED_SCRIPT,
                         (NOTES_ACCOUNT, folder, id_marker(note_id),
                          rev_marker(rev), expected.mod, expected.attachments,
                          expected.body, new_body))
    return parse_note_reply(out)


# -------------------------------- state ------------------------------------


def _atomic_write_text(path: Path, text: str) -> None:
    """Write via a uniquely named 0600 temp file in the same dir, fsync,
    then rename over the target. Readers and crashes see the old or the
    new file, never a torn one, and concurrent writers can't trample a
    shared temp file (the old fixed "state.json.tmp" could be)."""
    ensure_private_dir(path.parent)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent),
                               prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


@contextlib.contextmanager
def sync_lock(path=None):
    """Exclusive lock held for a whole real sync, and by anything else
    that writes state.json (the app's schedule stamp). Covers the
    menu-bar app, the CLI and the app's own threads alike — flock locks
    belong to the open file, so a second open() in the same process
    conflicts too. Non-blocking: raises SyncBusyError if it's held. The
    OS releases it if the holder dies, so a crash never leaves it stuck.
    """
    p = Path(path or LOCK_FILE)
    ensure_private_dir(p.parent)
    fd = os.open(p, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SyncBusyError(
                "Another Granola sync is already running (the menu-bar app "
                "or the command-line tool), so this one was skipped. It'll "
                "be picked up next time.")
        except OSError as e:
            raise SyncError(f"Couldn't lock {p}: {e}")
        yield
    finally:
        os.close(fd)  # releases the lock


def load_state(path=None) -> dict:
    path = Path(path or STATE_FILE)
    if path.exists():
        try:
            state = json.loads(path.read_text())
        except json.JSONDecodeError:
            raise SyncError(
                f"State file {path} is corrupt JSON. Restore it from a "
                "backup (e.g. Time Machine) or repair it by hand. Don't just "
                "delete it: the next sync would re-create every Granola note "
                "you've deleted from Apple Notes, and update syncing would "
                "lose track of which notes are safe to refresh.")
        state.setdefault("synced", {})
        return state
    return {"synced": {}}


def save_state(state: dict, path=None) -> None:
    """Callers outside run_sync must hold sync_lock() (run_sync does)."""
    _atomic_write_text(Path(path or STATE_FILE), json.dumps(state, indent=2))


# -------------------------------- config -----------------------------------
# Settings written by the menu-bar app. The v1 CLI + launchd flow works
# without this file existing (all defaults preserve v1 behavior).

DEFAULT_CONFIG = {
    "version": 1,
    # Automatic sync schedule, enforced by the menu-bar app's internal
    # timer (the CLI relies on launchd instead and ignores this).
    # modes: "off" | "hourly" | "every_4_hours" | "daily"
    "schedule": {"mode": "daily", "time": "08:00"},
    # Cached user intent for the app's Launch at Login toggle (the source
    # of truth is the macOS login items list).
    "launch_at_login": False,
    # "one_time" (default): created notes are never touched again.
    # "update_changed": notes edited in Granola are re-synced — replaced
    #   in place when the Apple copy is provably untouched (fingerprint
    #   match), otherwise a "(updated ...)" copy is added beside it.
    # "bidirectional" is NOT implemented: Granola's API is read-only
    #   (verified 2026-07-11) — there is no way to write back.
    "sync_mode": "one_time",
    # Optional: first-ever sync only looks back N days (null = everything).
    "initial_lookback_days": None,
    # Apple Notes target folder. Only override for the scratch-folder
    # test protocol (HANDOFF.md); end users always get "Granola".
    "notes_folder": NOTES_FOLDER,
    # Optional key, not defaulted: "update_mode_enabled_at" — the app
    # stamps it each time "New + Updated Notes" is switched on. When it
    # differs from the copy in state.json, the engine restarts update
    # tracking (no back-fill of edits made while the mode was off).
}


def load_config(path=None) -> dict:
    """Config merged over defaults. Unknown keys are preserved; a corrupt
    file falls back to defaults (never fatal — settings are recoverable)."""
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))  # deep copy
    path = Path(path or CONFIG_FILE)
    if path.exists():
        try:
            data = json.loads(path.read_text())
        except json.JSONDecodeError:
            log(f"WARNING: {path} is corrupt JSON; using default settings")
            return cfg
        if isinstance(data, dict):
            for k, v in data.items():
                if k == "schedule" and isinstance(v, dict):
                    cfg["schedule"].update(v)
                else:
                    cfg[k] = v
    return cfg


def save_config(cfg: dict, path=None) -> None:
    _atomic_write_text(Path(path or CONFIG_FILE), json.dumps(cfg, indent=2))


# ------------------------------- sync pass ---------------------------------


def run_sync(dry_run: bool = False, progress=None, trigger: str = "cli") -> dict:
    """Run one sync pass. Returns a stats dict (also persisted as
    state["last_run"] for real runs so the app can show "last sync" info).

    Pass 1 (always): create Apple notes for new Granola notes — identical
    to v1 behavior — and re-attempt notes that failed on earlier runs
    (kept in state["retry"], fetched by id).
    Pass 2 (only when config sync_mode == "update_changed"): re-sync notes
    edited in Granola since the last pass, plus earlier failed updates.
    In-place replacement happens ONLY when the Apple note's body
    fingerprint, modification date and attachment count all prove the
    tool's copy is untouched — re-checked inside the same AppleScript that
    writes; otherwise a "(updated ...)" copy is added beside it. Notes
    deleted from Apple Notes are respected (never re-created); nothing is
    ever deleted in either direction.

    A real run holds sync_lock() from start to finish, so only one sync
    (menu-bar app or CLI) touches state.json at a time; if another is
    running this raises SyncBusyError. Dry runs write nothing and don't
    take the lock.

    Raises SyncError on fatal problems (missing/bad key, API unreachable,
    corrupt state). Per-note failures don't abort the pass — they're
    counted in stats and retried on the next run (the CLI exits 2 if any
    occurred, as in v1).

    progress: optional callable receiving short human-readable status
    strings (drives the menu-bar app's status line).
    trigger:  recorded in last_run — "cli", "manual", or "scheduled".
    """
    tightened = tighten_permissions()
    if tightened:
        log("Made private (owner-only): " + ", ".join(tightened))
    if dry_run:
        return _sync_pass(True, progress, trigger)
    with sync_lock():
        return _sync_pass(False, progress, trigger)


def _sync_pass(dry_run: bool, progress, trigger: str) -> dict:
    def report(msg: str) -> None:
        if progress is not None:
            try:
                progress(one_line(msg))
            except Exception:
                pass  # a broken progress callback must never kill a sync

    def now_iso() -> str:
        return datetime.datetime.now().isoformat(timespec="seconds")

    api_key = load_api_key()
    config = load_config()
    state = load_state()
    synced = state["synced"]
    if not isinstance(state.get("retry"), dict):
        state["retry"] = {}
    retry = state["retry"]

    folder = config.get("notes_folder") or NOTES_FOLDER
    sync_mode = config.get("sync_mode") or "one_time"
    if sync_mode not in ("one_time", "update_changed"):
        log(f"WARNING: unknown sync_mode '{sync_mode}' — treating as one_time")
        sync_mode = "one_time"

    counts = {"created": 0, "skipped": 0, "failed": 0, "updated": 0,
              "update_copies": 0, "retried": 0}
    folder_ready = False

    def ready_folder():
        nonlocal folder_ready
        if not folder_ready:
            ensure_folder(folder)
            folder_ready = True

    def save() -> None:
        if not dry_run:
            save_state(state)

    def note_failed(note_id: str, kind: str, err, what: str) -> None:
        counts["failed"] += 1
        log(f"ERROR {what} note {note_id}: {err}")
        if not dry_run:
            # Remembered so the next run re-attempts it by id — the
            # created_after / update watermark filters move past it.
            record_failure(retry, note_id, kind, now_iso())
            save_state(state)

    def fetch_for_retry(note_id: str):
        """Detail of a note being re-attempted, or None if Granola no
        longer has it (then it's dropped from the retry list)."""
        try:
            return fetch_note_detail(note_id, api_key)
        except ApiHTTPError as e:
            if e.code in (404, 410):
                log(f"Note {note_id} is no longer available from Granola "
                    f"(HTTP {e.code}); not retrying it")
                retry.pop(note_id, None)
                save()
                return None
            if 400 <= e.code < 500 and e.code != 429:
                # A problem with this one note: count it as that note's
                # failure instead of aborting the whole sync.
                raise RuntimeError(str(e)) from e
            raise

    # ---- pass 1: new notes (v1 semantics) + earlier create failures ----

    # Incremental fetch: only ask the API for notes newer than what we have.
    lookback = config.get("initial_lookback_days")
    if lookback is None:
        lookback = INITIAL_LOOKBACK_DAYS
    created_after = initial_created_after(
        synced, lookback, datetime.datetime.now(datetime.timezone.utc))

    log(f"Starting sync (dry_run={dry_run}, mode={sync_mode}, "
        f"created_after={created_after or 'beginning of time'})")
    report("Checking Granola for new notes…")

    notes = fetch_all_notes(api_key, created_after)
    listed = {n["id"] for n in notes if n.get("id")}
    new_notes = [n for n in notes if n.get("id") and n["id"] not in synced]
    for nid in [k for k, v in retry.items()
                if k in synced and isinstance(v, dict)
                and v.get("kind") == "create"]:
        retry.pop(nid, None)  # synced since it failed; nothing to retry
    create_retries = pending_retries(retry, "create",
                                     exclude=listed | set(synced))
    log(f"{len(notes)} notes from API; {len(new_notes)} not yet synced"
        + (f"; {len(create_retries)} earlier failure(s) to retry"
           if create_retries else ""))

    def create_one(note_id: str, note: dict, idx: int, total: int) -> None:
        title, body = build_note_body(note)
        report(f"Syncing {idx} of {total}: {title[:40]}")

        if dry_run:
            log(f"DRY-RUN would create: '{title}'  [{note_id}]")
            counts["created"] += 1
            return

        # Duplicate check against Apple Notes itself (belt-and-suspenders
        # on top of the state file, per design).
        if note_exists_in_apple_notes(id_marker(note_id), folder):
            log(f"SKIP (already in Apple Notes): '{title}' [{note_id}] "
                "— recording in state file")
            counts["skipped"] += 1
            stamp = stamp_from_snapshot(None)  # not ours to prove untouched
        else:
            snap = create_apple_note(body, folder)
            log(f"Created: '{title}'  [{note_id}]")
            counts["created"] += 1
            stamp = stamp_from_snapshot(snap)

        synced[note_id] = {
            "title": title,
            "created_at": note.get("created_at", ""),
            # Content revision this entry's Apple note holds; the
            # update pass compares the API's updated_at against it.
            "updated_at": note.get("updated_at", ""),
            # body_fp / note_mod / note_attachments: the note as Apple
            # Notes stored it; together they prove "untouched" before any
            # in-place replacement (see plan_update_action).
            **stamp,
            "synced_at": now_iso(),
        }
        retry.pop(note_id, None)
        save_state(state)  # save after each note: crash-safe

    work = [(n["id"], n, False)
            for n in sorted(new_notes, key=lambda n: n.get("created_at", ""))]
    work += [(nid, None, True) for nid in create_retries]
    if not work:
        log("Nothing new to create.")
    elif not dry_run:
        ready_folder()
    for idx, (note_id, note, is_retry) in enumerate(work, 1):
        try:
            if is_retry:
                counts["retried"] += 1
                time.sleep(0.3)  # be polite; rapid-fire fetches get dropped
                note = fetch_for_retry(note_id)
                if note is None:
                    continue
            elif not has_content(note):
                # Some list responses are metadata-only; fetch detail if needed.
                time.sleep(0.3)
                note = fetch_note_detail(note_id, api_key)
            create_one(note_id, note, idx, len(work))
        except SyncError:
            raise  # fatal (auth/API/network) — same abort semantics as v1
        except Exception as e:
            note_failed(note_id, "create", e, "on")

    # ---- pass 2: updated notes (only in update_changed mode) ----

    def apply_update(note_id: str, entry: dict, note: dict,
                     idx: int, total: int) -> None:
        new_rev = note_rev(note)
        title, body = build_note_body(note)
        report(f"Updating {idx} of {total}: {title[:40]}")

        if dry_run:
            log(f"DRY-RUN would update: '{title}' [{note_id}] "
                "(in place if untouched, else adds a copy)")
            counts["updated"] += 1
            return

        ready_folder()
        old_rev = entry.get("updated_at") or ""
        status, current = "none", None
        if entry.get("body_fp") and old_rev:
            status, current = get_note_state(note_id, old_rev, folder)
        action = plan_update_action(entry, status, current)

        if action == "in_place":
            # Re-verified and written in ONE AppleScript: nothing is written
            # if the note changed after the check above.
            result, snap = set_note_body_if_unchanged(
                note_id, old_rev, current, body, folder)
            if result == "ok":
                log(f"Updated in place: '{title}'  [{note_id}]")
                counts["updated"] += 1
                entry.update(stamp_from_snapshot(snap))
            elif result == "changed":
                log(f"'{title}' [{note_id}] was edited in Apple Notes during "
                    "the sync — leaving it alone and adding an updated copy")
                action = "copy"
            else:  # note vanished or became ambiguous between read and write
                action = ("skip_deleted" if result == "none"
                          else "skip_ambiguous")

        if action == "copy":
            if not note_exists_in_apple_notes(id_marker(note_id), folder):
                # Every copy of this note was deleted by the user —
                # respect that; don't resurrect it.
                log(f"SKIP update (deleted in Apple Notes): "
                    f"'{title}' [{note_id}]")
            else:
                probe, _ = get_note_state(note_id, new_rev, folder)
                if probe == "none":  # not already created (crash-safe)
                    copy_title, copy_body = build_note_body(
                        note, updated_copy=True)
                    snap = create_apple_note(copy_body, folder)
                    log(f"Added updated copy: '{copy_title}'  [{note_id}]")
                    # The copy this run just wrote becomes the tracked version.
                    entry.update(stamp_from_snapshot(snap))
                else:
                    log(f"Updated copy already present: '{title}' "
                        f"[{note_id}] — leaving it as is")
                    # Someone else wrote it (another Mac syncing the same
                    # account, or a run that crashed before saving), and the
                    # user may have edited it since. We can't prove what's
                    # there is untouched, so never adopt it: later updates
                    # of this note take the keep-both copy path.
                    entry.update(stamp_from_snapshot(None))
                counts["update_copies"] += 1

        if action == "skip_deleted":
            # Distinguish "user deleted it" from "a copy exists at
            # another revision" (another Mac synced the same account and
            # already applied this update).
            if note_exists_in_apple_notes(id_marker(note_id), folder):
                log(f"SKIP update ('{title}' [{note_id}]) — note is at a "
                    "different revision than this Mac's records (updated "
                    "elsewhere?); leaving it")
            else:
                log(f"SKIP update (deleted in Apple Notes): "
                    f"'{title}' [{note_id}]")
        elif action == "skip_ambiguous":
            log(f"WARNING: multiple Apple notes match '{title}' "
                f"[{note_id}] — leaving all of them untouched")

        # Always advance this note's baseline so one decision isn't
        # re-litigated every sync.
        entry["title"] = title
        entry["updated_at"] = new_rev
        entry["synced_at"] = now_iso()
        retry.pop(note_id, None)
        save_state(state)

    if sync_mode != "update_changed":
        # "New Notes Only": synced notes are never touched again, so
        # earlier failed updates are moot.
        for nid in pending_retries(retry, "update"):
            retry.pop(nid, None)
    else:
        enabled_at = config.get("update_mode_enabled_at")
        if enabled_at != state.get("update_mode_enabled_at"):
            # "New + Updated Notes" was switched (back) on since the last
            # run. Start tracking afresh, as the app promises: edits made
            # while the mode was off aren't back-filled.
            stale = pending_retries(retry, "update")
            if state.get("update_watermark") or stale:
                log("Update syncing was switched on again — restarting "
                    "update tracking (earlier Granola edits aren't "
                    "back-filled)")
            state.pop("update_watermark", None)
            for nid in stale:
                retry.pop(nid, None)
            state["update_mode_enabled_at"] = enabled_at
            save()

        watermark = state.get("update_watermark") or ""
        if not watermark:
            # First run in update mode: arm the watermark from the newest
            # server-side updated_at we know of (server clock, no skew),
            # updating nothing. Changes AFTER this point will sync — the
            # agreed "no mass rewrite on enable" behavior.
            seen = ([v.get("updated_at") or "" for v in synced.values()]
                    + [n.get("updated_at") or "" for n in notes])
            seen = [s for s in seen if s]
            if dry_run:
                log("DRY-RUN: update tracking not armed yet — the first real "
                    "run starts tracking, then later edits sync")
            else:
                if seen:
                    # `seen` misses edits made to older notes since they
                    # synced (the pass-1 list only covers new notes), so ask
                    # the server for anything newer. Arming below the newest
                    # edit would back-fill every edit since on the next run.
                    newer = fetch_all_notes(api_key, None,
                                            updated_after=max(seen))
                    watermark = next_update_watermark(max(seen), newer)
                else:
                    watermark = (datetime.datetime.now(datetime.timezone.utc)
                                 .strftime("%Y-%m-%dT%H:%M:%S.000Z"))
                state["update_watermark"] = watermark
                save_state(state)
                log(f"Update tracking armed — Granola edits after "
                    f"{watermark} will sync from now on")
        else:
            report("Checking Granola for updated notes…")
            changed = fetch_all_notes(api_key, None, updated_after=watermark)
            candidates = select_update_candidates(changed, synced, watermark)
            for nid in [k for k in pending_retries(retry, "update")
                        if k not in synced]:
                retry.pop(nid, None)
            update_retries = pending_retries(
                retry, "update", exclude={n["id"] for n in candidates})
            log(f"{len(changed)} notes changed since last check; "
                f"{len(candidates)} synced notes need updating"
                + (f"; {len(update_retries)} earlier failure(s) to retry"
                   if update_retries else ""))
            hi_water = next_update_watermark(watermark, changed)
            work = ([(n["id"], False) for n in candidates]
                    + [(nid, True) for nid in update_retries])
            for idx, (note_id, is_retry) in enumerate(work, 1):
                entry = synced[note_id]
                try:
                    time.sleep(0.3)
                    if is_retry:
                        counts["retried"] += 1
                        note = fetch_for_retry(note_id)
                        if note is None:
                            continue
                        if note_rev(note) <= (entry.get("updated_at") or ""):
                            retry.pop(note_id, None)  # nothing newer to apply
                            save()
                            continue
                    else:
                        note = fetch_note_detail(note_id, api_key)
                    apply_update(note_id, entry, note, idx, len(work))
                except SyncError:
                    raise
                except Exception as e:
                    note_failed(note_id, "update", e, "updating")
            if not dry_run and hi_water > watermark:
                state["update_watermark"] = hi_water
                save_state(state)

    stats = {
        "trigger": trigger,
        "dry_run": dry_run,
        "finished_at": now_iso(),
        "fetched": len(notes),
        "created": counts["created"],
        "skipped": counts["skipped"],
        "failed": counts["failed"],
        "updated": counts["updated"],
        "update_copies": counts["update_copies"],
        # Re-attempts of earlier failures made this run, and how many
        # notes are still waiting for one.
        "retried": counts["retried"],
        "retry_pending": len(retry),
    }
    if not dry_run:
        state["last_run"] = stats
        save_state(state)
    log(f"Done. created={counts['created']} skipped={counts['skipped']} "
        f"failed={counts['failed']} updated={counts['updated']} "
        f"copies={counts['update_copies']} retried={counts['retried']} "
        f"retry_pending={len(retry)}")
    return stats


# --------------------------------- main ------------------------------------


def main() -> None:
    parser = argparse.ArgumentParser(description="Granola -> Apple Notes one-way sync")
    parser.add_argument("--dry-run", action="store_true",
                        help="show what would sync; write nothing")
    parser.add_argument("--inspect", action="store_true",
                        help="dump raw JSON of the first API page and exit")
    args = parser.parse_args()
    # Anything this process creates (state, config, log, temp files) is
    # owner-only even where a code path forgets an explicit mode.
    os.umask(0o077)

    try:
        if args.inspect:
            api_key = load_api_key()
            data = api_get("/notes", {}, api_key)
            print(json.dumps(data, indent=2))
            if isinstance(data, dict) and data.get("notes"):
                first = data["notes"][0]
                print("\n--- detail of first note ---")
                detail = fetch_note_detail(first["id"], api_key)
                print(json.dumps(detail, indent=2))
            return
        stats = run_sync(dry_run=args.dry_run)
    except SyncBusyError as e:
        log(f"SKIPPED: {e}")
        sys.exit(1)
    except SyncError as e:
        log(f"FATAL: {e}")
        sys.exit(1)

    if stats["failed"]:
        sys.exit(2)


if __name__ == "__main__":
    main()
