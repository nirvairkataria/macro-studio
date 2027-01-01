"""
snipper.py - full-screen, multi-monitor translucent capture overlay.

Modes
  rect / ellipse / diamond / freeform : capture a template image + shape mask
  region                              : choose a search region (x, y, w, h)
  point                               : pick a screen coordinate + colour (eyedropper)

One frameless overlay window is created per QScreen.  The whole virtual desktop
is grabbed once with mss (physical pixels) and every overlay shows its part, so
it works across monitors with different DPI scale factors.  All results are in
PHYSICAL desktop pixels (the same space used by mss / pynput / pydirectinput).

Also contains HighlightOverlay - a glowing click-through box used by
"Test Match" and live playback to show where an image was found.
"""
from __future__ import annotations

import time

import cv2
import numpy as np
from PySide6.QtCore import QObject, QPointF, QRect, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (QColor, QCursor, QFont, QFontMetrics, QGuiApplication, QImage, QPainter, QPainterPath, QPen,
                           QPixmap, QPolygonF)
from PySide6.QtWidgets import QApplication, QWidget

import vision

ACCENT = QColor("#3fa7ff")
SHAPE_KEYS = {Qt.Key_1: "rect", Qt.Key_2: "ellipse", Qt.Key_3: "diamond", Qt.Key_4: "freeform"}


# --------------------------------------------------------------------------- #
#  Logical (Qt) <-> physical (mss) coordinate mapping
# --------------------------------------------------------------------------- #
class ScreenMapper:
    def __init__(self):
        mons = vision.monitors()[1:] or [vision.monitors()[0]]
        self.pairs = []
        for scr in QGuiApplication.screens():
            g = scr.geometry()
            dpr = scr.devicePixelRatio()
            pw, ph = round(g.width() * dpr), round(g.height() * dpr)
            best = min(mons, key=lambda m: abs(m["left"] - g.x()) + abs(m["top"] - g.y())
                       + abs(m["width"] - pw) + abs(m["height"] - ph))
            self.pairs.append((scr, best))

    def monitor_for(self, screen):
        for s, m in self.pairs:
            if s is screen:
                return m
        return self.pairs[0][1]

    def local_to_physical(self, screen, pt: QPointF) -> tuple[float, float]:
        m = self.monitor_for(screen)
        g = screen.geometry()
        return (m["left"] + pt.x() * m["width"] / g.width(), m["top"] + pt.y() * m["height"] / g.height())

    def physical_to_global(self, x: float, y: float) -> QPointF:
        for scr, m in self.pairs:
            if m["left"] <= x < m["left"] + m["width"] and m["top"] <= y < m["top"] + m["height"]:
                break
        else:
            scr, m = self.pairs[0]
        g = scr.geometry()
        return QPointF(g.x() + (x - m["left"]) * g.width() / m["width"],
                       g.y() + (y - m["top"]) * g.height() / m["height"])

    def widget_physical_rect(self, w: QWidget) -> tuple[int, int, int, int]:
        """Physical rect of a top-level widget (used by the recorder to ignore its own toolbar)."""
        scr = w.screen() or QGuiApplication.primaryScreen()
        g = w.frameGeometry()
        sg = scr.geometry()
        x0, y0 = self.local_to_physical(scr, QPointF(g.x() - sg.x(), g.y() - sg.y()))
        x1, y1 = self.local_to_physical(scr, QPointF(g.right() + 1 - sg.x(), g.bottom() + 1 - sg.y()))
        return int(x0), int(y0), int(x1 - x0), int(y1 - y0)


def exclude_from_capture(w: QWidget, on: bool = True) -> bool:
    """Windows 10 2004+: hide our own overlays from screen capture (mss/BitBlt),
    so highlights / badges never disturb image searches. on=False makes the window capturable again.
    Returns True if Windows accepted it."""
    import sys
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        return bool(ctypes.windll.user32.SetWindowDisplayAffinity(int(w.winId()), 0x11 if on else 0))
    except Exception:
        return False


