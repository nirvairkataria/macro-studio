"""
models.py - JSON-serialisable data model for Macro Studio.

A macro is a flat list of Step objects (exactly like the Bartels Macro Recorder
list).  Control flow (IF/ELSE/ENDIF, REPEAT/END REPEAT, LABEL/GOTO) is expressed
by marker steps inside that flat list; `analyze()` works out the block
structure, indentation depth, jump targets and any structural errors.
"""
from __future__ import annotations

import copy
import json
import math
import os
import re
import shutil
import tempfile
from dataclasses import dataclass, field

APP_NAME = "Macro Studio"
APP_VERSION = "1.0.0"
FORMAT_VERSION = 1


# --------------------------------------------------------------------------- #
#  Step types
# --------------------------------------------------------------------------- #
class T:
    MOUSE = "mouse"              # move / click / double / down / up / scroll
    CLICK_MATCH = "click_match"  # click centre (+offset/random) of last matched image
    KEY = "key"                  # press / down / up
    TYPE = "type"                # type a text string
    WAIT = "wait"
    RANDOM_WAIT = "random_wait"
    LABEL = "label"
    GOTO = "goto"
    SET_VAR = "set_var"
    IF_VAR = "if_var"
    IF_PIXEL = "if_pixel"
    IF_IMAGE = "if_image"
    IF_TEXT = "if_text"          # OCR
    FIND_IMAGE = "find_image"    # "Search for image" (optionally wait + click)
    FIND_TEXT = "find_text"      # "Search for text" (OCR, optionally wait + click)
    ELSE = "else"
    ENDIF = "endif"
    REPEAT = "repeat"
    END_REPEAT = "end_repeat"
    BREAK = "break"
    LOG = "log"
    STOP = "stop"
    COMMENT = "comment"
    FOCUS_WINDOW = "focus_window"  # bring a named (bound) window to the front
    READ_TEXT = "read_text"      # OCR a small area into a variable (numbers or text)
    READ_ARROW = "read_arrow"    # which way a coloured arrow in an area points -> variable
    SUB = "sub"                  # SUB name ... END SUB: a subroutine, run with CALL (skipped otherwise)
    END_SUB = "end_sub"
    CALL = "call"                # run a subroutine, then come back
    RETURN = "return"            # leave the subroutine (or trigger) early
    WHEN_IMAGE = "when_image"    # trigger: WHEN IMAGE FOUND ... END WHEN runs whenever the image appears
    WHEN_TEXT = "when_text"      # trigger on text (OCR)
    END_WHEN = "end_when"
    WAIT_STILL = "wait_still"    # wait until an area of the screen stops changing


IF_TYPES = {T.IF_VAR, T.IF_PIXEL, T.IF_IMAGE, T.IF_TEXT}
WHEN_TYPES = {T.WHEN_IMAGE, T.WHEN_TEXT}
IMAGE_TYPES = {T.IF_IMAGE, T.FIND_IMAGE, T.WHEN_IMAGE}
TEXT_TYPES = {T.IF_TEXT, T.FIND_TEXT, T.WHEN_TEXT}
FIND_TYPES = {T.FIND_IMAGE, T.FIND_TEXT}
OPENERS = IF_TYPES | {T.REPEAT, T.SUB} | WHEN_TYPES
CLOSERS = {T.ENDIF, T.END_REPEAT, T.END_SUB, T.END_WHEN}
# steps that are inserted without opening an edit dialog
NO_DIALOG_TYPES = {T.ELSE, T.ENDIF, T.END_REPEAT, T.BREAK, T.STOP, T.END_SUB, T.END_WHEN, T.RETURN}
# the step that closes each block opener
CLOSER_OF = {**{t: T.ENDIF for t in IF_TYPES}, T.REPEAT: T.END_REPEAT, T.SUB: T.END_SUB,
             T.WHEN_IMAGE: T.END_WHEN, T.WHEN_TEXT: T.END_WHEN}
VERIFY_KINDS = ["none", "gone", "changed", "image_gone", "image_appears"]
TRIGGER_AFTER = ["resume", "restart", "goto", "stop"]

MOUSE_ACTIONS = ["move", "click", "double", "down", "up", "scroll"]
MOUSE_BUTTONS = ["left", "right", "middle"]
KEY_ACTIONS = ["press", "down", "up"]
COMPARE_OPS = ["==", "!=", ">", "<", ">=", "<="]
SHAPES = ["rect", "ellipse", "diamond", "freeform"]
SHAPE_NAMES = {"rect": "Rectangle", "ellipse": "Circle", "diamond": "Diamond", "freeform": "Freeform"}
FIND_THEN = ["none", "move", "left", "right", "middle", "double"]


