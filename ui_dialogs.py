"""
ui_dialogs.py - step property dialogs (one editor per step type), the Image
step editor with capture / masks / multi-scale / region / Test Match, the
Settings dialog and the hotkey capture widget.
"""
from __future__ import annotations

import copy
import os
import re

import threading

from PySide6.QtCore import QRegularExpression, QSize, Qt, QThread, QTimer, Signal
from PySide6.QtGui import QColor, QKeySequence, QPixmap, QRegularExpressionValidator
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QButtonGroup, QCheckBox, QColorDialog, QComboBox, QDialog,
                               QDialogButtonBox, QDoubleSpinBox, QFileDialog, QFormLayout, QFrame, QGridLayout,
                               QGroupBox, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMessageBox, QPlainTextEdit,
                               QProgressBar, QPushButton, QRadioButton, QSlider, QSpinBox, QTableWidget,
                               QTableWidgetItem, QTabWidget, QToolButton, QToolTip, QVBoxLayout, QWidget)

import cv2
import vision
from hotkeys import COMMON_KEYS, normalize_key
from models import (COMPARE_OPS, FIND_THEN, IF_TYPES, IMAGE_TYPES, SHAPE_NAMES, STEP_INFO, WHEN_TYPES, Step, T, fmt_ms,
                    call_args_text, parse_call_args,
                    mask_name_for)
from settings import HOTKEY_LABELS
from snipper import (HighlightOverlay, PointMarker, SnipSession, bgr_to_qimage, exclude_from_capture, flash_match,
                     hidden_windows, template_preview)
from theme import shape_icon, step_icon, tool_icon

COORD_MIN, COORD_MAX = -32768, 32767


def spin(lo=0, hi=999999, val=0, suffix="", step=1) -> QSpinBox:
    s = QSpinBox()
    s.setRange(lo, hi)
    s.setValue(int(val))
    s.setSingleStep(step)
    if suffix:
        s.setSuffix(suffix)
    s.setAccelerated(True)
    return s


def dspin(lo, hi, val, step=0.05, decimals=2, suffix="") -> QDoubleSpinBox:
    s = QDoubleSpinBox()
    s.setRange(lo, hi)
    s.setDecimals(decimals)
    s.setSingleStep(step)
    s.setValue(float(val))
    if suffix:
        s.setSuffix(suffix)
    return s


def hint(text) -> QLabel:
    l = QLabel(text)
    l.setObjectName("Hint")
    l.setWordWrap(True)
    return l


# --------------------------------------------------------------------------- #
#  Key / hotkey capture
# --------------------------------------------------------------------------- #
_QT_KEY_NAMES = {
    Qt.Key_Return: "enter", Qt.Key_Enter: "enter", Qt.Key_Escape: "esc", Qt.Key_Space: "space",
    Qt.Key_Tab: "tab", Qt.Key_Backspace: "backspace", Qt.Key_Delete: "delete", Qt.Key_Insert: "insert",
    Qt.Key_Home: "home", Qt.Key_End: "end", Qt.Key_PageUp: "pageup", Qt.Key_PageDown: "pagedown",
    Qt.Key_Up: "up", Qt.Key_Down: "down", Qt.Key_Left: "left", Qt.Key_Right: "right",
    Qt.Key_Shift: "shift", Qt.Key_Control: "ctrl", Qt.Key_Alt: "alt", Qt.Key_Meta: "win",
    Qt.Key_CapsLock: "capslock", Qt.Key_Print: "printscreen", Qt.Key_Pause: "pause",
    Qt.Key_NumLock: "numlock", Qt.Key_ScrollLock: "scrolllock", Qt.Key_Menu: "apps",
}


def qt_key_name(e) -> str | None:
    k = e.key()
    if k in _QT_KEY_NAMES:
        return _QT_KEY_NAMES[k]
    if Qt.Key_F1 <= k <= Qt.Key_F24:
        return f"f{k - Qt.Key_F1 + 1}"
    if e.modifiers() & Qt.KeypadModifier and Qt.Key_0 <= k <= Qt.Key_9:
        return f"num{k - Qt.Key_0}"
    if Qt.Key_A <= k <= Qt.Key_Z or Qt.Key_0 <= k <= Qt.Key_9:
        return chr(k).lower()
    txt = e.text()
    if txt and txt.isprintable():
        return txt.lower()
    return None


class KeyCaptureEdit(QLineEdit):
    """Click, then press a key (or combo). Text can also be typed manually: e.g. ctrl+shift+f12."""
    def __init__(self, text="", combo=True, parent=None):
        super().__init__(text, parent)
        self.combo = combo
        self.capturing = False
        self.setPlaceholderText("click ⌨ then press a key…")

    def start_capture(self):
        self.capturing = True
        self.setText("")
        self.setPlaceholderText("press a key…")
        self.setFocus()
        self.grabKeyboard()

    def keyPressEvent(self, e):
        if not self.capturing:
            return super().keyPressEvent(e)
        name = qt_key_name(e)
        if name in ("shift", "ctrl", "alt", "win"):
            return   # wait for the real key; modifiers are read from e.modifiers()
        mods = []
        if self.combo:
            m = e.modifiers()
            if m & Qt.ControlModifier:
                mods.append("ctrl")
            if m & Qt.ShiftModifier:
                mods.append("shift")
            if m & Qt.AltModifier:
                mods.append("alt")
            if m & Qt.MetaModifier:
                mods.append("win")
        if name:
            self.setText("+".join(mods + [name]))
        self._end()

    def keyReleaseEvent(self, e):
        if self.capturing and qt_key_name(e) in ("shift", "ctrl", "alt", "win"):
            # a lone modifier was pressed + released
            self.setText(qt_key_name(e))
            self._end()
            return
        super().keyReleaseEvent(e)

    def focusOutEvent(self, e):
        if self.capturing:
            self._end()
        super().focusOutEvent(e)

    def _end(self):
        self.capturing = False
        self.releaseKeyboard()
        self.setPlaceholderText("click ⌨ then press a key…")


def key_capture_row(edit: KeyCaptureEdit) -> QWidget:
    w = QWidget()
    h = QHBoxLayout(w)
    h.setContentsMargins(0, 0, 0, 0)
    h.addWidget(edit, 1)
    b = QToolButton()
    b.setText("⌨ Capture")
    b.setToolTip("Press to capture the next key you press")
    b.clicked.connect(edit.start_capture)
    h.addWidget(b)
    return w


# --------------------------------------------------------------------------- #
#  Base editor
# --------------------------------------------------------------------------- #
class Editor(QWidget):
    def __init__(self, step: Step, ctx: dict, parent=None, use_form=True):
        super().__init__(parent)
        self.step = step
        self.p = copy.deepcopy(step.params)
        self.ctx = ctx   # {"macro", "labels", "settings", "main"}
        if not use_form:
            return
        self.form = QFormLayout(self)
        self.form.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.form.setHorizontalSpacing(12)
        self.form.setVerticalSpacing(8)

    def params(self) -> dict:
        return self.p

    def validate(self) -> str | None:
        return None

    # helpers for coordinate picking -----------------------------------------
    def pick_point(self, callback, mode="point", allow_path=False):
        sess = SnipSession(mode, self, allow_path=allow_path)

        def done(res):
            if res:
                callback(res)
        sess.finished.connect(done)
        sess.start()
        self._sess = sess


class PointRow(QWidget):
    """x / y spin boxes + pick button + optional 'current position' checkbox."""
    def __init__(self, editor: Editor, x, y, allow_current=False, on_pick=None, allow_path=None):
        super().__init__()
        self.allow_path = allow_path      # callable -> bool: may a click-and-drag record a movement path?
        h = QHBoxLayout(self)
        h.setContentsMargins(0, 0, 0, 0)
        self.cur = None
        if allow_current:
            self.cur = QCheckBox("Current mouse position")
            self.cur.setChecked(x is None or y is None)
            self.cur.toggled.connect(self._toggle)
        self.x = spin(COORD_MIN, COORD_MAX, x or 0)
        self.y = spin(COORD_MIN, COORD_MAX, y or 0)
        self.x.setPrefix("X ")
        self.y.setPrefix("Y ")
        b = QPushButton(tool_icon("pick", 18), " Pick on screen")
        b.setToolTip("Click anywhere on screen to pick the coordinates (Esc to cancel)")
        self.on_pick = on_pick

        def picked(res):
            self.x.setValue(res["point"][0])
            self.y.setValue(res["point"][1])
            if self.cur:
                self.cur.setChecked(False)
            if self.on_pick:
                self.on_pick(res)
        b.clicked.connect(lambda: editor.pick_point(
            picked, allow_path=bool(self.allow_path and self.allow_path())))
        h.addWidget(self.x)
        h.addWidget(self.y)
        h.addWidget(b)
        h.addStretch(1)
        self.marker = None            # red crosshair on screen at the chosen point while the editor is open
        self.x.valueChanged.connect(self._sync_marker)
        self.y.valueChanged.connect(self._sync_marker)
        self._toggle()
        self.btn = b

    def _toggle(self):
        on = not (self.cur and self.cur.isChecked())
        self.x.setEnabled(on)
        self.y.setEnabled(on)
        self._sync_marker()

    def _sync_marker(self, *_):
        show = self.isVisible() and not (self.cur and self.cur.isChecked())
        if not show:
            if self.marker is not None:
                self.marker.hide()
            return
        if self.marker is None:
            self.marker = PointMarker()
        self.marker.place(self.x.value(), self.y.value())

    def showEvent(self, e):
        super().showEvent(e)
        QTimer.singleShot(0, self._sync_marker)

    def hideEvent(self, e):
        super().hideEvent(e)
        if self.marker is not None:
            self.marker.close()
            self.marker.deleteLater()
            self.marker = None

    def value(self):
        if self.cur and self.cur.isChecked():
            return None, None
        return self.x.value(), self.y.value()


# --------------------------------------------------------------------------- #
#  Editors per type
# --------------------------------------------------------------------------- #
class MouseEditor(Editor):
    def __init__(self, step, ctx, parent=None):
        super().__init__(step, ctx, parent)
        p = self.p
        self.action = QComboBox()
        for a, t in [("move", "Move"), ("click", "Click"), ("double", "Double click"), ("down", "Button down"),
                     ("up", "Button up"), ("scroll", "Scroll wheel")]:
            self.action.addItem(t, a)
        self.action.setCurrentIndex(max(0, self.action.findData(p.get("action", "click"))))
        self.button = QComboBox()
        for b in ("left", "right", "middle"):
            self.button.addItem(b.capitalize(), b)
        self.button.setCurrentIndex(max(0, self.button.findData(p.get("button", "left"))))
        self.path = [list(q) for q in (p.get("path") or [])]
        self.pt = PointRow(self, p.get("x"), p.get("y"), allow_current=True, on_pick=self._picked,
                           allow_path=lambda: self.action.currentData() == "move")
        self.amount = spin(-100, 100, p.get("amount", 3))
        self.duration = spin(0, 600_000, p.get("duration", 0), " ms", 50)
        self.path_info = QLabel()
        clear = QPushButton("Clear path")
        clear.setToolTip("Forget the recorded movement and move straight to X / Y instead")
        clear.clicked.connect(lambda: self._set_path([]))
        self.path_row = QWidget()
        pr = QHBoxLayout(self.path_row)
        pr.setContentsMargins(0, 0, 0, 0)
        pr.addWidget(self.path_info)
        pr.addWidget(clear)
        pr.addStretch(1)
        self.form.addRow("Action", self.action)
        self.form.addRow("Button", self.button)
        self.form.addRow("Position", self.pt.cur)
        self.form.addRow("", self.pt)
        self.form.addRow("Path", self.path_row)
        self.form.addRow("Wheel clicks", self.amount)
        self.form.addRow("Move duration", self.duration)
        self.move_hint = hint("Pick on screen: click for a point, or click and drag to record the movement.")
        self.form.addRow("", self.move_hint)
        self.form.addRow("", hint("Coordinates are physical screen pixels across all monitors."))
        self.action.currentIndexChanged.connect(self._upd)
        self._set_path(self.path, keep_duration=True)

    def _picked(self, res):
        self._set_path(res.get("path") or [])

    def _set_path(self, path, keep_duration=False):
        self.path = [list(q) for q in path]
        if self.path:
            end = self.path[-1]
            self.pt.x.setValue(int(end[0]))
            self.pt.y.setValue(int(end[1]))
            total = int(end[2])
            if not keep_duration:
                self.duration.setValue(total)
            self.path_info.setText(f"{len(self.path)} points · {fmt_ms(total)}")
            self.path_info.setToolTip(f"From ({self.path[0][0]}, {self.path[0][1]}) to ({end[0]}, {end[1]})")
        self._upd()

    def _upd(self):
        a = self.action.currentData()
        has_path = bool(self.path) and a == "move"
        self.form.setRowVisible(self.button, a not in ("move", "scroll"))
        self.form.setRowVisible(self.amount, a == "scroll")
        self.form.setRowVisible(self.duration, a == "move")
        self.form.setRowVisible(self.path_row, has_path)
        self.form.setRowVisible(self.move_hint, a == "move")
        self.form.labelForField(self.duration).setText("Playback time" if has_path else "Move duration")
        self.duration.setToolTip("Total time to replay the recorded path (shorter = faster)" if has_path else
                                 "Glide to the point over this time (0 = jump)")
        if a == "move" and self.pt.cur.isChecked():
            self.pt.cur.setChecked(False)
        self.pt.cur.setEnabled(a != "move")
        self.pt._toggle()
        if has_path:                       # the path decides where the mouse ends up
            self.pt.x.setEnabled(False)
            self.pt.y.setEnabled(False)

    def params(self):
        x, y = self.pt.value()
        a = self.action.currentData()
        self.p.update(action=a, button=self.button.currentData(), x=x, y=y,
                      amount=self.amount.value(), duration=self.duration.value())
        if a == "move" and self.path:
            self.p["path"] = self.path
        else:
            self.p.pop("path", None)
        return self.p


class ClickMatchEditor(Editor):
    def __init__(self, step, ctx, parent=None):
        super().__init__(step, ctx, parent)
        p = self.p
        self.action = QComboBox()
        for a, t in [("click", "Click"), ("double", "Double click"), ("move", "Move only")]:
            self.action.addItem(t, a)
        self.action.setCurrentIndex(max(0, self.action.findData(p.get("action", "click"))))
        self.button = QComboBox()
        for b in ("left", "right", "middle"):
            self.button.addItem(b.capitalize(), b)
        self.button.setCurrentIndex(max(0, self.button.findData(p.get("button", "left"))))
        self.ox = spin(-5000, 5000, p.get("offset_x", 0), " px")
        self.oy = spin(-5000, 5000, p.get("offset_y", 0), " px")
        self.rnd = spin(0, 500, p.get("random", 0), " px")
        self.form.addRow("Action", self.action)
        self.form.addRow("Button", self.button)
        self.form.addRow("Offset X", self.ox)
        self.form.addRow("Offset Y", self.oy)
        self.form.addRow("Random radius", self.rnd)
        self.form.addRow("", hint("Clicks the centre of the image found by the most recent "
                                  "IF IMAGE / Search for image step. A random radius makes clicks look human."))

    def params(self):
        self.p.update(action=self.action.currentData(), button=self.button.currentData(),
                      offset_x=self.ox.value(), offset_y=self.oy.value(), random=self.rnd.value())
        return self.p


class KeyEditor(Editor):
    def __init__(self, step, ctx, parent=None):
        super().__init__(step, ctx, parent)
        p = self.p
        self.action = QComboBox()
        for a, t in [("press", "Press (down + up)"), ("down", "Key down (hold)"), ("up", "Key up (release)")]:
            self.action.addItem(t, a)
        self.action.setCurrentIndex(max(0, self.action.findData(p.get("action", "press"))))
        self.key = KeyCaptureEdit(p.get("key", ""))
        self.common = QComboBox()
        self.common.addItem("common keys…")
        self.common.addItems(COMMON_KEYS)
        self.common.activated.connect(lambda i: i > 0 and self.key.setText(self.common.itemText(i)))
        self.hold = spin(0, 600000, p.get("hold", 0), " ms", 50)
        self.form.addRow("Action", self.action)
        self.form.addRow("Key", key_capture_row(self.key))
        self.form.addRow("", self.common)
        self.form.addRow("Hold for", self.hold)
        backend = self.ctx["settings"].get("key_backend", "directinput")
        self.form.addRow("", hint("Combos like ctrl+c are allowed for Press. "
                                  f"Current key backend: <b>{backend}</b> "
                                  "(DirectInput scan codes work in games such as Wizard101; change in Settings)."))
        self.action.currentIndexChanged.connect(
            lambda: self.form.setRowVisible(self.hold, self.action.currentData() == "press"))
        self.form.setRowVisible(self.hold, self.action.currentData() == "press")

    def validate(self):
        if not self.key.text().strip():
            return "Please choose a key."

    def params(self):
        k = self.key.text().strip()
        self.p.update(action=self.action.currentData(), key=normalize_key(k) if "+" not in k else k.lower(),
                      hold=self.hold.value())
        return self.p


class TypeEditor(Editor):
    def __init__(self, step, ctx, parent=None):
        super().__init__(step, ctx, parent)
        self.text = QPlainTextEdit(self.p.get("text", ""))
        self.text.setFixedHeight(90)
        self.interval = spin(0, 5000, self.p.get("interval", 0), " ms")
        self.form.addRow("Text", self.text)
        self.form.addRow("Delay per char", self.interval)
        self.form.addRow("", hint("Insert variables with {$name}. Unicode text is typed exactly."))

    def params(self):
        self.p.update(text=self.text.toPlainText(), interval=self.interval.value())
        return self.p


class WaitEditor(Editor):
    def __init__(self, step, ctx, parent=None):
        super().__init__(step, ctx, parent)
        self.ms = spin(0, 86_400_000, self.p.get("ms", 200), " ms", 50)
        self.form.addRow("Wait", self.ms)
        row = QHBoxLayout()
        for v in (50, 100, 200, 500, 1000, 2000, 5000):
            b = QPushButton(f"{v}" if v < 1000 else f"{v // 1000}s")
            b.setFixedWidth(46)
            b.clicked.connect(lambda _=False, v=v: self.ms.setValue(v))
            row.addWidget(b)
        row.addStretch(1)
        self.form.addRow("Presets", row)

    def params(self):
        self.p["ms"] = self.ms.value()
        return self.p


