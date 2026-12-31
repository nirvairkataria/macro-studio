"""
dsl.py - the "Simple Code View" language.

One step per line.  Indentation is cosmetic (generated automatically).

    LABEL : roam_loop
    IF IMAGE FOUND "enemy3.png" [Mask: Diamond, Scale: 0.50-1.50, Tol: 20%, Region: (100,200,400,400)]
        CLICK MATCH LEFT [Random: 4]
        SET $feinted = 1
        GOTO : combat_loop
    ELSE
        CLICK LEFT (840, 520)
        WAIT 1500
    ENDIF

    // KEY PRESS "w"           <- "//" prefix = disabled step
    # a comment line           <- comment step
    WAIT 500 ; trailing note   <- text after ';' is the step's comment column
"""
from __future__ import annotations

import re

from models import (COMPARE_OPS, DEFAULT_FIND_TIMEOUT_MS, SHAPE_NAMES, Step, T, analyze, call_args_text,
                    default_params, fmt_ms, fmt_secs, parse_call_args)


class DslError(Exception):
    pass


# --------------------------------------------------------------------------- #
#  Formatting helpers
# --------------------------------------------------------------------------- #
def q(s) -> str:
    s = "" if s is None else str(s)
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def fnum(v) -> str:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return str(v)
    if f.is_integer():
        return str(int(f))
    return f"{f:.2f}".rstrip("0").rstrip(".")


def fpt(x, y) -> str:
    return f"({int(x)}, {int(y)})"


def has_point(p: dict) -> bool:
    return p.get("x") is not None and p.get("y") is not None


def region_text(p: dict) -> str:
    mode = p.get("region_mode", "desktop")
    if mode == "monitor":
        return f"Monitor {int(p.get('monitor', 1))}"
    if mode == "region":
        r = p.get("region", [0, 0, 0, 0])
        return "(" + ",".join(str(int(v)) for v in r) + ")"
    if mode == "window":
        return f"Window {q(p.get('region_window', ''))}"
    return "Desktop"


def image_opts(p: dict) -> list[str]:
    o = [f"Mask: {SHAPE_NAMES.get(p.get('shape', 'rect'), 'Rectangle')}"]
    smin, smax = float(p.get("scale_min", 1)), float(p.get("scale_max", 1))
    o.append(f"Scale: {smin:.2f}-{smax:.2f}" if smin != smax else f"Scale: {smin:.2f}")
    if smin != smax and abs(float(p.get("scale_step", 0.05)) - 0.05) > 1e-9:
        o.append(f"Step: {float(p['scale_step']):.2f}")
    o.append(f"Tol: {fnum(p.get('tolerance', 20))}%")
    o.append(f"Region: {region_text(p)}")
    if p.get("method", "ccoeff") != "ccoeff":
        o.append(f"Method: {p['method'].upper()}")
    if p.get("grayscale"):
        o.append("Gray: yes")
    if p.get("color_check"):
        o.append("ColorCheck: yes")
    if p.get("match_mode", "template") == "features":
        o.append("Mode: Features")
        if float(p.get("rotation", 0) or 0) != 180:
            o.append(f"Rotate: {fnum(p.get('rotation', 0))}")
        if p.get("perspective"):
            o.append("Perspective: yes")
    elif float(p.get("rotation", 0) or 0):
        o.append(f"Rotate: {fnum(p.get('rotation', 0))}")
    if not p.get("detail_check", True):
        o.append("Detail: off")
    if p.get("alt_templates"):
        o.append("Also: (" + ", ".join(q(a) for a in p["alt_templates"]) + ")")
    return o


def text_opts(p: dict) -> list[str]:
    o = [f"Region: {region_text(p)}"]
    if p.get("case"):
        o.append("Case: yes")
    if not p.get("whole_word", True):
        o.append("Whole: no")
    if float(p.get("similarity", 100)) < 100:
        o.append(f"Similar: {fnum(p['similarity'])}%")
    if p.get("lookalikes"):
        o.append("Lookalikes: yes")
    if float(p.get("min_conf", 0) or 0) > 0:
        o.append(f"MinConf: {fnum(p['min_conf'])}%")
    if int(p.get("occurrence", 1) or 1) > 1:
        o.append(f"Index: {int(p['occurrence'])}")
    if p.get("alt_texts"):
        o.append("Also: (" + ", ".join(q(a) for a in p["alt_texts"]) + ")")
    return o


def find_opts(p: dict) -> list[str]:
    o = [f"Then: {then_text(p.get('then', 'none'))}"]
    if int(p.get("hover_ms", 0) or 0) > 0:
        o.append(f"Hover: {int(p['hover_ms'])}ms")
    if p.get("offset_x") or p.get("offset_y"):
        o.append(f"Offset: ({int(p.get('offset_x', 0))}, {int(p.get('offset_y', 0))})")
    if p.get("random"):
        o.append(f"Random: {int(p['random'])}")
    if int(p.get("timeout", 0) or 0) != DEFAULT_FIND_TIMEOUT_MS:
        t = int(p.get("timeout", 0) or 0)
        o.append(f"Timeout: {fmt_secs(t).replace(' ', '') if t else 'Once'}")
    of = p.get("on_fail", "continue")
    if of == "goto":
        o.append(f"OnFail: Goto {p.get('fail_label', '')}")
    elif of == "stop":
        o.append("OnFail: Stop")
    elif of == "click":
        o.append(f"OnFail: Click ({int(p.get('fail_x', 0) or 0)}, {int(p.get('fail_y', 0) or 0)})")
    if int(p.get("settle_ms", 0) or 0) > 0:
        o.append(f"Settle: {int(p['settle_ms'])}ms")
    o += verify_opts(p)
    return o


def verify_opts(p: dict) -> list[str]:
    v = p.get("verify", "none")
    if v in (None, "", "none"):
        return []
    o = [{"gone": "Verify: Gone", "changed": "Verify: Changed",
          "image_gone": f"Verify: Gone {q(p.get('verify_image', ''))}",
          "image_appears": f"Verify: Appears {q(p.get('verify_image', ''))}"}.get(v, "Verify: Gone")]
    if v in ("image_gone", "image_appears") and int(p.get("verify_tol", 20)) != 20:
        o.append(f"VerifyTol: {fnum(p['verify_tol'])}%")
    if int(p.get("verify_wait", 600)) != 600:
        o.append(f"VerifyWait: {int(p['verify_wait'])}ms")
    if int(p.get("retries", 2)) != 2:
        o.append(f"Retries: {int(p['retries'])}")
    return o


def trigger_opts(p: dict) -> list[str]:
    o = [f"Every: {fmt_secs(p.get('every_ms', 2000)).replace(' ', '')}"]
    a = p.get("after", "resume")
    o.append("After: " + {"resume": "Resume", "restart": "Restart", "stop": "Stop"}.get(
        a, f"Goto {p.get('after_label', '')}"))
    if int(p.get("cooldown_ms", 3000)) != 3000:
        o.append(f"Cooldown: {fmt_secs(p['cooldown_ms']).replace(' ', '')}")
    return o


