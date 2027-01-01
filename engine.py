"""
engine.py - background playback (QThread).

Supports nested IF/ELSE/ENDIF, REPEAT/END REPEAT/BREAK, LABEL/GOTO, variables
with safe expression evaluation, image/pixel/OCR conditions, single stepping,
pause/resume, speed multiplier and emergency stop.
"""
from __future__ import annotations

import ast
import math
import operator
import random
import re
import sys
import threading
import time
import traceback

from PySide6.QtCore import QThread, Signal

import vision
from hotkeys import name_to_pynput, normalize_key
from inputguard import OWN
import copy

from models import FIND_TYPES, IF_TYPES, T, WHEN_TYPES, Step, analyze, image_defaults


# --------------------------------------------------------------------------- #
#  Safe expression evaluator
# --------------------------------------------------------------------------- #
class ExprError(Exception):
    pass


_VAR_RE = re.compile(r"\$([A-Za-z_]\w*)")
_BIN = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
        ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod, ast.Pow: operator.pow}
_CMP = {ast.Eq: operator.eq, ast.NotEq: operator.ne, ast.Lt: operator.lt, ast.LtE: operator.le,
        ast.Gt: operator.gt, ast.GtE: operator.ge}
_FUNCS = {"int": int, "float": float, "str": str, "round": round, "abs": abs, "min": min, "max": max,
          "len": len, "random": lambda a=0, b=1: random.randint(int(a), int(b)),
          "upper": lambda s: str(s).upper(), "lower": lambda s: str(s).lower(),
          "contains": lambda a, b: str(b).lower() in str(a).lower(), "sqrt": math.sqrt,
          "now": lambda: int(time.monotonic() * 1000),
          "char": lambda s, n: (str(s)[int(n) - 1] if 1 <= int(n) <= len(str(s)) else ""),
          "mid": lambda s, start, length=1: str(s)[max(0, int(start) - 1):max(0, int(start) - 1) + max(0, int(length))]}
_WORDS = {"true": True, "false": False, "yes": True, "no": False, "on": True, "off": False,
          "none": None, "null": None}


def coerce(v):
    """Turn numeric-looking strings into numbers."""
    if isinstance(v, str):
        s = v.strip()
        try:
            return int(s)
        except ValueError:
            try:
                return float(s)
            except ValueError:
                return v
    return v


def evaluate(expr: str, variables: dict):
    expr = str(expr).strip()
    if expr == "":
        return ""
    src = _VAR_RE.sub(lambda m: f"__v_{m.group(1)}", expr)
    try:
        tree = ast.parse(src, mode="eval")
    except SyntaxError:
        return expr   # treat as a plain string:  SET $name = hello world

    def ev(n):
        if isinstance(n, ast.Expression):
            return ev(n.body)
        if isinstance(n, ast.Constant):
            return n.value
        if isinstance(n, ast.Name):
            if n.id.startswith("__v_"):
                return variables.get(n.id[4:], 0)
            low = n.id.lower()
            if low in _WORDS:
                return _WORDS[low]
            return n.id   # bare word -> string
        if isinstance(n, ast.BinOp) and type(n.op) in _BIN:
            a, b = ev(n.left), ev(n.right)
            if isinstance(n.op, ast.Add) and (isinstance(a, str) or isinstance(b, str)):
                na, nb = coerce(a), coerce(b)
                if isinstance(na, (int, float)) and isinstance(nb, (int, float)) \
                        and not isinstance(na, bool) and not isinstance(nb, bool):
                    return na + nb
                return f"{a}{b}"
            a, b = coerce(a), coerce(b)
            if isinstance(n.op, ast.Pow) and isinstance(b, (int, float)) and abs(b) > 64:
                raise ExprError("exponent too large")
            try:
                return _BIN[type(n.op)](a, b)
            except ZeroDivisionError:
                raise ExprError("division by zero")
            except TypeError as e:
                raise ExprError(str(e))
        if isinstance(n, ast.UnaryOp):
            v = coerce(ev(n.operand))
            if isinstance(n.op, ast.USub):
                return -v
            if isinstance(n.op, ast.UAdd):
                return +v
            if isinstance(n.op, ast.Not):
                return not v
        if isinstance(n, ast.BoolOp):
            vals = [ev(x) for x in n.values]
            return all(vals) if isinstance(n.op, ast.And) else any(vals)
        if isinstance(n, ast.Compare):
            left = coerce(ev(n.left))
            for op, comp in zip(n.ops, n.comparators):
                right = coerce(ev(comp))
                if type(op) not in _CMP or not compare(left, _CMP_NAME[type(op)], right):
                    return False
                left = right
            return True
        if isinstance(n, ast.IfExp):
            return ev(n.body) if ev(n.test) else ev(n.orelse)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in _FUNCS:
            keep = ("str", "len", "upper", "lower", "contains", "char", "mid")
            args = [ev(a) for a in n.args]
            if n.func.id in ("char", "mid"):     # the text stays text, the positions are numbers
                args = [str(args[0])] + [coerce(a) for a in args[1:]] if args else args
            elif n.func.id not in keep:
                args = [coerce(a) for a in args]
            try:
                return _FUNCS[n.func.id](*args)
            except (TypeError, ValueError) as e:
                raise ExprError(f"{n.func.id}(): {e}")
        raise ExprError(f"unsupported expression: {expr}")

    return ev(tree)


_CMP_NAME = {ast.Eq: "==", ast.NotEq: "!=", ast.Lt: "<", ast.LtE: "<=", ast.Gt: ">", ast.GtE: ">="}


def compare(a, op: str, b) -> bool:
    a, b = coerce(a), coerce(b)
    if isinstance(a, bool) or isinstance(b, bool):
        a, b = bool(a) if not isinstance(a, str) else a.lower() in ("true", "1", "yes"), \
            bool(b) if not isinstance(b, str) else b.lower() in ("true", "1", "yes")
    num = (int, float)
    if not (isinstance(a, num) and isinstance(b, num)):
        if op in ("==", "!="):
            r = str(a).lower() == str(b).lower()
            return r if op == "==" else not r
        a, b = str(a), str(b)
    try:
        return {"==": a == b, "!=": a != b, ">": a > b, "<": a < b, ">=": a >= b, "<=": a <= b}[op]
    except TypeError:
        return False


def interpolate(text: str, variables: dict) -> str:
    return re.sub(r"\{\$([A-Za-z_]\w*)\}", lambda m: str(variables.get(m.group(1), "")), str(text))