class RandomWaitEditor(Editor):
    def __init__(self, step, ctx, parent=None):
        super().__init__(step, ctx, parent)
        self.mn = spin(0, 86_400_000, self.p.get("min", 200), " ms", 50)
        self.mx = spin(0, 86_400_000, self.p.get("max", 800), " ms", 50)
        self.form.addRow("Minimum", self.mn)
        self.form.addRow("Maximum", self.mx)

    def validate(self):
        if self.mx.value() < self.mn.value():
            return "Maximum must be ≥ minimum."

    def params(self):
        self.p.update(min=self.mn.value(), max=self.mx.value())
        return self.p


class LabelEditor(Editor):
    def __init__(self, step, ctx, parent=None):
        super().__init__(step, ctx, parent)
        if step.type == T.GOTO:
            self.name = QComboBox()
            self.name.setEditable(True)
            self.name.addItems(sorted(ctx.get("labels", [])))
            self.name.setCurrentText(self.p.get("name", ""))
            self.form.addRow("Jump to label", self.name)
        else:
            self.name = QLineEdit(self.p.get("name", ""))
            self.name.setPlaceholderText("e.g. roam_loop")
            self.form.addRow("Label name", self.name)
            self.form.addRow("", hint("Use GOTO to jump here. Names: letters, digits, _ and -."))

    def _text(self):
        return (self.name.currentText() if isinstance(self.name, QComboBox) else self.name.text()).strip()

    def validate(self):
        t = self._text()
        if not t or any(c.isspace() for c in t) or ":" in t:
            return "Label names cannot be empty or contain spaces / ':'."

    def params(self):
        self.p["name"] = self._text()
        return self.p


class SetVarEditor(Editor):
    def __init__(self, step, ctx, parent=None):
        super().__init__(step, ctx, parent)
        self.name = QLineEdit(self.p.get("name", ""))
        self.name.setPlaceholderText("count")
        self.expr = QLineEdit(str(self.p.get("expr", "")))
        self.expr.setPlaceholderText("$count + 1")
        self.form.addRow("Variable  $", self.name)
        self.form.addRow("Value / expression", self.expr)
        self.form.addRow("", hint("Numbers, \"strings\", true/false and math: $count + 1, $a * 2, "
                                  "random(1, 6), $hp < 50 and $mana > 20"))

    def validate(self):
        n = self.name.text().strip().lstrip("$")
        if not n or not (n[0].isalpha() or n[0] == "_") or not all(c.isalnum() or c == "_" for c in n):
            return "Variable names use letters, digits and _ (not starting with a digit)."

    def params(self):
        self.p.update(name=self.name.text().strip().lstrip("$"), expr=self.expr.text().strip())
        return self.p


class IfVarEditor(Editor):
    def __init__(self, step, ctx, parent=None):
        super().__init__(step, ctx, parent)
        self.name = QLineEdit(self.p.get("name", ""))
        self.op = QComboBox()
        self.op.addItems(COMPARE_OPS)
        self.op.setCurrentText(self.p.get("op", "=="))
        self.value = QLineEdit(str(self.p.get("value", "")))
        row = QHBoxLayout()
        row.addWidget(QLabel("$"))
        row.addWidget(self.name, 2)
        row.addWidget(self.op)
        row.addWidget(self.value, 3)
        self.form.addRow("Condition", row)
        self.form.addRow("", hint("The value may be an expression, e.g. $max - 1. Text compares ignore case."))

    def validate(self):
        if not self.name.text().strip().lstrip("$"):
            return "Enter a variable name."

    def params(self):
        self.p.update(name=self.name.text().strip().lstrip("$"), op=self.op.currentText(),
                      value=self.value.text().strip())
        return self.p


class ColorButton(QPushButton):
    changed = Signal(str)

    def __init__(self, color="#FFFFFF"):
        super().__init__()
        self.setFixedWidth(110)
        self.clicked.connect(self._choose)
        self.set_color(color)

    def set_color(self, c):
        self.color = c.upper()
        fg = "#000" if QColor(c).lightness() > 128 else "#fff"
        self.setText(self.color)
        self.setStyleSheet(f"background:{c}; color:{fg}; border:1px solid #555; font-weight:600;")
        self.changed.emit(self.color)

    def _choose(self):
        c = QColorDialog.getColor(QColor(self.color), self, "Pick colour")
        if c.isValid():
            self.set_color(c.name())


class IfPixelEditor(Editor):
    def __init__(self, step, ctx, parent=None):
        super().__init__(step, ctx, parent)
        self.cond = QComboBox()
        self.cond.addItems(["matches", "does NOT match"])
        self.cond.setCurrentIndex(1 if self.p.get("negate") else 0)
        self.color = ColorButton(self.p.get("color", "#FFFFFF"))
        self.pt = PointRow(self, self.p.get("x", 0), self.p.get("y", 0),
                           on_pick=lambda r: self.color.set_color(r["color"]))
        self.pt.btn.setText(" Eyedropper")
        self.tol = QSlider(Qt.Horizontal)
        self.tol.setRange(0, 100)
        self.tol.setValue(int(self.p.get("tolerance", 10)))
        self.tol_l = QLabel()
        self.tol.valueChanged.connect(lambda v: self.tol_l.setText(f"{v}%"))
        self.tol_l.setText(f"{self.tol.value()}%")
        tr = QHBoxLayout()
        tr.addWidget(self.tol, 1)
        tr.addWidget(self.tol_l)
        self.result = QLabel("")
        test = QPushButton(tool_icon("test", 18), " Test now")
        test.clicked.connect(self._test)
        self.form.addRow("Pixel at", self.pt)
        cr = QHBoxLayout()
        cr.addWidget(self.cond)
        cr.addWidget(self.color)
        cr.addStretch(1)
        self.form.addRow("Colour", cr)
        self.form.addRow("Tolerance", tr)
        tr2 = QHBoxLayout()
        tr2.addWidget(test)
        tr2.addWidget(self.result, 1)
        self.form.addRow("", tr2)
        self.form.addRow("", hint("The eyedropper picks both the position and its current colour. "
                                  "Tolerance = max difference per RGB channel."))

    def _test(self):
        try:
            with hidden_windows():
                rgb = vision.get_pixel(self.pt.x.value(), self.pt.y.value())
            ok = vision.color_matches(rgb, vision.hex_to_rgb(self.color.color), self.tol.value())
            self.result.setText(f"Screen is {vision.rgb_to_hex(rgb)} → {'MATCH' if ok else 'no match'}")
            self.result.setStyleSheet(f"color: {'#3ddc84' if ok else '#ff5c5c'}; font-weight:600")
        except Exception as e:
            self.result.setText(str(e))

    def params(self):
        self.p.update(x=self.pt.x.value(), y=self.pt.y.value(), color=self.color.color,
                      tolerance=self.tol.value(), negate=self.cond.currentIndex() == 1)
        return self.p


def build_find_actions(ed, p, ctx) -> QGroupBox:
    """'When found / not found' group shared by Search for image / Search for text."""
    abox = QGroupBox("When found / not found")
    al = QGridLayout(abox)
    ed.then = QComboBox()
    for v, t in [("none", "Do nothing (just remember position)"), ("move", "Move mouse to it"),
                 ("left", "Left click it"), ("right", "Right click it"), ("middle", "Middle click it"),
                 ("double", "Double click it")]:
        ed.then.addItem(t, v)
    ed.then.setCurrentIndex(max(0, ed.then.findData(p.get("then", "left"))))
    ed.ox = spin(-5000, 5000, p.get("offset_x", 0), " px")
    ed.oy = spin(-5000, 5000, p.get("offset_y", 0), " px")
    ed.rnd = spin(0, 500, p.get("random", 0), " px")
    ed.timeout = dspin(0, 3600, int(p.get("timeout", 0) or 0) / 1000.0, 1, 1, " s")
    ed.timeout.setSpecialValueText("search once")
    ed.timeout.setToolTip("How long to keep looking for it before giving up (seconds). 0 = look once.")
    presets = QHBoxLayout()
    presets.setSpacing(4)
    for secs in (10, 30, 120):
        b = QPushButton(f"{secs}s")
        b.setMinimumWidth(56)
        b.setToolTip(f"Wait up to {secs} seconds")
        b.clicked.connect(lambda _=False, v=secs: ed.timeout.setValue(v))
        presets.addWidget(b)
    once = QPushButton("Once")
    once.setMinimumWidth(62)
    once.setToolTip("Look one time only, don't wait")
    once.clicked.connect(lambda: ed.timeout.setValue(0))
    presets.addWidget(once)
    presets.addStretch(1)
    ed.onfail = QComboBox()
    ed.onfail.addItem("Continue with next step", "continue")
    ed.onfail.addItem("Stop the macro", "stop")
    ed.onfail.addItem("Goto label…", "goto")
    ed.onfail.addItem("Click a fixed spot instead", "click")
    ed.onfail.setCurrentIndex(max(0, ed.onfail.findData(p.get("on_fail", "continue"))))
    ed.hover = spin(0, 5000, int(p.get("hover_ms", 0) or 0), " ms")
    ed.hover.setSpecialValueText("no - click straight away")
    ed.hover.setToolTip("Rest the mouse on it this long before clicking. Games can ignore a click that arrives "
                        "right after the mouse jumps, or only light a button up while it is hovered (150 ms works "
                        "well).")
    ed.fail_pt = PointRow(ed, p.get("fail_x", 0) or 0, p.get("fail_y", 0) or 0)
    ed.fail_pt.setToolTip("Clicked (with the same button) when it isn't found")
    ed.fail_label = QComboBox()
    ed.fail_label.setEditable(True)
    ed.fail_label.addItems(sorted(ctx.get("labels", [])))
    ed.fail_label.setCurrentText(p.get("fail_label", ""))
    def upd_fail():
        ed.fail_label.setEnabled(ed.onfail.currentData() == "goto")
        ed.fail_pt.setVisible(ed.onfail.currentData() == "click")
    ed.onfail.currentIndexChanged.connect(upd_fail)
    upd_fail()
    al.addWidget(QLabel("If found"), 0, 0)
    al.addWidget(ed.then, 0, 1, 1, 3)
    al.addWidget(QLabel("Offset"), 1, 0)
    al.addWidget(ed.ox, 1, 1)
    al.addWidget(ed.oy, 1, 2)
    al.addWidget(QLabel("Random ±"), 2, 0)
    al.addWidget(ed.rnd, 2, 1)
    al.addWidget(QLabel("Wait up to"), 3, 0)
    al.addWidget(ed.timeout, 3, 1)
    al.addLayout(presets, 3, 2, 1, 2)
    al.addWidget(QLabel("If not found"), 4, 0)
    al.addWidget(ed.onfail, 4, 1)
    al.addWidget(ed.fail_label, 4, 2, 1, 2)
    al.addWidget(ed.fail_pt, 5, 1, 1, 3)
    al.addWidget(QLabel("Hover first"), 6, 0)
    al.addWidget(ed.hover, 6, 1)
    ed.settle = spin(0, 3000, int(p.get("settle_ms", 0) or 0), " ms", 50)
    ed.settle.setSpecialValueText("no")
    ed.settle.setToolTip("After moving onto it, wait until it stops moving (a card zooming in on hover) for this "
                         "long before clicking - at most 2 s. 250-400 ms works well.")
    al.addWidget(QLabel("Wait till still"), 7, 0)
    al.addWidget(ed.settle, 7, 1)
    al.addWidget(hint("before clicking (zooming cards, sliding menus)"), 7, 2, 1, 2)
    wrap = QWidget()
    wl = QVBoxLayout(wrap)
    wl.setContentsMargins(0, 0, 0, 0)
    wl.addWidget(abox)
    wl.addWidget(build_verify_box(ed, p, ctx))
    return wrap


def macro_images(ctx) -> list[str]:
    """Images the macro already uses (or has in its folder), for picking one by name."""
    m = ctx.get("macro")
    out = []
    if m is None:
        return out
    for s in m.steps:
        t = s.params.get("template") if s.type in IMAGE_TYPES else None
        for n in [t, s.params.get("verify_image")] + list(s.params.get("alt_templates") or []):
            if n and "{$" not in n and n not in out:
                out.append(n)
    try:
        for f in sorted(os.listdir(m.assets_dir)):
            if f.lower().endswith(".png") and not f.lower().endswith("_mask.png") and f not in out:
                out.append(f)
    except OSError:
        pass
    return out


def build_verify_box(ed, p, ctx) -> QGroupBox:
    """'Check the click worked' (Verify) options for Search for image / text."""
    box = QGroupBox("Check the click worked")
    g = QGridLayout(box)
    ed.verify = QComboBox()
    for v, t in [("none", "Don't check"), ("gone", "It disappears (card played, button gone)"),
                 ("changed", "The spot changes"), ("image_gone", "Another image disappears…"),
                 ("image_appears", "Another image appears…")]:
        ed.verify.addItem(t, v)
    ed.verify.setCurrentIndex(max(0, ed.verify.findData(p.get("verify", "none"))))
    ed.verify_img = QComboBox()
    ed.verify_img.setEditable(True)
    ed.verify_img.addItems(macro_images(ctx))
    ed.verify_img.setCurrentText(p.get("verify_image", ""))
    ed.verify_img.lineEdit().setPlaceholderText("image file, e.g. pass_button.png")
    cap = QPushButton(shape_icon("rect"), " Capture…")
    cap.setToolTip("Draw around the image to check for (e.g. the Pass button)")

    def capture():
        sess = SnipSession("rect", ed)

        def done(res):
            m = ctx.get("macro")
            if not res or "image" not in res or m is None:
                return
            name = m.unique_asset_name("verify")
            vision.save_template(m.assets_dir, name, res["image"], res.get("mask"))
            ed.verify_img.setCurrentText(name)
        sess.finished.connect(done)
        sess.start()
        ed._verify_sess = sess
    cap.clicked.connect(capture)
    ed.verify_tol = spin(0, 100, int(p.get("verify_tol", 20)), " %")
    ed.verify_tol.setToolTip("Tolerance for that image (like the step's own tolerance)")
    ed.verify_wait = spin(0, 10000, int(p.get("verify_wait", 600)), " ms", 50)
    ed.verify_wait.setToolTip("How long after the click to look")
    ed.retries = spin(0, 20, int(p.get("retries", 2)), " more times")
    ed.retries.setToolTip("If it didn't work: find it again and click again, up to this many times. If it still "
                          "didn't work, the 'If not found' choice above is used ($verified = 0).")
    g.addWidget(QLabel("After clicking"), 0, 0)
    g.addWidget(ed.verify, 0, 1, 1, 3)
    g.addWidget(QLabel("Image"), 1, 0)
    g.addWidget(ed.verify_img, 1, 1, 1, 2)
    g.addWidget(cap, 1, 3)
    g.addWidget(QLabel("Tolerance"), 2, 0)
    g.addWidget(ed.verify_tol, 2, 1)
    g.addWidget(QLabel("Check after"), 3, 0)
    g.addWidget(ed.verify_wait, 3, 1)
    g.addWidget(QLabel("If not, click again"), 3, 2)
    g.addWidget(ed.retries, 3, 3)
    g.addWidget(hint("If it still hasn't worked, it counts as 'not found' (stop / goto / continue above). "
                     "$verified tells you: 1 = worked, 0 = didn't."), 4, 0, 1, 4)
    img_rows = [g.itemAtPosition(1, c).widget() for c in (0, 1, 3)] + [g.itemAtPosition(2, c).widget() for c in (0, 1)]
    other = [g.itemAtPosition(3, c).widget() for c in range(4)] + [g.itemAtPosition(4, 0).widget()]

    def upd():
        v = ed.verify.currentData()
        for w in img_rows:
            w.setVisible(v in ("image_gone", "image_appears"))
        for w in other:
            w.setVisible(v != "none")
    ed.verify.currentIndexChanged.connect(upd)
    upd()
    return box


def find_action_params(ed) -> dict:
    return dict(then=ed.then.currentData(), offset_x=ed.ox.value(), offset_y=ed.oy.value(),
                random=ed.rnd.value(), timeout=int(round(ed.timeout.value() * 1000)),
                on_fail=ed.onfail.currentData(),
                fail_label=ed.fail_label.currentText().strip(), hover_ms=ed.hover.value(),
                fail_x=ed.fail_pt.x.value(), fail_y=ed.fail_pt.y.value(), settle_ms=ed.settle.value(),
                verify=ed.verify.currentData(), verify_image=ed.verify_img.currentText().strip(),
                verify_tol=ed.verify_tol.value(), verify_wait=ed.verify_wait.value(), retries=ed.retries.value())


def find_action_problem(ed) -> str | None:
    if ed.onfail.currentData() == "goto" and not ed.fail_label.currentText().strip():
        return "Choose the label to jump to when it is not found."
    if ed.verify.currentData() in ("image_gone", "image_appears") and not ed.verify_img.currentText().strip():
        return "Choose (or capture) the image that shows the click worked."
    return None