def _verify_desc(p: dict) -> list[str]:
    out = []
    if int(p.get("settle_ms", 0) or 0) > 0:
        out.append(f"wait till still {int(p['settle_ms'])} ms")
    v = p.get("verify", "none")
    if v and v != "none":
        what = {"gone": "it's gone", "changed": "the spot changed",
                "image_gone": f"{p.get('verify_image', '')} is gone",
                "image_appears": f"{p.get('verify_image', '')} appears"}.get(v, v)
        out.append(f"check {what} (×{int(p.get('retries', 2)) + 1})")
    return out


def then_text(v: str) -> str:
    return {"none": "None", "move": "Move", "left": "Click Left", "right": "Click Right",
            "middle": "Click Middle", "double": "Double Click"}.get(v, "None")


def step_to_line(s: Step) -> str:
    p = s.params
    t = s.type
    if t == T.MOUSE:
        a = p.get("action", "click")
        btn = str(p.get("button", "left")).upper()
        pt = (" " + fpt(p["x"], p["y"])) if has_point(p) else ""
        if a == "move" and len(p.get("path") or []) >= 2:
            pts = " ".join(f"({int(x)}, {int(y)}, {int(t)})" for x, y, t in p["path"])
            line = f"MOVE PATH {pts}"
            if int(p.get("duration", 0) or 0) and int(p["duration"]) != int(p["path"][-1][2]):
                line += f" [Duration: {int(p['duration'])}]"
            return line
        if a == "move":
            line = "MOVE" + (pt or " (0, 0)")
            if int(p.get("duration", 0) or 0):
                line += f" [Duration: {int(p['duration'])}]"
            return line
        if a == "scroll":
            return f"SCROLL {int(p.get('amount', 3))}{pt}"
        kw = {"click": "CLICK", "double": "DOUBLECLICK", "down": "MOUSEDOWN", "up": "MOUSEUP"}[a]
        return f"{kw} {btn}{pt}"
    if t == T.CLICK_MATCH:
        o = []
        a = p.get("action", "click")
        if a != "click":
            o.append(f"Type: {a.capitalize()}")
        if p.get("offset_x") or p.get("offset_y"):
            o.append(f"Offset: ({int(p.get('offset_x', 0))}, {int(p.get('offset_y', 0))})")
        if p.get("random"):
            o.append(f"Random: {int(p['random'])}")
        return f"CLICK MATCH {str(p.get('button', 'left')).upper()}" + (f" [{', '.join(o)}]" if o else "")
    if t == T.KEY:
        line = f"KEY {p.get('action', 'press').upper()} {q(p.get('key', ''))}"
        if p.get("action", "press") == "press" and int(p.get("hold", 0) or 0):
            line += f" [Hold: {int(p['hold'])}]"
        return line
    if t == T.TYPE:
        line = f"TYPE {q(p.get('text', ''))}"
        if int(p.get("interval", 0) or 0):
            line += f" [Interval: {int(p['interval'])}]"
        return line
    if t == T.WAIT:
        return f"WAIT {int(p.get('ms', 0))}"
    if t == T.RANDOM_WAIT:
        return f"WAIT RANDOM {int(p.get('min', 0))} {int(p.get('max', 0))}"
    if t == T.LABEL:
        return f"LABEL : {p.get('name', '')}"
    if t == T.GOTO:
        return f"GOTO : {p.get('name', '')}"
    if t == T.SET_VAR:
        return f"SET ${p.get('name', '')} = {p.get('expr', '')}"
    if t == T.IF_VAR:
        return f"IF ${p.get('name', '')} {p.get('op', '==')} {p.get('value', '')}"
    if t == T.IF_PIXEL:
        neg = "NOT MATCHES" if p.get("negate") else "MATCHES"
        return (f"IF PIXEL AT {fpt(p.get('x', 0), p.get('y', 0))} {neg} {str(p.get('color', '#FFFFFF')).upper()}"
                f" [Tol: {fnum(p.get('tolerance', 10))}%]")
    if t == T.IF_IMAGE:
        neg = "NOT FOUND" if p.get("negate") else "FOUND"
        return f"IF IMAGE {neg} {q(p.get('template', ''))} [{', '.join(image_opts(p))}]"
    if t == T.IF_TEXT:
        neg = "NOT FOUND" if p.get("negate") else "FOUND"
        return f"IF TEXT {neg} {q(p.get('text', ''))} [{', '.join(text_opts(p))}]"
    if t == T.FIND_IMAGE:
        return f"FIND IMAGE {q(p.get('template', ''))} [{', '.join(image_opts(p) + find_opts(p))}]"
    if t == T.FIND_TEXT:
        return f"FIND TEXT {q(p.get('text', ''))} [{', '.join(text_opts(p) + find_opts(p))}]"
    if t == T.ELSE:
        return "ELSE"
    if t == T.ENDIF:
        return "ENDIF"
    if t == T.REPEAT:
        c = int(p.get("count", 1))
        return "REPEAT INFINITE" if c < 0 else f"REPEAT {c}"
    if t == T.END_REPEAT:
        return "END REPEAT"
    if t == T.BREAK:
        return "BREAK"
    if t == T.LOG:
        return f"LOG {q(p.get('message', ''))}"
    if t == T.STOP:
        return "STOP"
    if t == T.COMMENT:
        return f"# {p.get('text', '')}"
    if t == T.READ_TEXT:
        o = [f"Region: {region_text(p)}"]
        if int(p.get("tries", 3) or 1) != 3:
            o.append(f"Tries: {int(p.get('tries', 3) or 1)}")
        what = "NUMBER" if p.get("numbers", True) else "TEXT"
        return f"READ {what} ${str(p.get('var', '')).lstrip('$')} [{', '.join(o)}]"
    if t == T.READ_ARROW:
        o = [f"Color: {str(p.get('color', 'yellow')).capitalize()}", f"Region: {region_text(p)}"]
        if int(p.get("strength", 85)) != 85:
            o.append(f"Strength: {int(p.get('strength', 85))}")
        return f"READ ARROW ${str(p.get('var', '')).lstrip('$')} [{', '.join(o)}]"
    if t == T.FOCUS_WINDOW:
        w = int(p.get("wait", 150) or 0)
        return f"FOCUS WINDOW {q(p.get('window', ''))}" + (f" [Wait: {w}]" if w != 150 else "")
    if t == T.SUB:
        return f"SUB {p.get('name', '')}"
    if t == T.END_SUB:
        return "END SUB"
    if t == T.CALL:
        args = call_args_text(p.get("args"))
        return f"CALL {p.get('name', '')}" + (f" ({args})" if args else "")
    if t == T.RETURN:
        return "RETURN"
    if t == T.WHEN_IMAGE:
        neg = "NOT FOUND" if p.get("negate") else "FOUND"
        return f"WHEN IMAGE {neg} {q(p.get('template', ''))} [{', '.join(image_opts(p) + trigger_opts(p))}]"
    if t == T.WHEN_TEXT:
        neg = "NOT FOUND" if p.get("negate") else "FOUND"
        return f"WHEN TEXT {neg} {q(p.get('text', ''))} [{', '.join(text_opts(p) + trigger_opts(p))}]"
    if t == T.END_WHEN:
        return "END WHEN"
    if t == T.WAIT_STILL:
        o = [f"Region: {region_text(p)}", f"Quiet: {int(p.get('quiet_ms', 300))}ms",
             f"Timeout: {fmt_secs(p.get('timeout', 5000)).replace(' ', '')}"]
        if float(p.get("sensitivity", 2)) != 2:
            o.append(f"Sensitivity: {fnum(p['sensitivity'])}%")
        return f"WAIT STILL [{', '.join(o)}]"
    return f"# unknown step {t}"


