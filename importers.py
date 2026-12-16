"""Import macros made with other tools.

Macro Recorder (Bartels Media) CSV export
-----------------------------------------
"File » Export to CSV" in Macro Recorder writes the action list as text: quoted, semicolon separated
action / value pairs, for example

    "Mouse left click";"509, 378";"Wait";"500 ms";"Key press";"W";"Search for image";"";

(all pairs on one line, with a trailing semicolon). Macro Recorder itself can only export CSV, not import
it, and the export holds only what the list shows: images used by "Search for image" are NOT in the file.
Those steps are imported as image searches without an image, flagged so you can capture the image by
double-clicking the step.

The importer is forgiving because the export is not documented in detail: it accepts one pair per line
too, ";", "," or tab separators, UTF-8 / UTF-16 / Windows-1252 text, and it maps actions by their words
("Mouse right double click", "Key down", "Wait", ...). Anything it does not understand becomes a disabled
comment step, listed in the import report, so nothing is silently lost.
"""
from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, field

from hotkeys import normalize_key
from models import Step, T

RECAPTURE_NOTE = "Imported from Macro Recorder"


@dataclass
class ImportReport:
    steps: list = field(default_factory=list)
    actions: int = 0
    unknown: list = field(default_factory=list)          # (index, action, value)
    needs_image: int = 0
    notes: list = field(default_factory=list)

    def summary(self) -> str:
        lines = [f"Imported {self.actions} actions as {len(self.steps)} steps."]
        if self.needs_image:
            lines.append(f"{self.needs_image} 'Search for image' step(s) need their image captured again - the "
                         "CSV export does not contain images. They are marked in red: double-click each one and "
                         "capture the image. (Imported as: search once, left-click it if found, otherwise "
                         "continue - adjust if your original did something else.)")
        if self.unknown:
            names = sorted({a for _, a, _ in self.unknown})
            lines.append(f"{len(self.unknown)} action(s) could not be converted and were added as disabled "
                         f"comments: {', '.join(names[:10])}{' …' if len(names) > 10 else ''}")
        lines += self.notes
        return "\n".join(lines)


