"""
hotkeys.py - key-name normalisation shared by recorder / engine, and the global
hotkey listener (pynput) that drives Record / Play / Pause / Stop / Step.

Canonical key names follow pyautogui / pydirectinput naming:
    a b c 1 2 ; [ ...   enter esc space tab backspace delete insert home end
    pageup pagedown up down left right shift ctrl alt win shiftright ctrlright
    altright capslock numlock printscreen scrolllock pause apps f1..f24 num0..num9
"""
from __future__ import annotations

import sys
import threading

from PySide6.QtCore import QObject, Signal

MODIFIERS = {"ctrl", "shift", "alt", "win"}
MOD_ALIASES = {
    "ctrl": "ctrl", "ctrlleft": "ctrl", "ctrlright": "ctrl", "control": "ctrl",
    "shift": "shift", "shiftleft": "shift", "shiftright": "shift",
    "alt": "alt", "altleft": "alt", "altright": "alt", "altgr": "alt",
    "win": "win", "winleft": "win", "winright": "win", "cmd": "win", "super": "win",
}

_PYNPUT_TO_CANON = {
    "alt": "alt", "alt_l": "alt", "alt_r": "altright", "alt_gr": "altright",
    "ctrl": "ctrl", "ctrl_l": "ctrl", "ctrl_r": "ctrlright",
    "shift": "shift", "shift_l": "shift", "shift_r": "shiftright",
    "cmd": "win", "cmd_l": "win", "cmd_r": "winright",
    "backspace": "backspace", "caps_lock": "capslock", "delete": "delete", "down": "down",
    "end": "end", "enter": "enter", "esc": "esc", "home": "home", "left": "left",
    "page_down": "pagedown", "page_up": "pageup", "right": "right", "space": "space",
    "tab": "tab", "up": "up", "insert": "insert", "menu": "apps", "num_lock": "numlock",
    "pause": "pause", "print_screen": "printscreen", "scroll_lock": "scrolllock",
    "media_play_pause": "playpause", "media_volume_mute": "volumemute",
    "media_volume_down": "volumedown", "media_volume_up": "volumeup",
    "media_previous": "prevtrack", "media_next": "nexttrack",
}
_CANON_TO_PYNPUT = {v: k for k, v in _PYNPUT_TO_CANON.items()}
_CANON_TO_PYNPUT.update({"alt": "alt_l", "ctrl": "ctrl_l", "shift": "shift_l", "win": "cmd",
                         "altleft": "alt_l", "ctrlleft": "ctrl_l", "shiftleft": "shift_l",
                         "winleft": "cmd_l"})
KEY_ALIASES = {
    "return": "enter", "escape": "esc", "del": "delete", "ins": "insert", "pgup": "pageup",
    "pgdn": "pagedown", "page_up": "pageup", "page_down": "pagedown", "control": "ctrl",
    "spacebar": "space", "bksp": "backspace", "back": "backspace", "caps": "capslock",
    "arrowup": "up", "arrowdown": "down", "arrowleft": "left", "arrowright": "right",
    "cmd": "win", "super": "win", "windows": "win", "prtsc": "printscreen", "menu": "apps",
}
_OEM_VK = {0xBA: ";", 0xBB: "=", 0xBC: ",", 0xBD: "-", 0xBE: ".", 0xBF: "/", 0xC0: "`",
           0xDB: "[", 0xDC: "\\", 0xDD: "]", 0xDE: "'"}

COMMON_KEYS = (["enter", "esc", "space", "tab", "backspace", "delete", "insert", "home", "end",
                "pageup", "pagedown", "up", "down", "left", "right", "shift", "ctrl", "alt", "win",
                "capslock", "printscreen", "pause"] +
               [f"f{i}" for i in range(1, 13)] + list("abcdefghijklmnopqrstuvwxyz0123456789") +
               [f"num{i}" for i in range(10)])


def normalize_key(name: str) -> str:
    n = str(name).strip()
    if len(n) == 1:
        return n.lower()
    n = n.lower().replace(" ", "")
    return KEY_ALIASES.get(n, n)


