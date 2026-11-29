"""Data-safety tests for the 2026-11-27 security reassessment fixes.

run_sync is driven end to end against in-memory fakes of the Granola
API and the AppleScript layer, so these run anywhere (no Mac, network,
or API key):
    python3 -m unittest discover -s tests -v
"""

import atexit
import http.server
import os
import shutil
import socketserver
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # repo root

if "granola_sync" not in sys.modules:
    # Never let a test touch a real ~/.granola-sync.
    _TEST_DIR = tempfile.mkdtemp(prefix="granola-sync-tests-")
    atexit.register(shutil.rmtree, _TEST_DIR, True)
    os.environ["GRANOLA_SYNC_DIR"] = _TEST_DIR

import granola_sync as gs  # noqa: E402


# ------------------------------------------------------------------ fakes


class FakeGranola:
    """The read-only API: list (metadata only, filters honored) + detail."""

    def __init__(self):
        self.notes = {}
        self.detail_errors = {}   # note_id -> exception raised by detail
        self.detail_calls = []

    def add(self, nid, created, updated=None, content="first draft"):
        self.notes[nid] = {"id": nid, "title": f"Meeting {nid}",
                           "created_at": created,
                           "updated_at": updated or created,
                           "summary_markdown": content}

    def edit(self, nid, updated, content):
        self.notes[nid].update(updated_at=updated, summary_markdown=content)

    def fetch_all(self, api_key, created_after, updated_after=None):
        out = []
        for n in self.notes.values():
            if created_after and n["created_at"] <= created_after:
                continue
            if updated_after and n["updated_at"] <= updated_after:
                continue
            out.append({k: n[k] for k in
                        ("id", "title", "created_at", "updated_at")})
        return out

    def detail(self, note_id, api_key):
        self.detail_calls.append(note_id)
        if note_id in self.detail_errors:
            raise self.detail_errors[note_id]
        return dict(self.notes[note_id])


class FakeNotes:
    """Apple Notes as the engine sees it through its AppleScript wrappers.
    Every write bumps the modification date, like the real app."""

    def __init__(self):
        self.notes = []
        self.clock = 100
        self.fail_create_for = set()  # note ids whose create raises
        self.fail_lookup_for = set()  # note ids whose lookups raise
        self.before_set = None        # hook: runs between check and write

    def _bump(self, n):
        self.clock += 1
        n["mod"] = f"2026-11-28T{self.clock}"

    @staticmethod
    def snap(n):
        return gs.NoteSnapshot(body=n["body"], mod=n["mod"],
                               attachments=str(n["att"]))

    def matching(self, note_id, rev=None):
        return [n for n in self.notes
                if gs.id_marker(note_id) in n["body"]
                and (rev is None or gs.rev_marker(rev) in n["body"])]

    def only(self, note_id, rev=None):
        found = self.matching(note_id, rev)
        assert len(found) == 1, found
        return found[0]

    # -- the engine-facing functions
    def ensure_folder(self, folder):
        pass

    def exists(self, marker, folder):
        return any(marker in n["body"] for n in self.notes)

    def create(self, body, folder):
        for nid in self.fail_create_for:
            if gs.id_marker(nid) in body:
                raise RuntimeError("AppleScript failed: Notes timed out")
        n = {"body": body, "att": 0}
        self._bump(n)
        self.notes.append(n)
        return self.snap(n)

    def get_state(self, note_id, rev, folder):
        if note_id in self.fail_lookup_for:
            raise RuntimeError("AppleScript failed: Notes is busy")
        found = self.matching(note_id, rev)
        if not found:
            return "none", None
        if len(found) > 1:
            return "multi", None
        return "ok", self.snap(found[0])

    def set_if_unchanged(self, note_id, rev, expected, new_body, folder):
        found = self.matching(note_id, rev)
        if not found:
            return "none", None
        if len(found) > 1:
            return "multi", None
        n = found[0]
        if self.before_set:
            self.before_set(n)
        if self.snap(n) != expected:
            return "changed", None
        n["body"] = new_body
        self._bump(n)
        return "ok", self.snap(n)

    # -- what a user might do in Apple Notes
    def user_types(self, n, text=" <div>my own notes</div>"):
        n["body"] += text
        self._bump(n)

    def user_ticks_checklist(self, n):
        self._bump(n)  # body text unchanged, but it was edited

    def user_attaches_file(self, n):
        n["att"] += 1
        self._bump(n)