def bgr_to_qimage(img: np.ndarray) -> QImage:
    rgb = cv2.cvtColor(img, cv2.COLOR_BGR2RGB) if img.ndim == 3 else cv2.cvtColor(img, cv2.COLOR_GRAY2RGB)
    rgb = np.ascontiguousarray(rgb)
    h, w = rgb.shape[:2]
    return QImage(rgb.data, w, h, 3 * w, QImage.Format_RGB888).copy()


def template_preview(bgr: np.ndarray, mask) -> QPixmap:
    """Template with masked-out area shown as a checkerboard."""
    h, w = bgr.shape[:2]
    rgba = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGBA)
    if mask is not None:
        yy, xx = np.mgrid[0:h, 0:w]
        checker = (((yy // 6) + (xx // 6)) % 2 * 40 + 50).astype(np.uint8)
        out = mask == 0
        for c in range(3):
            ch = rgba[:, :, c]
            ch[out] = checker[out]
    rgba = np.ascontiguousarray(rgba)
    img = QImage(rgba.data, w, h, 4 * w, QImage.Format_RGBA8888).copy()
    return QPixmap.fromImage(img)


class _HiddenWindows:
    """Context manager: make all visible top-level windows transparent (without
    closing modal dialogs) so screen grabs don't capture the app itself."""

    def __init__(self, delay=0.22):
        self.delay = delay
        self.saved = []

    def __enter__(self):
        for w in QApplication.topLevelWidgets():
            if w.isVisible() and not isinstance(w, (SnipOverlay, HighlightOverlay)):
                self.saved.append((w, w.windowOpacity()))
                w.setWindowOpacity(0.0)
        QApplication.processEvents()
        if self.saved:
            time.sleep(self.delay)
            QApplication.processEvents()
        return self

    def __exit__(self, *exc):
        for w, op in self.saved:
            try:
                w.setWindowOpacity(op if op > 0 else 1.0)
            except RuntimeError:
                pass
        return False


def hidden_windows(delay=0.22):
    return _HiddenWindows(delay)


# --------------------------------------------------------------------------- #
#  Overlay window (one per screen)
# --------------------------------------------------------------------------- #
class SnipOverlay(QWidget):
    done = Signal(object)        # result dict
    cancelled = Signal()
    shape_changed = Signal(str)

    def __init__(self, session: "SnipSession", screen, mon: dict, parent: QWidget | None = None):
        super().__init__(parent, Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.session = session
        self.scr = screen
        self.mon = mon
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setMouseTracking(True)
        self.setCursor(Qt.CrossCursor)
        self.setFocusPolicy(Qt.StrongFocus)
        g = screen.geometry()
        self.setScreen(screen)
        # One pixel taller than the monitor on purpose: a borderless window that exactly covers a monitor is taken
        # for a fullscreen game by Windows / graphics drivers, and on some setups its picture then gets rescaled
        # (shrunk with black bars, and the picked point drifts). The extra row is off-screen.
        self.screen_size = (g.width(), g.height())
        self.setGeometry(g.adjusted(0, 0, 0, 1))
        vx, vy = session.origin
        self.phys = session.full[mon["top"] - vy: mon["top"] - vy + mon["height"],
                                 mon["left"] - vx: mon["left"] - vx + mon["width"]]
        pm = QPixmap.fromImage(bgr_to_qimage(self.phys))
        pm.setDevicePixelRatio(mon["width"] / max(1, g.width()))
        self.bg = pm
        self.start: QPointF | None = None
        self.cur: QPointF = QPointF(-100, -100)
        self.dragging = False
        self.poly: list[QPointF] = []     # freeform polygon / lasso points (local logical)
        self.poly_click_mode = False
        self.path: list[tuple[int, int, int]] = []   # point mode drag: (phys x, phys y, ms since press)
        self.path_local: list[QPointF] = []
        self.path_t0 = 0.0
        self.path_pressing = False

    # ---- helpers -----------------------------------------------------------
    @property
    def mode(self):
        return self.session.mode

    def _sel_rect(self) -> QRectF:
        if self.mode == "freeform" and self.poly:
            return QPolygonF(self.poly + ([self.cur] if self.poly_click_mode else [])).boundingRect()
        if self.start is None:
            return QRectF()
        return QRectF(self.start, self.cur).normalized()

    def _shape_path(self, r: QRectF) -> QPainterPath:
        path = QPainterPath()
        if self.mode == "ellipse":
            path.addEllipse(r)
        elif self.mode == "diamond":
            path.addPolygon(QPolygonF([QPointF(r.center().x(), r.top()), QPointF(r.right(), r.center().y()),
                                       QPointF(r.center().x(), r.bottom()), QPointF(r.left(), r.center().y()),
                                       QPointF(r.center().x(), r.top())]))
        elif self.mode == "freeform":
            pts = self.poly + ([self.cur] if self.poly_click_mode and self.poly else [])
            if pts:
                path.addPolygon(QPolygonF(pts))
                path.closeSubpath()
        else:
            path.addRect(r)
        return path

    def _phys(self, pt: QPointF) -> tuple[float, float]:
        return self.session.mapper.local_to_physical(self.scr, pt)

    def _pixel_at(self, pt: QPointF):
        x, y = self._phys(pt)
        vx, vy = self.session.origin
        xi, yi = int(x) - vx, int(y) - vy
        H, W = self.session.full.shape[:2]
        xi, yi = min(max(xi, 0), W - 1), min(max(yi, 0), H - 1)
        b, g, r = self.session.full[yi, xi]
        return int(x), int(y), (int(r), int(g), int(b))

    # ---- painting ----------------------------------------------------------
    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        sw, sh = self.screen_size
        p.fillRect(self.rect(), QColor(0, 0, 0))
        p.drawPixmap(QRectF(0, 0, sw, sh), self.bg, QRectF(0, 0, self.bg.width(), self.bg.height()))
        dim = QColor(10, 14, 22, 120)
        r = self._sel_rect()
        has_sel = (self.start is not None or self.poly) and r.width() > 1 and r.height() > 1 and self.mode != "point"
        full = QPainterPath()
        full.addRect(QRectF(self.rect()))
        if has_sel:
            shape = self._shape_path(r)
            p.fillPath(full.subtracted(shape), dim)
            for wdt, alpha in ((7, 50), (4, 90), (2, 255)):
                c = QColor(ACCENT)
                c.setAlpha(alpha)
                p.setPen(QPen(c, wdt))
                p.drawPath(shape)
            if self.mode != "rect" and self.mode != "region":
                p.setPen(QPen(QColor(255, 255, 255, 120), 1, Qt.DashLine))
                p.drawRect(r)
            pw, ph = self._phys_size(r)
            self._label(p, r.bottomRight() + QPointF(-4, 18), f"{pw} × {ph}", right=True)
        else:
            p.fillPath(full, dim)
        if len(self.path_local) > 1:
            for wdt, alpha in ((6, 60), (2, 255)):
                c = QColor("#39ff88")
                c.setAlpha(alpha)
                p.setPen(QPen(c, wdt, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
                p.drawPolyline(QPolygonF(self.path_local))
            p.setPen(Qt.NoPen)
            p.setBrush(QColor("#39ff88"))
            p.drawEllipse(self.path_local[0], 4, 4)
            secs = self.path[-1][2] / 1000.0 if self.path else 0
            self._label(p, self.path_local[-1] + QPointF(14, -10), f"recording path  {secs:.1f} s")
        # crosshair
        if self.underMouse() or self.rect().contains(self.cur.toPoint()):
            p.setPen(QPen(QColor(255, 255, 255, 70), 1))
            p.drawLine(QPointF(0, self.cur.y()), QPointF(self.width(), self.cur.y()))
            p.drawLine(QPointF(self.cur.x(), 0), QPointF(self.cur.x(), self.height()))
            self._magnifier(p)
        self._hint(p)

    def _phys_size(self, r: QRectF):
        x0, y0 = self._phys(r.topLeft())
        x1, y1 = self._phys(r.bottomRight())
        return int(round(x1 - x0)), int(round(y1 - y0))

    def _label(self, p: QPainter, pos: QPointF, text: str, right=False):
        f = QFont("Segoe UI", 9)
        f.setBold(True)
        p.setFont(f)
        fm = p.fontMetrics()
        w = fm.horizontalAdvance(text) + 12
        h = fm.height() + 6
        x = pos.x() - w if right else pos.x()
        box = QRectF(x, pos.y() - h + 4, w, h)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(20, 24, 32, 220))
        p.drawRoundedRect(box, 5, 5)
        p.setPen(QColor("#e6edf3"))
        p.drawText(box, Qt.AlignCenter, text)

    def _hint(self, p: QPainter):
        names = {"rect": "Rectangle", "ellipse": "Circle", "diamond": "Diamond", "freeform": "Freeform lasso",
                 "region": "Search region", "point": "Pick point / colour"}
        if self.mode in ("rect", "ellipse", "diamond", "freeform"):
            extra = "   ·   1 Rect  2 Circle  3 Diamond  4 Freeform"
            if self.mode == "freeform":
                extra += "   ·   drag = lasso, click = polygon points, Enter/double-click = close"
        elif self.mode == "region":
            extra = "   ·   drag the area that image searches should scan"
        elif self.session.allow_path:
            extra = "   ·   click to pick a point   ·   click and drag to record a mouse movement path"
        else:
            extra = "   ·   click to pick"
        text = f"{names.get(self.mode, self.mode)}{extra}   ·   Esc = cancel"
        f = QFont("Segoe UI", 10)
        p.setFont(f)
        fm = p.fontMetrics()
        w = fm.horizontalAdvance(text) + 28
        box = QRectF((self.width() - w) / 2, 14, w, fm.height() + 14)
        p.setPen(QPen(QColor(ACCENT), 1))
        p.setBrush(QColor(18, 22, 30, 230))
        p.drawRoundedRect(box, 8, 8)
        p.setPen(QColor("#e6edf3"))
        p.drawText(box, Qt.AlignCenter, text)

    def _magnifier(self, p: QPainter):
        x, y, rgb = self._pixel_at(self.cur)
        vx, vy = self.session.origin
        n, z = 11, 10
        H, W = self.session.full.shape[:2]
        cx, cy = x - vx, y - vy
        x0, y0 = max(0, cx - n // 2), max(0, cy - n // 2)
        patch = self.session.full[y0:min(H, y0 + n), x0:min(W, x0 + n)]
        if patch.size == 0:
            return
        img = QPixmap.fromImage(bgr_to_qimage(np.ascontiguousarray(patch)))
        size = n * z
        pos = self.cur + QPointF(22, 22)
        if pos.x() + size + 10 > self.width():
            pos.setX(self.cur.x() - size - 22)
        if pos.y() + size + 44 > self.height():
            pos.setY(self.cur.y() - size - 60)
        box = QRectF(pos, QPointF(pos.x() + size, pos.y() + size))
        p.save()
        p.setRenderHint(QPainter.SmoothPixmapTransform, False)
        p.drawPixmap(box.toRect(), img)
        p.setPen(QPen(QColor(ACCENT), 2))
        p.setBrush(Qt.NoBrush)
        p.drawRect(box)
        p.setPen(QPen(QColor(255, 255, 255), 1))
        p.drawRect(QRectF(box.x() + (cx - x0) * z, box.y() + (cy - y0) * z, z, z))
        p.restore()
        self._label(p, QPointF(box.x(), box.bottom() + 24), f"({x}, {y})  {vision.rgb_to_hex(rgb)}")
        sw = QRectF(box.right() - 18, box.bottom() + 6, 16, 16)
        p.setBrush(QColor(*rgb))
        p.setPen(QPen(Qt.white, 1))
        p.drawRect(sw)

    # ---- input -------------------------------------------------------------
    def mousePressEvent(self, e):
        pos = e.position()
        self.cur = pos
        if e.button() == Qt.RightButton:
            if self.mode == "freeform" and self.poly_click_mode and self.poly:
                self.poly.pop()
                self.update()
            else:
                self.cancelled.emit()
            return
        if e.button() != Qt.LeftButton:
            return
        if self.mode == "point":
            if self.session.allow_path:
                x, y = self._phys(pos)
                self.path = [(int(x), int(y), 0)]
                self.path_local = [pos]
                self.path_t0 = time.perf_counter()
                self.path_pressing = True
                self.start = pos
                return
            x, y, rgb = self._pixel_at(pos)
            self.done.emit({"mode": "point", "point": (x, y), "color": vision.rgb_to_hex(rgb)})
            return
        if self.mode == "freeform":
            if self.poly_click_mode:
                self.poly.append(pos)
            else:
                self.poly = [pos]
                self.dragging = True
                self.start = pos
            self.update()
            return
        self.start = pos
        self.dragging = True
        self.update()

    def mouseMoveEvent(self, e):
        self.cur = e.position()
        if self.path_pressing:
            x, y = self._phys(self.cur)
            t = int((time.perf_counter() - self.path_t0) * 1000)
            lx, ly, lt = self.path[-1]
            if (abs(int(x) - lx) + abs(int(y) - ly) >= 2 and t - lt >= 8) or t - lt >= 100:
                self.path.append((int(x), int(y), t))
                self.path_local.append(self.cur)
        if self.mode == "freeform" and self.dragging:
            if not self.poly or (self.poly[-1] - self.cur).manhattanLength() >= 2:
                self.poly.append(self.cur)
        self.update()

    def mouseReleaseEvent(self, e):
        if e.button() == Qt.LeftButton and self.path_pressing:
            self.path_pressing = False
            x, y = self._phys(e.position())
            t = int((time.perf_counter() - self.path_t0) * 1000)
            if (int(x), int(y)) != self.path[-1][:2]:
                self.path.append((int(x), int(y), t))
            x0, y0 = self.path[0][:2]
            far = max(abs(px - x0) + abs(py - y0) for px, py, _ in self.path)
            if far > 6 and len(self.path) >= 3:
                ex, ey = self.path[-1][:2]
                self.done.emit({"mode": "path", "point": (ex, ey), "path": [list(q) for q in self.path]})
            else:                                  # it was a click: pick the point where it was pressed
                px, py, rgb = self._pixel_at(self.start)
                self.done.emit({"mode": "point", "point": (px, py), "color": vision.rgb_to_hex(rgb)})
            return
        if e.button() != Qt.LeftButton or not self.dragging:
            return
        self.dragging = False
        self.cur = e.position()
        if self.mode == "freeform":
            r = QPolygonF(self.poly).boundingRect()
            if r.width() < 4 and r.height() < 4:
                # it was a click -> polygon mode
                self.poly_click_mode = True
                self.poly = [self.poly[0]]
                self.update()
                return
            self._finish()
            return
        r = self._sel_rect()
        if r.width() >= 3 and r.height() >= 3:
            self._finish()
        else:
            self.start = None
            self.update()

    def mouseDoubleClickEvent(self, e):
        if self.mode == "freeform" and self.poly_click_mode and len(self.poly) >= 3:
            self._finish()

    def keyPressEvent(self, e):
        k = e.key()
        if k == Qt.Key_Escape:
            self.cancelled.emit()
        elif k in (Qt.Key_Return, Qt.Key_Enter) and self.mode == "freeform" and len(self.poly) >= 3:
            self._finish()
        elif k == Qt.Key_Backspace and self.mode == "freeform" and self.poly:
            self.poly.pop()
            self.update()
        elif k in SHAPE_KEYS and self.mode in SHAPE_KEYS.values():
            self.session.set_mode(SHAPE_KEYS[k])

    def reset(self):
        self.path, self.path_local, self.path_pressing = [], [], False
        self.start = None
        self.poly = []
        self.poly_click_mode = False
        self.dragging = False
        self.update()

    def _finish(self):
        r = self._sel_rect()
        x0, y0 = self._phys(r.topLeft())
        x1, y1 = self._phys(r.bottomRight())
        x0, y0 = int(round(x0)), int(round(y0))
        w, h = max(1, int(round(x1)) - x0), max(1, int(round(y1)) - y0)
        res = {"mode": self.mode, "rect": (x0, y0, w, h)}
        if self.mode == "freeform":
            pts = []
            for pt in self.poly:
                px, py = self._phys(pt)
                pts.append((px - x0, py - y0))
            res["points"] = pts
        if self.mode != "region":
            vx, vy = self.session.origin
            crop = self.session.full[y0 - vy:y0 - vy + h, x0 - vx:x0 - vx + w].copy()
            res["image"] = crop
            res["mask"] = vision.make_mask(self.mode, crop.shape[1], crop.shape[0], res.get("points"))
            res["shape"] = self.mode
        self.done.emit(res)


log_hook = None          # set by the main window: callable(str) to note picker / screen details in its log
_diag_done = False


def _diag(session: "SnipSession"):
    """Once per run: what Qt, the capture and the picker windows think the screens are (for display-scaling bugs)."""
    global _diag_done
    if _diag_done or not log_hook:
        return
    _diag_done = True
    try:
        parts = []
        for ov in session.overlays:
            scr, m = ov.scr, ov.mon
            g, wg = scr.geometry(), ov.geometry()
            parts.append(f"screen '{scr.name()}' {g.width()}×{g.height()} @({g.x()},{g.y()}) scale {scr.devicePixelRatio():g}"
                         f" | capture {m['width']}×{m['height']} @({m['left']},{m['top']})"
                         f" | picker window {wg.width()}×{wg.height()}")
        log_hook("Picker: " + "  ·  ".join(parts))
    except Exception as e:  # noqa: BLE001
        log_hook(f"Picker: couldn't read screen details ({e})")


class SnipSession(QObject):
    """Create with a mode, connect `finished`, call start().  finished(dict|None)."""
    finished = Signal(object)

    def __init__(self, mode="rect", parent=None, allow_path=False):
        super().__init__(parent)
        self.mode = mode
        self.allow_path = allow_path      # point mode: click-and-drag records a movement path
        self.overlays: list[SnipOverlay] = []
        self.full = None
        self.origin = (0, 0)
        self.mapper = None
        self._hidden = None
        self._closed = False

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
        except Exception:
            self._end(None)
            raise
        under = QGuiApplication.screenAt(QCursor.pos())
        # The editor that started the pick is usually a modal dialog, which blocks mouse and keyboard input to
        # every other window. So the first overlay is itself application-modal (it sits on top of the dialog
        # and receives all input), and the overlays for other monitors are its children, which a modal window
        # doesn't block.
        first = None
        for scr, mon in self.mapper.pairs:
            ov = SnipOverlay(self, scr, mon, first)
            if first is None:
                first = ov
                ov.setWindowModality(Qt.ApplicationModal)
            ov.done.connect(self._end)
            ov.cancelled.connect(lambda: self._end(None))
            ov.show()
            self.overlays.append(ov)
            ov.cur = QPointF(ov.mapFromGlobal(QCursor.pos()))
        for ov in self.overlays:
            if ov.scr is under or len(self.overlays) == 1:
                ov.raise_()
                ov.activateWindow()
                ov.setFocus()
        QTimer.singleShot(300, lambda: _diag(self))

    def set_mode(self, mode):
        self.mode = mode
        for ov in self.overlays:
            ov.reset()

    def _end(self, result):
        if self._closed:
            return
        self._closed = True
        for ov in reversed(self.overlays):        # children first, the modal parent last
            try:
                ov.close()
            except RuntimeError:                  # already deleted with its parent
                pass
        self.overlays = []
        if self._hidden:
            self._hidden.__exit__(None, None, None)
        self.finished.emit(result)


# --------------------------------------------------------------------------- #
#  Highlight overlay (Test Match / playback)
# --------------------------------------------------------------------------- #
class PointMarker(QWidget):
    """Small red crosshair that sits on screen over a physical point (the click position of the step being
    edited). Click-through, never takes focus; hidden automatically while the app grabs the screen."""
    R = 20

    def __init__(self, color="#ff3b3b"):
        super().__init__(None, Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool
                         | Qt.WindowTransparentForInput | Qt.WindowDoesNotAcceptFocus)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.color = QColor(color)
        self.point = None
        n = 2 * self.R + 1
        self.resize(n, n)
        # cut the window to the crosshair's own pixels: nothing else shows even without a compositor
        pm = QPixmap(n, n)
        pm.fill(Qt.transparent)
        self._paint(QPainter(pm))
        self.setMask(pm.mask())
        try:
            self._mapper = ScreenMapper()
        except Exception:
            self._mapper = None

    def place(self, x, y):
        """Centre the crosshair on physical pixel (x, y) and show it."""
        self.point = (int(x), int(y))
        if self._mapper is not None:
            g = self._mapper.physical_to_global(x + 0.5, y + 0.5)
        else:
            g = QPointF(x + 0.5, y + 0.5)
        r = self.R
        self.setGeometry(QRect(int(g.x()) - r, int(g.y()) - r, 2 * r + 1, 2 * r + 1))
        self.show()
        self.raise_()
        self.update()

    def paintEvent(self, _e):
        self._paint(QPainter(self))

    def _paint(self, p: QPainter):
        p.setRenderHint(QPainter.Antialiasing)
        c = self.R + 0.5
        gap, arm = 4, self.R - 2
        for col, wdt in ((QColor(0, 0, 0, 170), 4), (self.color, 2)):     # dark outline, then red
            pen = QPen(col, wdt)
            pen.setCapStyle(Qt.RoundCap)
            p.setPen(pen)
            for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):   # four arms, open centre so the pixel stays visible
                p.drawLine(QPointF(c + dx * gap, c + dy * gap), QPointF(c + dx * arm, c + dy * arm))
            p.drawEllipse(QPointF(c, c), 9, 9)
        p.setPen(Qt.NoPen)
        p.setBrush(self.color)
        p.drawEllipse(QPointF(c, c), 1.3, 1.3)
        p.end()


class HighlightOverlay(QWidget):
    _alive: list = []

    def __init__(self, rect_phys, shape="rect", text="", color="#39ff88", duration_ms=1600, inside=False):
        super().__init__(None, Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool
                         | Qt.WindowTransparentForInput | Qt.WindowDoesNotAcceptFocus)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.shape = shape
        self.text = text
        self.color = QColor(color)
        self.pad = 14
        self.inside = inside      # glow + label just inside the rect (a region can fill a whole screen)
        self._mapper = ScreenMapper()
        self._zone = None                 # where our label is, so searches never read it (vision.set_own_zone)
        self._t0 = time.perf_counter()
        self._dur = duration_ms
        self._place(rect_phys)
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._timer.start(30)
        HighlightOverlay._alive.append(self)

    def _place(self, rect_phys):
        x, y, w, h = rect_phys
        tl = self._mapper.physical_to_global(x, y)
        br = self._mapper.physical_to_global(x + w, y + h)
        gap = -6 if self.inside else 4   # draw the glow just OUTSIDE the matched area (or inside a region)
        self.box = QRectF(self.pad - gap, self.pad - gap, max(4.0, br.x() - tl.x()) + 2 * gap,
                          max(4.0, br.y() - tl.y()) + 2 * gap)
        label_h = 26 if self.text and not self.inside else 0
        self.setGeometry(QRect(int(tl.x()) - self.pad, int(tl.y()) - self.pad,
                               int(self.box.width()) + 2 * self.pad + 260,
                               int(self.box.height()) + 2 * self.pad + label_h))
        self._register_label(rect_phys, (br.x() - tl.x()), gap)

    def _register_label(self, rect_phys, logical_w, gap):
        """Tell vision where the label is drawn (physical pixels), so text searches skip it."""
        if not self.text:
            if self._zone is not None:
                vision.remove_own_zone(self._zone)
                self._zone = None
            return
        x, y, w, h = rect_phys
        s = w / logical_w if logical_w > 1 else 1.0          # physical pixels per logical pixel (DPI scale)
        f = QFont("Segoe UI", 9)
        f.setBold(True)
        fm = QFontMetrics(f)
        lw, lh = (fm.horizontalAdvance(self.text) + 14) * s, (fm.height() + 6) * s
        m = 6 * s                                             # margin for the glow / anti-aliasing
        if self.inside:
            lx, ly = x + (8 - gap) * s, y + (8 - gap) * s
        else:
            lx, ly = x - gap * s, y + h + (gap + 6) * s
        secs = None if self._dur <= 0 else self._dur / 1000.0 + 0.3
        self._zone_rect = (lx - m, ly - m, lw + 2 * m, lh + 2 * m)
        self._zone = vision.set_own_zone(self._zone, self._zone_rect, secs)

    def closeEvent(self, e):
        if self._zone is not None:
            vision.remove_own_zone(self._zone)
            self._zone = None
        super().closeEvent(e)

    def retarget(self, rect_phys, text=None, color=None):
        """Move a persistent (duration 0) highlight to a new spot, e.g. during Auto-Find."""
        if text is not None:
            self.text = text
        if color is not None:
            self.color = QColor(color)
        self._place(rect_phys)
        self.update()

    def finish(self, after_ms=2500):
        """Turn a persistent highlight into one that fades out after `after_ms`."""
        self._t0 = time.perf_counter()
        self._dur = after_ms
        if self._zone is not None:                       # the label stays on screen until it has faded
            self._zone = vision.set_own_zone(self._zone, self._zone_rect, after_ms / 1000.0 + 0.3)

    def _tick(self):
        if self._dur > 0 and (time.perf_counter() - self._t0) * 1000 > self._dur:
            self._timer.stop()
            self.close()
            if self in HighlightOverlay._alive:
                HighlightOverlay._alive.remove(self)
        else:
            self.update()

    def _outside(self, r: QRectF) -> QPainterPath:
        full = QPainterPath()
        full.addRect(QRectF(self.rect()))
        inner = QPainterPath()
        inner.addRect(r.adjusted(1, 1, -1, -1))
        return full.subtracted(inner)

    def showEvent(self, e):
        super().showEvent(e)
        exclude_from_capture(self)

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        ms = (time.perf_counter() - self._t0) * 1000
        if self._dur > 0:
            t = ms / self._dur
            fade = 1.0 if t < 0.7 else max(0.0, 1 - (t - 0.7) / 0.3)
        else:
            fade = 1.0
        pulse = 0.5 + 0.5 * np.sin(ms / 1000 * 9)
        r = self.box
        path = QPainterPath()
        if self.shape == "ellipse":
            path.addEllipse(r)
        elif self.shape == "diamond":
            path.addPolygon(QPolygonF([QPointF(r.center().x(), r.top()), QPointF(r.right(), r.center().y()),
                                       QPointF(r.center().x(), r.bottom()), QPointF(r.left(), r.center().y()),
                                       QPointF(r.center().x(), r.top())]))
        else:
            path.addRoundedRect(r, 3, 3)
        if self.shape not in ("ellipse", "diamond"):
            p.setClipPath(self._outside(r))
        for wdt, alpha in ((14, 30), (9, 60), (5, 120), (2.5, 255)):
            c = QColor(self.color)
            c.setAlpha(int(alpha * fade * (0.75 + 0.25 * pulse)))
            p.setPen(QPen(c, wdt))
            p.drawPath(path)
        p.setClipping(False)
        if self.text:
            f = QFont("Segoe UI", 9)
            f.setBold(True)
            p.setFont(f)
            fm = p.fontMetrics()
            w = fm.horizontalAdvance(self.text) + 14
            if self.inside:
                box = QRectF(r.left() + 8, r.top() + 8, w, fm.height() + 6)
            else:
                box = QRectF(r.left(), r.bottom() + 6, w, fm.height() + 6)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(15, 20, 28, int(225 * fade)))
            p.drawRoundedRect(box, 5, 5)
            p.setPen(QColor(230, 237, 243, int(255 * fade)))
            p.drawText(box, Qt.AlignCenter, self.text)


def flash_match(result, color=None, duration_ms=1600):
    """Show a glowing overlay around a vision.MatchResult."""
    if getattr(result, "mode", "") == "text":
        if not result.found:
            return None
        text = f"“{result.matched}”"
    else:
        text = f"{result.confidence * 100:.1f}%  @ {result.scale:.2f}x"
    if color is None:
        color = "#39ff88" if result.found else "#ff5c5c"
    ov = HighlightOverlay((result.x, result.y, result.w, result.h), result.shape, text, color, duration_ms)
    ov.show()
    return ov