def build_when_box(ed, p, ctx) -> QGroupBox:
    """Trigger options for 'Whenever image / text appears'."""
    box = QGroupBox("Trigger")
    g = QGridLayout(box)
    ed.cond = QComboBox()
    ed.cond.addItems(["Whenever it APPEARS", "Whenever it DISAPPEARS"])
    ed.cond.setCurrentIndex(1 if p.get("negate") else 0)
    ed.every = dspin(0.2, 600, int(p.get("every_ms", 2000) or 2000) / 1000.0, 0.5, 1, " s")
    ed.every.setToolTip("How often to look (in the background, while the macro keeps running)")
    ed.after = QComboBox()
    for v, t in [("resume", "Carry on where the macro was"), ("restart", "Start the macro again from the top"),
                 ("goto", "Go to label…"), ("stop", "Stop the macro")]:
        ed.after.addItem(t, v)
    ed.after.setCurrentIndex(max(0, ed.after.findData(p.get("after", "resume"))))
    ed.after_label = QComboBox()
    ed.after_label.setEditable(True)
    ed.after_label.addItems(sorted(ctx.get("labels", [])))
    ed.after_label.setCurrentText(p.get("after_label", ""))
    ed.cooldown = dspin(0, 3600, int(p.get("cooldown_ms", 3000) or 0) / 1000.0, 1, 1, " s")
    ed.cooldown.setToolTip("After it has fired, don't fire again for this long (gives the game time to react)")
    ed.after.currentIndexChanged.connect(lambda: ed.after_label.setEnabled(ed.after.currentData() == "goto"))
    ed.after_label.setEnabled(ed.after.currentData() == "goto")
    g.addWidget(ed.cond, 0, 0, 1, 2)
    g.addWidget(QLabel("Check every"), 0, 2)
    g.addWidget(ed.every, 0, 3)
    g.addWidget(QLabel("Afterwards"), 1, 0)
    g.addWidget(ed.after, 1, 1, 1, 2)
    g.addWidget(ed.after_label, 1, 3)
    g.addWidget(QLabel("Don't fire again for"), 2, 0)
    g.addWidget(ed.cooldown, 2, 1)
    g.addWidget(hint("Watched in the background the whole time the macro runs, wherever it is - also inside "
                     "loops and long waits. When it's seen, the steps up to END WHEN run straight away (between "
                     "steps or during a wait); 'Click found image' clicks what it found."), 3, 0, 1, 4)
    return box


def when_params(ed) -> dict:
    return dict(negate=ed.cond.currentIndex() == 1, every_ms=int(round(ed.every.value() * 1000)),
                after=ed.after.currentData(), after_label=ed.after_label.currentText().strip(),
                cooldown_ms=int(round(ed.cooldown.value() * 1000)))


class RegionBox(QGroupBox):
    """Desktop / monitor / custom region chooser shared by image + OCR editors."""
    def __init__(self, editor: Editor, p: dict, title="Search region", on_drawn=None, tip=None):
        super().__init__(title)
        self.editor = editor
        self.on_drawn = on_drawn
        g = QGridLayout(self)
        self.r_desk = QRadioButton("Full virtual desktop")
        self.r_mon = QRadioButton("Monitor")
        self.r_reg = QRadioButton("Custom region")
        self.r_win = QRadioButton("Window")
        self.r_win.setToolTip("Only look inside one named window (chosen when you press Play) - needed when two "
                              "game windows show the same thing")
        grp = QButtonGroup(self)
        for r in (self.r_desk, self.r_mon, self.r_reg, self.r_win):
            grp.addButton(r)
        self.win = QComboBox()
        self.win.setEditable(True)
        self.win.addItems(models_window_names(editor.ctx))
        self.win.setCurrentText(p.get("region_window", "") or (self.win.itemText(0) if self.win.count() else ""))
        self.win.lineEdit().setPlaceholderText("window name, e.g. Storm")
        self.mon = QComboBox()
        try:
            for i, m in enumerate(vision.monitors()[1:], 1):
                self.mon.addItem(f"{i}:  {m['width']}×{m['height']} at ({m['left']}, {m['top']})", i)
        except Exception:
            self.mon.addItem("1", 1)
        idx = self.mon.findData(int(p.get("monitor", 1)))
        self.mon.setCurrentIndex(max(0, idx))
        reg = list(p.get("region", [0, 0, 0, 0]))
        self.rx, self.ry = spin(COORD_MIN, COORD_MAX, reg[0]), spin(COORD_MIN, COORD_MAX, reg[1])
        self.rw, self.rh = spin(0, 20000, reg[2]), spin(0, 20000, reg[3])
        for s, pre in ((self.rx, "X "), (self.ry, "Y "), (self.rw, "W "), (self.rh, "H ")):
            s.setPrefix(pre)
        draw = QPushButton(shape_icon("region"), " Draw on screen")
        draw.clicked.connect(self._draw)
        self.view_btn = QPushButton(tool_icon("view", 18), " View region")
        self.view_btn.setToolTip("Outline on screen the area this step will search, for a few seconds")
        self.view_btn.clicked.connect(self._view)
        mode = p.get("region_mode", "desktop")
        {"desktop": self.r_desk, "monitor": self.r_mon, "region": self.r_reg,
         "window": self.r_win}.get(mode, self.r_desk).setChecked(True)
        g.addWidget(self.r_desk, 0, 0, 1, 2)
        g.addWidget(self.r_mon, 1, 0)
        g.addWidget(self.mon, 1, 1, 1, 4)
        g.addWidget(self.r_reg, 2, 0)
        g.addWidget(self.rx, 2, 1)
        g.addWidget(self.ry, 2, 2)
        g.addWidget(self.rw, 2, 3)
        g.addWidget(self.rh, 2, 4)
        g.addWidget(draw, 3, 1, 1, 2)
        g.addWidget(self.view_btn, 3, 3, 1, 2)
        g.addWidget(hint(tip or "A smaller region = much faster searches."), 5, 1, 1, 4)
        g.addWidget(self.r_win, 4, 0)
        g.addWidget(self.win, 4, 1, 1, 4)
        for r in (self.r_desk, self.r_mon, self.r_reg, self.r_win):
            r.toggled.connect(self._upd)
        self._upd()

    def _upd(self):
        self.win.setEnabled(self.r_win.isChecked())
        self.mon.setEnabled(self.r_mon.isChecked())
        for s in (self.rx, self.ry, self.rw, self.rh):
            s.setEnabled(self.r_reg.isChecked())

    def _draw(self):
        def got(res):
            x, y, w, h = res["rect"]
            self.rx.setValue(x)
            self.ry.setValue(y)
            self.rw.setValue(w)
            self.rh.setValue(h)
            self.r_reg.setChecked(True)
            if self.on_drawn:
                QTimer.singleShot(150, self.on_drawn)
        self.editor.pick_point(got, mode="region")

    def _view(self):
        """Outline the area the step would search right now (same resolution the playback uses)."""
        p = {}
        self.apply(p)
        try:
            x, y, w, h = vision.resolve_region(p)
        except Exception as e:      # window not chosen yet, minimized, zero-size region ...
            QToolTip.showText(self.view_btn.mapToGlobal(self.view_btn.rect().bottomLeft()), str(e), self.view_btn)
            return
        if w <= 0 or h <= 0:
            QToolTip.showText(self.view_btn.mapToGlobal(self.view_btn.rect().bottomLeft()),
                              "The region is off every screen", self.view_btn)
            return
        name = {"window": f"Window \"{p['region_window']}\"", "monitor": f"Monitor {p['monitor']}",
                "desktop": "Whole desktop"}.get(p["region_mode"], "Region")
        old = getattr(self, "_view_ov", None)
        if old is not None:
            try:
                old.close()
            except RuntimeError:
                pass
        self._view_ov = HighlightOverlay((x, y, w, h), "rect", f"{name}  {w}×{h} at ({x}, {y})",
                                         "#4aa3ff", 3000, inside=True)
        self._view_ov.show()

    def apply(self, p: dict):
        p["region_mode"] = ("monitor" if self.r_mon.isChecked() else "region" if self.r_reg.isChecked() else
                            "window" if self.r_win.isChecked() else "desktop")
        p["region_window"] = self.win.currentText().strip()
        p["monitor"] = int(self.mon.currentData() or 1)
        p["region"] = [self.rx.value(), self.ry.value(), self.rw.value(), self.rh.value()]


class ImageEditor(Editor):
    """IF IMAGE FOUND / IF IMAGE NOT FOUND / Search for image."""
    def __init__(self, step, ctx, parent=None):
        super().__init__(step, ctx, parent, use_form=False)
        p = self.p
        self.macro = ctx["macro"]
        root = QVBoxLayout(self)
        root.setSpacing(10)

        # ---- image ----------------------------------------------------------
        img_box = QGroupBox("Template image")
        ig = QHBoxLayout(img_box)
        self.preview = QLabel()
        self.preview.setFixedSize(190, 150)
        self.preview.setAlignment(Qt.AlignCenter)
        self.preview.setStyleSheet("background:#0d1015; border:1px solid #2c333f; border-radius:6px;")
        ig.addWidget(self.preview)
        right = QVBoxLayout()
        cap_row = QHBoxLayout()
        cap_row.addWidget(QLabel("Capture:"))
        for shape in ("rect", "ellipse", "diamond", "freeform"):
            b = QToolButton()
            b.setIcon(shape_icon(shape))
            b.setIconSize(QSize(20, 20))
            b.setText(SHAPE_NAMES[shape])
            b.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
            b.setToolTip(f"Capture a {SHAPE_NAMES[shape].lower()} template from the screen")
            b.clicked.connect(lambda _=False, s=shape: self._capture(s))
            cap_row.addWidget(b)
        cap_row.addStretch(1)
        right.addLayout(cap_row)
        imp_row = QHBoxLayout()
        imp = QPushButton(tool_icon("folder", 18), " Import PNG…")
        imp.clicked.connect(self._import)
        imp_row.addWidget(imp)
        self.shape = QComboBox()
        for s in ("rect", "ellipse", "diamond", "freeform"):
            self.shape.addItem(shape_icon(s), SHAPE_NAMES[s], s)
        self.shape.setCurrentIndex(max(0, self.shape.findData(p.get("shape", "rect"))))
        self.shape.setToolTip("Change the mask shape of the current image")
        self.shape.currentIndexChanged.connect(self._reshape)
        imp_row.addWidget(QLabel("Mask:"))
        imp_row.addWidget(self.shape)
        imp_row.addStretch(1)
        right.addLayout(imp_row)
        self.name = QLineEdit(p.get("template", ""))
        self.name.setReadOnly(True)
        self.name.setPlaceholderText("(no image yet - capture or import one)")
        right.addWidget(self.name)
        right.addWidget(hint("Masked-out pixels (checkerboard) are ignored while matching, so the background "
                             "behind a diamond / round icon never breaks the match."))
        alts = list(p.get("alt_templates") or [])
        self.alt_row = QWidget()
        ar = QHBoxLayout(self.alt_row)
        ar.setContentsMargins(0, 0, 0, 0)
        self.alt_lbl = QLabel()
        self.alt_lbl.setWordWrap(True)
        b_clear = QPushButton("Clear extra looks")
        b_clear.setToolTip("Forget the extra looks learned by training (the files stay in the assets folder)")
        b_clear.clicked.connect(self._clear_alts)
        ar.addWidget(self.alt_lbl, 1)
        ar.addWidget(b_clear)
        self.alt_row.setVisible(bool(alts))
        self._set_alt_label(alts)
        right.addWidget(self.alt_row)
        right.addStretch(1)
        ig.addLayout(right, 1)
        root.addWidget(img_box)

        # ---- matching ---------------------------------------------------------
        mbox = QGroupBox("Matching")
        mf = QGridLayout(mbox)
        self.smin = dspin(0.1, 5.0, p.get("scale_min", 1.0), 0.05, suffix=" x")
        self.smax = dspin(0.1, 5.0, p.get("scale_max", 1.0), 0.05, suffix=" x")
        self.sstep = dspin(0.01, 1.0, p.get("scale_step", 0.05), 0.01)
        mf.addWidget(QLabel("Scale range"), 0, 0)
        sr = QHBoxLayout()
        sr.addWidget(self.smin)
        sr.addWidget(QLabel("to"))
        sr.addWidget(self.smax)
        sr.addWidget(QLabel("step"))
        sr.addWidget(self.sstep)
        presets = QComboBox()
        presets.addItems(["presets…", "exact (1.00x)", "±10% (0.90–1.10)", "±25% (0.75–1.25)", "0.50–1.50x",
                          "0.30–2.00x"])
        presets.activated.connect(self._scale_preset)
        sr.addWidget(presets)
        sr.addStretch(1)
        mf.addLayout(sr, 0, 1)
        self.tol = QSlider(Qt.Horizontal)
        self.tol.setRange(0, 100)
        self.tol.setValue(int(p.get("tolerance", 20)))
        self.tol_l = QLabel()
        self.tol.valueChanged.connect(self._tol_text)
        self._tol_text(self.tol.value())
        mf.addWidget(QLabel("Colour tolerance"), 1, 0)
        tr = QHBoxLayout()
        tr.addWidget(self.tol, 1)
        tr.addWidget(self.tol_l)
        mf.addLayout(tr, 1, 1)
        opt = QHBoxLayout()
        self.method = QComboBox()
        self.method.addItem("Correlation (CCOEFF) - lighting robust", "ccoeff")
        self.method.addItem("Squared difference (SQDIFF) - exact colours", "sqdiff")
        self.method.setCurrentIndex(max(0, self.method.findData(p.get("method", "ccoeff"))))
        self.gray = QCheckBox("Grayscale (faster)")
        self.gray.setChecked(bool(p.get("grayscale")))
        self.ccheck = QCheckBox("Strict colour check")
        self.ccheck.setToolTip("After a shape match, also require the average colour inside the mask to be "
                               "within tolerance (rejects same-shape / different-colour targets)")
        self.ccheck.setChecked(bool(p.get("color_check")))
        opt.addWidget(self.method)
        opt.addWidget(self.gray)
        opt.addWidget(self.ccheck)
        opt.addStretch(1)
        mf.addWidget(QLabel("Method"), 2, 0)
        mf.addLayout(opt, 2, 1)

        rot = QHBoxLayout()
        self.mode = QComboBox()
        self.mode.addItem("Template (pixel exact, any image)", "template")
        self.mode.addItem("Features (fast for any rotation, needs a detailed image)", "features")
        self.mode.setToolTip("Template compares pixels and works for every image; rotation search makes it slower.\n"
                             "Features matches distinctive points (corners, edges) so the image can be turned "
                             "or skewed - needs an image with enough detail.")
        self.mode.setCurrentIndex(max(0, self.mode.findData(p.get("match_mode", "template"))))
        self.rot = QSpinBox()
        self.rot.setRange(0, 180)
        self.rot.setSuffix("°")
        self.rot.setPrefix("± ")
        self.rot.setValue(int(round(float(p.get("rotation", 0) or 0))))
        self.rot.setToolTip("Search for the image turned up to this many degrees either way (0 = upright only, "
                            "180 = any angle). Template mode tolerates about ±10° even at 0.")
        self.persp = QCheckBox("Perspective / skew")
        self.persp.setToolTip("Features mode: also find the image when it is viewed at an angle (trapezoid)")
        self.persp.setChecked(bool(p.get("perspective")))
        self.detail = QCheckBox("Detail check (reject look-alikes)")
        self.detail.setToolTip("Compares every part of the image, not just the overall look, so a button or "
                               "icon with a different letter/number/symbol is NOT accepted. Recommended.")
        self.detail.setChecked(bool(p.get("detail_check", True)))
        self.mode.currentIndexChanged.connect(self._mode_changed)
        rot.addWidget(self.mode)
        rot.addWidget(QLabel("Rotation"))
        rot.addWidget(self.rot)
        rot.addWidget(self.persp)
        rot.addStretch(1)
        mf.addWidget(QLabel("Mode"), 3, 0)
        mf.addLayout(rot, 3, 1)
        mf.addWidget(self.detail, 4, 1)
        self.persp.setEnabled(self.mode.currentData() == "features")
        root.addWidget(mbox)

        # ---- region -------------------------------------------------------------
        self.region = RegionBox(self, p)
        root.addWidget(self.region)

        # ---- condition / action ------------------------------------------------
        if step.type == T.IF_IMAGE:
            cbox = QGroupBox("Condition")
            cl = QHBoxLayout(cbox)
            self.cond = QComboBox()
            self.cond.addItems(["IF image FOUND", "IF image NOT found"])
            self.cond.setCurrentIndex(1 if p.get("negate") else 0)
            cl.addWidget(self.cond)
            cl.addWidget(hint("Steps until ELSE / ENDIF run when the condition is true. Afterwards use "
                              "'Click found image' to click it."), 1)
            root.addWidget(cbox)
        elif step.type in WHEN_TYPES:
            root.addWidget(build_when_box(self, p, ctx))
        else:
            abox = build_find_actions(self, p, ctx)
            root.addWidget(abox)

        # ---- test ---------------------------------------------------------------
        trow = QHBoxLayout()
        tb = QPushButton(tool_icon("test", 18), "  Test Match")
        tb.setObjectName("Primary")
        tb.setToolTip("Scan the screen now and highlight the best match")
        tb.clicked.connect(self._test)
        af = QPushButton(tool_icon("pick", 18), "  Auto-Find…")
        af.setToolTip("Scan the whole range, watch the confidence climb, see every candidate on screen "
                      "and get a suggested tolerance")
        af.clicked.connect(self._auto_find)
        self.result = QLabel("")
        self.result.setWordWrap(True)
        trow.addWidget(tb)
        trow.addWidget(af)
        trow.addWidget(self.result, 1)
        root.addLayout(trow)
        self._refresh_preview()

    # ---- helpers ---------------------------------------------------------------
    def _mode_changed(self):
        feat = self.mode.currentData() == "features"
        self.persp.setEnabled(feat)
        if feat and self.rot.value() == 0:
            self.rot.setValue(180)
        if not feat:
            self.persp.setChecked(False)

    def _tol_text(self, v):
        self.tol_l.setText(f"{v}%  (min. confidence {vision.tolerance_to_threshold(v) * 100:.0f}%)")

    def _scale_preset(self, i):
        vals = {1: (1, 1), 2: (0.9, 1.1), 3: (0.75, 1.25), 4: (0.5, 1.5), 5: (0.3, 2.0)}
        if i in vals:
            self.smin.setValue(vals[i][0])
            self.smax.setValue(vals[i][1])

    def _refresh_preview(self):
        name = self.p.get("template", "")
        self.name.setText(name)
        if not name or not os.path.exists(self.macro.asset_path(name)):
            self.preview.setText("no image")
            return
        try:
            vision.template_cache._cache.pop(self.macro.asset_path(name), None)
            bgr, mask = vision.template_cache.load(self.macro.assets_dir, name)
            pm = template_preview(bgr, mask)
            if pm.width() > 180 or pm.height() > 140:
                pm = pm.scaled(180, 140, Qt.KeepAspectRatio, Qt.SmoothTransformation)
            elif pm.width() < 60 and pm.height() < 60:
                f = max(1, int(min(180 / pm.width(), 140 / pm.height(), 4)))
                pm = pm.scaled(pm.width() * f, pm.height() * f, Qt.KeepAspectRatio, Qt.FastTransformation)
            self.preview.setPixmap(pm)
            self.preview.setToolTip(f"{bgr.shape[1]} × {bgr.shape[0]} px")
        except Exception as e:
            self.preview.setText(str(e))

    def _base_name(self):
        cur = self.p.get("template", "")
        if cur:
            return os.path.splitext(cur)[0]
        return "image"

    def _capture(self, shape):
        sess = SnipSession(shape, self)

        def done(res):
            if not res or "image" not in res:
                return
            cur = str(self.p.get("template", "") or "")
            if cur and not os.path.exists(self.macro.asset_path(cur)):
                name = cur           # the step already names its image (e.g. a macro template): keep that name
            else:
                name = self.macro.unique_asset_name("capture")
            vision.save_template(self.macro.assets_dir, name, res["image"], res["mask"])
            self.p["template"] = name
            self.p["shape"] = res.get("shape", shape)
            self.shape.blockSignals(True)
            self.shape.setCurrentIndex(max(0, self.shape.findData(self.p["shape"])))
            self.shape.blockSignals(False)
            self._refresh_preview()
            self.result.setText(f"Captured {res['image'].shape[1]}×{res['image'].shape[0]} px "
                                f"at ({res['rect'][0]}, {res['rect'][1]})")
        sess.finished.connect(done)
        sess.start()
        self._sess = sess

    def _import(self):
        path, _ = QFileDialog.getOpenFileName(self, "Import template image", "",
                                              "Images (*.png *.bmp *.jpg *.jpeg)")
        if not path:
            return
        try:
            bgr, mask = vision.import_png(path)
            base = os.path.splitext(os.path.basename(path))[0]
            name = self.macro.unique_asset_name(base)
            shape = "freeform" if mask is not None else "rect"
            vision.save_template(self.macro.assets_dir, name, bgr, mask)
            self.p["template"] = name
            self.p["shape"] = shape
            self.shape.blockSignals(True)
            self.shape.setCurrentIndex(self.shape.findData(shape))
            self.shape.blockSignals(False)
            self._refresh_preview()
            self.result.setText(f"Imported {bgr.shape[1]}×{bgr.shape[0]} px"
                                + (" (alpha channel used as mask)" if mask is not None else ""))
        except Exception as e:
            QMessageBox.warning(self, "Import failed", str(e))

    def _reshape(self):
        """Regenerate the mask for the current template when the shape is changed."""
        name = self.p.get("template", "")
        shape = self.shape.currentData()
        if not name:
            self.p["shape"] = shape
            return
        if shape == "freeform":
            mpath = self.macro.asset_path(mask_name_for(name))
            if not os.path.exists(mpath):
                QMessageBox.information(self, "Freeform mask",
                                        "Freeform masks are drawn while capturing - use Capture → Freeform.")
                self.shape.blockSignals(True)
                self.shape.setCurrentIndex(self.shape.findData(self.p.get("shape", "rect")))
                self.shape.blockSignals(False)
                return
        else:
            bgr, _ = vision.import_png(self.macro.asset_path(name))
            mask = vision.make_mask(shape, bgr.shape[1], bgr.shape[0])
            vision.save_template(self.macro.assets_dir, name, bgr, mask)
        self.p["shape"] = shape
        self._refresh_preview()

    def _test(self):
        p = self.params()
        if not p.get("template"):
            self.result.setText("Capture or import an image first.")
            return
        try:
            with hidden_windows():
                res = vision.find_image(self.macro.assets_dir, p,
                                        fast=bool(self.ctx["settings"].get("fast_search", True)), prune=False)
            flash_match(res, duration_ms=2000)
            ok = res.found
            self.result.setText(res.summary())
            self.result.setStyleSheet(f"color: {'#3ddc84' if ok else '#ffb347'}; font-weight:600")
            main = self.ctx.get("main")
            if main is not None:
                main.log_message("match", f"Test match {p.get('template')}: {res.summary()}")
        except Exception as e:
            self.result.setText(f"Error: {e}")
            self.result.setStyleSheet("color:#ff5c5c")

    def _auto_find(self):
        p = self.params()
        if not p.get("template"):
            self.result.setText("Capture or import an image first.")
            return
        dlg = AutoFindDialog(self.macro.assets_dir, p, self)
        if dlg.exec() and dlg.applied:
            a = dlg.applied
            self.tol.setValue(int(a["tolerance"]))
            self.smin.setValue(a["scale_min"])
            self.smax.setValue(a["scale_max"])
            self.result.setText(dlg.summary)
            self.result.setStyleSheet("color:#3ddc84; font-weight:600")

    def validate(self):
        if not self.p.get("template"):
            return "Capture or import a template image first."
        if self.smax.value() < self.smin.value():
            return "Scale maximum must be ≥ minimum."
        if self.region.r_reg.isChecked() and (self.region.rw.value() <= 0 or self.region.rh.value() <= 0):
            return "Draw the custom search region (it has zero size)."
        if self.step.type == T.FIND_IMAGE:
            return find_action_problem(self)
        if self.step.type in WHEN_TYPES and self.after.currentData() == "goto" and not self.after_label.currentText().strip():
            return "Choose the label to go to after the trigger."

    def _set_alt_label(self, alts):
        self.alt_lbl.setText(f"<b>+{len(alts)} extra look{'s' if len(alts) != 1 else ''}</b> also accepted "
                             f"(from training): {', '.join(alts)}" if alts else "")

    def _clear_alts(self):
        self.p["alt_templates"] = []
        self._set_alt_label([])
        self.alt_row.setVisible(False)

    def params(self):
        p = self.p
        p.update(shape=self.shape.currentData(), scale_min=round(self.smin.value(), 2),
                 scale_max=round(self.smax.value(), 2), scale_step=round(self.sstep.value(), 2),
                 tolerance=self.tol.value(), method=self.method.currentData(), grayscale=self.gray.isChecked(),
                 color_check=self.ccheck.isChecked(), match_mode=self.mode.currentData(),
                 rotation=self.rot.value(), perspective=self.persp.isChecked() and self.mode.currentData() == "features",
                 detail_check=self.detail.isChecked())
        self.region.apply(p)
        if self.step.type == T.IF_IMAGE:
            p["negate"] = self.cond.currentIndex() == 1
        elif self.step.type in WHEN_TYPES:
            p.update(when_params(self))
        else:
            p.update(find_action_params(self))
        return p


