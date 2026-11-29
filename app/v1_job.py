"""v1_job.py: find and switch off the legacy v1 launchd job.

The v1 CLI ran from a LaunchAgent plist (daily at 8:00). The app does its
own scheduling, so it offers to turn that job off. Earlier versions ran
`launchctl unload -w`, ignored the result, and logged success anyway; on
current macOS that can fail silently and leave the job loaded and
enabled. This module uses the modern domain-target commands, checks
every result, and only reports success once `launchctl` itself confirms
the job is not loaded AND carries a "disabled" override (so it won't
come back at the next login).

Nothing here touches AppKit, so it's unit-testable anywhere; launchctl
is reached through an injectable `run` callable. The plist file itself
is never deleted or edited.
"""

import os
import plistlib
import re
import subprocess
from pathlib import Path


def job_label(plist_path) -> str:
    """The launchd Label from the plist, or the file name as a fallback
    (v1 plists are named after their label)."""
    try:
        with open(plist_path, "rb") as f:
            label = plistlib.load(f).get("Label")
        if isinstance(label, str) and label.strip():
            return label.strip()
    except Exception:
        pass  # unreadable / not a plist: fall back to the name
    return Path(plist_path).stem


def parse_disabled(print_disabled_output: str, label: str) -> bool:
    """Does `launchctl print-disabled gui/<uid>` say `label` is disabled?
    Handles both output styles: `"label" => disabled` (macOS 11+) and
    `"label" => true` (older)."""
    m = re.search(r'"' + re.escape(label) + r'"\s*=>\s*(\w+)',
                  print_disabled_output or "")
    return bool(m) and m.group(1).lower() in ("disabled", "true")


def _domain(uid=None) -> str:
    return f"gui/{os.getuid() if uid is None else uid}"


def job_status(label: str, uid=None, run=subprocess.run):
    """(loaded, disabled) for the job, as launchctl reports them now."""
    domain = _domain(uid)
    printed = run(["launchctl", "print", f"{domain}/{label}"],
                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    overrides = run(["launchctl", "print-disabled", domain],
                    capture_output=True, text=True)
    loaded = printed.returncode == 0
    disabled = (overrides.returncode == 0
                and parse_disabled(overrides.stdout, label))
    return loaded, disabled


def is_active(loaded: bool, disabled: bool) -> bool:
    """Would the job run? Loaded now, or not disabled (then launchd loads
    it again at the next login)."""
    return loaded or not disabled


def turn_off(plist_path, uid=None, run=subprocess.run):
    """Boot the job out and disable it. Returns (ok, detail): ok only when
    launchctl confirms it's no longer loaded and is disabled; detail is a
    one-line summary for the log either way."""
    plist_path = str(plist_path)
    label = job_label(plist_path)
    domain = _domain(uid)
    # bootout fails harmlessly when the job isn't loaded; the
    # verification below is what decides success.
    boot = run(["launchctl", "bootout", domain, plist_path],
               capture_output=True, text=True)
    dis = run(["launchctl", "disable", f"{domain}/{label}"],
              capture_output=True, text=True)
    loaded, disabled = job_status(label, uid, run)
    ok = not loaded and disabled
    detail = (f"{label}: bootout exit {boot.returncode}, disable exit "
              f"{dis.returncode}; now {'loaded' if loaded else 'not loaded'}"
              f", {'disabled' if disabled else 'NOT disabled'}")
    errors = " ".join(s.strip() for s in (boot.stderr or "", dis.stderr or "")
                      if s and s.strip())
    if errors and not ok:
        detail += f" ({' '.join(errors.split())[:200]})"
    return ok, detail


def manual_commands(plist_path, uid=None) -> str:
    """Terminal commands the user can run if the automatic switch-off
    doesn't take."""
    domain = _domain(uid)
    return (f"launchctl bootout {domain} \"{plist_path}\"\n"
            f"launchctl disable {domain}/{job_label(plist_path)}")
