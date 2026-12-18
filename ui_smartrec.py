"""
ui_smartrec.py - the review window shown after a Smart Record.

Every recorded click is listed with the screen snapshots taken up to 2 s before it. Each click can stay a plain
click, or become an image search (a box cut from one of the snapshots: detected shape, same-colour area or a
size you pick / draw) or a text search (the words OCR read under the click, in a suggested area). Playback
options per click: where to search, which button, hover first or click right away, how long to wait and what
to do when it isn't found (default for all clicks chosen at the bottom).
"""
from __future__ import annotations

import threading
from dataclasses import dataclass, field

import cv2
import numpy as np
from PySide6.QtCore import QObject, QPointF, QRect, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QIcon, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (QAbstractItemView, QButtonGroup, QCheckBox, QComboBox, QDialog, QDoubleSpinBox,
                               QFrame, QGridLayout, QGroupBox, QHBoxLayout, QLabel, QLineEdit, QListWidget,
                               QListWidgetItem, QMessageBox, QPushButton, QRadioButton, QScrollArea, QSpinBox,
                               QStackedWidget, QToolButton, QVBoxLayout, QWidget)

import smartrec
import vision
from models import Step, T, default_params, window_names
from snipper import bgr_to_qimage

HOVER_DEFAULT_MS = 150
WAIT_DEFAULT_S = 10.0
AROUND_DEFAULT = 200


@dataclass
class Choice:
    """What one recorded click becomes."""
    index: int                      # position of the click step in the recorded steps
    step: Step
    shot: smartrec.ClickShot | None
    mode: str = "click"             # click | image | text
    snap: int = -1                  # snapshot shown / used for the image
    cands: list = field(default_factory=list)     # shape candidates for the current snapshot [(name, rect)]
    rect_name: str = ""
    rect: tuple | None = None       # image box in crop pixels
    text: str = ""
    text_rect: tuple | None = None  # words box in crop pixels
    text_state: str = "pending"     # pending | reading | done | none | error
    text_error: str = ""
    similarity: int = 80
    lookalikes: bool = True
    area: str = "monitor"           # monitor | around | window | desktop | textarea
    around: int = AROUND_DEFAULT
    window: str = ""
    button: str = "left"            # left | right | middle | double
    hover_ms: int = HOVER_DEFAULT_MS
    timeout_s: float = WAIT_DEFAULT_S
    on_fail: str = "default"        # default | click | stop | continue
    unique: tuple | None = None     # (look-alikes on screen, best is this spot)

    @property
    def pt(self) -> tuple:
        return int(self.step.params.get("x") or 0), int(self.step.params.get("y") or 0)

    def snap_obj(self):
        if not self.shot or not self.shot.snaps:
            return None
        return self.shot.snaps[self.snap]

    def click_in_crop(self) -> tuple:
        s = self.snap_obj()
        x, y = self.pt
        return (x - s.rect[0], y - s.rect[1]) if s else (0, 0)

    def summary(self) -> str:
        if self.mode == "image":
            return "→ image search" + (f" ({self.rect[2]}×{self.rect[3]})" if self.rect else "")
        if self.mode == "text":
            return f"→ text “{self.text}”" if self.text else "→ text search"
        return "click at the recorded spot"