# Display information: name, category, colour, glyph
STEP_INFO: dict[str, dict] = {
    T.MOUSE:       dict(name="Mouse",            cat="Mouse",    color="#4aa3ff", glyph="🖱"),
    T.CLICK_MATCH: dict(name="Click found image", cat="Mouse",   color="#4aa3ff", glyph="◎"),
    T.KEY:         dict(name="Key",              cat="Keyboard", color="#b98cff", glyph="⌨"),
    T.TYPE:        dict(name="Type text",        cat="Keyboard", color="#b98cff", glyph="T"),
    T.WAIT:        dict(name="Wait",             cat="Wait",     color="#9aa4b2", glyph="⏱"),
    T.RANDOM_WAIT: dict(name="Random wait",      cat="Wait",     color="#9aa4b2", glyph="⏱"),
    T.LABEL:       dict(name="Label",            cat="Logic",    color="#ffcc4d", glyph="⚑"),
    T.GOTO:        dict(name="Goto",             cat="Logic",    color="#ffcc4d", glyph="↪"),
    T.SET_VAR:     dict(name="Set variable",     cat="Logic",    color="#5fd4a0", glyph="$"),
    T.IF_VAR:      dict(name="If variable",      cat="Logic",    color="#ff9f43", glyph="?"),
    T.IF_PIXEL:    dict(name="If pixel color",   cat="Image",    color="#ff6b9a", glyph="◉"),
    T.IF_IMAGE:    dict(name="If image",         cat="Image",    color="#ff6b9a", glyph="🖼"),
    T.IF_TEXT:     dict(name="If text (OCR)",    cat="Image",    color="#ff6b9a", glyph="Ⓣ"),
    T.FIND_IMAGE:  dict(name="Search for image", cat="Image",    color="#ff6b9a", glyph="🔍"),
    T.FIND_TEXT:   dict(name="Search for text",  cat="Image",    color="#ff6b9a", glyph="Ⓐ"),
    T.ELSE:        dict(name="Else",             cat="Logic",    color="#ff9f43", glyph="⑂"),
    T.ENDIF:       dict(name="End if",           cat="Logic",    color="#ff9f43", glyph="⏎"),
    T.REPEAT:      dict(name="Repeat",           cat="Logic",    color="#22c3c3", glyph="↻"),
    T.END_REPEAT:  dict(name="End repeat",       cat="Logic",    color="#22c3c3", glyph="⏎"),
    T.BREAK:       dict(name="Break loop",       cat="Logic",    color="#22c3c3", glyph="⏏"),
    T.LOG:         dict(name="Log message",      cat="Misc",     color="#9aa4b2", glyph="✎"),
    T.STOP:        dict(name="Stop macro",       cat="Misc",     color="#ff5c5c", glyph="■"),
    T.COMMENT:     dict(name="Comment",          cat="Misc",     color="#6b7686", glyph="#"),
    T.FOCUS_WINDOW: dict(name="Focus window",    cat="Window",   color="#4ad0ff", glyph="❐"),
    T.READ_TEXT:   dict(name="Read number / text", cat="Image",  color="#ff6b9a", glyph="№"),
    T.READ_ARROW:  dict(name="Read arrow direction", cat="Image", color="#ffc94d", glyph="➜"),
    T.SUB:         dict(name="Subroutine",       cat="Logic",    color="#8fd16a", glyph="ƒ"),
    T.END_SUB:     dict(name="End subroutine",   cat="Logic",    color="#8fd16a", glyph="⏎"),
    T.CALL:        dict(name="Call subroutine",  cat="Logic",    color="#8fd16a", glyph="↳"),
    T.RETURN:      dict(name="Return",           cat="Logic",    color="#8fd16a", glyph="↩"),
    T.WHEN_IMAGE:  dict(name="Whenever image appears", cat="Trigger", color="#ff8f5c", glyph="⚡"),
    T.WHEN_TEXT:   dict(name="Whenever text appears", cat="Trigger", color="#ff8f5c", glyph="⚡"),
    T.END_WHEN:    dict(name="End trigger",      cat="Trigger",  color="#ff8f5c", glyph="⏎"),
    T.WAIT_STILL:  dict(name="Wait until still", cat="Wait",     color="#9aa4b2", glyph="≋"),
}


