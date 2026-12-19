"""Dark-studio PySide6 theme and native Windows/macOS dark title bar helpers."""

from __future__ import annotations

import ctypes
import sys
from typing import Optional

from PySide6.QtGui import QColor, QFont, QPalette
from PySide6.QtWidgets import QApplication, QWidget

COLORS = {
    "bg_root": "#0F1117",
    "bg_panel": "#161A22",
    "bg_card": "#1C212B",
    "bg_elevated": "#242A37",
    "bg_input": "#12151C",
    "bg_hover": "#2A3140",
    "border": "#2D3446",
    "border_focus": "#00C2FF",
    "text_primary": "#F1F5F9",
    "text_secondary": "#94A3B8",
    "text_muted": "#64748B",
    "accent": "#00C2FF",
    "accent_hover": "#33D1FF",
    "accent_pressed": "#0099CC",
    "indigo": "#6366F1",
    "success": "#10B981",
    "success_bg": "#0D2F26",
    "warning": "#F59E0B",
    "warning_bg": "#2E2311",
    "danger": "#EF4444",
    "danger_bg": "#331619",
    "dynamic_grid": "#A855F7",
    "static_grid": "#38BDF8",
}

DARK_STUDIO_STYLESHEET = f"""
* {{
    font-family: "-apple-system", "SF Pro Text", "Helvetica Neue", "Segoe UI", "Inter", "Ubuntu", "Noto Sans", "DejaVu Sans", sans-serif;
    font-size: 12px;
    color: {COLORS["text_primary"]};
}}

QMainWindow, QDialog, QWidget#CentralRoot {{
    background-color: {COLORS["bg_root"]};
}}

QDialog {{
    background-color: #11151D;
    border: 1px solid #364057;
}}

QWidget {{
    background-color: transparent;
}}

QFrame#TopSourceBar,
QFrame#InspectorPanel,
QFrame#OptionsPanel,
QFrame#FooterBar {{
    background-color: {COLORS["bg_panel"]};
    border: 1px solid {COLORS["border"]};
    border-radius: 8px;
}}

QFrame#TargetCard {{
    background-color: {COLORS["bg_card"]};
    border: 1px solid {COLORS["border"]};
    border-radius: 8px;
}}

QFrame#TargetCard[selected="true"] {{
    border: 1px solid {COLORS["accent"]};
    background-color: #1A2433;
}}

QFrame#CuePad {{
    background-color: {COLORS["bg_elevated"]};
    border: 1px solid {COLORS["border"]};
    border-radius: 6px;
}}

QLabel#TitleLabel {{
    font-size: 16px;
    font-weight: 700;
    color: {COLORS["text_primary"]};
}}

QLabel#SectionHeader {{
    font-size: 12px;
    font-weight: 700;
    color: {COLORS["text_secondary"]};
    text-transform: uppercase;
    letter-spacing: 0.6px;
}}

QLabel#MutedLabel {{
    color: {COLORS["text_secondary"]};
    font-size: 11px;
}}

QLabel#BadgeLabel {{
    background-color: {COLORS["bg_elevated"]};
    border: 1px solid {COLORS["border"]};
    border-radius: 4px;
    padding: 2px 6px;
    font-size: 10px;
    font-weight: 600;
    color: {COLORS["text_secondary"]};
}}

QLabel#BadgeLabel[tone="accent"] {{
    background-color: #0E2B3A;
    border-color: #0E5875;
    color: {COLORS["accent"]};
}}

QLabel#BadgeLabel[tone="success"] {{
    background-color: {COLORS["success_bg"]};
    border-color: #16654E;
    color: {COLORS["success"]};
}}

QLabel#BadgeLabel[tone="warning"] {{
    background-color: {COLORS["warning_bg"]};
    border-color: #785311;
    color: {COLORS["warning"]};
}}

QLabel#BadgeLabel[tone="danger"] {{
    background-color: {COLORS["danger_bg"]};
    border-color: #7F232A;
    color: {COLORS["danger"]};
}}

QLabel#BadgeLabel[tone="dynamic"] {{
    background-color: #2A193D;
    border-color: #6B21A8;
    color: #D8B4FE;
}}

QGroupBox {{
    background-color: {COLORS["bg_card"]};
    border: 1px solid {COLORS["border"]};
    border-radius: 8px;
    margin-top: 10px;
    padding: 10px 8px 8px 8px;
    font-weight: 600;
}}

QGroupBox::title {{
    subcontrol-origin: margin;
    subcontrol-position: top left;
    left: 10px;
    padding: 0 6px;
    color: {COLORS["text_secondary"]};
    background-color: {COLORS["bg_panel"]};
}}

QPushButton {{
    background-color: {COLORS["bg_elevated"]};
    border: 1px solid {COLORS["border"]};
    border-radius: 6px;
    padding: 6px 12px;
    font-weight: 600;
    color: {COLORS["text_primary"]};
}}

QPushButton:hover {{
    background-color: {COLORS["bg_hover"]};
    border-color: #414B63;
}}

QPushButton:pressed {{
    background-color: {COLORS["bg_card"]};
}}

QPushButton:disabled {{
    color: {COLORS["text_muted"]};
    background-color: {COLORS["bg_input"]};
    border-color: #222733;
}}

QPushButton[variant="primary"] {{
    background-color: {COLORS["accent"]};
    border-color: {COLORS["accent"]};
    color: #06131A;
    font-weight: 700;
}}

QPushButton[variant="primary"]:hover {{
    background-color: {COLORS["accent_hover"]};
    border-color: {COLORS["accent_hover"]};
}}

QPushButton[variant="primary"]:pressed {{
    background-color: {COLORS["accent_pressed"]};
}}

QPushButton[variant="secondary"] {{
    background-color: #1D2B44;
    border-color: #2D4A7A;
    color: #93C5FD;
}}

QPushButton[variant="secondary"]:hover {{
    background-color: #243656;
}}

QPushButton[variant="danger"] {{
    background-color: {COLORS["danger_bg"]};
    border-color: #7F232A;
    color: #FCA5A5;
}}

QPushButton[variant="danger"]:hover {{
    background-color: #4A1E24;
}}

QPushButton[variant="chip"] {{
    background-color: {COLORS["bg_elevated"]};
    border: 1px solid {COLORS["border"]};
    border-radius: 12px;
    padding: 3px 10px;
    font-size: 11px;
}}

QPushButton[variant="chip"][detected="true"] {{
    border-color: #16654E;
    background-color: {COLORS["success_bg"]};
    color: #6EE7B7;
}}

QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox, QPlainTextEdit, QTextEdit {{
    background-color: {COLORS["bg_input"]};
    border: 1px solid {COLORS["border"]};
    border-radius: 6px;
    padding: 5px 8px;
    color: {COLORS["text_primary"]};
    selection-background-color: {COLORS["accent"]};
    selection-color: #06131A;
}}

QLineEdit:focus, QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus, QPlainTextEdit:focus {{
    border-color: {COLORS["border_focus"]};
}}

QComboBox::drop-down {{
    border: none;
    width: 22px;
}}

QComboBox QAbstractItemView {{
    background-color: {COLORS["bg_card"]};
    border: 1px solid {COLORS["border"]};
    selection-background-color: #1D3549;
    selection-color: {COLORS["text_primary"]};
}}

QCheckBox, QRadioButton {{
    spacing: 6px;
    color: {COLORS["text_primary"]};
}}

QCheckBox::indicator {{
    width: 15px;
    height: 15px;
    border-radius: 4px;
    border: 1px solid #414A60;
    background-color: {COLORS["bg_input"]};
}}

QCheckBox::indicator:checked {{
    background-color: {COLORS["accent"]};
    border-color: {COLORS["accent"]};
}}

QTreeWidget, QTableWidget {{
    background-color: {COLORS["bg_panel"]};
    alternate-background-color: #191E28;
    border: 1px solid {COLORS["border"]};
    border-radius: 6px;
    gridline-color: #232836;
    outline: none;
}}

QTreeWidget::item, QTableWidget::item {{
    padding: 4px 6px;
    border: none;
}}

QTreeWidget::item:selected, QTableWidget::item:selected {{
    background-color: #17354A;
    color: {COLORS["text_primary"]};
}}

QTreeWidget::item:hover, QTableWidget::item:hover {{
    background-color: #202634;
}}

QHeaderView::section {{
    background-color: {COLORS["bg_card"]};
    color: {COLORS["text_secondary"]};
    border: none;
    border-right: 1px solid {COLORS["border"]};
    border-bottom: 1px solid {COLORS["border"]};
    padding: 6px 8px;
    font-weight: 700;
    font-size: 11px;
}}

QScrollArea {{
    border: none;
    background-color: transparent;
}}

QScrollBar:vertical {{
    background-color: {COLORS["bg_root"]};
    width: 10px;
    margin: 0;
    border-radius: 5px;
}}

QScrollBar::handle:vertical {{
    background-color: #31384A;
    min-height: 24px;
    border-radius: 5px;
}}

QScrollBar::handle:vertical:hover {{
    background-color: #465069;
}}

QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical,
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {{
    height: 0px;
    width: 0px;
}}

QScrollBar:horizontal {{
    background-color: {COLORS["bg_root"]};
    height: 10px;
    margin: 0;
    border-radius: 5px;
}}

QScrollBar::handle:horizontal {{
    background-color: #31384A;
    min-width: 24px;
    border-radius: 5px;
}}

QProgressBar {{
    background-color: {COLORS["bg_input"]};
    border: 1px solid {COLORS["border"]};
    border-radius: 5px;
    text-align: center;
    color: {COLORS["text_primary"]};
    font-size: 11px;
    min-height: 16px;
}}

QProgressBar::chunk {{
    background-color: {COLORS["accent"]};
    border-radius: 4px;
}}

QSplitter::handle {{
    background-color: {COLORS["border"]};
}}

QSplitter::handle:horizontal {{
    width: 2px;
}}

QSplitter::handle:vertical {{
    height: 2px;
}}

QToolTip {{
    background-color: {COLORS["bg_elevated"]};
    color: {COLORS["text_primary"]};
    border: 1px solid {COLORS["border"]};
    padding: 4px 8px;
    border-radius: 4px;
}}

QMenuBar {{
    background-color: {COLORS["bg_panel"]};
    color: {COLORS["text_primary"]};
    border-bottom: 1px solid {COLORS["border"]};
    padding: 2px 6px;
}}

QMenuBar::item {{
    background: transparent;
    padding: 4px 10px;
    border-radius: 4px;
}}

QMenuBar::item:selected {{
    background-color: {COLORS["bg_hover"]};
    color: {COLORS["accent"]};
}}

QMenu {{
    background-color: {COLORS["bg_card"]};
    color: {COLORS["text_primary"]};
    border: 1px solid {COLORS["border"]};
    padding: 4px;
}}

QMenu::item {{
    padding: 5px 20px 5px 12px;
    border-radius: 4px;
}}

QMenu::item:selected {{
    background-color: #1D3549;
    color: {COLORS["accent"]};
}}

QMenu::separator {{
    height: 1px;
    background-color: {COLORS["border"]};
    margin: 4px 6px;
}}
"""