# --------------------------------------------------------------------------- #
#  The big snapshot view: shows the snapshot, the click point, the box - drag to draw your own box
# --------------------------------------------------------------------------- #
class SnapView(QWidget):
    rect_drawn = Signal(tuple)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumSize(440, 440)
        self.setMouseTracking(True)
        self.setCursor(Qt.CrossCursor)
        self.img = None
        self.pix = None
        self.click = None
        self.box = None
        self.text_box = None
        self.box_color = QColor("#39ff88")
        self.area_box = None
        self._drag = None
        self._cur = None

    def set_image(self, img, click, box=None, text_box=None, color="#39ff88"):
        self.img = img
        self.pix = QPixmap.fromImage(bgr_to_qimage(img)) if img is not None else None
        self.click, self.box, self.text_box = click, box, text_box
        self.box_color = QColor(color)
        self.area_box = None
        self.update()

    def set_area(self, r):
        """The search area (crop pixels, may reach past the picture), drawn as a dotted outline."""
        self.area_box = r
        self.update()

    def _geom(self):
        if self.pix is None:
            return 1.0, 0.0, 0.0
        w, h = self.pix.width(), self.pix.height()
        s = min(self.width() / w, self.height() / h, 2.0)
        return s, (self.width() - w * s) / 2, (self.height() - h * s) / 2

    def _to_img(self, pos):
        s, ox, oy = self._geom()
        return (pos.x() - ox) / s, (pos.y() - oy) / s

    def paintEvent(self, _):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor("#0d1015"))
        if self.pix is None:
            p.setPen(QColor("#9aa4b2"))
            p.drawText(self.rect(), Qt.AlignCenter, "No snapshot for this click")
            return
        s, ox, oy = self._geom()
        p.setRenderHint(QPainter.SmoothPixmapTransform, s < 1.0)
        p.drawPixmap(QRectF(ox, oy, self.pix.width() * s, self.pix.height() * s), self.pix,
                     QRectF(self.pix.rect()))

        def r2v(r):
            return QRectF(ox + r[0] * s, oy + r[1] * s, r[2] * s, r[3] * s)
        if self.area_box:
            p.setPen(QPen(QColor("#ffcc4d"), 1.5, Qt.DotLine))
            p.setBrush(Qt.NoBrush)
            p.drawRect(r2v(self.area_box))
        if self.text_box:
            p.setPen(QPen(QColor("#4aa3ff"), 2, Qt.DashLine))
            p.setBrush(Qt.NoBrush)
            p.drawRect(r2v(self.text_box))
        if self.box:
            p.setPen(QPen(self.box_color, 2))
            p.setBrush(Qt.NoBrush)
            p.drawRect(r2v(self.box))
        if self._drag and self._cur:
            (x0, y0), (x1, y1) = self._drag, self._cur
            p.setPen(QPen(QColor("#ffcc4d"), 2, Qt.DashLine))
            p.drawRect(r2v((min(x0, x1), min(y0, y1), abs(x1 - x0), abs(y1 - y0))))
        if self.click:
            cx, cy = ox + self.click[0] * s, oy + self.click[1] * s
            p.setPen(QPen(QColor(0, 0, 0, 200), 4))
            p.drawLine(QPointF(cx - 9, cy), QPointF(cx + 9, cy))
            p.drawLine(QPointF(cx, cy - 9), QPointF(cx, cy + 9))
            p.setPen(QPen(QColor("#ff5c5c"), 2))
            p.drawLine(QPointF(cx - 9, cy), QPointF(cx + 9, cy))
            p.drawLine(QPointF(cx, cy - 9), QPointF(cx, cy + 9))

    def mousePressEvent(self, e):
        if self.pix is not None and e.button() == Qt.LeftButton:
            self._drag = self._to_img(e.position())
            self._cur = self._drag

    def mouseMoveEvent(self, e):
        if self._drag:
            self._cur = self._to_img(e.position())
            self.update()

    def mouseReleaseEvent(self, e):
        if not self._drag:
            return
        (x0, y0), (x1, y1) = self._drag, self._to_img(e.position())
        self._drag = self._cur = None
        h, w = self.img.shape[:2]
        x0, x1 = sorted((max(0, min(w, x0)), max(0, min(w, x1))))
        y0, y1 = sorted((max(0, min(h, y0)), max(0, min(h, y1))))
        if x1 - x0 >= 6 and y1 - y0 >= 6:
            self.rect_drawn.emit((int(x0), int(y0), int(x1 - x0), int(y1 - y0)))
        self.update()