# --------------------------------------------------------------------------- #
#  Reading the file
# --------------------------------------------------------------------------- #
def _decode(data: bytes) -> str:
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16")
    if len(data) > 3 and data[1:2] == b"\x00" and data[3:4] == b"\x00":
        return data.decode("utf-16-le", errors="replace")
    for enc in ("utf-8-sig", "cp1252"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1")


def _delimiter(text: str) -> str:
    counts = {";": 0, ",": 0, "\t": 0}
    inq = False
    for ch in text:
        if ch == '"':
            inq = not inq
        elif not inq and ch in counts:
            counts[ch] += 1
    return max(counts, key=counts.get) if any(counts.values()) else ";"


def read_pairs(text: str) -> list[tuple[str, str]]:
    """CSV text -> [(action, value), ...]."""
    delim = _delimiter(text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")       # the export ends lines with a bare CR
    rows = [r for r in csv.reader(io.StringIO(text, newline=""), delimiter=delim) if any(c.strip() for c in r)]
    if not rows:
        return []
    # trailing separators leave an empty last cell - drop it
    rows = [r[:-1] if len(r) > 1 and r[-1] == "" and len(r) % 2 == 1 else r for r in rows]
    if len(rows) > 1 and all(len(r) <= 3 for r in rows):
        # one action per line: action ; value [; comment]
        first = rows[0][0].strip().lower()
        if first in ("action", "command", "type"):            # header line
            rows = rows[1:]
        return [(r[0].strip(), r[1].strip() if len(r) > 1 else "") for r in rows]
    cells = [c for r in rows for c in r]
    if len(cells) % 2 == 1 and cells[-1] == "":
        cells = cells[:-1]
    return [(cells[i].strip(), cells[i + 1].strip() if i + 1 < len(cells) else "")
            for i in range(0, len(cells), 2)]


# --------------------------------------------------------------------------- #
#  Converting actions
# --------------------------------------------------------------------------- #
_NUM = r"-?\d+(?:[.,]\d+)?"


def _point(value: str):
    m = re.search(rf"({_NUM})\s*[,;x/ ]\s*({_NUM})", value)
    if not m:
        return None, None
    return int(round(float(m.group(1).replace(",", ".")))), int(round(float(m.group(2).replace(",", "."))))


def _ms(value: str) -> int | None:
    v = value.strip().lower()
    m = re.match(r"^(\d+):(\d+):(\d+(?:[.,]\d+)?)$", v)            # hh:mm:ss(.fff)
    if m:
        return int(round((int(m.group(1)) * 3600 + int(m.group(2)) * 60
                          + float(m.group(3).replace(",", "."))) * 1000))
    m = re.match(rf"^({_NUM})\s*(ms|msec|milliseconds?|s|sec|secs|seconds?|m|min|minutes?)?\.?$", v)
    if not m:
        return None
    n = float(m.group(1).replace(",", "."))
    unit = m.group(2) or "ms"
    if unit.startswith("ms") or unit.startswith("milli"):
        return int(round(n))
    if unit in ("m", "min") or unit.startswith("minute"):
        return int(round(n * 60000))
    return int(round(n * 1000))


def _button(words: str) -> str:
    for b in ("right", "middle"):
        if b in words:
            return b
    return "left"


def _key(value: str) -> str:
    v = value.strip().strip('"')
    parts = [p for p in re.split(r"\s*\+\s*", v) if p]
    if len(parts) > 1:
        return "+".join(normalize_key(_key_word(p)) for p in parts)
    return normalize_key(_key_word(v))


_KEY_WORDS = {
    "leftshift": "shift", "rightshift": "shift", "lshift": "shift", "rshift": "shift",
    "leftctrl": "ctrl", "rightctrl": "ctrl", "leftcontrol": "ctrl", "rightcontrol": "ctrl", "lctrl": "ctrl",
    "rctrl": "ctrl", "leftalt": "alt", "rightalt": "alt", "lalt": "alt", "ralt": "alt", "altgr": "alt",
    "leftwindows": "win", "rightwindows": "win", "lwin": "win", "rwin": "win",
    "pageup": "pageup", "pagedown": "pagedown", "prior": "pageup", "next": "pagedown",
    "uparrow": "up", "downarrow": "down", "leftarrow": "left", "rightarrow": "right",
    "numlock": "numlock", "scrolllock": "scrolllock", "printscreen": "printscreen", "snapshot": "printscreen",
}


def _key_word(k: str) -> str:
    n = k.strip().lower().replace(" ", "").replace("_", "")
    m = re.match(r"^(?:numpad|num|keypad)(\d)$", n)
    if m:
        return f"num{m.group(1)}"
    return _KEY_WORDS.get(n, k.strip())


def convert_action(action: str, value: str) -> Step | None:
    """One Macro Recorder action -> Step (None = not understood)."""
    a = " ".join(action.lower().split())
    if not a:
        return None
    if a.startswith("mouse") or a in ("left click", "right click", "middle click", "double click", "click"):
        x, y = _point(value)
        btn = _button(a)
        if "wheel" in a or "scroll" in a:
            m = re.search(_NUM, value)
            amt = int(round(float(m.group(0).replace(",", ".")))) if m else 1
            if "down" in a or "down" in value.lower():
                amt = -abs(amt)
            if abs(amt) >= 120:                       # raw wheel delta
                amt = int(amt / 120)
            return Step.new(T.MOUSE, action="scroll", amount=amt or 1, x=x, y=y)
        if "move" in a:
            if x is None:
                return None
            return Step.new(T.MOUSE, action="move", x=x, y=y)
        if "double" in a:
            act = "double"
        elif re.search(r"\bdown\b|\bpress(ed)?\b", a):
            act = "down"
        elif re.search(r"\bup\b|\brelease(d)?\b", a):
            act = "up"
        elif "click" in a:
            act = "click"
        else:
            return None
        return Step.new(T.MOUSE, action=act, button=btn, x=x, y=y)
    if a.startswith("key") or a in ("keystroke", "hotkey", "shortcut"):
        if not value.strip():
            return None
        act = "down" if re.search(r"\bdown\b", a) else "up" if re.search(r"\bup\b", a) else "press"
        return Step.new(T.KEY, action=act, key=_key(value))
    if a in ("text", "type", "type text", "send text", "insert text", "write text", "text input"):
        return Step.new(T.TYPE, text=value)
    if a in ("wait", "delay", "pause", "sleep") or a.startswith("wait ") and "image" not in a and "color" not in a:
        if "random" in a:
            nums = re.findall(r"\d+", value)
            if len(nums) >= 2:
                lo, hi = sorted(int(n) for n in nums[:2])
                return Step.new(T.RANDOM_WAIT, min=lo, max=hi)
        ms = _ms(value)
        if ms is None:
            return None
        return Step.new(T.WAIT, ms=ms)
    if "image" in a and ("search" in a or "find" in a or "wait" in a or "click" in a):
        st = Step.new(T.FIND_IMAGE, template="")
        st.params.update(then="left", timeout=0, on_fail="continue")
        if a.startswith("wait"):
            st.params.update(then="none", timeout=60000)
        st.comment = RECAPTURE_NOTE
        return st
    if a == "label":
        name = re.sub(r"\s+", "_", value.strip())
        return Step.new(T.LABEL, name=name) if name else None
    if a in ("goto", "go to", "jump", "jump to"):
        name = re.sub(r"\s+", "_", value.strip())
        return Step.new(T.GOTO, name=name) if name else None
    if a in ("comment", "note", "remark"):
        return Step.new(T.COMMENT, text=value)
    if a in ("stop", "stop macro", "end", "exit"):
        return Step.new(T.STOP)
    return None


def import_macrorecorder_csv(path: str) -> ImportReport:
    with open(path, "rb") as f:
        text = _decode(f.read())
    return import_macrorecorder_text(text)


def import_macrorecorder_text(text: str) -> ImportReport:
    rep = ImportReport()
    pairs = read_pairs(text)
    for i, (action, value) in enumerate(pairs):
        if not action and not value:
            continue
        rep.actions += 1
        st = convert_action(action, value)
        if st is None:
            rep.unknown.append((i, action, value))
            st = Step.new(T.COMMENT, text=f"[Macro Recorder] {action}" + (f": {value}" if value else ""))
            st.enabled = False
        elif st.type == T.FIND_IMAGE:
            rep.needs_image += 1
        rep.steps.append(st)
    # GOTO targets that have no LABEL (e.g. Macro Recorder's built-in Start / End) get one
    labels = {s.params.get("name") for s in rep.steps if s.type == T.LABEL}
    gotos = {s.params.get("name") for s in rep.steps if s.type == T.GOTO}
    for name in sorted(gotos - labels):
        if name.lower() == "start":
            rep.steps.insert(0, Step.new(T.LABEL, name=name))
        elif name.lower() in ("end", "exit"):
            rep.steps.append(Step.new(T.LABEL, name=name))
        else:
            rep.notes.append(f"Goto '{name}' has no matching label - add a LABEL step or change the Goto.")
    if not pairs:
        rep.notes.append("The file contained no actions.")
    return rep
