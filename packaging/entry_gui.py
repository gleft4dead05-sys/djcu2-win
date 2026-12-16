"""PyInstaller GUI entry point for DJCU2-Win.exe."""

from __future__ import annotations

import multiprocessing
import sys


def main() -> int:
    multiprocessing.freeze_support()

    if "--smoke-test" in sys.argv:
        from PySide6.QtCore import Qt
        from PySide6.QtGui import QIcon
        from PySide6.QtWidgets import QApplication

        from djcu2.gui.main_window import MainWindow, _resolve_app_icon_path
        from djcu2.gui.theme import apply_theme

        app = QApplication.instance()
        if app is None:
            app = QApplication([sys.argv[0]])
        apply_theme(app)
        icon_path = _resolve_app_icon_path()
        if icon_path is not None:
            app.setWindowIcon(QIcon(str(icon_path)))

        win = MainWindow(auto_detect=False)
        win.show_report_dialog_on_complete = False
        win.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        try:
            win.load_demo_library()
            assert win.track_table.rowCount() == 12, (
                f"Expected 12 demo tracks, got {win.track_table.rowCount()}"
            )
            win.show()
            app.processEvents()
        finally:
            win.close()
            app.processEvents()
        print("DJCU2-Win GUI smoke test OK (12 demo tracks loaded)")
        return 0

    from djcu2.gui.main_window import launch_gui

    return int(launch_gui() or 0)


if __name__ == "__main__":
    raise SystemExit(main())
