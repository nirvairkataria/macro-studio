"""theme.py - dark theme, stylesheet and programmatically drawn icons (no icon files needed)."""
from __future__ import annotations

from functools import lru_cache

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QIcon, QPainter, QPainterPath, QPalette, QPen, QPixmap, QPolygonF
from PySide6.QtWidgets import QApplication

from models import STEP_INFO

BG = "#15181e"
BG2 = "#1b1f27"
PANEL = "#20252e"
BORDER = "#2c333f"
TEXT = "#e3e8ef"
MUTED = "#8b96a5"
ACCENT = "#3fa7ff"
GREEN = "#3ddc84"
RED = "#ff5c5c"
YELLOW = "#ffcc4d"

STYLESHEET = f"""
QWidget {{ color: {TEXT}; font-family: 'Segoe UI', 'Inter', sans-serif; font-size: 10pt; }}
QMainWindow, QDialog {{ background: {BG}; }}
QToolTip {{ background: {PANEL}; color: {TEXT}; border: 1px solid {BORDER}; padding: 4px; }}
QMenuBar {{ background: {BG2}; border-bottom: 1px solid {BORDER}; }}
QMenuBar::item {{ padding: 5px 12px; background: transparent; }}
QMenuBar::item:selected {{ background: {PANEL}; border-radius: 4px; }}
QMenu {{ background: {PANEL}; border: 1px solid {BORDER}; padding: 4px; }}
QMenu::item {{ padding: 6px 26px 6px 10px; border-radius: 4px; }}
QMenu::item:selected {{ background: #2d3a4d; }}
QMenu::item:disabled {{ color: #59626f; }}
QMenu::separator {{ height: 1px; background: {BORDER}; margin: 4px 6px; }}
#Ribbon {{ background: {BG2}; border-bottom: 1px solid {BORDER}; }}
#RibbonGroupLabel {{ color: {MUTED}; font-size: 8pt; }}
#RibbonSep {{ background: {BORDER}; }}
QToolButton#Big {{ background: transparent; border: 1px solid transparent; border-radius: 6px;
                   padding: 4px 8px; min-width: 74px; }}
QToolButton#Big:hover {{ background: #263040; border-color: #33415a; }}
QToolButton#Big:pressed, QToolButton#Big:checked {{ background: #2c3a52; border-color: {ACCENT}; }}
QToolButton#Big:disabled {{ color: #5b6573; }}
QToolButton#Big::menu-indicator {{ subcontrol-position: bottom center; subcontrol-origin: padding; bottom: -2px; }}
QToolButton#Small {{ background: transparent; border: 1px solid transparent; border-radius: 4px; padding: 3px 6px;
                     text-align: left; }}
QToolButton#Small:hover {{ background: #263040; border-color: #33415a; }}
QTabWidget::pane {{ border: 1px solid {BORDER}; border-top: none; background: {BG}; }}
QTabBar::tab {{ background: {BG2}; color: {MUTED}; padding: 7px 18px; border: 1px solid {BORDER};
                border-bottom: none; border-top-left-radius: 6px; border-top-right-radius: 6px; margin-right: 2px; }}
QTabBar::tab:selected {{ background: {BG}; color: {TEXT}; border-top: 2px solid {ACCENT}; }}
QTabBar::tab:hover {{ color: {TEXT}; }}
QTableView, QTreeView, QListView, QTableWidget {{ background: {BG}; alternate-background-color: #181c23;
    border: none; gridline-color: {BORDER}; selection-background-color: #23476e; selection-color: {TEXT}; }}
QTableView::item {{ padding: 2px 4px; }}
QHeaderView::section {{ background: {BG2}; color: {MUTED}; border: none; border-right: 1px solid {BORDER};
    border-bottom: 1px solid {BORDER}; padding: 5px 6px; font-weight: 600; }}
QPlainTextEdit, QTextEdit {{ background: #11141a; border: 1px solid {BORDER}; border-radius: 4px;
    selection-background-color: #23476e; }}
QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox {{ background: #11141a; border: 1px solid {BORDER};
    border-radius: 4px; padding: 4px 6px; min-height: 20px; }}
QLineEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus, QComboBox:focus {{ border-color: {ACCENT}; }}
QComboBox QAbstractItemView {{ background: {PANEL}; border: 1px solid {BORDER}; selection-background-color: #2d3a4d; }}
QComboBox::drop-down {{ border: none; width: 18px; }}
QPushButton {{ background: #262d38; border: 1px solid #343e4d; border-radius: 5px; padding: 5px 12px; }}
QPushButton:hover {{ background: #2e3846; border-color: #44536a; }}
QPushButton:pressed {{ background: #23476e; }}
QPushButton:disabled {{ color: #5b6573; }}
QPushButton#Primary {{ background: #1f6fc4; border-color: #2b82e0; color: white; font-weight: 600; }}
QPushButton#Primary:hover {{ background: #2580e0; }}
QPushButton#Primary:disabled {{ background: #1d2a3a; border-color: #2a3a50; color: #5b6573; }}
QGroupBox {{ border: 1px solid {BORDER}; border-radius: 6px; margin-top: 14px; padding: 8px 8px 6px 8px; }}
QGroupBox::title {{ subcontrol-origin: margin; left: 10px; padding: 0 4px; color: {MUTED}; font-weight: 600; }}
QCheckBox::indicator, QRadioButton::indicator {{ width: 14px; height: 14px; border: 1px solid #56637a;
    background: #11141a; }}
QCheckBox::indicator {{ border-radius: 3px; }}
QRadioButton::indicator {{ border-radius: 8px; }}
QCheckBox::indicator:checked, QRadioButton::indicator:checked {{ background: {ACCENT}; border-color: #8cc8ff; }}
QCheckBox::indicator:disabled, QRadioButton::indicator:disabled {{ background: #1b1f27; border-color: #333b47; }}
QSlider::groove:horizontal {{ height: 4px; background: {BORDER}; border-radius: 2px; }}
QSlider::sub-page:horizontal {{ background: {ACCENT}; border-radius: 2px; }}
QSlider::handle:horizontal {{ background: {TEXT}; width: 14px; height: 14px; margin: -6px 0; border-radius: 7px; }}
QDockWidget {{ titlebar-close-icon: none; }}
QDockWidget::title {{ background: {BG2}; padding: 5px 8px; border-top: 1px solid {BORDER}; color: {MUTED}; }}
QStatusBar {{ background: {BG2}; border-top: 1px solid {BORDER}; color: {MUTED}; }}
QScrollBar:vertical {{ background: {BG}; width: 11px; margin: 0; }}
QScrollBar::handle:vertical {{ background: #333c4a; border-radius: 5px; min-height: 24px; margin: 2px; }}
QScrollBar:horizontal {{ background: {BG}; height: 11px; margin: 0; }}
QScrollBar::handle:horizontal {{ background: #333c4a; border-radius: 5px; min-width: 24px; margin: 2px; }}
QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; }}
QSplitter::handle {{ background: {BORDER}; }}
#ErrorPanel {{ background: #2a1619; border: 1px solid #5a2a31; border-radius: 4px; color: #ffb3b8; }}
#OkPanel {{ background: #142419; border: 1px solid #24503a; border-radius: 4px; color: #9ff0c0; }}
#Hint {{ color: {MUTED}; }}
"""


