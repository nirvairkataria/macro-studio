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
        """Top-most visible window of another program under (x, y). Macro Studio's own windows (which may be
        on top while you pick) and hidden / cloaked windows are skipped."""
        ct, wt, u = self.ct, self.wt, self.u32
        own = self.k32.GetCurrentProcessId()
        found = []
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
                found.append(hv)
                return False
            return True
        u.EnumWindows(proto(cb), 0)             # top-level windows, front to back
        return found[0] if found else 0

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
    window_at = exists = title = process = rect = minimized = focus = _no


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