def to_script(steps: list[Step]) -> str:
    st = analyze(steps)
    out = []
    for i, s in enumerate(steps):
        line = step_to_line(s)
        if s.comment and s.type != T.COMMENT:
            line += f" ; {s.comment}"
        if not s.enabled:
            line = "// " + line
        out.append("    " * st.depth[i] + line)
    return "\n".join(out) + ("\n" if out else "")


# --------------------------------------------------------------------------- #
#  Human-readable description for the List View
# --------------------------------------------------------------------------- #
def describe(s: Step) -> tuple[str, str]:
    p = s.params
    t = s.type
    if t == T.MOUSE:
        a = p.get("action", "click")
        btn = str(p.get("button", "left")).capitalize()
        where = fpt(p["x"], p["y"]) if has_point(p) else "at current position"
        if a == "move" and len(p.get("path") or []) >= 2:
            path = p["path"]
            dur = int(p.get("duration", 0) or 0) or int(path[-1][2])
            return "Mouse move (recorded path)", (f"{fpt(path[0][0], path[0][1])} → {fpt(path[-1][0], path[-1][1])}"
                                                  f"   {len(path)} points · {fmt_ms(dur)}")
        if a == "move":
            dur = f"  over {fmt_ms(p.get('duration', 0))}" if int(p.get("duration", 0) or 0) else ""
            return "Mouse move", where + dur
        if a == "scroll":
            amt = int(p.get("amount", 3))
            return "Mouse wheel", f"{'up' if amt > 0 else 'down'} {abs(amt)}  {where}"
        title = {"click": f"{btn} click", "double": f"{btn} double click",
                 "down": f"{btn} button down", "up": f"{btn} button up"}[a]
        return title, where
    if t == T.CLICK_MATCH:
        a = p.get("action", "click")
        extra = []
        if p.get("offset_x") or p.get("offset_y"):
            extra.append(f"offset ({int(p.get('offset_x', 0))}, {int(p.get('offset_y', 0))})")
        if p.get("random"):
            extra.append(f"random ±{int(p['random'])} px")
        verb = {"click": "click", "double": "double click", "move": "move to"}.get(a, a)
        return "Click found image", f"{str(p.get('button', 'left')).capitalize()} {verb} centre of last match" + (
            ", " + ", ".join(extra) if extra else "")
    if t == T.KEY:
        a = p.get("action", "press")
        hold = f"  (hold {int(p.get('hold', 0))} ms)" if a == "press" and int(p.get("hold", 0) or 0) else ""
        return {"press": "Key press", "down": "Key down", "up": "Key up"}[a], f"{p.get('key', '')}{hold}"
    if t == T.TYPE:
        return "Type text", q(p.get("text", ""))
    if t == T.WAIT:
        return "Wait", fmt_ms(p.get("ms", 0))
    if t == T.RANDOM_WAIT:
        return "Random wait", f"{fmt_ms(p.get('min', 0))}  –  {fmt_ms(p.get('max', 0))}"
    if t == T.LABEL:
        return "Label", str(p.get("name", ""))
    if t == T.GOTO:
        return "Goto", "→ " + str(p.get("name", ""))
    if t == T.SET_VAR:
        return "Set variable", f"${p.get('name', '')} = {p.get('expr', '')}"
    if t == T.IF_VAR:
        return "If variable", f"${p.get('name', '')} {p.get('op', '==')} {p.get('value', '')}"
    if t == T.IF_PIXEL:
        return ("If pixel NOT" if p.get("negate") else "If pixel"), \
            f"{fpt(p.get('x', 0), p.get('y', 0))} = {str(p.get('color', '')).upper()}  ±{fnum(p.get('tolerance', 10))}%"
    if t in (T.IF_IMAGE, T.FIND_IMAGE):
        smin, smax = float(p.get("scale_min", 1)), float(p.get("scale_max", 1))
        sc = f"{smin:.2f}x" if smin == smax else f"{smin:.2f}–{smax:.2f}x"
        rot = float(p.get("rotation", 0) or 0)
        how = ""
        if p.get("match_mode") == "features":
            how = " · features" + (" + perspective" if p.get("perspective") else "")
            if rot < 180:
                how += f" ±{fnum(rot)}°"
        elif rot:
            how = f" · ±{fnum(rot)}°"
        detail = (f"{p.get('template') or '(no image)'}   {SHAPE_NAMES.get(p.get('shape', 'rect'))} · {sc}{how} · "
                  f"tol {fnum(p.get('tolerance', 20))}% · {region_text(p)}")
        if p.get("alt_templates"):
            detail += f" · +{len(p['alt_templates'])} extra look{'s' if len(p['alt_templates']) != 1 else ''}"
        if t == T.IF_IMAGE:
            return ("If image NOT found" if p.get("negate") else "If image found"), detail
        extra = []
        if p.get("then", "none") != "none":
            extra.append(then_text(p["then"]).lower())
            if int(p.get("hover_ms", 0) or 0) > 0:
                extra[-1] += f" (hover {int(p['hover_ms'])} ms)"
        if int(p.get("timeout", 0) or 0):
            extra.append(f"wait ≤ {fmt_secs(p['timeout'])}")
        if p.get("on_fail") == "goto":
            extra.append(f"else goto {p.get('fail_label', '')}")
        elif p.get("on_fail") == "stop":
            extra.append("else stop")
        elif p.get("on_fail") == "click":
            extra.append(f"else click ({int(p.get('fail_x', 0) or 0)}, {int(p.get('fail_y', 0) or 0)})")
        extra += _verify_desc(p)
        return "Search for image", detail + ("  ⇒ " + ", ".join(extra) if extra else "")
    if t in (T.IF_TEXT, T.FIND_TEXT):
        how = []
        how.append("whole word" if p.get("whole_word", True) else "anywhere in words")
        how.append("case sensitive" if p.get("case") else "any case")
        if float(p.get("similarity", 100)) < 100:
            how.append(f"≥{fnum(p['similarity'])}% similar")
        if int(p.get("occurrence", 1) or 1) > 1:
            how.append(f"#{int(p['occurrence'])}")
        detail = f"{q(p.get('text', ''))}   {' · '.join(how)} · {region_text(p)}"
        if p.get("alt_texts"):
            detail += " · also " + ", ".join(q(a) for a in p["alt_texts"])
        if t == T.IF_TEXT:
            return ("If text NOT found" if p.get("negate") else "If text found"), detail
        extra = []
        if p.get("then", "none") != "none":
            extra.append(then_text(p["then"]).lower())
            if int(p.get("hover_ms", 0) or 0) > 0:
                extra[-1] += f" (hover {int(p['hover_ms'])} ms)"
        if int(p.get("timeout", 0) or 0):
            extra.append(f"wait ≤ {fmt_secs(p['timeout'])}")
        if p.get("on_fail") == "goto":
            extra.append(f"else goto {p.get('fail_label', '')}")
        elif p.get("on_fail") == "stop":
            extra.append("else stop")
        elif p.get("on_fail") == "click":
            extra.append(f"else click ({int(p.get('fail_x', 0) or 0)}, {int(p.get('fail_y', 0) or 0)})")
        extra += _verify_desc(p)
        return "Search for text", detail + ("  ⇒ " + ", ".join(extra) if extra else "")
    if t == T.REPEAT:
        c = int(p.get("count", 1))
        return "Repeat", "forever" if c < 0 else f"{c} times"
    if t == T.LOG:
        return "Log", q(p.get("message", ""))
    if t == T.COMMENT:
        return "Comment", str(p.get("text", ""))
    if t == T.READ_TEXT:
        what = "Read number" if p.get("numbers", True) else "Read text"
        tries = int(p.get("tries", 3) or 1)
        return what, (f"${str(p.get('var', '')).lstrip('$')}  ←  {region_text(p)}"
                      + (f"  · up to {tries} tries" if tries > 1 else ""))
    if t == T.READ_ARROW:
        return "Read arrow", (f"${str(p.get('var', '')).lstrip('$')}  ←  which way the "
                              f"{p.get('color', 'yellow')} arrow points in {region_text(p)}")
    if t == T.FOCUS_WINDOW:
        w = int(p.get("wait", 150) or 0)
        return "Focus window", f"{q(p.get('window', ''))}" + (f"  then wait {fmt_ms(w)}" if w else "")
    if t == T.SUB:
        return "Subroutine", f"{p.get('name', '')}   (runs only when CALLed)"
    if t == T.END_SUB:
        return "End subroutine", ""
    if t == T.CALL:
        args = call_args_text(p.get("args"))
        return "Call", str(p.get("name", "")) + (f"   with {args}" if args else "")
    if t == T.RETURN:
        return "Return", "leave the subroutine / trigger here"
    if t in (T.WHEN_IMAGE, T.WHEN_TEXT):
        what = (p.get("template") or "(no image)") if t == T.WHEN_IMAGE else q(p.get("text", ""))
        a = p.get("after", "resume")
        after = {"resume": "then carry on where it was", "restart": "then restart the macro",
                 "stop": "then stop the macro"}.get(a, f"then goto {p.get('after_label', '')}")
        verb = "disappears" if p.get("negate") else "appears"
        return (f"Whenever {'image' if t == T.WHEN_IMAGE else 'text'} {verb}",
                f"{what}   checked every {fmt_secs(p.get('every_ms', 2000))} · {region_text(p)}  ⇒ {after}")
    if t == T.END_WHEN:
        return "End trigger", ""
    if t == T.WAIT_STILL:
        return "Wait until still", (f"{region_text(p)} unchanged for {fmt_ms(p.get('quiet_ms', 300))}  "
                                    f"(give up after {fmt_secs(p.get('timeout', 5000))})")
    return s.info["name"], ""


