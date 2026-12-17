"""winpick.py - choose a program window: every window is outlined in its own colour on a frozen picture of the
screen, and listed (with a dot of the same colour) in a panel. Click a window, or double-click it in the list.

Used by Choose windows (Storm / Death ...). Unlike the point picker there is no crosshair: you pick a window,
not a pixel."""
from __future__ import annotations

from PySide6.QtCore import QObject, QPointF, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QCursor, QFont, QFontMetrics, QGuiApplication, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import QFrame, QLabel, QListWidget, QListWidgetItem, QVBoxLayout, QWidget

import vision
import windows
from snipper import ScreenMapper, bgr_to_qimage, hidden_windows

COLORS = ["#ff5c5c", "#4fc3f7", "#ffd54f", "#81c784", "#ba68c8", "#ff9f43", "#4dd0e1", "#f06292",
          "#c5e17a", "#9fa8ff", "#ffb3a7", "#7fe0c4"]
GREY = "#7d8794"


def dot_pixmap(color: str, hollow=False, size=14) -> QPixmap:
    pm = QPixmap(size, size)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    c = QColor(color)
    if hollow:
        p.setPen(QPen(c, 2))
        p.setBrush(Qt.NoBrush)
    else:
        p.setPen(QPen(QColor(0, 0, 0, 140), 1))
        p.setBrush(c)
    p.drawEllipse(QRectF(2, 2, size - 4, size - 4))
    p.end()
    return pm


class _Win:
    def __init__(self, d: dict, color: str):
        self.hwnd = int(d["hwnd"])
        self.title = d.get("title") or "(no title)"
        self.exe = d.get("exe") or str(d.get("process", "")).split(" pid ")[0]
        self.process = d.get("process") or self.exe
        self.rect = tuple(int(v) for v in d["rect"])
        self.minimized = bool(d.get("minimized"))
        self.color = color

    def text(self) -> str:
        return f"{self.exe}  —  {self.title}" if self.exe else self.title

    def contains(self, x: float, y: float) -> bool:
        rx, ry, rw, rh = self.rect
        return not self.minimized and rx <= x < rx + rw and ry <= y < ry + rh


class WindowPickSession(QObject):
    """WindowPickSession(name).start(); finished(hwnd or None)."""
    finished = Signal(object)

    def __init__(self, name: str, parent=None, bound: dict | None = None):
        super().__init__(parent)
        self.name = name
        self.bound = dict(bound or {})       # other names already chosen: {name: hwnd}, shown as tags
        self.wins: list[_Win] = []
        self.overlays: list[_PickOverlay] = []
        self.panel: _ListPanel | None = None
        self.hover: _Win | None = None
        self._hidden = None
        self._closed = False
        self.error = ""

    def start(self, delay_ms=230):
        self._hidden = hidden_windows(0)
        self._hidden.__enter__()
        QTimer.singleShot(delay_ms, self._show)

    def _show(self):
        try:
            self.full = vision.grab()
            vx, vy, _, _ = vision.virtual_rect()
            self.origin = (vx, vy)
            self.mapper = ScreenMapper()
            found = windows.list_windows()
        except Exception as e:  # noqa: BLE001 - e.g. not on Windows: report it to the dialog
            self.error = str(e) or e.__class__.__name__
            self._end(None)
            return
        i = 0
        for d in found:
            if d.get("minimized"):
                self.wins.append(_Win(d, GREY))
            else:
                self.wins.append(_Win(d, COLORS[i % len(COLORS)]))
                i += 1
        under = QGuiApplication.screenAt(QCursor.pos())
        first = None
        for scr, mon in self.mapper.pairs:
            ov = _PickOverlay(self, scr, mon, first)
            if first is None:
                first = ov
                ov.setWindowModality(Qt.ApplicationModal)
            ov.show()
            self.overlays.append(ov)
        home = next((o for o in self.overlays if o.scr is under), self.overlays[0])
        self.panel = _ListPanel(self, home)
        self.panel.show()
        home.raise_()
        home.activateWindow()
        self.panel.list.setFocus()

    # ---- shared state --------------------------------------------------------
    def tag(self, w: _Win) -> str:
        names = [n for n, h in self.bound.items() if h == w.hwnd and n != self.name]
        return f"  [now {', '.join(names)}]" if names else ""

    def window_at(self, x: float, y: float) -> _Win | None:
        for w in self.wins:                  # front to back
            if w.contains(x, y):
                return w
        return None

    def set_hover(self, w: _Win | None, from_list=False):
        if w is self.hover:
            return
        self.hover = w
        for ov in self.overlays:
            ov.update()
        if self.panel and not from_list:
            self.panel.select(w)

    def pick(self, w: _Win | None):
        if w is not None:       # after the click / key event that chose it has finished (it closes its widget)
            QTimer.singleShot(0, lambda h=w.hwnd: self._end(h))

    def cancel(self):
        QTimer.singleShot(0, lambda: self._end(None))

    def _end(self, result):
        if self._closed:
            return
        self._closed = True
        for ov in self.overlays:
            ov.close()
        self.overlays = []
        if self._hidden:
            self._hidden.__exit__(None, None, None)
            self._hidden = None
        self.finished.emit(result)