def image_defaults() -> dict:
    return dict(
        template="",            # file name inside the macro's assets folder
        shape="rect",           # rect | ellipse | diamond | freeform  (mask = <stem>_mask.png)
        scale_min=1.0,
        scale_max=1.0,
        scale_step=0.05,
        tolerance=20,           # 0..100 %  -> confidence threshold = 1 - tol/100
        method="ccoeff",        # ccoeff | sqdiff
        grayscale=False,
        color_check=False,      # extra mean-colour check inside the mask
        detail_check=True,      # local-detail verification: rejects look-alikes (different letter/number)
        rotation=0,             # search rotations within +-N degrees (0 = upright only)
        match_mode="template",  # template (pixel-accurate) | features (SIFT: any rotation, perspective)
        perspective=False,      # features mode: allow skew / perspective distortion
        region_mode="desktop",  # desktop | monitor | region | window
        monitor=1,
        region_window="",       # region_mode "window": the named window to search in
        region=[0, 0, 0, 0],
        alt_templates=[],       # extra looks (e.g. from training): also accepted when the main image isn't found
    )


def text_defaults() -> dict:
    return dict(text="", case=False, whole_word=True, similarity=100, lookalikes=False, min_conf=0,
                occurrence=1, region_mode="desktop", monitor=1, region=[0, 0, 0, 0],
                region_window="", alt_texts=[])   # alt_texts: other spellings also accepted (training)


DEFAULT_FIND_TIMEOUT_MS = 120_000   # new "Search for image / text" steps wait up to 2 minutes for the target


def find_defaults() -> dict:
    """'When found / not found' options shared by Search for image / text."""
    return dict(then="left", offset_x=0, offset_y=0, random=0, timeout=DEFAULT_FIND_TIMEOUT_MS,
                on_fail="continue", fail_label="",
                # check the click worked: none | gone (target disappeared) | changed (the spot changed) |
                # image_gone / image_appears (verify_image); tries again up to `retries` times
                verify="none", verify_image="", verify_tol=20, verify_wait=600, retries=2,
                settle_ms=0)            # after moving onto it, wait until it stops moving (zooming card) this long


def trigger_defaults() -> dict:
    # every_ms: how often to look; after: resume | restart | goto | stop; cooldown_ms: no re-fire for this long
    return dict(negate=False, every_ms=2000, after="resume", after_label="", cooldown_ms=3000)


def fmt_ms(ms) -> str:
    """'250 ms', '5250 ms / 5.25 s' - milliseconds with seconds alongside once it reaches a second."""
    ms = int(ms or 0)
    if abs(ms) < 1000:
        return f"{ms} ms"
    return f"{ms} ms / {ms / 1000:.3f}".rstrip("0").rstrip(".") + " s"


def fmt_secs(ms) -> str:
    """Timeout in seconds: '120 s', '2.5 s'."""
    return f"{int(ms or 0) / 1000:.3f}".rstrip("0").rstrip(".") + " s"