# --------------------------------------------------------------------------- #
#  Auto-Find
# --------------------------------------------------------------------------- #
def conf_color(conf: float, threshold: float) -> str:
    if conf >= threshold:
        return "#39ff88"
    if conf >= threshold - 0.12:
        return "#ffcc4d"
    return "#ff5c5c"


class AutoFindWorker(QThread):
    progress = Signal(int, int, str, object)
    done = Signal(object)          # AutoFindReport or Exception

    def __init__(self, hay, origin, tpl, mask, params):
        super().__init__()
        self.args = (hay, origin, tpl, mask, params)
        self.stop_event = threading.Event()

    def run(self):
        try:
            rep = vision.auto_find(*self.args, progress=lambda i, n, s, b: self.progress.emit(i, n, s, b),
                                   stop_event=self.stop_event)
            self.done.emit(rep)
        except Exception as e:
            self.done.emit(e)


class AutoFindDialog(QDialog):
    """Scans the screen for an image step, shows the best confidence climbing live while a glowing
    box follows the current best spot, then lists every candidate and suggests a tolerance."""

    def __init__(self, assets_dir: str, params: dict, parent=None):
        super().__init__(parent)
        self.assets_dir = assets_dir
        self.p = dict(params)
        self.threshold = vision.tolerance_to_threshold(self.p.get("tolerance", 20))
        self.report = None
        self.applied = None
        self.summary = ""
        self.worker = None
        self.overlay = None
        self.setWindowTitle("Auto-Find – " + self.p.get("template", ""))
        self.setMinimumSize(680, 560)
        v = QVBoxLayout(self)

        head = QHBoxLayout()
        self.thumb = QLabel()
        self.thumb.setFixedSize(72, 72)
        self.thumb.setAlignment(Qt.AlignCenter)
        self.thumb.setStyleSheet("background:#0d1015; border:1px solid #2c333f; border-radius:6px;")
        try:
            bgr, mask = vision.template_cache.load(assets_dir, self.p["template"])
            pm = template_preview(bgr, mask).scaled(68, 68, Qt.KeepAspectRatio, Qt.SmoothTransformation)
            self.thumb.setPixmap(pm)
        except Exception:
            pass
        head.addWidget(self.thumb)
        hv = QVBoxLayout()
        self.big = QLabel("Scanning…")
        self.big.setStyleSheet("font-size: 20pt; font-weight: 700;")
        self.status = QLabel("Taking a screenshot…")
        self.status.setObjectName("Hint")
        hv.addWidget(self.big)
        hv.addWidget(self.status)
        head.addLayout(hv, 1)
        v.addLayout(head)

        self.meter = QProgressBar()
        self.meter.setRange(0, 1000)
        self.meter.setTextVisible(False)
        self.meter.setFixedHeight(16)
        v.addWidget(self.meter)
        self.need = QLabel(f"Current setting needs ≥ {self.threshold * 100:.0f}% confidence "
                           f"(tolerance {self.p.get('tolerance', 20)}%)")
        self.need.setObjectName("Hint")
        v.addWidget(self.need)
        self.scan_bar = QProgressBar()
        self.scan_bar.setFixedHeight(8)
        self.scan_bar.setTextVisible(False)
        v.addWidget(self.scan_bar)

        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["#", "Confidence", "Scale", "Position (x, y, w×h)", "Result"])
        self.table.verticalHeader().hide()
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.Stretch)
        self.table.setMinimumHeight(170)
        self.table.itemSelectionChanged.connect(self._show_selected)
        v.addWidget(QLabel("Candidates (click one to highlight it on screen):"))
        v.addWidget(self.table)

        self.verdict = QLabel("")
        self.verdict.setWordWrap(True)
        self.verdict.setTextFormat(Qt.RichText)
        v.addWidget(self.verdict)

        row = QHBoxLayout()
        self.b_again = QPushButton("Scan again")
        self.b_again.clicked.connect(self.start_scan)
        self.b_apply = QPushButton("Apply suggested tolerance")
        self.b_apply.setObjectName("Primary")
        self.b_apply.clicked.connect(lambda: self._apply(False))
        self.b_narrow = QPushButton("Apply + lock scale")
        self.b_narrow.setToolTip("Also narrow the scale range to the found size ±0.10x (much faster searches)")
        self.b_narrow.clicked.connect(lambda: self._apply(True))
        close = QPushButton("Close")
        close.clicked.connect(self.reject)
        for b in (self.b_again, self.b_apply, self.b_narrow):
            b.setEnabled(False)
            row.addWidget(b)
        row.addStretch(1)
        row.addWidget(close)
        v.addLayout(row)

    # ---- scanning -------------------------------------------------------------
    def showEvent(self, e):
        super().showEvent(e)
        if self.worker is None and self.report is None:
            QTimer.singleShot(80, self.start_scan)

    def start_scan(self):
        if self.worker is not None:
            return
        for b in (self.b_again, self.b_apply, self.b_narrow):
            b.setEnabled(False)
        self.table.setRowCount(0)
        self.verdict.setText("")
        self.big.setText("Scanning…")
        self.big.setStyleSheet("font-size: 20pt; font-weight: 700;")
        self.meter.setValue(0)
        try:
            tpl, mask = vision.template_cache.load(self.assets_dir, self.p["template"])
            rect = vision.resolve_region(self.p)
            with hidden_windows():
                hay = vision.grab(rect)
        except Exception as e:
            self._error(str(e))
            return
        if hay.size == 0:
            self._error("Search region is empty")
            return
        self.status.setText(f"Searching {rect[2]}×{rect[3]} px at "
                            f"{float(self.p.get('scale_min', 1)):.2f}–{float(self.p.get('scale_max', 1)):.2f}x…")
        self.worker = AutoFindWorker(hay, (rect[0], rect[1]), tpl, mask, self.p)
        self.worker.progress.connect(self._progress)
        self.worker.done.connect(self._done)
        self.worker.start()

    def _highlight(self, cand, color, text):
        if cand is None:
            return
        if self.overlay is None:
            self.overlay = HighlightOverlay(cand.rect, self.p.get("shape", "rect"), text, color, duration_ms=0)
            self.overlay.show()
        else:
            self.overlay._dur = 0
            self.overlay.retarget(cand.rect, text, color)
            self.overlay.show()

    def _set_meter(self, conf, color):
        self.meter.setValue(int(conf * 1000))
        self.meter.setStyleSheet(f"QProgressBar {{ background:#11141a; border:1px solid #2c333f; border-radius:4px; }}"
                                 f"QProgressBar::chunk {{ background:{color}; border-radius:3px; }}")
        self.big.setText(f"{conf * 100:.1f}%")
        self.big.setStyleSheet(f"font-size: 20pt; font-weight: 700; color:{color};")

    def _progress(self, i, n, label, best):
        self.scan_bar.setRange(0, n)
        self.scan_bar.setValue(i)
        if best is None:
            self.status.setText(f"Trying {label}  ({i}/{n})")
            return
        color = conf_color(best.confidence, self.threshold)
        self._set_meter(best.confidence, color)
        self.status.setText(f"Trying {label}  ({i}/{n}) – best so far at ({best.x}, {best.y}) "
                            f"@ {_pose(best)}")
        self._highlight(best, color, f"{best.confidence * 100:.1f}% @ {_pose(best)}")

    def _error(self, msg):
        self.big.setText("Error")
        self.status.setText(msg)
        self.b_again.setEnabled(True)

    def _done(self, rep):
        self.worker.wait()
        self.worker = None
        self.b_again.setEnabled(True)
        if isinstance(rep, Exception):
            self._error(str(rep))
            return
        self.report = rep
        self.status.setText(f"Scan finished in {rep.elapsed_ms:.0f} ms – {len(rep.candidates)} distinct spots ranked")
        self.table.setRowCount(len(rep.candidates))
        for r, c in enumerate(rep.candidates):
            ok = c.confidence >= self.threshold and c.color_ok
            why = "MATCH" if ok else "colour differs" if not c.color_ok else (
                "look-alike (details differ)" if c.detail is not None and c.detail < 0.6 and c.overall >= self.threshold
                else "below threshold")
            vals = [str(r + 1), f"{c.confidence * 100:.1f}%", _pose(c), f"({c.x}, {c.y}, {c.w}×{c.h})", why]
            for col, t in enumerate(vals):
                it = QTableWidgetItem(t)
                if col in (1, 4):
                    it.setForeground(QColor(conf_color(c.confidence, self.threshold) if c.color_ok else "#ff5c5c"))
                self.table.setItem(r, col, it)
        self.table.resizeColumnsToContents()
        best = rep.best
        if best is None:
            self.big.setText("No match")
            self.verdict.setObjectName("ErrorPanel")
            self.verdict.setText(rep.message)
        else:
            color = conf_color(best.confidence, self.threshold)
            self._set_meter(best.confidence, color)
            icon = {"great": "✔", "ok": "✔", "ambiguous": "⚠", "weak": "✖"}.get(rep.verdict, "")
            now = "would be FOUND" if best.confidence >= self.threshold and best.color_ok else "would NOT be found"
            text = f"<b>{icon} {html_escape(rep.message)}</b><br>With the current tolerance the target {now}."
            if rep.verdict in ("great", "ok", "ambiguous"):
                text += (f"<br>Suggested tolerance: <b>{rep.suggested_tolerance}%</b> "
                         f"(needs ≥ {100 - rep.suggested_tolerance}% confidence).")
                self.b_apply.setEnabled(True)
                self.b_narrow.setEnabled(True)
            else:
                text += (f"<br>It would need about {rep.suggested_tolerance}% tolerance to match – too loose "
                         "to be reliable, so nothing is suggested.")
            self.verdict.setObjectName("OkPanel" if rep.verdict in ("great", "ok") else "ErrorPanel")
            self.verdict.setText(text)
            self._highlight(best, color, f"BEST {best.confidence * 100:.1f}% @ {_pose(best)}")
            if self.overlay:
                self.overlay.finish(6000)
                self.overlay = None
            self.table.blockSignals(True)
            self.table.selectRow(0)
            self.table.blockSignals(False)
        self.verdict.style().unpolish(self.verdict)
        self.verdict.style().polish(self.verdict)

    def _show_selected(self):
        if not self.report:
            return
        rows = self.table.selectionModel().selectedRows()
        if not rows:
            return
        c = self.report.candidates[rows[0].row()]
        color = conf_color(c.confidence, self.threshold) if c.color_ok else "#ff5c5c"
        ov = HighlightOverlay(c.rect, self.p.get("shape", "rect"),
                              f"#{rows[0].row() + 1}  {c.confidence * 100:.1f}% @ {_pose(c)}", color, 2500)
        ov.show()

    def _apply(self, lock_scale):
        rep = self.report
        if not rep or not rep.best:
            return
        a = {"tolerance": int(rep.suggested_tolerance), "scale_min": float(self.p.get("scale_min", 1)),
             "scale_max": float(self.p.get("scale_max", 1))}
        if lock_scale:
            a["scale_min"] = round(max(0.1, rep.best.scale - 0.1), 2)
            a["scale_max"] = round(rep.best.scale + 0.1, 2)
        self.applied = a
        self.summary = (f"Auto-Find: best {rep.best.confidence * 100:.1f}% @ {_pose(rep.best)} → "
                        f"tolerance {a['tolerance']}%" + (f", scale {a['scale_min']:.2f}–{a['scale_max']:.2f}x"
                                                          if lock_scale else ""))
        self.accept()

    def done(self, r):
        if self.worker is not None:
            self.worker.stop_event.set()
            self.worker.wait(3000)
            self.worker = None
        if self.overlay is not None:
            self.overlay.finish(300)
            self.overlay = None
        super().done(r)