def pynput_key_to_name(key) -> str | None:
    """pynput Key / KeyCode -> canonical name (layout independent where possible)."""
    if key is None:
        return None
    name = getattr(key, "name", None)
    if name:  # Key enum
        return _PYNPUT_TO_CANON.get(name, name)
    vk = getattr(key, "vk", None)
    if sys.platform == "win32" and vk is not None:
        if 0x30 <= vk <= 0x39 or 0x41 <= vk <= 0x5A:
            return chr(vk).lower()
        if 0x60 <= vk <= 0x69:
            return f"num{vk - 0x60}"
        if 0x70 <= vk <= 0x87:
            return f"f{vk - 0x6F}"
        if vk in _OEM_VK:
            return _OEM_VK[vk]
        mapping = {0x6A: "multiply", 0x6B: "add", 0x6D: "subtract", 0x6E: "decimal", 0x6F: "divide"}
        if vk in mapping:
            return mapping[vk]
    ch = getattr(key, "char", None)
    if ch:
        if len(ch) == 1 and ord(ch) < 32:  # ctrl+letter control codes
            return chr(ord(ch) + 96)
        return ch.lower()
    if vk is not None:
        return f"vk{vk}"
    return None


def name_to_pynput(name: str):
    from pynput.keyboard import Key, KeyCode
    n = normalize_key(name)
    if len(n) == 1:
        return KeyCode.from_char(n)
    if n.startswith("num") and n[3:].isdigit() and sys.platform == "win32":
        return KeyCode.from_vk(0x60 + int(n[3:]))
    if n.startswith("vk") and n[2:].isdigit():
        return KeyCode.from_vk(int(n[2:]))
    pn = _CANON_TO_PYNPUT.get(n, n)
    if hasattr(Key, pn):
        return getattr(Key, pn)
    raise ValueError(f"Unknown key '{name}'")


def parse_combo(text: str) -> tuple[frozenset, str] | None:
    """'ctrl+shift+f12' -> (frozenset({'ctrl','shift'}), 'f12')"""
    if not text:
        return None
    parts = [p for p in str(text).lower().replace(" ", "").split("+") if p]
    if not parts:
        return None
    mods, key = set(), None
    for p in parts:
        p = normalize_key(p)
        if p in MOD_ALIASES and p != parts[-1]:
            mods.add(MOD_ALIASES[p])
        else:
            key = p
    if key is None:
        return None
    if key in MOD_ALIASES:
        key = MOD_ALIASES[key]
    return frozenset(mods), key


def combo_keys(text: str) -> set[str]:
    """All canonical key names involved in a hotkey (used by the recorder to ignore them)."""
    c = parse_combo(text)
    if not c:
        return set()
    return set(c[0]) | {c[1]}


class HotkeyManager(QObject):
    """Global hotkeys via a pynput keyboard listener (works while games have focus)."""
    triggered = Signal(str)

    def __init__(self, bindings: dict[str, str], parent=None):
        super().__init__(parent)
        self._lock = threading.Lock()
        self._bindings: dict[str, tuple] = {}
        self._mods: set[str] = set()
        self._down: set[str] = set()
        self._listener = None
        self.suspended = False
        self.error = ""
        self.set_bindings(bindings)

    def set_bindings(self, bindings: dict[str, str]):
        with self._lock:
            self._bindings = {a: c for a, c in ((a, parse_combo(t)) for a, t in bindings.items()) if c}

    def start(self):
        if self._listener is not None:
            return
        try:
            from pynput import keyboard
            self._listener = keyboard.Listener(on_press=self._on_press, on_release=self._on_release)
            self._listener.daemon = True
            self._listener.start()
        except Exception as e:  # no display / unsupported platform
            self.error = str(e)
            self._listener = None

    def stop(self):
        if self._listener is not None:
            self._listener.stop()
            self._listener = None

    def _on_press(self, key, injected=False):
        name = pynput_key_to_name(key)
        if not name:
            return
        if name in MOD_ALIASES:
            self._mods.add(MOD_ALIASES[name])
            return
        if name in self._down:      # auto-repeat
            return
        self._down.add(name)
        if self.suspended or injected:
            return
        mods = frozenset(self._mods)
        with self._lock:
            hits = [a for a, (m, k) in self._bindings.items() if k == name and m == mods]
        for a in hits:
            self.triggered.emit(a)

    def _on_release(self, key, injected=False):
        name = pynput_key_to_name(key)
        if not name:
            return
        if name in MOD_ALIASES:
            self._mods.discard(MOD_ALIASES[name])
        self._down.discard(name)
