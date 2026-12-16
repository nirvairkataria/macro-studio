"""
main.py - Macro Studio entry point.

    python main.py                 start the editor
    python main.py my_macro.json   start and open a macro
"""
from __future__ import annotations

import os
import sys


def enable_dpi_awareness():
    """Per-monitor DPI awareness so mss, pynput, pydirectinput and Qt all agree
    on PHYSICAL pixel coordinates across monitors with different scaling.
    Must run before QApplication is created."""
    if sys.platform != "win32":
        return
    import ctypes
    try:
        # Per-Monitor v2 (Windows 10 1703+)
        if ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            return
    except Exception:
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)   # PROCESS_PER_MONITOR_DPI_AWARE
        return
    except Exception:
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


def main():
    enable_dpi_awareness()
    # Qt already runs per-monitor aware on Windows; don't let it round scale factors
    os.environ.setdefault("QT_ENABLE_HIGHDPI_SCALING", "1")
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QGuiApplication
    QGuiApplication.setHighDpiScaleFactorRoundingPolicy(Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)

    from PySide6.QtWidgets import QApplication
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from models import APP_NAME
    from theme import apply_dark
    from ui_main import MainWindow

    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setOrganizationName("MacroStudio")
    apply_dark(app)
    w = MainWindow()
    w.show()
    if len(sys.argv) > 1 and os.path.exists(sys.argv[1]):
        w.open_macro(sys.argv[1])
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