def get_stylesheet() -> str:
    """Return the dark-studio PySide6 stylesheet."""
    return DARK_STUDIO_STYLESHEET


def build_dark_palette() -> QPalette:
    """Construct a matching dark QPalette for dialogs and native widgets."""
    palette = QPalette()
    palette.setColor(QPalette.ColorRole.Window, QColor(COLORS["bg_root"]))
    palette.setColor(QPalette.ColorRole.WindowText, QColor(COLORS["text_primary"]))
    palette.setColor(QPalette.ColorRole.Base, QColor(COLORS["bg_input"]))
    palette.setColor(QPalette.ColorRole.AlternateBase, QColor(COLORS["bg_card"]))
    palette.setColor(QPalette.ColorRole.ToolTipBase, QColor(COLORS["bg_elevated"]))
    palette.setColor(QPalette.ColorRole.ToolTipText, QColor(COLORS["text_primary"]))
    palette.setColor(QPalette.ColorRole.Text, QColor(COLORS["text_primary"]))
    palette.setColor(QPalette.ColorRole.Button, QColor(COLORS["bg_elevated"]))
    palette.setColor(QPalette.ColorRole.ButtonText, QColor(COLORS["text_primary"]))
    palette.setColor(QPalette.ColorRole.Highlight, QColor(COLORS["accent"]))
    palette.setColor(QPalette.ColorRole.HighlightedText, QColor("#06131A"))
    return palette


