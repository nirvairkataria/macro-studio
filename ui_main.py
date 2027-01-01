"""
ui_main.py - main window: ribbon toolbar, synchronized List View / Code View,
execution log + variable inspector, record / play / step / stop wiring.
"""
from __future__ import annotations

import html
import json
import os
import time

from PySide6.QtCore import (QAbstractTableModel, QByteArray, QMimeData, QModelIndex, QRect, QSize, Qt, QThread,
                            QTimer, Signal)
from PySide6.QtGui import (QAction, QActionGroup, QColor, QFont, QFontDatabase, QGuiApplication, QKeySequence, QPainter, QPen,
                           QPixmap, QShortcut, QSyntaxHighlighter, QTextCharFormat, QTextCursor, QTextDocument,
                           QTextFormat)
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QCheckBox, QDialog, QDockWidget, QDoubleSpinBox, QFileDialog,
                               QFrame, QHBoxLayout, QLineEdit, QHeaderView, QLabel, QMainWindow, QMenu, QMessageBox, QPlainTextEdit,
                               QPushButton, QSizePolicy, QSpinBox, QSplitter, QStyle, QStyledItemDelegate, QStyleOptionViewItem,
                               QTableView, QTableWidget, QTableWidgetItem, QTabWidget, QTextEdit, QToolButton,
                               QVBoxLayout, QWidget)

import power
import trainer
import updater
import vision
from dsl import DSL_HELP, describe, parse_script, step_to_line, to_script
from engine import PlaybackEngine
from hotkeys import HotkeyManager, parse_combo
from models import (APP_NAME, APP_VERSION, CLOSER_OF, IF_TYPES, IMAGE_TYPES, NO_DIALOG_TYPES, OPENERS, STEP_INFO, Macro, Step,
                    T, analyze, mask_name_for, steps_from_json, steps_to_json)
from recorder import Recorder
from settings import HOTKEY_LABELS, Settings
from snipper import ScreenMapper, exclude_from_capture, flash_match
from theme import ACCENT, BORDER, GREEN, MUTED, RED, YELLOW, step_icon, tool_icon
import snapshots
from ui_train import TrainingBadge
from ui_dialogs import AutoFindDialog, CountdownDialog, RemoteDialog, SettingsDialog, StepDialog, WindowsDialog
from remote import DEFAULT_PORT, RemoteHub, new_key

MIME = "application/x-macrostudio-rows"
CLIP_MIME = "application/x-macrostudio-steps"

EXAMPLE_SCRIPT = """\
# Example: farm loop with image detection, variables and control flow
SET $fights = 0
LABEL : roam_loop
REPEAT INFINITE
    IF IMAGE FOUND "enemy.png" [Mask: Diamond, Scale: 0.50-1.50, Tol: 20%, Region: Desktop]
        CLICK MATCH LEFT [Random: 3]
        WAIT RANDOM 400 900
        SET $fights = $fights + 1
        LOG "Fight number {$fights}"
        GOTO : combat_loop
    ELSE
        KEY PRESS "w" [Hold: 800]
        WAIT 300
    ENDIF
    IF $fights >= 10
        LOG "Done - 10 fights"
        STOP
    ENDIF
END REPEAT
LABEL : combat_loop
FIND IMAGE "pass_button.png" [Mask: Rectangle, Tol: 15%, Then: Click Left, Timeout: 15000, OnFail: Goto roam_loop]
WAIT 1500
GOTO : roam_loop
"""

# Insert-menu layout (ribbon groups) : (label, type, extra params)
MENU_MOUSE = [("Mouse click", T.MOUSE, {"action": "click"}), ("Double click", T.MOUSE, {"action": "double"}),
              ("Mouse move", T.MOUSE, {"action": "move", "x": 0, "y": 0}),
              ("Button down", T.MOUSE, {"action": "down"}), ("Button up", T.MOUSE, {"action": "up"}),
              ("Scroll wheel", T.MOUSE, {"action": "scroll"}), None,
              ("Click found image", T.CLICK_MATCH, {})]
MENU_KEY = [("Key press", T.KEY, {"action": "press"}), ("Key down", T.KEY, {"action": "down"}),
            ("Key up", T.KEY, {"action": "up"}), None, ("Type text", T.TYPE, {})]
MENU_WAIT = [("Wait", T.WAIT, {}), ("Random wait", T.RANDOM_WAIT, {}), None,
             ("Wait until the screen is still", T.WAIT_STILL, {})]
MENU_IMAGE = [("Search for image (find + click)", T.FIND_IMAGE, {}), ("If image found", T.IF_IMAGE, {}),
              ("If image NOT found", T.IF_IMAGE, {"negate": True}), None,
              ("If pixel color", T.IF_PIXEL, {}), None,
              ("Search for text (find + click, OCR)", T.FIND_TEXT, {}), ("If text found (OCR)", T.IF_TEXT, {}),
              ("If text NOT found (OCR)", T.IF_TEXT, {"negate": True}), None,
              ("Read number into a variable (OCR)", T.READ_TEXT, {}),
              ("Read text into a variable (OCR)", T.READ_TEXT, {"numbers": False}),
              ("Read arrow direction into a variable", T.READ_ARROW, {})]
MENU_LOGIC = [("If variable", T.IF_VAR, {}), ("Else", T.ELSE, {}), ("End if", T.ENDIF, {}), None,
              ("Repeat", T.REPEAT, {}), ("End repeat", T.END_REPEAT, {}), ("Break loop", T.BREAK, {}), None,
              ("Label", T.LABEL, {}), ("Goto label", T.GOTO, {}), ("Set variable", T.SET_VAR, {}), None,
              ("Subroutine (SUB … END SUB)", T.SUB, {}), ("Call subroutine", T.CALL, {}),
              ("Return from subroutine", T.RETURN, {}), None,
              ("Trigger: whenever an image appears", T.WHEN_IMAGE, {}),
              ("Trigger: whenever text appears (OCR)", T.WHEN_TEXT, {})]
MENU_MISC = [("Focus window", T.FOCUS_WINDOW, {}), None,
             ("Comment", T.COMMENT, {}), ("Log message", T.LOG, {}), ("Stop macro", T.STOP, {})]
ALL_MENUS = [("Mouse", "mouse", MENU_MOUSE), ("Text/Key", "key", MENU_KEY), ("Wait", "wait", MENU_WAIT),
             ("Image/OCR", "image", MENU_IMAGE), ("Logic", "logic", MENU_LOGIC), ("Misc", "misc", MENU_MISC)]


def mono_font(size=10) -> QFont:
    f = QFontDatabase.systemFont(QFontDatabase.FixedFont)
    for fam in ("Cascadia Code", "Consolas", "JetBrains Mono", "DejaVu Sans Mono"):
        if fam in QFontDatabase.families():
            f = QFont(fam)
            break
    f.setPointSize(size)
    return f


# --------------------------------------------------------------------------- #
#  List view model
# --------------------------------------------------------------------------- #
class StepModel(QAbstractTableModel):
    COLS = ["#", "Action", "Value", "Comment"]
    move_requested = Signal(list, int)
    comment_edited = Signal(int, str)       # row, new text (double-click the Comment cell to edit it in place)
    editable = True                         # off while a macro plays / records

    def is_comment_cell(self, index) -> bool:
        if not index.isValid() or not self.editable:
            return False
        s = self.macro.steps[index.row()]
        return index.column() == 3 or (index.column() == 2 and s.type == T.COMMENT)

    @staticmethod
    def comment_text(s) -> str:
        return s.params.get("text", "") if s.type == T.COMMENT else (s.comment or "")

    def __init__(self, macro: Macro):
        super().__init__()
        self.macro = macro
        self.struct = analyze(macro.steps)
        self.current = -1
        self._thumbs: dict = {}

    def set_macro(self, macro: Macro):
        self.macro = macro
        self.refresh()

    def refresh(self):
        self.beginResetModel()
        self.struct = analyze(self.macro.steps)
        self.endResetModel()

    def set_current(self, i: int):
        old = self.current
        self.current = i
        for r in (old, i):
            if 0 <= r < len(self.macro.steps):
                self.dataChanged.emit(self.index(r, 0), self.index(r, len(self.COLS) - 1))

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.macro.steps)

    def columnCount(self, parent=QModelIndex()):
        return len(self.COLS)

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if orientation == Qt.Horizontal and role == Qt.DisplayRole:
            return self.COLS[section]
        return None

    def _thumb(self, name: str):
        if not name:
            return None
        path = self.macro.asset_path(name)
        try:
            key = (path, os.path.getmtime(path))
        except OSError:
            return None
        if self._thumbs.get(path, (None,))[0] != key:
            pm = QPixmap(path)
            if pm.isNull():
                return None
            if pm.height() > 22 or pm.width() > 60:
                pm = pm.scaled(60, 22, Qt.KeepAspectRatio, Qt.SmoothTransformation)
            self._thumbs[path] = (key, pm)
        return self._thumbs[path][1]

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        r, c = index.row(), index.column()
        s = self.macro.steps[r]
        err = self.struct.errors.get(r)
        if role == Qt.DisplayRole:
            if c == 0:
                return str(r + 1)
            title, detail = describe(s)
            if c == 1:
                return title
            if c == 2:
                return detail
            if c == 3:
                return f"⚠ {err}" if err else s.comment
        elif role == Qt.DecorationRole:
            if c == 1:
                return step_icon(s.type)
            if c == 2 and s.type in IMAGE_TYPES:
                return self._thumb(s.params.get("template", ""))
        elif role == Qt.ForegroundRole:
            if c == 3 and err:
                return QColor(RED)
            if not s.enabled:
                return QColor("#5d6672")
            if c == 0:
                return QColor(MUTED)
            if s.type == T.COMMENT:
                return QColor("#7f8b99")
            if c == 1 and s.type in OPENERS | {T.ELSE, T.ENDIF, T.END_REPEAT, T.END_SUB, T.END_WHEN, T.CALL}:
                return QColor(STEP_INFO[s.type]["color"])
        elif role == Qt.BackgroundRole:
            if r == self.current:
                return QColor(46, 125, 72, 150)
            if err:
                return QColor(110, 30, 38, 90)
        elif role == Qt.FontRole:
            f = QFont()
            if not s.enabled:
                f.setItalic(True)
                f.setStrikeOut(c in (1, 2))
            if c == 1 and s.type in OPENERS | {T.LABEL}:
                f.setBold(True)
            return f
        elif role == Qt.TextAlignmentRole and c == 0:
            return int(Qt.AlignRight | Qt.AlignVCenter)
        elif role == Qt.ToolTipRole:
            tip = step_to_line(s)
            if err:
                tip = f"⚠ {err}\n\n{tip}"
            return tip
        elif role == Qt.EditRole and c in (2, 3):
            return self.comment_text(s)
        elif role == Qt.UserRole:   # indentation depth
            return self.struct.depth[r] if r < len(self.struct.depth) else 0
        return None

    def flags(self, index):
        if not index.isValid():
            return Qt.ItemIsDropEnabled
        f = Qt.ItemIsEnabled | Qt.ItemIsSelectable | Qt.ItemIsDragEnabled
        if self.is_comment_cell(index):
            f |= Qt.ItemIsEditable
        return f

    def setData(self, index, value, role=Qt.EditRole):
        if role != Qt.EditRole or not self.is_comment_cell(index):
            return False
        text = str(value).replace("\n", " ").strip()
        if text != self.comment_text(self.macro.steps[index.row()]):
            self.comment_edited.emit(index.row(), text)
        return True

    def supportedDropActions(self):
        return Qt.MoveAction

    def supportedDragActions(self):
        return Qt.MoveAction

    def mimeTypes(self):
        return [MIME]

    def mimeData(self, indexes):
        rows = sorted({i.row() for i in indexes})
        md = QMimeData()
        md.setData(MIME, QByteArray(json.dumps(rows).encode()))
        return md

    def canDropMimeData(self, data, action, row, column, parent):
        return data.hasFormat(MIME)

    def dropMimeData(self, data, action, row, column, parent):
        if not data.hasFormat(MIME):
            return False
        rows = json.loads(bytes(data.data(MIME)).decode())
        if row == -1:
            row = parent.row() if parent.isValid() else self.rowCount()
        self.move_requested.emit(rows, row)
        return False   # we moved the rows ourselves -> view must not delete anything


class IndentDelegate(QStyledItemDelegate):
    """Paints the Action column indented by block depth with vertical guide lines."""
    STEP = 20

    def paint(self, painter: QPainter, option, index):
        depth = index.data(Qt.UserRole) or 0
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        style = opt.widget.style() if opt.widget else QApplication.style()
        style.drawPrimitive(QStyle.PE_PanelItemViewItem, opt, painter, opt.widget)
        if depth:
            painter.save()
            painter.setPen(QPen(QColor(BORDER).lighter(130), 1, Qt.DotLine))
            for d in range(depth):
                x = opt.rect.left() + 13 + d * self.STEP
                painter.drawLine(x, opt.rect.top(), x, opt.rect.bottom())
            painter.restore()
        opt.rect = opt.rect.adjusted(depth * self.STEP, 0, 0, 0)
        style.drawControl(QStyle.CE_ItemViewItem, opt, painter, opt.widget)

    def sizeHint(self, option, index):
        sz = super().sizeHint(option, index)
        return QSize(sz.width() + (index.data(Qt.UserRole) or 0) * self.STEP, max(sz.height(), 26))


