"""power.py - what to do when playback ends: close the app, lock, log off, sleep, hibernate, shut down, restart."""
from __future__ import annotations

import os
import subprocess
import sys

# (key, menu text, countdown text) - "none" first: the default
ACTIONS = [
    ("none", "Do nothing", ""),
    ("close", "Close Macro Studio", "Closing Macro Studio"),
    ("lock", "Lock the computer", "Locking the computer"),
    ("logoff", "Log off", "Logging off"),
    ("sleep", "Sleep", "Putting the computer to sleep"),
    ("hibernate", "Hibernate", "Hibernating"),
    ("shutdown", "Shut down", "Shutting down"),
    ("restart", "Restart", "Restarting"),
]
LABEL = {k: t for k, t, _ in ACTIONS}
DOING = {k: d for k, _, d in ACTIONS}
COUNTDOWN_S = 30


class PowerError(Exception):
    pass


def _windows(action: str, run):
    import ctypes
    if action == "lock":
        if not ctypes.windll.user32.LockWorkStation():
            raise PowerError("Windows refused to lock the computer")
        return
    if action == "sleep":
        # SetSuspendState(hibernate=False): sleep (rundll32 can't pass the arguments and hibernates instead)
        if not ctypes.windll.powrprof.SetSuspendState(False, False, False):
            raise PowerError("Windows refused to sleep (sleep may be turned off in the power settings)")
        return
    cmd = {"logoff": ["shutdown", "/l"], "hibernate": ["shutdown", "/h"],
           "shutdown": ["shutdown", "/s", "/t", "0"], "restart": ["shutdown", "/r", "/t", "0"]}[action]
    r = run(cmd, capture_output=True, text=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if r.returncode != 0:
        msg = (r.stderr or r.stdout or "").strip()
        raise PowerError(f"'{' '.join(cmd)}' failed" + (f": {msg}" if msg else "")
                         + (" (hibernate may be turned off: run 'powercfg /hibernate on' as administrator)"
                            if action == "hibernate" else ""))


def _other(action: str, run):
    cmd = {"lock": ["loginctl", "lock-session"], "logoff": ["loginctl", "terminate-user", os.environ.get("USER", "")],
           "sleep": ["systemctl", "suspend"], "hibernate": ["systemctl", "hibernate"],
           "shutdown": ["systemctl", "poweroff"], "restart": ["systemctl", "reboot"]}[action]
    if sys.platform == "darwin":
        cmd = {"lock": ["pmset", "displaysleepnow"], "sleep": ["pmset", "sleepnow"],
               "shutdown": ["osascript", "-e", 'tell app "System Events" to shut down'],
               "restart": ["osascript", "-e", 'tell app "System Events" to restart'],
               "logoff": ["osascript", "-e", 'tell app "System Events" to log out'],
               "hibernate": ["pmset", "sleepnow"]}[action]
    try:
        r = run(cmd, capture_output=True, text=True)
    except OSError as e:
        raise PowerError(f"'{cmd[0]}' is not available: {e}") from e
    if r.returncode != 0:
        raise PowerError(f"'{' '.join(cmd)}' failed: {(r.stderr or r.stdout or '').strip()}")


def perform(action: str, run=subprocess.run, platform: str | None = None):
    """Carry out a system action ("close" and "none" are handled by the app). Raises PowerError."""
    if action in ("none", "close"):
        return
    if action not in LABEL:
        raise PowerError(f"Unknown action '{action}'")
    if (platform or sys.platform) == "win32":
        _windows(action, run)
    else:
        _other(action, run)