# --------------------------------------------------------------------------- #
#  Parsing
# --------------------------------------------------------------------------- #
_PT = re.compile(r"\(\s*(-?\d+)\s*,\s*(-?\d+)\s*\)")
_STR = re.compile(r'"((?:[^"\\]|\\.)*)"')


def _unq(s: str) -> str:
    return re.sub(r"\\(.)", r"\1", s)


def _scan(text: str):
    """yield (index, char, depth, in_quote) skipping escaped chars inside quotes."""
    depth = 0
    inq = False
    i = 0
    while i < len(text):
        ch = text[i]
        if inq:
            if ch == "\\":
                i += 2
                continue
            if ch == '"':
                inq = False
            yield i, ch, depth, True
        else:
            if ch == '"':
                inq = True
                yield i, ch, depth, True
            else:
                if ch in "([":
                    depth += 1
                elif ch in ")]":
                    depth -= 1
                yield i, ch, depth, False
        i += 1


def split_comment(line: str) -> tuple[str, str]:
    for i, ch, depth, inq in _scan(line):
        if ch == ";" and not inq and depth == 0:
            return line[:i].rstrip(), line[i + 1:].strip()
    return line, ""


def split_opts(body: str) -> tuple[str, dict]:
    for i, ch, depth, inq in _scan(body):
        if ch == "[" and not inq and depth == 1:
            raw = body[i:].strip()
            if not raw.endswith("]"):
                raise DslError("Options block '[...]' is not closed")
            return body[:i].rstrip(), _parse_opts(raw[1:-1])
    return body, {}


def _parse_opts(raw: str) -> dict:
    parts = []
    last = 0
    for i, ch, depth, inq in _scan(raw):
        if ch == "," and depth == 0 and not inq:
            parts.append(raw[last:i])
            last = i + 1
    parts.append(raw[last:])
    opts = {}
    for part in parts:
        part = part.strip()
        if not part:
            continue
        if ":" not in part:
            raise DslError(f"Option '{part}' must look like 'Key: value'")
        k, v = part.split(":", 1)
        opts[k.strip().lower().replace(" ", "")] = v.strip()
    return opts


def _int(v, what="number") -> int:
    try:
        return int(round(float(str(v).strip().rstrip("%").replace("ms", ""))))
    except ValueError:
        raise DslError(f"Expected a {what}, got '{v}'")


def _float(v, what="number") -> float:
    try:
        return float(str(v).strip().rstrip("x").rstrip("%"))
    except ValueError:
        raise DslError(f"Expected a {what}, got '{v}'")


def _bool(v) -> bool:
    return str(v).strip().lower() in ("1", "yes", "true", "on", "y")


def _point(text: str, required=True):
    m = _PT.search(text)
    if not m:
        if required:
            raise DslError("Expected coordinates like (840, 520)")
        return None, None
    return int(m.group(1)), int(m.group(2))


def _string(text: str, what="quoted text") -> str:
    m = _STR.search(text)
    if not m:
        raise DslError(f"Expected {what} in double quotes")
    return _unq(m.group(1))


def _region(v: str, p: dict):
    v = v.strip()
    lv = v.lower()
    if lv in ("desktop", "full", "all", "screen", "virtual desktop"):
        p["region_mode"] = "desktop"
    elif lv.startswith("monitor"):
        p["region_mode"] = "monitor"
        p["monitor"] = _int(lv.replace("monitor", "") or 1, "monitor number")
    elif lv.startswith("window"):
        name = v[6:].strip().strip('"').strip()
        if not name:
            raise DslError('Region: Window needs a window name, e.g. Region: Window "Storm"')
        p["region_mode"] = "window"
        p["region_window"] = name
    else:
        nums = re.findall(r"-?\d+", v)
        if len(nums) != 4:
            raise DslError('Region must be Desktop, Monitor N, Window "name" or (x, y, w, h)')
        p["region_mode"] = "region"
        p["region"] = [int(n) for n in nums]


_SHAPE_ALIASES = {"rect": "rect", "rectangle": "rect", "box": "rect", "square": "rect",
                  "circle": "ellipse", "ellipse": "ellipse", "oval": "ellipse",
                  "diamond": "diamond", "rhombus": "diamond",
                  "freeform": "freeform", "lasso": "freeform", "polygon": "freeform", "free": "freeform"}