class StepTable(QTableView):
    def __init__(self, model: StepModel):
        super().__init__()
        self.setModel(model)
        self.setItemDelegateForColumn(1, IndentDelegate(self))
        self.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.setDragEnabled(True)
        self.setAcceptDrops(True)
        self.setDragDropMode(QAbstractItemView.DragDrop)
        self.setDefaultDropAction(Qt.MoveAction)
        self.setDragDropOverwriteMode(False)
        self.setDropIndicatorShown(True)
        self.setAlternatingRowColors(True)
        self.setShowGrid(False)
        self.setWordWrap(False)
        self.setIconSize(QSize(20, 20))
        self.verticalHeader().hide()
        self.verticalHeader().setDefaultSectionSize(27)
        self.setContextMenuPolicy(Qt.CustomContextMenu)
        self.setEditTriggers(QAbstractItemView.NoEditTriggers)
        h = self.horizontalHeader()
        h.setHighlightSections(False)
        h.setSectionResizeMode(0, QHeaderView.Fixed)
        h.resizeSection(0, 46)
        h.resizeSection(1, 260)
        h.resizeSection(2, 470)
        h.setStretchLastSection(True)
        self.setHorizontalScrollMode(QAbstractItemView.ScrollPerPixel)

    def selected_rows(self) -> list[int]:
        return sorted({i.row() for i in self.selectionModel().selectedRows()})

    def select_rows(self, rows):
        from PySide6.QtCore import QItemSelectionModel
        sm = self.selectionModel()
        m = self.model()
        rows = [r for r in rows if 0 <= r < m.rowCount()]
        flags = QItemSelectionModel.SelectionFlag.Select | QItemSelectionModel.SelectionFlag.Rows
        sm.clearSelection()
        if not rows:
            return
        sm.setCurrentIndex(m.index(rows[0], 1), QItemSelectionModel.SelectionFlag.NoUpdate)
        for r in rows:
            sm.select(m.index(r, 0), flags)
        self.scrollTo(m.index(rows[0], 1))


# --------------------------------------------------------------------------- #
#  Code view
# --------------------------------------------------------------------------- #
class DslHighlighter(QSyntaxHighlighter):
    import re as _re
    FLOW = _re.compile(r"\b(IF|ELSE|ENDIF|END IF|REPEAT|END REPEAT|ENDREPEAT|INFINITE|BREAK|LABEL|GOTO|STOP|NOT|"
                       r"FOUND|MATCHES)\b")
    ACT = _re.compile(r"\b(MOVE|CLICK|DOUBLECLICK|MOUSEDOWN|MOUSEUP|SCROLL|MATCH|KEY|PRESS|DOWN|UP|TYPE|WAIT|"
                      r"RANDOM|FIND|IMAGE|PIXEL|AT|TEXT|SET|LOG|LEFT|RIGHT|MIDDLE|VAR)\b")
    STR = _re.compile(r'"(?:[^"\\]|\\.)*"')
    NUM = _re.compile(r"(?<![\w$#])-?\d+(?:\.\d+)?%?")
    VAR = _re.compile(r"\$[A-Za-z_]\w*")
    HEX = _re.compile(r"#[0-9A-Fa-f]{6}\b")
    OPT = _re.compile(r"([\[,]\s*)([A-Za-z]+)(\s*:)")
    LBL = _re.compile(r"\b(LABEL|GOTO)\s*:\s*(\S+)")

    def __init__(self, doc):
        super().__init__(doc)

        def fmt(color, bold=False, italic=False):
            f = QTextCharFormat()
            f.setForeground(QColor(color))
            if bold:
                f.setFontWeight(QFont.Bold)
            if italic:
                f.setFontItalic(True)
            return f
        self.f_flow = fmt("#ff9f43", True)
        self.f_act = fmt("#5cb8ff", True)
        self.f_str = fmt("#e6b673")
        self.f_num = fmt("#8ee6a0")
        self.f_var = fmt("#ffd866")
        self.f_opt = fmt("#4fd1c5")
        self.f_lbl = fmt("#ffcc4d", True)
        self.f_com = fmt("#6b7686", italic=True)
        self.f_dis = fmt("#525a66", italic=True)

    def highlightBlock(self, text):
        st = text.lstrip()
        if st.startswith("//"):
            self.setFormat(0, len(text), self.f_dis)
            return
        if st.startswith("#"):
            self.setFormat(0, len(text), self.f_com)
            return
        # trailing ; comment (outside quotes)
        inq = False
        end = len(text)
        for i, ch in enumerate(text):
            if ch == '"' and (i == 0 or text[i - 1] != "\\"):
                inq = not inq
            elif ch == ";" and not inq:
                end = i
                self.setFormat(i, len(text) - i, self.f_com)
                break
        body = text[:end]
        for rx, f in ((self.ACT, self.f_act), (self.FLOW, self.f_flow), (self.NUM, self.f_num),
                      (self.VAR, self.f_var)):
            for m in rx.finditer(body):
                self.setFormat(m.start(), m.end() - m.start(), f)
        for m in self.OPT.finditer(body):
            self.setFormat(m.start(2), len(m.group(2)), self.f_opt)
        for m in self.LBL.finditer(body):
            self.setFormat(m.start(2), len(m.group(2)), self.f_lbl)
        for m in self.HEX.finditer(body):
            f = QTextCharFormat()
            c = QColor(m.group(0))
            f.setForeground(c if c.lightness() > 60 else QColor("#cccccc"))
            f.setUnderlineStyle(QTextCharFormat.SingleUnderline)
            f.setUnderlineColor(c)
            f.setFontWeight(QFont.Bold)
            self.setFormat(m.start(), len(m.group(0)), f)
        for m in self.STR.finditer(body):
            self.setFormat(m.start(), m.end() - m.start(), self.f_str)


class LineNumberArea(QWidget):
    def __init__(self, editor):
        super().__init__(editor)
        self.editor = editor

    def sizeHint(self):
        return QSize(self.editor.gutter_width(), 0)

    def paintEvent(self, e):
        self.editor.paint_gutter(e)


class CodeEditor(QPlainTextEdit):
    def __init__(self):
        super().__init__()
        self.setFont(mono_font(10))
        self.setLineWrapMode(QPlainTextEdit.NoWrap)
        self.setTabStopDistance(self.fontMetrics().horizontalAdvance(" ") * 4)
        self.gutter = LineNumberArea(self)
        self.error_lines: dict[int, str] = {}
        self.current_line = -1
        self.find_hits: list[tuple[int, int]] = []     # (start, end) of every Find match, highlighted
        self.find_current = -1
        self.blockCountChanged.connect(self._upd_width)
        self.updateRequest.connect(self._upd_area)
        self.cursorPositionChanged.connect(self._extra)
        self._upd_width()
        self.highlighter = DslHighlighter(self.document())

    def gutter_width(self):
        digits = max(3, len(str(self.blockCount())))
        return 14 + self.fontMetrics().horizontalAdvance("9") * digits

    def _upd_width(self, *_):
        self.setViewportMargins(self.gutter_width(), 0, 0, 0)

    def _upd_area(self, rect, dy):
        if dy:
            self.gutter.scroll(0, dy)
        else:
            self.gutter.update(0, rect.y(), self.gutter.width(), rect.height())

    def resizeEvent(self, e):
        super().resizeEvent(e)
        cr = self.contentsRect()
        self.gutter.setGeometry(QRect(cr.left(), cr.top(), self.gutter_width(), cr.height()))

    def paint_gutter(self, e):
        p = QPainter(self.gutter)
        p.fillRect(e.rect(), QColor("#0f1217"))
        block = self.firstVisibleBlock()
        n = block.blockNumber()
        top = round(self.blockBoundingGeometry(block).translated(self.contentOffset()).top())
        bottom = top + round(self.blockBoundingRect(block).height())
        while block.isValid() and top <= e.rect().bottom():
            if block.isVisible() and bottom >= e.rect().top():
                if (n + 1) in self.error_lines:
                    p.fillRect(0, top, self.gutter.width(), bottom - top, QColor(140, 40, 48, 160))
                p.setPen(QColor("#e3e8ef") if n == self.textCursor().blockNumber() else QColor("#4d5663"))
                p.drawText(0, top, self.gutter.width() - 6, self.fontMetrics().height(), Qt.AlignRight, str(n + 1))
            block = block.next()
            top = bottom
            bottom = top + round(self.blockBoundingRect(block).height())
            n += 1

    def set_errors(self, errors: dict[int, str]):
        self.error_lines = errors
        self._extra()
        self.gutter.update()

    def _extra(self):
        sels = []
        cur = QTextEdit.ExtraSelection()
        cur.format.setBackground(QColor(255, 255, 255, 10))
        cur.format.setProperty(QTextFormat.FullWidthSelection, True)
        cur.cursor = self.textCursor()
        cur.cursor.clearSelection()
        sels.append(cur)
        doc = self.document()
        for ln in self.error_lines:
            b = doc.findBlockByNumber(ln - 1)
            if not b.isValid():
                continue
            s = QTextEdit.ExtraSelection()
            s.format.setUnderlineStyle(QTextCharFormat.WaveUnderline)
            s.format.setUnderlineColor(QColor(RED))
            s.format.setBackground(QColor(120, 30, 40, 70))
            s.format.setProperty(QTextFormat.FullWidthSelection, True)
            c = QTextCursor(b)
            c.select(QTextCursor.LineUnderCursor)
            s.cursor = c
            sels.append(s)
        for k, (a, b_) in enumerate(self.find_hits[:5000]):
            s = QTextEdit.ExtraSelection()
            if k == self.find_current:
                s.format.setBackground(QColor(255, 170, 40, 200))
                s.format.setForeground(QColor("#10141a"))
            else:
                s.format.setBackground(QColor(255, 200, 60, 70))
            c = QTextCursor(doc)
            c.setPosition(a)
            c.setPosition(b_, QTextCursor.KeepAnchor)
            s.cursor = c
            sels.append(s)
        if 0 <= self.current_line:
            b = doc.findBlockByNumber(self.current_line)
            if b.isValid():
                s = QTextEdit.ExtraSelection()
                s.format.setBackground(QColor(46, 125, 72, 120))
                s.format.setProperty(QTextFormat.FullWidthSelection, True)
                s.cursor = QTextCursor(b)
                sels.append(s)
        self.setExtraSelections(sels)
        self.gutter.update()

    def keyPressEvent(self, e):
        # auto-indent new lines like the previous line
        if e.key() in (Qt.Key_Return, Qt.Key_Enter):
            line = self.textCursor().block().text()
            indent = line[:len(line) - len(line.lstrip())]
            if line.strip().upper().startswith(("IF ", "ELSE", "REPEAT")):
                indent += "    "
            super().keyPressEvent(e)
            self.insertPlainText(indent)
            return
        if e.key() == Qt.Key_Tab:
            self.insertPlainText("    ")
            return
        super().keyPressEvent(e)


# --------------------------------------------------------------------------- #
#  Recording badge
# --------------------------------------------------------------------------- #
class FindBar(QWidget):
    """Ctrl+F find / Ctrl+H replace for the Code View."""

    def __init__(self, editor: "CodeEditor"):
        super().__init__()
        self.ed = editor
        self.setObjectName("FindBar")
        v = QVBoxLayout(self)
        v.setContentsMargins(6, 4, 6, 4)
        v.setSpacing(4)
        r1 = QHBoxLayout()
        self.find = QLineEdit()
        self.find.setPlaceholderText("Find  (Enter = next, Shift+Enter = previous)")
        self.find.setClearButtonEnabled(True)
        self.count = QLabel("")
        self.count.setObjectName("Hint")
        self.count.setMinimumWidth(90)
        prev_b = QToolButton()
        prev_b.setText("▲")
        prev_b.setToolTip("Previous match (Shift+F3)")
        next_b = QToolButton()
        next_b.setText("▼")
        next_b.setToolTip("Next match (F3)")
        self.case = QCheckBox("Match case")
        self.word = QCheckBox("Whole word")
        close = QToolButton()
        close.setText("✕")
        close.setToolTip("Close (Esc)")
        for w in (QLabel("Find"), self.find, self.count, prev_b, next_b, self.case, self.word, close):
            r1.addWidget(w)
        r1.setStretch(1, 1)
        self.rrow = QWidget()
        r2 = QHBoxLayout(self.rrow)
        r2.setContentsMargins(0, 0, 0, 0)
        self.repl = QLineEdit()
        self.repl.setPlaceholderText("Replace with  (Enter = replace and go to next)")
        one = QPushButton("Replace")
        every = QPushButton("Replace all")
        for w in (QLabel("Replace"), self.repl, one, every):
            r2.addWidget(w)
        r2.setStretch(1, 1)
        v.addLayout(r1)
        v.addWidget(self.rrow)
        self.find.textChanged.connect(lambda: self.search(keep=True))
        self.case.toggled.connect(lambda: self.search(keep=True))
        self.word.toggled.connect(lambda: self.search(keep=True))
        self.find.installEventFilter(self)
        self.repl.installEventFilter(self)
        prev_b.clicked.connect(self.prev)
        next_b.clicked.connect(self.next)
        one.clicked.connect(self.replace_one)
        every.clicked.connect(self.replace_all)
        close.clicked.connect(self.close_bar)
        editor.document().contentsChanged.connect(self._doc_changed)
        self.hide()

    # ---- opening / closing
    def open_bar(self, replace=False):
        sel = self.ed.textCursor().selectedText()
        if sel and "\u2029" not in sel:
            self.find.blockSignals(True)
            self.find.setText(sel)
            self.find.blockSignals(False)
        self.rrow.setVisible(replace)
        self.show()
        (self.repl if replace and self.find.text() else self.find).setFocus()
        (self.repl if replace and self.find.text() else self.find).selectAll()
        self.search(keep=True)

    def close_bar(self):
        self.hide()
        self.ed.find_hits, self.ed.find_current = [], -1
        self.ed._extra()
        self.ed.setFocus()

    def eventFilter(self, obj, e):
        if e.type() == e.Type.KeyPress:
            if e.key() == Qt.Key_Escape:
                self.close_bar()
                return True
            if e.key() in (Qt.Key_Return, Qt.Key_Enter):
                if obj is self.repl:
                    self.replace_one()
                elif e.modifiers() & Qt.ShiftModifier:
                    self.prev()
                else:
                    self.next()
                return True
        return super().eventFilter(obj, e)

    # ---- searching
    def _flags(self):
        f = QTextDocument.FindFlag(0)
        if self.case.isChecked():
            f |= QTextDocument.FindCaseSensitively
        if self.word.isChecked():
            f |= QTextDocument.FindWholeWords
        return f

    def _hits(self) -> list[tuple[int, int]]:
        q = self.find.text()
        if not q:
            return []
        doc = self.ed.document()
        hits, c = [], QTextCursor(doc)
        while True:
            c = doc.find(q, c, self._flags())
            if c.isNull():
                break
            hits.append((c.selectionStart(), c.selectionEnd()))
            if len(hits) > 100000:
                break
        return hits

    def search(self, keep=False):
        hits = self._hits()
        pos = self.ed.textCursor().selectionStart()
        cur = -1
        if hits:
            cur = next((k for k, (a, _) in enumerate(hits) if a >= pos), 0)
        self._set(hits, cur, move=False)
        if hits and not keep:
            self._goto(cur)

    def _set(self, hits, cur, move=True):
        self.ed.find_hits, self.ed.find_current = hits, cur
        q = self.find.text()
        if not q:
            self.count.setText("")
        elif not hits:
            self.count.setText("<span style='color:#f0a35e'>no matches</span>")
        else:
            self.count.setText(f"{cur + 1} of {len(hits)}" if cur >= 0 else f"{len(hits)} matches")
        self.ed._extra()
        if move and cur >= 0:
            self._goto(cur)

    def _goto(self, k):
        a, b = self.ed.find_hits[k]
        c = self.ed.textCursor()
        c.setPosition(a)
        c.setPosition(b, QTextCursor.KeepAnchor)
        self.ed.setTextCursor(c)
        self.ed.centerCursor()
        self.ed.find_current = k
        self.ed._extra()

    def _step(self, d):
        if not self.isVisible():
            self.open_bar(self.rrow.isVisible())
        hits = self._hits()
        if not hits:
            self._set(hits, -1)
            return
        c = self.ed.textCursor()
        if d > 0:
            pos = c.selectionEnd() if c.hasSelection() else c.position()
            k = next((i for i, (a, _) in enumerate(hits) if a >= pos), 0)
        else:
            pos = c.selectionStart()
            k = next((i for i in range(len(hits) - 1, -1, -1) if hits[i][0] < pos), len(hits) - 1)
        self._set(hits, k)

    def next(self):
        self._step(1)

    def prev(self):
        self._step(-1)

    # ---- replacing
    def replace_one(self):
        if self.ed.isReadOnly():
            return
        hits = self._hits()
        c = self.ed.textCursor()
        sel = (c.selectionStart(), c.selectionEnd())
        if sel in hits:                     # the selected match is replaced, then jump to the next one
            c.insertText(self.repl.text())
            self.ed.setTextCursor(c)
        self.next()

    def replace_all(self):
        if self.ed.isReadOnly():
            return
        hits = self._hits()
        if not hits:
            self._set(hits, -1)
            return
        c = QTextCursor(self.ed.document())
        c.beginEditBlock()                 # one Ctrl+Z undoes the whole Replace all
        for a, b in reversed(hits):
            c.setPosition(a)
            c.setPosition(b, QTextCursor.KeepAnchor)
            c.insertText(self.repl.text())
        c.endEditBlock()
        n = len(hits)
        QTimer.singleShot(20, lambda: self.count.setText(f"replaced {n}"))

    def _doc_changed(self):
        if self.isVisible() and self.find.text():
            QTimer.singleShot(0, lambda: self.search(keep=True) if self.isVisible() else None)