def apply_dark(app: QApplication):
    app.setStyle("Fusion")
    pal = QPalette()
    for role, col in [(QPalette.Window, BG), (QPalette.WindowText, TEXT), (QPalette.Base, "#11141a"),
                      (QPalette.AlternateBase, "#181c23"), (QPalette.ToolTipBase, PANEL),
                      (QPalette.ToolTipText, TEXT), (QPalette.Text, TEXT), (QPalette.Button, "#262d38"),
                      (QPalette.ButtonText, TEXT), (QPalette.Highlight, "#23476e"),
                      (QPalette.HighlightedText, TEXT), (QPalette.Link, ACCENT),
                      (QPalette.PlaceholderText, "#5f6a78")]:
        pal.setColor(role, QColor(col))
    pal.setColor(QPalette.Disabled, QPalette.Text, QColor("#5b6573"))
    pal.setColor(QPalette.Disabled, QPalette.ButtonText, QColor("#5b6573"))
    app.setPalette(pal)
    app.setStyleSheet(STYLESHEET)


def _pix(size=32) -> tuple[QPixmap, QPainter]:
    pm = QPixmap(size, size)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    p.setRenderHint(QPainter.TextAntialiasing)
    return pm, p


@lru_cache(maxsize=None)
def step_icon(step_type: str) -> QIcon:
    info = STEP_INFO.get(step_type, STEP_INFO["comment"])
    pm, p = _pix(32)
    c = QColor(info["color"])
    bg = QColor(c)
    bg.setAlpha(45)
    p.setPen(QPen(c, 1.6))
    p.setBrush(bg)
    p.drawRoundedRect(QRectF(2, 2, 28, 28), 7, 7)
    f = QFont("Segoe UI Symbol", 13)
    f.setBold(True)
    p.setFont(f)
    p.setPen(c)
    p.drawText(QRectF(2, 1, 28, 28), Qt.AlignCenter, info["glyph"])
    p.end()
    return QIcon(pm)


