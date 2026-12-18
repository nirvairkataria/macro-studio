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


IF_TYPES = {T.IF_VAR, T.IF_PIXEL, T.IF_IMAGE, T.IF_TEXT}
IMAGE_TYPES = {T.IF_IMAGE, T.FIND_IMAGE}
OPENERS = IF_TYPES | {T.REPEAT}
CLOSERS = {T.ENDIF, T.END_REPEAT}
# steps that are inserted without opening an edit dialog
NO_DIALOG_TYPES = {T.ELSE, T.ENDIF, T.END_REPEAT, T.BREAK, T.STOP}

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
        d.update(then="left", offset_x=0, offset_y=0, random=0, timeout=DEFAULT_FIND_TIMEOUT_MS,
                 on_fail="continue", fail_label="")
    elif step_type == T.IF_TEXT:
        d = text_defaults()
        d["negate"] = False
    elif step_type == T.FIND_TEXT:
        d = text_defaults()
        d.update(then="left", offset_x=0, offset_y=0, random=0, timeout=DEFAULT_FIND_TIMEOUT_MS,
                 on_fail="continue", fail_label="")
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
REGION_TYPES = IMAGE_TYPES | {T.IF_TEXT, T.FIND_TEXT, T.READ_TEXT}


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

    @property
    def ok(self) -> bool:
        return not self.errors

    def block_range(self, i: int) -> tuple[int, int]:
        """Inclusive range of the block opened at index i (or (i, i))."""
        if i in self.if_map:
            return i, self.if_map[i][1]
        if i in self.rep_end:
            return i, self.rep_end[i]
        return i, i


def window_names(steps: list[Step]) -> list[str]:
    """Named windows a macro uses (Focus window steps and 'Window' search regions), in order of appearance."""
    out: list[str] = []
    for s in steps:
        n = ""
        if s.type == T.FOCUS_WINDOW:
            n = str(s.params.get("window", "")).strip()
        elif s.params.get("region_mode") == "window":
            n = str(s.params.get("region_window", "")).strip()
        if n and n not in out:
            out.append(n)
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
    stack: list[list] = []   # [kind, idx, else_idx, breaks]
    d = 0
    for i, s in enumerate(steps):
        t = s.type
        if not s.enabled:
            depth[i] = d
            continue
        if t in IF_TYPES:
            depth[i] = d
            stack.append(["if", i, None, []])
            d += 1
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
                errors[i] = ("ENDIF found but the open block is a REPEAT (line %d)" % (stack[-1][1] + 1)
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
                errors[i] = ("END REPEAT found but the open block is an IF (line %d)" % (stack[-1][1] + 1)
                             if stack else "END REPEAT without a matching REPEAT")
                depth[i] = max(d - 1, 0)
        elif t == T.BREAK:
            depth[i] = d
            for entry in reversed(stack):
                if entry[0] == "rep":
                    entry[3].append(i)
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
    for kind, o, _e, _b in stack:
        errors[o] = "IF without ENDIF" if kind == "if" else "REPEAT without END REPEAT"
    for i, s in enumerate(steps):
        if not s.enabled:
            continue
        target = None
        if s.type == T.GOTO:
            target = str(s.params.get("name", "")).strip()
        elif s.type in (T.FIND_IMAGE, T.FIND_TEXT) and s.params.get("on_fail") == "goto":
            target = str(s.params.get("fail_label", "")).strip()
        if target is not None and target not in labels:
            errors.setdefault(i, f"Unknown label '{target}'")
        if s.type in IMAGE_TYPES and not s.params.get("template"):
            errors.setdefault(i, "No image yet - double-click the step to capture it")
        if s.type in (T.IF_TEXT, T.FIND_TEXT) and not str(s.params.get("text", "")).strip():
            errors.setdefault(i, "No text to look for")
        if s.type == T.READ_TEXT:
            if not re.fullmatch(r"[A-Za-z_]\w*", str(s.params.get("var", "")).strip().lstrip("$")):
                errors.setdefault(i, "Needs a variable name (letters, digits, _)")
            elif s.params.get("region_mode") == "region" and not all(s.params.get("region", [0, 0, 0, 0])[2:]):
                errors.setdefault(i, "No area to read - double-click the step and draw around the number")
        if s.type == T.FOCUS_WINDOW and not str(s.params.get("window", "")).strip():
            errors.setdefault(i, "No window name")
        if (s.type in IMAGE_TYPES | {T.IF_TEXT, T.FIND_TEXT, T.READ_TEXT} and s.params.get("region_mode") == "window"
                and not str(s.params.get("region_window", "")).strip()):
            errors.setdefault(i, "Search region 'Window' needs a window name")
    return Structure(depth, errors, labels, if_map, else_map, rep_end, end_rep, break_end)