class SyncHarness(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name) / "granola-sync"
        paths = {"APP_DIR": self.dir,
                 "API_KEY_FILE": self.dir / "api_key",
                 "STATE_FILE": self.dir / "state.json",
                 "CONFIG_FILE": self.dir / "config.json",
                 "LOG_FILE": self.dir / "sync.log",
                 "LOCK_FILE": self.dir / "sync.lock"}
        for name, value in paths.items():
            p = mock.patch.object(gs, name, value)
            p.start()
            self.addCleanup(p.stop)
        gs.save_api_key("grn_test")
        self.api = FakeGranola()
        self.apple = FakeNotes()
        for target, fake in (
                ("fetch_all_notes", self.api.fetch_all),
                ("fetch_note_detail", self.api.detail),
                ("ensure_folder", self.apple.ensure_folder),
                ("note_exists_in_apple_notes", self.apple.exists),
                ("create_apple_note", self.apple.create),
                ("get_note_state", self.apple.get_state),
                ("set_note_body_if_unchanged", self.apple.set_if_unchanged)):
            p = mock.patch.object(gs, target, side_effect=fake)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch("time.sleep")
        p.start()
        self.addCleanup(p.stop)

    def configure(self, **settings):
        cfg = gs.load_config()
        cfg.update(settings)
        gs.save_config(cfg)

    def state(self):
        return gs.load_state()

    def sync(self, **kw):
        return gs.run_sync(**kw)


# ------------------------------------------- fix 1: never adopt a copy


class UpdatedCopyAdoptionTests(SyncHarness):
    def setUp(self):
        super().setUp()
        self.configure(sync_mode="update_changed")
        self.api.add("not_a", "2026-11-01T09:00:00Z")
        self.sync()  # creates the note and arms update tracking
        self.api.edit("not_a", "2026-11-02T09:00:00Z", "second draft")

    def test_copy_already_present_is_not_adopted_as_untouched(self):
        # The user edited this Mac's copy, so the update must keep both...
        self.apple.user_types(self.apple.only("not_a"))
        # ...but another Mac on the same iCloud account got there first and
        # created the "(updated)" copy, which the user has since edited.
        _, other_copy = gs.build_note_body(self.api.notes["not_a"],
                                           updated_copy=True)
        self.apple.create(other_copy, "Granola")
        theirs = self.apple.only("not_a", "2026-11-02T09:00:00Z")
        self.apple.user_types(theirs, " <div>edited on the iPad</div>")
        edited = theirs["body"]

        stats = self.sync()
        self.assertEqual(stats["update_copies"], 1)
        self.assertEqual(self.state()["synced"]["not_a"]["body_fp"], "")

        # The next Granola edit must not overwrite that edited copy.
        self.api.edit("not_a", "2026-11-03T09:00:00Z", "third draft")
        stats = self.sync()
        self.assertEqual(theirs["body"], edited)
        self.assertEqual(stats["updated"], 0)
        self.assertEqual(stats["update_copies"], 1)
        self.assertEqual(len(self.apple.matching("not_a")), 3)

    def test_copy_written_this_run_is_tracked_and_updatable(self):
        self.apple.user_types(self.apple.only("not_a"))
        self.sync()  # adds a copy, which this run wrote
        copy = self.apple.only("not_a", "2026-11-02T09:00:00Z")
        entry = self.state()["synced"]["not_a"]
        self.assertEqual(entry["body_fp"], gs.fingerprint(copy["body"]))
        self.assertEqual(entry["note_mod"], copy["mod"])

        self.api.edit("not_a", "2026-11-03T09:00:00Z", "third draft")
        stats = self.sync()
        self.assertEqual(stats["updated"], 1)  # the untouched copy, in place
        self.assertIn("third draft", copy["body"])


# --------------------------------- fixes 3 + 4: prove untouched, then CAS