def default_params(step_type: str) -> dict:
    d: dict
    if step_type == T.MOUSE:
        d = dict(action="click", button="left", x=None, y=None, amount=3, duration=0)
    elif step_type == T.CLICK_MATCH:
        d = dict(action="click", button="left", offset_x=0, offset_y=0, random=0)
    elif step_type == T.KEY:
        d = dict(action="press", key="enter", hold=0)
    elif step_type == T.TYPE:
        d = dict(text="", interval=0)
    elif step_type == T.WAIT:
        d = dict(ms=200)
    elif step_type == T.RANDOM_WAIT:
        d = dict(min=200, max=800)
    elif step_type in (T.LABEL, T.GOTO):
        d = dict(name="")
    elif step_type == T.SET_VAR:
        d = dict(name="count", expr="0")
    elif step_type == T.IF_VAR:
        d = dict(name="count", op="==", value="0")
    elif step_type == T.IF_PIXEL:
        d = dict(x=0, y=0, color="#FFFFFF", tolerance=10, negate=False)
    elif step_type == T.IF_IMAGE:
        d = image_defaults()
        d["negate"] = False
    elif step_type == T.FIND_IMAGE:
        d = image_defaults()
        d.update(find_defaults())
    elif step_type == T.IF_TEXT:
        d = text_defaults()
        d["negate"] = False
    elif step_type == T.FIND_TEXT:
        d = text_defaults()
        d.update(find_defaults())
    elif step_type == T.WHEN_IMAGE:
        d = image_defaults()
        d.update(trigger_defaults())
    elif step_type == T.WHEN_TEXT:
        d = text_defaults()
        d.update(trigger_defaults())
    elif step_type == T.SUB:
        d = dict(name="")
    elif step_type == T.CALL:
        d = dict(name="", args=[])          # args: [[variable, expression], ...] set before the call
    elif step_type == T.WAIT_STILL:
        # quiet_ms: how long nothing may change; sensitivity: % of the area allowed to flicker
        d = dict(region_mode="region", monitor=1, region=[0, 0, 0, 0], region_window="", quiet_ms=300,
                 timeout=5000, sensitivity=2)
    elif step_type == T.REPEAT:
        d = dict(count=10)   # -1 = infinite
    elif step_type == T.LOG:
        d = dict(message="")
    elif step_type == T.COMMENT:
        d = dict(text="")
    elif step_type == T.READ_TEXT:
        # var: variable that receives the value; numbers: digits only (-> int); tries: readings before giving up
        d = dict(var="value", numbers=True, tries=3, region_mode="region", monitor=1, region=[0, 0, 0, 0],
                 region_window="")
    elif step_type == T.READ_ARROW:
        # color: the arrow's colour; strength: how strongly coloured it must be (lower for faint arrows)
        d = dict(var="arrow", color="yellow", strength=85, region_mode="region", monitor=1, region=[0, 0, 0, 0],
                 region_window="")
    elif step_type == T.FOCUS_WINDOW:
        d = dict(window="", wait=150)     # wait: ms to let the window come to the front
    else:
        d = {}
    return d


# --------------------------------------------------------------------------- #
#  Step / Macro
# --------------------------------------------------------------------------- #
@dataclass
class Step:
    type: str
    params: dict = field(default_factory=dict)
    enabled: bool = True
    comment: str = ""

    @classmethod
    def new(cls, step_type: str, **params) -> "Step":
        p = default_params(step_type)
        p.update(params)
        return cls(step_type, p)

    def clone(self) -> "Step":
        return Step(self.type, copy.deepcopy(self.params), self.enabled, self.comment)

    def to_dict(self) -> dict:
        d = {"type": self.type, "params": copy.deepcopy(self.params)}
        if not self.enabled:
            d["enabled"] = False
        if self.comment:
            d["comment"] = self.comment
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "Step":
        st = d.get("type", T.COMMENT)
        params = default_params(st)
        params.update(d.get("params", {}))
        return cls(st, params, bool(d.get("enabled", True)), str(d.get("comment", "")))

    # convenience
    @property
    def info(self) -> dict:
        return STEP_INFO.get(self.type, STEP_INFO[T.COMMENT])

    def p(self, key, default=None):
        return self.params.get(key, default)


def steps_to_json(steps: list[Step]) -> str:
    return json.dumps([s.to_dict() for s in steps])


def steps_from_json(text: str) -> list[Step]:
    return [Step.from_dict(d) for d in json.loads(text)]


def new_assets_dir() -> str:
    return tempfile.mkdtemp(prefix="macrostudio_unsaved_")


@dataclass
class Macro:
    name: str = "Untitled"
    steps: list[Step] = field(default_factory=list)
    path: str | None = None
    assets_dir: str = field(default_factory=new_assets_dir)

    # ---- assets ---------------------------------------------------------
    def asset_path(self, filename: str) -> str:
        return os.path.join(self.assets_dir, filename) if filename else ""

    def referenced_assets(self) -> set[str]:
        files = set()
        for s in self.steps:
            if s.type in IMAGE_TYPES and s.params.get("template"):
                tpl = s.params["template"]
                files.add(tpl)
                files.add(mask_name_for(tpl))
            if s.type in IMAGE_TYPES:
                for alt in s.params.get("alt_templates") or []:
                    files.add(alt)
                    files.add(mask_name_for(alt))
        return files

    def unique_asset_name(self, base: str) -> str:
        base = re.sub(r"[^\w\-]+", "_", base).strip("_") or "image"
        name = f"{base}.png"
        i = 2
        while os.path.exists(self.asset_path(name)):
            name = f"{base}_{i}.png"
            i += 1
        return name

    # ---- persistence ------------------------------------------------------
    def save(self, path: str) -> None:
        path = os.path.abspath(path)
        folder = os.path.dirname(path)
        stem = os.path.splitext(os.path.basename(path))[0]
        assets_rel = f"{stem}_assets"
        new_assets = os.path.join(folder, assets_rel)
        os.makedirs(new_assets, exist_ok=True)
        if os.path.normcase(os.path.abspath(new_assets)) != os.path.normcase(os.path.abspath(self.assets_dir)):
            for f in self.referenced_assets():
                src = os.path.join(self.assets_dir, f)
                if os.path.exists(src):
                    shutil.copy2(src, os.path.join(new_assets, f))
        data = {
            "app": APP_NAME,
            "format": FORMAT_VERSION,
            "name": stem,
            "assets": assets_rel,
            "steps": [s.to_dict() for s in self.steps],
        }
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
        os.replace(tmp, path)
        self.path = path
        self.name = stem
        self.assets_dir = new_assets

    @classmethod
    def load(cls, path: str) -> "Macro":
        path = os.path.abspath(path)
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        stem = os.path.splitext(os.path.basename(path))[0]
        assets = os.path.join(os.path.dirname(path), data.get("assets", f"{stem}_assets"))
        os.makedirs(assets, exist_ok=True)
        steps = [Step.from_dict(d) for d in data.get("steps", [])]
        return cls(name=data.get("name", stem), steps=steps, path=path, assets_dir=assets)