class StickyMenu(QMenu):
    """A menu that stays open when a checkable item is toggled, so several options can be set in one go."""

    def mouseReleaseEvent(self, e):
        a = self.actionAt(e.position().toPoint())
        if a is not None and a.isCheckable() and a.isEnabled():
            a.trigger()
            return
        super().mouseReleaseEvent(e)

    def keyPressEvent(self, e):
        a = self.activeAction()
        if a is not None and a.isCheckable() and e.key() in (Qt.Key_Return, Qt.Key_Enter, Qt.Key_Space):
            a.trigger()
            return
        super().keyPressEvent(e)


REC_OPTIONS = [("record_clicks", "Mouse clicks and drags"), ("record_mouse_moves", "Mouse movement"),
               ("record_scroll", "Mouse wheel"), ("record_keys", "Keyboard"),
               ("record_waits", "Wait steps for pauses between actions"),
               ("smart_record", "Smart Record: snapshots of every click, then choose image / text searches")]
REC_PRESETS = [("Everything (clicks, movement, wheel, keys)",
                dict(record_clicks=True, record_mouse_moves=True, record_scroll=True, record_keys=True)),
               ("Clicks and keys, no movement (default)",
                dict(record_clicks=True, record_mouse_moves=False, record_scroll=True, record_keys=True)),
               ("Mouse only (clicks, movement, wheel)",
                dict(record_clicks=True, record_mouse_moves=True, record_scroll=True, record_keys=False)),
               ("Clicks only", dict(record_clicks=True, record_mouse_moves=False, record_scroll=False,
                                    record_keys=False)),
               ("Keys only", dict(record_clicks=False, record_mouse_moves=False, record_scroll=False,
                                  record_keys=True))]