class InPlaceSafetyTests(SyncHarness):
    def setUp(self):
        super().setUp()
        self.configure(sync_mode="update_changed")
        self.api.add("not_a", "2026-11-01T09:00:00Z")
        self.sync()
        self.original = self.apple.only("not_a")
        self.api.edit("not_a", "2026-11-02T09:00:00Z", "second draft")

    def test_untouched_note_is_replaced_in_place(self):
        stats = self.sync()
        self.assertEqual((stats["updated"], stats["update_copies"]), (1, 0))
        self.assertIn("second draft", self.original["body"])
        self.assertEqual(len(self.apple.notes), 1)

    def assert_kept_both(self, stats, before):
        self.assertEqual((stats["updated"], stats["update_copies"]), (0, 1))
        self.assertEqual(self.original["body"], before)
        self.assertEqual(len(self.apple.matching("not_a")), 2)

    def test_ticked_checklist_degrades_to_copy(self):
        self.apple.user_ticks_checklist(self.original)
        before = self.original["body"]
        self.assert_kept_both(self.sync(), before)

    def test_added_attachment_degrades_to_copy(self):
        self.apple.user_attaches_file(self.original)
        before = self.original["body"]
        self.assert_kept_both(self.sync(), before)

    def test_edit_between_check_and_write_degrades_to_copy(self):
        # The user types after the engine verified the note but before
        # the write: the compare-and-set must refuse.
        self.apple.before_set = self.apple.user_types
        stats = self.sync()
        self.assertEqual((stats["updated"], stats["update_copies"]), (0, 1))
        self.assertIn("my own notes", self.original["body"])
        self.assertNotIn("second draft", self.original["body"])

    def test_note_synced_before_2_1_6_is_never_replaced(self):
        # 2.1.0-2.1.5 entries have a body fingerprint but no date/count.
        state = self.state()
        for key in ("note_mod", "note_attachments"):
            state["synced"]["not_a"].pop(key)
        gs.save_state(state)
        before = self.original["body"]
        self.assert_kept_both(self.sync(), before)


# ------------------------------------------- fix 2: failures are retried


class RetryTests(SyncHarness):
    def test_failed_create_is_retried_after_a_newer_note_succeeds(self):
        self.api.add("not_old", "2026-11-01T09:00:00Z")
        self.api.add("not_new", "2026-11-02T09:00:00Z")
        self.apple.fail_create_for.add("not_old")
        stats = self.sync()
        self.assertEqual((stats["created"], stats["failed"]), (1, 1))
        self.assertEqual(stats["retry_pending"], 1)
        self.assertEqual(self.state()["retry"]["not_old"]["kind"], "create")

        # created_after has moved past not_old; only the retry list finds it.
        self.apple.fail_create_for.clear()
        stats = self.sync()
        self.assertEqual((stats["created"], stats["failed"]), (1, 0))
        self.assertEqual((stats["retried"], stats["retry_pending"]), (1, 0))
        self.assertIn("not_old", self.state()["synced"])
        self.assertEqual(len(self.apple.matching("not_old")), 1)

    def test_attempts_accumulate_while_it_keeps_failing(self):
        self.api.add("not_old", "2026-11-01T09:00:00Z")
        self.api.add("not_new", "2026-11-02T09:00:00Z")
        self.apple.fail_create_for.add("not_old")
        self.sync()
        stats = self.sync()
        self.assertEqual((stats["retried"], stats["failed"]), (1, 1))
        self.assertEqual(self.state()["retry"]["not_old"]["attempts"], 2)

    def test_note_gone_from_granola_is_dropped_without_aborting(self):
        self.api.add("not_old", "2026-11-01T09:00:00Z")
        self.api.add("not_new", "2026-11-02T09:00:00Z")
        self.apple.fail_create_for.add("not_old")
        self.sync()
        self.api.detail_errors["not_old"] = gs.ApiHTTPError("HTTP 404", 404)
        stats = self.sync()
        self.assertEqual((stats["failed"], stats["retry_pending"]), (0, 0))
        self.assertNotIn("not_old", self.state()["retry"])

    def test_other_client_error_on_retry_fails_only_that_note(self):
        self.api.add("not_old", "2026-11-01T09:00:00Z")
        self.api.add("not_new", "2026-11-02T09:00:00Z")
        self.apple.fail_create_for.add("not_old")
        self.sync()
        self.api.detail_errors["not_old"] = gs.ApiHTTPError("HTTP 403", 403)
        self.api.add("not_newer", "2026-11-03T09:00:00Z")
        stats = self.sync()
        self.assertEqual((stats["created"], stats["failed"]), (1, 1))
        self.assertIn("not_old", self.state()["retry"])

    def test_failed_update_is_retried_after_the_watermark_moves(self):
        self.configure(sync_mode="update_changed")
        self.api.add("not_a", "2026-11-01T09:00:00Z")
        self.api.add("not_b", "2026-11-01T10:00:00Z")
        self.sync()
        self.api.edit("not_a", "2026-11-05T09:00:00Z", "a, revised")
        self.api.edit("not_b", "2026-11-06T09:00:00Z", "b, revised")
        self.apple.fail_lookup_for.add("not_a")
        stats = self.sync()
        self.assertEqual((stats["updated"], stats["failed"]), (1, 1))
        state = self.state()
        self.assertEqual(state["update_watermark"], "2026-11-06T09:00:00Z")
        self.assertEqual(state["retry"]["not_a"]["kind"], "update")

        self.apple.fail_lookup_for.clear()
        stats = self.sync()  # nothing new since the watermark
        self.assertEqual((stats["updated"], stats["retried"]), (1, 1))
        self.assertEqual(stats["retry_pending"], 0)
        self.assertIn("a, revised", self.apple.only("not_a")["body"])

    def test_switching_to_new_notes_only_drops_pending_updates(self):
        self.configure(sync_mode="update_changed")
        self.api.add("not_a", "2026-11-01T09:00:00Z")
        self.sync()
        self.api.edit("not_a", "2026-11-05T09:00:00Z", "a, revised")
        self.apple.fail_lookup_for.add("not_a")
        self.sync()
        self.configure(sync_mode="one_time")
        stats = self.sync()
        self.assertEqual((stats["retried"], stats["retry_pending"]), (0, 0))

    def test_dry_run_records_nothing(self):
        self.api.add("not_old", "2026-11-01T09:00:00Z")
        self.apple.fail_create_for.add("not_old")
        stats = self.sync(dry_run=True)
        self.assertEqual(stats["created"], 1)
        self.assertFalse(gs.STATE_FILE.exists())
        self.assertEqual(self.apple.notes, [])