def mask_name_for(template: str) -> str:
    stem, _ = os.path.splitext(template)
    return f"{stem}_mask.png"


# --------------------------------------------------------------------------- #
#  Moving a macro to another monitor / screen position
# --------------------------------------------------------------------------- #
REGION_TYPES = IMAGE_TYPES | TEXT_TYPES | {T.READ_TEXT, T.READ_ARROW, T.WAIT_STILL}


def shift_steps(steps: list[Step], src: tuple, dst: tuple, scale: tuple = (1.0, 1.0),
                monitor_map: dict | None = None) -> tuple[list[Step], int]:
    """Copy of `steps` with every fixed screen position moved from the `src` origin to the `dst` origin:
    x' = dst.x + (x - src.x) * scale.x.  Covers mouse points and recorded paths, pixel checks and custom
    search regions (their size is scaled too). "Monitor N" regions follow `monitor_map`. Window regions,
    image offsets and found-image clicks are relative already and stay as they are.
    Returns (new_steps, number of steps changed)."""
    (fx, fy), (tx, ty) = src, dst
    sx, sy = scale

    def mx(x):
        return int(math.floor(tx + (x - fx) * sx + 0.5))

    def my(y):
        return int(math.floor(ty + (y - fy) * sy + 0.5))

    out, changed = [], 0
    for s in steps:
        n = copy.deepcopy(s)
        p = n.params
        before = json.dumps(p, sort_keys=True)
        if n.type in (T.MOUSE, T.IF_PIXEL) and p.get("x") is not None and p.get("y") is not None:
            p["x"], p["y"] = mx(p["x"]), my(p["y"])
        if n.type == T.MOUSE and p.get("path"):
            p["path"] = [[mx(pt[0]), my(pt[1])] + list(pt[2:]) for pt in p["path"]]
        if p.get("on_fail") == "click" and p.get("fail_x") is not None and p.get("fail_y") is not None:
            p["fail_x"], p["fail_y"] = mx(p["fail_x"]), my(p["fail_y"])
        if n.type in REGION_TYPES:
            mode = p.get("region_mode")
            if mode == "region":
                x, y, w, h = [int(v) for v in p.get("region", [0, 0, 0, 0])]
                if w and h:
                    p["region"] = [mx(x), my(y), max(1, int(math.floor(w * sx + 0.5))), max(1, int(math.floor(h * sy + 0.5)))]
            elif mode == "monitor" and monitor_map:
                p["monitor"] = monitor_map.get(int(p.get("monitor", 1)), p.get("monitor", 1))
        if json.dumps(p, sort_keys=True) != before:
            changed += 1
        out.append(n)
    return out, changed


