"""
windows.py - named game windows ("Storm", "Death", ...) for multi-window (dual-box) macros.

A macro refers to windows by a name you choose. Before playing, each name is bound to one real window by
clicking on it. The binding uses the window's handle (HWND), which is unique per open window, so two windows
with the same title and program (two copies of the same game) are never confused.

Used by
  * the "Focus window" step      - bring the bound window to the front
  * the "Window" search region   - image / text searches only look inside that window

All rectangles are physical desktop pixels (main.py makes the process per-monitor DPI aware), the same space
as mss / pynput.
"""
from __future__ import annotations

import sys
import time
from dataclasses import dataclass


class WindowError(Exception):
    pass


@dataclass
class WinInfo:
    hwnd: int
    title: str
    process: str
    rect: tuple[int, int, int, int]       # x, y, w, h (visible frame)

    def label(self) -> str:
        x, y, w, h = self.rect
        proc = f"  [{self.process}]" if self.process else ""
        return f"\"{self.title or '(no title)'}\"{proc}  {w}×{h} at ({x}, {y})  · id {self.hwnd}"


# --------------------------------------------------------------------------- #
#  Which window did the user mean? (skip overlays that cover the screen)
# --------------------------------------------------------------------------- #
WS_EX_TRANSPARENT = 0x20          # click-through
WS_EX_TOOLWINDOW = 0x80           # not a taskbar / Alt+Tab window
WS_EX_APPWINDOW = 0x40000
WS_EX_NOACTIVATE = 0x08000000     # can never become the active window
# Overlays drawn over games in their own always-on-top window. Most are also caught by their window style;
# these names are a second line of defence.
SHELL_CLASSES = {"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"}   # desktop and taskbar
OVERLAY_CLASSES = {"cef-osc-widget"}                       # NVIDIA GeForce Experience / NVIDIA App overlay
OVERLAY_PROCESSES = {"nvidia share.exe", "nvidia overlay.exe", "nvcontainer.exe", "gamebar.exe",
                     "gamebarftserver.exe", "xboxgamebarwidgets.exe", "medal.exe", "overwolf.exe",
                     "rtss.exe", "msiafterburner.exe"}


def overlay_reason(c: dict) -> str | None:
    """Why a window under the click is not a real program window (None = it is one).
    c: {exstyle, cls, exe, alpha (0-255 or None)}."""
    ex = int(c.get("exstyle", 0))
    if str(c.get("cls", "")).lower() in OVERLAY_CLASSES or str(c.get("exe", "")).lower() in OVERLAY_PROCESSES:
        return "overlay"
    if ex & WS_EX_TRANSPARENT:
        return "click-through overlay"
    if c.get("alpha") == 0:
        return "invisible"
    if ex & (WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE) and not ex & WS_EX_APPWINDOW:
        return "tool / overlay window"
    return None


def choose_window(cands: list[dict]) -> tuple[int, list[str]]:
    """cands: windows under the click, front to back. Returns (hwnd of the first real program window or 0,
    descriptions of the overlays skipped on the way)."""
    skipped = []
    for c in cands:
        why = overlay_reason(c)
        if why is None:
            return int(c["hwnd"]), skipped
        skipped.append(f"{c.get('exe') or c.get('cls') or c['hwnd']} ({why})")
    return 0, skipped


