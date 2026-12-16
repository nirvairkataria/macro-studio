"""Self-update support.

A copy installed with install/MacroStudio-Setup.bat has a VERSION.json next to main.py (written by the
installer) and an "Update Macro Studio.bat" in the install folder. Checking compares that version with the
newest commit on GitHub. Updating starts the .bat (which downloads the latest installer and swaps the program
files) and closes the app; the installer waits for it to exit and starts it again afterwards.
Macros and settings live outside the program folder, so they are never touched.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import urllib.request
from dataclasses import dataclass, field

REPO = "nirvairkataria/macro-studio"
APP_DIR = os.path.dirname(os.path.abspath(__file__))
SETUP_URL = f"https://github.com/{REPO}/raw/main/install/MacroStudio-Setup.bat"
_UA = {"User-Agent": "MacroStudio-updater", "Accept": "application/vnd.github+json"}


class UpdateError(Exception):
    pass


@dataclass
class UpdateInfo:
    managed: bool                     # installed by the setup script (can update itself)
    current: str = ""                 # installed commit sha ("" if unknown)
    latest: str = ""
    latest_message: str = ""
    latest_date: str = ""
    changes: list = field(default_factory=list)    # first lines of commit messages since `current`
    root: str = ""
    is_git: bool = False

    @property
    def available(self) -> bool:
        return bool(self.latest) and self.latest != self.current


def installed(app_dir: str = APP_DIR) -> dict | None:
    try:
        with open(os.path.join(app_dir, "VERSION.json"), encoding="utf-8-sig") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def _get(url: str, timeout: float = 8.0):
    req = urllib.request.Request(url, headers=_UA)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception as e:  # noqa: BLE001 - any network problem means "couldn't check"
        raise UpdateError(f"Couldn't reach GitHub: {e}") from e


def check(app_dir: str = APP_DIR, ref: str = "main") -> UpdateInfo:
    inst = installed(app_dir)
    info = UpdateInfo(managed=inst is not None, current=(inst or {}).get("sha", ""),
                      root=(inst or {}).get("root", os.path.dirname(app_dir)),
                      is_git=os.path.isdir(os.path.join(app_dir, ".git")))
    c = _get(f"https://api.github.com/repos/{REPO}/commits/{ref}")
    info.latest = c.get("sha", "")
    msg = (c.get("commit", {}) or {}).get("message", "")
    info.latest_message = msg.splitlines()[0] if msg else ""
    info.latest_date = ((c.get("commit", {}) or {}).get("committer", {}) or {}).get("date", "")
    if info.available and info.current and len(info.current) == 40:
        try:
            cmp = _get(f"https://api.github.com/repos/{REPO}/compare/{info.current}...{info.latest}")
            info.changes = [(x.get("commit", {}).get("message", "") or "").splitlines()[0]
                            for x in cmp.get("commits", [])][::-1][:20]
        except UpdateError:
            pass
    if info.available and not info.changes and info.latest_message:
        info.changes = [info.latest_message]
    return info


def updater_script(info: UpdateInfo) -> str | None:
    for p in (os.path.join(info.root, "Update Macro Studio.bat"),
              os.path.join(APP_DIR, "install", "MacroStudio-Setup.bat")):
        if os.path.exists(p):
            return p
    return None


def start_update(info: UpdateInfo) -> None:
    """Launch the updater in its own window. The caller must quit the app right after this."""
    bat = updater_script(info)
    if not bat or sys.platform != "win32":
        raise UpdateError("The updater isn't available in this copy - run MacroStudio-Setup.bat instead.")
    flags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0x10)
    subprocess.Popen(["cmd", "/c", bat, "-WaitPid", str(os.getpid()), "-Relaunch"],
                     cwd=os.path.dirname(bat), creationflags=flags, close_fds=True)


def start_ocr_install(app_dir: str = APP_DIR) -> None:
    """Open a console that installs / repairs text recognition (pytesseract + Tesseract OCR).
    Only for a copy installed by the installer; the app can keep running."""
    inst = installed(app_dir)
    if inst is None or sys.platform != "win32":
        raise UpdateError("unmanaged")
    info = UpdateInfo(managed=True, current=inst.get("sha", ""),
                      root=inst.get("root", os.path.dirname(app_dir)), is_git=False)
    bat = updater_script(info)
    if not bat:
        raise UpdateError("The installer script is missing - run MacroStudio-Setup.bat again.")
    flags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0x10)
    subprocess.Popen(["cmd", "/c", bat, "-OcrOnly", "-Ocr", "yes"],
                     cwd=os.path.dirname(bat), creationflags=flags, close_fds=True)


def default_macro_dir() -> str:
    """Documents\\Macro Studio - where the installer puts (and updates never touch) your macros."""
    docs = os.path.join(os.path.expanduser("~"), "Documents")
    if sys.platform == "win32":
        try:
            import ctypes.wintypes
            buf = ctypes.create_unicode_buffer(ctypes.wintypes.MAX_PATH)
            if ctypes.windll.shell32.SHGetFolderPathW(None, 5, None, 0, buf) == 0:   # CSIDL_PERSONAL
                docs = buf.value
        except Exception:  # noqa: BLE001
            pass
    path = os.path.join(docs, "Macro Studio")
    try:
        os.makedirs(path, exist_ok=True)
    except OSError:
        return os.path.expanduser("~")
    return path
