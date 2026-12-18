"""
recorder.py - global mouse / keyboard recording with pynput.

Raw events are collected with timestamps and converted into editable steps:
clicks, double clicks, drags (down/move/up), wheel, key presses (with hold
time - important for games), key down/up for chords, and automatic WAIT steps.
"""
from __future__ import annotations

import threading
import time

from PySide6.QtCore import QObject, Signal

from hotkeys import pynput_key_to_name
from models import Step, T

CLICK_MAX_DIST = 6        # px moved between down/up that still counts as a click
DOUBLE_CLICK_MS = 400


class Recorder(QObject):
    event_count = Signal(int)

    def __init__(self, settings: dict, ignore_keys: set[str] | None = None, ignore_rect_fn=None, parent=None,
                 smart=None):
        super().__init__(parent)
        self.settings = settings
        self.smart = smart                       # smartrec.SmartCapture: screen snapshots around every click
        self.shots: list = []
        self.ignore_keys = {k for k in (ignore_keys or set())}
        self.ignore_rect_fn = ignore_rect_fn     # -> list of (x, y, w, h) physical rects to ignore clicks in
        self.events: list[tuple] = []
        self._lock = threading.Lock()
        self._mouse_l = None
        self._key_l = None
        self._last_move_t = 0.0
        self._down_keys: set[str] = set()
        self._ignored_down: set[str] = set()
        self._ignored_buttons: set[str] = set()
        self.recording = False

    # ---- control --------------------------------------------------------
    def start(self):
        from pynput import keyboard, mouse
        self.events = []
        self._down_keys.clear()
        self._ignored_down.clear()
        self._ignored_buttons.clear()
        self.recording = True
        self._mouse_l = mouse.Listener(on_move=self._on_move, on_click=self._on_click, on_scroll=self._on_scroll)
        self._key_l = keyboard.Listener(on_press=self._on_press, on_release=self._on_release)
        self._mouse_l.daemon = True
        self._key_l.daemon = True
        if self.smart is not None:
            self.smart.start()
        self._mouse_l.start()
        self._key_l.start()

    def stop(self) -> list[Step]:
        self.recording = False
        for l in (self._mouse_l, self._key_l):
            if l is not None:
                try:
                    l.stop()
                except Exception:
                    pass
        self._mouse_l = self._key_l = None
        if self.smart is not None:
            self.shots = self.smart.stop()
        with self._lock:
            events = list(self.events)
        return events_to_steps(events, self.settings, tag_clicks=self.smart is not None)

    # ---- listeners (pynput threads) ---------------------------------------
    def _add(self, *ev) -> float:
        t = time.perf_counter()
        with self._lock:
            self.events.append((t,) + ev)
            n = len(self.events)
        if n % 5 == 0:
            self.event_count.emit(n)
        return t

    def _in_ignored_rect(self, x, y) -> bool:
        if not self.ignore_rect_fn:
            return False
        try:
            for rx, ry, rw, rh in self.ignore_rect_fn():
                if rx <= x < rx + rw and ry <= y < ry + rh:
                    return True
        except Exception:
            pass
        return False

    def _on_move(self, x, y, injected=False):
        if not self.recording or injected or not self.settings.get("record_mouse_moves"):
            return
        now = time.perf_counter()
        if (now - self._last_move_t) * 1000 >= int(self.settings.get("move_sample_ms", 60)):
            self._last_move_t = now
            self._add("move", int(x), int(y))

    def _on_click(self, x, y, button, pressed, injected=False):
        if not self.recording or injected:
            return
        btn = getattr(button, "name", "left")
        if btn not in ("left", "right", "middle"):
            return
        if not self.settings.get("record_clicks", True):
            return
        if pressed and self._in_ignored_rect(x, y):
            self._ignored_buttons.add(btn)
            return
        if not pressed and btn in self._ignored_buttons:
            self._ignored_buttons.discard(btn)
            return
        t = self._add("down" if pressed else "up", int(x), int(y), btn)
        if pressed and self.smart is not None:
            self.smart.on_click(t, int(x), int(y), btn)

    def _on_scroll(self, x, y, dx, dy, injected=False):
        if not self.recording or injected or dy == 0 or not self.settings.get("record_scroll", True):
            return
        self._add("scroll", int(x), int(y), int(dy))

    def _on_press(self, key, injected=False):
        if not self.recording or injected:
            return
        name = pynput_key_to_name(key)
        if not name:
            return
        if name in self.ignore_keys:
            self._ignored_down.add(name)
            return
        if not self.settings.get("record_keys", True):
            return
        if name in self._down_keys:   # auto-repeat
            return
        self._down_keys.add(name)
        self._add("kdown", name)

    def _on_release(self, key, injected=False):
        if not self.recording or injected:
            return
        name = pynput_key_to_name(key)
        if not name:
            return
        if name in self._ignored_down:
            self._ignored_down.discard(name)
            return
        if name not in self._down_keys:
            return
        self._down_keys.discard(name)
        self._add("kup", name)