def _apply_image_opts(opts: dict, p: dict, extra_ok=()):
    for k, v in opts.items():
        if k == "also":
            p["alt_templates"] = _also(v)
        elif k == "mask":
            sh = _SHAPE_ALIASES.get(v.lower())
            if not sh:
                raise DslError(f"Unknown mask '{v}' (Rectangle, Circle, Diamond, Freeform)")
            p["shape"] = sh
        elif k == "scale":
            m = re.match(r"^\s*([\d.]+)\s*x?\s*(?:-|to|–)\s*([\d.]+)\s*x?\s*$", v)
            if m:
                a, b = float(m.group(1)), float(m.group(2))
            else:
                a = b = _float(v, "scale")
            if a <= 0 or b <= 0:
                raise DslError("Scale must be > 0")
            p["scale_min"], p["scale_max"] = min(a, b), max(a, b)
        elif k == "step":
            p["scale_step"] = max(0.01, _float(v, "scale step"))
        elif k in ("tol", "tolerance"):
            p["tolerance"] = max(0, min(100, _float(v, "tolerance")))
        elif k == "region":
            _region(v, p)
        elif k == "method":
            mv = v.lower()
            if mv not in ("ccoeff", "sqdiff"):
                raise DslError("Method must be CCOEFF or SQDIFF")
            p["method"] = mv
        elif k in ("gray", "grayscale", "grey"):
            p["grayscale"] = _bool(v)
        elif k in ("colorcheck", "colourcheck"):
            p["color_check"] = _bool(v)
        elif k in ("rotate", "rotation"):
            vv = v.strip().lstrip("±+").rstrip("°").strip()
            p["rotation"] = max(0.0, min(180.0, abs(_float(vv, "rotation"))))
            p["_rot_set"] = True
        elif k == "mode":
            mv = v.strip().lower()
            if mv not in ("template", "features", "feature"):
                raise DslError("Mode must be Template or Features")
            p["match_mode"] = "features" if mv.startswith("feature") else "template"
        elif k in ("perspective", "skew"):
            p["perspective"] = _bool(v)
        elif k in ("detail", "detailcheck"):
            p["detail_check"] = _bool(v)
        elif k in extra_ok:
            continue
        else:
            raise DslError(f"Unknown option '{k}'")
    if p.pop("_rot_set", False) is False and p.get("match_mode") == "features" and "mode" in opts:
        p["rotation"] = 180
    if p.get("perspective") and p.get("match_mode") != "features":
        raise DslError("Perspective needs Mode: Features")


def _also(v: str) -> list[str]:
    items = [_unq(m) for m in _STR.findall(v)]
    if not items:
        raise DslError('Also needs quoted names in brackets, e.g. Also: ("look2.png", "look3.png")')
    return items


def _apply_text_opts(opts: dict, p: dict, extra_ok=()):
    for k, v in opts.items():
        if k == "also":
            p["alt_texts"] = _also(v)
        elif k == "region":
            _region(v, p)
        elif k == "case":
            p["case"] = _bool(v)
        elif k in ("whole", "wholeword"):
            p["whole_word"] = _bool(v)
        elif k in ("similar", "similarity"):
            p["similarity"] = max(50, min(100, _float(v.rstrip("%").strip(), "similarity")))
        elif k in ("lookalikes", "lookalike"):
            p["lookalikes"] = _bool(v)
        elif k in ("minconf", "conf"):
            p["min_conf"] = max(0, min(100, _float(v.rstrip("%").strip(), "confidence")))
        elif k in ("index", "occurrence"):
            p["occurrence"] = max(1, _int(v))
        elif k in extra_ok:
            continue
        else:
            raise DslError(f"Unknown option '{k}'")


def _duration_ms(v: str) -> int:
    """'120s', '1.5 s', '5000ms', '5000' (plain number = milliseconds), 'once' / '0' -> ms."""
    t = v.strip().lower().replace(" ", "")
    if t in ("once", "none", "no"):
        return 0
    m = re.fullmatch(r"(\d+(?:\.\d+)?)(ms|s|sec|secs|seconds?|m|min)?", t)
    if not m:
        raise DslError(f"Timeout must be a duration like 120s or 5000ms, not '{v.strip()}'")
    n, unit = float(m.group(1)), m.group(2) or "ms"
    mult = 1 if unit == "ms" else 60_000 if unit in ("m", "min") else 1000
    return max(0, int(round(n * mult)))


def _apply_find_opts(opts: dict, p: dict):
    for k, v in opts.items():
        lv = v.strip().lower()
        if k == "then":
            lv = lv.replace("click ", "").replace("doubleclick", "double").replace("double click", "double")
            if lv not in ("none", "move", "left", "right", "middle", "double"):
                raise DslError("Then must be None, Move, Click Left/Right/Middle or Double Click")
            p["then"] = lv
        elif k == "offset":
            p["offset_x"], p["offset_y"] = _point(v)
        elif k == "random":
            p["random"] = max(0, _int(v))
        elif k == "timeout":
            p["timeout"] = _duration_ms(v)
        elif k == "hover":
            p["hover_ms"] = _duration_ms(v)
        elif k == "settle":
            p["settle_ms"] = _duration_ms(v)
        elif k == "verify":
            m2 = re.match(r'^(gone|changed?|appears?|none|off)\s*("(?:[^"\\]|\\.)*")?\s*$', v.strip(), re.I)
            if not m2:
                raise DslError('Verify must be Gone, Changed, Gone "image.png" or Appears "image.png"')
            word, img = m2.group(1).lower(), (_unq(m2.group(2)[1:-1]) if m2.group(2) else "")
            if word in ("none", "off"):
                p["verify"] = "none"
            elif word.startswith("change"):
                p["verify"] = "changed"
            elif word.startswith("appear"):
                if not img:
                    raise DslError('Verify: Appears needs an image, e.g. Verify: Appears "done.png"')
                p["verify"], p["verify_image"] = "image_appears", img
            else:
                p["verify"] = "image_gone" if img else "gone"
                if img:
                    p["verify_image"] = img
        elif k == "verifytol":
            p["verify_tol"] = max(0, min(100, _float(v, "tolerance")))
        elif k == "verifywait":
            p["verify_wait"] = _duration_ms(v)
        elif k == "retries":
            p["retries"] = max(0, min(20, _int(v)))
        elif k == "onfail":
            if lv == "continue":
                p["on_fail"] = "continue"
            elif lv == "stop":
                p["on_fail"] = "stop"
            elif lv.startswith("click"):
                x, y = _point(v)
                p["on_fail"] = "click"
                p["fail_x"], p["fail_y"] = x, y
            else:
                m2 = re.match(r"^goto\s*:?\s*(\S+)$", v.strip(), re.I)
                if not m2:
                    raise DslError("OnFail must be Continue, Stop, Click (x, y) or Goto <label>")
                p["on_fail"] = "goto"
                p["fail_label"] = m2.group(1)


def _button(word: str) -> str:
    w = (word or "left").lower()
    if w not in ("left", "right", "middle"):
        raise DslError(f"Mouse button must be LEFT, RIGHT or MIDDLE (got '{word}')")
    return w