class RetryMathTests(unittest.TestCase):
    NOW = gs.datetime.datetime(2026, 11, 28, 12, 0, tzinfo=gs.datetime.timezone.utc)

    def test_created_after_is_newest_synced(self):
        synced = {"a": {"created_at": "2026-11-01T00:00:00Z"},
                  "b": {"created_at": "2026-11-03T00:00:00Z"},
                  "c": {"created_at": ""}}
        self.assertEqual(gs.initial_created_after(synced, None, self.NOW),
                         "2026-11-03T00:00:00Z")

    def test_created_after_first_run(self):
        self.assertIsNone(gs.initial_created_after({}, None, self.NOW))
        self.assertEqual(gs.initial_created_after({}, 2, self.NOW),
                         "2026-11-26T12:00:00Z")

    def test_created_after_with_only_undated_entries_fetches_all(self):
        self.assertIsNone(gs.initial_created_after(
            {"a": {"created_at": ""}}, 5, self.NOW))

    def test_watermark_moves_to_newest_change(self):
        changed = [{"updated_at": "2026-11-05"}, {"updated_at": "2026-11-07"},
                   {"updated_at": None}]
        self.assertEqual(gs.next_update_watermark("2026-11-01", changed),
                         "2026-11-07")
        self.assertEqual(gs.next_update_watermark("2026-11-09", changed),
                         "2026-11-09")
        self.assertEqual(gs.next_update_watermark("", []), "")

    def test_record_failure_counts_attempts(self):
        retry = {}
        gs.record_failure(retry, "n", "create", "t1")
        gs.record_failure(retry, "n", "create", "t2")
        self.assertEqual(retry["n"], {"kind": "create", "attempts": 2,
                                      "first_failed": "t1",
                                      "last_failed": "t2"})

    def test_pending_retries_filters_and_orders(self):
        retry = {"x": {"kind": "create", "first_failed": "t3"},
                 "y": {"kind": "create", "first_failed": "t1"},
                 "z": {"kind": "update", "first_failed": "t0"},
                 "bad": "not a dict"}
        self.assertEqual(gs.pending_retries(retry, "create"), ["y", "x"])
        self.assertEqual(gs.pending_retries(retry, "create", exclude={"y"}),
                         ["x"])
        self.assertEqual(gs.pending_retries(retry, "update"), ["z"])