class RecordingBadge(QWidget):
    stop_clicked = Signal()

    def __init__(self, hotkey: str):
        super().__init__(None, Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setStyleSheet(f"QWidget#Badge {{ background:#1b1f27; border:1px solid {RED}; border-radius:10px; }}")
        w = QWidget(self)
        w.setObjectName("Badge")
        lay = QHBoxLayout(w)
        lay.setContentsMargins(12, 6, 8, 6)
        self.dot = QLabel("●")
        self.dot.setStyleSheet(f"color:{RED}; font-size:14pt;")
        self.label = QLabel(f"Recording…  press {hotkey.upper()} to stop")
        self.label.setStyleSheet("font-weight:600;")
        self.count = QLabel("0 events")
        self.count.setStyleSheet(f"color:{MUTED};")
        b = QPushButton(tool_icon("stop", 16), " Stop")
        b.clicked.connect(self.stop_clicked.emit)
        for x in (self.dot, self.label, self.count, b):
            lay.addWidget(x)
        outer = QHBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(w)
        self.adjustSize()
        scr = QGuiApplication.primaryScreen().availableGeometry()
        self.move(scr.center().x() - self.width() // 2, scr.top() + 8)
        self._blink = QTimer(self)
        self._blink.timeout.connect(lambda: self.dot.setVisible(not self.dot.isVisible()))
        self._blink.start(500)

    def showEvent(self, e):
        super().showEvent(e)
        exclude_from_capture(self)

    def set_count(self, n):
        self.count.setText(f"{n} events")


# --------------------------------------------------------------------------- #
#  Main window
# --------------------------------------------------------------------------- #
class MainWindow(QMainWindow):
    def __init__(self, settings: Settings | None = None):
        super().__init__()
        self.settings = settings or Settings()
        self.macro = Macro()
        self.dirty = False
        self.undo_stack: list[str] = []
        self.redo_stack: list[str] = []
        self.engine: PlaybackEngine | None = None
        self.recorder: Recorder | None = None
        self.badge: RecordingBadge | None = None
        self.train_badge = None
        self.train_capture = None
        self.train_row, self.train_step = -1, None
        self.state = "idle"
        self._code_syncing = False
        self._code_has_errors = False
        self._code_edit_started = False
        self._last_flash = 0.0
        self._was_minimized = False
        self.after_action = "none"         # what to do when playback ends (not saved: starts as 'Do nothing')
        self.after_on_stop = False         # ...also after Stop / an error
        self._full_run = False

        import snipper
        snipper.log_hook = lambda msg: self.log_message("info", msg)
        self.setWindowTitle(APP_NAME)
        self.resize(1280, 820)
        self.setWindowIcon(tool_icon("record", 64))

        self.model = StepModel(self.macro)
        self.model.move_requested.connect(self.move_rows)
        self.table = StepTable(self.model)
        self.table.doubleClicked.connect(self._on_double_click)
        self.model.comment_edited.connect(self._set_comment)
        self.table.customContextMenuRequested.connect(self._context_menu)

        self.code = CodeEditor()
        self.code.textChanged.connect(self._code_changed)
        self.code_timer = QTimer(self)
        self.code_timer.setSingleShot(True)
        self.code_timer.setInterval(450)
        self.code_timer.timeout.connect(self._parse_code)
        self.code_status = QLabel()
        self.code_status.setWordWrap(True)
        self.code_status.setTextFormat(Qt.RichText)

        self._build_actions()
        self._build_menu()
        ribbon = self._build_ribbon()
        self._refresh_hotkey_labels()

        # workspace tabs
        self.tabs = QTabWidget()
        self.tabs.addTab(self.table, tool_icon("list", 18), "List View")
        code_wrap = QWidget()
        cv = QVBoxLayout(code_wrap)
        cv.setContentsMargins(6, 6, 6, 6)
        cv.addWidget(self.code, 1)
        self.findbar = FindBar(self.code)
        cv.addWidget(self.findbar)
        cv.addWidget(self.code_status)
        for keys, fn in (("F3", lambda: self.findbar.next()), ("Shift+F3", lambda: self.findbar.prev())):
            sc = QShortcut(QKeySequence(keys), code_wrap)
            sc.setContext(Qt.WidgetWithChildrenShortcut)
            sc.activated.connect(fn)
        esc = QShortcut(QKeySequence("Escape"), self.code)
        esc.setContext(Qt.WidgetShortcut)
        esc.activated.connect(lambda: self.findbar.close_bar() if self.findbar.isVisible() else None)
        self.tabs.addTab(code_wrap, tool_icon("code", 18), "Code View")
        self.tabs.currentChanged.connect(self._tab_changed)
        self._prev_tab = 0

        central = QWidget()
        v = QVBoxLayout(central)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(0)
        v.addWidget(ribbon)
        tw = QWidget()
        tl = QVBoxLayout(tw)
        tl.setContentsMargins(8, 8, 8, 0)
        tl.addWidget(self.tabs)
        v.addWidget(tw, 1)
        self.setCentralWidget(central)

        self._build_dock()
        self._build_status()

        # phone remote control (Playback > Remote control): state is pushed to it, commands come back here
        self.remote = RemoteHub(self)
        self.remote.command.connect(self._remote_cmd)
        self._remote_pending = 0
        self._remote_sent = None
        self._remote_timer = QTimer(self)
        self._remote_timer.timeout.connect(self._remote_sync)
        self._remote_timer.start(1000)

        self.hotkeys = HotkeyManager(self.settings["hotkeys"], self)
        self.hotkeys.triggered.connect(self._on_hotkey)
        self.hotkeys.start()
        if self.hotkeys.error:
            self.log_message("warn", f"Global hotkeys unavailable: {self.hotkeys.error}")

        self._update_title()
        self._update_state_ui()
        self.log_message("info", f"{APP_NAME} {APP_VERSION} ready. Hotkeys: " + self._hotkey_summary())
        if self.settings.get("remote_enabled"):
            self.set_remote(True)
        self._update_info = None
        self._update_worker = None
        if self.settings.get("check_updates", True) and \
                time.time() - float(self.settings.get("last_update_check", 0) or 0) > 20 * 3600:
            QTimer.singleShot(3000, lambda: self.check_updates(manual=False))
        try:
            mons = vision.monitors()[1:]
            self.log_message("info", "Monitors: " + "; ".join(
                f"#{i} {m['width']}×{m['height']} @({m['left']},{m['top']})" for i, m in enumerate(mons, 1)))
        except Exception as e:
            self.log_message("warn", f"Screen capture not available: {e}")

    # ------------------------------------------------------------------ build
    def _act(self, text, slot, shortcut=None, icon=None, tip=None):
        a = QAction(text, self)
        if icon:
            a.setIcon(tool_icon(icon, 20) if isinstance(icon, str) else icon)
        if shortcut:
            a.setShortcut(QKeySequence(shortcut))
            a.setShortcutContext(Qt.WindowShortcut)
        if tip:
            a.setToolTip(tip)
        a.triggered.connect(slot)
        return a

    def _build_actions(self):
        self.a_new = self._act("New", self.new_macro, "Ctrl+N")
        self.a_open = self._act("Open…", self.open_macro, "Ctrl+O", "folder")
        self.a_save = self._act("Save", self.save_macro, "Ctrl+S")
        self.a_saveas = self._act("Save As…", self.save_macro_as, "Ctrl+Shift+S")
        self.a_export = self._act("Export script (.txt)…", self.export_script)
        self.a_monitor_copy = self._act("Copy for another monitor…", self.monitor_copy, tip=
                                        "Save a copy with every screen position moved to another monitor")
        self.a_import_mr = self._act("Import Macro Recorder CSV…", self.import_macrorecorder, tip=
                                     "Open a macro exported from Macro Recorder with File » Export to CSV")
        self.a_quit = self._act("Exit", self.close)
        self.a_undo = self._act("Undo", self.undo, "Ctrl+Z")
        self.a_redo = self._act("Redo", self.redo, "Ctrl+Y")
        self.a_cut = self._act("Cut", self.cut_rows, "Ctrl+X")
        self.a_copy = self._act("Copy", self.copy_rows, "Ctrl+C")
        self.a_paste = self._act("Paste", self.paste_rows, "Ctrl+V")
        self.a_edit = self._act("Edit step…", lambda: self.edit_row(self._cur_row()), "Return", "edit")
        self.a_delete = self._act("Delete", self.delete_selected, "Delete", "delete")
        self.a_dup = self._act("Duplicate", self.duplicate_selected, "Ctrl+D", "dup")
        self.a_toggle = self._act("Enable / disable", self.toggle_selected, "Ctrl+/", "toggle")
        self.a_up = self._act("Move up", lambda: self.shift_selected(-1), "Ctrl+Up", "up")
        self.a_down = self._act("Move down", lambda: self.shift_selected(1), "Ctrl+Down", "down")
        self.a_train = self._act("Train this step…", lambda: self.start_training(self._cur_row()), icon="train",
                                 tip="Play the game yourself and click what this image / text step should find; "
                                     "it then suggests better settings, search area and extra looks")
        self.a_selall = self._act("Select all", lambda: self.table.selectAll(), "Ctrl+A")
        self.a_settings = self._act("Settings…", self.open_settings, "Ctrl+,", "settings")
        self.a_find = self._act("Find in code…", lambda: self.open_find(False), "Ctrl+F")
        self.a_replace = self._act("Replace in code…", lambda: self.open_find(True), "Ctrl+H")
        for a in (self.a_edit, self.a_delete, self.a_cut, self.a_copy, self.a_paste, self.a_selall, self.a_dup,
                  self.a_toggle, self.a_up, self.a_down):
            a.setShortcutContext(Qt.WidgetWithChildrenShortcut)
            self.table.addAction(a)
        self._build_rec_menu()

    def _build_rec_menu(self):
        m = StickyMenu("Record options", self)
        m.setToolTipsVisible(True)
        def heading(text):
            h = m.addAction(text)
            h.setEnabled(False)
            f = h.font()
            f.setBold(True)
            h.setFont(f)
        heading("What to record")
        self.rec_actions = {}
        for key, text in REC_OPTIONS:
            if key in ("record_waits", "smart_record"):
                m.addSeparator()
            a = m.addAction(text)
            a.setCheckable(True)
            a.toggled.connect(lambda on, k=key: self._set_rec_option(k, on))
            self.rec_actions[key] = a
        self.rec_actions["record_mouse_moves"].setToolTip("Adds a Move step every few milliseconds while the "
                                                          "mouse moves (interval: Settings > Recording)")
        self.rec_actions["smart_record"].setToolTip(
            "While recording, keeps screenshots from up to 2 s before every click. When you stop, a window lets "
            "you turn each click into an image search (the thing you clicked) or a text search (the words under "
            "it), so the macro still works when things move.")
        m.addSeparator()
        heading("Presets")
        for text, vals in REC_PRESETS:
            m.addAction(text).triggered.connect(lambda _=False, v=vals: self._apply_rec_preset(v))
        m.addSeparator()
        m.addAction("Recording settings…").triggered.connect(lambda: self.open_settings(tab="Recording"))
        m.aboutToShow.connect(self._sync_rec_menu)
        self.rec_menu = m
        self._sync_rec_menu()

    def _sync_rec_menu(self):
        for key, a in self.rec_actions.items():
            a.blockSignals(True)
            a.setChecked(bool(self.settings.get(key, key != "record_mouse_moves")))
            a.blockSignals(False)

    def _set_rec_option(self, key, on):
        self.settings[key] = bool(on)
        self.settings.save()

    def _apply_rec_preset(self, vals: dict):
        for k, v in vals.items():
            self.settings[k] = v
        self.settings.save()
        self._sync_rec_menu()
        self.log_message("info", "Recording: " + self._rec_summary())

    def _rec_summary(self) -> str:
        names = {"record_clicks": "clicks", "record_mouse_moves": "movement", "record_scroll": "wheel",
                 "record_keys": "keys", "record_waits": "waits"}
        on = [n for k, n in names.items() if self.settings.get(k, k != "record_mouse_moves")]
        txt = ", ".join(on) if on else "nothing"
        if self.settings.get("smart_record") and self.settings.get("record_clicks", True):
            txt += " · Smart Record"
        return txt

    def _build_menu(self):
        mb = self.menuBar()
        fm = mb.addMenu("&File")
        fm.addActions([self.a_new, self.a_open])
        self.recent_menu = fm.addMenu("Open recent")
        self.recent_menu.aboutToShow.connect(self._fill_recent)
        fm.addSeparator()
        fm.addActions([self.a_save, self.a_saveas, self.a_monitor_copy, self.a_export])
        fm.addSeparator()
        fm.addAction(self.a_import_mr)
        fm.addSeparator()
        fm.addAction(self.a_settings)
        fm.addSeparator()
        fm.addAction(self.a_quit)
        em = mb.addMenu("&Edit")
        em.addActions([self.a_undo, self.a_redo])
        em.addSeparator()
        em.addActions([self.a_cut, self.a_copy, self.a_paste, self.a_selall])
        em.addSeparator()
        em.addActions([self.a_edit, self.a_dup, self.a_toggle, self.a_delete, self.a_up, self.a_down])
        em.addSeparator()
        em.addAction(self.a_train)
        em.addSeparator()
        em.addActions([self.a_find, self.a_replace])
        im = mb.addMenu("&Insert")
        for label, icon, items in ALL_MENUS:
            sub = im.addMenu(tool_icon(icon, 18), label)
            self._fill_insert_menu(sub, items)
        pm = mb.addMenu("&Playback")
        # the global hotkeys work everywhere, so they are only *shown* here (text after a tab), not registered as
        # Qt shortcuts, which would fire twice
        self._hk_actions = []

        def hk(action, key):
            self._hk_actions.append((action, action.text(), key))
            return action
        pm.addAction(hk(self._act("Play", lambda: self.play(), icon="play"), "play"))
        pm.addAction(self._act("Play from selected line", lambda: self.play(self._cur_row(0))))
        pm.addAction(hk(self._act("Step single line", self.step_line, icon="step"), "step"))
        pm.addAction(hk(self._act("Pause / resume", self.toggle_pause, icon="pause"), "pause"))
        pm.addAction(hk(self._act("Stop", self.stop_all, icon="stop"), "stop"))
        pm.addSeparator()
        pm.addAction(self._act("Review failure snapshots…", lambda: self.review_snapshots(), icon="view",
                               tip="Screenshots and scores of the searches that missed while the macro played"))
        self.a_snap = pm.addAction("Save failure snapshots while playing")
        self.a_snap.setCheckable(True)
        self.a_snap.setChecked(bool(self.settings.get("failure_snapshots", True)))
        self.a_snap.toggled.connect(lambda on: self._set_setting("failure_snapshots", on))
        self.a_snap_ask = pm.addAction("Offer the review when the macro stops")
        self.a_snap_ask.setCheckable(True)
        self.a_snap_ask.setChecked(bool(self.settings.get("snapshot_review_prompt", True)))
        self.a_snap_ask.toggled.connect(lambda on: self._set_setting("snapshot_review_prompt", on))
        sm = pm.addMenu("Stop playback when I…")
        self.a_stop_in = {}
        for key, text in [("stop_on_move", "Move the mouse"), ("stop_on_click", "Click (or turn the wheel)"),
                          ("stop_on_key", "Press a key")]:
            a = sm.addAction(text)
            a.setCheckable(True)
            a.setChecked(bool(self.settings.get(key, False)))
            a.toggled.connect(lambda on, k=key: self._set_setting(k, on))
            self.a_stop_in[key] = a
        sm.addSeparator()
        sm.addAction("Options…", lambda: self.open_settings(tab="Playback"))
        pm.addSeparator()
        pm.addAction(hk(self._act("Record", self.toggle_record, icon="record"), "record"))
        pm.addMenu(self.rec_menu)
        pm.addSeparator()
        pm.addAction(self._act("Choose windows…", self.choose_windows))
        pm.addAction(self._act("Remote control (phone)…", self.open_remote,
                               tip="Watch and control the macro from your phone's browser"))
        hm = mb.addMenu("&Help")
        hm.addAction(self._act("Code View syntax…", self.show_syntax))
        hm.addAction(self._act("Load example macro", self.load_example))
        self.examples_menu = hm.addMenu("Examples")
        self.examples_menu.aboutToShow.connect(self._fill_examples)
        ex_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "examples")
        self.examples_menu.menuAction().setVisible(
            os.path.isdir(ex_dir) and any(f.lower().endswith(".json") for f in os.listdir(ex_dir)))
        hm.addSeparator()
        hm.addAction(self._act("Check for updates…", lambda: self.check_updates(manual=True)))
        hm.addAction(self._act("About", self.about))

    def _fill_insert_menu(self, menu: QMenu, items):
        for it in items:
            if it is None:
                menu.addSeparator()
                continue
            label, typ, extra = it
            a = menu.addAction(step_icon(typ), label)
            a.triggered.connect(lambda _=False, t=typ, e=extra: self.insert_new(t, e))

    def _big_button(self, text, icon, slot=None, menu=None, popup=QToolButton.InstantPopup, tip=None):
        b = QToolButton()
        b.setObjectName("Big")
        b.setText(text)
        b.setIcon(tool_icon(icon, 34))
        b.setIconSize(QSize(30, 30))
        b.setToolButtonStyle(Qt.ToolButtonTextUnderIcon)
        b.setAutoRaise(True)
        if tip:
            b.setToolTip(tip)
        if slot:
            b.clicked.connect(slot)
        if menu:
            b.setMenu(menu)
            b.setPopupMode(popup)
        return b

    def _small_button(self, action: QAction):
        b = QToolButton()
        b.setObjectName("Small")
        b.setDefaultAction(action)
        b.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        b.setIconSize(QSize(16, 16))
        b.setAutoRaise(True)
        return b

    def _build_options_menu(self) -> QMenu:
        m = QMenu(self)
        head = m.addAction("When playback ends:")
        head.setEnabled(False)
        self._after_group = QActionGroup(self)
        self._after_group.setExclusive(True)
        self._after_actions = {}
        for key, text, _ in power.ACTIONS:
            a = QAction(text, self, checkable=True)
            a.setChecked(key == self.after_action)
            a.triggered.connect(lambda _=False, k=key: self.set_after_action(k))
            self._after_group.addAction(a)
            self._after_actions[key] = a
            m.addAction(a)
            if key == "none":
                m.addSeparator()
        m.addSeparator()
        self.a_after_stop = QAction("Also after Stop or an error", self, checkable=True)
        self.a_after_stop.setToolTip("Off: only when the macro runs to the end")
        self.a_after_stop.toggled.connect(lambda on: setattr(self, "after_on_stop", bool(on)))
        m.addAction(self.a_after_stop)
        m.setToolTipsVisible(True)
        return m

    def set_after_action(self, key: str):
        self.after_action = key if key in power.LABEL else "none"
        a = self._after_actions.get(self.after_action)
        if a and not a.isChecked():
            a.setChecked(True)
        self._sync_options_button()
        if self.after_action != "none":
            self.log_message("info", f"When playback ends: {power.LABEL[self.after_action]} "
                                     f"(after a {power.COUNTDOWN_S} s countdown you can cancel)")

    def _sync_options_button(self):
        on = self.after_action != "none"
        self.b_options.setText(f"Then: {power.LABEL[self.after_action]}" if on else "Options")
        self.b_options.setIcon(tool_icon("settings", 16))
        self.b_options.setStyleSheet(f"QToolButton {{ color: {YELLOW}; font-weight: bold; }}" if on else "")
        self.b_options.setToolTip("Playback options: what to do when playback ends"
                                  + (f"\nNow: {power.LABEL[self.after_action]}" if on else ""))

    def _after_playback(self, action: str):
        name = power.LABEL[action]
        self.log_message("info", f"When playback ends: {name} in {power.COUNTDOWN_S} s (Cancel to stay)")
        self.hotkeys.suspended = True
        try:
            dlg = CountdownDialog(power.DOING[action], power.COUNTDOWN_S, self)
            dlg.raise_()
            dlg.activateWindow()
            go = dlg.exec()
        finally:
            self.hotkeys.suspended = False
        if not go:
            self.log_message("warn", f"{name} cancelled")
            return
        self.log_message("info", f"{name} now")
        if action == "close":
            self.close()
            return
        try:
            power.perform(action)
        except power.PowerError as e:
            self.log_message("error", f"{name} failed: {e}")

    def _group(self, label, widgets) -> QWidget:
        g = QWidget()
        v = QVBoxLayout(g)
        v.setContentsMargins(6, 4, 6, 2)
        v.setSpacing(2)
        h = QHBoxLayout()
        h.setSpacing(2)
        for w in widgets:
            if isinstance(w, QWidget):
                h.addWidget(w)
            else:
                h.addLayout(w)
        v.addLayout(h, 1)
        l = QLabel(label)
        l.setObjectName("RibbonGroupLabel")
        l.setAlignment(Qt.AlignCenter)
        v.addWidget(l)
        return g

    def _sep(self):
        f = QFrame()
        f.setObjectName("RibbonSep")
        f.setFixedWidth(1)
        return f

    def _build_ribbon(self) -> QWidget:
        r = QWidget()
        r.setObjectName("Ribbon")
        h = QHBoxLayout(r)
        h.setContentsMargins(6, 4, 6, 2)
        h.setSpacing(4)

        play_menu = QMenu(self)
        play_menu.addAction(self._act("Play from start", lambda: self.play(0)))
        play_menu.addAction(self._act("Play from selected line", lambda: self.play(self._cur_row(0))))
        a = self._act("Step single line", self.step_line)
        self._hk_actions.append((a, a.text(), "step"))
        play_menu.addAction(a)
        self.b_play = self._big_button("Play", "play", self._play_button, play_menu, QToolButton.MenuButtonPopup,
                                       "Play the macro")
        self.b_record = self._big_button("Record", "record", self.toggle_record, self.rec_menu,
                                         QToolButton.MenuButtonPopup,
                                         "Record mouse and keyboard actions (the arrow chooses what is recorded)")
        self.b_step = self._big_button("Step", "step", self.step_line, tip="Execute one line, then pause")
        self.b_stop = self._big_button("Stop", "stop", self.stop_all, tip="Stop playback / recording")

        speed_w = QWidget()
        sv = QVBoxLayout(speed_w)
        sv.setContentsMargins(4, 0, 4, 0)
        sv.setSpacing(3)
        self.speed = QDoubleSpinBox()
        self.speed.setRange(0.1, 20.0)
        self.speed.setSingleStep(0.25)
        self.speed.setValue(1.0)
        self.speed.setSuffix(" x")
        self.speed.setToolTip("Playback speed multiplier (scales all waits)")
        self.speed.valueChanged.connect(lambda v: self.engine and self.engine.set_speed(v))
        self.loops = QSpinBox()
        self.loops.setRange(0, 1_000_000)
        self.loops.setValue(1)
        self.loops.setSpecialValueText("∞ loop")
        self.loops.setSuffix(" ×")
        self.loops.setToolTip("How many times to play the whole macro (0 = forever)")
        for lab, w in (("Speed", self.speed), ("Repeat", self.loops)):
            row = QHBoxLayout()
            ll = QLabel(lab)
            ll.setObjectName("Hint")
            ll.setFixedWidth(44)
            row.addWidget(ll)
            row.addWidget(w)
            sv.addLayout(row)
        self.b_options = QToolButton()
        self.b_options.setObjectName("Small")
        self.b_options.setPopupMode(QToolButton.InstantPopup)
        self.b_options.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        self.b_options.setIconSize(QSize(14, 14))
        self.b_options.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.b_options.setMenu(self._build_options_menu())
        sv.addWidget(self.b_options)
        self._sync_options_button()

        h.addWidget(self._group("Playback", [self.b_play, self.b_record, self.b_step, self.b_stop,
                                             speed_w]))
        h.addWidget(self._sep())
        add_buttons = []
        for label, icon, items in ALL_MENUS:
            m = QMenu(self)
            self._fill_insert_menu(m, items)
            add_buttons.append(self._big_button(label, icon, menu=m, tip=f"Insert a {label.lower()} action"))
        h.addWidget(self._group("Add Action", add_buttons))
        h.addWidget(self._sep())
        col1 = QVBoxLayout()
        col1.setSpacing(0)
        for a in (self.a_edit, self.a_delete, self.a_dup):
            col1.addWidget(self._small_button(a))
        col2 = QVBoxLayout()
        col2.setSpacing(0)
        for a in (self.a_toggle, self.a_up, self.a_down):
            col2.addWidget(self._small_button(a))
        h.addWidget(self._group("Edit", [col1, col2]))
        h.addWidget(self._sep())
        h.addWidget(self._group("Tools", [self._big_button("Settings", "settings", self.open_settings,
                                                            tip="Hotkeys, input backend, recording options")]))
        h.addStretch(1)
        return r

    def _build_dock(self):
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(5000)
        self.log.setFont(mono_font(9))
        self.vars = QTableWidget(0, 2)
        self.vars.setHorizontalHeaderLabels(["Variable", "Value"])
        self.vars.verticalHeader().hide()
        self.vars.horizontalHeader().setStretchLastSection(True)
        self.vars.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.vars.setAlternatingRowColors(True)
        self.match_label = QLabel("Last match: –")
        self.match_label.setObjectName("Hint")
        self.match_label.setWordWrap(True)
        right = QWidget()
        rv = QVBoxLayout(right)
        rv.setContentsMargins(0, 0, 0, 0)
        rv.addWidget(self.vars, 1)
        rv.addWidget(self.match_label)
        left = QWidget()
        lv = QVBoxLayout(left)
        lv.setContentsMargins(0, 0, 0, 0)
        lh = QHBoxLayout()
        lab = QLabel("Execution log")
        lab.setObjectName("Hint")
        clr = QPushButton("Clear")
        clr.setFixedHeight(24)
        clr.clicked.connect(self.log.clear)
        lh.addWidget(lab)
        lh.addStretch(1)
        lh.addWidget(clr)
        lv.addLayout(lh)
        lv.addWidget(self.log, 1)
        split = QSplitter(Qt.Horizontal)
        split.addWidget(left)
        split.addWidget(right)
        split.setSizes([800, 360])
        self.dock = QDockWidget("Execution Log && Variable Inspector", self)
        self.dock.setObjectName("LogDock")
        self.dock.setWidget(split)
        self.dock.setFeatures(QDockWidget.DockWidgetClosable | QDockWidget.DockWidgetMovable
                              | QDockWidget.DockWidgetFloatable)
        self.addDockWidget(Qt.BottomDockWidgetArea, self.dock)
        self.resizeDocks([self.dock], [210], Qt.Vertical)
        vm = self.menuBar().addMenu("&View")
        vm.addAction(self.dock.toggleViewAction())

    def _build_status(self):
        sb = self.statusBar()
        self.st_state = QLabel()
        self.st_line = QLabel()
        self.st_hot = QLabel()
        self.st_hot.setObjectName("Hint")
        sb.addWidget(self.st_state)
        sb.addWidget(self.st_line, 1)
        self.st_update = QPushButton("⬆  Update available")
        self.st_update.setObjectName("Primary")
        self.st_update.setVisible(False)
        self.st_update.clicked.connect(lambda: self._offer_update(self._update_info))
        sb.addPermanentWidget(self.st_update)
        sb.addPermanentWidget(self.st_hot)
        self.st_hot.setText(self._hotkey_summary())

    def _refresh_hotkey_labels(self):
        hkeys = self.settings["hotkeys"]

        def show(combo):
            return "+".join(p.capitalize() if len(p) > 1 else p.upper() for p in combo.split("+"))
        for a, text, key in getattr(self, "_hk_actions", []):
            combo = hkeys.get(key, "")
            a.setText(f"{text}\t{show(combo)}" if combo else text)
        playing = getattr(self, "state", "idle") == "playing"
        paused = getattr(self, "state", "idle") in ("paused", "stepping")
        tips = {"b_play": (("Pause playback" if playing else "Resume playback" if paused else "Play the macro"),
                           "pause" if playing else "play"),
                "b_record": ("Record mouse and keyboard actions (the arrow chooses what is recorded)", "record"),
                "b_step": ("Execute one line, then pause", "step"),
                "b_stop": ("Stop playback / recording", "stop")}
        for attr, (tip, key) in tips.items():
            b = getattr(self, attr, None)
            if b is not None:
                combo = hkeys.get(key, "")
                b.setToolTip(f"{tip}  [{show(combo)}]" if combo else tip)

    def _hotkey_summary(self):
        hk = self.settings["hotkeys"]
        names = {"record": "Record", "play": "Play", "pause": "Pause", "stop": "Stop", "step": "Step"}
        return "   ".join(f"{hk[a].upper()} {n}" for a, n in names.items() if hk.get(a))

    # ------------------------------------------------------------ helpers
    def _cur_row(self, default=-1):
        rows = self.table.selected_rows()
        if rows:
            return rows[0]
        idx = self.table.currentIndex()
        return idx.row() if idx.isValid() else default

    def _labels(self):
        return [s.params.get("name", "") for s in self.macro.steps if s.type == T.LABEL and s.params.get("name")]

    def _ctx(self):
        return {"macro": self.macro, "labels": self._labels(), "settings": self.settings.data, "main": self}

    def log_message(self, level: str, msg: str):
        colors = {"info": "#9aa4b2", "ok": GREEN, "warn": YELLOW, "error": RED, "match": "#5cb8ff"}
        ts = time.strftime("%H:%M:%S")
        self.log.appendHtml(f'<span style="color:#4d5663">{ts}</span> '
                            f'<span style="color:{colors.get(level, "#ccc")}">{html.escape(msg)}</span>')
        if level == "match":
            self.match_label.setText("Last match: " + msg)
        r = getattr(self, "remote", None)
        if r is not None:
            r.add_log(level, msg)

    def _update_title(self):
        name = self.macro.name if self.macro.path else "Untitled"
        self.setWindowTitle(f"{APP_NAME} – {name}{' *' if self.dirty else ''}")

    def _set_dirty(self):
        self.dirty = True
        self._update_title()

    # ---------------------------------------------------- undo & mutation core
    def _snapshot(self):
        return steps_to_json(self.macro.steps)

    def push_undo(self):
        self.undo_stack.append(self._snapshot())
        if len(self.undo_stack) > 200:
            self.undo_stack.pop(0)
        self.redo_stack.clear()

    def _restore(self, snap: str):
        self.macro.steps = steps_from_json(snap)
        self.model_changed()

    def undo(self):
        if self._is_code_tab():
            self.code.undo()
            return
        if not self.undo_stack:
            return
        self.redo_stack.append(self._snapshot())
        self._restore(self.undo_stack.pop())

    def redo(self):
        if self._is_code_tab():
            self.code.redo()
            return
        if not self.redo_stack:
            return
        self.undo_stack.append(self._snapshot())
        self._restore(self.redo_stack.pop())

    def model_changed(self, select=None):
        """Call after any change to self.macro.steps made outside the code view."""
        self.model.refresh()
        if select is not None:
            self.table.select_rows(select)
        self._set_dirty()
        if self._is_code_tab():
            self._load_code_from_model()
        n_err = len(self.model.struct.errors)
        self.st_line.setText(f"{len(self.macro.steps)} steps" + (f"   ⚠ {n_err} problem(s)" if n_err else ""))

    def _insert_pos(self):
        rows = self.table.selected_rows()
        return rows[-1] + 1 if rows else len(self.macro.steps)

    def insert_steps(self, steps: list[Step], at: int | None = None):
        if not steps:
            return
        self.push_undo()
        at = self._insert_pos() if at is None else at
        self.macro.steps[at:at] = steps
        self.model_changed(select=list(range(at, at + len(steps))))

    def insert_new(self, typ: str, extra: dict | None = None):
        if self.state != "idle":
            return
        step = Step.new(typ, **(extra or {}))
        if typ not in NO_DIALOG_TYPES:
            dlg = StepDialog(step, self._ctx(), self, "Add")
            if not dlg.exec():
                return
            step = dlg.result_step()
        rows = self.table.selected_rows()
        closer = Step.new(CLOSER_OF[typ]) if typ in CLOSER_OF else None
        if closer and len(rows) > 1 and rows == list(range(rows[0], rows[-1] + 1)):
            # wrap the selected block
            self.push_undo()
            self.macro.steps.insert(rows[-1] + 1, closer)
            self.macro.steps.insert(rows[0], step)
            self.model_changed(select=[rows[0]])
            return
        self.insert_steps([step, closer] if closer else [step])
        if closer:
            self.table.select_rows([self._insert_pos() - 2])

    def _on_double_click(self, idx):
        """Double-click the Comment cell (or a comment line's text) to type the comment right there;
        anywhere else opens the step editor."""
        if self.state == "idle" and self.model.is_comment_cell(idx):
            self.table.edit(idx)
        else:
            self.edit_row(idx.row())

    def _set_comment(self, row: int, text: str):
        if not (0 <= row < len(self.macro.steps)) or self.state != "idle":
            return
        self.push_undo()
        st = self.macro.steps[row]
        if st.type == T.COMMENT:
            st.params["text"] = text
        else:
            st.comment = text
        self.model_changed(select=[row])

    def edit_row(self, row: int):
        if not (0 <= row < len(self.macro.steps)) or self.state != "idle":
            return
        step = self.macro.steps[row]
        dlg = StepDialog(step.clone(), self._ctx(), self)
        if dlg.exec():
            self.push_undo()
            self.macro.steps[row] = dlg.result_step()
            self.model_changed(select=[row])

    def _expand_partners(self, rows: set[int]) -> set[int]:
        st = self.model.struct
        out = set(rows)
        for r in rows:
            if r in st.if_map:
                e, end = st.if_map[r]
                out.add(end)
                if e is not None:
                    out.add(e)
            elif r in st.rep_end:
                out.add(st.rep_end[r])
            elif r in st.end_rep:
                out.add(st.end_rep[r])
            elif r in st.sub_end:
                out.add(st.sub_end[r])
            elif r in st.when_end:
                out.add(st.when_end[r])
            elif self.macro.steps[r].type in (T.END_SUB, T.END_WHEN):
                for o, end in list(st.sub_end.items()) + list(st.when_end.items()):
                    if end == r:
                        out.add(o)
            elif self.macro.steps[r].type == T.ENDIF:
                for o, (e, end) in st.if_map.items():
                    if end == r:
                        out.add(o)
                        if e is not None:
                            out.add(e)
        return out

    def delete_selected(self):
        if self._is_code_tab() or self.state != "idle":
            return
        rows = set(self.table.selected_rows())
        if not rows:
            return
        rows = self._expand_partners(rows)
        self.push_undo()
        for r in sorted(rows, reverse=True):
            del self.macro.steps[r]
        nxt = min(min(rows), len(self.macro.steps) - 1)
        self.model_changed(select=[nxt] if nxt >= 0 else [])

    def duplicate_selected(self):
        rows = self.table.selected_rows()
        if not rows:
            return
        copies = [self.macro.steps[r].clone() for r in rows]
        self.insert_steps(copies, rows[-1] + 1)

    def toggle_selected(self):
        rows = self.table.selected_rows()
        if not rows:
            return
        st = self.model.struct
        targets = set()
        for r in rows:
            a, b = st.block_range(r)
            targets.update(range(a, b + 1))
        new_state = not self.macro.steps[rows[0]].enabled
        self.push_undo()
        for r in targets:
            self.macro.steps[r].enabled = new_state
        self.model_changed(select=rows)

    def move_rows(self, rows: list[int], target: int):
        rows = sorted(set(rows))
        if not rows:
            return
        moving = [self.macro.steps[r] for r in rows]
        before = sum(1 for r in rows if r < target)
        self.push_undo()
        for r in reversed(rows):
            del self.macro.steps[r]
        t = max(0, min(len(self.macro.steps), target - before))
        self.macro.steps[t:t] = moving
        self.model_changed(select=list(range(t, t + len(moving))))

    def shift_selected(self, d: int):
        rows = self.table.selected_rows()
        if not rows:
            return
        if d < 0 and rows[0] == 0 or d > 0 and rows[-1] >= len(self.macro.steps) - 1:
            return
        target = rows[0] - 1 if d < 0 else rows[-1] + 2
        self.move_rows(rows, target)

    def copy_rows(self):
        if self._is_code_tab():
            self.code.copy()
            return
        rows = self.table.selected_rows()
        if not rows:
            return
        steps = [self.macro.steps[r] for r in rows]
        md = QMimeData()
        md.setData(CLIP_MIME, QByteArray(steps_to_json(steps).encode()))
        md.setText(to_script(steps))
        QApplication.clipboard().setMimeData(md)

    def cut_rows(self):
        if self._is_code_tab():
            self.code.cut()
            return
        self.copy_rows()
        rows = self.table.selected_rows()
        if rows:
            self.push_undo()
            for r in reversed(rows):
                del self.macro.steps[r]
            self.model_changed(select=[min(rows[0], len(self.macro.steps) - 1)])

    def paste_rows(self):
        if self._is_code_tab():
            self.code.paste()
            return
        md = QApplication.clipboard().mimeData()
        steps = []
        if md.hasFormat(CLIP_MIME):
            steps = steps_from_json(bytes(md.data(CLIP_MIME)).decode())
        elif md.hasText():
            steps, errs = parse_script(md.text())
            if errs:
                steps = []
        if steps:
            self.insert_steps(steps)

    def _context_menu(self, pos):
        idx = self.table.indexAt(pos)
        m = QMenu(self)
        if idx.isValid():
            r = idx.row()
            if r not in self.table.selected_rows():
                self.table.select_rows([r])
            m.addAction(self.a_edit)
            m.addAction(self.a_dup)
            s = self.macro.steps[r]
            self.a_toggle.setText("Enable step" if not s.enabled else "Disable / comment out")
            m.addAction(self.a_toggle)
            m.addAction(self.a_delete)
            m.addSeparator()
            m.addAction(tool_icon("play", 18), "Run from here", lambda: self.play(r))
            m.addAction(tool_icon("test", 18), "Test this step", lambda: self.test_step(r))
            if s.type in IMAGE_TYPES and s.params.get("template"):
                m.addAction(tool_icon("pick", 18), "Auto-Find on screen…", lambda: self.auto_find_row(r))
            if trainer.is_trainable(s):
                m.addAction(tool_icon("train", 18), "Train this step…", lambda: self.start_training(r))
            sel = self.table.selected_rows()
            if s.type == T.LABEL and len(sel) <= 1:
                m.addAction(step_icon(T.SUB), "Turn into a subroutine…", lambda: self.make_subroutine(r))
            elif len(sel) > 1:
                m.addAction(step_icon(T.SUB), "Turn selected steps into a subroutine…",
                            lambda rows=sel: self.make_subroutine(rows[0], rows[-1]))
            m.addSeparator()
        ins = m.addMenu("Insert")
        for label, icon, items in ALL_MENUS:
            self._fill_insert_menu(ins.addMenu(tool_icon(icon, 18), label), items)
        m.addSeparator()
        m.addActions([self.a_cut, self.a_copy, self.a_paste])
        m.exec(self.table.viewport().mapToGlobal(pos))
        self.a_toggle.setText("Enable / disable")

    # ------------------------------------------------------------ code view sync
    def _is_code_tab(self):
        return self.tabs.currentIndex() == 1

    def _load_code_from_model(self):
        self._code_syncing = True
        line = self.code.textCursor().blockNumber()
        self.code.setPlainText(to_script(self.macro.steps))
        c = self.code.textCursor()
        b = self.code.document().findBlockByNumber(min(line, self.code.blockCount() - 1))
        c.setPosition(b.position())
        self.code.setTextCursor(c)
        self._code_syncing = False
        self._code_has_errors = False
        self._code_edit_started = False
        self.code.set_errors({})
        self._show_code_status([], self.model.struct.errors)

    def _code_changed(self):
        if self._code_syncing:
            return
        if not self._code_edit_started:
            self._code_edit_started = True
            self.push_undo()
        self.code_timer.start()

    def _parse_code(self):
        steps, errors = parse_script(self.code.toPlainText())
        if errors:
            self._code_has_errors = True
            self.code.set_errors({ln: msg for ln, msg in errors})
            self._show_code_status(errors, {})
            return
        self._code_has_errors = False
        self.code.set_errors({})
        self.macro.steps = steps
        self.model.refresh()
        self._set_dirty()
        self._show_code_status([], self.model.struct.errors)
        self.st_line.setText(f"{len(steps)} steps")

    def _show_code_status(self, syntax_errors, struct_errors):
        if syntax_errors:
            items = "<br>".join(f"<b>Line {ln}:</b> {html.escape(m)}" for ln, m in syntax_errors[:8])
            more = f"<br>… and {len(syntax_errors) - 8} more" if len(syntax_errors) > 8 else ""
            self.code_status.setObjectName("ErrorPanel")
            self.code_status.setText(f"✖ Syntax error – the list view is NOT updated until fixed:<br>{items}{more}")
        elif struct_errors:
            items = "<br>".join(f"<b>Step {i + 1}:</b> {html.escape(m)}" for i, m in sorted(struct_errors.items())[:8])
            self.code_status.setObjectName("ErrorPanel")
            self.code_status.setText(f"⚠ Synced, but the macro has logic problems:<br>{items}")
        else:
            self.code_status.setObjectName("OkPanel")
            self.code_status.setText(f"✔ In sync with the list view – {len(self.macro.steps)} steps. "
                                     "Help → Code View syntax shows every command.")
        self.code_status.style().unpolish(self.code_status)
        self.code_status.style().polish(self.code_status)

    def _tab_changed(self, idx):
        if idx == 1:
            self._load_code_from_model()
            self.code.setFocus()
        elif self._prev_tab == 1:
            self.code_timer.stop()
            self._parse_code()
            if self._code_has_errors:
                r = QMessageBox.question(self, "Code has errors",
                                         "The code view contains syntax errors.\n\n"
                                         "Discard your code changes and go back to the list view?\n"
                                         "(No = stay in the code view and fix them)")
                if r != QMessageBox.Yes:
                    self.tabs.blockSignals(True)
                    self.tabs.setCurrentIndex(1)
                    self.tabs.blockSignals(False)
                    return
                self._code_has_errors = False
            self.model.refresh()
        self._prev_tab = idx

    # ------------------------------------------------------------ files
    def _confirm_discard(self) -> bool:
        if not self.dirty or not self.macro.steps:
            return True
        r = QMessageBox.question(self, "Unsaved changes", "Save changes to the current macro?",
                                 QMessageBox.Save | QMessageBox.Discard | QMessageBox.Cancel)
        if r == QMessageBox.Save:
            return self.save_macro()
        return r == QMessageBox.Discard

    def _set_macro(self, macro: Macro):
        self.macro = macro
        self.model.set_macro(macro)
        self.undo_stack.clear()
        self.redo_stack.clear()
        self.dirty = False
        if self._is_code_tab():
            self._load_code_from_model()
        self._update_title()
        self.st_line.setText(f"{len(macro.steps)} steps")

    def new_macro(self):
        if self.state != "idle" or not self._confirm_discard():
            return
        self._set_macro(Macro())

    def open_macro(self, path=None):
        if self.state != "idle" or not self._confirm_discard():
            return
        if not path:
            path, _ = QFileDialog.getOpenFileName(self, "Open macro", self._macro_dir(),
                                                  "Macro files (*.json);;Macro Recorder CSV export (*.csv)")
        if not path:
            return
        if path.lower().endswith(".csv"):
            self.import_macrorecorder(path, confirmed=True)
            return
        try:
            self._set_macro(Macro.load(path))
            self.settings.add_recent(path)
            self.log_message("info", f"Opened {path}")
        except Exception as e:
            QMessageBox.critical(self, "Open failed", f"Could not open {path}:\n{e}")

    def _fill_examples(self):
        m = self.examples_menu
        m.clear()
        folder = os.path.join(os.path.dirname(os.path.abspath(__file__)), "examples")
        files = sorted(f for f in os.listdir(folder) if f.lower().endswith(".json")) if os.path.isdir(folder) else []
        if not files:
            m.addAction("(no examples)").setEnabled(False)
        for f in files:
            m.addAction(os.path.splitext(f)[0]).triggered.connect(
                lambda _=False, f=f: self.open_example(os.path.join(folder, f)))

    def open_example(self, src: str):
        """Copy a bundled example (macro + its images folder) into Documents\\Macro Studio\\Examples and open
        the copy, so your images and settings live with your macros and updates never touch them. An existing
        copy is opened as it is, never overwritten."""
        import shutil
        dst_dir = os.path.join(updater.default_macro_dir(), "Examples")
        dst = os.path.join(dst_dir, os.path.basename(src))
        stem = os.path.splitext(os.path.basename(src))[0]
        try:
            os.makedirs(dst_dir, exist_ok=True)
            if not os.path.exists(dst):
                shutil.copy2(src, dst)
                a_src = os.path.join(os.path.dirname(src), f"{stem}_assets")
                a_dst = os.path.join(dst_dir, f"{stem}_assets")
                if os.path.isdir(a_src) and not os.path.exists(a_dst):
                    shutil.copytree(a_src, a_dst)
                self.log_message("info", f"Copied example to {dst}")
        except OSError as e:
            QMessageBox.critical(self, "Examples", f"Could not copy the example:\n{e}")
            return
        self.open_macro(dst)

    def _macro_dir(self) -> str:
        if self.macro.path:
            return os.path.dirname(self.macro.path)
        recent = self.settings.get("recent_files", [])
        if recent and os.path.isdir(os.path.dirname(recent[0])):
            return os.path.dirname(recent[0])
        return updater.default_macro_dir()

    def import_macrorecorder(self, path=None, confirmed=False):
        """Macro Recorder 'Export to CSV' file -> new (unsaved) macro."""
        if self.state != "idle" or (not confirmed and not self._confirm_discard()):
            return
        if not path:
            path, _ = QFileDialog.getOpenFileName(self, "Import Macro Recorder CSV", self._macro_dir(),
                                                  "Macro Recorder CSV export (*.csv);;All files (*)")
        if not path:
            return
        from importers import import_macrorecorder_csv
        try:
            rep = import_macrorecorder_csv(path)
        except Exception as e:
            QMessageBox.critical(self, "Import failed", f"Could not import {path}:\n{e}")
            return
        name = os.path.splitext(os.path.basename(path))[0]
        self._set_macro(Macro(name=name, steps=rep.steps))
        self.dirty = True
        self._update_title()
        self.log_message("ok" if not (rep.unknown or rep.needs_image) else "warn",
                         f"Imported {path}: " + rep.summary().replace("\n", " "))
        QMessageBox.information(self, "Macro Recorder import", rep.summary() +
                                "\n\nSave it with File » Save As to keep it as a Macro Studio macro.")

    # ------------------------------------------------------------ updates
    def check_updates(self, manual=False):
        if self._update_worker is not None:
            return
        if manual:
            self.log_message("info", "Checking for updates…")
        w = _UpdateWorker(self)
        w.result.connect(lambda r, m=manual: self._update_checked(r, m))
        self._update_worker = w
        w.start()

    def _update_checked(self, r, manual):
        self._update_worker.wait()
        self._update_worker = None
        if isinstance(r, Exception):
            if manual:
                QMessageBox.warning(self, "Check for updates", str(r))
            return
        self.settings.data["last_update_check"] = time.time()
        try:
            self.settings.save()
        except Exception:
            pass
        self._update_info = r
        if r.available and r.managed:
            self.st_update.setVisible(True)
            self.log_message("ok", f"Update available: {r.latest_message}  (Help → Check for updates, or the "
                                   f"button in the status bar)")
            if manual:
                self._offer_update(r)
        elif manual:
            if not r.managed:
                how = ("This copy is a git checkout - update it with <b>git pull</b>." if r.is_git else
                       "This copy wasn't installed with <b>MacroStudio-Setup.bat</b>, so it can't update itself.")
                QMessageBox.information(
                    self, "Check for updates",
                    f"{how}<br><br>Latest version: {html.escape(r.latest_message)}<br><br>To get a copy that updates "
                    f"itself, download <a href='{updater.SETUP_URL}'>MacroStudio-Setup.bat</a> and double-click it. "
                    "Your macros and settings are kept.")
            else:
                QMessageBox.information(self, "Check for updates",
                                        f"You have the latest version.<br><br>{html.escape(r.latest_message)}")

    def _offer_update(self, r):
        if r is None:
            return
        items = "".join(f"<li>{html.escape(c)}</li>" for c in r.changes[:12])
        box = QMessageBox(self)
        box.setWindowTitle("Update available")
        box.setTextFormat(Qt.RichText)
        box.setText(f"<b>A new version of {APP_NAME} is available.</b><ul>{items}</ul>"
                    "Updating downloads it, replaces the program files and restarts the app. "
                    "Your macros and settings are not touched.")
        now = box.addButton("Update now", QMessageBox.AcceptRole)
        box.addButton("Later", QMessageBox.RejectRole)
        box.exec()
        if box.clickedButton() is not now:
            return
        if self.state != "idle":
            QMessageBox.information(self, "Update", "Stop the macro first.")
            return
        if not self._confirm_discard():
            return
        try:
            updater.start_update(r)
        except Exception as e:
            QMessageBox.warning(self, "Update", str(e))
            return
        self.dirty = False
        self.log_message("info", "Updating – Macro Studio will restart by itself.")
        QTimer.singleShot(200, QApplication.instance().quit)

    def _fill_recent(self):
        self.recent_menu.clear()
        for p in self.settings.get("recent_files", []):
            self.recent_menu.addAction(p, lambda p=p: self.open_macro(p))
        if not self.recent_menu.actions():
            a = self.recent_menu.addAction("(none)")
            a.setEnabled(False)

    def save_macro(self) -> bool:
        if not self.macro.path:
            return self.save_macro_as()
        return self._save_to(self.macro.path)

    def save_macro_as(self) -> bool:
        start = self.macro.path or os.path.join(self._macro_dir(), f"{self.macro.name}.json")
        path, _ = QFileDialog.getSaveFileName(self, "Save macro", start, "Macro files (*.json)")
        if not path:
            return False
        if not path.lower().endswith(".json"):
            path += ".json"
        return self._save_to(path)

    def _save_to(self, path) -> bool:
        if self._is_code_tab():
            self._parse_code()
        try:
            self.macro.save(path)
        except Exception as e:
            QMessageBox.critical(self, "Save failed", str(e))
            return False
        self.dirty = False
        self.settings.add_recent(path)
        self._update_title()
        self.log_message("ok", f"Saved {path} (images in {os.path.basename(self.macro.assets_dir)}/)")
        return True

    def monitor_copy(self):
        from ui_dialogs import MonitorCopyDialog
        if self._is_code_tab():
            self._parse_code()
        if not self.macro.steps:
            QMessageBox.information(self, "Copy for another monitor", "The macro is empty.")
            return
        d = MonitorCopyDialog(self.macro, self._macro_dir(), self)
        if d.exec() != QDialog.Accepted or not d.created_path:
            return
        path = d.created_path
        self.settings.add_recent(path)
        self.log_message("ok", f"Saved a copy for the other monitor: {path} ({d.changed} steps moved)")
        if QMessageBox.question(self, "Copy for another monitor",
                                f"Created {os.path.basename(path)}.\n\nOpen it now?") == QMessageBox.Yes:
            self.open_macro(path)

    def export_script(self):
        path, _ = QFileDialog.getSaveFileName(self, "Export script", f"{self.macro.name}.txt", "Text (*.txt)")
        if path:
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(to_script(self.macro.steps))

    def load_example(self):
        if self.state != "idle" or not self._confirm_discard():
            return
        steps, errs = parse_script(EXAMPLE_SCRIPT)
        m = Macro(name="example", steps=steps)
        self._set_macro(m)
        self.log_message("info", "Example loaded. Its image steps have no pictures yet – double-click them and "
                                 "use Capture to grab your own templates.")

    # ------------------------------------------------------------ playback
    def _set_state(self, state):
        self.state = state
        r = getattr(self, "remote", None)
        if r is not None:
            r.set_state(state)
        self._update_state_ui()

    def _update_state_ui(self):
        s = self.state
        dot = {"idle": (MUTED, "Idle"), "playing": (GREEN, "Playing"), "paused": (YELLOW, "Paused"),
               "stepping": (YELLOW, "Single-step (press Step)"), "recording": (RED, "Recording"),
               "training": (ACCENT, "Training a step")}[s]
        self.st_state.setText(f'<span style="color:{dot[0]}">●</span> {dot[1]}')
        busy = s != "idle"
        self.b_record.setEnabled(s in ("idle", "recording"))
        self.b_play.setEnabled(s != "recording")
        self.b_stop.setEnabled(busy)
        self.b_step.setEnabled(s in ("idle", "paused", "stepping"))
        self.b_record.setText("Stop rec." if s == "recording" else "Record")
        if s == "playing":
            self.b_play.setText("Pause")
            self.b_play.setIcon(tool_icon("pause", 34))
        else:
            self.b_play.setText("Resume" if s in ("paused", "stepping") else "Play")
            self.b_play.setIcon(tool_icon("play", 34))
        self._refresh_hotkey_labels()
        self.b_play.setEnabled(s not in ("recording", "training"))
        for a in (self.a_edit, self.a_delete, self.a_dup, self.a_toggle, self.a_up, self.a_down, self.a_paste,
                  self.a_cut, self.a_undo, self.a_redo, self.a_train):
            a.setEnabled(not busy)
        self.table.setDragEnabled(not busy)
        self.model.editable = not busy
        self.code.setReadOnly(busy)

    def _start_engine(self, start=0, step_mode=False, test_index=None, remote=False):
        """remote: started from the phone - problems go to the log (seen there) instead of a dialog on the PC."""
        if self._is_code_tab():
            self.code_timer.stop()
            self._parse_code()
            if self._code_has_errors:
                if remote:
                    self.log_message("error", "📱 Can't play: the code view has syntax errors - fix them on the PC")
                else:
                    QMessageBox.warning(self, "Cannot play", "Fix the syntax errors in the code view first.")
                return
        if not self.macro.steps:
            return
        struct = analyze(self.macro.steps)
        if test_index is None and not struct.ok:
            i, msg = sorted(struct.errors.items())[0]
            self.table.select_rows([i])
            if remote:
                self.log_message("error", f"📱 Can't play - line {i + 1}: {msg}")
            else:
                QMessageBox.warning(self, "Macro has problems", f"Line {i + 1}: {msg}\n\nFix it before playing.")
            return
        self.snap_session = None
        if test_index is None and self.settings.get("failure_snapshots", True):
            self.snap_session = snapshots.SnapshotSession(self.macro.name, self.macro.path)
        eng = PlaybackEngine(self.macro.steps, self.macro.assets_dir, self.settings.snapshot(), start=start,
                             speed=self.speed.value(), loops=self.loops.value() if test_index is None else 1,
                             step_mode=step_mode, test_index=test_index, snapshots=self.snap_session)
        eng.line_changed.connect(self._on_line)
        eng.log.connect(self.log_message)
        eng.variables_changed.connect(self._on_vars)
        eng.match_found.connect(self._on_match)
        eng.state_changed.connect(self._on_engine_state)
        eng.finished_run.connect(self._on_finished)
        self.engine = eng
        self._full_run = test_index is None and not step_mode
        self._start_guard(active=self._full_run)
        self._set_state("stepping" if step_mode else "playing")
        self.log_message("info", "▶ " + ("Testing step" if test_index is not None else
                                         f"Playing from line {start + 1}") +
                         f"  (stop: {self.settings['hotkeys'].get('stop', '').upper()})")
        if self.settings.get("minimize_on_play") and test_index is None and not step_mode:
            self._was_minimized = True
            self.showMinimized()
        eng.start()

    def play(self, start: int = 0):
        if self.state in ("recording", "training"):
            return
        if self.engine and self.state in ("paused", "stepping"):
            self.engine.resume()
            return
        if self.state != "idle":
            return
        if not self._ensure_windows(ask=True):
            return
        self._start_engine(start=max(0, start))

    def _ensure_windows(self, ask: bool) -> bool:
        """Macros that control named windows: confirm / choose which real window each name means."""
        import windows
        from models import window_names
        names = window_names(self.macro.steps)
        if not names:
            return True
        all_bound = all(windows.is_bound(n) for n in names)
        if all_bound and not (ask and self.settings.get("ask_windows", True)):
            return True
        self.hotkeys.suspended = True
        try:
            ok = WindowsDialog(names, self.settings, self).exec()
        finally:
            self.hotkeys.suspended = False
        if ok:
            self.log_message("info", "Windows: " + "   ".join(f"{n} = {windows.describe(n)}" for n in names))
        return bool(ok)

    def open_find(self, replace=False):
        if self.tabs.currentIndex() != 1:
            self.tabs.setCurrentIndex(1)
        self.findbar.open_bar(replace)

    def choose_windows(self):
        from models import window_names
        names = window_names(self.macro.steps)
        if not names:
            QMessageBox.information(self, "Choose windows", "This macro doesn't use named windows yet. Add a "
                                    "'Focus window' step (Insert » Misc) or set an image search region to Window.")
            return
        self._ensure_windows(ask=True)

    def step_line(self):
        if self.state in ("recording", "training"):
            return
        if self.engine and self.state in ("paused", "stepping", "playing"):
            self.engine.step_once()
            self._set_state("stepping")
            return
        if not self._ensure_windows(ask=False):
            return
        self._start_engine(start=max(0, self._cur_row(0)), step_mode=True)

    def test_step(self, row):
        if self.state == "idle" and self._ensure_windows(ask=False):
            self._start_engine(test_index=row)

    def auto_find_row(self, row):
        if self.state != "idle" or not (0 <= row < len(self.macro.steps)):
            return
        step = self.macro.steps[row]
        dlg = AutoFindDialog(self.macro.assets_dir, step.params, self)
        if dlg.exec() and dlg.applied:
            self.push_undo()
            step.params.update(dlg.applied)
            self.model_changed(select=[row])
            self.log_message("ok", f"L{row + 1} {dlg.summary}")
        elif dlg.report and dlg.report.best:
            b = dlg.report.best
            self.log_message("match", f"Auto-Find L{row + 1} {step.params.get('template')}: best "
                                      f"{b.confidence * 100:.1f}% @ {b.scale:.2f}x at ({b.x}, {b.y}) – {dlg.report.verdict}")

    def _play_button(self):
        """One button: Play when idle, Pause while playing, Resume when paused."""
        if self.state == "playing":
            self.toggle_pause()
        else:
            self.play()

    def toggle_pause(self):
        if self.engine and self.state in ("playing", "paused", "stepping"):
            self.engine.toggle_pause()

    def stop_all(self):
        if self.state == "recording":
            self.stop_record()
        elif self.state == "training":
            self.stop_training()
        elif self.engine:
            self.engine.stop()

    def _on_line(self, i):
        self.model.set_current(i)
        self.remote.set_line(i)
        if i >= 0:
            self.table.scrollTo(self.model.index(i, 1), QAbstractItemView.EnsureVisible)
            self.st_line.setText(f"Line {i + 1}: {describe(self.macro.steps[i])[0]}"
                                 if i < len(self.macro.steps) else "")
            if self._is_code_tab():
                self.code.current_line = i
                self.code._extra()
        else:
            self.code.current_line = -1
            self.code._extra()

    def _on_vars(self, d: dict):
        self.remote.set_vars(d)
        self.vars.setRowCount(len(d))
        for r, (k, v) in enumerate(sorted(d.items())):
            self.vars.setItem(r, 0, QTableWidgetItem(f"${k}"))
            self.vars.setItem(r, 1, QTableWidgetItem(repr(v) if isinstance(v, str) else str(v)))

    def _on_match(self, res):
        now = time.perf_counter()
        if now - self._last_flash > 0.25:
            self._last_flash = now
            try:
                flash_match(res, duration_ms=800)
            except Exception:
                pass

    def _on_engine_state(self, s):
        if self.state in ("playing", "paused", "stepping"):
            self._set_state({"running": "playing", "paused": "paused", "stepping": "stepping"}.get(s, self.state))
        g = getattr(self, "guard", None)
        if g is not None:
            if s == "running" and self._full_run:
                g.arm()
            else:
                g.disarm()

    # ------------------------------------------------------------ stop on my input
    def _start_guard(self, active: bool):
        from inputguard import OWN, InputGuard
        from hotkeys import combo_keys
        self._stop_guard()
        st = self.settings
        if not active or not (st.get("stop_on_move") or st.get("stop_on_click") or st.get("stop_on_key")):
            return
        ignore = set()
        for combo in (st.get("hotkeys") or {}).values():
            ignore |= {k.lower() for k in combo_keys(combo or "")}
        OWN.reset()
        g = InputGuard(st.get("stop_on_move"), st.get("stop_on_click"), st.get("stop_on_key"),
                       st.get("stop_move_px", 40), st.get("stop_grace_ms", 1000), ignore, self)
        g.tripped.connect(self._on_guard)
        g.start()
        if g.error:
            self.log_message("warn", f"Can't watch your mouse / keyboard: {g.error}")
        self.guard = g

    def _stop_guard(self):
        g = getattr(self, "guard", None)
        self.guard = None
        if g is not None:
            g.stop()
            g.deleteLater()

    def _own_window_at(self, x, y) -> bool:
        """Is (x, y) - physical pixels - on one of Macro Studio's own visible windows?"""
        from PySide6.QtCore import QRect
        for w in QApplication.topLevelWidgets():
            if not w.isVisible() or w.isMinimized():
                continue
            g = w.frameGeometry()
            scr = w.screen()
            dpr = scr.devicePixelRatio() if scr is not None else 1.0
            sg = scr.geometry() if scr is not None else QRect()
            # Qt geometry is in logical pixels relative to the screen's logical origin
            px = sg.x() + (g.x() - sg.x()) * dpr
            py = sg.y() + (g.y() - sg.y()) * dpr
            if px <= x < px + g.width() * dpr and py <= y < py + g.height() * dpr:
                return True
        return False

    def _on_guard(self, kind, detail, x, y):
        g = self.guard
        if g is None or self.engine is None or self.state != "playing":
            return
        if kind == "click" and self._own_window_at(x, y):
            g.refire()                      # clicking Pause / Stop / the list is not "using the computer"
            return
        what = {"move": f"you moved the mouse ({detail})", "click": f"you clicked ({detail})",
                "key": f"you pressed {detail.upper() or 'a key'}"}[kind]
        self.log_message("warn", f"✋ Stopping: {what}. (Playback ▸ Stop playback when I… to change this)")
        g.disarm()
        self.engine.stop()

    # ------------------------------------------------------------ phone remote control
    def set_remote(self, on: bool, port: int | None = None) -> bool:
        st = self.settings
        if port is not None:
            st["remote_port"] = int(port)
        st["remote_enabled"] = bool(on)
        if not st.get("remote_key"):
            st["remote_key"] = new_key()
        st.save()
        if not on:
            if self.remote.running:
                self.remote.stop()
                self.log_message("info", "📱 Remote control off")
            return True
        ok = self.remote.start(int(st.get("remote_port", DEFAULT_PORT) or DEFAULT_PORT), st["remote_key"])
        if ok:
            self._remote_sent = None
            self.remote.set_state(self.state)
            self._remote_sync()
            self.log_message("info", f"📱 Remote control on - open Playback ▸ Remote control for the link "
                                     f"(port {self.remote.port})")
        else:
            self.log_message("warn", f"📱 Remote control couldn't start: {self.remote.error}")
        return ok

    def remote_new_key(self):
        self.settings["remote_key"] = new_key()
        self.settings.save()
        if self.remote.running:
            self.set_remote(True)

    def open_remote(self):
        RemoteDialog(self, self).exec()

    def _remote_sync(self):
        """Keep the phone's copy of the macro up to date (only sent when it changed)."""
        if not self.remote.running:
            return
        name = self.macro.name if self.macro.path else "Untitled"
        text = to_script(self.macro.steps)
        if (name, text) != self._remote_sent:
            self._remote_sent = (name, text)
            self.remote.set_macro(name, text.splitlines())

    def _remote_cmd(self, cmd: str, line: int):
        """A command from the phone (delivered on the UI thread)."""
        if self.state in ("recording", "training"):
            self.log_message("warn", f"📱 Ignored '{cmd}' from the phone while {self.state}")
            return
        if cmd == "stop":
            if self.state != "idle":
                self.log_message("warn", "📱 Phone: stop")
                self._remote_pending = 0
                self.stop_all()
        elif cmd == "pause":
            if self.state == "playing" and self.engine:
                self.log_message("info", "📱 Phone: pause")
                self.engine.toggle_pause()
        elif cmd == "play":
            if self.state in ("paused", "stepping") and self.engine:
                self.log_message("info", "📱 Phone: resume")
                self.engine.resume()
            elif self.state == "idle":
                self._remote_play(1)
        elif cmd == "play_from":
            self._remote_sync()
            if not 1 <= line <= len(self.macro.steps):
                self.log_message("warn", f"📱 Phone: there is no line {line}")
            elif self.state == "idle":
                self._remote_play(line)
            elif self.engine:
                self.log_message("warn", f"📱 Phone: stop, then play from line {line}")
                self._remote_pending = line
                self.engine.stop()

    def _remote_play(self, line: int):
        if self.state != "idle":
            return
        import windows
        from models import window_names
        names = window_names(self.macro.steps)
        if names and not all(windows.is_bound(n) for n in names):
            self.log_message("error", "📱 Can't start from the phone: choose the game windows on the PC first "
                                      "(Playback ▸ Choose windows…)")
            return
        self.log_message("info", "📱 Phone: play" + (f" from line {line}" if line > 1 else ""))
        self._start_engine(start=max(0, line - 1), remote=True)

    def _on_finished(self, reason):
        self._stop_guard()
        level = "error" if reason.startswith("Error") else "warn" if reason == "Stopped" else "ok"
        self.log_message(level, f"■ {reason}")
        self.engine = None
        self.model.set_current(-1)
        self._set_state("idle")
        if self._was_minimized:
            self._was_minimized = False
            self.showNormal()
            self.activateWindow()
        full, self._full_run = self._full_run, False
        sess, self.snap_session = getattr(self, "snap_session", None), None
        if sess is not None:
            sess.close()
            if sess.total:
                n_steps = len(sess.counts)
                self.log_message("warn", f"📷 {sess.total} search{'es' if sess.total != 1 else ''} missed on "
                                         f"{n_steps} step{'s' if n_steps != 1 else ''} – snapshots saved "
                                         "(Playback » Review failure snapshots)")
        if self._remote_pending:            # the phone asked to stop and play from another line
            line, self._remote_pending = self._remote_pending, 0
            QTimer.singleShot(300, lambda n=line: self._remote_play(n))
            return
        if full and self.after_action != "none" and (reason == "Finished" or self.after_on_stop):
            QTimer.singleShot(0, lambda a=self.after_action: self._after_playback(a))
        elif sess is not None and sess.total and self.settings.get("snapshot_review_prompt", True):
            QTimer.singleShot(200, lambda d=sess.dir, n=sess.total: self._offer_snapshot_review(d, n))

    # ------------------------------------------------------------ recording
    def toggle_record(self):
        if self.state == "recording":
            self.stop_record()
        elif self.state == "idle":
            self.start_record()

    def start_record(self):
        from hotkeys import combo_keys
        if not any(self.settings.get(k, k != "record_mouse_moves") for k in
                   ("record_clicks", "record_mouse_moves", "record_scroll", "record_keys")):
            QMessageBox.information(self, "Record", "Nothing is selected to record. Use the arrow next to "
                                    "Record and tick clicks, movement, wheel or keyboard.")
            return
        ignore = set()
        for a, combo in self.settings["hotkeys"].items():
            c = parse_combo(combo)
            if c:
                ignore.add(c[1])
        self.badge = RecordingBadge(self.settings["hotkeys"].get("record", "") or "Stop")
        self.badge.stop_clicked.connect(self.stop_record)
        mapper = ScreenMapper()
        badge = self.badge
        smart = None
        if self.settings.get("smart_record") and self.settings.get("record_clicks", True):
            import smartrec
            smart = smartrec.SmartCapture(fps=float(self.settings.get("smart_fps", 8) or 8))
        self.recorder = Recorder(self.settings.snapshot(), ignore,
                                 ignore_rect_fn=lambda: [mapper.widget_physical_rect(badge)], smart=smart)
        self.recorder.event_count.connect(self.badge.set_count)
        self._set_state("recording")
        if self.settings.get("minimize_on_record", True):
            self.showMinimized()
        self.badge.show()
        self.log_message("info", f"● Recording started ({self._rec_summary()})")
        QTimer.singleShot(350, self._begin_record)

    def _begin_record(self):
        if self.state == "recording" and self.recorder and not self.recorder.recording:
            try:
                self.recorder.start()
            except Exception as e:
                self.log_message("error", f"Recording failed: {e}")
                self.stop_record()

    def stop_record(self):
        if self.state != "recording":
            return
        rec = self.recorder
        steps = rec.stop() if rec else []
        shots = rec.shots if rec else []
        self.recorder = None
        if self.badge:
            self.badge.close()
            self.badge = None
        self._set_state("idle")
        self.showNormal()
        self.activateWindow()
        converted = 0
        if rec is not None and rec.smart is not None and any("_rec_t" in s.params for s in steps):
            if rec.smart.errors:
                self.log_message("warn", "Smart Record: some screenshots failed – " + rec.smart.errors[0])
            from ui_smartrec import SmartReviewDialog
            dlg = SmartReviewDialog(steps, shots, self.macro, self.settings, self)
            if dlg.exec():
                new = dlg.result_steps()
                converted = sum(1 for a, b in zip(steps, new) if a is not b)
                steps = new
        for s in steps:
            s.params.pop("_rec_t", None)
        if steps:
            self.insert_steps(steps)
        msg = f"■ Recording finished – {len(steps)} steps added"
        if converted:
            msg += f" ({converted} click{'s' if converted != 1 else ''} turned into searches)"
        self.log_message("ok", msg)

    # ------------------------------------------------------------ failure snapshots
    def _set_setting(self, key, value):
        self.settings[key] = value
        try:
            self.settings.save()
        except Exception:
            pass

    def _offer_snapshot_review(self, folder, n):
        if self.state != "idle":
            return
        box = QMessageBox(self)
        box.setWindowTitle("Failure snapshots")
        box.setIcon(QMessageBox.Question)
        box.setText(f"<b>{n} search{'es' if n != 1 else ''} missed while the macro played.</b>")
        box.setInformativeText("Each one was saved with its screenshot and scores. Look at them now and say "
                               "whether they should have matched? (You can also do it later: Playback » Review "
                               "failure snapshots.)")
        now = box.addButton("Review now", QMessageBox.AcceptRole)
        box.addButton("Later", QMessageBox.RejectRole)
        never = box.addButton("Don't ask again", QMessageBox.DestructiveRole)
        box.exec()
        if box.clickedButton() is now:
            self.review_snapshots(folder)
        elif box.clickedButton() is never:
            self.a_snap_ask.setChecked(False)

    def review_snapshots(self, folder=None):
        if self.state != "idle":
            return
        from ui_snapshots import SnapshotReviewDialog
        SnapshotReviewDialog(self.macro, self.settings, self, folder, find_step=self._find_snapshot_step,
                             apply_fn=self._apply_trained).exec()

    def _find_snapshot_step(self, rec) -> int | None:
        """The macro step a snapshot came from (it may have moved since)."""
        steps = self.macro.steps
        key = "text" if rec.get("type") in (T.FIND_TEXT, T.IF_TEXT, T.WHEN_TEXT) else "template"
        want = rec.get("params", {}).get(key)
        i = int(rec.get("step", -1))

        def same(s):
            v = s.params.get(key)
            return s.type == rec.get("type") and (v == want or "{$" in str(v))
        if 0 <= i < len(steps) and same(steps[i]):
            return i
        hits = [k for k, s in enumerate(steps) if same(s)]
        return min(hits, key=lambda k: abs(k - i)) if hits else None

    def _apply_trained(self, row, params, labels) -> str | None:
        if self.state != "idle" or not (0 <= row < len(self.macro.steps)):
            return "The macro is busy - try again when it has stopped."
        self.push_undo()
        self.macro.steps[row].params = params
        self.model_changed(select=[row])
        self.log_message("ok", f"✦ Step {row + 1} improved from failure snapshots: " + " · ".join(labels))
        return None

    # ------------------------------------------------------------ subroutines
    def make_subroutine(self, row: int, last: int | None = None):
        """Turn the steps below a label (or a selection) into SUB ... END SUB."""
        if self.state != "idle" or self._is_code_tab():
            return
        from ui_dialogs import MakeSubDialog
        dlg = MakeSubDialog(self.macro.steps, row, last, self)
        if not dlg.exec():
            return
        new, sel = dlg.result()
        self.push_undo()
        self.macro.steps = new
        self.model_changed(select=[sel])
        self.log_message("ok", dlg.summary)

    # ------------------------------------------------------------ training
    def start_training(self, row: int):
        """Train an image / text step: you play, it watches your clicks in the step's search area."""
        if self.state != "idle" or not (0 <= row < len(self.macro.steps)):
            return
        step = self.macro.steps[row]
        if not trainer.is_trainable(step):
            QMessageBox.information(self, "Train step", "Only Find Image / If Image / Find Text / If Text steps "
                                    "can be trained.")
            return
        p = step.params
        if trainer.is_text(step):
            if not str(p.get("text", "")).strip():
                QMessageBox.information(self, "Train step", "Enter the text this step looks for first.")
                return
        elif not (p.get("template") and os.path.exists(self.macro.asset_path(p["template"]))):
            QMessageBox.information(self, "Train step", "This step has no image yet – capture one first.")
            return
        if p.get("region_mode") == "window" and not self._ensure_windows(ask=False):
            return
        try:
            area = vision.resolve_region(p)
        except Exception as e:
            QMessageBox.warning(self, "Train step", f"Can't work out the step's search area: {e}")
            return
        stop_key = self.settings["hotkeys"].get("stop", "") or self.settings["hotkeys"].get("record", "")
        box = QMessageBox(self)
        box.setWindowTitle("Train this step")
        box.setIcon(QMessageBox.Information)
        box.setText("<b>Play normally – the macro does not run.</b>")
        box.setInformativeText(
            f"• Each time you click the thing this step should find, that click is an example "
            f"(only clicks inside its search area, {area[2]}×{area[3]} at ({area[0]}, {area[1]}), count).<br>"
            "• Press <b>F6</b> when the step should find <b>nothing</b> right now (greyed out, gone, a "
            "different name…).<br>"
            f"• Press <b>{stop_key.upper() or 'Done'}</b> or the badge's Done button when you're finished.<br><br>"
            "Afterwards you confirm the examples and choose which suggested changes to keep. "
            "Your original image / text is never replaced.")
        box.setStandardButtons(QMessageBox.Ok | QMessageBox.Cancel)
        box.button(QMessageBox.Ok).setText("Start training")
        if box.exec() != QMessageBox.Ok:
            return
        self.train_badge = TrainingBadge(stop_key or "Done")
        self.train_badge.stop_clicked.connect(self.stop_training)
        mapper = ScreenMapper()
        badge = self.train_badge
        self.train_row = row
        self.train_step = step.clone()
        self.train_capture = trainer.TrainCapture(
            lambda: vision.resolve_region(p), fps=6, ignore_rect_fn=lambda: [mapper.widget_physical_rect(badge)],
            on_count=badge.counts.emit)
        self._set_state("training")
        self.showMinimized()
        badge.show()
        self.log_message("info", f"◎ Training step {row + 1} – click the target while you play, F6 = should "
                                 "find nothing")
        QTimer.singleShot(350, self._begin_training)

    def _begin_training(self):
        if self.state == "training" and self.train_capture is not None:
            try:
                self.train_capture.start()
            except Exception as e:
                self.log_message("error", f"Training failed to start: {e}")
                self.stop_training()

    def stop_training(self):
        if self.state != "training":
            return
        cap, self.train_capture = self.train_capture, None
        examples = cap.stop() if cap else []
        if self.train_badge:
            self.train_badge.close()
            self.train_badge = None
        self._set_state("idle")
        self.showNormal()
        self.activateWindow()
        if cap and cap.errors:
            self.log_message("warn", "Training: some screenshots failed – " + cap.errors[0])
        row, step = self.train_row, self.train_step
        if not examples:
            self.log_message("warn", "Training finished – no examples (clicks only count inside the step's "
                                     "search area).")
            QMessageBox.information(self, "Train step", "No examples were captured. Only clicks inside the step's "
                                    "search area count – check it with View search area in the step.")
            return
        from ui_train import TrainReviewDialog
        dlg = TrainReviewDialog(step, examples, self.macro, self.settings, self)
        if not dlg.exec():
            self.log_message("info", "Training cancelled – step unchanged.")
            return
        new = dlg.result_params()
        if new is None or not (0 <= row < len(self.macro.steps)):
            return
        self.push_undo()
        target = self.macro.steps[row]
        target.params = new
        self.model_changed(select=[row])
        picked = [c.label for c in dlg.report.changes if c.on]
        self.log_message("ok", f"✦ Step {row + 1} trained: " + " · ".join(picked))

    # ------------------------------------------------------------ hotkeys
    def _on_hotkey(self, action):
        if self.state == "training":
            if action in ("stop", "record"):
                self.stop_training()
            return
        if action == "stop":
            self.stop_all()
        elif action == "record":
            self.toggle_record()
        elif action == "play":
            self.play()
        elif action == "pause":
            self.toggle_pause()
        elif action == "step":
            self.step_line()

    def open_settings(self, *_, tab=None):
        self.hotkeys.suspended = True
        try:
            dlg = SettingsDialog(self.settings, self, tab=tab)
            if dlg.exec():
                for k, a in getattr(self, "a_stop_in", {}).items():
                    a.blockSignals(True)
                    a.setChecked(bool(self.settings.get(k, False)))
                    a.blockSignals(False)
                self.hotkeys.set_bindings(self.settings["hotkeys"])
                self.st_hot.setText(self._hotkey_summary())
                self._refresh_hotkey_labels()
                self.log_message("info", "Settings saved. Hotkeys: " + self._hotkey_summary())
        finally:
            self.hotkeys.suspended = False

    # ------------------------------------------------------------ misc
    def show_syntax(self):
        dlg = QMessageBox(self)
        dlg.setWindowTitle("Code View syntax")
        dlg.setText("<b>One step per line.</b> Indentation is automatic. Edit freely – valid code updates the "
                    "list view instantly.")
        dlg.setDetailedText(DSL_HELP)
        lab = QPlainTextEdit(DSL_HELP)
        lab.setReadOnly(True)
        lab.setFont(mono_font(9))
        lab.setMinimumSize(860, 420)
        dlg.layout().addWidget(lab, dlg.layout().rowCount(), 0, 1, dlg.layout().columnCount())
        dlg.exec()

    def about(self):
        QMessageBox.about(self, f"About {APP_NAME}",
                          f"<h3>{APP_NAME} {APP_VERSION}</h3>"
                          "<p>Macro recorder &amp; visual automation – PySide6, OpenCV, mss, pynput, "
                          "pydirectinput.</p><p>Emergency stop: <b>"
                          f"{self.settings['hotkeys'].get('stop', '').upper()}</b></p>")

    def closeEvent(self, e):
        if self.state == "recording":
            self.stop_record()
        if self.state == "training":
            if self.train_capture:
                self.train_capture.stop()
                self.train_capture = None
            if self.train_badge:
                self.train_badge.close()
                self.train_badge = None
            self._set_state("idle")
        if self.engine:
            self.engine.stop()
            self.engine.wait(2000)
        if not self._confirm_discard():
            e.ignore()
            return
        self.hotkeys.stop()
        self.remote.stop()
        self.settings.save()
        e.accept()


class _UpdateWorker(QThread):
    result = Signal(object)        # updater.UpdateInfo or Exception

    def run(self):
        try:
            self.result.emit(updater.check())
        except Exception as e:  # noqa: BLE001
            self.result.emit(e)