def parse_line(body: str) -> Step:
    body = body.strip()
    if not body:
        raise DslError("Empty line")
    up = body.upper()
    words = body.split()
    kw = words[0].upper()

    # ---- statements with free-form expressions are parsed with regexes first
    m = re.match(r"^SET\s+\$?([A-Za-z_]\w*)\s*=\s*(.+)$", body, re.I)
    if m:
        return Step.new(T.SET_VAR, name=m.group(1), expr=m.group(2).strip())
    if kw == "SET":
        raise DslError("SET syntax: SET $name = value")
    m = re.match(r"^(LABEL|GOTO)\s*:?\s*([^\s:]+)\s*$", body, re.I)
    if m:
        return Step.new(T.LABEL if m.group(1).upper() == "LABEL" else T.GOTO, name=m.group(2))
    if kw in ("LABEL", "GOTO"):
        raise DslError(f"{kw} syntax: {kw} : name")
    if kw == "IF":
        rest = body[2:].strip()
        r_up = rest.upper()
        if r_up.startswith("IMAGE"):
            main, opts = split_opts(rest)
            m = re.match(r"^IMAGE\s+(NOT\s+)?FOUND\s+", main, re.I)
            if not m:
                raise DslError('Syntax: IF IMAGE FOUND "file.png" [options]')
            st = Step.new(T.IF_IMAGE, template=_string(main, "image file name"), negate=bool(m.group(1)))
            _apply_image_opts(opts, st.params)
            return st
        if r_up.startswith("TEXT"):
            main, opts = split_opts(rest)
            m = re.match(r"^TEXT\s+(NOT\s+)?FOUND\s+", main, re.I)
            if not m:
                raise DslError('Syntax: IF TEXT FOUND "text" [Region: ...]')
            st = Step.new(T.IF_TEXT, text=_string(main), negate=bool(m.group(1)))
            _apply_text_opts(opts, st.params)
            return st
        if r_up.startswith("PIXEL"):
            main, opts = split_opts(rest)
            m = re.match(r"^PIXEL\s+(?:COLOU?R\s+)?(?:AT\s+)?\(\s*(-?\d+)\s*,\s*(-?\d+)\s*\)\s+"
                         r"(NOT\s+)?(?:MATCHES|==|=|IS)\s+#?([0-9a-fA-F]{6})\s*$", main, re.I)
            if not m:
                raise DslError("Syntax: IF PIXEL AT (x, y) MATCHES #RRGGBB [Tol: 10%]")
            st = Step.new(T.IF_PIXEL, x=int(m.group(1)), y=int(m.group(2)),
                          negate=bool(m.group(3)), color="#" + m.group(4).upper())
            for k, v in opts.items():
                if k in ("tol", "tolerance"):
                    st.params["tolerance"] = max(0, min(100, _float(v, "tolerance")))
                else:
                    raise DslError(f"Unknown option '{k}'")
            return st
        m = re.match(r"^(?:VAR(?:IABLE)?\s+)?\$?([A-Za-z_]\w*)\s*(==|!=|>=|<=|>|<|=)\s*(.+)$", rest, re.I)
        if m:
            op = "==" if m.group(2) == "=" else m.group(2)
            return Step.new(T.IF_VAR, name=m.group(1), op=op, value=m.group(3).strip())
        raise DslError("Unknown IF. Use IF $var == value, IF IMAGE FOUND, IF PIXEL AT, IF TEXT FOUND")

    m = re.match(r"^SUB\s*:?\s*([A-Za-z_][\w\-]*)\s*$", body, re.I)
    if m:
        return Step.new(T.SUB, name=m.group(1))
    if kw == "SUB":
        raise DslError("SUB syntax: SUB name   ...   END SUB")
    if up in ("END SUB", "ENDSUB", "END_SUB"):
        return Step.new(T.END_SUB)
    m = re.match(r"^CALL\s*:?\s*([A-Za-z_][\w\-]*)\s*(?:\((.*)\))?\s*$", body, re.I)
    if m:
        try:
            args = parse_call_args(m.group(2) or "")
        except ValueError as e:
            raise DslError(str(e))
        return Step.new(T.CALL, name=m.group(1), args=args)
    if kw == "CALL":
        raise DslError('CALL syntax: CALL name   or   CALL name ($win = "Storm", $card = "x.png")')
    if up == "RETURN":
        return Step.new(T.RETURN)
    if up in ("END WHEN", "ENDWHEN", "END_WHEN"):
        return Step.new(T.END_WHEN)
    if kw == "WHEN":
        main, opts = split_opts(body)
        m = re.match(r"^WHEN\s+(IMAGE|TEXT)\s+(NOT\s+)?(?:FOUND|APPEARS)\s+", main, re.I)
        if not m:
            raise DslError('Syntax: WHEN IMAGE FOUND "file.png" [options]   or   WHEN TEXT FOUND "words" [options]')
        trig = ("every", "after", "cooldown")
        if m.group(1).upper() == "TEXT":
            st = Step.new(T.WHEN_TEXT, text=_string(main[m.end() - 1:], "text"), negate=bool(m.group(2)))
            _apply_text_opts(opts, st.params, extra_ok=trig)
        else:
            st = Step.new(T.WHEN_IMAGE, template=_string(main[m.end() - 1:], "image file name"),
                          negate=bool(m.group(2)))
            _apply_image_opts(opts, st.params, extra_ok=trig)
        for k, v in opts.items():
            if k == "every":
                st.params["every_ms"] = max(200, _duration_ms(v))
            elif k == "cooldown":
                st.params["cooldown_ms"] = _duration_ms(v)
            elif k == "after":
                lv = v.strip().lower()
                if lv in ("resume", "continue", "restart", "stop"):
                    st.params["after"] = "resume" if lv == "continue" else lv
                else:
                    m2 = re.match(r"^goto\s*:?\s*(\S+)$", v.strip(), re.I)
                    if not m2:
                        raise DslError("After must be Resume, Restart, Stop or Goto <label>")
                    st.params["after"], st.params["after_label"] = "goto", m2.group(1)
        return st

    main, opts = split_opts(body)
    mwords = main.split()
    rest = main[len(mwords[0]):].strip() if mwords else ""

    if kw == "MOVE" and rest[:4].upper() == "PATH":
        trip = re.findall(r"\(\s*(-?\d+)\s*,\s*(-?\d+)\s*,\s*(\d+)\s*\)", rest[4:])
        leftover = re.sub(r"\(\s*-?\d+\s*,\s*-?\d+\s*,\s*\d+\s*\)", "", rest[4:]).strip()
        if len(trip) < 2 or leftover:
            raise DslError("MOVE PATH needs two or more (x, y, ms) points, e.g. MOVE PATH (10, 10, 0) (50, 40, 120)")
        path = [[int(a), int(b), int(c)] for a, b, c in trip]
        if any(path[k][2] < path[k - 1][2] for k in range(1, len(path))):
            raise DslError("MOVE PATH times (third number, ms) must not go backwards")
        st = Step.new(T.MOUSE, action="move", x=path[-1][0], y=path[-1][1], path=path, duration=path[-1][2])
        for k, v in opts.items():
            if k == "duration":
                st.params["duration"] = max(0, _int(v))
            else:
                raise DslError(f"Unknown option '{k}'")
        return st
    if kw == "MOVE":
        x, y = _point(rest)
        st = Step.new(T.MOUSE, action="move", x=x, y=y)
        for k, v in opts.items():
            if k == "duration":
                st.params["duration"] = max(0, _int(v))
            else:
                raise DslError(f"Unknown option '{k}'")
        return st
    if kw == "CLICK" and len(mwords) > 1 and mwords[1].upper() == "MATCH":
        btn = _button(mwords[2]) if len(mwords) > 2 else "left"
        st = Step.new(T.CLICK_MATCH, button=btn)
        for k, v in opts.items():
            if k == "type":
                a = v.lower().replace(" click", "").replace("doubleclick", "double")
                if a not in ("click", "double", "move"):
                    raise DslError("Type must be Click, Double or Move")
                st.params["action"] = a
            elif k == "offset":
                x, y = _point(v)
                st.params["offset_x"], st.params["offset_y"] = x, y
            elif k == "random":
                st.params["random"] = max(0, _int(v))
            else:
                raise DslError(f"Unknown option '{k}'")
        return st
    if kw in ("CLICK", "DOUBLECLICK", "MOUSEDOWN", "MOUSEUP"):
        if opts:
            raise DslError(f"{kw} takes no options")
        btn_word = None
        if len(mwords) > 1 and not mwords[1].startswith("("):
            btn_word = mwords[1]
        x, y = _point(rest, required=False)
        action = {"CLICK": "click", "DOUBLECLICK": "double", "MOUSEDOWN": "down", "MOUSEUP": "up"}[kw]
        return Step.new(T.MOUSE, action=action, button=_button(btn_word), x=x, y=y)
    if kw == "SCROLL":
        if len(mwords) < 2:
            raise DslError("Syntax: SCROLL <amount> [(x, y)]   (positive = up)")
        x, y = _point(rest, required=False)
        return Step.new(T.MOUSE, action="scroll", amount=_int(mwords[1], "scroll amount"), x=x, y=y)
    if kw == "KEY":
        if len(mwords) < 3:
            raise DslError('Syntax: KEY PRESS "a"   /   KEY DOWN "shift"   /   KEY UP "shift"')
        a = mwords[1].lower()
        if a not in ("press", "down", "up"):
            raise DslError("KEY action must be PRESS, DOWN or UP")
        m = _STR.search(main)
        key = _unq(m.group(1)) if m else mwords[2]
        st = Step.new(T.KEY, action=a, key=key.strip().lower() if len(key.strip()) > 1 else key)
        for k, v in opts.items():
            if k == "hold":
                st.params["hold"] = max(0, _int(v))
            else:
                raise DslError(f"Unknown option '{k}'")
        return st
    if kw == "TYPE":
        st = Step.new(T.TYPE, text=_string(main))
        for k, v in opts.items():
            if k == "interval":
                st.params["interval"] = max(0, _int(v))
            else:
                raise DslError(f"Unknown option '{k}'")
        return st
    if kw == "WAIT" and len(mwords) >= 2 and mwords[1].upper() in ("STILL", "UNTIL"):
        st = Step.new(T.WAIT_STILL)
        for k, v in opts.items():
            if k == "region":
                _region(v, st.params)
            elif k == "quiet":
                st.params["quiet_ms"] = max(50, _duration_ms(v))
            elif k == "timeout":
                st.params["timeout"] = _duration_ms(v)
            elif k == "sensitivity":
                st.params["sensitivity"] = max(0, min(100, _float(v, "percentage")))
            else:
                raise DslError(f"Unknown option '{k}'")
        return st
    if kw == "WAIT":
        if len(mwords) >= 2 and mwords[1].upper() == "RANDOM":
            nums = re.findall(r"\d+", main)
            if len(nums) != 2:
                raise DslError("Syntax: WAIT RANDOM <min_ms> <max_ms>")
            a, b = int(nums[0]), int(nums[1])
            return Step.new(T.RANDOM_WAIT, min=min(a, b), max=max(a, b))
        if len(mwords) != 2:
            raise DslError("Syntax: WAIT <ms>")
        return Step.new(T.WAIT, ms=max(0, _int(mwords[1], "duration in ms")))
    if kw in ("FIND", "SEARCH"):
        m = re.match(r"^(?:FIND|SEARCH)\s+(?:FOR\s+)?(IMAGE|TEXT)\s+", main, re.I)
        if not m:
            raise DslError('Syntax: FIND IMAGE "file.png" [options]  or  FIND TEXT "words" [options]')
        extra = ("then", "offset", "random", "timeout", "onfail", "hover", "settle", "verify", "verifytol",
                 "verifywait", "retries")
        if m.group(1).upper() == "TEXT":
            st = Step.new(T.FIND_TEXT, text=_string(main, "text to find"))
            _apply_text_opts(opts, st.params, extra_ok=extra)
        else:
            st = Step.new(T.FIND_IMAGE, template=_string(main, "image file name"))
            _apply_image_opts(opts, st.params, extra_ok=extra)
        _apply_find_opts(opts, st.params)
        return st
    if up in ("ELSE",):
        return Step.new(T.ELSE)
    if up in ("ENDIF", "END IF"):
        return Step.new(T.ENDIF)
    if kw == "REPEAT":
        if len(mwords) != 2:
            raise DslError("Syntax: REPEAT <count>  or  REPEAT INFINITE")
        v = mwords[1].upper()
        if v in ("INFINITE", "FOREVER", "∞"):
            return Step.new(T.REPEAT, count=-1)
        return Step.new(T.REPEAT, count=max(0, _int(v, "repeat count")))
    if up in ("END REPEAT", "ENDREPEAT", "END_REPEAT"):
        return Step.new(T.END_REPEAT)
    if up == "BREAK":
        return Step.new(T.BREAK)
    if up == "STOP":
        return Step.new(T.STOP)
    if kw == "LOG":
        return Step.new(T.LOG, message=_string(main))
    if kw == "READ" and len(mwords) > 1 and mwords[1].upper() == "ARROW":
        m = re.match(r"^READ\s+ARROW\s+\$?([A-Za-z_]\w*)\s*$", main, re.I)
        if not m:
            raise DslError("Syntax: READ ARROW $dir [Color: Yellow, Region: (x,y,w,h)]")
        st = Step.new(T.READ_ARROW, var=m.group(1))
        for k, v in opts.items():
            if k == "region":
                _region(v, st.params)
            elif k in ("color", "colour"):
                c = _string(v).strip().lower() if v.strip().startswith('"') else v.strip().lower()
                from vision import ARROW_COLORS
                if c not in ARROW_COLORS:
                    raise DslError(f"Color must be one of: {', '.join(x.capitalize() for x in ARROW_COLORS)}")
                st.params["color"] = c
            elif k == "strength":
                st.params["strength"] = max(1, min(255, _int(v)))
            else:
                raise DslError(f"Unknown option '{k}'")
        return st
    if kw == "READ":
        m = re.match(r"^READ\s+(NUMBER|NUM|TEXT)\s+\$?([A-Za-z_]\w*)\s*$", main, re.I)
        if not m:
            raise DslError("Syntax: READ NUMBER $hp [Region: (x,y,w,h)]  or  READ TEXT $name [Region: ...]")
        st = Step.new(T.READ_TEXT, var=m.group(2), numbers=m.group(1).upper() != "TEXT")
        for k, v in opts.items():
            if k == "region":
                _region(v, st.params)
            elif k in ("tries", "attempts"):
                st.params["tries"] = max(1, min(20, _int(v)))
            else:
                raise DslError(f"Unknown option '{k}'")
        return st
    if kw == "FOCUS":
        if len(mwords) < 2 or mwords[1].upper() != "WINDOW":
            raise DslError('Syntax: FOCUS WINDOW "name" [Wait: 150]')
        st = Step.new(T.FOCUS_WINDOW, window=_string(main[len(mwords[0]):].strip()[6:].strip(), "window name"))
        for k, v in opts.items():
            if k == "wait":
                st.params["wait"] = max(0, _int(v))
            else:
                raise DslError(f"Unknown option '{k}'")
        return st
    raise DslError(f"Unknown command '{words[0]}'")