def _pose(c) -> str:
    """'1.25x' or '1.25x 30°' for a candidate."""
    a = float(getattr(c, "angle", 0.0) or 0.0)
    return f"{c.scale:.2f}x" + (f" {a:+.0f}°" if abs(a) >= 1 else "")


def html_escape(t: str) -> str:
    import html
    return html.escape(t)


class TextEditor(Editor):
    """If text found / Search for text (OCR). Finds the words on screen and can click them."""
    def __init__(self, step, ctx, parent=None):
        super().__init__(step, ctx, parent, use_form=False)
        p = self.p
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        tbox = QGroupBox("Text to find")
        f = QFormLayout(tbox)
        f.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)
        if step.type == T.IF_TEXT:
            self.cond = QComboBox()
            self.cond.addItems(["text FOUND", "text NOT found"])
            self.cond.setCurrentIndex(1 if p.get("negate") else 0)
            f.addRow("If", self.cond)
        self.text = QLineEdit(p.get("text", ""))
        self.text.setPlaceholderText("e.g. LOGAN  or  Start Game")
        f.addRow("Text", self.text)
        row = QHBoxLayout()
        self.whole = QCheckBox("Whole words only")
        self.whole.setToolTip("LOGAN matches the word LOGAN but never SLOGAN or LOGANS")
        self.whole.setChecked(bool(p.get("whole_word", True)))
        self.case = QCheckBox("Case sensitive")
        self.case.setChecked(bool(p.get("case")))
        self.look = QCheckBox("Treat O/0, I/1/l, S/5, B/8 as equal")
        self.look.setToolTip("Helps when the OCR misreads a stylised font - but then L0GAN (zero) also "
                             "counts as LOGAN. Off = every character must match.")
        self.look.setChecked(bool(p.get("lookalikes")))
        for w in (self.whole, self.case, self.look):
            row.addWidget(w)
        row.addStretch(1)
        f.addRow("", row)
        row2 = QHBoxLayout()
        self.sim = QSpinBox()
        self.sim.setRange(50, 100)
        self.sim.setSuffix(" %")
        self.sim.setValue(int(p.get("similarity", 100)))
        self.sim.setToolTip("100% = exact text (recommended). Lower only if the OCR keeps misreading one "
                            "letter - at 80% 'LOGAN' would also accept 'LOGIN' or 'HOGAN'.")
        self.minc = QSpinBox()
        self.minc.setRange(0, 99)
        self.minc.setSuffix(" %")
        self.minc.setSpecialValueText("any")
        self.minc.setValue(int(p.get("min_conf", 0) or 0))
        self.minc.setToolTip("Ignore words the OCR itself is unsure about")
        self.occ = QSpinBox()
        self.occ.setRange(1, 99)
        self.occ.setValue(int(p.get("occurrence", 1) or 1))
        self.occ.setToolTip("If the text appears several times: 1 = first in reading order "
                            "(top to bottom, left to right)")
        row2.addWidget(QLabel("Similarity"))
        row2.addWidget(self.sim)
        row2.addWidget(QLabel("  Min OCR conf."))
        row2.addWidget(self.minc)
        row2.addWidget(QLabel("  Use match #"))
        row2.addWidget(self.occ)
        row2.addStretch(1)
        f.addRow("Strictness", row2)
        self.alts = QLineEdit(", ".join(p.get("alt_texts") or []))
        self.alts.setPlaceholderText("optional - other spellings to accept, e.g. L0GAN, LOGAM")
        self.alts.setToolTip("Also accepted when the main text isn't read (comma separated). Training fills this in "
                             "with the ways OCR actually reads the name.")
        f.addRow("Also accept", self.alts)
        f.addRow("", hint("Defaults are strict: the exact words must be read, so text in the same font "
                          "with different content (LOGIN, HOGAN, SLOGAN…) is never clicked. Needs Tesseract "
                          "(+ pytesseract) or easyocr. Everything read is stored in $ocr_text."))
        root.addWidget(tbox)
        self.region = RegionBox(self, p, "Read text in")
        root.addWidget(self.region)
        if step.type == T.FIND_TEXT:
            root.addWidget(build_find_actions(self, p, ctx))
        elif step.type in WHEN_TYPES:
            root.addWidget(build_when_box(self, p, ctx))
        trow = QHBoxLayout()
        tb = QPushButton(tool_icon("test", 18), "  Test")
        tb.setObjectName("Primary")
        tb.setToolTip("Read the screen now and highlight where the text is")
        tb.clicked.connect(self._test)
        self.result = QLabel("")
        self.result.setWordWrap(True)
        trow.addWidget(tb)
        trow.addWidget(self.result, 1)
        root.addLayout(trow)
        root.addStretch(1)

    def _test(self):
        p = self.params()
        if not p.get("text", "").strip():
            self.result.setText("Enter the text to look for.")
            return
        st = self.ctx["settings"]
        try:
            with hidden_windows():
                res = vision.find_text(p, st.get("ocr_engine", "auto"), st.get("tesseract_cmd", ""))
            flash_match(res, duration_ms=2000)
            text = res.summary()
            if not res.found:
                text += "\nRead: " + " ".join(res.ocr_text.split())[:240]
            self.result.setText(text)
            self.result.setStyleSheet(f"color: {'#3ddc84' if res.found else '#ffb347'}; font-weight:600")
            main = self.ctx.get("main")
            if main is not None:
                main.log_message("match", f"Test text {p.get('text')!r}: {res.summary()}")
        except Exception as e:
            self.result.setText(f"Error: {e}")
            self.result.setStyleSheet("color:#ff5c5c")

    def validate(self):
        if not self.text.text().strip():
            return "Enter the text to look for."
        if self.region.r_reg.isChecked() and (self.region.rw.value() <= 0 or self.region.rh.value() <= 0):
            return "Draw the custom region (it has zero size)."
        if self.step.type == T.FIND_TEXT:
            return find_action_problem(self)
        if self.step.type in WHEN_TYPES and self.after.currentData() == "goto" and not self.after_label.currentText().strip():
            return "Choose the label to go to after the trigger."

    def params(self):
        p = self.p
        p.update(text=self.text.text(), case=self.case.isChecked(), whole_word=self.whole.isChecked(),
                 lookalikes=self.look.isChecked(), similarity=self.sim.value(), min_conf=self.minc.value(),
                 occurrence=self.occ.value(),
                 alt_texts=[a.strip() for a in self.alts.text().split(",") if a.strip()])
        self.region.apply(p)
        if self.step.type == T.IF_TEXT:
            p["negate"] = self.cond.currentIndex() == 1
        elif self.step.type in WHEN_TYPES:
            p.update(when_params(self))
        else:
            p.update(find_action_params(self))
        return p


class RepeatEditor(Editor):
    def __init__(self, step, ctx, parent=None):
        super().__init__(step, ctx, parent)
        c = int(self.p.get("count", 10))
        self.count = spin(0, 100_000_000, max(c, 1))
        self.inf = QCheckBox("Repeat forever (until STOP / BREAK / F12)")
        self.inf.setChecked(c < 0)
        self.inf.toggled.connect(lambda on: self.count.setEnabled(not on))
        self.count.setEnabled(c >= 0)
        self.form.addRow("Repeat", self.count)
        self.form.addRow("", self.inf)
        self.form.addRow("", hint("Everything between REPEAT and END REPEAT runs this many times. "
                                  "$loop holds the current iteration (1, 2, 3…)."))

    def params(self):
        self.p["count"] = -1 if self.inf.isChecked() else self.count.value()
        return self.p


class LogEditor(Editor):
    def __init__(self, step, ctx, parent=None):
        super().__init__(step, ctx, parent)
        self.msg = QLineEdit(self.p.get("message", ""))
        self.msg.setPlaceholderText("count is {$count}")
        self.form.addRow("Message", self.msg)

    def params(self):
        self.p["message"] = self.msg.text()
        return self.p


class CommentEditor(Editor):
    def __init__(self, step, ctx, parent=None):
        super().__init__(step, ctx, parent)
        self.text = QLineEdit(self.p.get("text", ""))
        self.form.addRow("Comment", self.text)

    def params(self):
        self.p["text"] = self.text.text()
        return self.p


WINDOW_COLORS = ["#4aa3ff", "#ff6b9a", "#ffcc4d", "#5fd4a0", "#b98cff", "#ff9f43"]


def flash_window(name: str, idx: int = 0, ms: int = 2200):
    """Outline a bound window on screen with its name, so you can see which window is which."""
    import windows
    try:
        rect = windows.rect(name)
    except windows.WindowError:
        return None
    ov = HighlightOverlay(rect, "rect", name, WINDOW_COLORS[idx % len(WINDOW_COLORS)], ms)
    ov.show()
    return ov


class MonitorCopyDialog(QDialog):
    """File > Copy for another monitor: save a copy of the macro with every fixed screen position moved from
    one monitor (or point) to another. The new file is named <name>_<x>x<y>.json."""
    def __init__(self, macro, folder: str, parent=None):
        super().__init__(parent)
        from models import screen_points
        self.macro = macro
        self.folder = folder
        self.created_path = None
        self.setWindowTitle("Copy for another monitor")
        self.setMinimumWidth(640)
        try:
            self.mons = [dict(m) for m in vision.monitors()[1:]]
        except Exception:
            self.mons = []
        v = QVBoxLayout(self)
        v.addWidget(hint("Makes a copy of this macro for another monitor: every fixed screen position (clicks, "
                         "moves, recorded paths, pixel checks, custom search / read areas) moves by the distance "
                         "between the two top-left corners. Searches limited to a named window, offsets and "
                         "<i>Click found image</i> need no change. The original macro is not changed."))
        g = QGridLayout()
        self.rows = {}
        for r, (key, label) in enumerate((("src", "Made on"), ("dst", "Run on"))):
            combo = QComboBox()
            for i, m in enumerate(self.mons, 1):
                combo.addItem(f"Monitor {i}:  {m['width']}×{m['height']}, top-left ({m['left']}, {m['top']})", i)
            combo.addItem("Custom point", 0)
            x, y = spin(COORD_MIN, COORD_MAX, 0), spin(COORD_MIN, COORD_MAX, 0)
            x.setPrefix("X ")
            y.setPrefix("Y ")
            pick = QPushButton(tool_icon("pick", 18), " Click on screen…")
            pick.setToolTip("Click anywhere on a monitor to use its top-left corner (or the exact point - see "
                            "the option below)")
            g.addWidget(QLabel(f"<b>{label}</b>"), r, 0)
            g.addWidget(combo, r, 1)
            g.addWidget(x, r, 2)
            g.addWidget(y, r, 3)
            g.addWidget(pick, r, 4)
            self.rows[key] = (combo, x, y)
            combo.currentIndexChanged.connect(lambda _=0, k=key: self._combo_changed(k))
            x.valueChanged.connect(self._update)
            y.valueChanged.connect(self._update)
            pick.clicked.connect(lambda _=False, k=key: self._pick(k))
        g.setColumnStretch(1, 1)
        v.addLayout(g)
        self.snap = QCheckBox("A click on screen means that monitor's top-left corner")
        self.snap.setToolTip("Off: use the exact point you click, e.g. the same corner of a game window in its "
                             "old and new position")
        self.snap.setChecked(True)
        v.addWidget(self.snap)
        self.scale = QCheckBox()
        self.scale.toggled.connect(self._update)
        v.addWidget(self.scale)
        self.summary = QLabel()
        self.summary.setWordWrap(True)
        v.addWidget(self.summary)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.ok = bb.button(QDialogButtonBox.Ok)
        self.ok.setText("Create copy")
        self.ok.setObjectName("Primary")
        bb.accepted.connect(self._create)
        bb.rejected.connect(self.reject)
        v.addWidget(bb)
        # defaults: from = the monitor holding most of the macro's positions, to = the next monitor
        votes = [0] * len(self.mons)
        for px, py in screen_points(macro.steps):
            i = self._monitor_at(px, py)
            if i:
                votes[i - 1] += 1
        src = (votes.index(max(votes)) + 1) if self.mons and max(votes) else (1 if self.mons else 0)
        dst = next((i for i in range(1, len(self.mons) + 1) if i != src), src)
        self._set_row("src", src)
        self._set_row("dst", dst)
        self._update()

    # ---- helpers ---------------------------------------------------------
    def _monitor_at(self, x, y) -> int:
        for i, m in enumerate(self.mons, 1):
            if m["left"] <= x < m["left"] + m["width"] and m["top"] <= y < m["top"] + m["height"]:
                return i
        return 0

    def _set_row(self, key, mon, point=None):
        combo, x, y = self.rows[key]
        combo.blockSignals(True)
        combo.setCurrentIndex(max(0, combo.findData(mon)))
        combo.blockSignals(False)
        if mon:
            m = self.mons[mon - 1]
            point = (m["left"], m["top"])
        if point is not None:
            x.setValue(int(point[0]))
            y.setValue(int(point[1]))
        x.setEnabled(not mon)
        y.setEnabled(not mon)
        self._update()

    def _combo_changed(self, key):
        self._set_row(key, int(self.rows[key][0].currentData() or 0))

    def _pick(self, key):
        def got(res):
            px, py = res["point"]
            mon = self._monitor_at(px, py) if self.snap.isChecked() else 0
            self._set_row(key, mon, None if mon else (px, py))
        sess = SnipSession("point", self)
        sess.finished.connect(lambda res: got(res) if res else None)
        sess.start()
        self._sess = sess

    def point(self, key):
        _, x, y = self.rows[key]
        return x.value(), y.value()

    def _scale_info(self):
        a, b = int(self.rows["src"][0].currentData() or 0), int(self.rows["dst"][0].currentData() or 0)
        if a and b:
            ma, mb = self.mons[a - 1], self.mons[b - 1]
            if (ma["width"], ma["height"]) != (mb["width"], mb["height"]):
                return ma, mb
        return None

    def plan(self):
        """(new steps, changed count, scale, monitor map, new file path)."""
        from models import monitor_copy_stem, shift_steps
        src, dst = self.point("src"), self.point("dst")
        info = self._scale_info()
        scale = (1.0, 1.0)
        if info and self.scale.isChecked():
            ma, mb = info
            scale = (mb["width"] / ma["width"], mb["height"] / ma["height"])
        a, b = int(self.rows["src"][0].currentData() or 0), int(self.rows["dst"][0].currentData() or 0)
        mmap = {a: b} if a and b else None
        steps, changed = shift_steps(self.macro.steps, src, dst, scale, mmap)
        stem = monitor_copy_stem(self.macro.name or "macro", dst)
        return steps, changed, scale, mmap, os.path.join(self.folder, stem + ".json")

    def _update(self):
        if not hasattr(self, "summary"):
            return
        info = self._scale_info()
        self.scale.setEnabled(bool(info))
        if info:
            ma, mb = info
            self.scale.setText(f"Also stretch positions to the other screen size ({ma['width']}×{ma['height']} → "
                               f"{mb['width']}×{mb['height']}) - only if the game fills the screen the same way")
        else:
            self.scale.setText("Also stretch positions to the other screen size (both monitors are the same size)")
            self.scale.setChecked(False)
        steps, changed, scale, _, path = self.plan()
        (sx, sy), (dx, dy) = self.point("src"), self.point("dst")
        same = (sx, sy) == (dx, dy) and scale == (1.0, 1.0)
        msg = (f"Moves everything by <b>{dx - sx:+d}, {dy - sy:+d}</b>"
               + (f", stretched ×{scale[0]:.3g} / ×{scale[1]:.3g}" if scale != (1.0, 1.0) else "")
               + f" · <b>{changed}</b> step{'s' if changed != 1 else ''} change<br>New file: <b>"
               + os.path.basename(path) + "</b>" + (" (exists - will be replaced)" if os.path.exists(path) else "")
               + "<br><span style='color:#9aa4b2'>in " + self.folder + "</span>")
        if same:
            msg = "Choose a different monitor (or point) to run on."
        self.summary.setText(msg)
        self.ok.setEnabled(not same)

    def _create(self):
        from models import Macro
        steps, changed, _, _, path = self.plan()
        if os.path.exists(path) and QMessageBox.question(
                self, "Replace file", f"{os.path.basename(path)} already exists. Replace it?") != QMessageBox.Yes:
            return
        try:
            m = Macro(name=self.macro.name, steps=steps, assets_dir=self.macro.assets_dir)
            m.save(path)
        except Exception as e:
            QMessageBox.critical(self, "Copy failed", str(e))
            return
        self.created_path = path
        self.changed = changed
        self.accept()


