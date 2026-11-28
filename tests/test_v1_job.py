"""Unit tests for app/v1_job.py (switching off the legacy launchd job).

launchctl is replaced by a scripted fake, so these run anywhere.
"""

import plistlib
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))

import v1_job  # noqa: E402

LABEL = "com.stevepettit.granola-sync"

PRINT_DISABLED_MODERN = f'''\tdisabled services = {{
\t\t"com.docker.helper" => enabled
\t\t"{LABEL}" => disabled
\t}}
'''
PRINT_DISABLED_LEGACY = f'''disabled services = {{
\t"{LABEL}" => true
}}
'''


class FakeLaunchctl:
    """Plays launchd: tracks whether the job is loaded / disabled and
    records every command. `stuck=True` simulates commands that report
    success-ish but change nothing (the bug seen in July)."""

    def __init__(self, loaded=True, disabled=False, stuck=False,
                 legacy_output=False):
        self.loaded, self.disabled = loaded, disabled
        self.stuck, self.legacy_output = stuck, legacy_output
        self.calls = []

    def __call__(self, cmd, **kwargs):
        self.calls.append(cmd)
        verb = cmd[1]
        rc, out, err = 0, "", ""
        if verb == "bootout":
            if not self.loaded:
                rc, err = 5, "Boot-out failed: 5: Input/output error"
            elif not self.stuck:
                self.loaded = False
        elif verb == "disable":
            if not self.stuck:
                self.disabled = True
        elif verb == "print":
            rc = 0 if self.loaded else 113
        elif verb == "print-disabled":
            if self.disabled:
                out = (PRINT_DISABLED_LEGACY if self.legacy_output
                       else PRINT_DISABLED_MODERN)
            else:
                out = '\tdisabled services = {\n\t\t"other" => disabled\n\t}\n'
        return subprocess.CompletedProcess(cmd, rc, stdout=out, stderr=err)


class V1JobTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.plist = Path(tmp.name) / f"{LABEL}.plist"
        with open(self.plist, "wb") as f:
            plistlib.dump({"Label": LABEL,
                           "ProgramArguments": ["/usr/bin/python3", "x.py"]}, f)

    def test_label_read_from_plist(self):
        self.assertEqual(v1_job.job_label(self.plist), LABEL)

    def test_label_falls_back_to_file_name(self):
        self.plist.write_text("not a plist")
        self.assertEqual(v1_job.job_label(self.plist), LABEL)

    def test_parse_disabled_both_formats(self):
        self.assertTrue(v1_job.parse_disabled(PRINT_DISABLED_MODERN, LABEL))
        self.assertTrue(v1_job.parse_disabled(PRINT_DISABLED_LEGACY, LABEL))
        self.assertFalse(v1_job.parse_disabled(
            f'"{LABEL}" => enabled', LABEL))
        self.assertFalse(v1_job.parse_disabled("", LABEL))
        # A label that merely starts the same way doesn't count.
        self.assertFalse(v1_job.parse_disabled(
            f'"{LABEL}.helper" => disabled', LABEL))

    def test_turn_off_success_is_verified(self):
        fake = FakeLaunchctl()
        ok, detail = v1_job.turn_off(self.plist, uid=501, run=fake)
        self.assertTrue(ok, detail)
        verbs = [c[1] for c in fake.calls]
        self.assertEqual(verbs[:2], ["bootout", "disable"])
        self.assertIn(["launchctl", "bootout", "gui/501", str(self.plist)],
                      fake.calls)
        self.assertIn(["launchctl", "disable", f"gui/501/{LABEL}"], fake.calls)
        self.assertIn("print", verbs)  # verified, not assumed

    def test_turn_off_reports_failure_when_nothing_changed(self):
        # July's bug: the command "ran", the app logged success, the job
        # stayed loaded and enabled. Now that must come back as a failure.
        fake = FakeLaunchctl(stuck=True)
        ok, detail = v1_job.turn_off(self.plist, uid=501, run=fake)
        self.assertFalse(ok)
        self.assertIn("now loaded", detail)
        self.assertIn("NOT disabled", detail)

    def test_already_unloaded_job_still_gets_disabled(self):
        fake = FakeLaunchctl(loaded=False, legacy_output=True)
        ok, detail = v1_job.turn_off(self.plist, uid=501, run=fake)
        self.assertTrue(ok, detail)

    def test_is_active(self):
        self.assertTrue(v1_job.is_active(True, True))     # loaded now
        self.assertTrue(v1_job.is_active(False, False))   # reloads at login
        self.assertFalse(v1_job.is_active(False, True))

    def test_job_status(self):
        self.assertEqual(v1_job.job_status(LABEL, 501, FakeLaunchctl()),
                         (True, False))
        self.assertEqual(v1_job.job_status(
            LABEL, 501, FakeLaunchctl(loaded=False, disabled=True)),
            (False, True))

    def test_manual_commands_name_the_job(self):
        text = v1_job.manual_commands(self.plist, uid=501)
        self.assertIn(f"launchctl disable gui/501/{LABEL}", text)
        self.assertIn("launchctl bootout gui/501", text)


if __name__ == "__main__":
    unittest.main()