# --------------------------------------------------------------------------- #
#  Input backend
# --------------------------------------------------------------------------- #
class InputBackend:
    """Mouse via pynput (SetCursorPos on Windows -> multi-monitor safe),
    buttons + keys via pydirectinput (hardware scan codes) when available.

    game_clicks: games often ignore a click that arrives right after the cursor was merely *placed* (SetCursorPos
    sends them no mouse-move input, so they don't know the pointer is over the button yet), or one whose button
    is released within the same frame. So the cursor is moved with a real mouse-move input (SendInput), nudged by
    a pixel just before each click, and the button is held for hold_ms."""

    def __init__(self, key_backend="directinput", hold_ms=60, game_clicks=True):
        from pynput import keyboard, mouse
        self._mouse = mouse.Controller()
        self._kb = keyboard.Controller()
        self._Button = mouse.Button
        self.hold_ms = max(0, int(hold_ms))
        self.game_clicks = bool(game_clicks)
        self.di = None
        self._si = None                       # pydirectinput for real mouse-move input (Windows)
        if sys.platform == "win32":
            try:
                import pydirectinput
                pydirectinput.PAUSE = 0
                pydirectinput.FAILSAFE = False
                self._si = pydirectinput
                if key_backend == "directinput":
                    self.di = pydirectinput
            except Exception:
                self.di = self._si = None
        self.held_keys: set[str] = set()
        self.held_buttons: set[str] = set()

    # ---- mouse --------------------------------------------------------
    def position(self) -> tuple[int, int]:
        x, y = self._mouse.position
        return int(x), int(y)

    def move(self, x, y, duration_ms=0, sleeper=None):
        x, y = int(x), int(y)
        if duration_ms and duration_ms > 0:
            sx, sy = self.position()
            steps = max(2, int(duration_ms / 10))
            for i in range(1, steps + 1):
                t = i / steps
                t = t * t * (3 - 2 * t)  # smoothstep
                px, py = int(sx + (x - sx) * t), int(sy + (y - sy) * t)
                OWN.moved(px, py)
                self._set_pos(px, py)
                if sleeper:
                    if not sleeper(duration_ms / steps):
                        return
                else:
                    time.sleep(duration_ms / steps / 1000)
        OWN.moved(x, y)
        self._set_pos(x, y)
        OWN.moved(x, y)

    def _set_pos(self, x, y):
        """Put the cursor at (x, y). With game_clicks on Windows: as a real mouse-move input, which games notice,
        checked and corrected with SetCursorPos if Windows' coordinate rounding put it more than a pixel off."""
        if self.game_clicks and self._si is not None:
            try:
                self._si.moveTo(int(x), int(y), _pause=False)
                for _ in range(8):
                    px, py = self.position()
                    if abs(px - x) <= 1 and abs(py - y) <= 1:
                        return
                    time.sleep(0.002)
            except Exception:  # noqa: BLE001 - fall back to placing the cursor
                pass
        self._mouse.position = (int(x), int(y))

    def _nudge(self):
        """A 1-pixel move and back right before a click, so the game sees the pointer arrive on the spot."""
        x, y = self.position()
        OWN.moved(x + 1, y)
        self._set_pos(x + 1, y)
        time.sleep(0.012)
        OWN.moved(x, y)
        self._set_pos(x, y)
        time.sleep(0.025)

    def button_down(self, btn):
        OWN.button(+1 if btn not in self.held_buttons else 0)
        if self.di:
            self.di.mouseDown(button=btn, _pause=False)
        else:
            self._mouse.press(getattr(self._Button, btn))
        self.held_buttons.add(btn)

    def button_up(self, btn):
        OWN.button(0)
        if self.di:
            self.di.mouseUp(button=btn, _pause=False)
        else:
            self._mouse.release(getattr(self._Button, btn))
        if btn in self.held_buttons:
            OWN.button(-1)
        self.held_buttons.discard(btn)

    def click(self, btn, count=1):
        if self.game_clicks:
            self._nudge()
        hold = (self.hold_ms if self.game_clicks else 20) / 1000.0
        for i in range(count):
            self.button_down(btn)
            time.sleep(min(hold, 0.08) if count > 1 else hold)   # a double click must stay quick
            self.button_up(btn)
            if i + 1 < count:
                time.sleep(0.05)

    def scroll(self, amount):
        OWN.button(0)
        self._mouse.scroll(0, int(amount))
        OWN.button(0)

    # ---- keyboard -----------------------------------------------------
    def key_down(self, name):
        OWN.key()
        n = normalize_key(name)
        if self.di and (n in self.di.KEYBOARD_MAPPING):
            self.di.keyDown(n, _pause=False)
        else:
            self._kb.press(name_to_pynput(n))
        self.held_keys.add(n)

    def key_up(self, name):
        OWN.key()
        n = normalize_key(name)
        if self.di and (n in self.di.KEYBOARD_MAPPING):
            self.di.keyUp(n, _pause=False)
        else:
            self._kb.release(name_to_pynput(n))
        self.held_keys.discard(n)

    def key_press(self, combo: str, hold_ms=0, sleeper=None):
        parts = [p for p in re.split(r"\+(?!$)", str(combo)) if p] if len(combo) > 1 else [combo]
        for p in parts:
            self.key_down(p)
        if hold_ms:
            if sleeper:
                sleeper(hold_ms)
            else:
                time.sleep(hold_ms / 1000)
        else:
            time.sleep(0.02)
        for p in reversed(parts):
            self.key_up(p)

    def type_text(self, text, interval_ms=0, sleeper=None):
        for ch in text:
            if ch == "\n":
                self.key_press("enter")
            else:
                OWN.key()
                self._kb.type(ch)  # unicode-safe
                OWN.key()
            if interval_ms:
                if sleeper:
                    if not sleeper(interval_ms):
                        return
                else:
                    time.sleep(interval_ms / 1000)

    def release_all(self):
        for k in list(self.held_keys):
            try:
                self.key_up(k)
            except Exception:
                pass
        for b in list(self.held_buttons):
            try:
                self.button_up(b)
            except Exception:
                pass


# --------------------------------------------------------------------------- #
#  Playback engine
# --------------------------------------------------------------------------- #
class StopMacro(Exception):
    """Stop button / emergency hotkey."""


class MacroStop(Exception):
    """A STOP step or a trigger ended the macro."""


class RestartMacro(Exception):
    """A trigger asked to start the macro again from the top."""