def apply_macos_appearance(widget: Optional[QWidget]) -> bool:
    """Apply dark macOS appearance hints to a top-level widget.

    On macOS, Qt6 automatically uses native dark window chrome when paired with
    a dark QPalette and ``NSRequiresAquaSystemAppearance=False`` in ``Info.plist``.
    """
    if widget is None:
        return False
    if sys.platform == "darwin":
        widget.setPalette(build_dark_palette())
        return True
    return False


def apply_dark_title_bar(widget: Optional[QWidget]) -> bool:
    """Enable native dark title bar on Windows (dwmapi) or macOS (dark palette).

    Returns True if applied, False on Linux/headless/offscreen hosts.
    """
    if widget is None:
        return False
    if sys.platform == "darwin":
        return apply_macos_appearance(widget)
    if sys.platform != "win32":
        return False
    try:
        hwnd = int(widget.winId())
    except Exception:
        return False
    if not hwnd:
        return False

    try:
        dwmapi = ctypes.windll.dwmapi
        value = ctypes.c_int(1)
        # 20 = DWMWA_USE_IMMERSIVE_DARK_MODE (Win10 20H1+ / Win11)
        # 19 = older Win10 Insider builds
        for attr in (20, 19):
            res = dwmapi.DwmSetWindowAttribute(
                ctypes.c_void_p(hwnd),
                ctypes.c_uint(attr),
                ctypes.byref(value),
                ctypes.sizeof(value),
            )
            if res == 0:
                return True
    except Exception:
        return False
    return False


def apply_theme(app: Optional[QApplication] = None, widget: Optional[QWidget] = None) -> None:
    """Apply the dark-studio stylesheet and palette to QApplication / QWidget."""
    target_app = app or QApplication.instance()
    if isinstance(target_app, QApplication):
        target_app.setStyle("Fusion")
        target_app.setPalette(build_dark_palette())
        if sys.platform == "darwin":
            target_app.setFont(QFont("SF Pro Text", 10))
        elif sys.platform == "win32":
            target_app.setFont(QFont("Segoe UI", 9))
        else:
            target_app.setFont(QFont("DejaVu Sans", 9))
        target_app.setStyleSheet(DARK_STUDIO_STYLESHEET)
    if widget is not None:
        widget.setStyleSheet(DARK_STUDIO_STYLESHEET)
        apply_dark_title_bar(widget)