# --------------------------- fix 9: re-enabling update mode starts afresh


class ReenableUpdateModeTests(SyncHarness):
    def setUp(self):
        super().setUp()
        self.configure(sync_mode="update_changed")
        self.api.add("not_a", "2026-11-01T09:00:00Z")
        self.sync()

    def test_reenabling_restarts_tracking_without_backfill(self):
        # Edited in Granola while the mode was off; then switched back on.
        self.api.edit("not_a", "2026-11-04T09:00:00Z", "edited while off")
        self.configure(update_mode_enabled_at="2026-11-05T08:00:00")
        stats = self.sync()
        self.assertEqual((stats["updated"], stats["update_copies"]), (0, 0))
        state = self.state()
        self.assertEqual(state["update_watermark"], "2026-11-04T09:00:00Z")
        self.assertEqual(state["update_mode_enabled_at"], "2026-11-05T08:00:00")

        self.api.edit("not_a", "2026-11-06T09:00:00Z", "edited after")
        self.assertEqual(self.sync()["updated"], 1)

    def test_no_token_keeps_existing_tracking(self):
        # Installs that enabled update mode before 2.1.6 have no token.
        self.api.edit("not_a", "2026-11-04T09:00:00Z", "edited")
        self.assertEqual(self.sync()["updated"], 1)


class FirstEnableTests(SyncHarness):
    def test_first_enable_does_not_backfill_edits_to_older_notes(self):
        self.api.add("not_old", "2026-11-01T09:00:00Z")
        self.api.add("not_new", "2026-11-02T09:00:00Z")
        self.sync()  # New Notes Only
        self.api.edit("not_old", "2026-11-04T09:00:00Z", "edited before")
        self.configure(sync_mode="update_changed")
        self.sync()  # arms tracking
        self.assertEqual(self.state()["update_watermark"],
                         "2026-11-04T09:00:00Z")
        stats = self.sync()
        self.assertEqual((stats["updated"], stats["update_copies"]), (0, 0))
        self.assertNotIn("edited before",
                         self.apple.only("not_old")["body"])


# ------------------------------------------------- fix 5: lock + writes