class GotoLabel(Exception):
    """A trigger (or a GOTO inside a trigger) jumps to a label of the main macro."""

    def __init__(self, target: int):
        super().__init__(target)
        self.target = target


MATCH_VARS = ("found", "match_x", "match_y", "match_conf", "match_scale", "ocr_text")
VAR_FIELDS = ("template", "text", "region_window", "window", "verify_image")   # may contain {$var}
CLICK_THENS = ("left", "right", "middle", "double")


class PlaybackEngine(QThread):
    line_changed = Signal(int)
    log = Signal(str, str)               # level, message   (info|ok|warn|error|match)
    variables_changed = Signal(dict)
    match_found = Signal(object)         # vision.MatchResult (for on-screen highlight)
    state_changed = Signal(str)          # running | paused | stepping
    finished_run = Signal(str)           # reason text

    def __init__(self, steps: list[Step], assets_dir: str, settings: dict, start: int = 0, speed: float = 1.0,
                 loops: int = 1, step_mode: bool = False, test_index: int | None = None,
                 initial_vars: dict | None = None, backend=None, parent=None, snapshots=None):
        super().__init__(parent)
        self.steps = [s.clone() for s in steps]
        self.assets_dir = assets_dir
        self.settings = settings
        self.start_index = max(0, int(start))
        self.speed = max(0.05, float(speed))
        self.loops = int(loops)
        self.test_index = test_index
        self.vars: dict = dict(initial_vars or {})
        self.backend = backend
        self.snapshots = snapshots           # failure snapshots sink (snapshots.SnapshotSession) or None
        self._stop = threading.Event()
        self._run = threading.Event()   # set = not paused
        self._run.set()
        self._step_mode = step_mode
        self._step_token = threading.Event()
        self._last_line_emit = 0.0
        self.last_match: vision.MatchResult | None = None
        self._last_shot = None
        self.struct = analyze(self.steps)
        # steps whose names use {$var}: resolved just before they run
        self._var_steps = {i for i, st in enumerate(self.steps)
                           if any("{$" in str(st.params.get(f, "")) for f in VAR_FIELDS)}
        # triggers
        self._lock = threading.Lock()
        self._pending: list = []        # [(when_index, MatchResult | None)] found by the watcher
        self._in_trigger = 0
        self._trigger_end: dict[int, float] = {}
        self._watch_done = threading.Event()

    # ---- external controls (called from the GUI thread) -------------------
    def stop(self):
        self._stop.set()
        self._run.set()
        self._step_token.set()

    def pause(self):
        self._run.clear()
        self.state_changed.emit("paused")

    def resume(self):
        self._step_mode = False
        self._run.set()
        self._step_token.set()
        self.state_changed.emit("running")

    def toggle_pause(self):
        if self._run.is_set() and not self._step_mode:
            self.pause()
        else:
            self.resume()

    def step_once(self):
        """Run exactly one line then pause again."""
        self._step_mode = True
        self._run.set()
        self._step_token.set()

    def set_speed(self, speed: float):
        self.speed = max(0.05, float(speed))

    @property
    def is_paused(self):
        return not self._run.is_set() or self._step_mode

    # ---- helpers ---------------------------------------------------------
    def _check(self):
        if self._stop.is_set():
            raise StopMacro("stopped")
        if not self._run.is_set():
            self._run.wait()
            if self._stop.is_set():
                raise StopMacro("stopped")

    def sleep(self, ms: float, scaled=True, triggers=False) -> bool:
        """Interruptible sleep. Returns False when stopped. triggers=True: a trigger that fired meanwhile runs
        now (waits and searches only - never in the middle of a key hold or a mouse movement)."""
        ms = float(ms) / (self.speed if scaled else 1.0)
        end = time.perf_counter() + ms / 1000.0
        while True:
            if self._stop.is_set():
                raise StopMacro("stopped")
            if not self._run.is_set():
                paused_at = time.perf_counter()
                self._run.wait()
                end += time.perf_counter() - paused_at
                continue
            if triggers and self._pending and not self._in_trigger:
                self._poll_triggers()
            left = end - time.perf_counter()
            if left <= 0:
                return True
            time.sleep(min(left, 0.01))

    def _emit_line(self, i: int, force=False):
        now = time.perf_counter()
        if force or now - self._last_line_emit > 0.03:
            self._last_line_emit = now
            self.line_changed.emit(i)

    def _emit_vars(self):
        self.variables_changed.emit(dict(self.vars))

    def _info(self, msg):
        self.log.emit("info", msg)

    def _resolved(self, i: int, s: Step) -> Step:
        """The step with {$var} in its image / text / window names filled in from the current variables."""
        if i not in self._var_steps:
            return s
        r = Step(s.type, dict(s.params), s.enabled, s.comment)
        for f in VAR_FIELDS:
            v = r.params.get(f)
            if isinstance(v, str) and "{$" in v:
                r.params[f] = interpolate(v, self.vars)
        return r

    def _set_match_vars(self, res: vision.MatchResult):
        self.vars["found"] = 1 if res.found else 0
        self.vars["match_conf"] = round(res.confidence * 100, 1)
        self.vars["match_scale"] = round(res.scale, 2)
        if res.found:
            self.vars["match_x"], self.vars["match_y"] = res.cx, res.cy
        self._emit_vars()

    def _screenshot(self, p: dict):
        """None = let vision grab the region itself. With 'park_mouse', the pointer is moved off the search
        area for the moment of the screenshot (games that draw their own pointer or hover effects)."""
        if not self.settings.get("park_mouse") or self.backend is None:
            return None
        rx, ry, rw, rh = vision.resolve_region(p)
        mx, my = self.backend.position()
        if not (rx <= mx < rx + rw and ry <= my < ry + rh):
            return None
        vx, vy, vw, vh = vision.virtual_rect()
        # just outside the region if there is room, otherwise a screen corner
        spots = [(rx + rw + 8, my), (rx - 8, my), (mx, ry + rh + 8), (mx, ry - 8), (vx + 2, vy + vh - 3)]
        px, py = next(((x, y) for x, y in spots if vx <= x < vx + vw and vy <= y < vy + vh
                       and not (rx <= x < rx + rw and ry <= y < ry + rh)), spots[-1])
        self.backend.move(px, py)
        time.sleep(0.06)                    # let the game drop its hover effect / redraw its pointer
        try:
            return vision.grab((rx, ry, rw, rh))
        finally:
            self.backend.move(mx, my)

    def _shot(self, p: dict):
        """Screenshot for a search. Grabbed here (instead of inside vision) only when failure snapshots are on,
        so the very picture that was searched can be kept - it costs nothing extra."""
        img = self._screenshot(p)
        if img is None and self.snapshots is not None:
            try:
                img = vision.grab(vision.resolve_region(p))
            except Exception:
                img = None
        self._last_shot = img
        return img

    def _image_search(self, i: int, s: Step) -> vision.MatchResult:
        res = vision.find_image(self.assets_dir, s.params, screenshot=self._shot(s.params),
                                fast=bool(self.settings.get("fast_search", True)), stop_event=self._stop,
                                prune=self.test_index is None)     # testing one step: always show the best spot
        self.log.emit("match", f"L{i + 1} {s.params.get('template')}: {res.summary()}")
        self._set_match_vars(res)
        if res.found:
            self.last_match = res
            if self.settings.get("highlight_matches", True):
                self.match_found.emit(res)
        return res

    def _text_search(self, i: int, s: Step) -> vision.MatchResult:
        res = vision.find_text(s.params, self.settings.get("ocr_engine", "auto"),
                               self.settings.get("tesseract_cmd", ""), screenshot=self._shot(s.params),
                               stop_event=self._stop)
        self.vars["ocr_text"] = " ".join(res.ocr_text.split())[:200]
        self.log.emit("match", f"L{i + 1} text {s.params.get('text', '')!r}: {res.summary()}")
        self._set_match_vars(res)
        if res.found:
            self.last_match = res
            if self.settings.get("highlight_matches", True):
                self.match_found.emit(res)
        return res

    def _quiet_search(self, s: Step) -> vision.MatchResult:
        """Search without logging or touching $found / the last match (used to check a click worked)."""
        if s.type in (T.FIND_TEXT, T.IF_TEXT, T.WHEN_TEXT):
            return vision.find_text(s.params, self.settings.get("ocr_engine", "auto"),
                                    self.settings.get("tesseract_cmd", ""), stop_event=self._stop)
        return vision.find_image(self.assets_dir, s.params, fast=bool(self.settings.get("fast_search", True)),
                                 stop_event=self._stop)

    # ---- failure snapshots -------------------------------------------------
    def _snap(self, i: int, s: Step, res: vision.MatchResult, kind: str, waited_ms: int = 0):
        """Hand the searched screenshot + the scores to the snapshot writer (a background thread saves it)."""
        if self.snapshots is None or self._last_shot is None:
            return
        try:
            from dsl import step_to_line
            if res.mode != "text" and not res.found and not (res.w and res.h):
                # playback searches skip hopeless spots to stay fast; for the snapshot, score the very same
                # screenshot in full once, so the review can show the best candidate and its numbers
                try:
                    full = vision.find_image(self.assets_dir, s.params, screenshot=self._last_shot, prune=False)
                    if not full.found:
                        res = full
                except Exception:
                    pass
            rect = vision.resolve_region(s.params)
            rec = dict(step=i, type=s.type, line=step_to_line(s), params=copy.deepcopy(s.params),
                       rect=[int(v) for v in rect], kind=kind, waited_ms=int(waited_ms), time=time.time(),
                       mode=res.mode, confidence=float(res.confidence), threshold=float(res.threshold),
                       overall=float(res.overall or 0), detail=None if res.detail is None else float(res.detail),
                       scale=float(res.scale), color_ok=bool(getattr(res, "color_ok", True)),
                       box=[int(res.x), int(res.y), int(res.w), int(res.h)] if res.w and res.h else None,
                       note=res.note, ocr_text=res.ocr_text[:400],
                       near=[[h.text, float(h.similarity), int(h.x), int(h.y), int(h.w), int(h.h)]
                             for h in (res.near or [])],
                       loop=self.vars.get("loop"))
            self.snapshots.add(rec, self._last_shot)
        except Exception as e:      # never let a snapshot problem disturb playback
            self.log.emit("warn", f"Failure snapshot not saved: {e}")

    def _near_miss(self, res: vision.MatchResult) -> bool:
        if res.found or not self.settings.get("snapshot_near_misses", True):
            return False
        if res.mode == "text":
            return any(h.similarity >= 0.6 for h in (res.near or []))
        return bool(res.w) and res.confidence >= max(0.35, res.threshold - 0.15)

    def _read_value(self, i: int, s: Step):
        """READ NUMBER / READ TEXT: OCR the area into $var. $found = 1 when it could be read; on a failed read
        the variable keeps its previous value, so check $found before acting on it."""
        p = s.params
        var = str(p.get("var", "")).strip().lstrip("$") or "value"
        tries = max(1, int(p.get("tries", 3) or 1))
        res = None
        for k in range(tries):
            if k:
                self.sleep(150, scaled=False)
            res = vision.read_value(p, self.settings.get("ocr_engine", "auto"),
                                    self.settings.get("tesseract_cmd", ""), screenshot=self._screenshot(p))
            if res.ok:
                break
        self.vars["found"] = 1 if res.ok else 0
        if res.ok:
            self.vars[var] = res.value
        if not p.get("numbers", True):
            self.vars["ocr_text"] = str(res.value or "")[:200]
        tries_txt = f" (try {k + 1}/{tries})" if tries > 1 and k else ""
        self.log.emit("match" if res.ok else "warn",
                      f"L{i + 1} ${var}: {res.summary()}{tries_txt}" + ("" if res.ok else f" - ${var} unchanged"))
        self._emit_vars()

    def _match_point(self, offset_x=0, offset_y=0, radius=0):
        m = self.last_match
        x, y = m.cx + int(offset_x), m.cy + int(offset_y)
        if radius and radius > 0:
            ang = random.uniform(0, 2 * math.pi)
            r = radius * math.sqrt(random.random())
            x += int(r * math.cos(ang))
            y += int(r * math.sin(ang))
        return x, y

    def _click_delay(self):
        d = int(self.settings.get("click_delay_ms", 15) or 0)
        if d:
            self.sleep(d, scaled=False)

    # ---- screen changes ----------------------------------------------------
    @staticmethod
    def _changed(a, b, pct: float) -> bool:
        """True when more than pct % of the pixels differ clearly between two grabs of the same area."""
        if a is None or b is None or a.shape != b.shape:
            return True
        import numpy as np
        import cv2
        diff = cv2.absdiff(a, b).max(axis=2) > 30
        return float(np.count_nonzero(diff)) * 100.0 / max(1, diff.size) > max(0.0, float(pct))

    @staticmethod
    def _box_rect(res, pad=0.12):
        px, py = int(res.w * pad) + 2, int(res.h * pad) + 2
        return vision.clip_rect((res.x - px, res.y - py, res.w + 2 * px, res.h + 2 * py))

    def _wait_still(self, rect, quiet_ms: int, timeout_ms: int, sensitivity: float, triggers=False) -> bool:
        """Wait until `rect` hasn't changed for quiet_ms (True) or timeout_ms passed (False)."""
        if rect[2] <= 0 or rect[3] <= 0:
            return True
        t0 = time.perf_counter()
        prev = vision.grab(rect)
        still_since = t0
        while True:
            self.sleep(40, scaled=False, triggers=triggers)
            cur = vision.grab(rect)
            now = time.perf_counter()
            if self._changed(prev, cur, sensitivity):
                still_since = now
                prev = cur
            elif (now - still_since) * 1000 >= quiet_ms:
                return True
            if (now - t0) * 1000 >= timeout_ms:
                return False

    # ---- condition evaluation ------------------------------------------
    def eval_condition(self, i: int, s: Step) -> bool:
        p = s.params
        if s.type == T.IF_VAR:
            left = self.vars.get(str(p.get("name", "")), 0)
            right = evaluate(p.get("value", ""), self.vars)
            r = compare(left, p.get("op", "=="), right)
            self._info(f"L{i + 1} IF ${p.get('name')} ({left!r}) {p.get('op')} {right!r} → {r}")
            return r
        if s.type == T.IF_PIXEL:
            rgb = vision.get_pixel(int(p.get("x", 0)), int(p.get("y", 0)))
            ok = vision.color_matches(rgb, vision.hex_to_rgb(p.get("color", "#FFFFFF")), p.get("tolerance", 10))
            self.vars["pixel_color"] = vision.rgb_to_hex(rgb)
            self._emit_vars()
            r = (not ok) if p.get("negate") else ok
            self._info(f"L{i + 1} pixel ({p.get('x')}, {p.get('y')}) = {vision.rgb_to_hex(rgb)} "
                       f"vs {p.get('color')} → {r}")
            return r
        if s.type in (T.IF_IMAGE, T.IF_TEXT, T.WHEN_IMAGE, T.WHEN_TEXT):
            res = self._text_search(i, s) if s.type in (T.IF_TEXT, T.WHEN_TEXT) else self._image_search(i, s)
            if self._near_miss(res):
                self._snap(i, s, res, "near miss")
            return (not res.found) if p.get("negate") else res.found
        return False

    # ---- main loop -----------------------------------------------------
    def run(self):
        reason = "Finished"
        watcher = None
        try:
            if self.backend is None:
                self.backend = InputBackend(self.settings.get("key_backend", "directinput"),
                                            hold_ms=int(self.settings.get("click_hold_ms", 60) or 0),
                                            game_clicks=bool(self.settings.get("game_clicks", True)))
            if self.test_index is not None:
                self._test_step(self.test_index)
                reason = "Test finished"
            else:
                if not self.struct.ok:
                    i, msg = sorted(self.struct.errors.items())[0]
                    raise RuntimeError(f"Line {i + 1}: {msg}")
                trig = [i for i in self.struct.when_end if self.steps[i].enabled]
                if trig:
                    watcher = threading.Thread(target=self._watch, args=(trig,), name="triggers", daemon=True)
                    watcher.start()
                    self._info(f"⚡ {len(trig)} trigger{'s' if len(trig) != 1 else ''} watching in the background")
                loop = 0
                while self.loops <= 0 or loop < self.loops:
                    loop += 1
                    if self.loops != 1:
                        self._info(f"── Playback loop {loop}{'' if self.loops <= 0 else f' / {self.loops}'} ──")
                    stopped = self._execute(self.start_index if loop == 1 else 0)
                    if stopped:
                        break
        except StopMacro:
            reason = "Stopped"
        except Exception as e:
            reason = f"Error: {e}"
            self.log.emit("error", f"{e}")
            import windows
            if not isinstance(e, (vision.VisionError, ExprError, RuntimeError, windows.WindowError)):
                self.log.emit("error", traceback.format_exc(limit=3))
        finally:
            self._watch_done.set()
            if watcher is not None:
                watcher.join(timeout=3)
            try:
                if self.backend:
                    self.backend.release_all()
            except Exception:
                pass
            self.line_changed.emit(-1)
            self.finished_run.emit(reason)

    def _execute(self, pc: int) -> bool:
        """Run the program once. Returns True if a STOP step (or a trigger) ended it."""
        while True:
            try:
                return self._run_steps(pc) == "stop"
            except MacroStop:
                return True
            except RestartMacro:
                self._info("↺ Trigger: starting the macro again from the top")
                pc = 0
            except GotoLabel as g:
                self._info(f"↪ Trigger: continuing at line {g.target + 1}")
                pc = g.target + 1

    def _goto(self, target: int, calls: list, rep: dict, end, body):
        """Jump to a label. Leaving a subroutine by GOTO abandons the call(s) it was in."""
        tgt_owner = self.struct.owner[target]
        while calls and calls[-1][2] != tgt_owner:
            _ret, rep, _sub = calls.pop()
        if not calls and end is not None and tgt_owner != body:
            raise GotoLabel(target)          # out of a trigger's steps into the main macro
        self._prune_repeats(rep, target)
        return target + 1, rep

    def _run_steps(self, pc: int, end: int | None = None, body: int | None = None) -> str:
        """Run steps from pc. For a trigger, `end` is its END WHEN and `body` its WHEN line.
        Returns 'stop' (STOP / OnFail Stop) or 'done'."""
        steps, st = self.steps, self.struct
        n = len(steps)
        rep: dict[int, list] = {}    # repeat_idx -> [remaining, iteration]
        calls: list = []             # [return_pc, caller's repeats, SUB index]
        counter = 0
        while 0 <= pc < n:
            if end is not None and pc >= end:
                return "done"
            self._check()
            if self._pending and not self._in_trigger:
                self._poll_triggers()
            s = steps[pc]
            t = s.type
            if not s.enabled or t in (T.COMMENT, T.LABEL, T.ENDIF):
                pc += 1
                continue
            if t == T.SUB:                       # declarations: only run through CALL / when they fire
                pc = st.sub_end.get(pc, pc) + 1
                continue
            if t in WHEN_TYPES:
                pc = st.when_end.get(pc, pc) + 1
                continue
            if self._step_mode:
                self._emit_line(pc, force=True)
                self.state_changed.emit("stepping")
                self._step_token.clear()
                self._step_token.wait()
                self._check()
            else:
                slow = t in (T.WAIT, T.RANDOM_WAIT, T.FIND_IMAGE, T.FIND_TEXT, T.IF_IMAGE, T.IF_TEXT, T.TYPE,
                             T.READ_TEXT, T.READ_ARROW, T.WAIT_STILL, T.CALL)
                self._emit_line(pc, force=slow)
            counter += 1
            if counter % 2000 == 0:
                time.sleep(0.001)   # keep the UI responsive in tight GOTO loops
            s = self._resolved(pc, s)
            p = s.params
            nxt = pc + 1

            if t in IF_TYPES:
                if not self.eval_condition(pc, s):
                    else_i, end_i = st.if_map[pc]
                    nxt = (else_i + 1) if else_i is not None else end_i + 1
            elif t == T.ELSE:
                nxt = st.else_map[pc] + 1
            elif t == T.REPEAT:
                c = int(p.get("count", 1))
                if c == 0:
                    nxt = st.rep_end[pc] + 1
                else:
                    rep[pc] = [c, 1]
                    self.vars["loop"] = 1
            elif t == T.END_REPEAT:
                o = st.end_rep[pc]
                ctr = rep.get(o)
                if ctr is not None:
                    if ctr[0] < 0 or ctr[0] > 1:
                        if ctr[0] > 0:
                            ctr[0] -= 1
                        ctr[1] += 1
                        self.vars["loop"] = ctr[1]
                        nxt = o + 1
                    else:
                        rep.pop(o, None)
                        self._restore_loop_var(rep)
            elif t == T.BREAK:
                be = st.break_end[pc]
                rep.pop(st.end_rep[be], None)
                self._restore_loop_var(rep)
                nxt = be + 1
            elif t == T.GOTO:
                nxt, rep = self._goto(st.labels[str(p.get("name", "")).strip()], calls, rep, end, body)
            elif t == T.CALL:
                name = str(p.get("name", "")).strip()
                target = st.subs[name]
                for var, expr in p.get("args") or []:
                    self.vars[str(var).lstrip("$")] = evaluate(str(expr), self.vars)
                if len(calls) >= 200:
                    raise RuntimeError(f"Line {pc + 1}: subroutines called 200 deep - do they call each other "
                                       "forever?")
                args = ", ".join(f"${str(v).lstrip('$')} = {self.vars.get(str(v).lstrip('$'))!r}"
                                 for v, _e in p.get("args") or [])
                self._info(f"L{pc + 1} CALL {name}" + (f" ({args})" if args else ""))
                if p.get("args"):
                    self._emit_vars()
                calls.append([pc + 1, rep, target])
                rep = {}
                nxt = target + 1
            elif t in (T.END_SUB, T.RETURN):
                if calls:
                    nxt, rep, _sub = calls.pop()
                    self._restore_loop_var(rep)
                elif end is not None:
                    return "done"            # RETURN inside a trigger's steps
                elif t == T.RETURN:          # played from a line inside a subroutine: carry on after it
                    o = st.owner[pc]
                    nxt = st.sub_end.get(o, pc) + 1
            elif t == T.END_WHEN:
                if end is not None:
                    return "done"
            elif t == T.STOP:
                self._info(f"L{pc + 1} STOP")
                return "stop"
            elif t in FIND_TYPES:
                res = self._find_image(pc, s)
                if not res.found or getattr(res, "verify_failed", False):
                    of = p.get("on_fail", "continue")
                    if of == "stop":
                        what = "text" if t == T.FIND_TEXT else "image"
                        why = "the click didn't work" if res.found else f"{what} not found"
                        self.log.emit("warn", f"L{pc + 1} {why} → stopping macro")
                        return "stop"
                    if of == "goto":
                        nxt, rep = self._goto(st.labels[str(p.get("fail_label", "")).strip()], calls, rep, end,
                                              body)
            else:
                self._do_action(pc, s)
            pc = nxt
        return "done"

    def _restore_loop_var(self, rep_counters):
        if rep_counters:
            last = max(rep_counters)
            self.vars["loop"] = rep_counters[last][1]
        else:
            self.vars.pop("loop", None)

    def _prune_repeats(self, rep_counters: dict, target: int):
        for o in list(rep_counters):
            end = self.struct.rep_end.get(o, -1)
            if not (o < target <= end):
                rep_counters.pop(o, None)
        self._restore_loop_var(rep_counters)

    # ---- triggers ------------------------------------------------------
    def _watch(self, trig: list[int]):
        """Background thread: checks every trigger's condition on its own schedule. It only notes what it found;
        the playback thread runs the trigger's steps at the next safe moment (between steps or while waiting)."""
        last = {i: 0.0 for i in trig}
        warned = set()
        engine, cmd = self.settings.get("ocr_engine", "auto"), self.settings.get("tesseract_cmd", "")
        fast = bool(self.settings.get("fast_search", True))
        while not (self._stop.is_set() or self._watch_done.is_set()):
            if not self._run.is_set() or self._step_mode or self._in_trigger or self._pending:
                time.sleep(0.05)
                continue
            now = time.perf_counter()
            for i in trig:
                p0 = self.steps[i].params
                if now - last[i] < max(0.2, float(p0.get("every_ms", 2000) or 2000) / 1000.0):
                    continue
                if now - self._trigger_end.get(i, -1e9) < float(p0.get("cooldown_ms", 3000) or 0) / 1000.0:
                    continue
                last[i] = now
                s = self._resolved(i, self.steps[i])
                try:
                    if s.type == T.WHEN_TEXT:
                        res = vision.find_text(s.params, engine, cmd, stop_event=self._stop)
                    else:
                        res = vision.find_image(self.assets_dir, s.params, fast=fast, stop_event=self._stop)
                except Exception as e:      # noqa: BLE001 - reported once, the trigger keeps trying
                    if i not in warned:
                        warned.add(i)
                        self.log.emit("warn", f"L{i + 1} trigger can't look right now: {e}")
                    continue
                if res.found != bool(s.params.get("negate")):
                    with self._lock:
                        self._pending.append((i, res if res.found else None))
                    break
                if self._stop.is_set() or self._watch_done.is_set():
                    return
            time.sleep(0.05)

    def _poll_triggers(self):
        """Run a trigger the watcher found (playback thread, between steps or during a wait)."""
        if self._in_trigger:
            return
        with self._lock:
            if not self._pending:
                return
            i, res = self._pending.pop(0)
            self._pending.clear()
        s = self._resolved(i, self.steps[i])
        p = s.params
        what = p.get("template") if s.type == T.WHEN_IMAGE else repr(p.get("text", ""))
        self.log.emit("warn", f"⚡ L{i + 1} trigger: {what} {'is gone' if p.get('negate') else 'appeared'} - "
                              "running its steps")
        saved_match = self.last_match
        saved_vars = {k: self.vars[k] for k in MATCH_VARS if k in self.vars}
        self._in_trigger += 1
        try:
            if res is not None:
                self.last_match = res
                self._set_match_vars(res)
                if self.settings.get("highlight_matches", True):
                    self.match_found.emit(res)
            r = self._run_steps(i + 1, end=self.struct.when_end[i], body=i)
        finally:
            self._in_trigger -= 1
            self._trigger_end[i] = time.perf_counter()
            with self._lock:
                self._pending.clear()
        if r == "stop":
            raise MacroStop()
        after = p.get("after", "resume")
        if after == "stop":
            self.log.emit("warn", f"L{i + 1} trigger → stopping the macro")
            raise MacroStop()
        if after == "restart":
            raise RestartMacro()
        if after == "goto":
            raise GotoLabel(self.struct.labels[str(p.get("after_label", "")).strip()])
        self.last_match = saved_match
        self.vars.update(saved_vars)
        self._emit_vars()
        self._info(f"L{i + 1} trigger done - carrying on")

    # ---- find + click --------------------------------------------------
    def _find_image(self, i: int, s: Step) -> vision.MatchResult:
        p = s.params
        timeout = int(p.get("timeout", 0) or 0)
        t0 = time.perf_counter()
        deadline = t0 + timeout / 1000.0
        interval = int(self.settings.get("search_interval_ms", 100) or 100)
        search = self._text_search if s.type == T.FIND_TEXT else self._image_search
        while True:
            res = search(i, s)
            if res.found or time.perf_counter() >= deadline:
                break
            self.sleep(interval, scaled=False, triggers=True)
        res.verify_failed = False
        then = p.get("then", "none")
        if res.found:
            if then != "none":
                res.verify_failed = not self._click_found(i, s, res, then)
        else:
            self._snap(i, s, res, "not found", int((time.perf_counter() - t0) * 1000))
            if p.get("on_fail") == "click" and p.get("fail_x") is not None and p.get("fail_y") is not None:
                # not found: click the fixed fallback spot (e.g. where the click was recorded) with the same button
                self.log.emit("warn", f"L{i + 1} not found → clicking the fallback spot ({int(p['fail_x'])}, "
                                      f"{int(p['fail_y'])})")
                self._find_click(then if then != "none" else "left", int(p["fail_x"]), int(p["fail_y"]),
                                 int(p.get("hover_ms", 0) or 0))
        return res

    def _click_found(self, i: int, s: Step, res: vision.MatchResult, then: str) -> bool:
        """Click what was found; with 'Verify', check it worked and click again (up to Retries times).
        Returns False if it never worked."""
        p = s.params
        hover = int(p.get("hover_ms", 0) or 0)
        settle = int(p.get("settle_ms", 0) or 0)
        kind = p.get("verify", "none") if then in CLICK_THENS else "none"
        retries = max(0, int(p.get("retries", 2) or 0))
        search = self._text_search if s.type == T.FIND_TEXT else self._image_search
        attempt = 0
        while True:
            x, y = self._match_point(p.get("offset_x", 0), p.get("offset_y", 0), p.get("random", 0))
            before = {}
            pre = (lambda r=res: before.update(img=vision.grab(self._box_rect(r)))) if kind == "changed" else None
            self._find_click(then, x, y, hover, self._box_rect(res, 0.3) if settle else None, settle, pre)
            if kind in (None, "", "none"):
                return True
            self.sleep(int(p.get("verify_wait", 600) or 0), scaled=False, triggers=True)
            if self._verify_ok(s, res, kind, before.get("img")):
                self.vars["verified"] = 1
                self._emit_vars()
                self.log.emit("ok", f"L{i + 1} ✓ the click worked" + (f" (try {attempt + 1})" if attempt else ""))
                return True
            if attempt >= retries:
                break
            attempt += 1
            self.log.emit("warn", f"L{i + 1} the click didn't take - clicking again ({attempt}/{retries})")
            res2 = search(i, s)
            if not res2.found:
                self.log.emit("warn", f"L{i + 1} can't see the target any more to click it again")
                break
            res = res2
        self.vars["verified"] = 0
        self._emit_vars()
        self.log.emit("warn", f"L{i + 1} ✗ the click didn't work after {attempt + 1} tr{'y' if attempt == 0 else 'ies'}")
        return False

    def _verify_ok(self, s: Step, res: vision.MatchResult, kind: str, before) -> bool:
        p = s.params
        if kind == "gone":
            r = self._quiet_search(s)
            if not r.found:
                return True
            far = max(res.w, res.h, 10) * 0.5
            return abs(r.cx - res.cx) > far or abs(r.cy - res.cy) > far
        if kind == "changed":
            return self._changed(before, vision.grab(self._box_rect(res)), 10)
        if kind in ("image_gone", "image_appears"):
            q = image_defaults()
            q.update(template=p.get("verify_image", ""), tolerance=p.get("verify_tol", 20),
                     region_mode=p.get("region_mode", "desktop"), region=p.get("region", [0, 0, 0, 0]),
                     monitor=p.get("monitor", 1), region_window=p.get("region_window", ""))
            r = vision.find_image(self.assets_dir, q, fast=bool(self.settings.get("fast_search", True)),
                                  stop_event=self._stop)
            return (not r.found) if kind == "image_gone" else r.found
        return True

    def _find_click(self, then: str, x: int, y: int, hover_ms: int = 0, settle_rect=None, settle_ms: int = 0,
                    pre_click=None):
        """Move to (x, y) and do the 'Then' action. hover_ms > 0: rest on the spot first (games can ignore a
        click that arrives right after the mouse jumps, and some highlight a button only while hovered).
        settle_ms > 0: then wait until the area stops moving (a card zooming in) for that long, max 2 s."""
        self.backend.move(x, y)
        if then not in CLICK_THENS:
            return
        if hover_ms > 0:
            self.sleep(hover_ms, scaled=False)
        elif not settle_ms:
            self._click_delay()
        if settle_ms and settle_rect:
            self._wait_still(settle_rect, settle_ms, 2000, 2)
        if pre_click:
            pre_click()
        if then == "double":
            self.backend.click("left", 2)
        else:
            self.backend.click(then)

    def _move_path(self, path, duration_ms: int):
        """Replay a recorded mouse path [(x, y, ms), ...] with its original timing (scaled to duration_ms)."""
        total = max(0, int(path[-1][2]))
        scale = (duration_ms / total if duration_ms and total else 1.0) / self.speed
        b = self.backend
        t0 = time.perf_counter()
        for x, y, t in path:
            due = t * scale - (time.perf_counter() - t0) * 1000
            if due > 0:
                self.sleep(due, scaled=False)
            else:
                self._check()
            b.move(x, y)

    def _do_action(self, i: int, s: Step):
        p = s.params
        t = s.type
        b = self.backend
        if t == T.MOUSE:
            a = p.get("action", "click")
            btn = p.get("button", "left")
            has_pt = p.get("x") is not None and p.get("y") is not None
            path = p.get("path") or []
            if a == "move" and len(path) >= 2:
                self._move_path(path, int(p.get("duration", 0) or 0))
            elif has_pt:
                dur = int(p.get("duration", 0) or 0) if a == "move" else 0
                b.move(p["x"], p["y"], dur / self.speed if dur else 0,
                       sleeper=lambda ms: self.sleep(ms, scaled=False))
                if a != "move":
                    self._click_delay()
            if a == "click":
                b.click(btn)
            elif a == "double":
                b.click(btn, 2)
            elif a == "down":
                b.button_down(btn)
            elif a == "up":
                b.button_up(btn)
            elif a == "scroll":
                b.scroll(int(p.get("amount", 3)))
        elif t == T.CLICK_MATCH:
            if self.last_match is None:
                self.log.emit("warn", f"L{i + 1} no image has been matched yet - click skipped")
                return
            x, y = self._match_point(p.get("offset_x", 0), p.get("offset_y", 0), p.get("random", 0))
            b.move(x, y)
            a = p.get("action", "click")
            if a == "click":
                self._click_delay()
                b.click(p.get("button", "left"))
            elif a == "double":
                self._click_delay()
                b.click(p.get("button", "left"), 2)
        elif t == T.KEY:
            a = p.get("action", "press")
            key = str(p.get("key", ""))
            if not key:
                return
            if a == "press":
                b.key_press(key, int(p.get("hold", 0) or 0) / self.speed,
                            sleeper=lambda ms: self.sleep(ms, scaled=False))
            elif a == "down":
                b.key_down(key)
            else:
                b.key_up(key)
        elif t == T.TYPE:
            b.type_text(interpolate(p.get("text", ""), self.vars), int(p.get("interval", 0) or 0),
                        sleeper=lambda ms: self.sleep(ms))
        elif t == T.WAIT:
            self.sleep(int(p.get("ms", 0)), triggers=True)
        elif t == T.RANDOM_WAIT:
            lo, hi = int(p.get("min", 0)), int(p.get("max", 0))
            self.sleep(random.randint(min(lo, hi), max(lo, hi)), triggers=True)
        elif t == T.WAIT_STILL:
            t0 = time.perf_counter()
            ok = self._wait_still(vision.resolve_region(p), int(p.get("quiet_ms", 300) or 50),
                                  int(p.get("timeout", 5000) or 0), float(p.get("sensitivity", 2)), triggers=True)
            self.vars["found"] = 1 if ok else 0
            self._emit_vars()
            took = (time.perf_counter() - t0) * 1000
            if ok:
                self._info(f"L{i + 1} screen still after {took:.0f} ms")
            else:
                self.log.emit("warn", f"L{i + 1} still moving after {took:.0f} ms - carrying on ($found = 0)")
        elif t == T.READ_TEXT:
            self._read_value(i, s)
        elif t == T.READ_ARROW:
            var = str(p.get("var", "")).strip().lstrip("$") or "arrow"
            res = vision.read_arrow(p, screenshot=self._screenshot(p))
            self.vars[var] = res.direction
            self.vars["found"] = 1 if res.found else 0
            if res.box:
                bx, by, bw, bh = res.box
                self.vars["match_x"], self.vars["match_y"] = bx + bw // 2, by + bh // 2
            seen = self.__dict__.setdefault("_arrow_seen", {})
            if seen.get(i) != res.direction:       # read in tight loops: log only when the answer changes
                seen[i] = res.direction
                self.log.emit("match" if res.found else "info", f"L{i + 1} ${var}: {res.summary()}")
            self._emit_vars()
        elif t == T.FOCUS_WINDOW:
            import windows
            name = str(p.get("window", "")).strip()
            try:
                ok = windows.focus(name)
            except windows.WindowError as e:
                raise RuntimeError(f"Line {i + 1}: {e}") from e
            if not ok:
                self.log.emit("warn", f"L{i + 1} Windows did not let \"{name}\" come to the front")
            self.sleep(int(p.get("wait", 150) or 0))
        elif t == T.SET_VAR:
            name = str(p.get("name", "")).strip()
            val = evaluate(p.get("expr", ""), self.vars)
            self.vars[name] = val
            self._info(f"L{i + 1} ${name} = {val!r}")
            self._emit_vars()
        elif t == T.LOG:
            self.log.emit("ok", interpolate(p.get("message", ""), self.vars))
        mx, my = b.position()
        self.vars["mouse_x"], self.vars["mouse_y"] = mx, my

    def _test_step(self, i: int):
        s = self.steps[i]
        self.line_changed.emit(i)
        s = self._resolved(i, s)
        if s.type in IF_TYPES or s.type in WHEN_TYPES:
            r = self.eval_condition(i, s)
            self.log.emit("ok" if r else "warn", f"Test L{i + 1}: condition is {'TRUE' if r else 'FALSE'}"
                          + (" - the trigger would fire" if r and s.type in WHEN_TYPES else ""))
        elif s.type in (T.FIND_IMAGE, T.FIND_TEXT):
            res = self._find_image(i, s)
            self.log.emit("ok" if res.found else "warn", f"Test L{i + 1}: {res.summary()}")
        elif s.type in (T.GOTO, T.LABEL, T.ELSE, T.ENDIF, T.REPEAT, T.END_REPEAT, T.BREAK, T.STOP, T.COMMENT,
                        T.SUB, T.END_SUB, T.CALL, T.RETURN, T.END_WHEN):
            self._info(f"Test L{i + 1}: control-flow step - nothing to test on its own")
        else:
            self._do_action(i, s)
            self.log.emit("ok", f"Test L{i + 1}: executed")