def parse_script(text: str) -> tuple[list[Step], list[tuple[int, str]]]:
    """Return (steps, errors).  errors = [(line_number_1_based, message)]."""
    steps: list[Step] = []
    errors: list[tuple[int, str]] = []
    for ln, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line:
            continue
        enabled = True
        if line.startswith("//"):
            enabled = False
            line = line[2:].strip()
            if not line:
                continue
        try:
            if line.startswith("#"):
                st = Step.new(T.COMMENT, text=line[1:].strip())
            else:
                body, comment = split_comment(line)
                st = parse_line(body)
                st.comment = comment
            st.enabled = enabled
            steps.append(st)
        except DslError as e:
            errors.append((ln, str(e)))
    return steps, errors


DSL_HELP = """\
MOUSE        MOVE (x, y) [Duration: 200]
             MOVE PATH (x, y, ms) (x, y, ms) ... [Duration: 900]   (recorded movement; Duration rescales it)
             CLICK LEFT (x, y)        CLICK RIGHT          (no point = current position)
             DOUBLECLICK LEFT (x, y)  MOUSEDOWN LEFT (x, y)  MOUSEUP LEFT (x, y)
             SCROLL 3 (x, y)          (positive = up, negative = down)
             CLICK MATCH LEFT [Type: Double, Offset: (0, 10), Random: 5]
KEYBOARD     KEY PRESS "e" [Hold: 50]   KEY DOWN "shift"   KEY UP "shift"   KEY PRESS "ctrl+c"
             TYPE "hello {$count}" [Interval: 20]
TIMING       WAIT 1500                 WAIT RANDOM 500 1500
             WAIT STILL [Region: (x,y,w,h), Quiet: 300ms, Timeout: 5s]   until nothing moves there ($found = 1)
LOGIC        LABEL : roam_loop         GOTO : roam_loop
             SET $count = $count + 1   SET $name = "Bob"   SET $ok = true
             IF $count >= 5  ...  ELSE  ...  ENDIF
             REPEAT 10 ... END REPEAT  REPEAT INFINITE ... BREAK ... END REPEAT
SUBROUTINES  SUB cast_card ... RETURN ... END SUB      runs only when called; labels inside are fine
             CALL cast_card ($win = "Storm", $card = "tempest.png")   sets the variables, runs it, comes back
             use them in names: FIND IMAGE "{$card}" [Region: Window "{$win}"]   FOCUS WINDOW "{$win}"
TRIGGERS     WHEN TEXT FOUND "RETURN" [Region: Window "Storm", Every: 2s, After: Resume] ... END WHEN
             WHEN IMAGE FOUND "disconnect.png" [After: Stop | Restart | Goto label, Cooldown: 5s] ... END WHEN
             checked in the background while the macro runs, wherever it is; CLICK MATCH clicks what it found
PIXEL        IF PIXEL AT (x, y) MATCHES #FF8800 [Tol: 10%]     IF PIXEL AT (x, y) NOT MATCHES ...
IMAGE        IF IMAGE FOUND "enemy.png" [Mask: Diamond, Scale: 0.50-1.50, Tol: 20%, Region: (100,200,400,400)]
             IF IMAGE NOT FOUND "x.png" [Region: Monitor 2]
             FIND IMAGE "btn.png" [Tol: 15%, Then: Click Left, Timeout: 30s, OnFail: Goto retry]
             options: Mask: Rectangle|Circle|Diamond|Freeform  Scale: a-b  Step: 0.05  Tol: n%
                      Region: Desktop|Monitor N|Window "name"|(x,y,w,h)  Method: CCOEFF|SQDIFF  Gray: yes  ColorCheck: yes
                      Rotate: 30 (search ±30°)  Mode: Features (fast, any rotation)  Perspective: yes
                      Detail: off (allow look-alikes - not recommended)
             Timeout: how long to keep looking (default 120s; 10s, 2.5s, 5000ms, Once = no waiting)
             Hover: 150ms (rest on it before clicking)   OnFail: Continue|Stop|Goto label|Click (x, y)
             Also: ("look2.png", "look3.png")  extra looks, tried when the main image isn't found (from training)
             Verify: Gone | Changed | Gone "pass.png" | Appears "ok.png"  [VerifyWait: 600ms, Retries: 2,
                     VerifyTol: 45%]  check the click worked, click again if not ($verified = 1 / 0)
             Settle: 300ms   after moving onto it, wait until it stops moving (zooming cards) before clicking
TEXT (OCR)   FIND TEXT "LOGAN" [Then: Click Left, Timeout: 30s, OnFail: Goto retry]
             IF TEXT FOUND "Victory" [Region: (0,0,800,200)]     IF TEXT NOT FOUND "Loading"
             options: Region: ...  Case: yes  Whole: no (also inside longer words)  Similar: 90%
                      Lookalikes: yes (O=0, I=1=l, S=5, B=8)  MinConf: 60%  Index: 2 (2nd match)
                      Also: ("L0GAN", "LOGAM")  other spellings to accept (how OCR misreads it)
             Whole-word + 100% similar (default): "LOGAN" never clicks LOGIN, HOGAN, SLOGAN, LOGANS
READ (OCR)   READ NUMBER $hp [Region: (1500,900,120,40)]    reads the digits in that area into $hp
             READ TEXT $name [Region: (...), Tries: 3]     $found = 1 if it could read it, else 0 ($hp unchanged)
             then e.g.  IF $found == 1  /  IF $hp < 2500  ...  (a number is only stored when the readings agree)
             READ ARROW $dir [Color: Yellow, Region: (...)]   which way the arrow there points: left / right /
                     up / down, or "" ($found = 0). Any size or brightness; other colours are ignored
WINDOWS      FOCUS WINDOW "Storm" [Wait: 150]    bring a named window to the front (chosen when you press Play)
             Region: Window "Storm"              image / text searches only look inside that window
MISC         LOG "count is {$count}"   STOP   # comment   // disabled line   step ; trailing note
VARIABLES    set automatically: $found $match_x $match_y $match_conf $match_scale $mouse_x $mouse_y
             $loop (current REPEAT iteration, starting at 1)  $ocr_text
FUNCTIONS    len() upper() lower() contains(a, b) int() round() min() max() abs() random(a, b)
             now() = a clock in milliseconds:  SET $t0 = now()  ...  IF now() - $t0 >= 5000
             char($s, 2) = 2nd letter of $s     mid($s, 2, 3) = 3 letters from the 2nd
"""