class WindowsDialog(QDialog):
    """Choose which real window each window name of the macro means (e.g. Storm = left game window).

    Windows are remembered by their handle, which is unique per open window, so two copies of the same game
    (same title, same program) are told apart reliably. Shown when Play is pressed, so you can confirm it."""

    def __init__(self, names: list[str], settings, parent=None, start_text="Start"):
        super().__init__(parent)
        import windows
        self.windows = windows
        self.names = list(names)
        self.settings = settings
        self.setWindowTitle("Choose windows")
        self.setMinimumWidth(640)
        v = QVBoxLayout(self)
        v.addWidget(hint("This macro controls several windows. For each name, press <b>Pick</b>: every open window is "
                         "outlined in its own colour and listed with a matching dot. Click the window on the screen, or "
                         "double-click it in the list. Each chosen window is outlined with its name so you can check "
                         "them before starting."))
        g = QGridLayout()
        g.setColumnStretch(1, 1)
        self.info: dict[str, QLabel] = {}
        for r, n in enumerate(self.names):
            name = QLabel(f"<b style='color:{WINDOW_COLORS[r % len(WINDOW_COLORS)]}'>{n}</b>")
            info = QLabel()
            info.setWordWrap(True)
            info.setTextInteractionFlags(Qt.TextSelectableByMouse)
            pick = QPushButton(tool_icon("pick", 18), " Pick")
            pick.setToolTip(f"Click on the {n} window")
            pick.clicked.connect(lambda _=False, n=n: self._pick(n))
            show = QPushButton("Show")
            show.setToolTip("Outline this window on screen")
            show.clicked.connect(lambda _=False, n=n, r=r: flash_window(n, r))
            g.addWidget(name, r, 0)
            g.addWidget(info, r, 1)
            g.addWidget(pick, r, 2)
            g.addWidget(show, r, 3)
            self.info[n] = info
        v.addLayout(g)
        row = QHBoxLayout()
        if len(self.names) == 2:
            sw = QPushButton(f"Swap {self.names[0]} ⇄ {self.names[1]}")
            sw.clicked.connect(self._swap)
            row.addWidget(sw)
        row.addStretch(1)
        v.addLayout(row)
        self.skip_note = hint("")
        self.skip_note.hide()
        v.addWidget(self.skip_note)
        self.ask = QCheckBox("Ask me every time I press Play")
        self.ask.setChecked(bool(settings.get("ask_windows", True)))
        v.addWidget(self.ask)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.ok = bb.button(QDialogButtonBox.Ok)
        self.ok.setText(start_text)
        bb.accepted.connect(self._accept)
        bb.rejected.connect(self.reject)
        v.addWidget(bb)
        self._refresh()

    def showEvent(self, e):
        super().showEvent(e)
        QTimer.singleShot(150, self._flash_all)

    def _flash_all(self):
        for i, n in enumerate(self.names):
            if self.windows.is_bound(n):
                flash_window(n, i)

    def _refresh(self):
        for i, n in enumerate(self.names):
            ok = self.windows.is_bound(n)
            color = "#5fd38d" if ok else "#f0a35e"
            self.info[n].setText(f"<span style='color:{color}'>{'●' if ok else '○'}</span> "
                                 + self.windows.describe(n).replace("<", "&lt;"))
        self.ok.setEnabled(all(self.windows.is_bound(n) for n in self.names))

    def _pick(self, name):
        from winpick import WindowPickSession
        bound = {n: self.windows.BOUND[n] for n in self.names if self.windows.is_bound(n)}
        sess = WindowPickSession(name, self, bound)

        def done(hwnd):
            if not hwnd:
                if sess.error:
                    QMessageBox.warning(self, "Choose windows", sess.error)
                return
            for other in self.names:
                if other != name and self.windows.BOUND.get(other) == hwnd and self.windows.is_bound(other):
                    if QMessageBox.question(self, "Choose windows", f"That window is already {other}. Use it for "
                                            f"{name} instead (and un-choose {other})?") != QMessageBox.Yes:
                        return
                    self.windows.BOUND.pop(other, None)
            self.windows.bind(name, hwnd)
            self._refresh()
            flash_window(name, self.names.index(name))
        sess.finished.connect(done)
        sess.start()
        self._sess = sess

    def _swap(self):
        a, b = self.names[0], self.names[1]
        ha, hb = self.windows.BOUND.get(a), self.windows.BOUND.get(b)
        for n, h in ((a, hb), (b, ha)):
            if h:
                self.windows.bind(n, h)
            else:
                self.windows.BOUND.pop(n, None)
        self._refresh()
        self._flash_all()

    def _accept(self):
        self.settings["ask_windows"] = self.ask.isChecked()
        try:
            self.settings.save()
        except AttributeError:
            pass
        self.accept()


def html_escape(t) -> str:
    import html
    return html.escape(str(t))


class ReadTextEditor(Editor):
    """READ NUMBER / READ TEXT: OCR a small area into a variable (e.g. the HP number on a health globe)."""
    def __init__(self, step, ctx, parent=None):
        super().__init__(step, ctx, parent, use_form=False)
        p = self.p
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        box = QGroupBox("Read")
        f = QFormLayout(box)
        f.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.kind = QComboBox()
        self.kind.addItem("A number (digits only)", True)
        self.kind.addItem("Text", False)
        self.kind.setCurrentIndex(0 if p.get("numbers", True) else 1)
        f.addRow("What", self.kind)
        self.var = QLineEdit(str(p.get("var", "value")).lstrip("$"))
        self.var.setPlaceholderText("e.g. storm_hp")
        self.var.setValidator(QRegularExpressionValidator(QRegularExpression(r"\$?[A-Za-z_]\w*")))
        f.addRow("Into variable  $", self.var)
        self.tries = spin(1, 20, p.get("tries", 3))
        self.tries.setToolTip("If the reading is unclear (animation, a damage number flying over it…) look "
                              "again, 150 ms apart")
        f.addRow("Tries", self.tries)
        root.addWidget(box)
        h = hint("Unclear reading → $found = 0 and the variable keeps its last value (never a guess).\n"
                 "Then use it like:  IF $found == 1  →  IF $storm_hp < 2500  →  click the potion")
        h.setToolTip("Several cleaned-up copies of the area are read and must agree on the same number")
        root.addWidget(h)
        self.region = RegionBox(self, p, "Area to read", on_drawn=self._test,
                                tip="Just the number, a few pixels of margin.")
        root.addWidget(self.region)
        # ---- live preview: what this step reads right now, and what the IF checks that use it would do
        live = QGroupBox("Preview - what it reads right now")
        lv = QVBoxLayout(live)
        trow = QHBoxLayout()
        self.live = QCheckBox("Live (every second)")
        self.live.setChecked(True)
        self.live.setToolTip("Keep reading the area while this window is open")
        self.live.toggled.connect(lambda on: self._schedule(0) if on else self._timer.stop())
        tb = QPushButton(tool_icon("test", 18), "  Read now")
        tb.setToolTip("Read the area once now (also noted in the log)")
        tb.clicked.connect(self._test)
        trow.addWidget(self.live)
        trow.addStretch(1)
        trow.addWidget(tb)
        lv.addLayout(trow)
        prow = QHBoxLayout()
        self.preview = QLabel()
        self.preview.setMinimumSize(10, 10)
        self.preview.setAlignment(Qt.AlignCenter)
        self.preview.setStyleSheet("background:#0d1015; border:1px solid #2c333f; border-radius:4px;")
        self.preview.setMinimumSize(120, 72)          # room for the picture from the start (no jump when it comes)
        self.result = QLabel("Reading…")
        self.result.setWordWrap(True)
        prow.addWidget(self.preview)
        prow.addWidget(self.result, 1)
        lv.addLayout(prow)
        self.uses = QLabel("")
        self.uses.setTextFormat(Qt.RichText)            # one check per line (no wrapping: keeps its height right)
        lv.addWidget(self.uses)
        lv.addWidget(hint("Shows the screen as it is now. When the macro runs, a Focus window step before this "
                          "one brings the game to the front first."))
        root.addWidget(live)
        root.addStretch(1)
        # filled in now (not after the first read) so the window opens tall enough for every check
        self.uses.setText(self._uses_text(str(p.get("var", "value")).lstrip("$"), None, pending=True))
        self.uses.setVisible(bool(self.uses.text()))
        self._busy = False
        self._open = False
        self._log_next = False
        self._excluded = []
        self._done.connect(self._show_result)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(lambda: self._read(log=False))

    _done = Signal(object, object, object)       # params, image, ReadResult or Exception (from the reader thread)

    # ---- live reading ------------------------------------------------------------
    def showEvent(self, e):
        super().showEvent(e)
        if not self._open:
            self._open = True
            # keep Macro Studio's own windows out of the picture (no flicker; Windows 10 2004+)
            for w in QApplication.topLevelWidgets():
                if w.isVisible() and exclude_from_capture(w, True):
                    self._excluded.append(w)
            self._schedule(150)

    def hideEvent(self, e):
        self._open = False
        self._timer.stop()
        for w in self._excluded:
            try:
                exclude_from_capture(w, False)
            except RuntimeError:
                pass
        self._excluded = []
        super().hideEvent(e)

    def _schedule(self, ms):
        if self._open and self.live.isChecked() and not self._busy:
            self._timer.start(ms)

    def _test(self):
        self._read(log=True)

    def _read(self, log: bool):
        if self._busy:
            return
        p = copy.deepcopy(self.params())
        if p.get("region_mode") == "region" and not all(p["region"][2:]):
            self._set_result("Draw the area first.", "#ffb347")
            self._schedule(1000)
            return
        st = self.ctx["settings"]
        try:
            if self._excluded or not log:
                img = vision.grab(vision.resolve_region(p))
            else:
                with hidden_windows():
                    img = vision.grab(vision.resolve_region(p))
        except Exception as e:  # noqa: BLE001
            self._set_result(f"Error: {e}", "#ff5c5c")
            self._schedule(1500)
            return
        self._busy = True
        self._log_next = log
        eng, cmd = st.get("ocr_engine", "auto"), st.get("tesseract_cmd", "")

        def work():
            try:
                res = vision.read_value(p, eng, cmd, screenshot=img)
            except Exception as e:  # noqa: BLE001
                res = e
            try:
                self._done.emit(p, img, res)
            except RuntimeError:        # the dialog was closed meanwhile
                pass
        threading.Thread(target=work, daemon=True).start()

    def _set_result(self, text, color):
        self.result.setText(text)
        self.result.setStyleSheet(f"color:{color}; font-weight:600")

    def _show_result(self, p, img, res):
        self._busy = False
        if isinstance(res, Exception):
            self._set_result(f"Error: {res}", "#ff5c5c")
            self.uses.setText("")
            self._schedule(1500)
            return
        h, w = img.shape[:2]
        f = min(6.0, 260 / max(w, 1), 70 / max(h, 1))
        pm = QPixmap.fromImage(bgr_to_qimage(img)).scaled(max(1, int(w * f)), max(1, int(h * f)),
                                                         Qt.KeepAspectRatio, Qt.SmoothTransformation)
        self.preview.setPixmap(pm)
        self.preview.show()
        var = p.get("var", "value")
        text = (f"${var} = {res.value}" if res.ok
                else "Could not read it - $found would be 0 (the macro keeps the last value)")
        text += f"\n{res.summary()}"
        if not res.ok and p.get("numbers", True):
            text += "\nReadings: " + res.raw
        self._set_result(text, "#3ddc84" if res.ok else "#ffb347")
        self.uses.setText(self._uses_text(var, res.value if res.ok else None))
        self.uses.setVisible(bool(self.uses.text()))
        win = self.window()                           # grow the window if this reading needs more room
        need = win.sizeHint().height()
        if win.isVisible() and need > win.height():
            avail = win.screen().availableGeometry().height() if win.screen() else need
            win.resize(win.width(), min(need, avail - 40))
        if self._log_next:
            main = self.ctx.get("main")
            if main is not None:
                main.log_message("match" if res.ok else "warn", f"Test read ${var}: {res.summary()}")
        self._schedule(1000)

    def _uses_text(self, var: str, value, pending=False) -> str:
        """The IF checks in the macro that use this variable, worked out with the value read now."""
        from engine import compare, evaluate, interpolate
        macro = self.ctx.get("macro")
        steps = list(getattr(macro, "steps", []) or [])
        known = {}
        for s in steps:                     # SET steps with fixed values, e.g. $storm_potion_at = 4000
            if s.type == T.SET_VAR and s.enabled:
                try:
                    v = evaluate(s.params.get("expr", ""), known)
                    if isinstance(v, (int, float)) and not isinstance(v, bool):
                        known[str(s.params.get("name", ""))] = v
                except Exception:  # noqa: BLE001 - depends on run-time values
                    pass
        rows = []
        for i, s in enumerate(steps):
            if s.type != T.IF_VAR or not s.enabled or str(s.params.get("name", "")) != var:
                continue
            op, rhs = s.params.get("op", "=="), str(s.params.get("value", ""))
            cond = f"L{i + 1}&nbsp; IF ${var} {html_escape(op)} {html_escape(rhs)}"
            try:
                right = evaluate(rhs, known)
            except Exception:  # noqa: BLE001
                right = None
            if pending:
                verdict = "<span style='color:#8b95a3'>reading…</span>"
            elif value is None:
                verdict = "<span style='color:#8b95a3'>skipped - nothing was read</span>"
            elif right is None or (isinstance(right, str) and "$" in rhs):
                verdict = "<span style='color:#8b95a3'>depends on a value set while the macro runs</span>"
            else:
                r = compare(value, op, right)
                verdict = (f"{value} {html_escape(op)} {right} → "
                           f"<b style='color:{'#3ddc84' if r else '#ffb347'}'>{'YES' if r else 'no'}</b>")
                if r:
                    nxt = next((t for t in steps[i + 1:i + 6] if t.type == T.LOG), None)
                    if nxt is not None:
                        verdict += (f" &nbsp;<span style='color:#8b95a3'>(then: "
                                    f"{html_escape(interpolate(nxt.params.get('message', ''), dict(known, **{var: value})))})</span>")
            if s.comment:
                cond += f" <span style='color:#8b95a3'>; {html_escape(s.comment)}</span>"
            rows.append(f"{cond}<br>&nbsp;&nbsp;&nbsp;&nbsp;{verdict}")
        if not rows:
            return ""
        return "<span style='color:#c8d0dc'><b>Checks that use it:</b></span><br>" + "<br>".join(rows)

    def validate(self):
        if not re.fullmatch(r"[A-Za-z_]\w*", self.var.text().strip().lstrip("$")):
            return "Enter a variable name, e.g. storm_hp"
        if self.region.r_reg.isChecked() and (self.region.rw.value() <= 0 or self.region.rh.value() <= 0):
            return "Draw the area to read (it has zero size)."

    def params(self):
        self.p.update(var=self.var.text().strip().lstrip("$") or "value", numbers=bool(self.kind.currentData()),
                      tries=self.tries.value())
        self.region.apply(self.p)
        return self.p


class FocusWindowEditor(Editor):
    def __init__(self, step, ctx, parent=None):
        super().__init__(step, ctx, parent)
        import windows
        self.windows = windows
        self.name = QComboBox()
        self.name.setEditable(True)
        known = models_window_names(ctx)
        self.name.addItems(known)
        self.name.setCurrentText(self.p.get("window", "") or (known[0] if known else "Window 1"))
        self.wait = spin(0, 10000, self.p.get("wait", 150), " ms", 50)
        self.status = QLabel()
        self.status.setWordWrap(True)
        pick = QPushButton(tool_icon("pick", 18), " Choose window now…")
        pick.clicked.connect(self._choose)
        self.form.addRow("Window name", self.name)
        self.form.addRow("Then wait", self.wait)
        self.form.addRow("Chosen window", self.status)
        self.form.addRow("", pick)
        self.form.addRow("", hint("Brings that window to the front, like clicking its taskbar button. The name is "
                                  "yours to choose (e.g. Storm). Which real window it means is chosen when you press "
                                  "Play, so two copies of the same game are never mixed up. Image searches can be "
                                  "limited to the same window: Search region → Window."))
        self.name.currentTextChanged.connect(self._upd)
        self._upd()

    def _upd(self):
        self.status.setText(self.windows.describe(self.name.currentText().strip()))

    def _choose(self):
        n = self.name.currentText().strip()
        if n:
            WindowsDialog([n], self.ctx.get("settings", {}), self, "OK").exec()
            self._upd()

    def validate(self):
        return None if self.name.currentText().strip() else "Enter a window name, e.g. Storm"

    def params(self):
        self.p.update(window=self.name.currentText().strip(), wait=self.wait.value())
        return self.p


def models_window_names(ctx) -> list[str]:
    from models import window_names
    m = ctx.get("macro")
    return window_names(m.steps) if m is not None else []


class ReadArrowEditor(Editor):
    """READ ARROW: which way a coloured arrow in an area points (dance / rhythm games, direction prompts)."""
    def __init__(self, step, ctx, parent=None):
        super().__init__(step, ctx, parent, use_form=False)
        p = self.p
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        box = QGroupBox("Read")
        f = QFormLayout(box)
        f.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.var = QLineEdit(str(p.get("var", "arrow")).lstrip("$"))
        self.var.setValidator(QRegularExpressionValidator(QRegularExpression(r"\$?[A-Za-z_]\w*")))
        f.addRow("Into variable  $", self.var)
        self.color = QComboBox()
        for c in vision.ARROW_COLORS:
            self.color.addItem(c.capitalize(), c)
        self.color.setCurrentIndex(max(0, self.color.findData(p.get("color", "yellow"))))
        f.addRow("Arrow colour", self.color)
        self.strength = spin(1, 255, int(p.get("strength", 85)))
        self.strength.setToolTip("How strongly coloured the arrow must be. Lower it if faint arrows are missed; "
                                 "raise it if gold / beige things nearby count as an arrow. The preview shows the "
                                 "strength it sees right now.")
        f.addRow("Strength", self.strength)
        root.addWidget(box)
        root.addWidget(hint("$" + "arrow = left / right / up / down, or empty when no arrow is there ($found = 0).\n"
                            "Works at any size and brightness; arrows of other colours are ignored. Draw the area "
                            "around where the arrows appear - not over other things of that colour."))
        self.region = RegionBox(self, p, "Area to watch", on_drawn=lambda *_: self._read(),
                                tip="Around where the arrows pop up, a little bigger than one arrow.")
        root.addWidget(self.region)
        live = QGroupBox("Preview - what it sees right now")
        lv = QHBoxLayout(live)
        self.preview = QLabel()
        self.preview.setAlignment(Qt.AlignCenter)
        self.preview.setStyleSheet("background:#0d1015; border:1px solid #2c333f; border-radius:4px;")
        self.preview.setMinimumSize(140, 100)
        self.result = QLabel("Draw the area first.")
        self.result.setWordWrap(True)
        lv.addWidget(self.preview)
        lv.addWidget(self.result, 1)
        root.addWidget(live)
        root.addStretch(1)
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._read)
        self._timer.start(400)

    def hideEvent(self, e):
        self._timer.stop()
        super().hideEvent(e)

    def _read(self):
        p = self.params()
        if p.get("region_mode") == "region" and not all(p["region"][2:]):
            return
        try:
            img = vision.grab(vision.resolve_region(p))
            res = vision.read_arrow(p, screenshot=img)
        except Exception as e:  # noqa: BLE001
            self.result.setText(f"Error: {e}")
            return
        show = img.copy()
        if res.box:
            rx, ry = vision.resolve_region(p)[:2]
            x, y, w, h = res.box
            cv2.rectangle(show, (x - rx, y - ry), (x - rx + w, y - ry + h), (80, 220, 60) if res.found else
                          (60, 160, 255), 2)
        h, w = show.shape[:2]
        k = min(4.0, 220 / max(w, 1), 140 / max(h, 1))
        self.preview.setPixmap(QPixmap.fromImage(bgr_to_qimage(show)).scaled(
            max(1, int(w * k)), max(1, int(h * k)), Qt.KeepAspectRatio, Qt.SmoothTransformation))
        var = p.get("var", "arrow")
        if res.found:
            self.result.setText(f"${var} = {res.direction}\n{res.summary()}")
            self.result.setStyleSheet("color:#3ddc84; font-weight:600")
        else:
            self.result.setText(f"${var} = \"\" (no arrow)\n{res.note}")
            self.result.setStyleSheet("color:#ffb347; font-weight:600")

    def validate(self):
        if not self.var.text().strip().lstrip("$"):
            return "Give the variable a name."
        if self.region.r_reg.isChecked() and (self.region.rw.value() <= 0 or self.region.rh.value() <= 0):
            return "Draw the area to watch."

    def params(self):
        self.region.apply(self.p)
        self.p.update(var=self.var.text().strip().lstrip("$") or "arrow", color=self.color.currentData(),
                      strength=self.strength.value())
        return self.p


