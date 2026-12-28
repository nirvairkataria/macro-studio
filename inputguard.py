"""
inputguard.py - stop playback when YOU use the mouse or keyboard.

The macro's own input is told apart from yours in two ways:
  * Windows marks input made by programs (SendInput / pydirectinput) as "injected"; pynput passes that on.
  * As a fallback (older pynput, other systems, games that move the pointer themselves) the InputBackend reports
    every move / click / key it makes to OWN, and anything within a short moment of that is ignored.

The hook callbacks only do cheap arithmetic and emit a signal; the main window decides (ignores clicks on Macro
Studio's own windows, the stop / pause hotkeys, a paused macro...).
"""
from __future__ import annotations

import math
import threading
import time

from PySide6.QtCore import QObject, Signal

OWN_WINDOW_S = 0.15        # input within this long after the macro's own is treated as the macro's


class _Own:
    """What the macro itself did last (written by engine.InputBackend)."""

    def __init__(self):
        self.move_t = 0.0
        self.pos = (0, 0)
        self.button_t = 0.0
        self.key_t = 0.0
        self.buttons_held = 0

    def moved(self, x, y):
        self.pos = (int(x), int(y))
        self.move_t = time.perf_counter()

    def button(self, held_delta=0):
        self.button_t = time.perf_counter()
        self.buttons_held = max(0, self.buttons_held + held_delta)

    def key(self):
        self.key_t = time.perf_counter()

    def reset(self):
        self.buttons_held = 0


OWN = _Own()


class InputGuard(QObject):
    """tripped(kind, detail): kind is 'move', 'click' or 'key'. Emitted from a hook thread (queued to the GUI)."""
    tripped = Signal(str, str, int, int)

    def __init__(self, move=False, click=False, keys=False, move_px=40, grace_ms=1000, ignore_keys=(),
                 parent=None):
        super().__init__(parent)
        self.watch_move, self.watch_click, self.watch_keys = bool(move), bool(click), bool(keys)
        self.move_px = max(1, int(move_px))
        self.grace_s = max(0, int(grace_ms)) / 1000.0
        self.ignore_keys = {str(k).lower() for k in ignore_keys}
        self.active = False
        self._armed_at = 0.0
        self._anchor = None
        self._anchor_t = 0.0
        self._fired = False
        self._lock = threading.Lock()
        self._ml = self._kl = None
        self.error = ""

    @property
    def any(self) -> bool:
        return self.watch_move or self.watch_click or self.watch_keys

    def start(self):
        if not self.any:
            return
        try:
            from pynput import keyboard, mouse
            if self.watch_move or self.watch_click:
                self._ml = mouse.Listener(on_move=self._on_move if self.watch_move else None,
                                          on_click=self._on_click if self.watch_click else None,
                                          on_scroll=self._on_scroll if self.watch_click else None)
                self._ml.daemon = True
                self._ml.start()
            if self.watch_keys:
                self._kl = keyboard.Listener(on_press=self._on_key)
                self._kl.daemon = True
                self._kl.start()
        except Exception as e:      # no display / unsupported platform: playback simply isn't guarded
            self.error = str(e)
        self.arm()

    def stop(self):
        self.active = False
        for l in (self._ml, self._kl):
            try:
                l and l.stop()
            except Exception:
                pass
        self._ml = self._kl = None

    def arm(self):
        """(Re)start watching after the grace period - at Play and when resuming from pause."""
        with self._lock:
            self._armed_at = time.perf_counter() + self.grace_s
            self._anchor = None
            self._fired = False
        self.active = True

    def disarm(self):
        self.active = False

    # ---- hook callbacks (hook threads: keep them cheap) -----------------------
    def _ready(self) -> bool:
        return self.active and not self._fired and time.perf_counter() >= self._armed_at

    def _fire(self, kind, detail, x=0, y=0):
        with self._lock:
            if self._fired:
                return
            self._fired = True
        self.tripped.emit(kind, detail, int(x), int(y))

    def refire(self):
        """The GUI decided to ignore the last event (e.g. a click on Macro Studio itself): keep watching."""
        with self._lock:
            self._fired = False
            self._anchor = None

    def _on_move(self, x, y, injected=False):
        now = time.perf_counter()
        own = injected or now - OWN.move_t < OWN_WINDOW_S or OWN.buttons_held > 0
        if own or not self._ready():
            with self._lock:
                self._anchor, self._anchor_t = (x, y), now
            return
        with self._lock:
            if self._anchor is None or OWN.move_t > self._anchor_t:
                # nothing seen yet, or the macro moved the pointer since (without an event reaching us):
                # measure from where the macro put it
                self._anchor = OWN.pos if OWN.move_t > self._anchor_t else (x, y)
                self._anchor_t = now
            ax, ay = self._anchor
        if math.hypot(x - ax, y - ay) > self.move_px:
            self._fire("move", f"{int(math.hypot(x - ax, y - ay))} px", x, y)

    def _on_click(self, x, y, button, pressed, injected=False):
        if not pressed or injected or not self._ready():
            return
        if time.perf_counter() - OWN.button_t < OWN_WINDOW_S:
            return
        self._fire("click", getattr(button, "name", str(button)), x, y)

    def _on_scroll(self, x, y, dx, dy, injected=False):
        if injected or not self._ready() or time.perf_counter() - OWN.button_t < OWN_WINDOW_S:
            return
        self._fire("click", "wheel", x, y)

    def _on_key(self, key, injected=False):
        if injected or not self._ready() or time.perf_counter() - OWN.key_t < OWN_WINDOW_S:
            return
        from hotkeys import MOD_ALIASES, pynput_key_to_name
        name = pynput_key_to_name(key) or ""
        if name.lower() in self.ignore_keys or MOD_ALIASES.get(name.lower(), "") in self.ignore_keys:
            return
        self._fire("key", name)