class LockAndAtomicWriteTests(SyncHarness):
    def test_sync_refuses_while_another_holds_the_lock(self):
        self.api.add("not_a", "2026-11-01T09:00:00Z")
        with gs.sync_lock():
            with self.assertRaises(gs.SyncBusyError):
                self.sync()
        self.assertEqual(self.apple.notes, [])
        self.assertEqual(self.sync()["created"], 1)  # released afterwards

    def test_lock_is_exclusive_across_processes(self):
        script = ("import fcntl, os, sys, time\n"
                  "fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o600)\n"
                  "fcntl.flock(fd, fcntl.LOCK_EX)\n"
                  "print('locked', flush=True)\n"
                  "sys.stdin.read()\n")
        child = subprocess.Popen([sys.executable, "-c", script,
                                  str(gs.LOCK_FILE)],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 text=True)
        try:
            self.assertEqual(child.stdout.readline().strip(), "locked")
            with self.assertRaises(gs.SyncBusyError):
                self.sync()
        finally:
            child.stdin.close()
            child.wait(timeout=10)
            child.stdout.close()

    def test_dry_run_does_not_need_the_lock(self):
        self.api.add("not_a", "2026-11-01T09:00:00Z")
        with gs.sync_lock():
            self.assertEqual(self.sync(dry_run=True)["created"], 1)

    def test_state_write_is_atomic_and_private(self):
        gs.save_state({"synced": {"a": {}}})
        self.assertEqual(stat.S_IMODE(gs.STATE_FILE.stat().st_mode), 0o600)
        with mock.patch("os.replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                gs.save_state({"synced": {"b": {}}})
        self.assertEqual(gs.load_state(), {"synced": {"a": {}}})
        leftovers = [p.name for p in self.dir.iterdir() if p.suffix == ".tmp"]
        self.assertEqual(leftovers, [])

    def test_concurrent_writers_never_tear_the_file(self):
        def writer(tag):
            for i in range(40):
                gs.save_state({"synced": {}, "writer": tag, "i": i})
        threads = [threading.Thread(target=writer, args=(t,)) for t in "ab"]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(gs.load_state()["i"], 39)
        self.assertEqual([p for p in self.dir.iterdir()
                          if p.suffix == ".tmp"], [])


# ------------------------------------------------ fix 6: permissions


class PermissionTests(SyncHarness):
    def test_existing_v1_install_is_tightened(self):
        self.dir.chmod(0o755)
        for name in ("state.json", "sync.log", "launchd.out.log"):
            (self.dir / name).write_text("{}" if name == "state.json" else "")
            (self.dir / name).chmod(0o644)
        self.sync()
        self.assertEqual(stat.S_IMODE(self.dir.stat().st_mode), 0o700)
        for name in ("state.json", "sync.log", "launchd.out.log", "api_key"):
            self.assertEqual(stat.S_IMODE((self.dir / name).stat().st_mode),
                             0o600, name)

    def test_symlinks_are_not_followed(self):
        outside = self.dir.parent / "elsewhere.txt"
        outside.write_text("x")
        outside.chmod(0o644)
        (self.dir / "sync.log").symlink_to(outside)
        gs.tighten_permissions(self.dir)
        self.assertEqual(stat.S_IMODE(outside.stat().st_mode), 0o644)

    def test_new_files_are_owner_only(self):
        gs.log("hello")
        gs.save_config(gs.load_config())
        with gs.sync_lock():
            pass
        for name in ("sync.log", "config.json", "sync.lock"):
            self.assertEqual(stat.S_IMODE((self.dir / name).stat().st_mode),
                             0o600, name)


# ------------------------------------- fix 10: small hardening items


class SmallHardeningTests(SyncHarness):
    def test_title_newlines_cannot_forge_log_lines(self):
        self.api.add("not_a", "2026-11-01T09:00:00Z")
        self.api.notes["not_a"]["title"] = (
            "Standup\n1999-01-01T00:00:00  Created: 'fake'  [not_fake]")
        self.sync()
        lines = gs.LOG_FILE.read_text().splitlines()
        self.assertTrue(any("Standup | 1999" in ln for ln in lines))
        self.assertFalse(any(ln.startswith("1999-01-01") for ln in lines))

    def test_one_line(self):
        self.assertEqual(gs.one_line("a\r\nb c\n"), "a | b | c")



# ---------------------------------------- fixes 3 + 4: AppleScript layer


class NoteIdQuotingTests(unittest.TestCase):
    def test_note_id_stays_one_path_segment(self):
        with mock.patch.object(gs, "api_get", return_value={}) as api_get:
            gs.fetch_note_detail("../a/b?x", "grn_test")
        self.assertEqual(api_get.call_args[0][0], "/notes/..%2Fa%2Fb%3Fx")


class AppleScriptLayerTests(unittest.TestCase):
    def run_with_output(self, stdout: bytes):
        done = subprocess.CompletedProcess([], 0, stdout=stdout, stderr=b"")
        return mock.patch("subprocess.run", return_value=done)

    def test_reply_keeps_body_exact(self):
        out = "@@OK@@\n2026-11-28T100\n0\n<div>a\r\nb</div>  \n@@END@@"
        status, snap = gs.parse_note_reply(out)
        self.assertEqual(status, "ok")
        self.assertEqual(snap, gs.NoteSnapshot("<div>a\r\nb</div>  ",
                                               "2026-11-28T100", "0"))

    def test_reply_statuses(self):
        for out, want in (("@@NONE@@", ("none", None)),
                          ("@@MULTI@@", ("multi", None)),
                          ("@@CHANGED@@", ("changed", None)),
                          ("@@CREATED@@", ("ok", None)),
                          ("@@OK@@\ntruncated", ("ok", None)),
                          ("something else", ("multi", None))):
            self.assertEqual(gs.parse_note_reply(out), want, out)

    def test_cr_line_endings_survive_osascript(self):
        raw = "@@OK@@\nm\n0\nline1\r\nline2\n@@END@@\n".encode()
        with self.run_with_output(raw):
            status, snap = gs.get_note_state("not_a", "rev")
        self.assertEqual(snap.body, "line1\r\nline2")

    def test_compare_and_set_passes_everything_via_argv(self):
        expected = gs.NoteSnapshot('body "quoted" & end tell', "m", "0")
        with self.run_with_output(b"@@CHANGED@@\n") as run:
            status, _ = gs.set_note_body_if_unchanged(
                "not_a", "rev1", expected, "<div>new</div>")
        self.assertEqual(status, "changed")
        cmd = run.call_args[0][0]
        self.assertEqual(cmd[:3], ["osascript", "-e",
                                   gs.SET_NOTE_BODY_IF_UNCHANGED_SCRIPT])
        self.assertEqual(cmd[3:], ["iCloud", "Granola", "granola-id: not_a",
                                   "granola-rev: rev1", "m", "0",
                                   'body "quoted" & end tell',
                                   "<div>new</div>"])

    def test_scripts_take_values_only_from_argv(self):
        for script in (gs.CREATE_NOTE_SCRIPT, gs.GET_NOTE_STATE_SCRIPT,
                       gs.SET_NOTE_BODY_IF_UNCHANGED_SCRIPT):
            self.assertIn("on run argv", script)
            self.assertNotIn("{", script.replace("{body:", ""))
        self.assertIn("considering case", gs.SET_NOTE_BODY_IF_UNCHANGED_SCRIPT)


# ------------------------------------------ fix 7: no redirect following


class _Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.server.seen.append(dict(self.headers))
        self.server.respond(self)


class _QuietServer(http.server.ThreadingHTTPServer):
    def server_bind(self):
        # Skip HTTPServer's reverse-DNS getfqdn(), which can stall for
        # many seconds on machines without working DNS.
        socketserver.TCPServer.server_bind(self)
        self.server_name = "127.0.0.1"
        self.server_port = self.server_address[1]


class LocalServer:
    def __init__(self, respond):
        self.httpd = _QuietServer(("127.0.0.1", 0), _Handler)
        self.httpd.seen = []
        self.httpd.respond = respond
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       kwargs={"poll_interval": 0.05},
                                       daemon=True)
        self.thread.start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.httpd.server_address[1]}"

    @property
    def seen(self):
        return self.httpd.seen

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class RedirectTests(unittest.TestCase):
    def serve(self, respond):
        server = LocalServer(respond)
        self.addCleanup(server.close)
        return server

    def test_redirect_is_refused_and_key_never_leaves(self):
        thief = self.serve(lambda h: (h.send_response(200), h.end_headers()))
        for code in (301, 302, 303, 307):
            def redirect(h, code=code):
                h.send_response(code)
                h.send_header("Location", f"{thief.url}/steal")
                h.send_header("Content-Length", "0")
                h.end_headers()
            api = self.serve(redirect)
            with mock.patch.object(gs, "API_BASE", api.url):
                with self.assertRaises(gs.SyncError) as ctx:
                    gs.api_get("/notes", {}, "grn_secret")
            self.assertIn("redirect", str(ctx.exception))
            self.assertEqual(api.seen[0].get("Authorization"),
                             "Bearer grn_secret")
        self.assertEqual(thief.seen, [])

    def test_oversized_response_is_refused(self):
        def big(h):
            body = b'{"notes": []}' + b" " * 200
            h.send_response(200)
            h.send_header("Content-Length", str(len(body)))
            h.end_headers()
            h.wfile.write(body)
        api = self.serve(big)
        with mock.patch.object(gs, "API_BASE", api.url), \
                mock.patch.object(gs, "MAX_RESPONSE_BYTES", 100):
            with self.assertRaises(gs.SyncError) as ctx:
                gs.api_get("/notes", {}, "grn_test")
        self.assertIn("refused", str(ctx.exception))

    def test_normal_response_still_works(self):
        def ok(h):
            body = b'{"notes": [], "hasMore": false}'
            h.send_response(200)
            h.send_header("Content-Length", str(len(body)))
            h.end_headers()
            h.wfile.write(body)
        api = self.serve(ok)
        with mock.patch.object(gs, "API_BASE", api.url):
            self.assertEqual(gs.api_get("/notes", {}, "grn_test"),
                             {"notes": [], "hasMore": False})


if __name__ == "__main__":
    unittest.main()