class _PickOverlay(QWidget):
    def __init__(self, session: WindowPickSession, screen, mon: dict, parent=None):
        super().__init__(parent, Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.session = session
        self.scr = screen
        self.mon = mon
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setMouseTracking(True)
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.StrongFocus)
        g = screen.geometry()
        self.setScreen(screen)
        self.sw, self.sh = g.width(), g.height()
        self.setGeometry(g.adjusted(0, 0, 0, 1))     # not exactly fullscreen (see snipper.SnipOverlay)
        vx, vy = session.origin
        phys = session.full[mon["top"] - vy: mon["top"] - vy + mon["height"],
                            mon["left"] - vx: mon["left"] - vx + mon["width"]]
        self.bg = QPixmap.fromImage(bgr_to_qimage(phys))
        # visible part of each window on this screen (windows in front cover the ones behind)
        self.vis: dict[int, QPainterPath] = {}
        self.rects: dict[int, QRectF] = {}
        covered = QPainterPath()
        for w in session.wins:
            if w.minimized:
                continue
            r = self._local_rect(w.rect)
            path = QPainterPath()
            path.addRect(r)
            self.vis[w.hwnd] = path.subtracted(covered)
            self.rects[w.hwnd] = r
            covered = covered.united(path)

    def _local_rect(self, rect) -> QRectF:
        m = self.mon
        x, y, w, h = rect
        fx, fy = self.sw / m["width"], self.sh / m["height"]
        return QRectF((x - m["left"]) * fx, (y - m["top"]) * fy, w * fx, h * fy)

    def _phys(self, pt: QPointF):
        m = self.mon
        return m["left"] + pt.x() * m["width"] / self.sw, m["top"] + pt.y() * m["height"] / self.sh

    # ---- painting --------------------------------------------------------------
    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.fillRect(self.rect(), QColor(0, 0, 0))
        p.drawPixmap(QRectF(0, 0, self.sw, self.sh), self.bg, QRectF(0, 0, self.bg.width(), self.bg.height()))
        screen = QPainterPath()
        screen.addRect(QRectF(0, 0, self.sw, self.sh + 1))
        hov = self.session.hover
        hov_path = self.vis.get(hov.hwnd) if hov else None
        dim = screen.subtracted(hov_path) if hov_path is not None and not hov_path.isEmpty() else screen
        p.fillPath(dim, QColor(8, 12, 20, 125))
        for w in reversed(self.session.wins):
            path = self.vis.get(w.hwnd)
            if path is None or path.isEmpty():
                continue
            c = QColor(w.color)
            is_hov = w is hov
            p.save()
            p.setClipPath(path)
            if is_hov:
                fill = QColor(c)
                fill.setAlpha(45)
                p.fillPath(path, fill)
            p.setPen(QPen(c, 6 if is_hov else 3))
            p.setBrush(Qt.NoBrush)
            inset = 3 if is_hov else 1.5
            p.drawRect(self.rects[w.hwnd].adjusted(inset, inset, -inset, -inset))
            p.restore()
        if hov_path is not None and not hov_path.isEmpty():
            self._label(p, hov, hov_path)
        self._banner(p)

    def _label(self, p: QPainter, w: _Win, path: QPainterPath):
        f = QFont(self.font())
        f.setPointSize(f.pointSize() + 1)
        f.setBold(True)
        p.setFont(f)
        fm = QFontMetrics(f)
        text = fm.elidedText(w.text() + self.session.tag(w), Qt.ElideRight, 560)
        r = path.boundingRect()
        bw, bh = fm.horizontalAdvance(text) + 34, fm.height() + 12
        x = min(max(r.left() + 10, 4), self.sw - bw - 4)
        y = min(max(r.top() + 10, 4), self.sh - bh - 4)
        box = QRectF(x, y, bw, bh)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(15, 19, 26, 235))
        p.drawRoundedRect(box, 6, 6)
        p.setBrush(QColor(w.color))
        p.drawEllipse(QRectF(x + 9, y + bh / 2 - 6, 12, 12))
        p.setPen(QColor(235, 239, 245))
        p.drawText(box.adjusted(28, 0, -6, 0), Qt.AlignVCenter | Qt.AlignLeft, text)

    def _banner(self, p: QPainter):
        f = QFont(self.font())
        f.setPointSize(f.pointSize() + 1)
        p.setFont(f)
        fm = QFontMetrics(f)
        text = (f"Choose the {self.session.name} window:  click it on the screen, or double-click it in the list"
                "   ·   Esc = cancel")
        w = fm.horizontalAdvance(text) + 32
        box = QRectF((self.sw - w) / 2, 14, w, fm.height() + 14)
        p.setPen(QPen(QColor(110, 160, 255), 1))
        p.setBrush(QColor(15, 19, 26, 235))
        p.drawRoundedRect(box, 8, 8)
        p.setPen(QColor(235, 239, 245))
        p.drawText(box, Qt.AlignCenter, text)

    # ---- input -------------------------------------------------------------------
    def mouseMoveEvent(self, e):
        self.session.set_hover(self.session.window_at(*self._phys(e.position())))

    def mouseReleaseEvent(self, e):
        if e.button() == Qt.LeftButton:
            self.session.pick(self.session.window_at(*self._phys(e.position())))
        elif e.button() == Qt.RightButton:
            self.session.cancel()

    def keyPressEvent(self, e):
        if e.key() == Qt.Key_Escape:
            self.session.cancel()
        elif e.key() in (Qt.Key_Return, Qt.Key_Enter) and self.session.hover:
            self.session.pick(self.session.hover)
        else:
            super().keyPressEvent(e)

    def leaveEvent(self, e):
        if self.session.panel is None or not self.session.panel.underMouse():
            self.session.set_hover(None)
        super().leaveEvent(e)