def macro_subs(ctx) -> list[str]:
    m = ctx.get("macro")
    return [str(s.params.get("name", "")) for s in (m.steps if m is not None else [])
            if s.type == T.SUB and s.params.get("name")]


class SubEditor(Editor):
    def __init__(self, step, ctx, parent=None):
        super().__init__(step, ctx, parent)
        self.name = QLineEdit(self.p.get("name", ""))
        self.name.setPlaceholderText("e.g. cast_card")
        self.form.addRow("Subroutine name", self.name)
        self.form.addRow("", hint("The steps until END SUB only run when a 'Call subroutine' step calls them; then "
                                  "the macro comes back to the step after the CALL. Labels and GOTO work inside it; "
                                  "a GOTO to a label outside leaves the subroutine. RETURN leaves it early.\n"
                                  "Values passed by the CALL are ordinary variables - use them in names as {$card} "
                                  "or Window \"{$win}\"."))

    def validate(self):
        t = self.name.text().strip()
        if not re.fullmatch(r"[A-Za-z_][\w\-]*", t):
            return "Subroutine names start with a letter and use letters, digits, _ and - (no spaces)."

    def params(self):
        self.p["name"] = self.name.text().strip()
        return self.p


class CallEditor(Editor):
    def __init__(self, step, ctx, parent=None):
        super().__init__(step, ctx, parent)
        self.name = QComboBox()
        self.name.setEditable(True)
        self.name.addItems(macro_subs(ctx))
        self.name.setCurrentText(self.p.get("name", "") or (self.name.itemText(0) if self.name.count() else ""))
        self.args = QLineEdit(call_args_text(self.p.get("args")))
        self.args.setPlaceholderText('optional, e.g.  $win = "Storm", $card = "tempest.png"')
        self.form.addRow("Subroutine", self.name)
        self.form.addRow("Set first", self.args)
        self.form.addRow("", hint("Sets those variables, runs the subroutine, then carries on with the next step. "
                                  "Values are expressions: \"text\" in quotes, numbers, or $other + 1."))

    def validate(self):
        if not self.name.currentText().strip():
            return "Choose the subroutine to call."
        try:
            parse_call_args(self.args.text())
        except ValueError as e:
            return str(e)

    def params(self):
        self.p["name"] = self.name.currentText().strip()
        self.p["args"] = parse_call_args(self.args.text())
        return self.p


class WaitStillEditor(Editor):
    def __init__(self, step, ctx, parent=None):
        super().__init__(step, ctx, parent, use_form=False)
        p = self.p
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        self.region = RegionBox(self, p, "Watch this area", tip="Draw around what moves (a card, a menu, an "
                                                                "animation). Smaller = more precise.")
        root.addWidget(self.region)
        box = QGroupBox("Until")
        f = QFormLayout(box)
        self.quiet = spin(50, 60000, int(p.get("quiet_ms", 300)), " ms", 50)
        self.timeout = dspin(0, 600, int(p.get("timeout", 5000) or 0) / 1000.0, 0.5, 1, " s")
        self.sens = dspin(0, 50, float(p.get("sensitivity", 2)), 0.5, 1, " %")
        self.sens.setToolTip("How much of the area may still flicker (sparkles, a blinking cursor) and count as "
                             "still")
        f.addRow("Nothing changes for", self.quiet)
        f.addRow("Give up after", self.timeout)
        f.addRow("Ignore flicker up to", self.sens)
        f.addRow("", hint("Waits only as long as needed - faster and more reliable than a fixed WAIT. $found = 1 "
                          "when it went still, 0 if it was still moving when it gave up."))
        root.addWidget(box)
        root.addStretch(1)

    def validate(self):
        if self.region.r_reg.isChecked() and (self.region.rw.value() <= 0 or self.region.rh.value() <= 0):
            return "Draw the area to watch."

    def params(self):
        self.region.apply(self.p)
        self.p.update(quiet_ms=self.quiet.value(), timeout=int(round(self.timeout.value() * 1000)),
                      sensitivity=round(self.sens.value(), 1))
        return self.p


class MakeSubDialog(QDialog):
    """Turn the steps under a label (or a selection) into a subroutine."""

    def __init__(self, steps, row: int, last: int | None = None, parent=None):
        super().__init__(parent)
        from models import analyze
        self.steps, self.row, self.sel_last = steps, row, last
        self.st = analyze(steps)
        self.label_mode = last is None and steps[row].type == T.LABEL
        self.label = str(steps[row].params.get("name", "")) if self.label_mode else ""
        self.setWindowTitle("Turn into a subroutine")
        self.setMinimumWidth(560)
        v = QVBoxLayout(self)
        f = QFormLayout()
        taken = {str(s.params.get("name", "")) for s in steps if s.type == T.SUB}
        base = re.sub(r"[^\w\-]", "_", self.label) or "sub"
        name, k = base, 2
        while name in taken:
            name, k = f"{base}_{k}", k + 1
        self.name = QLineEdit(name)
        f.addRow("Subroutine name", self.name)
        v.addLayout(f)
        self.r_next = QRadioButton()
        self.r_end = QRadioButton()
        self.r_line = QRadioButton("Up to line")
        self.line = spin(row + 1, len(steps), row + 1)
        if self.label_mode:
            box = QGroupBox(f"Which steps (from LABEL : {self.label}, line {row + 1})")
            g = QGridLayout(box)
            nxt = self._next_stop()
            self.next_end = nxt - 1
            self.r_next.setText(f"Up to the next label (line {nxt + 1})" if nxt < len(steps) else
                                "Up to the next label (there is none - the rest of the macro)")
            self.end_end = self._end_stop() - 1
            self.r_end.setText(f"Up to the end of the macro (line {self.end_end + 1})")
            self.line.setValue(self.next_end + 1)
            self.r_next.setChecked(True)
            g.addWidget(self.r_next, 0, 0, 1, 2)
            g.addWidget(self.r_end, 1, 0, 1, 2)
            g.addWidget(self.r_line, 2, 0)
            g.addWidget(self.line, 2, 1)
            for r in (self.r_next, self.r_end, self.r_line):
                r.toggled.connect(self._upd)
            self.line.valueChanged.connect(lambda _: (self.r_line.setChecked(True), self._upd()))
            v.addWidget(box)
        gotos = self._gotos_outside(row, self.next_end if self.label_mode else last)
        self.keep_call = QCheckBox("Put a CALL where the steps were, so the macro still runs them there")
        self.keep_call.setChecked(True)
        self.fix_gotos = QCheckBox()
        self.fix_gotos.setChecked(True)
        self.fix_gotos.setToolTip("A CALL runs the subroutine and then comes back to the step after it. A GOTO "
                                  "inside the subroutine to a label outside it still jumps there (leaving it).")
        self.fix_gotos.setVisible(self.label_mode)
        self.to_end = QCheckBox("Move the subroutine to the end of the macro")
        for w in (self.keep_call, self.fix_gotos, self.to_end):
            v.addWidget(w)
            w.toggled.connect(self._upd)
        self.info = QLabel()
        self.info.setWordWrap(True)
        v.addWidget(self.info)
        v.addWidget(hint("Subroutines are like labels, but tidier: they only run when called and then come back. "
                         "Labels and GOTO keep working inside them. Undo reverts this."))
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.ok = bb.button(QDialogButtonBox.Ok)
        self.ok.setText("Make subroutine")
        bb.accepted.connect(self._accept)
        bb.rejected.connect(self.reject)
        v.addWidget(bb)
        self._upd()

    def _top_level(self, i):
        return self.st.owner[i] is None

    def _next_stop(self) -> int:
        d = self.st.depth[self.row]
        for i in range(self.row + 1, len(self.steps)):
            t = self.steps[i].type
            if t in (T.LABEL, T.SUB) or t in WHEN_TYPES:
                if self.st.depth[i] <= d:
                    return i
            if self.st.depth[i] < d:
                return i
        return len(self.steps)

    def _end_stop(self) -> int:
        """The end of the macro, before any subroutines / triggers that sit at the bottom."""
        end = len(self.steps)
        for i in range(self.row + 1, len(self.steps)):
            if self.steps[i].type == T.SUB or self.steps[i].type in WHEN_TYPES:
                return i
        return end

    def _range(self):
        if not self.label_mode:
            return self.row, self.sel_last
        if self.r_end.isChecked():
            return self.row, self.end_end
        if self.r_line.isChecked():
            return self.row, self.line.value() - 1
        return self.row, self.next_end

    def _gotos_outside(self, a, b):
        if not self.label:
            return [], []
        g, f = [], []
        for i, s in enumerate(self.steps):
            if a <= i <= b:
                continue
            if s.type == T.GOTO and str(s.params.get("name", "")).strip() == self.label:
                g.append(i)
            if s.type in (T.FIND_IMAGE, T.FIND_TEXT) and s.params.get("on_fail") == "goto" \
                    and str(s.params.get("fail_label", "")).strip() == self.label:
                f.append(i)
        return g, f

    def _problem(self):
        from models import block_problems
        a, b = self._range()
        if b < a:
            return "There are no steps to turn into a subroutine."
        if not self._top_level(a):
            return "These steps are inside a subroutine or trigger already."
        if any(self.steps[i].type == T.SUB or self.steps[i].type in WHEN_TYPES for i in range(a, b + 1)):
            return "The steps contain a subroutine or trigger - subroutines can't be nested."
        p = block_problems(self.steps[a:b + 1])
        if p:
            return f"The steps cut through an IF / REPEAT block ({p}). Choose a range that holds whole blocks."
        if self.st.depth[a] > 0 and not self.to_end.isChecked():
            return ("These steps are inside an IF / REPEAT. Tick 'Move the subroutine to the end of the macro' "
                    "(the CALL stays where they were).")
        if not re.fullmatch(r"[A-Za-z_][\w\-]*", self.name.text().strip()):
            return "Subroutine names start with a letter and use letters, digits, _ and - (no spaces)."
        if self.name.text().strip() in {str(s.params.get("name", "")) for s in self.steps if s.type == T.SUB}:
            return "There is already a subroutine with that name."
        return None

    def _upd(self, *_):
        a, b = self._range()
        g, f = self._gotos_outside(a, b)
        self.fix_gotos.setText(f"Change the {len(g)} GOTO : {self.label} elsewhere into CALL {self.name.text().strip()}"
                               if g else f"(no GOTO : {self.label} elsewhere)")
        self.fix_gotos.setEnabled(bool(g))
        prob = self._problem()
        lines = [f"Lines {a + 1}–{b + 1} ({b - a + 1} step{'s' if b != a else ''}) become the subroutine."]
        if f:
            lines.append(f"Note: {len(f)} search step(s) use 'If not found → Goto {self.label}' - that can't "
                         "be a CALL, so change them afterwards.")
        if g and not self.fix_gotos.isChecked():
            lines.append(f"The {len(g)} GOTO : {self.label} outside will show an error until you change them.")
        if prob:
            lines.append(f"<span style='color:#ff5c5c'>{prob}</span>")
        self.info.setText("<br>".join(lines))
        self.ok.setEnabled(prob is None)

    def _accept(self):
        if self._problem() is None:
            self.accept()

    def result(self):
        """(new steps, index of the SUB line)"""
        a, b = self._range()
        name = self.name.text().strip()
        block = [s.clone() for s in self.steps[a:b + 1]]
        before = [s.clone() for s in self.steps[:a]]
        after = [s.clone() for s in self.steps[b + 1:]]
        changed = 0
        if self.label_mode and self.fix_gotos.isChecked():
            for lst in (before, after):
                for k, s in enumerate(lst):
                    if s.type == T.GOTO and str(s.params.get("name", "")).strip() == self.label:
                        lst[k] = Step(T.CALL, {"name": name, "args": []}, s.enabled, s.comment)
                        changed += 1
        call = [Step(T.CALL, {"name": name, "args": []})] if self.keep_call.isChecked() else []
        sub = [Step(T.SUB, {"name": name})] + block + [Step(T.END_SUB, {})]
        if self.to_end.isChecked():
            new = before + call + after + sub
            at = len(before) + len(call) + len(after)
        else:
            new = before + call + sub + after
            at = len(before) + len(call)
        self.summary = (f"ƒ Subroutine {name}: lines {a + 1}–{b + 1}"
                        + (", CALL left in their place" if call else "")
                        + (f", {changed} GOTO turned into CALL" if changed else "")
                        + (", moved to the end" if self.to_end.isChecked() else ""))
        return new, at


class EmptyEditor(Editor):
    def __init__(self, step, ctx, parent=None):
        super().__init__(step, ctx, parent)
        self.form.addRow(hint("This step has no settings."))


EDITORS = {
    T.MOUSE: MouseEditor, T.CLICK_MATCH: ClickMatchEditor, T.KEY: KeyEditor, T.TYPE: TypeEditor,
    T.WAIT: WaitEditor, T.RANDOM_WAIT: RandomWaitEditor, T.LABEL: LabelEditor, T.GOTO: LabelEditor,
    T.SET_VAR: SetVarEditor, T.IF_VAR: IfVarEditor, T.IF_PIXEL: IfPixelEditor, T.IF_IMAGE: ImageEditor,
    T.FIND_IMAGE: ImageEditor, T.IF_TEXT: TextEditor, T.FIND_TEXT: TextEditor, T.REPEAT: RepeatEditor, T.LOG: LogEditor,
    T.COMMENT: CommentEditor, T.FOCUS_WINDOW: FocusWindowEditor, T.READ_TEXT: ReadTextEditor,
    T.SUB: SubEditor, T.CALL: CallEditor, T.WHEN_IMAGE: ImageEditor, T.WHEN_TEXT: TextEditor,
    T.WAIT_STILL: WaitStillEditor, T.READ_ARROW: ReadArrowEditor,
}


class StepDialog(QDialog):
    def __init__(self, step: Step, ctx: dict, parent=None, title_prefix="Edit"):
        super().__init__(parent)
        self.step = step
        info = STEP_INFO.get(step.type, {})
        self.setWindowTitle(f"{title_prefix} step – {info.get('name', step.type)}")
        self.setWindowIcon(step_icon(step.type))
        v = QVBoxLayout(self)
        head = QHBoxLayout()
        ic = QLabel()
        ic.setPixmap(step_icon(step.type).pixmap(30, 30))
        head.addWidget(ic)
        t = QLabel(info.get("name", step.type))
        t.setStyleSheet("font-size: 14pt; font-weight: 600;")
        head.addWidget(t)
        head.addStretch(1)
        v.addLayout(head)
        line = QFrame()
        line.setFrameShape(QFrame.HLine)
        line.setStyleSheet("color:#2c333f")
        v.addWidget(line)
        self.editor = EDITORS.get(step.type, EmptyEditor)(step, ctx, self)
        v.addWidget(self.editor, 1)
        extra = QFormLayout()
        self.comment = QLineEdit(step.comment)
        self.comment.setPlaceholderText("optional note shown in the Comment column")
        self.enabled = QCheckBox("Step enabled")
        self.enabled.setChecked(step.enabled)
        if step.type != T.COMMENT:
            extra.addRow("Comment", self.comment)
        extra.addRow("", self.enabled)
        v.addLayout(extra)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.button(QDialogButtonBox.Ok).setObjectName("Primary")
        bb.accepted.connect(self._ok)
        bb.rejected.connect(self.reject)
        v.addWidget(bb)
        self.setMinimumWidth(720 if step.type in IMAGE_TYPES else
                             680 if step.type in (T.IF_TEXT, T.FIND_TEXT, T.WHEN_TEXT, T.READ_TEXT, T.READ_ARROW,
                                                  T.WAIT_STILL) else 520)

    def _ok(self):
        err = self.editor.validate()
        if err:
            QMessageBox.warning(self, "Check step", err)
            return
        self.accept()

    def result_step(self) -> Step:
        s = Step(self.step.type, self.editor.params(), self.enabled.isChecked(),
                 self.comment.text().strip() if self.step.type != T.COMMENT else "")
        return s