@lru_cache(maxsize=None)
def tool_icon(kind: str, size: int = 34) -> QIcon:
    pm, p = _pix(size)
    s = size
    if kind == "play":
        p.setPen(QPen(QColor("#2fb36b"), 1.5))
        p.setBrush(QColor(GREEN))
        p.drawPolygon(QPolygonF([QPointF(s * .25, s * .15), QPointF(s * .85, s * .5), QPointF(s * .25, s * .85)]))
    elif kind == "record":
        p.setPen(QPen(QColor("#d94848"), 1.5))
        p.setBrush(QColor(RED))
        p.drawEllipse(QRectF(s * .14, s * .14, s * .72, s * .72))
    elif kind == "stop":
        p.setPen(QPen(QColor("#3c8fe0"), 1.5))
        p.setBrush(QColor("#5aa9ff"))
        p.drawRoundedRect(QRectF(s * .18, s * .18, s * .64, s * .64), 3, 3)
    elif kind == "pause":
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(YELLOW))
        p.drawRoundedRect(QRectF(s * .22, s * .16, s * .2, s * .68), 2, 2)
        p.drawRoundedRect(QRectF(s * .58, s * .16, s * .2, s * .68), 2, 2)
    elif kind == "step":
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(GREEN))
        p.drawPolygon(QPolygonF([QPointF(s * .18, s * .18), QPointF(s * .62, s * .5), QPointF(s * .18, s * .82)]))
        p.setBrush(QColor(TEXT))
        p.drawRoundedRect(QRectF(s * .66, s * .18, s * .14, s * .64), 2, 2)
    else:
        glyph, color = {
            "mouse": ("🖱", "#4aa3ff"), "key": ("⌨", "#b98cff"), "wait": ("⏱", "#c0c8d2"),
            "image": ("🖼", "#ff6b9a"), "logic": ("⑂", "#ff9f43"), "misc": ("✦", "#9aa4b2"),
            "edit": ("✎", "#c0c8d2"), "delete": ("✕", RED), "up": ("▲", "#c0c8d2"), "down": ("▼", "#c0c8d2"),
            "settings": ("⚙", "#c0c8d2"), "capture": ("⛶", ACCENT), "folder": ("📂", YELLOW),
            "test": ("◎", GREEN), "pick": ("⌖", ACCENT), "train": ("✦", ACCENT), "region": ("⬚", ACCENT), "code": ("</>", ACCENT),
            "list": ("☰", ACCENT), "dup": ("⧉", "#c0c8d2"), "toggle": ("⊘", "#c0c8d2"), "view": ("👁", ACCENT),
        }.get(kind, ("?", TEXT))
        f = QFont("Segoe UI Symbol", int(s * 0.5) if len(glyph) == 1 else int(s * 0.32))
        f.setBold(len(glyph) > 1)
        p.setFont(f)
        p.setPen(QColor(color))
        p.drawText(QRectF(0, 0, s, s), Qt.AlignCenter, glyph)
    p.end()
    return QIcon(pm)


def shape_icon(shape: str, size=22) -> QIcon:
    pm, p = _pix(size)
    p.setPen(QPen(QColor(ACCENT), 1.8))
    c = QColor(ACCENT)
    c.setAlpha(50)
    p.setBrush(c)
    r = QRectF(3, 4, size - 6, size - 8)
    if shape == "ellipse":
        p.drawEllipse(QRectF(3, 3, size - 6, size - 6))
    elif shape == "diamond":
        p.drawPolygon(QPolygonF([QPointF(size / 2, 2), QPointF(size - 2, size / 2),
                                 QPointF(size / 2, size - 2), QPointF(2, size / 2)]))
    elif shape == "freeform":
        path = QPainterPath(QPointF(4, 8))
        path.cubicTo(QPointF(8, 0), QPointF(18, 4), QPointF(18, 10))
        path.cubicTo(QPointF(19, 18), QPointF(10, 14), QPointF(6, 19))
        path.cubicTo(QPointF(2, 17), QPointF(2, 12), QPointF(4, 8))
        p.drawPath(path)
    elif shape == "region":
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(QColor(ACCENT), 1.6, Qt.DashLine))
        p.drawRect(r)
    else:
        p.drawRect(r)
    p.end()
    return QIcon(pm)
