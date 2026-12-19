"""Dual Pioneer Rekordbox + Denon Engine DJ USB sync panel, worker, and report dialog."""

from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
import sys
from typing import Any, Optional

from PySide6.QtCore import QObject, Qt, QThread, Signal
from PySide6.QtGui import QColor, QMouseEvent
from PySide6.QtWidgets import (
    QAbstractItemView,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QSizePolicy,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from djcu2.core.model import ConversionOptions, Library, NormalizationMode, TargetResult
from djcu2.core.usb import (
    DualUSBOptions,
    DualUSBReport,
    DualUSBSyncEngine,
    DualUSBSyncMode,
    USBDriveInfo,
    detect_usb_drives,
    inspect_usb_target,
)
from djcu2.gui.theme import COLORS, apply_dark_title_bar
from djcu2.gui.widgets import make_badge

_DEFAULT_ESTIMATED_TRACK_BYTES = 10 * 1024 * 1024  # 10 MB fallback when track size is unknown

_USB_PANEL_QSS = f"""
QFrame#DriveStatusCard {{
    background-color: {COLORS["bg_card"]};
    border: 1px solid {COLORS["border"]};
    border-radius: 8px;
}}
QFrame#WorkflowCard {{
    background-color: {COLORS["bg_card"]};
    border: 1px solid {COLORS["border"]};
    border-radius: 8px;
}}
QFrame#WorkflowCard[selected="true"] {{
    background-color: #1A2433;
    border: 1px solid {COLORS["accent"]};
}}
QFrame#SavingsCard {{
    background-color: #13222E;
    border: 1px solid #1E4B63;
    border-radius: 8px;
}}
QFrame#SyncSummaryCard {{
    background-color: {COLORS["bg_card"]};
    border: 1px solid {COLORS["border"]};
    border-radius: 8px;
}}
QFrame#SyncSummaryCard[synced="true"] {{
    background-color: #102620;
    border: 1px solid #16654E;
}}
QRadioButton::indicator {{
    width: 15px;
    height: 15px;
    border-radius: 8px;
    border: 1px solid #4B5563;
    background-color: {COLORS["bg_input"]};
}}
QRadioButton::indicator:checked {{
    border: 4px solid {COLORS["accent"]};
    background-color: #06131A;
}}
"""


def _format_bytes(num_bytes: int) -> str:
    """Format byte counts into human-readable units."""
    value = float(max(0, int(num_bytes)))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024.0 or unit == "TB":
            if unit in ("B", "KB"):
                return f"{value:.0f} {unit}"
            return f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{value:.1f} TB"


def _set_badge_state(badge: QLabel, text: str, tone: str = "neutral", tooltip: str = "") -> None:
    """Update a BadgeLabel's text, tone property, and style polish."""
    badge.setText(text)
    badge.setProperty("tone", "" if tone == "neutral" else tone)
    if tooltip:
        badge.setToolTip(tooltip)
    badge.style().unpolish(badge)
    badge.style().polish(badge)


class DualUSBWorker(QThread):
    """Background worker executing DualUSBSyncEngine.sync()."""

    progress_updated = Signal(int, int, str)
    finished_report = Signal(object)
    failed = Signal(str)

    def __init__(
        self,
        usb_root: str,
        options: DualUSBOptions,
        source_library: Optional[Library] = None,
        parent: Optional[QObject] = None,
    ) -> None:
        super().__init__(parent)
        self.usb_root = usb_root
        self.options = options
        self.source_library = source_library

    def run(self) -> None:
        try:
            engine = DualUSBSyncEngine()

            def _cb(current: int, total: int, message: str) -> None:
                self.progress_updated.emit(current, total, message)

            report = engine.sync(
                usb_root=self.usb_root,
                source_library=self.source_library,
                options=self.options,
                progress_cb=_cb,
            )
            self.finished_report.emit(report)
        except Exception as exc:
            self.failed.emit(str(exc))


class DualUSBReportDialog(QDialog):
    """Modal summary dialog for DualUSBReport with Export JSON & Export Markdown buttons."""

    def __init__(
        self,
        report: DualUSBReport,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.report = report
        title_suffix = " (Dry-Run Preview)" if report.dry_run else ""
        self.setWindowTitle(f"Dual USB Sync Report{title_suffix}")
        self.resize(980, 580)
        self.setAutoFillBackground(True)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        apply_dark_title_bar(self)

        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        # Summary header grid
        summary_frame = QFrame()
        summary_frame.setObjectName("InspectorPanel")
        grid = QGridLayout(summary_frame)
        grid.setContentsMargins(12, 10, 12, 10)
        grid.setSpacing(8)

        title_lbl = QLabel(f"Dual USB Sync Summary{title_suffix}")
        title_lbl.setObjectName("TitleLabel")
        grid.addWidget(title_lbl, 0, 0, 1, 3)

        status_text = (
            "DRY-RUN OK"
            if (report.success and report.dry_run)
            else ("SYNCED OK" if report.success else "FAILED")
        )
        status_tone = "warning" if report.dry_run else ("success" if report.success else "danger")
        status_badge = make_badge(status_text, status_tone)
        grid.addWidget(status_badge, 0, 3, alignment=Qt.AlignmentFlag.AlignRight)

        mode_name = report.mode.value if isinstance(report.mode, DualUSBSyncMode) else str(report.mode)
        grid.addWidget(QLabel(f"Mode: {mode_name}"), 1, 0)
        grid.addWidget(QLabel(f"Tracks Synced: {report.tracks_synced}"), 1, 1)
        grid.addWidget(
            QLabel(
                f"Audio: {report.audio_files_copied} copied · "
                f"{report.audio_files_skipped_existing} skipped · "
                f"{report.audio_files_in_place} in-place"
            ),
            1,
            2,
            1,
            2,
        )

        grid.addWidget(QLabel(f"USB Root: {report.usb_root}"), 2, 0, 1, 2)
        grid.addWidget(QLabel(f"Bytes Copied: {_format_bytes(report.bytes_copied)}"), 2, 2)
        saved_lbl = QLabel(f"Saved by Sharing: {_format_bytes(report.bytes_saved_by_sharing)}")
        saved_lbl.setStyleSheet(f"font-weight: 700; color: {COLORS['success']};")
        grid.addWidget(saved_lbl, 2, 3)

        drive = report.drive_info
        manifest_txt = report.manifest_path or "(Not written in dry-run)"
        meta_lbl = QLabel(
            f"Drive: {drive.label or 'Folder'} ({drive.filesystem or 'Unknown'})  •  "
            f"Missing Audio: {report.audio_files_missing}  •  Manifest: {manifest_txt}"
        )
        meta_lbl.setObjectName("MutedLabel")
        grid.addWidget(meta_lbl, 3, 0, 1, 4)

        layout.addWidget(summary_frame)

        # Target results table (Rekordbox USB + Engine DJ)
        self.table = QTableWidget(0, 9)
        self.table.setHorizontalHeaderLabels([
            "Format",
            "Status",
            "Tracks",
            "Lists",
            "Hot",
            "Mem",
            "Loops",
            "Grids",
            "Target Path",
        ])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(8, QHeaderView.ResizeMode.Stretch)
        self.table.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setAlternatingRowColors(True)

        results: list[TargetResult] = [
            res for res in (report.rekordbox_result, report.engine_result) if res is not None
        ]
        for r in results:
            row = self.table.rowCount()
            self.table.insertRow(row)
            status = (
                "DRY-RUN"
                if (r.success and r.dry_run)
                else ("OK" if r.success else f"FAILED: {r.error or ''}")
            )
            self.table.setItem(row, 0, QTableWidgetItem(r.target_format.value))
            status_item = QTableWidgetItem(status)
            status_item.setForeground(
                QColor(
                    COLORS["warning"]
                    if r.dry_run
                    else (COLORS["success"] if r.success else COLORS["danger"])
                )
            )
            self.table.setItem(row, 1, status_item)
            self.table.setItem(row, 2, QTableWidgetItem(f"{r.tracks_written} ({r.tracks_added}/{r.tracks_updated})"))
            self.table.setItem(row, 3, QTableWidgetItem(str(r.playlists_written)))
            self.table.setItem(row, 4, QTableWidgetItem(str(r.hot_cues_written)))
            self.table.setItem(row, 5, QTableWidgetItem(str(r.memory_cues_written)))
            self.table.setItem(row, 6, QTableWidgetItem(str(r.loops_written)))
            self.table.setItem(
                row, 7, QTableWidgetItem(f"{r.beatgrids_written} ({r.dynamic_beatgrids_written})")
            )
            self.table.setItem(row, 8, QTableWidgetItem(r.target_path))

        layout.addWidget(self.table, 2)

        # Markdown preview
        self.preview_edit = QPlainTextEdit()
        self.preview_edit.setReadOnly(True)
        self.preview_edit.setPlainText(report.to_markdown())
        self.preview_edit.setMaximumHeight(175)
        layout.addWidget(self.preview_edit, 1)

        # Export & Close buttons
        btn_row = QHBoxLayout()
        self.export_json_btn = QPushButton("Export JSON")
        self.export_json_btn.clicked.connect(self._on_export_json)
        self.export_md_btn = QPushButton("Export Markdown")
        self.export_md_btn.clicked.connect(self._on_export_markdown)
        self.close_btn = QPushButton("Close")
        self.close_btn.setProperty("variant", "primary")
        self.close_btn.clicked.connect(self.accept)

        btn_row.addWidget(self.export_json_btn)
        btn_row.addWidget(self.export_md_btn)
        btn_row.addStretch()
        btn_row.addWidget(self.close_btn)
        layout.addLayout(btn_row)

    def export_json(self, file_path: str) -> str:
        """Write DualUSBReport JSON to file_path and return the path."""
        out = Path(file_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(self.report.to_dict(), indent=2), encoding="utf-8")
        return str(out)

    def export_markdown(self, file_path: str) -> str:
        """Write DualUSBReport Markdown to file_path and return the path."""
        out = Path(file_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(self.report.to_markdown(), encoding="utf-8")
        return str(out)

    def _on_export_json(self) -> None:
        chosen, _ = QFileDialog.getSaveFileName(
            self, "Export Dual USB Report (JSON)", "dual_usb_report.json", "JSON Files (*.json)"
        )
        if chosen:
            self.export_json(chosen)

    def _on_export_markdown(self) -> None:
        chosen, _ = QFileDialog.getSaveFileName(
            self, "Export Dual USB Report (Markdown)", "dual_usb_report.md", "Markdown Files (*.md)"
        )
        if chosen:
            self.export_markdown(chosen)


class _WorkflowCard(QFrame):
    """Clickable radio workflow card representing a DualUSBSyncMode."""

    def __init__(
        self,
        mode: DualUSBSyncMode,
        title: str,
        description: str,
        badge_text: str,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.mode = mode
        self.setObjectName("WorkflowCard")
        self.setProperty("selected", "false")
        self.setCursor(Qt.CursorShape.PointingHandCursor)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 9, 12, 9)
        layout.setSpacing(4)

        top = QHBoxLayout()
        top.setSpacing(8)
        self.radio = QRadioButton(title)
        self.radio.setStyleSheet("font-weight: 700; font-size: 12px;")
        self.radio.toggled.connect(self._on_toggled)
        top.addWidget(self.radio, 1)

        self.badge = make_badge(badge_text, "accent")
        top.addWidget(self.badge)
        layout.addLayout(top)

        self.desc_label = QLabel(description)
        self.desc_label.setWordWrap(True)
        self.desc_label.setObjectName("MutedLabel")
        layout.addWidget(self.desc_label)

        self.hint_label = QLabel("")
        self.hint_label.setStyleSheet(f"font-size: 11px; color: {COLORS['accent']};")
        self.hint_label.setVisible(False)
        layout.addWidget(self.hint_label)

    def set_hint(self, text: str) -> None:
        self.hint_label.setText(text)
        self.hint_label.setVisible(bool(text))

    def _on_toggled(self, checked: bool) -> None:
        self.setProperty("selected", "true" if checked else "false")
        self.style().unpolish(self)
        self.style().polish(self)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.radio.setChecked(True)
        super().mousePressEvent(event)


class DualUSBPanel(QWidget):
    """Dual Pioneer Rekordbox + Denon Engine DJ USB synchronization tab panel."""

    sync_finished = Signal(object)
    drive_changed = Signal(object)

    def __init__(
        self,
        backup_dir: Optional[str] = None,
        auto_detect: bool = True,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._backup_dir = backup_dir
        self._source_library: Optional[Library] = None
        self._selected_playlists: Optional[list[str]] = None
        self._total_playlists: int = 0
        self._detected_drives: list[USBDriveInfo] = []
        self._drive_info: Optional[USBDriveInfo] = None
        self._worker: Optional[DualUSBWorker] = None
        self._populating_combo = False

        self.last_report: Optional[DualUSBReport] = None
        self.last_report_dialog: Optional[DualUSBReportDialog] = None
        self.show_report_dialog_on_complete: bool = True

        self.setStyleSheet(_USB_PANEL_QSS)
        self._build_ui()

        if auto_detect:
            self.refresh_usb_drives()
        else:
            self._populate_usb_combo([])
            self._set_drive_info(None)

        self._update_space_savings()
        self._update_summary()

    # ------------------------------------------------------------------
    # UI Construction
    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(8)

        root.addWidget(self._build_drive_bar())

        # Middle area: Left (Workflow Cards + Last Sync Summary) | Right (Options + Space Savings)
        mid_row = QHBoxLayout()
        mid_row.setSpacing(8)

        left_container = QWidget()
        left_container.setMinimumWidth(520)
        left_col = QVBoxLayout(left_container)
        left_col.setContentsMargins(0, 0, 0, 0)
        left_col.setSpacing(8)
        left_col.addWidget(self._build_workflow_box())
        left_col.addWidget(self._build_last_sync_card())
        left_col.addStretch()

        right_scroll = QScrollArea()
        right_scroll.setWidgetResizable(True)
        right_scroll.setMinimumWidth(420)
        right_scroll.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        right_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        right_container = QWidget()
        right_col = QVBoxLayout(right_container)
        right_col.setContentsMargins(0, 0, 4, 0)
        right_col.setSpacing(8)
        right_col.addWidget(self._build_options_box())
        right_col.addWidget(self._build_savings_card())
        right_col.addStretch()
        right_scroll.setWidget(right_container)

        mid_row.addWidget(left_container, 6)
        mid_row.addWidget(right_scroll, 5)
        root.addLayout(mid_row, 1)

        root.addWidget(self._build_footer_bar())

    def _build_drive_bar(self) -> QFrame:
        bar = QFrame()
        bar.setObjectName("InspectorPanel")
        layout = QVBoxLayout(bar)
        layout.setContentsMargins(12, 9, 12, 9)
        layout.setSpacing(8)

        # Row 1: Header + Rescan / Browse
        hdr_row = QHBoxLayout()
        hdr_row.setSpacing(8)
        title = QLabel("Dual Rekordbox + Engine DJ USB")
        title.setObjectName("TitleLabel")
        hdr_row.addWidget(title)

        subtitle = QLabel("Single shared audio folder on USB — zero duplicate audio files")
        subtitle.setObjectName("MutedLabel")
        hdr_row.addWidget(subtitle)
        hdr_row.addStretch()

        self.rescan_btn = QPushButton("Re-Scan USBs")
        self.rescan_btn.setToolTip("Scan connected removable/USB drives (read-only)")
        self.rescan_btn.clicked.connect(self.refresh_usb_drives)
        hdr_row.addWidget(self.rescan_btn)

        self.browse_usb_btn = QPushButton("Browse Folder...")
        self.browse_usb_btn.setProperty("variant", "secondary")
        self.browse_usb_btn.clicked.connect(self._on_browse_folder)
        hdr_row.addWidget(self.browse_usb_btn)
        layout.addLayout(hdr_row)

        # Row 2: USB Drive Dropdown + Direct Path Edit
        sel_row = QHBoxLayout()
        sel_row.setSpacing(8)

        sel_row.addWidget(QLabel("Detected USB:"))
        self.usb_combo = QComboBox()
        self.usb_combo.setMinimumWidth(250)
        self.usb_combo.currentIndexChanged.connect(self._on_combo_changed)
        sel_row.addWidget(self.usb_combo, 2)

        sel_row.addWidget(QLabel("Target Root:"))
        self.usb_path_edit = QLineEdit()
        self.usb_path_edit.setPlaceholderText(
            "e.g. E:\\ (Windows), /media/user/DJUSB (Linux), or /Volumes/DJ_USB (macOS)"
        )
        self.usb_path_edit.textChanged.connect(self._on_path_text_changed)
        sel_row.addWidget(self.usb_path_edit, 3)

        self.inspect_btn = QPushButton("Inspect")
        self.inspect_btn.clicked.connect(lambda: self.inspect_target_path(self.usb_path_edit.text().strip()))
        sel_row.addWidget(self.inspect_btn)
        layout.addLayout(sel_row)

        # Row 3: Live Drive Status Card
        self.drive_status_card = QFrame()
        self.drive_status_card.setObjectName("DriveStatusCard")
        card_layout = QVBoxLayout(self.drive_status_card)
        card_layout.setContentsMargins(10, 8, 10, 8)
        card_layout.setSpacing(6)

        top_info = QHBoxLayout()
        top_info.setSpacing(8)

        self.drive_title_label = QLabel("No USB target selected")
        self.drive_title_label.setStyleSheet("font-weight: 700; font-size: 13px;")
        self.drive_title_label.setMinimumWidth(0)
        self.drive_title_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        top_info.addWidget(self.drive_title_label, 1)

        self.drive_type_badge = make_badge("—")
        top_info.addWidget(self.drive_type_badge)

        self.fs_badge = make_badge("FS: —")
        top_info.addWidget(self.fs_badge)

        self.rekordbox_badge = make_badge("Rekordbox USB: Not Found")
        top_info.addWidget(self.rekordbox_badge)

        self.engine_badge = make_badge("Engine DJ: Not Found")
        top_info.addWidget(self.engine_badge)

        card_layout.addLayout(top_info)

        space_row = QHBoxLayout()
        space_row.setSpacing(8)
        self.free_space_label = QLabel("Free Space: —")
        self.free_space_label.setObjectName("MutedLabel")
        self.free_space_label.setMinimumWidth(190)
        space_row.addWidget(self.free_space_label)

        self.free_space_bar = QProgressBar()
        self.free_space_bar.setRange(0, 100)
        self.free_space_bar.setValue(0)
        self.free_space_bar.setFormat("—")
        space_row.addWidget(self.free_space_bar, 1)
        card_layout.addLayout(space_row)

        self.drive_warning_label = QLabel("")
        self.drive_warning_label.setWordWrap(True)
        self.drive_warning_label.setStyleSheet(
            f"background-color: {COLORS['danger_bg']}; border: 1px solid #991B1B; "
            f"border-radius: 5px; padding: 4px 8px; color: #FCA5A5; font-weight: 600; font-size: 11px;"
        )
        self.drive_warning_label.setVisible(False)
        card_layout.addWidget(self.drive_warning_label)

        layout.addWidget(self.drive_status_card)
        return bar

    def _build_workflow_box(self) -> QGroupBox:
        box = QGroupBox("Workflow Mode")
        layout = QVBoxLayout(box)
        layout.setSpacing(8)

        self.mode_button_group = QButtonGroup(self)
        self.workflow_cards: dict[DualUSBSyncMode, _WorkflowCard] = {}

        specs = [
            (
                DualUSBSyncMode.DUAL_FROM_SOURCE,
                "Build / Sync Dual USB from Loaded Library",
                "Copies audio once into a shared USB subfolder (e.g. Contents/) and writes both "
                "Pioneer export.pdb (+ USBANLZ) and Denon Engine DJ m.db pointing to the same files.",
                "FULL DUAL SYNC",
            ),
            (
                DualUSBSyncMode.ADD_ENGINE_TO_REKORDBOX_USB,
                "Add Engine DJ to Existing Rekordbox USB",
                "Reads PIONEER/rekordbox/export.pdb strictly read-only and generates Engine Library/Database2/m.db "
                "pointing in-place to your existing USB audio — zero audio files copied.",
                "IN-PLACE ADD",
            ),
            (
                DualUSBSyncMode.ADD_REKORDBOX_TO_ENGINE_USB,
                "Add Rekordbox to Existing Engine DJ USB",
                "Reads Engine Library/Database2/m.db strictly read-only and generates PIONEER/rekordbox/export.pdb "
                "(+ USBANLZ) pointing in-place to your existing Engine audio — zero duplication.",
                "IN-PLACE ADD",
            ),
        ]

        for mode, title, desc, badge in specs:
            card = _WorkflowCard(mode, title, desc, badge, self)
            self.mode_button_group.addButton(card.radio)
            self.workflow_cards[mode] = card
            layout.addWidget(card)

        self.mode_dual_radio = self.workflow_cards[DualUSBSyncMode.DUAL_FROM_SOURCE].radio
        self.mode_add_engine_radio = self.workflow_cards[DualUSBSyncMode.ADD_ENGINE_TO_REKORDBOX_USB].radio
        self.mode_add_rekordbox_radio = self.workflow_cards[DualUSBSyncMode.ADD_REKORDBOX_TO_ENGINE_USB].radio

        self.mode_dual_radio.setChecked(True)
        for card in self.workflow_cards.values():
            card.radio.toggled.connect(self._on_mode_changed)
        self._update_source_hint()
        return box

    def _build_last_sync_card(self) -> QFrame:
        self.last_sync_card = QFrame()
        self.last_sync_card.setObjectName("SyncSummaryCard")
        self.last_sync_card.setProperty("synced", "false")
        layout = QVBoxLayout(self.last_sync_card)
        layout.setContentsMargins(12, 9, 12, 9)
        layout.setSpacing(5)

        hdr = QHBoxLayout()
        hdr_lbl = QLabel("Last Dual USB Sync Summary")
        hdr_lbl.setObjectName("SectionHeader")
        hdr.addWidget(hdr_lbl)
        hdr.addStretch()
        self.last_sync_status_badge = make_badge("No sync run yet")
        hdr.addWidget(self.last_sync_status_badge)
        layout.addLayout(hdr)

        self.last_sync_details_label = QLabel(
            "Run Dry-Run USB Preview or Sync Dual Rekordbox + Engine USB to view sync metrics and manifest status."
        )
        self.last_sync_details_label.setWordWrap(True)
        self.last_sync_details_label.setObjectName("MutedLabel")
        layout.addWidget(self.last_sync_details_label)

        self.view_report_btn = QPushButton("Open Full Report...")
        self.view_report_btn.setEnabled(False)
        self.view_report_btn.clicked.connect(self._open_last_report_dialog)
        btn_row = QHBoxLayout()
        btn_row.addStretch()
        btn_row.addWidget(self.view_report_btn)
        layout.addLayout(btn_row)

        return self.last_sync_card

    def _build_options_box(self) -> QGroupBox:
        box = QGroupBox("Sync Options")
        layout = QVBoxLayout(box)
        layout.setSpacing(7)

        subdir_row = QHBoxLayout()
        subdir_row.addWidget(QLabel("Shared Audio Subfolder:"))
        self.audio_subdir_edit = QLineEdit("Contents")
        self.audio_subdir_edit.setPlaceholderText("Contents")
        self.audio_subdir_edit.textChanged.connect(self._update_summary)
        subdir_row.addWidget(self.audio_subdir_edit, 1)
        layout.addLayout(subdir_row)

        self.copy_audio_chk = QCheckBox("Copy audio files to shared USB folder")
        self.copy_audio_chk.setChecked(True)
        self.copy_audio_chk.toggled.connect(self._on_option_toggled)
        layout.addWidget(self.copy_audio_chk)

        self.verify_hash_chk = QCheckBox("Verify copied audio with SHA-256")
        self.verify_hash_chk.setChecked(False)
        layout.addWidget(self.verify_hash_chk)

        self.use_selected_playlists_chk = QCheckBox("Use selected playlists from Library Converter")
        self.use_selected_playlists_chk.setChecked(True)
        self.use_selected_playlists_chk.toggled.connect(self._on_option_toggled)
        layout.addWidget(self.use_selected_playlists_chk)

        self.auto_backup_chk = QCheckBox("Auto-backup existing USB databases before writing")
        self.auto_backup_chk.setChecked(True)
        layout.addWidget(self.auto_backup_chk)

        key_row = QHBoxLayout()
        key_row.addWidget(QLabel("Key Format:"))
        self.key_format_combo = QComboBox()
        self.key_format_combo.addItem("Camelot (8A)", "camelot")
        self.key_format_combo.addItem("Open Key (1m)", "open_key")
        self.key_format_combo.addItem("Musical (Am)", "musical")
        key_row.addWidget(self.key_format_combo, 1)
        layout.addLayout(key_row)

        offset_row = QHBoxLayout()
        offset_row.addWidget(QLabel("MP3 Cue Offset:"))
        self.cue_offset_spin = QDoubleSpinBox()
        self.cue_offset_spin.setRange(-250.0, 250.0)
        self.cue_offset_spin.setSingleStep(1.0)
        self.cue_offset_spin.setDecimals(1)
        self.cue_offset_spin.setSuffix(" ms")
        self.cue_offset_spin.setValue(0.0)
        offset_row.addWidget(self.cue_offset_spin, 1)
        layout.addLayout(offset_row)

        norm_row = QHBoxLayout()
        norm_row.addWidget(QLabel("Volume Normalize:"))
        self.norm_mode_combo = QComboBox()
        self.norm_mode_combo.addItem("Off", NormalizationMode.OFF.value)
        self.norm_mode_combo.addItem("Metadata Only (Autogain)", NormalizationMode.METADATA.value)
        self.norm_mode_combo.addItem("USB Audio Copy (Two-Pass LUFS)", NormalizationMode.AUDIO.value)
        self.norm_mode_combo.addItem("Both (Metadata + USB Audio)", NormalizationMode.BOTH.value)
        self.norm_mode_combo.currentIndexChanged.connect(self._on_usb_norm_mode_changed)
        norm_row.addWidget(self.norm_mode_combo, 1)
        layout.addLayout(norm_row)

        lufs_row = QHBoxLayout()
        lufs_row.addWidget(QLabel("Target LUFS:"))
        self.target_lufs_spin = QDoubleSpinBox()
        self.target_lufs_spin.setRange(-24.0, -5.0)
        self.target_lufs_spin.setSingleStep(0.5)
        self.target_lufs_spin.setDecimals(1)
        self.target_lufs_spin.setSuffix(" LUFS")
        self.target_lufs_spin.setValue(-9.0)
        lufs_row.addWidget(self.target_lufs_spin, 1)
        lufs_row.addWidget(QLabel("True Peak:"))
        self.true_peak_spin = QDoubleSpinBox()
        self.true_peak_spin.setRange(-6.0, 0.0)
        self.true_peak_spin.setSingleStep(0.1)
        self.true_peak_spin.setDecimals(1)
        self.true_peak_spin.setSuffix(" dBTP")
        self.true_peak_spin.setValue(-1.0)
        lufs_row.addWidget(self.true_peak_spin, 1)
        layout.addLayout(lufs_row)

        self.write_replaygain_chk = QCheckBox("Write ReplayGain tags to USB copies")
        self.write_replaygain_chk.setChecked(False)
        layout.addWidget(self.write_replaygain_chk)
        self._on_usb_norm_mode_changed()

        return box

    def _build_savings_card(self) -> QFrame:
        self.savings_card = QFrame()
        self.savings_card.setObjectName("SavingsCard")
        layout = QVBoxLayout(self.savings_card)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(5)

        hdr = QHBoxLayout()
        title = QLabel("Estimated Single-Copy Space Savings")
        title.setObjectName("SectionHeader")
        hdr.addWidget(title)
        hdr.addStretch()
        self.savings_badge = make_badge("50% Saved", "success")
        hdr.addWidget(self.savings_badge)
        layout.addLayout(hdr)

        grid = QGridLayout()
        grid.setSpacing(4)
        grid.addWidget(QLabel("Single Shared USB Copy:"), 0, 0)
        self.savings_single_label = QLabel("0 B")
        self.savings_single_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.savings_single_label.setStyleSheet("font-weight: 600;")
        grid.addWidget(self.savings_single_label, 0, 1)

        grid.addWidget(QLabel("Separate RB + Engine Copies (2x):"), 1, 0)
        self.savings_dual_label = QLabel("0 B")
        self.savings_dual_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.savings_dual_label.setObjectName("MutedLabel")
        grid.addWidget(self.savings_dual_label, 1, 1)

        grid.addWidget(QLabel("Estimated Space Saved:"), 2, 0)
        self.savings_saved_label = QLabel("0 B")
        self.savings_saved_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.savings_saved_label.setStyleSheet(f"font-weight: 700; font-size: 13px; color: {COLORS['success']};")
        grid.addWidget(self.savings_saved_label, 2, 1)
        layout.addLayout(grid)

        self.savings_note_label = QLabel("Load a library or select an existing DJ USB to estimate space savings.")
        self.savings_note_label.setWordWrap(True)
        self.savings_note_label.setObjectName("MutedLabel")
        layout.addWidget(self.savings_note_label)

        return self.savings_card

    def _build_footer_bar(self) -> QFrame:
        bar = QFrame()
        bar.setObjectName("FooterBar")
        layout = QVBoxLayout(bar)
        layout.setContentsMargins(12, 8, 12, 8)
        layout.setSpacing(6)

        top_row = QHBoxLayout()
        top_row.setSpacing(10)

        self.usb_summary_label = QLabel("Select a target USB drive or folder")
        self.usb_summary_label.setStyleSheet("font-weight: 600; color: #CBD5E1;")
        self.usb_summary_label.setMinimumWidth(0)
        self.usb_summary_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        top_row.addWidget(self.usb_summary_label, 1)

        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setFixedWidth(200)
        top_row.addWidget(self.progress_bar)

        self.dry_run_btn = QPushButton("Dry-Run USB Preview")
        self.dry_run_btn.setProperty("variant", "secondary")
        self.dry_run_btn.clicked.connect(lambda: self.start_sync(dry_run=True))
        top_row.addWidget(self.dry_run_btn)

        self.sync_btn = QPushButton("Sync Dual Rekordbox + Engine USB")
        self.sync_btn.setProperty("variant", "primary")
        self.sync_btn.clicked.connect(lambda: self.start_sync(dry_run=False))
        top_row.addWidget(self.sync_btn)

        layout.addLayout(top_row)

        self.status_log = QPlainTextEdit()
        self.status_log.setReadOnly(True)
        self.status_log.setMaximumHeight(64)
        self.status_log.setPlaceholderText("Dual USB sync log...")
        layout.addWidget(self.status_log)

        return bar

    # ------------------------------------------------------------------
    # Drive Discovery & Inspection
    # ------------------------------------------------------------------
    def log_status(self, message: str) -> None:
        stamp = datetime.now().strftime("%H:%M:%S")
        self.status_log.appendPlainText(f"[{stamp}] {message}")

    def refresh_usb_drives(self) -> list[USBDriveInfo]:
        """Scan connected USB drives via detect_usb_drives() and populate dropdown."""
        try:
            drives = list(detect_usb_drives())
        except Exception as exc:
            drives = []
            self.log_status(f"USB scan failed: {exc}")

        self._detected_drives = drives
        self._populate_usb_combo(drives)

        if drives:
            self.log_status(f"Detected {len(drives)} USB drive(s).")
            if not self.usb_path_edit.text().strip():
                self.set_target_path(drives[0].root_path)
        else:
            self.log_status("No removable USB drives detected; use Browse Folder... for any target directory.")
        return drives

    def _populate_usb_combo(self, drives: list[USBDriveInfo]) -> None:
        self._populating_combo = True
        self.usb_combo.clear()
        if not drives:
            self.usb_combo.addItem("(No removable USB drives — use Browse Folder...)", "")
        else:
            for d in drives:
                lbl = d.label or "USB Drive"
                fs = d.filesystem or "?"
                free_str = _format_bytes(d.free_bytes) if d.total_bytes else "?"
                badges = []
                if d.has_rekordbox:
                    badges.append("RB")
                if d.has_engine_dj:
                    badges.append("Engine")
                suffix = f" [{'+'.join(badges)}]" if badges else ""
                self.usb_combo.addItem(
                    f"{lbl} ({d.root_path}) — {fs}, {free_str} free{suffix}",
                    d.root_path,
                )
        self._populating_combo = False

    def _on_combo_changed(self, idx: int) -> None:
        if self._populating_combo or idx < 0:
            return
        root = self.usb_combo.itemData(idx)
        if root:
            self.set_target_path(str(root))

    def _on_browse_folder(self) -> None:
        default_dir = str(Path.home())
        if sys.platform == "darwin" and Path("/Volumes").is_dir():
            default_dir = "/Volumes"
        elif sys.platform.startswith("linux"):
            for cand in (Path("/run/media"), Path("/media")):
                if cand.is_dir():
                    default_dir = str(cand)
                    break
        start_dir = self.usb_path_edit.text().strip() or default_dir
        chosen = QFileDialog.getExistingDirectory(
            self, "Select Target USB Drive or Folder", start_dir
        )
        if chosen:
            self.set_target_path(chosen)

    def _on_path_text_changed(self, text: str) -> None:
        cleaned = text.strip()
        if cleaned and Path(cleaned).exists():
            self.inspect_target_path(cleaned)
        else:
            self._set_drive_info(None)
        self._update_summary()

    def set_target_path(self, path: str) -> Optional[USBDriveInfo]:
        """Set the target USB root path and inspect it."""
        self.usb_path_edit.setText(path)
        return self.inspect_target_path(path)

    def inspect_target_path(self, path: str) -> Optional[USBDriveInfo]:
        """Inspect a USB drive or folder path and update the Drive Status Card."""
        cleaned = path.strip()
        if not cleaned:
            self._set_drive_info(None)
            return None
        try:
            info = inspect_usb_target(cleaned)
        except Exception as exc:
            self.log_status(f"Inspect failed for {cleaned}: {exc}")
            self._set_drive_info(None)
            return None
        self._set_drive_info(info)
        return info

    def _set_drive_info(self, info: Optional[USBDriveInfo]) -> None:
        self._drive_info = info
        if info is None:
            self.drive_title_label.setText("No valid USB target selected")
            _set_badge_state(self.drive_type_badge, "—", "neutral")
            _set_badge_state(self.fs_badge, "FS: —", "neutral")
            _set_badge_state(self.rekordbox_badge, "Rekordbox USB: Not Found", "neutral")
            _set_badge_state(self.engine_badge, "Engine DJ: Not Found", "neutral")
            self.free_space_label.setText("Free Space: —")
            self.free_space_bar.setRange(0, 100)
            self.free_space_bar.setValue(0)
            self.free_space_bar.setFormat("—")
            self.drive_warning_label.setVisible(False)
            self.drive_changed.emit(None)
            self._update_summary()
            return

        label_part = info.label or Path(info.root_path).name or info.root_path
        self.drive_title_label.setText(f"{label_part}  ({info.root_path})")
        _set_badge_state(self.drive_type_badge, info.drive_type or "Target", "neutral")

        fs_upper = (info.filesystem or "Unknown").upper()
        is_ntfs = "NTFS" in fs_upper
        is_apfs = "APFS" in fs_upper
        if is_ntfs or is_apfs:
            fs_label = "APFS" if is_apfs else "NTFS"
            _set_badge_state(
                self.fs_badge,
                f"⚠ {info.filesystem or fs_label} (NOT CDJ-COMPATIBLE)",
                "danger",
                (
                    f"{fs_label} is not supported on Pioneer CDJ/XDJ or Denon Engine OS standalone players. "
                    "Format as FAT32, exFAT, or HFS+ before exporting."
                ),
            )
        elif any(tok in fs_upper for tok in ("FAT32", "FAT", "MS-DOS", "MSDOS")):
            _set_badge_state(
                self.fs_badge,
                info.filesystem or fs_upper,
                "success",
                "FAT32 is universally supported by Pioneer CDJ & Engine DJ.",
            )
        elif "EXFAT" in fs_upper:
            _set_badge_state(
                self.fs_badge,
                "exFAT",
                "accent",
                "exFAT is supported by modern Pioneer CDJ-3000/XDJ and Engine DJ.",
            )
        elif "HFS" in fs_upper or "MAC OS EXTENDED" in fs_upper:
            _set_badge_state(
                self.fs_badge,
                info.filesystem or "HFS+",
                "success",
                "Mac OS Extended (Journaled / HFS+) is supported by Pioneer CDJ/XDJ standalone players.",
            )
        elif fs_upper in ("EXT4", "EXT3", "EXT2", "BTRFS", "XFS"):
            _set_badge_state(
                self.fs_badge,
                f"⚠ {fs_upper} (NOT CDJ-COMPATIBLE)",
                "danger",
                "Pioneer CDJs and Engine DJ hardware require FAT32 or exFAT (Linux filesystems are not supported on standalone players).",
            )
        else:
            _set_badge_state(self.fs_badge, info.filesystem or "Unknown", "neutral")

        if info.has_rekordbox:
            _set_badge_state(
                self.rekordbox_badge,
                "Rekordbox USB: Found",
                "success",
                info.rekordbox_pdb_path or "PIONEER/rekordbox/export.pdb detected",
            )
        else:
            _set_badge_state(self.rekordbox_badge, "Rekordbox USB: Not Found", "neutral")

        if info.has_engine_dj:
            _set_badge_state(
                self.engine_badge,
                "Engine DJ: Found",
                "success",
                info.engine_db_path or "Engine Library/Database2/m.db detected",
            )
        else:
            _set_badge_state(self.engine_badge, "Engine DJ: Not Found", "neutral")

        total = max(0, int(info.total_bytes))
        free = max(0, int(info.free_bytes))
        if total > 0:
            used = max(0, total - free)
            pct_used = int(round((used / total) * 100))
            self.free_space_bar.setRange(0, 100)
            self.free_space_bar.setValue(pct_used)
            self.free_space_bar.setFormat(
                f"{_format_bytes(free)} free of {_format_bytes(total)} ({100 - pct_used}% free)"
            )
            self.free_space_label.setText(f"Free Space: {_format_bytes(free)}")
        else:
            self.free_space_bar.setRange(0, 100)
            self.free_space_bar.setValue(0)
            self.free_space_bar.setFormat("Space info unavailable")
            self.free_space_label.setText("Free Space: —")

        warnings = list(info.warnings)
        if is_apfs and not any("apfs" in w.lower() for w in warnings):
            warnings.insert(
                0,
                "APFS filesystem detected: Pioneer CDJ/XDJ players and Denon Engine OS do not support APFS. "
                "Format as FAT32 (MS-DOS), exFAT, or Mac OS Extended (Journaled / HFS+) in Disk Utility.",
            )
        if is_ntfs and not any("ntfs" in w.lower() for w in warnings):
            warnings.insert(
                0,
                "NTFS filesystem detected: Pioneer CDJ/XDJ players and Denon Engine OS require FAT32 or exFAT.",
            )
        if warnings:
            self.drive_warning_label.setText("⚠ " + " | ".join(warnings))
            self.drive_warning_label.setVisible(True)
        else:
            self.drive_warning_label.setVisible(False)

        self.drive_changed.emit(info)
        self._update_space_savings()
        self._update_summary()

    # ------------------------------------------------------------------
    # Source Library & Playlist Binding
    # ------------------------------------------------------------------
    def set_source_library(
        self,
        library: Optional[Library],
        selected_playlists: Optional[list[str]] = None,
        total_playlists: Optional[int] = None,
    ) -> None:
        """Bind the currently loaded Library and selected playlists from MainWindow."""
        self._source_library = library
        if total_playlists is not None:
            self._total_playlists = total_playlists
        elif library is not None:
            self._total_playlists = sum(1 for _ in library.root_playlist.iter_playlists())
        else:
            self._total_playlists = 0
        self._selected_playlists = list(selected_playlists) if selected_playlists is not None else None
        self._update_source_hint()
        self._update_space_savings()
        self._update_summary()

    def set_selected_playlists(
        self,
        selected_playlists: list[str],
        total_playlists: Optional[int] = None,
    ) -> None:
        """Update the checked playlist filter coming from MainWindow."""
        self._selected_playlists = list(selected_playlists)
        if total_playlists is not None:
            self._total_playlists = total_playlists
        self._update_source_hint()
        self._update_space_savings()
        self._update_summary()

    def _effective_source_library(self) -> Optional[Library]:
        if self._source_library is None:
            return None
        if (
            self.use_selected_playlists_chk.isChecked()
            and self._selected_playlists is not None
            and self._total_playlists > 0
            and len(self._selected_playlists) < self._total_playlists
        ):
            return self._source_library.filter_by_playlists(set(self._selected_playlists))
        return self._source_library

    def _update_source_hint(self) -> None:
        dual_card = self.workflow_cards[DualUSBSyncMode.DUAL_FROM_SOURCE]
        eff = self._effective_source_library()
        if eff is None:
            dual_card.set_hint("No source library loaded yet (load or scan one in Library Converter tab)")
        else:
            pl_count = sum(1 for _ in eff.root_playlist.iter_playlists())
            dual_card.set_hint(f"Ready: {len(eff.tracks)} track(s) across {pl_count} playlist(s)")

    def _update_space_savings(self) -> None:
        if not hasattr(self, "savings_badge"):
            return
        mode = self.selected_mode()
        if mode != DualUSBSyncMode.DUAL_FROM_SOURCE:
            _set_badge_state(self.savings_badge, "In-Place (0 Copied)", "success")
            self.savings_single_label.setText("Reused in-place (0 B new)")
            self.savings_dual_label.setText("Full 2nd audio copy avoided")
            self.savings_saved_label.setText("100% copy avoided")
            self.savings_note_label.setText(
                "In-place conversion reads the existing USB database and points the companion system to the same audio files."
            )
            return

        eff = self._effective_source_library()
        if eff is None or not eff.tracks:
            _set_badge_state(self.savings_badge, "50% Saved", "accent")
            self.savings_single_label.setText("0 B")
            self.savings_dual_label.setText("0 B")
            self.savings_saved_label.setText("0 B")
            self.savings_note_label.setText(
                "Load a library in the Library Converter tab to estimate single-copy space savings."
            )
            return

        measured_bytes = 0
        estimated_tracks = 0
        for track in eff.tracks.values():
            size = int(track.file_size or 0)
            if size <= 0 and track.file_path:
                try:
                    p = Path(track.file_path)
                    if p.is_file():
                        size = p.stat().st_size
                except OSError:
                    size = 0
            if size > 0:
                measured_bytes += size
            else:
                measured_bytes += _DEFAULT_ESTIMATED_TRACK_BYTES
                estimated_tracks += 1

        _set_badge_state(self.savings_badge, "50% Saved", "success")
        self.savings_single_label.setText(_format_bytes(measured_bytes))
        self.savings_dual_label.setText(_format_bytes(measured_bytes * 2))
        self.savings_saved_label.setText(f"{_format_bytes(measured_bytes)} (50% saved)")
        if estimated_tracks == 0:
            self.savings_note_label.setText(
                f"Measured from {len(eff.tracks)} audio file(s) on disk — single shared copy vs separate Rekordbox + Engine copies."
            )
        elif estimated_tracks == len(eff.tracks):
            self.savings_note_label.setText(
                f"Estimated for {len(eff.tracks)} track(s) (~10 MB/track) — single shared copy avoids 2x USB storage."
            )
        else:
            self.savings_note_label.setText(
                f"Combined measured + estimated ({estimated_tracks} unmeasured) across {len(eff.tracks)} track(s)."
            )

    # ------------------------------------------------------------------
    # Mode & Options
    # ------------------------------------------------------------------
    def selected_mode(self) -> DualUSBSyncMode:
        for mode, card in self.workflow_cards.items():
            if card.radio.isChecked():
                return mode
        return DualUSBSyncMode.DUAL_FROM_SOURCE

    def set_mode(self, mode: DualUSBSyncMode) -> None:
        card = self.workflow_cards.get(mode)
        if card is not None:
            card.radio.setChecked(True)

    def _on_mode_changed(self) -> None:
        self._update_space_savings()
        self._update_summary()

    def _on_option_toggled(self) -> None:
        self._update_source_hint()
        self._update_space_savings()
        self._update_summary()

    def build_options(self, dry_run: bool = False) -> DualUSBOptions:
        """Assemble DualUSBOptions from current panel controls."""
        selected_playlists: Optional[list[str]] = None
        if (
            self.use_selected_playlists_chk.isChecked()
            and self._selected_playlists is not None
            and self._total_playlists > 0
            and len(self._selected_playlists) < self._total_playlists
        ):
            selected_playlists = list(self._selected_playlists)

        conv_opts = ConversionOptions(
            selected_playlists=selected_playlists,
            key_format=str(self.key_format_combo.currentData() or "camelot"),
            cue_offset_ms=float(self.cue_offset_spin.value()),
            create_backup=self.auto_backup_chk.isChecked(),
            backup_dir=self._backup_dir,
            dry_run=dry_run,
            normalization_mode=NormalizationMode(
                str(self.norm_mode_combo.currentData() or NormalizationMode.OFF.value)
            ),
            target_lufs=float(self.target_lufs_spin.value()),
            true_peak_dbtp=float(self.true_peak_spin.value()),
            write_replaygain_tags=self.write_replaygain_chk.isChecked(),
        )
        subdir = self.audio_subdir_edit.text().strip() or "Contents"
        return DualUSBOptions(
            mode=self.selected_mode(),
            audio_subdir=subdir,
            copy_audio_files=self.copy_audio_chk.isChecked(),
            verify_audio_hash=self.verify_hash_chk.isChecked(),
            conversion_options=conv_opts,
        )

    def _update_summary(self) -> None:
        if not hasattr(self, "usb_summary_label"):
            return
        mode = self.selected_mode()
        mode_labels = {
            DualUSBSyncMode.DUAL_FROM_SOURCE: "Dual USB from Library",
            DualUSBSyncMode.ADD_ENGINE_TO_REKORDBOX_USB: "Add Engine to Rekordbox USB",
            DualUSBSyncMode.ADD_REKORDBOX_TO_ENGINE_USB: "Add Rekordbox to Engine USB",
        }
        target = self.usb_path_edit.text().strip() or "No USB target"
        eff = self._effective_source_library()
        if mode == DualUSBSyncMode.DUAL_FROM_SOURCE:
            src_part = f"{len(eff.tracks)} track(s)" if eff is not None else "No source library"
        else:
            src_part = "Existing USB"
        self.usb_summary_label.setText(
            f"{mode_labels[mode]}  •  {src_part}  •  Target: {target}"
        )

    def _on_usb_norm_mode_changed(self) -> None:
        mode = NormalizationMode(
            str(self.norm_mode_combo.currentData() or NormalizationMode.OFF.value)
        )
        active = mode != NormalizationMode.OFF
        self.target_lufs_spin.setEnabled(active)
        self.true_peak_spin.setEnabled(active)
        self.write_replaygain_chk.setEnabled(
            mode in (NormalizationMode.AUDIO, NormalizationMode.BOTH)
        )

    # ------------------------------------------------------------------
    # Sync Execution
    # ------------------------------------------------------------------
    def start_sync(self, dry_run: bool = False) -> Optional[DualUSBWorker]:
        """Validate inputs and run DualUSBSyncEngine asynchronously in DualUSBWorker."""
        usb_root = self.usb_path_edit.text().strip()
        if not usb_root:
            QMessageBox.warning(
                self, "USB Target Required", "Select a USB drive or browse to a target folder first."
            )
            return None

        mode = self.selected_mode()
        if mode == DualUSBSyncMode.DUAL_FROM_SOURCE and self._source_library is None:
            QMessageBox.warning(
                self,
                "Source Library Required",
                "Load the Demo Library or scan a source library in the Library Converter tab first.",
            )
            return None

        if self._worker is not None and self._worker.isRunning():
            return None

        options = self.build_options(dry_run=dry_run)
        self.sync_btn.setEnabled(False)
        self.dry_run_btn.setEnabled(False)
        self.progress_bar.setRange(0, 0)
        mode_str = "Dry-Run USB Preview" if dry_run else "Dual USB Sync"
        self.log_status(f"Starting {mode_str} ({mode.value}) -> {usb_root}")

        worker = DualUSBWorker(
            usb_root=usb_root,
            options=options,
            source_library=self._source_library if mode == DualUSBSyncMode.DUAL_FROM_SOURCE else None,
            parent=self,
        )
        worker.progress_updated.connect(self._on_sync_progress)
        worker.finished_report.connect(self._on_sync_finished)
        worker.failed.connect(self._on_sync_failed)
        self._worker = worker
        worker.start()
        return worker

    def _on_sync_progress(self, current: int, total: int, message: str) -> None:
        self.progress_bar.setRange(0, max(1, total))
        self.progress_bar.setValue(current)
        self.log_status(message)

    def _on_sync_finished(self, report: DualUSBReport) -> None:
        self.sync_btn.setEnabled(True)
        self.dry_run_btn.setEnabled(True)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(100)
        self.last_report = report

        # Refresh drive status card so both Rekordbox USB & Engine DJ badges reflect disk state
        self.inspect_target_path(report.usb_root)
        self._update_last_sync_card(report)

        if report.success:
            prefix = "Dry-run preview" if report.dry_run else "Dual USB sync"
            self.log_status(
                f"{prefix} complete: {report.tracks_synced} tracks synced, "
                f"{report.audio_files_copied} copied, {report.audio_files_skipped_existing} skipped, "
                f"{report.audio_files_in_place} in-place, saved {_format_bytes(report.bytes_saved_by_sharing)}."
            )
        else:
            self.log_status(f"Dual USB sync failed: {report.error or 'Unknown error'}")

        self.sync_finished.emit(report)

        if self.show_report_dialog_on_complete:
            dlg = DualUSBReportDialog(report, self)
            self.last_report_dialog = dlg
            dlg.show()

    def _on_sync_failed(self, error_msg: str) -> None:
        self.sync_btn.setEnabled(True)
        self.dry_run_btn.setEnabled(True)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.log_status(f"Dual USB sync error: {error_msg}")
        QMessageBox.critical(self, "Dual USB Sync Failed", error_msg)

    def _update_last_sync_card(self, report: DualUSBReport) -> None:
        is_synced = report.success and not report.dry_run
        self.last_sync_card.setProperty("synced", "true" if is_synced else "false")
        self.last_sync_card.style().unpolish(self.last_sync_card)
        self.last_sync_card.style().polish(self.last_sync_card)

        if not report.success:
            _set_badge_state(self.last_sync_status_badge, "FAILED", "danger")
            self.last_sync_details_label.setText(report.error or "Sync failed.")
        elif report.dry_run:
            _set_badge_state(self.last_sync_status_badge, "DRY-RUN PREVIEW", "warning")
            self.last_sync_details_label.setText(
                f"Dry-run preview: {report.tracks_synced} track(s) ready  •  "
                f"Est. saved by sharing: {_format_bytes(report.bytes_saved_by_sharing)}"
            )
        else:
            _set_badge_state(self.last_sync_status_badge, "SYNCED OK", "success")
            rb_ok = "OK" if (report.rekordbox_result and report.rekordbox_result.success) else "—"
            eng_ok = "OK" if (report.engine_result and report.engine_result.success) else "—"
            self.last_sync_details_label.setText(
                f"Tracks synced: {report.tracks_synced}  •  "
                f"Audio copied: {report.audio_files_copied}  •  "
                f"Skipped: {report.audio_files_skipped_existing}  •  "
                f"In-place: {report.audio_files_in_place}  •  "
                f"Space saved: {_format_bytes(report.bytes_saved_by_sharing)}\n"
                f"Rekordbox USB: {rb_ok}  •  Engine DJ: {eng_ok}  •  "
                f"Manifest: {report.manifest_path or '—'}"
            )
        self.view_report_btn.setEnabled(True)

    def _open_last_report_dialog(self) -> None:
        if self.last_report is not None:
            dlg = DualUSBReportDialog(self.last_report, self)
            self.last_report_dialog = dlg
            dlg.exec()

    def wait_for_worker(self, timeout_ms: int = 5000) -> None:
        """Wait for any active DualUSBWorker thread before closing."""
        if self._worker is not None and self._worker.isRunning():
            self._worker.wait(timeout_ms)