# --------------------------------------------------------------------------- #
#  Settings dialog
# --------------------------------------------------------------------------- #
class SettingsDialog(QDialog):
    def __init__(self, settings, parent=None, tab: str | None = None):
        super().__init__(parent)
        self.settings = settings
        self.setWindowTitle("Settings")
        self.setMinimumWidth(560)
        d = settings.data
        v = QVBoxLayout(self)
        tabs = QTabWidget()
        self.tabs = tabs
        v.addWidget(tabs)

        # hotkeys
        hk = QWidget()
        hf = QFormLayout(hk)
        self.hk_edits = {}
        for action, label in HOTKEY_LABELS.items():
            e = KeyCaptureEdit(d["hotkeys"].get(action, ""))
            self.hk_edits[action] = e
            hf.addRow(label, key_capture_row(e))
        hf.addRow(hint("Global hotkeys work while other programs/games are focused. Combos such as "
                       "ctrl+shift+f12 are allowed. Leave empty to disable."))
        tabs.addTab(hk, "Hotkeys")

        # playback
        pb = QWidget()
        pf = QFormLayout(pb)
        self.backend = QComboBox()
        self.backend.addItem("DirectInput scan codes (pydirectinput) – best for games", "directinput")
        self.backend.addItem("Virtual keys (pynput) – normal apps", "pynput")
        self.backend.setCurrentIndex(max(0, self.backend.findData(d.get("key_backend", "directinput"))))
        self.click_delay = spin(0, 1000, d.get("click_delay_ms", 15), " ms")
        self.game_clicks = QCheckBox("Game-friendly clicks (real mouse movement + a 1-pixel nudge before each click)")
        self.game_clicks.setChecked(bool(d.get("game_clicks", True)))
        self.game_clicks.setToolTip("Many games ignore a click right after the pointer jumps onto a button, or a click "
                                    "that is shorter than one frame. With this on, the pointer is moved like a real "
                                    "mouse, wiggled by a pixel just before the click, and the button is held for the "
                                    "hold time below.")
        self.click_hold = spin(10, 500, d.get("click_hold_ms", 60), " ms")
        self.click_hold.setToolTip("How long each click holds the mouse button down (a real click is about 80-120 ms)."
                                   " Raise it if a game still misses clicks.")
        self.game_clicks.toggled.connect(self.click_hold.setEnabled)
        self.click_hold.setEnabled(self.game_clicks.isChecked())
        self.scan_iv = spin(10, 5000, d.get("search_interval_ms", 100), " ms")
        self.fast = QCheckBox("Fast coarse-to-fine image search")
        self.fast.setChecked(bool(d.get("fast_search", True)))
        self.highlight = QCheckBox("Flash a box around images found during playback")
        self.highlight.setChecked(bool(d.get("highlight_matches", True)))
        self.min_play = QCheckBox("Minimize window while playing")
        self.min_play.setChecked(bool(d.get("minimize_on_play", False)))
        self.park = QCheckBox("Move the mouse off the search area while taking the screenshot")
        self.park.setToolTip("For games that draw their own mouse pointer or highlight/enlarge what the pointer "
                             "is over. Windows screenshots never include the normal pointer, so most people "
                             "don't need this. The pointer goes straight back afterwards.")
        self.park.setChecked(bool(d.get("park_mouse", False)))
        self.upd = QCheckBox("Check for updates when Macro Studio starts (once a day)")
        self.upd.setChecked(bool(d.get("check_updates", True)))
        sb = QGroupBox("Stop playback when I…")
        sg = QGridLayout(sb)
        self.stop_move = QCheckBox("move the mouse")
        self.stop_move.setChecked(bool(d.get("stop_on_move", False)))
        self.stop_click = QCheckBox("click a mouse button (or turn the wheel)")
        self.stop_click.setChecked(bool(d.get("stop_on_click", False)))
        self.stop_key = QCheckBox("press a key")
        self.stop_key.setChecked(bool(d.get("stop_on_key", False)))
        self.stop_px = spin(5, 2000, int(d.get("stop_move_px", 40)), " px", 5)
        self.stop_px.setToolTip("How far you must move the mouse - so a bumped desk doesn't stop it")
        self.stop_grace = dspin(0, 10, int(d.get("stop_grace_ms", 1000)) / 1000.0, 0.5, 1, " s")
        self.stop_grace.setToolTip("Nothing you do in this moment after Play / Resume counts (you just clicked "
                                   "Play or pressed the hotkey)")
        sg.addWidget(self.stop_move, 0, 0)
        sg.addWidget(QLabel("by more than"), 0, 1)
        sg.addWidget(self.stop_px, 0, 2)
        sg.addWidget(self.stop_click, 1, 0, 1, 3)
        sg.addWidget(self.stop_key, 2, 0, 1, 3)
        sg.addWidget(QLabel("Start watching after Play"), 3, 0)
        sg.addWidget(self.stop_grace, 3, 1, 1, 2)
        sg.addWidget(hint("Only your own mouse / keyboard counts – what the macro does never stops it. The "
                          "Macro Studio hotkeys (pause, stop…) and clicks on Macro Studio's own window don't count. "
                          "Not used while paused or stepping."), 4, 0, 1, 3)
        pf.addRow("Keyboard / mouse backend", self.backend)
        pf.addRow("Delay between move and click", self.click_delay)
        pf.addRow("", self.game_clicks)
        pf.addRow("Click hold time", self.click_hold)
        pf.addRow("Re-scan interval (Search with wait)", self.scan_iv)
        pf.addRow("", self.fast)
        pf.addRow("", self.highlight)
        pf.addRow("", self.min_play)
        pf.addRow("", self.park)
        pf.addRow("", self.upd)
        pf.addRow(sb)
        tabs.addTab(pb, "Playback")

        # recording
        rc = QWidget()
        rf = QFormLayout(rc)
        self.rec_clicks = QCheckBox("Record mouse clicks and drags")
        self.rec_clicks.setChecked(bool(d.get("record_clicks", True)))
        self.rec_moves = QCheckBox("Record mouse movements")
        self.rec_moves.setChecked(bool(d.get("record_mouse_moves")))
        self.rec_scroll = QCheckBox("Record the mouse wheel")
        self.rec_scroll.setChecked(bool(d.get("record_scroll", True)))
        self.rec_keys = QCheckBox("Record the keyboard")
        self.rec_keys.setChecked(bool(d.get("record_keys", True)))
        self.move_ms = spin(10, 2000, d.get("move_sample_ms", 60), " ms")
        self.rec_waits = QCheckBox("Insert Wait steps for pauses")
        self.rec_waits.setChecked(bool(d.get("record_waits", True)))
        self.min_wait = spin(0, 10000, d.get("min_wait_ms", 30), " ms")
        self.min_rec = QCheckBox("Minimize window while recording")
        self.min_rec.setChecked(bool(d.get("minimize_on_record", True)))
        rf.addRow("", self.rec_clicks)
        rf.addRow("", self.rec_moves)
        rf.addRow("Movement sample interval", self.move_ms)
        rf.addRow("", self.rec_scroll)
        rf.addRow("", self.rec_keys)
        rf.addRow("", self.rec_waits)
        rf.addRow("Ignore pauses shorter than", self.min_wait)
        rf.addRow("", self.min_rec)
        tabs.addTab(rc, "Recording")

        # OCR
        oc = QWidget()
        of = QFormLayout(oc)
        self.ocr = QComboBox()
        for k, t in [("auto", "Auto (Tesseract, then easyocr)"), ("tesseract", "Tesseract"), ("easyocr", "easyocr")]:
            self.ocr.addItem(t, k)
        self.ocr.setCurrentIndex(max(0, self.ocr.findData(d.get("ocr_engine", "auto"))))
        self.tess = QLineEdit(d.get("tesseract_cmd", ""))
        self.tess.setPlaceholderText(r"C:\Program Files\Tesseract-OCR\tesseract.exe (auto-detected)")
        br = QPushButton("Browse…")
        br.clicked.connect(self._browse)
        tr = QHBoxLayout()
        tr.addWidget(self.tess, 1)
        tr.addWidget(br)
        of.addRow("OCR engine", self.ocr)
        of.addRow("tesseract.exe", tr)
        self.ocr_status = QLabel()
        self.ocr_status.setWordWrap(True)
        self.ocr_status.setTextInteractionFlags(Qt.TextSelectableByMouse)
        of.addRow("Status", self.ocr_status)
        inst = QPushButton("Install / repair OCR")
        inst.setToolTip("Installs Tesseract OCR (used by 'Search for text' and 'If text' steps).\n"
                        "Opens a setup window; Windows may ask for permission.")
        inst.clicked.connect(self._install_ocr)
        again = QPushButton("Check again")
        again.clicked.connect(self._ocr_refresh)
        ir = QHBoxLayout()
        ir.addWidget(inst)
        ir.addWidget(again)
        ir.addStretch(1)
        of.addRow("", ir)
        tabs.addTab(oc, "OCR")
        self._ocr_refresh()

        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel | QDialogButtonBox.RestoreDefaults)
        bb.accepted.connect(self._save)
        bb.rejected.connect(self.reject)
        bb.button(QDialogButtonBox.RestoreDefaults).clicked.connect(self._defaults)
        v.addWidget(bb)
        for i in range(tabs.count()):
            if tab and tabs.tabText(i) == tab:
                tabs.setCurrentIndex(i)

    def _browse(self):
        p, _ = QFileDialog.getOpenFileName(self, "Locate tesseract", "", "Programs (*.exe);;All files (*)")
        if p:
            self.tess.setText(p)
            self._ocr_refresh()

    def _ocr_refresh(self):
        ok, msg = vision.tesseract_status(self.tess.text().strip())
        color = "#5fd38d" if ok else "#f0a35e"
        self.ocr_status.setText(f"<span style='color:{color}'>{'Ready' if ok else 'Not ready'}</span> - {msg}")

    def _install_ocr(self):
        import updater
        try:
            updater.start_ocr_install()
        except updater.UpdateError as e:
            if str(e) != "unmanaged":
                QMessageBox.warning(self, "Install OCR", str(e))
                return
            QMessageBox.information(
                self, "Install OCR",
                "This copy of Macro Studio wasn't set up by the installer, so install OCR by hand:\n\n"
                "1. In a terminal:  pip install pytesseract\n"
                "2. Install Tesseract:  winget install -e --id UB-Mannheim.TesseractOCR\n"
                "   (or the installer from github.com/UB-Mannheim/tesseract/releases)\n\n"
                "Then press 'Check again'.")
            return
        QMessageBox.information(
            self, "Install OCR",
            "A setup window opened. Click Yes if Windows asks for permission.\n\n"
            "When it says it's done, press 'Check again'.")

    def _defaults(self):
        from settings import DEFAULTS
        for a, e in self.hk_edits.items():
            e.setText(DEFAULTS["hotkeys"][a])

    def _save(self):
        from hotkeys import parse_combo
        seen = {}
        for a, e in self.hk_edits.items():
            t = e.text().strip().lower()
            if t and not parse_combo(t):
                QMessageBox.warning(self, "Hotkeys", f"'{t}' is not a valid hotkey.")
                return
            if t and t in seen:
                QMessageBox.warning(self, "Hotkeys", f"'{t}' is used for both {seen[t]} and {HOTKEY_LABELS[a]}.")
                return
            seen[t] = HOTKEY_LABELS[a]
        d = self.settings.data
        d["hotkeys"] = {a: e.text().strip().lower() for a, e in self.hk_edits.items()}
        d.update(key_backend=self.backend.currentData(), click_delay_ms=self.click_delay.value(),
                 game_clicks=self.game_clicks.isChecked(), click_hold_ms=self.click_hold.value(),
                 search_interval_ms=self.scan_iv.value(), fast_search=self.fast.isChecked(),
                 highlight_matches=self.highlight.isChecked(), minimize_on_play=self.min_play.isChecked(),
                 park_mouse=self.park.isChecked(), check_updates=self.upd.isChecked(),
                 stop_on_move=self.stop_move.isChecked(), stop_on_click=self.stop_click.isChecked(),
                 stop_on_key=self.stop_key.isChecked(), stop_move_px=self.stop_px.value(),
                 stop_grace_ms=int(round(self.stop_grace.value() * 1000)),
                 record_mouse_moves=self.rec_moves.isChecked(), move_sample_ms=self.move_ms.value(),
                 record_clicks=self.rec_clicks.isChecked(), record_scroll=self.rec_scroll.isChecked(),
                 record_keys=self.rec_keys.isChecked(),
                 record_waits=self.rec_waits.isChecked(), min_wait_ms=self.min_wait.value(),
                 minimize_on_record=self.min_rec.isChecked(), ocr_engine=self.ocr.currentData(),
                 tesseract_cmd=self.tess.text().strip())
        self.settings.save()
        self.accept()


class CountdownDialog(QDialog):
    """'Shutting down in 30 s' after playback ends - Cancel keeps the computer as it is."""

    def __init__(self, doing: str, seconds: int, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Playback finished")
        self.setWindowFlag(Qt.WindowStaysOnTopHint, True)
        self.doing, self.left = doing, int(seconds)
        v = QVBoxLayout(self)
        self.msg = QLabel()
        f = self.msg.font()
        f.setPointSize(f.pointSize() + 3)
        f.setBold(True)
        self.msg.setFont(f)
        v.addWidget(self.msg)
        hint = QLabel("The macro has finished. Press Cancel to stay as you are.")
        hint.setObjectName("Hint")
        v.addWidget(hint)
        h = QHBoxLayout()
        h.addStretch(1)
        self.b_now = QPushButton("Do it now")
        self.b_now.clicked.connect(self.accept)
        self.b_cancel = QPushButton("Cancel")
        self.b_cancel.clicked.connect(self.reject)
        self.b_cancel.setDefault(True)
        h.addWidget(self.b_now)
        h.addWidget(self.b_cancel)
        v.addLayout(h)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._tick)
        self.timer.start(1000)
        self._show()

    def _show(self):
        self.msg.setText(f"{self.doing} in {self.left} s")

    def _tick(self):
        self.left -= 1
        if self.left <= 0:
            self.timer.stop()
            self.accept()
        else:
            self._show()


class RemoteDialog(QDialog):
    """Playback > Remote control (phone): turn the phone page on, show its link and a QR code to scan."""
    def __init__(self, main, parent=None):
        super().__init__(parent)
        self.main = main
        self.setWindowTitle("Remote control (phone)")
        self.setMinimumWidth(560)
        v = QVBoxLayout(self)
        v.addWidget(hint("Watch the macro (running line, log, variables) and Play / Pause / Stop / play from a "
                         "line from your phone's web browser - nothing to install. The phone must be on the same "
                         "Wi-Fi / network as this PC."))
        row = QHBoxLayout()
        self.on = QCheckBox("Let my phone control Macro Studio")
        self.on.setChecked(bool(main.settings.get("remote_enabled")) and main.remote.running)
        row.addWidget(self.on, 1)
        row.addWidget(QLabel("Port"))
        self.port = spin(1024, 65535, int(main.settings.get("remote_port", 8765) or 8765))
        self.port.setMinimumWidth(90)
        row.addWidget(self.port)
        v.addLayout(row)
        self.status = QLabel()
        self.status.setWordWrap(True)
        v.addWidget(self.status)
        box = QHBoxLayout()
        self.qr = QLabel()
        self.qr.setAlignment(Qt.AlignCenter)
        self.qr.setFixedSize(210, 210)
        self.qr.setStyleSheet("background:#ffffff; border-radius:6px;")
        box.addWidget(self.qr)
        right = QVBoxLayout()
        self.link = QLabel()
        self.link.setWordWrap(True)
        self.link.setTextInteractionFlags(Qt.TextSelectableByMouse)
        right.addWidget(self.link)
        btns = QHBoxLayout()
        self.copy = QPushButton("Copy link")
        self.copy.clicked.connect(self._copy)
        self.newkey = QPushButton("New key")
        self.newkey.setToolTip("Makes a new secret for the link. Links you opened before stop working.")
        self.newkey.clicked.connect(self._new_key)
        btns.addWidget(self.copy)
        btns.addWidget(self.newkey)
        btns.addStretch(1)
        right.addLayout(btns)
        right.addStretch(1)
        box.addLayout(right, 1)
        self.panel = QWidget()
        self.panel.setLayout(box)
        v.addWidget(self.panel)
        v.addWidget(hint("On the phone: scan the code (or open the link), then use the browser's "
                         "\"Add to Home screen\" so it opens like an app.\n"
                         "The first time, Windows may ask whether Python can use the network - allow it on "
                         "Private networks.\n"
                         "The link contains a secret key: anyone with it on your network can control the macro. "
                         "Press New key to lock out old links.\n"
                         "Away from home? Install Tailscale (free) on the PC and the phone, then open the link "
                         "with the PC's Tailscale address instead."))
        close = QDialogButtonBox(QDialogButtonBox.Close)
        close.rejected.connect(self.reject)
        v.addWidget(close)
        self.on.toggled.connect(self._apply)
        self.port.editingFinished.connect(lambda: self._apply(self.on.isChecked()) if self.on.isChecked() else None)
        self._refresh()

    def _apply(self, on):
        self.main.set_remote(bool(on), self.port.value())
        if on and not self.main.remote.running:
            self.on.blockSignals(True)
            self.on.setChecked(False)
            self.on.blockSignals(False)
        self._refresh()

    def _new_key(self):
        self.main.remote_new_key()
        self._refresh()

    def _copy(self):
        urls = self.main.remote.urls() if self.main.remote.running else []
        if urls:
            QApplication.clipboard().setText(urls[0])
            self.copy.setText("Copied ✓")
            QTimer.singleShot(1500, lambda: self.copy.setText("Copy link"))

    def _refresh(self):
        r = self.main.remote
        running = r.running
        self.panel.setVisible(running)
        if not running:
            err = r.error if self.on.isChecked() or r.error else ""
            self.status.setText(f'<span style="color:#ff5c5c">Couldn\'t start: {err}</span>' if err else
                                "Off. Tick the box to start the phone page.")
            self.adjustSize()
            return
        urls = r.urls()
        self.status.setText(f'<span style="color:#3ddc84">● On</span> - listening on port {r.port}')
        extra = "".join(f"<br><span style='color:#8a93a3'>or {u}</span>" for u in urls[1:])
        self.link.setText(f"<b>{urls[0]}</b>{extra}")
        self.qr.setPixmap(self._qr_pixmap(urls[0]))
        self.adjustSize()

    @staticmethod
    def _qr_pixmap(text) -> QPixmap:
        pm = QPixmap()
        try:
            import io
            import segno
            buf = io.BytesIO()
            segno.make(text, error="m").save(buf, kind="png", scale=6, border=2)
            pm.loadFromData(buf.getvalue(), "PNG")
            return pm.scaled(200, 200, Qt.KeepAspectRatio, Qt.FastTransformation)
        except Exception:  # noqa: BLE001 - no QR library: the link is shown next to it anyway
            return pm