# --------------------------------------------------------------------------- #
#  Platform backend
# --------------------------------------------------------------------------- #
class _WinBackend:
    def __init__(self):
        import ctypes
        from ctypes import wintypes
        self.ct = ctypes
        self.wt = wintypes
        self.u32 = ctypes.windll.user32
        self.k32 = ctypes.windll.kernel32
        try:
            self.dwm = ctypes.windll.dwmapi
        except OSError:
            self.dwm = None
        self.u32.WindowFromPoint.restype = wintypes.HWND
        self.u32.WindowFromPoint.argtypes = [wintypes.POINT]
        self.u32.GetAncestor.restype = wintypes.HWND
        self.u32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        self.u32.GetForegroundWindow.restype = wintypes.HWND

    def window_at(self, x: int, y: int) -> int:
        """Top-most program window under (x, y). Skipped: Macro Studio's own windows (which may be on top while
        you pick), hidden / cloaked windows, and overlays that cover the screen (NVIDIA, Game Bar, ...)."""
        ct, wt, u = self.ct, self.wt, self.u32
        own = self.k32.GetCurrentProcessId()
        found = []
        u.GetWindowLongW.restype = ct.c_long
        proto = ct.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

        def cb(h, _):
            if not u.IsWindowVisible(h) or u.IsIconic(h):
                return True
            pid = wt.DWORD()
            u.GetWindowThreadProcessId(h, ct.byref(pid))
            if pid.value == own:
                return True
            if self.dwm is not None:
                cloaked = wt.DWORD()
                if self.dwm.DwmGetWindowAttribute(h, 14, ct.byref(cloaked), ct.sizeof(cloaked)) == 0 and cloaked.value:
                    return True
            hv = int(h)
            rx, ry, rw, rh = self.rect(hv)
            if rw > 1 and rh > 1 and rx <= x < rx + rw and ry <= y < ry + rh:
                try:
                    found.append(self._candidate(hv))
                except Exception:   # a window that vanished mid-scan: judge it by nothing but its handle
                    found.append({"hwnd": hv})
            return len(found) < 40
        u.EnumWindows(proto(cb), 0)             # top-level windows, front to back
        hwnd, self.last_skipped = choose_window(found)
        if hwnd:
            root = u.GetAncestor(wt.HWND(hwnd), 3)      # GA_ROOTOWNER: a game's popup -> the game window
            if root and u.IsWindowVisible(root) and not u.IsIconic(root):
                hwnd = int(root)
        return hwnd

    def list_windows(self) -> list[dict]:
        """Program windows, front to back: what the window picker outlines and lists. Skipped: Macro Studio's own
        windows, hidden / cloaked windows, overlays, the desktop and taskbar, and popups owned by another window."""
        ct, wt, u = self.ct, self.wt, self.u32
        own = self.k32.GetCurrentProcessId()
        out = []
        u.GetWindowLongW.restype = ct.c_long
        u.GetWindow.restype = wt.HWND
        proto = ct.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

        def cb(h, _):
            if not u.IsWindowVisible(h):
                return True
            pid = wt.DWORD()
            u.GetWindowThreadProcessId(h, ct.byref(pid))
            if pid.value == own:
                return True
            if self.dwm is not None:
                cloaked = wt.DWORD()
                if self.dwm.DwmGetWindowAttribute(h, 14, ct.byref(cloaked), ct.sizeof(cloaked)) == 0 and cloaked.value:
                    return True
            hv = int(h)
            try:
                c = self._candidate(hv)
                if overlay_reason(c) or c.get("cls") in SHELL_CLASSES:
                    return True
                owner = u.GetWindow(h, 4)                     # GW_OWNER: a popup of another window
                if owner and u.IsWindowVisible(owner) and not c["exstyle"] & WS_EX_APPWINDOW:
                    return True
                title = self.title(hv)
                rect = self.rect(hv)
                mini = bool(u.IsIconic(h))
                if not title.strip() or (not mini and (rect[2] < 40 or rect[3] < 30)):
                    return True
                out.append({"hwnd": hv, "title": title, "exe": c.get("exe", ""), "process": self.process(hv),
                            "rect": rect, "minimized": mini})
            except Exception:       # vanished mid-scan
                pass
            return len(out) < 200
        u.EnumWindows(proto(cb), 0)
        return out

    def _candidate(self, hv: int) -> dict:
        ct, wt, u = self.ct, self.wt, self.u32
        h = wt.HWND(hv)
        cls = ct.create_unicode_buffer(256)
        u.GetClassNameW(h, cls, 256)
        alpha = None
        key, a, flags = wt.DWORD(), ct.c_ubyte(), wt.DWORD()
        if u.GetLayeredWindowAttributes(h, ct.byref(key), ct.byref(a), ct.byref(flags)) and flags.value & 2:
            alpha = a.value                                 # LWA_ALPHA
        return {"hwnd": hv, "exstyle": u.GetWindowLongW(h, -20) & 0xFFFFFFFF, "cls": cls.value,
                "exe": self.process(hv).split(" pid ")[0], "alpha": alpha}

    def exists(self, hwnd: int) -> bool:
        return bool(hwnd) and bool(self.u32.IsWindow(self.wt.HWND(hwnd)))

    def title(self, hwnd: int) -> str:
        n = self.u32.GetWindowTextLengthW(self.wt.HWND(hwnd))
        buf = self.ct.create_unicode_buffer(n + 1)
        self.u32.GetWindowTextW(self.wt.HWND(hwnd), buf, n + 1)
        return buf.value

    def process(self, hwnd: int) -> str:
        pid = self.wt.DWORD()
        self.u32.GetWindowThreadProcessId(self.wt.HWND(hwnd), self.ct.byref(pid))
        h = self.k32.OpenProcess(0x1000, False, pid.value)      # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return f"pid {pid.value}"
        try:
            buf = self.ct.create_unicode_buffer(1024)
            size = self.wt.DWORD(1024)
            if self.k32.QueryFullProcessImageNameW(h, 0, buf, self.ct.byref(size)):
                return buf.value.replace("/", "\\").split("\\")[-1] + f" pid {pid.value}"
            return f"pid {pid.value}"
        finally:
            self.k32.CloseHandle(h)

    def rect(self, hwnd: int) -> tuple[int, int, int, int]:
        r = self.wt.RECT()
        ok = False
        if self.dwm is not None:           # visible frame, without the invisible resize borders of Windows 10/11
            ok = self.dwm.DwmGetWindowAttribute(self.wt.HWND(hwnd), 9, self.ct.byref(r), self.ct.sizeof(r)) == 0
        if not ok:
            self.u32.GetWindowRect(self.wt.HWND(hwnd), self.ct.byref(r))
        return r.left, r.top, r.right - r.left, r.bottom - r.top

    def minimized(self, hwnd: int) -> bool:
        return bool(self.u32.IsIconic(self.wt.HWND(hwnd)))

    def focus(self, hwnd: int) -> bool:
        u = self.u32
        h = self.wt.HWND(hwnd)
        if u.IsIconic(h):
            u.ShowWindow(h, 9)                              # SW_RESTORE
        if u.GetForegroundWindow() == hwnd:
            return True
        u.SetForegroundWindow(h)
        if u.GetForegroundWindow() != hwnd:
            # Windows only lets the program that has the latest input steal the focus: a harmless Alt tap counts
            u.keybd_event(0x12, 0, 0, 0)
            u.keybd_event(0x12, 0, 2, 0)
            u.SetForegroundWindow(h)
        if u.GetForegroundWindow() != hwnd:
            fg = u.GetForegroundWindow()
            cur = self.k32.GetCurrentThreadId()
            other = u.GetWindowThreadProcessId(fg, None) if fg else 0
            if other and other != cur:
                u.AttachThreadInput(cur, other, True)
            u.BringWindowToTop(h)
            u.SetForegroundWindow(h)
            if other and other != cur:
                u.AttachThreadInput(cur, other, False)
        return u.GetForegroundWindow() == hwnd