class _ListPanel(QFrame):
    """The window list, floating on one screen's overlay. Drag its title to move it."""

    def __init__(self, session: WindowPickSession, overlay: _PickOverlay):
        super().__init__(overlay)
        self.session = session
        self.setObjectName("WinPickPanel")
        self.setStyleSheet("#WinPickPanel { background: rgba(18, 22, 30, 240); border: 1px solid #3a4352;"
                           " border-radius: 8px; }"
                           "QLabel { color: #e8ecf2; background: transparent; }"
                           "QLabel#Sub { color: #98a2b3; }"
                           "QListWidget { background: transparent; border: none; color: #e8ecf2; outline: 0; }"
                           "QListWidget::item { padding: 4px 4px; border-radius: 4px; }"
                           "QListWidget::item:selected { background: rgba(110, 160, 255, 70); }"
                           "QListWidget::item:hover { background: rgba(255, 255, 255, 25); }")
        self.setCursor(Qt.ArrowCursor)
        v = QVBoxLayout(self)
        v.setContentsMargins(10, 8, 10, 10)
        v.setSpacing(4)
        self.head = QLabel(f"<b>Windows</b> — choosing <b>{session.name}</b>")
        self.head.setCursor(Qt.SizeAllCursor)
        self.head.setToolTip("Drag to move this list")
        v.addWidget(self.head)
        sub = QLabel("Double-click a window to choose it (or click it on the screen)")
        sub.setObjectName("Sub")
        v.addWidget(sub)
        self.list = QListWidget()
        self.list.setMouseTracking(True)
        self.list.setIconSize(QSize(14, 14))
        self.list.setTextElideMode(Qt.ElideRight)
        self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.items: dict[int, QListWidgetItem] = {}
        for w in session.wins:
            it = QListWidgetItem(dot_pixmap(w.color, hollow=w.minimized),
                                 w.text() + session.tag(w) + ("  (minimized)" if w.minimized else ""))
            x, y, ww, hh = w.rect
            it.setToolTip(f"{w.title}\n{w.process}\n{'minimized' if w.minimized else f'{ww}×{hh} at ({x}, {y})'}"
                          f"\nid {w.hwnd}")
            it.setData(Qt.UserRole, w.hwnd)
            if w.minimized:
                it.setForeground(QColor(GREY))
            self.list.addItem(it)
            self.items[w.hwnd] = it
        if not session.wins:
            sub.setText("No program windows found")
        self.list.itemDoubleClicked.connect(lambda it: session.pick(self._win(it)))
        self.list.itemEntered.connect(lambda it: session.set_hover(self._win(it), from_list=True))
        self.list.currentItemChanged.connect(lambda it, _old: session.set_hover(self._win(it), from_list=True))
        self.list.installEventFilter(self)
        v.addWidget(self.list, 1)
        g = overlay.rect()
        w = 400
        h = min(int(overlay.sh * 0.6), 74 + 26 * max(3, len(session.wins)))
        self.setGeometry(g.width() - w - 20, 64, w, h)
        self._drag = None

    def _win(self, it) -> _Win | None:
        if it is None:
            return None
        hwnd = it.data(Qt.UserRole)
        return next((w for w in self.session.wins if w.hwnd == hwnd), None)

    def select(self, w: _Win | None):
        self.list.blockSignals(True)
        if w is None or w.hwnd not in self.items:
            self.list.clearSelection()
            self.list.setCurrentItem(None)
        else:
            self.list.setCurrentItem(self.items[w.hwnd])
            self.list.scrollToItem(self.items[w.hwnd])
        self.list.blockSignals(False)

    def eventFilter(self, obj, e):
        if obj is self.list and e.type() == e.Type.KeyPress:
            if e.key() in (Qt.Key_Return, Qt.Key_Enter):
                self.session.pick(self._win(self.list.currentItem()))
                return True
            if e.key() == Qt.Key_Escape:
                self.session.cancel()
                return True
        return super().eventFilter(obj, e)

    # drag the panel by its title
    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton and self.head.geometry().contains(e.position().toPoint()):
            self._drag = e.position().toPoint()
        super().mousePressEvent(e)

    def mouseMoveEvent(self, e):
        if self._drag is not None:
            np_ = self.mapToParent(e.position().toPoint() - self._drag)
            par = self.parentWidget().rect()
            self.move(min(max(np_.x(), 0), par.width() - self.width()), min(max(np_.y(), 0), par.height() - self.height()))
        super().mouseMoveEvent(e)

    def mouseReleaseEvent(self, e):
        self._drag = None
        super().mouseReleaseEvent(e)