def thumb(img, click=None, size=64, around=110) -> QIcon:
    """A small picture of the area around the click."""
    if img is None:
        return QIcon()
    h, w = img.shape[:2]
    cx, cy = click if click else (w // 2, h // 2)
    x0, y0 = int(max(0, min(w - around, cx - around // 2))), int(max(0, min(h - around, cy - around // 2)))
    sub = img[y0:y0 + around, x0:x0 + around]
    pm = QPixmap.fromImage(bgr_to_qimage(sub)).scaled(size, size, Qt.KeepAspectRatio, Qt.SmoothTransformation)
    return QIcon(pm)


class _TextWorker(QObject):
    done = Signal(int, object, str)          # choice index, TextGuess | None, error


# --------------------------------------------------------------------------- #
#  The review window
# --------------------------------------------------------------------------- #
class SmartReviewDialog(QDialog):
    def __init__(self, steps: list[Step], shots: list, macro, settings, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Smart Record – choose what each click becomes")
        self.resize(1180, 820)
        self.steps = steps
        self.macro = macro
        self.settings = settings
        self.choices: list[Choice] = []
        used: set = set()
        for i, s in enumerate(steps):
            if s.type == T.MOUSE and "_rec_t" in s.params:
                shot = smartrec.match_shot(shots, s.params["_rec_t"], s.params.get("x") or 0,
                                           s.params.get("y") or 0, used)
                c = Choice(i, s, shot)
                c.button = "double" if s.params.get("action") == "double" else s.params.get("button", "left")
                if shot and shot.snaps:
                    at = [k for k, sn in enumerate(shot.snaps) if sn.label == "at click"]
                    c.snap = at[-1] if at else len(shot.snaps) - 1
                self.choices.append(c)
        self.cur: Choice | None = None
        self._loading = False
        self._known_windows = window_names(macro.steps) if macro is not None else []
        self._build()
        self._worker = _TextWorker()
        self._worker.done.connect(self._text_done)
        self._stop = threading.Event()
        self._queue_lock = threading.Lock()
        self._queue = [k for k, c in enumerate(self.choices) if c.shot and c.shot.snaps]
        self._thread = threading.Thread(target=self._read_texts, daemon=True)
        self._thread.start()
        if self.choices:
            self.list.setCurrentRow(0)

    # ---- layout -----------------------------------------------------------
    def _build(self):
        root = QVBoxLayout(self)
        intro = QLabel("Pick what each recorded click should do when the macro plays. <b>Image search</b> finds "
                       "the thing you clicked even if it moved; <b>text search</b> finds the words; <b>click</b> "
                       "keeps the exact recorded spot. Drag on the picture to draw your own box.")
        intro.setWordWrap(True)
        intro.setStyleSheet("color:#9aa4b2;")
        root.addWidget(intro)
        body = QHBoxLayout()
        root.addLayout(body, 1)

        self.list = QListWidget()
        self.list.setIconSize(QSize(56, 56))
        self.list.setFixedWidth(290)
        self.list.setSelectionMode(QAbstractItemView.SingleSelection)
        for k, c in enumerate(self.choices):
            it = QListWidgetItem()
            if c.snap_obj() is not None:
                it.setIcon(thumb(c.snap_obj().img, c.click_in_crop()))
            self.list.addItem(it)
            self._refresh_item(k)
        self.list.currentRowChanged.connect(self._select)
        body.addWidget(self.list)

        right = QVBoxLayout()
        body.addLayout(right, 1)
        self.head = QLabel()
        self.head.setStyleSheet("font-weight:600; font-size:13px;")
        right.addWidget(self.head)
        mode_row = QHBoxLayout()
        self.m_click = QRadioButton("Click the recorded spot")
        self.m_image = QRadioButton("Image search")
        self.m_text = QRadioButton("Text search (OCR)")
        self.mode_grp = QButtonGroup(self)
        for r in (self.m_click, self.m_image, self.m_text):
            self.mode_grp.addButton(r)
            mode_row.addWidget(r)
            r.toggled.connect(self._mode_changed)
        mode_row.addStretch(1)
        right.addLayout(mode_row)

        mid = QHBoxLayout()
        right.addLayout(mid, 1)
        left_col = QVBoxLayout()
        mid.addLayout(left_col, 1)
        self.view = SnapView()
        self.view.rect_drawn.connect(self._drawn)
        left_col.addWidget(self.view, 1)
        self.strip_box = QWidget()
        self.strip = QHBoxLayout(self.strip_box)
        self.strip.setContentsMargins(0, 0, 0, 0)
        self.strip.setSpacing(4)
        sa = QScrollArea()
        sa.setWidget(self.strip_box)
        sa.setWidgetResizable(True)
        sa.setFixedHeight(112)
        sa.setFrameShape(QFrame.NoFrame)
        left_col.addWidget(QLabel("Snapshots before the click (pick the one that shows it the way the macro will see "
                                  "it - e.g. before the mouse made it light up):"))
        left_col.addWidget(sa)
        self.snap_grp = QButtonGroup(self)
        self.snap_grp.setExclusive(True)

        side = QVBoxLayout()
        mid.addLayout(side)
        self.pages = QStackedWidget()
        self.pages.setFixedWidth(360)
        side.addWidget(self.pages)
        # page 0: click
        p0 = QWidget()
        v0 = QVBoxLayout(p0)
        self.click_info = QLabel()
        self.click_info.setWordWrap(True)
        v0.addWidget(self.click_info)
        v0.addStretch(1)
        self.pages.addWidget(p0)
        # page 1: image
        p1 = QWidget()
        v1 = QVBoxLayout(p1)
        v1.setContentsMargins(0, 0, 0, 0)
        v1.addWidget(QLabel("<b>Box to look for</b>"))
        self.cand_box = QWidget()
        self.cand_lay = QGridLayout(self.cand_box)
        self.cand_lay.setContentsMargins(0, 0, 0, 0)
        self.cand_lay.setSpacing(4)
        self.cand_grp = QButtonGroup(self)
        v1.addWidget(self.cand_box)
        self.tpl_prev = QLabel()
        self.tpl_prev.setFixedHeight(120)
        self.tpl_prev.setAlignment(Qt.AlignCenter)
        self.tpl_prev.setStyleSheet("background:#0d1015; border:1px solid #2c333f; border-radius:6px;")
        v1.addWidget(self.tpl_prev)
        self.tpl_info = QLabel()
        self.tpl_info.setWordWrap(True)
        v1.addWidget(self.tpl_info)
        v1.addStretch(1)
        self.pages.addWidget(p1)
        # page 2: text
        p2 = QWidget()
        g2 = QGridLayout(p2)
        g2.setContentsMargins(0, 0, 0, 0)
        self.text_status = QLabel()
        self.text_status.setWordWrap(True)
        g2.addWidget(self.text_status, 0, 0, 1, 2)
        g2.addWidget(QLabel("Text"), 1, 0)
        self.text_edit = QLineEdit()
        self.text_edit.textEdited.connect(self._text_edited)
        g2.addWidget(self.text_edit, 1, 1)
        g2.addWidget(QLabel("Similar"), 2, 0)
        self.sim = QSpinBox()
        self.sim.setRange(50, 100)
        self.sim.setSuffix(" %")
        self.sim.setToolTip("How close the read text must be: 80% lets one letter in five be misread")
        self.sim.valueChanged.connect(self._opt_changed)
        g2.addWidget(self.sim, 2, 1)
        self.look = QCheckBox("Allow look-alikes (O/0, l/1/I, S/5)")
        self.look.toggled.connect(self._opt_changed)
        g2.addWidget(self.look, 3, 0, 1, 2)
        self.reread = QPushButton("Read this snapshot again")
        self.reread.clicked.connect(self._reread)
        g2.addWidget(self.reread, 4, 0, 1, 2)
        g2.setRowStretch(5, 1)
        self.pages.addWidget(p2)

        # playback options
        self.play_box = QGroupBox("When the macro plays")
        pg = QGridLayout(self.play_box)
        pg.addWidget(QLabel("Search in"), 0, 0)
        self.area = QComboBox()
        self.area.currentIndexChanged.connect(self._area_changed)
        pg.addWidget(self.area, 0, 1, 1, 2)
        self.around = QSpinBox()
        self.around.setRange(20, 3000)
        self.around.setPrefix("± ")
        self.around.setSuffix(" px")
        self.around.valueChanged.connect(self._opt_changed)
        pg.addWidget(self.around, 1, 1)
        self.win = QComboBox()
        self.win.setEditable(True)
        self.win.addItems(self._known_windows)
        self.win.lineEdit().setPlaceholderText("window name, e.g. Storm")
        self.win.editTextChanged.connect(self._opt_changed)
        pg.addWidget(self.win, 1, 2)
        self.area_info = QLabel()
        self.area_info.setStyleSheet("color:#9aa4b2;")
        pg.addWidget(self.area_info, 7, 0, 1, 3)
        pg.addWidget(QLabel("Then"), 2, 0)
        self.btn = QComboBox()
        for v, t in (("left", "Left click it"), ("right", "Right click it"), ("middle", "Middle click it"),
                     ("double", "Double click it")):
            self.btn.addItem(t, v)
        self.btn.currentIndexChanged.connect(self._opt_changed)
        pg.addWidget(self.btn, 2, 1, 1, 2)
        pg.addWidget(QLabel("Click style"), 3, 0)
        self.style = QComboBox()
        self.style.addItem("Hover on it, then click", "hover")
        self.style.addItem("Click right away", "now")
        self.style.setToolTip("Hover first: rests the mouse on it before clicking. Games can ignore a click that "
                              "arrives right after the mouse jumps, or only light a button up while hovered.")
        self.style.currentIndexChanged.connect(self._opt_changed)
        pg.addWidget(self.style, 3, 1)
        self.hover = QSpinBox()
        self.hover.setRange(20, 5000)
        self.hover.setSuffix(" ms")
        self.hover.valueChanged.connect(self._opt_changed)
        pg.addWidget(self.hover, 3, 2)
        pg.addWidget(QLabel("Wait up to"), 4, 0)
        self.wait = QDoubleSpinBox()
        self.wait.setRange(0, 3600)
        self.wait.setDecimals(1)
        self.wait.setSuffix(" s")
        self.wait.setSpecialValueText("look once")
        self.wait.valueChanged.connect(self._opt_changed)
        pg.addWidget(self.wait, 4, 1)
        pg.addWidget(QLabel("If not found"), 5, 0)
        self.fail = QComboBox()
        self.fail.addItem("Use the choice at the bottom", "default")
        self.fail.addItem("Click the recorded spot instead", "click")
        self.fail.addItem("Stop the macro", "stop")
        self.fail.addItem("Skip this click, carry on", "continue")
        self.fail.currentIndexChanged.connect(self._opt_changed)
        pg.addWidget(self.fail, 5, 1, 1, 2)
        self.view_area = QPushButton("View search area")
        self.view_area.setToolTip("Outline on screen where this step will search")
        self.view_area.clicked.connect(self._view_area)
        pg.addWidget(self.view_area, 6, 1, 1, 2)
        side.addWidget(self.play_box)

        # bottom: the default for "not found", bulk buttons
        fb = QGroupBox("When a search finds nothing during playback (every click set to “Use the choice at the "
                       "bottom”)")
        fl = QHBoxLayout(fb)
        self.d_click = QRadioButton("Click the recorded spot instead")
        self.d_stop = QRadioButton("Stop the macro")
        self.d_skip = QRadioButton("Skip the click, carry on")
        self.def_grp = QButtonGroup(self)
        for r in (self.d_click, self.d_stop, self.d_skip):
            self.def_grp.addButton(r)
            fl.addWidget(r)
        fl.addStretch(1)
        root.addWidget(fb)
        self.fail_box = fb

        bb = QHBoxLayout()
        b_all_img = QPushButton("Make every click an image search")
        b_all_img.clicked.connect(lambda: self._bulk("image"))
        b_all_click = QPushButton("Keep every click as recorded")
        b_all_click.clicked.connect(lambda: self._bulk("click"))
        self.b_copy = QPushButton("Use these playback settings for all")
        self.b_copy.setToolTip("Copy 'Search in' (kind), click style, hover time, wait and 'if not found' to every "
                               "image / text search")
        self.b_copy.clicked.connect(self._copy_all)
        bb.addWidget(b_all_img)
        bb.addWidget(b_all_click)
        bb.addWidget(self.b_copy)
        bb.addStretch(1)
        cancel = QPushButton("Keep all as plain clicks")
        cancel.setToolTip("Close without converting anything - the recording is kept as plain clicks")
        cancel.clicked.connect(self.reject)
        ok = QPushButton("Finish")
        ok.setDefault(True)
        ok.clicked.connect(self._finish)
        bb.addWidget(cancel)
        bb.addWidget(ok)
        root.addLayout(bb)

    # ---- list -------------------------------------------------------------
    def _refresh_item(self, k):
        c = self.choices[k]
        x, y = c.pt
        what = {"double": "Double click", "right": "Right click", "middle": "Middle click"}.get(c.button,
                                                                                               "Left click")
        it = self.list.item(k)
        it.setText(f"#{k + 1}  {what} at ({x}, {y})\n{c.summary()}")

    def _select(self, row):
        if row < 0 or row >= len(self.choices):
            return
        self.cur = self.choices[row]
        with self._queue_lock:                       # read this one's text next
            if row in self._queue:
                self._queue.remove(row)
                self._queue.insert(0, row)
        self._load()

    def _load(self):
        c = self.cur
        self._loading = True
        try:
            x, y = c.pt
            n = self.choices.index(c) + 1
            self.head.setText(f"Click {n} of {len(self.choices)}  ·  recorded at ({x}, {y})")
            has = c.snap_obj() is not None
            self.m_image.setEnabled(has)
            self.m_text.setEnabled(has)
            {"click": self.m_click, "image": self.m_image, "text": self.m_text}[c.mode].setChecked(True)
            self._fill_strip()
            self._fill_cands()
            self._fill_text()
            self._fill_play()
            self.click_info.setText(
                f"Plays back exactly as recorded: {c.button} click at ({x}, {y}).<br><br>"
                + ("Tip: if the button can move or the window can be somewhere else next time, choose "
                   "<b>Image search</b> or <b>Text search</b>." if has else
                   "No snapshots were taken for this click (the screen couldn't be captured)."))
        finally:
            self._loading = False
        self._show()

    def _fill_strip(self):
        c = self.cur
        for b in self.snap_grp.buttons():
            self.snap_grp.removeButton(b)
            b.deleteLater()
        while self.strip.count():
            it = self.strip.takeAt(0)
            if it.widget():
                it.widget().deleteLater()
        if not c.shot:
            return
        for k, sn in enumerate(c.shot.snaps):
            b = QToolButton()
            b.setCheckable(True)
            b.setIcon(thumb(sn.img, (c.pt[0] - sn.rect[0], c.pt[1] - sn.rect[1])))
            b.setIconSize(QSize(72, 72))
            b.setText(sn.label)
            b.setToolButtonStyle(Qt.ToolButtonTextUnderIcon)
            b.setChecked(k == c.snap)
            b.clicked.connect(lambda _=False, kk=k: self._pick_snap(kk))
            self.snap_grp.addButton(b)
            self.strip.addWidget(b)
        self.strip.addStretch(1)

    def _pick_snap(self, k):
        c = self.cur
        if c.snap == k:
            return
        old = c.rect_name
        c.snap = k
        for i, b in enumerate(self.snap_grp.buttons()):
            b.setChecked(i == k)
        c.cands = []
        c.unique = None
        if old == "Your box" and c.rect:
            pass                                     # keep a drawn box where it is
        else:
            c.rect = None
        self._fill_cands(keep=old)
        self._show()

    def _fill_cands(self, keep=None):
        c = self.cur
        for b in self.cand_grp.buttons():
            self.cand_grp.removeButton(b)
            b.deleteLater()
        sn = c.snap_obj()
        if sn is None:
            return
        if not c.cands:
            cx, cy = c.click_in_crop()
            c.cands = smartrec.shape_candidates(sn.img, cx, cy)
        names = [n for n, _ in c.cands]
        if c.rect is None:
            pick = keep if keep in names else names[0]
            c.rect_name, c.rect = pick, dict(c.cands)[pick]
        for k, (name, r) in enumerate(c.cands + ([("Your box", c.rect)] if c.rect_name == "Your box" else [])):
            b = QToolButton()
            b.setCheckable(True)
            b.setText(f"{name}\n{r[2]}×{r[3]}")
            b.setToolButtonStyle(Qt.ToolButtonTextOnly)
            b.setMinimumWidth(112)
            b.setChecked(name == c.rect_name)
            b.clicked.connect(lambda _=False, nm=name, rr=r: self._pick_rect(nm, rr))
            self.cand_grp.addButton(b)
            self.cand_lay.addWidget(b, k // 3, k % 3)

    def _pick_rect(self, name, r):
        c = self.cur
        c.rect_name, c.rect = name, tuple(r)
        c.unique = None
        if c.mode != "image":
            self.m_image.setChecked(True)
        self._show()

    def _drawn(self, r):
        c = self.cur
        if c.snap_obj() is None:
            return
        c.rect_name, c.rect = "Your box", tuple(r)
        c.unique = None
        if c.mode != "image":
            self.m_image.setChecked(True)
        self._fill_cands()
        self._show()

    def _fill_text(self):
        c = self.cur
        self.text_edit.setText(c.text)
        self.sim.setValue(c.similarity)
        self.look.setChecked(c.lookalikes)
        st = {"pending": "Reading the text under the click…", "reading": "Reading the text under the click…",
              "done": "Read under the click (edit it if a letter is wrong):",
              "none": "No text found under this click - type the words yourself, or use an image search.",
              "error": f"OCR isn't available: {c.text_error}"}[c.text_state]
        self.text_status.setText(st)

    def _fill_play(self):
        c = self.cur
        self.area.blockSignals(True)
        self.area.clear()
        mon_i = self._monitor_index(c)
        self.area.addItem(f"Monitor {mon_i} (where it was clicked)", "monitor")
        if c.mode == "text" and c.text_rect:
            self.area.addItem("Suggested area around the text", "textarea")
        self.area.addItem("Area around the click", "around")
        self.area.addItem("A named window", "window")
        self.area.addItem("The whole desktop", "desktop")
        i = self.area.findData(c.area)
        self.area.setCurrentIndex(max(0, i))
        if i < 0:
            c.area = self.area.currentData()
        self.area.blockSignals(False)
        self.around.setValue(c.around)
        self.win.setEditText(c.window)
        self.btn.setCurrentIndex(max(0, self.btn.findData(c.button)))
        self.style.setCurrentIndex(0 if c.hover_ms > 0 else 1)
        self.hover.setValue(c.hover_ms if c.hover_ms > 0 else HOVER_DEFAULT_MS)
        self.wait.setValue(c.timeout_s)
        self.fail.setCurrentIndex(max(0, self.fail.findData(c.on_fail)))
        self._area_vis()

    def _area_vis(self):
        a = self.area.currentData()
        self.around.setVisible(a == "around")
        self.win.setVisible(a == "window")
        self.hover.setEnabled(self.style.currentData() == "hover")
        c = self.cur
        if c is None:
            return
        p = self._region_params(c)
        sn = c.snap_obj()
        if p["region_mode"] == "region":
            x, y, w, h = p["region"]
            self.area_info.setText(f"Searches {w}×{h} px at ({x}, {y}) - dotted yellow on the picture")
            if sn is not None:
                self.view.set_area((x - sn.rect[0], y - sn.rect[1], w, h))
        else:
            self.area_info.setText({"monitor": "Searches the whole monitor: finds it wherever it moved there",
                                    "window": "Searches inside that window, wherever it is placed",
                                    "desktop": "Searches every monitor (slowest)"}.get(p["region_mode"], ""))
            self.view.set_area(None)

    # ---- changes ----------------------------------------------------------
    def _mode_changed(self, on):
        if self._loading or not on or self.cur is None:
            return
        c = self.cur
        c.mode = "image" if self.m_image.isChecked() else "text" if self.m_text.isChecked() else "click"
        if c.mode == "text" and c.text_rect and c.area == "monitor":
            c.area = "textarea"                      # the suggested area is the better default for text
        self._loading = True
        try:
            self._fill_play()
        finally:
            self._loading = False
        self._show()

    def _area_changed(self):
        if self._loading or self.cur is None:
            return
        self.cur.area = self.area.currentData()
        self._area_vis()

    def _opt_changed(self, *_):
        if self._loading or self.cur is None:
            return
        c = self.cur
        c.around = self.around.value()
        c.window = self.win.currentText().strip()
        c.button = self.btn.currentData()
        c.hover_ms = self.hover.value() if self.style.currentData() == "hover" else 0
        c.timeout_s = self.wait.value()
        c.on_fail = self.fail.currentData()
        c.similarity = self.sim.value()
        c.lookalikes = self.look.isChecked()
        self._area_vis()

    def _text_edited(self, t):
        if self.cur is not None:
            self.cur.text = t.strip()
            if self.cur.mode != "text" and self.cur.text:
                self.m_text.setChecked(True)
            self._refresh_item(self.choices.index(self.cur))

    # ---- show -------------------------------------------------------------
    def _show(self):
        c = self.cur
        if c is None:
            return
        self.pages.setCurrentIndex({"click": 0, "image": 1, "text": 2}[c.mode])
        self.play_box.setVisible(c.mode != "click")
        sn = c.snap_obj()
        if sn is None:
            self.view.set_image(None, None)
        elif c.mode == "image":
            self.view.set_image(sn.img, c.click_in_crop(), c.rect, None)
        elif c.mode == "text":
            self.view.set_image(sn.img, c.click_in_crop(), None, c.text_rect)
        else:
            self.view.set_image(sn.img, c.click_in_crop(), None, None)
        if c.mode != "click":
            self._area_vis()
        if c.mode == "image" and sn is not None and c.rect:
            x, y, w, h = c.rect
            tpl = sn.img[y:y + h, x:x + w]
            pm = QPixmap.fromImage(bgr_to_qimage(tpl))
            if pm.width() > 330 or pm.height() > 110 or (pm.width() < 60 and pm.height() < 40):
                pm = pm.scaled(330, 110, Qt.KeepAspectRatio, Qt.SmoothTransformation)
            self.tpl_prev.setPixmap(pm)
            if c.unique is None:
                frame = c.shot.frame()
                mon = c.shot.mon_rect
                c.unique = smartrec.uniqueness(frame, tpl, (sn.rect[0] - mon[0] + x, sn.rect[1] - mon[1] + y))
            n, here = c.unique
            if c.shot.frame() is None:
                u = "Couldn't check how unique it is."
            elif n <= 1 and here:
                u = "<span style='color:#5fd4a0'>✓ Only this spot on the screen looks like it.</span>"
            elif n == 0:
                u = ("<span style='color:#ffcc4d'>This box changed between the snapshot and the click - "
                     "fine if that's the look you want the macro to wait for.</span>")
            else:
                u = (f"<span style='color:#ffcc4d'>⚠ {n} places on the screen look like this - the macro may "
                     f"click another one. Pick a bigger box, or narrow ‘Search in’.</span>")
            self.tpl_info.setText(f"{c.rect_name}: {w}×{h} px. {u}<br><span style='color:#9aa4b2'>The click "
                                  f"lands where you clicked inside the box.</span>")
        self._refresh_item(self.choices.index(c))

    # ---- OCR in the background -------------------------------------------
    def _read_texts(self):
        eng = self.settings.get("ocr_engine", "auto")
        cmd = self.settings.get("tesseract_cmd", "")
        while not self._stop.is_set():
            with self._queue_lock:
                if not self._queue:
                    return
                k = self._queue.pop(0)
            c = self.choices[k]
            sn = c.snap_obj()
            if sn is None:
                continue
            cx, cy = c.click_in_crop()
            try:
                shapes = smartrec.shape_candidates(sn.img, cx, cy)
                g = smartrec.text_at(sn.img, cx, cy, eng, cmd, shapes=shapes)
                self._worker.done.emit(k, (g, c.snap), "")
            except Exception as e:                    # no OCR engine installed ...
                self._worker.done.emit(k, None, str(e).splitlines()[0][:160] if str(e) else type(e).__name__)
                with self._queue_lock:                # the others would fail the same way
                    for j in self._queue:
                        self.choices[j].text_state = "error"
                        self.choices[j].text_error = "see the first click"
                    self._queue.clear()

    def _text_done(self, k, res, err):
        c = self.choices[k]
        if err:
            c.text_state, c.text_error = "error", err
        else:
            g, snap = res
            if g is None:
                c.text_state = "none"
            else:
                c.text_state = "done"
                if not c.text:
                    c.text = g.text
                c.text_rect = g.rect                 # every snapshot of a click covers the same screen area
        if k < self.list.count():
            self.list.item(k).setToolTip(f"Text under the click: {c.text}" if c.text else "")
        if c is self.cur:
            self._loading = True
            try:
                self._fill_text()
                self._fill_play()
            finally:
                self._loading = False
            self._show()

    def _reread(self):
        c = self.cur
        if c is None or c.snap_obj() is None:
            return
        c.text = ""
        c.text_state = "reading"
        self._fill_text()
        k = self.choices.index(c)
        with self._queue_lock:
            self._queue.insert(0, k)
            alive = self._thread.is_alive()
        if not alive:
            self._thread = threading.Thread(target=self._read_texts, daemon=True)
            self._thread.start()

    # ---- bulk -------------------------------------------------------------
    def _bulk(self, mode):
        for c in self.choices:
            if mode == "image" and c.snap_obj() is None:
                continue
            c.mode = mode
            if mode == "image" and c.rect is None:
                sn = c.snap_obj()
                cx, cy = c.click_in_crop()
                c.cands = c.cands or smartrec.shape_candidates(sn.img, cx, cy)
                c.rect_name, c.rect = c.cands[0]
        for k in range(len(self.choices)):
            self._refresh_item(k)
        if self.cur:
            self._load()

    def _copy_all(self):
        s = self.cur
        if s is None:
            return
        for c in self.choices:
            if c is s:
                continue
            if s.area in ("monitor", "around", "window", "desktop") or (s.area == "textarea" and c.mode == "text"):
                c.area = s.area
            c.around, c.window = s.around, s.window
            c.hover_ms, c.timeout_s, c.on_fail = s.hover_ms, s.timeout_s, s.on_fail
        self.b_copy.setText("Copied ✓ - use these playback settings for all")

    def _view_area(self):
        c = self.cur
        if c is None:
            return
        from snipper import HighlightOverlay
        p = self._region_params(c)
        try:
            x, y, w, h = vision.resolve_region(p)
        except Exception as e:
            QMessageBox.information(self, "Search area", str(e))
            return
        self._ov = HighlightOverlay((x, y, w, h), "rect", f"Search area {w}×{h} at ({x}, {y})", "#4aa3ff",
                                    3000, inside=True)
        self._ov.show()

    # ---- result -----------------------------------------------------------
    @staticmethod
    def _monitor_index(c: Choice) -> int:
        if c.shot is None:
            return 1
        for i, m in enumerate(vision.monitors()[1:], 1):
            if (m["left"], m["top"], m["width"], m["height"]) == tuple(c.shot.mon_rect):
                return i
        return 1

    def _region_params(self, c: Choice) -> dict:
        x, y = c.pt
        if c.area == "window" and c.window:
            return dict(region_mode="window", region_window=c.window)
        if c.area == "desktop":
            return dict(region_mode="desktop")
        if c.area == "around":
            a = c.around
            return dict(region_mode="region", region=list(vision.clip_rect((x - a, y - a, 2 * a, 2 * a))))
        if c.area == "textarea" and c.text_rect and c.snap_obj() is not None:
            sn = c.snap_obj()
            r = (sn.rect[0] + c.text_rect[0], sn.rect[1] + c.text_rect[1], c.text_rect[2], c.text_rect[3])
            return dict(region_mode="region", region=list(smartrec.suggest_text_region(r, c.shot.mon_rect)))
        return dict(region_mode="monitor", monitor=self._monitor_index(c))

    def _fail_mode(self, c: Choice) -> str:
        if c.on_fail != "default":
            return c.on_fail
        return "click" if self.d_click.isChecked() else "stop" if self.d_stop.isChecked() else "continue"

    def _finish(self):
        conv = [c for c in self.choices if c.mode != "click"]
        for c in conv:
            if c.mode == "text" and not c.text.strip():
                self.list.setCurrentRow(self.choices.index(c))
                QMessageBox.information(self, "Smart Record", "This click is set to a text search but has no text. "
                                        "Type the words to look for, or pick another option.")
                return
            if c.area == "window" and not c.window:
                self.list.setCurrentRow(self.choices.index(c))
                QMessageBox.information(self, "Smart Record", "Type the name of the window to search in "
                                        "(the one you pick when you press Play), or choose another 'Search in'.")
                return
        if any(c.on_fail == "default" for c in conv) and self.def_grp.checkedButton() is None:
            self.fail_box.setStyleSheet("QGroupBox{border:1px solid #ffcc4d;}")
            QMessageBox.information(self, "Smart Record", "Choose at the bottom what should happen when a search "
                                    "finds nothing during playback.")
            return
        self.accept()

    def result_steps(self) -> list[Step]:
        """The recorded steps with the chosen clicks turned into searches (templates saved into the macro's
        assets). Call after exec() returned Accepted."""
        out = list(self.steps)
        n_img = 0
        for c in self.choices:
            if c.mode == "click":
                continue
            sn = c.snap_obj()
            x, y = c.pt
            then = c.button
            region = self._region_params(c)
            fail = self._fail_mode(c)
            common = dict(then=then, hover_ms=c.hover_ms, random=0, timeout=int(round(c.timeout_s * 1000)),
                          on_fail=fail, fail_label="")
            if fail == "click":
                common.update(fail_x=x, fail_y=y)
            if c.mode == "image":
                rx, ry, rw, rh = c.rect
                tpl = sn.img[ry:ry + rh, rx:rx + rw]
                n_img += 1
                name = self.macro.unique_asset_name(f"click_{c.index + 1}")
                cv2.imwrite(self.macro.asset_path(name), tpl)
                cx, cy = sn.rect[0] + rx + rw // 2, sn.rect[1] + ry + rh // 2
                p = default_params(T.FIND_IMAGE)
                p.update(template=name, shape="rect")
                p.update(region)
                p.update(common)
                p.update(offset_x=x - cx, offset_y=y - cy)
                out[c.index] = Step(T.FIND_IMAGE, p)
            else:
                p = default_params(T.FIND_TEXT)
                p.update(text=c.text.strip(), similarity=c.similarity, lookalikes=c.lookalikes)
                p.update(region)
                p.update(common)
                if c.text_rect and sn is not None:
                    tx = sn.rect[0] + c.text_rect[0] + c.text_rect[2] // 2
                    ty = sn.rect[1] + c.text_rect[1] + c.text_rect[3] // 2
                    p.update(offset_x=x - tx, offset_y=y - ty)
                out[c.index] = Step(T.FIND_TEXT, p)
        return out

    def done(self, r):
        self._stop.set()
        super().done(r)