def events_to_steps(events: list[tuple], settings: dict, tag_clicks: bool = False) -> list[Step]:
    """Convert raw (t, kind, ...) events into Steps. tag_clicks: click steps get a temporary "_rec_t" param
    (press time) so Smart Record can pair them with their snapshots - remove it before keeping the steps."""
    record_waits = settings.get("record_waits", True)
    min_wait = int(settings.get("min_wait_ms", 30))
    steps: list[Step] = []
    used = [False] * len(events)
    last_t = events[0][0] if events else 0.0
    last_click = None  # (time, x, y, btn, step_index)

    def add_wait(t):
        nonlocal last_t
        gap = int(round((t - last_t) * 1000 / 10.0)) * 10
        if record_waits and gap >= min_wait:
            steps.append(Step.new(T.WAIT, ms=gap))
        last_t = t

    i = 0
    n = len(events)
    while i < n:
        if used[i]:
            i += 1
            continue
        ev = events[i]
        t, kind = ev[0], ev[1]
        if kind == "move":
            add_wait(t)
            steps.append(Step.new(T.MOUSE, action="move", x=ev[2], y=ev[3]))
        elif kind == "scroll":
            add_wait(t)
            steps.append(Step.new(T.MOUSE, action="scroll", x=ev[2], y=ev[3], amount=ev[4]))
        elif kind == "down":
            x, y, btn = ev[2], ev[3], ev[4]
            # find matching up; is it a simple click? (no key/other button events in between)
            j = i + 1
            simple = True
            while j < n:
                e2 = events[j]
                if e2[1] == "up" and e2[4] == btn:
                    break
                if e2[1] != "move":
                    simple = False
                j += 1
            up = events[j] if j < n else None
            if up is not None and simple and abs(up[2] - x) <= CLICK_MAX_DIST and abs(up[3] - y) <= CLICK_MAX_DIST:
                # click - mark intermediate moves + up as used
                for k in range(i + 1, j + 1):
                    used[k] = True
                if (last_click and last_click[3] == btn and (t - last_click[0]) * 1000 <= DOUBLE_CLICK_MS
                        and abs(last_click[1] - x) <= CLICK_MAX_DIST and abs(last_click[2] - y) <= CLICK_MAX_DIST
                        and last_click[4] == len(steps) - 1 - (1 if len(steps) >= 2 and steps[-1].type == T.WAIT else 0)):
                    # merge into a double click
                    if steps and steps[-1].type == T.WAIT:
                        steps.pop()
                    steps[-1].params["action"] = "double"
                    last_click = None
                    last_t = up[0]
                else:
                    add_wait(t)
                    steps.append(Step.new(T.MOUSE, action="click", button=btn, x=x, y=y))
                    if tag_clicks:
                        steps[-1].params["_rec_t"] = t
                    last_click = (t, x, y, btn, len(steps) - 1)
                    last_t = up[0]
            else:
                add_wait(t)
                steps.append(Step.new(T.MOUSE, action="down", button=btn, x=x, y=y))
                if up is not None and not settings.get("record_mouse_moves") and (up[2], up[3]) != (x, y):
                    # drag without move recording -> smooth move to release point
                    used[j] = True
                    dur = int((up[0] - t) * 1000)
                    steps.append(Step.new(T.MOUSE, action="move", x=up[2], y=up[3], duration=min(dur, 2000)))
                    steps.append(Step.new(T.MOUSE, action="up", button=btn, x=up[2], y=up[3]))
                    last_t = up[0]
        elif kind == "up":
            add_wait(t)
            steps.append(Step.new(T.MOUSE, action="up", button=ev[4], x=ev[2], y=ev[3]))
        elif kind == "kdown":
            name = ev[2]
            if not any(e[1] == "kup" and e[2] == name for e in events[i + 1:]):
                i += 1      # never released (e.g. modifier of the stop hotkey) -> drop
                continue
            j = i + 1
            while j < n and events[j][1] == "move":
                j += 1
            if j < n and events[j][1] == "kup" and events[j][2] == name:
                used[j] = True
                add_wait(t)
                hold = int(round((events[j][0] - t) * 1000))
                steps.append(Step.new(T.KEY, action="press", key=name, hold=hold if hold >= 120 else 0))
                last_t = events[j][0]
            else:
                add_wait(t)
                steps.append(Step.new(T.KEY, action="down", key=name))
        elif kind == "kup":
            add_wait(t)
            steps.append(Step.new(T.KEY, action="up", key=ev[2]))
        i += 1
    return steps