def screen_points(steps: list[Step]) -> list[tuple[int, int]]:
    """Every fixed screen position used by the macro (to guess which monitor it was made on)."""
    pts = []
    for s in steps:
        p = s.params
        if s.type in (T.MOUSE, T.IF_PIXEL) and p.get("x") is not None and p.get("y") is not None:
            pts.append((int(p["x"]), int(p["y"])))
        if p.get("on_fail") == "click" and p.get("fail_x") is not None and p.get("fail_y") is not None:
            pts.append((int(p["fail_x"]), int(p["fail_y"])))
        if s.type in REGION_TYPES and p.get("region_mode") == "region":
            x, y, w, h = [int(v) for v in p.get("region", [0, 0, 0, 0])]
            if w and h:
                pts.append((x + w // 2, y + h // 2))
    return pts


def monitor_copy_stem(stem: str, dst: tuple) -> str:
    """'Farm' -> 'Farm_1920x0'. A copy of a copy replaces the old suffix instead of stacking them."""
    stem = re.sub(r"_-?\d+x-?\d+$", "", stem)
    return f"{stem}_{int(dst[0])}x{int(dst[1])}"


# --------------------------------------------------------------------------- #
#  Structure analysis
# --------------------------------------------------------------------------- #
@dataclass
class Structure:
    depth: list[int]
    errors: dict[int, str]
    labels: dict[str, int]
    # if_idx -> (else_idx|None, endif_idx); else_idx -> endif_idx
    if_map: dict[int, tuple]
    else_map: dict[int, int]
    # repeat_idx <-> end_idx ; break_idx -> end_idx
    rep_end: dict[int, int]
    end_rep: dict[int, int]
    break_end: dict[int, int]
    subs: dict = field(default_factory=dict)       # sub name -> SUB index
    sub_end: dict = field(default_factory=dict)    # SUB index -> END SUB index
    when_end: dict = field(default_factory=dict)   # WHEN index -> END WHEN index
    owner: list = field(default_factory=list)      # per step: index of the SUB / WHEN it is inside, or None

    @property
    def ok(self) -> bool:
        return not self.errors

    def block_range(self, i: int) -> tuple[int, int]:
        """Inclusive range of the block opened at index i (or (i, i))."""
        if i in self.if_map:
            return i, self.if_map[i][1]
        if i in self.rep_end:
            return i, self.rep_end[i]
        if i in self.sub_end:
            return i, self.sub_end[i]
        if i in self.when_end:
            return i, self.when_end[i]
        return i, i


_VAR_REF = re.compile(r"\{\$(\w+)\}")


def window_names(steps: list[Step]) -> list[str]:
    """Named windows a macro uses (Focus window steps and 'Window' search regions), in order of appearance.
    A name written as {$var} is taken from the CALL steps that set that variable to a quoted name."""
    out: list[str] = []
    via_var: set[str] = set()

    def add(n):
        n = str(n).strip()
        if n and n not in out:
            out.append(n)
    for s in steps:
        n = ""
        if s.type == T.FOCUS_WINDOW:
            n = str(s.params.get("window", "")).strip()
        elif s.params.get("region_mode") == "window":
            n = str(s.params.get("region_window", "")).strip()
        refs = _VAR_REF.findall(n)
        if refs:
            via_var.update(refs)
        else:
            add(n)
    if via_var:
        for s in steps:
            if s.type == T.CALL:
                for var, expr in s.params.get("args") or []:
                    m = re.fullmatch(r'\s*"((?:[^"\\]|\\.)*)"\s*', str(expr))
                    if str(var).lstrip("$") in via_var and m:
                        add(m.group(1))
    return out


def call_args_text(args) -> str:
    """[[var, expr], ...] -> '$win = "Storm", $card = "tempest.png"'"""
    return ", ".join(f"${str(v).lstrip('$')} = {e}" for v, e in (args or []))


def parse_call_args(text: str) -> list:
    """'$win = "Storm", $n = 2' -> [["win", '"Storm"'], ["n", "2"]]. Raises ValueError on bad input."""
    out, cur, inq, depth = [], "", False, 0
    parts = []
    i = 0
    text = text or ""
    while i < len(text):
        ch = text[i]
        if inq:
            cur += ch
            if ch == "\\" and i + 1 < len(text):
                cur += text[i + 1]
                i += 1
            elif ch == '"':
                inq = False
        elif ch == '"':
            inq = True
            cur += ch
        elif ch in "([":
            depth += 1
            cur += ch
        elif ch in ")]":
            depth -= 1
            cur += ch
        elif ch == "," and depth == 0:
            parts.append(cur)
            cur = ""
        else:
            cur += ch
        i += 1
    parts.append(cur)
    for part in parts:
        if not part.strip():
            continue
        m = re.fullmatch(r"\s*\$?([A-Za-z_]\w*)\s*=\s*(.+?)\s*", part)
        if not m:
            raise ValueError(f"'{part.strip()}' should look like $name = value")
        out.append([m.group(1), m.group(2)])
    return out


def analyze(steps: list[Step]) -> Structure:
    n = len(steps)
    depth = [0] * n
    errors: dict[int, str] = {}
    labels: dict[str, int] = {}
    if_map: dict[int, tuple] = {}
    else_map: dict[int, int] = {}
    rep_end: dict[int, int] = {}
    end_rep: dict[int, int] = {}
    break_end: dict[int, int] = {}
    subs: dict[str, int] = {}
    sub_end: dict[int, int] = {}
    when_end: dict[int, int] = {}
    owner: list = [None] * n
    stack: list[list] = []   # [kind, idx, else_idx, breaks]
    cur_owner = None
    d = 0
    names = {"if": "IF", "rep": "REPEAT", "sub": "SUB", "when": "WHEN"}
    for i, s in enumerate(steps):
        t = s.type
        owner[i] = cur_owner
        if not s.enabled:
            depth[i] = d
            continue
        if t in IF_TYPES:
            depth[i] = d
            stack.append(["if", i, None, []])
            d += 1
        elif t in (T.SUB, T.WHEN_IMAGE, T.WHEN_TEXT):
            kind = "sub" if t == T.SUB else "when"
            depth[i] = d
            if stack:
                errors[i] = (f"{names[kind]} can't be inside {names[stack[-1][0]]} (line {stack[-1][1] + 1}) - "
                             "subroutines and triggers go at the top level")
            stack.append([kind, i, None, []])
            d += 1
            cur_owner = i
            if t == T.SUB:
                name = str(s.params.get("name", "")).strip()
                if not name:
                    errors.setdefault(i, "Subroutine has no name")
                elif name in subs:
                    errors.setdefault(i, f"Duplicate subroutine '{name}' (also line {subs[name] + 1})")
                else:
                    subs[name] = i
        elif t in (T.END_SUB, T.END_WHEN):
            kind = "sub" if t == T.END_SUB else "when"
            word = "END SUB" if kind == "sub" else "END WHEN"
            if stack and stack[-1][0] == kind:
                _, o, _e, _b = stack.pop()
                d -= 1
                depth[i] = d
                (sub_end if kind == "sub" else when_end)[o] = i
                cur_owner = next((e[1] for e in reversed(stack) if e[0] in ("sub", "when")), None)
            else:
                errors[i] = (f"{word} found but the open block is {names[stack[-1][0]]} (line {stack[-1][1] + 1})"
                             if stack else f"{word} without a matching {names[kind]}")
                depth[i] = max(d - 1, 0)
        elif t == T.ELSE:
            if stack and stack[-1][0] == "if" and stack[-1][2] is None:
                stack[-1][2] = i
                depth[i] = d - 1
            else:
                errors[i] = "ELSE without a matching IF"
                depth[i] = max(d - 1, 0)
        elif t == T.ENDIF:
            if stack and stack[-1][0] == "if":
                _, o, e, _b = stack.pop()
                d -= 1
                depth[i] = d
                if_map[o] = (e, i)
                if e is not None:
                    else_map[e] = i
            else:
                errors[i] = (f"ENDIF found but the open block is {names[stack[-1][0]]} (line {stack[-1][1] + 1})"
                             if stack else "ENDIF without a matching IF")
                depth[i] = max(d - 1, 0)
        elif t == T.REPEAT:
            depth[i] = d
            stack.append(["rep", i, None, []])
            d += 1
        elif t == T.END_REPEAT:
            if stack and stack[-1][0] == "rep":
                _, o, _e, breaks = stack.pop()
                d -= 1
                depth[i] = d
                rep_end[o] = i
                end_rep[i] = o
                for b in breaks:
                    break_end[b] = i
            else:
                errors[i] = (f"END REPEAT found but the open block is {names[stack[-1][0]]} "
                             f"(line {stack[-1][1] + 1})" if stack else "END REPEAT without a matching REPEAT")
                depth[i] = max(d - 1, 0)
        elif t == T.BREAK:
            depth[i] = d
            for entry in reversed(stack):
                if entry[0] == "rep":
                    entry[3].append(i)
                    break
                if entry[0] in ("sub", "when"):
                    errors[i] = "BREAK outside of a REPEAT block (in this subroutine / trigger)"
                    break
            else:
                errors[i] = "BREAK outside of a REPEAT block"
        else:
            depth[i] = d
            if t == T.LABEL:
                name = str(s.params.get("name", "")).strip()
                if not name:
                    errors[i] = "Label has no name"
                elif name in labels:
                    errors[i] = f"Duplicate label '{name}' (also line {labels[name] + 1})"
                else:
                    labels[name] = i
            elif t == T.RETURN and cur_owner is None:
                errors[i] = "RETURN outside of a subroutine or trigger"
    for kind, o, _e, _b in stack:
        errors[o] = {"if": "IF without ENDIF", "rep": "REPEAT without END REPEAT", "sub": "SUB without END SUB",
                     "when": "WHEN without END WHEN"}[kind]
    for i, s in enumerate(steps):
        if not s.enabled:
            continue
        p = s.params
        targets = []
        if s.type == T.GOTO:
            targets.append(str(p.get("name", "")).strip())
        elif s.type in FIND_TYPES and p.get("on_fail") == "goto":
            targets.append(str(p.get("fail_label", "")).strip())
        for target in targets:
            if target not in labels:
                errors.setdefault(i, f"Unknown label '{target}'")
            elif owner[labels[target]] is not None and owner[labels[target]] != owner[i]:
                what = "subroutine" if steps[owner[labels[target]]].type == T.SUB else "trigger"
                errors.setdefault(i, f"'{target}' is inside a {what} (line {owner[labels[target]] + 1}) - "
                                     + ("use CALL to run a subroutine" if what == "subroutine" else
                                        "a trigger's steps only run when it fires"))
        if s.type in WHEN_TYPES and p.get("after") == "goto":
            target = str(p.get("after_label", "")).strip()
            if target not in labels:
                errors.setdefault(i, f"Unknown label '{target}'")
            elif owner[labels[target]] is not None:
                errors.setdefault(i, f"'{target}' must be a label outside subroutines / triggers")
        if s.type == T.CALL:
            name = str(p.get("name", "")).strip()
            if name not in subs:
                errors.setdefault(i, f"Unknown subroutine '{name}'" if name else "No subroutine chosen")
        if s.type in IMAGE_TYPES and not p.get("template"):
            errors.setdefault(i, "No image yet - double-click the step to capture it")
        if s.type in TEXT_TYPES and not str(p.get("text", "")).strip():
            errors.setdefault(i, "No text to look for")
        if (s.type in IMAGE_TYPES or s.type in TEXT_TYPES) and p.get("region_mode") == "region" \
                and not all(list(p.get("region", [0, 0, 0, 0]))[2:]):
            errors.setdefault(i, "No search area yet - double-click the step and draw it")
        if s.type in FIND_TYPES and p.get("verify") in ("image_gone", "image_appears") and not p.get("verify_image"):
            errors.setdefault(i, "Check-the-click needs an image to look for")
        if s.type == T.READ_ARROW:
            if not re.fullmatch(r"[A-Za-z_]\w*", str(p.get("var", "")).strip().lstrip("$")):
                errors.setdefault(i, "Needs a variable name (letters, digits, _)")
            elif p.get("region_mode") == "region" and not all(p.get("region", [0, 0, 0, 0])[2:]):
                errors.setdefault(i, "No area to watch - double-click the step and draw around where the arrows appear")
        if s.type == T.READ_TEXT:
            if not re.fullmatch(r"[A-Za-z_]\w*", str(p.get("var", "")).strip().lstrip("$")):
                errors.setdefault(i, "Needs a variable name (letters, digits, _)")
            elif p.get("region_mode") == "region" and not all(p.get("region", [0, 0, 0, 0])[2:]):
                errors.setdefault(i, "No area to read - double-click the step and draw around the number")
        if s.type == T.WAIT_STILL and p.get("region_mode") == "region" and not all(p.get("region", [0, 0, 0, 0])[2:]):
            errors.setdefault(i, "No area to watch - double-click the step and draw it")
        if s.type == T.FOCUS_WINDOW and not str(p.get("window", "")).strip():
            errors.setdefault(i, "No window name")
        if s.type in REGION_TYPES and p.get("region_mode") == "window" and not str(p.get("region_window", "")).strip():
            errors.setdefault(i, "Search region 'Window' needs a window name")
    return Structure(depth, errors, labels, if_map, else_map, rep_end, end_rep, break_end, subs, sub_end,
                     when_end, owner)


def block_problems(steps: list[Step]) -> str | None:
    """None if `steps` is a self-contained piece (every IF / REPEAT / SUB / WHEN in it is closed in it)."""
    st = analyze(steps)
    for i, msg in sorted(st.errors.items()):
        if any(w in msg for w in ("without", "found but the open block", "can't be inside", "ELSE")):
            return f"step {i + 1}: {msg}"
    return None