class _NoBackend:
    def _no(self, *a, **k):
        raise WindowError("Window steps only work on Windows")
    window_at = exists = title = process = rect = minimized = focus = list_windows = _no


_backend = None


def backend():
    global _backend
    if _backend is None:
        _backend = _WinBackend() if sys.platform == "win32" else _NoBackend()
    return _backend


def set_backend(b) -> None:
    """Tests: plug in a fake window system."""
    global _backend
    _backend = b


# --------------------------------------------------------------------------- #
#  Name -> window bindings (shared by the whole app: engine, Test buttons, Auto-Find)
# --------------------------------------------------------------------------- #
BOUND: dict[str, int] = {}


def info(hwnd: int) -> WinInfo:
    b = backend()
    return WinInfo(hwnd, b.title(hwnd), b.process(hwnd), b.rect(hwnd))


def window_at(x: int, y: int) -> int:
    return backend().window_at(x, y)


def list_windows() -> list[dict]:
    """Program windows front to back: {hwnd, title, exe, process, rect (x, y, w, h), minimized}."""
    return backend().list_windows()


def last_skipped() -> list[str]:
    """Overlays the last window_at() looked through (shown in the Choose windows dialog)."""
    return list(getattr(backend(), "last_skipped", []) or [])


def bind(name: str, hwnd: int) -> None:
    BOUND[name] = int(hwnd)


def is_bound(name: str) -> bool:
    h = BOUND.get(name)
    return bool(h) and backend().exists(h)


def hwnd_for(name: str) -> int:
    h = BOUND.get(name)
    if not h:
        raise WindowError(f"Window \"{name}\" has not been chosen - press Play and pick it")
    if not backend().exists(h):
        raise WindowError(f"Window \"{name}\" was closed - press Play and pick it again")
    return h


def rect(name: str) -> tuple[int, int, int, int]:
    h = hwnd_for(name)
    b = backend()
    if b.minimized(h):
        raise WindowError(f"Window \"{name}\" is minimized")
    return b.rect(h)


def focus(name: str, retries: int = 3) -> bool:
    h = hwnd_for(name)
    for _ in range(retries):
        if backend().focus(h):
            return True
        time.sleep(0.05)
    return False


def describe(name: str) -> str:
    if not BOUND.get(name):
        return "not chosen yet"
    try:
        return info(hwnd_for(name)).label()
    except WindowError as e:
        return str(e)
