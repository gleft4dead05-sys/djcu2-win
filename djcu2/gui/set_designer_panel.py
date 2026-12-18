"""Interactive DJ Set Designer studio panel with harmonic/BPM flow, cues, timeline, and dual-deck preview."""

from __future__ import annotations

import copy
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QAction, QColor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from djcu2.adapters import detect_all_sources, get_adapter, list_adapters
from djcu2.core.engine import ConversionEngine
from djcu2.core.model import (
    ConversionOptions,
    ConversionReport,
    CuePoint,
    CueType,
    FormatId,
    Library,
    Track,
)
from djcu2.core.set_designer import (
    DJSet,
    EnergyCurvePreset,
    SetAnalysis,
    SetEntry,
    TransitionScore,
    TransitionType,
    analyze_set,
    auto_order_set,
    build_set_library,
    default_mix_points,
    design_set_around_playlist,
    estimate_track_energy,
    export_m3u8,
    export_set_sheet_html,
    export_set_sheet_markdown,
    list_library_playlists,
    load_set_from_playlist,
    resolve_playlist,
    score_transition,
    suggest_next_tracks,
    write_set_to_dj_apps,
)
from djcu2.core.translate import normalize_key
from djcu2.gui.audio_preview import AudioPreviewBar
from djcu2.gui.set_timeline import RATING_COLORS, SetTimelineWidget
from djcu2.gui.theme import COLORS, apply_dark_title_bar
from djcu2.gui.widgets import ConversionReportDialog, format_ms_short, make_badge
from djcu2.gui.worker import SetExportWorker

ENERGY_PRESET_LABELS: dict[EnergyCurvePreset, str] = {
    EnergyCurvePreset.WARMUP_PEAK_COOLDOWN: "Warmup -> Peak -> Cooldown",
    EnergyCurvePreset.GRADUAL_BUILD: "Gradual Build",
    EnergyCurvePreset.STEADY_PEAK: "Steady Peak",
    EnergyCurvePreset.ROLLERCOASTER: "Rollercoaster",
    EnergyCurvePreset.CHILL_LOUNGE: "Chill Lounge",
}

TRANSITION_TYPE_LABELS: dict[TransitionType, str] = {
    TransitionType.BLEND: "Blend",
    TransitionType.EQ_SWAP: "EQ Swap",
    TransitionType.DROP_SWAP: "Drop Swap",
    TransitionType.CUT: "Cut",
    TransitionType.ECHO_OUT: "Echo Out",
    TransitionType.LOOP_MIX: "Loop Mix",
}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _cue_type_label(cue: CuePoint) -> str:
    if cue.cue_type == CueType.HOT_CUE:
        pad = (cue.slot + 1) if cue.slot is not None else "?"
        return f"Hot {pad}"
    if cue.cue_type == CueType.LOOP or cue.is_loop:
        return "Loop"
    if cue.cue_type == CueType.MEMORY_CUE:
        return "Memory"
    return cue.cue_type.value.replace("_", " ").title()


class ExportSetLibraryDialog(QDialog):
    """Modal dialog for choosing target DJ format and output path for set export."""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Export Set to DJ Library")
        self.resize(540, 220)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        apply_dark_title_bar(self)

        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        intro = QLabel(
            "Export the designed setlist as a standalone playlist & tracks into any supported DJ format."
        )
        intro.setWordWrap(True)
        intro.setObjectName("MutedLabel")
        layout.addWidget(intro)

        grid = QGridLayout()
        grid.setSpacing(8)

        grid.addWidget(QLabel("Target Format:"), 0, 0)
        self.format_combo = QComboBox()
        for adapter in list_adapters():
            if adapter.capabilities.can_write:
                self.format_combo.addItem(adapter.display_name, adapter.format_id.value)
        self.format_combo.currentIndexChanged.connect(self._on_format_changed)
        grid.addWidget(self.format_combo, 0, 1, 1, 2)

        grid.addWidget(QLabel("Output Path:"), 1, 0)
        self.path_edit = QLineEdit()
        grid.addWidget(self.path_edit, 1, 1)

        self.browse_btn = QPushButton("Browse...")
        self.browse_btn.clicked.connect(self._on_browse)
        grid.addWidget(self.browse_btn, 1, 2)

        layout.addLayout(grid)

        self.embed_cues_chk = QCheckBox("Embed Mix-In / Mix-Out memory cues into exported tracks")
        self.embed_cues_chk.setChecked(True)
        layout.addWidget(self.embed_cues_chk)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self._on_format_changed()

    def selected_format(self) -> FormatId:
        return FormatId(str(self.format_combo.currentData()))

    def target_path(self) -> str:
        return self.path_edit.text().strip()

    def embed_mix_cues(self) -> bool:
        return self.embed_cues_chk.isChecked()

    def _on_format_changed(self) -> None:
        if self.format_combo.count() == 0:
            return
        adapter = get_adapter(self.selected_format())
        self.path_edit.setText(adapter.default_export_path())

    def _on_browse(self) -> None:
        if self.format_combo.count() == 0:
            return
        adapter = get_adapter(self.selected_format())
        current = self.path_edit.text().strip() or str(Path.home())
        if adapter.capabilities.is_directory_target:
            chosen = QFileDialog.getExistingDirectory(
                self, f"Select {adapter.display_name} Target Folder", current
            )
        else:
            ext = adapter.capabilities.default_extension or ""
            flt = f"{adapter.display_name} (*{ext});;All Files (*.*)" if ext else "All Files (*.*)"
            chosen, _ = QFileDialog.getSaveFileName(
                self, f"Export {adapter.display_name}", current, flt
            )
        if chosen:
            self.path_edit.setText(chosen)


class WriteSetToAppsDialog(QDialog):
    """Multi-app dialog to write a finished set directly as a new playlist into DJ libraries."""

    def __init__(
        self,
        default_playlist_name: str,
        *,
        source_library: Optional[Library] = None,
        detected_sources: Optional[dict[FormatId, list[str]]] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Write Set as New Playlist to DJ Apps")
        self.resize(740, 560)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        apply_dark_title_bar(self)

        self.dry_run_requested: bool = False
        self.app_rows: dict[FormatId, dict] = {}
        detected = detected_sources if detected_sources is not None else detect_all_sources()

        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        intro = QLabel(
            "Write the current setlist as a new playlist directly into one or more DJ libraries. "
            "With merge enabled, existing tracks and playlists are preserved and auto-backed up first."
        )
        intro.setWordWrap(True)
        intro.setObjectName("MutedLabel")
        layout.addWidget(intro)

        meta_grid = QGridLayout()
        meta_grid.setSpacing(8)
        meta_grid.addWidget(QLabel("Playlist Name:"), 0, 0)
        self.playlist_name_edit = QLineEdit(default_playlist_name.strip() or "Designed Set")
        self.playlist_name_edit.setPlaceholderText("New playlist name...")
        meta_grid.addWidget(self.playlist_name_edit, 0, 1)

        meta_grid.addWidget(QLabel("Folder (optional):"), 1, 0)
        self.folder_edit = QLineEdit()
        self.folder_edit.setPlaceholderText("e.g. DJCU2 Sets (leave blank for root)")
        meta_grid.addWidget(self.folder_edit, 1, 1)
        layout.addLayout(meta_grid)

        targets_box = QGroupBox("Target DJ Apps")
        targets_box_layout = QVBoxLayout(targets_box)
        targets_box_layout.setContentsMargins(6, 8, 6, 6)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll_inner = QWidget()
        rows_layout = QGridLayout(scroll_inner)
        rows_layout.setSpacing(6)
        rows_layout.setColumnStretch(2, 1)

        src_fmt = source_library.source_format if source_library is not None else None
        src_path = (source_library.source_path or "").strip() if source_library is not None else ""

        row_idx = 0
        for adapter in list_adapters():
            if not adapter.capabilities.can_write:
                continue
            fmt = adapter.format_id
            det_list = detected.get(fmt) or []

            is_loaded_source = (
                src_fmt == fmt and bool(src_path) and Path(src_path).exists()
            )
            if is_loaded_source:
                badge_text, badge_tone = "Loaded Source", "accent"
                default_path = src_path
            elif det_list:
                badge_text, badge_tone = "Detected", "success"
                default_path = det_list[0]
            else:
                badge_text, badge_tone = "Custom", ""
                default_path = adapter.default_export_path()

            chk = QCheckBox(adapter.display_name)
            chk.setChecked(is_loaded_source)
            badge = make_badge(badge_text, badge_tone)
            path_edit = QLineEdit(default_path)
            browse_btn = QPushButton("Browse...")
            browse_btn.clicked.connect(
                lambda _checked=False, f=fmt, pe=path_edit: self._browse_for_format(f, pe)
            )

            rows_layout.addWidget(chk, row_idx, 0)
            rows_layout.addWidget(badge, row_idx, 1)
            rows_layout.addWidget(path_edit, row_idx, 2)
            rows_layout.addWidget(browse_btn, row_idx, 3)

            self.app_rows[fmt] = {
                "chk": chk,
                "badge": badge,
                "path_edit": path_edit,
                "browse_btn": browse_btn,
            }
            row_idx += 1

        rows_layout.setRowStretch(row_idx, 1)
        scroll.setWidget(scroll_inner)
        targets_box_layout.addWidget(scroll)
        layout.addWidget(targets_box, 1)

        opts_box = QGroupBox("Write Options")
        opts_layout = QVBoxLayout(opts_box)
        opts_layout.setSpacing(4)
        self.merge_chk = QCheckBox(
            "Merge into existing DJ libraries (preserve existing tracks & playlists)"
        )
        self.merge_chk.setChecked(True)
        self.unique_name_chk = QCheckBox(
            "Ensure unique playlist name (append (2), (3) if name already exists)"
        )
        self.unique_name_chk.setChecked(True)
        self.embed_cues_chk = QCheckBox("Embed Mix-In / Mix-Out memory cues")
        self.embed_cues_chk.setChecked(True)
        self.backup_chk = QCheckBox("Auto-backup existing DJ libraries before writing")
        self.backup_chk.setChecked(True)

        opts_layout.addWidget(self.merge_chk)
        opts_layout.addWidget(self.unique_name_chk)
        opts_layout.addWidget(self.embed_cues_chk)
        opts_layout.addWidget(self.backup_chk)
        layout.addWidget(opts_box)

        btn_row = QHBoxLayout()
        btn_row.addStretch()
        self.dry_run_btn = QPushButton("Dry-Run Preview")
        self.dry_run_btn.clicked.connect(self._on_dry_run)
        self.write_btn = QPushButton("Write New Playlist")
        self.write_btn.setProperty("variant", "primary")
        self.write_btn.clicked.connect(self._on_write)
        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(self.dry_run_btn)
        btn_row.addWidget(self.write_btn)
        btn_row.addWidget(self.cancel_btn)
        layout.addLayout(btn_row)

    def _browse_for_format(self, fmt: FormatId, path_edit: QLineEdit) -> None:
        adapter = get_adapter(fmt)
        current = path_edit.text().strip() or str(Path.home())
        if adapter.capabilities.is_directory_target:
            chosen = QFileDialog.getExistingDirectory(
                self, f"Select {adapter.display_name} Target Folder", current
            )
        else:
            ext = adapter.capabilities.default_extension or ""
            flt = f"{adapter.display_name} (*{ext});;All Files (*.*)" if ext else "All Files (*.*)"
            chosen, _ = QFileDialog.getSaveFileName(
                self,
                f"Select {adapter.display_name} Target File",
                current,
                flt,
                options=QFileDialog.Option.DontConfirmOverwrite,
            )
        if chosen:
            path_edit.setText(chosen)

    def _on_dry_run(self) -> None:
        self.dry_run_requested = True
        self.accept()

    def _on_write(self) -> None:
        self.dry_run_requested = False
        self.accept()

    def selected_targets(self) -> list[tuple[FormatId, str]]:
        targets: list[tuple[FormatId, str]] = []
        for fmt, widgets in self.app_rows.items():
            if widgets["chk"].isChecked():
                p = widgets["path_edit"].text().strip()
                if p:
                    targets.append((fmt, p))
        return targets

    def playlist_name(self) -> str:
        return self.playlist_name_edit.text().strip() or "Designed Set"

    def folder_path(self) -> Optional[str]:
        val = self.folder_edit.text().strip()
        return val or None

    def incremental_merge(self) -> bool:
        return self.merge_chk.isChecked()

    def ensure_unique_playlist(self) -> bool:
        return self.unique_name_chk.isChecked()

    def embed_mix_cues(self) -> bool:
        return self.embed_cues_chk.isChecked()

    def create_backup(self) -> bool:
        return self.backup_chk.isChecked()


class SetDesignerPanel(QWidget):
    """Dark-studio Set Designer tab with pool matcher, ordered setlist, cues, timeline, and preview."""

    send_to_dual_usb_requested = Signal(object)
    export_finished = Signal(object)
    export_status_changed = Signal(str)
    discover_similar_requested = Signal(object)

    def __init__(
        self,
        backup_dir: Optional[str] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._backup_dir = backup_dir
        self._library: Optional[Library] = None
        self._dj_set: DJSet = DJSet(name="Untitled Set")
        self._analysis: Optional[SetAnalysis] = None
        self._pool_tracks: list[Track] = []
        self._pool_scores: dict[str, TransitionScore] = {}
        self._inspector_cues: list[CuePoint] = []
        self._updating_ui: bool = False
        self._updating_inspector: bool = False
        self._export_worker: Optional[SetExportWorker] = None
        self.last_export_report: Optional[ConversionReport] = None
        self.show_report_dialog_on_complete: bool = True

        self._build_ui()
        self._refresh_all()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    def set_library(self, library: Optional[Library]) -> None:
        """Bind a loaded Library to the Set Designer pool and re-analyze the current set."""
        self._library = library
        self._refresh_playlist_combo()
        self._refresh_all()

    def get_dj_set(self) -> DJSet:
        """Return a deep copy of the current DJSet synchronized with UI controls."""
        self._dj_set.name = self.set_name_edit.text().strip() or "Untitled Set"
        preset_raw = self.energy_preset_combo.currentData()
        if preset_raw is not None:
            self._dj_set.energy_preset = EnergyCurvePreset(str(preset_raw))
        return copy.deepcopy(self._dj_set)

    def set_dj_set(self, dj_set: DJSet) -> None:
        """Load a DJSet into the UI and re-analyze against the current library."""
        self._dj_set = copy.deepcopy(dj_set)
        self._updating_ui = True
        try:
            self.set_name_edit.setText(self._dj_set.name)
            idx = self.energy_preset_combo.findData(self._dj_set.energy_preset.value)
            if idx >= 0:
                self.energy_preset_combo.setCurrentIndex(idx)
        finally:
            self._updating_ui = False
        self._refresh_all(select_row=0 if self._dj_set.entries else -1)

    def shutdown_audio(self) -> None:
        """Cleanly stop dual-deck audio preview playback and timers."""
        self.audio_preview_bar.shutdown()

    def export_to_dj_format(
        self,
        fmt: FormatId,
        target_path: str,
        *,
        embed_mix_cues: bool = True,
    ) -> ConversionReport:
        """Export the current DJ set into a DJ library format via ConversionEngine."""
        if self._library is None:
            raise ValueError("No source library loaded.")
        dj_set = self.get_dj_set()
        if not dj_set.entries:
            raise ValueError("Setlist is empty. Add or auto-design tracks first.")
        set_lib = build_set_library(dj_set, self._library, embed_mix_cues=embed_mix_cues)
        opts = ConversionOptions(
            create_backup=True,
            backup_dir=self._backup_dir,
        )
        self._set_export_status(
            "Exporting",
            "accent",
            f"Exporting set to {get_adapter(fmt).display_name}...",
            progress=0,
            maximum=1,
        )
        engine = ConversionEngine()
        report = engine.convert_library(set_lib, [(fmt, target_path)], options=opts)
        self._apply_export_report_status(report)
        return report

    def write_set_to_apps(
        self,
        targets: list[tuple[FormatId, str]],
        *,
        playlist_name: Optional[str] = None,
        folder_path: Optional[str] = None,
        embed_mix_cues: bool = True,
        incremental_merge: bool = True,
        ensure_unique_playlist: bool = True,
        create_backup: bool = True,
        dry_run: bool = False,
    ) -> ConversionReport:
        """Write the current DJ set as a new playlist into one or more DJ libraries."""
        if self._library is None:
            raise ValueError("No source library loaded.")
        dj_set = self.get_dj_set()
        self._set_export_status(
            "Exporting",
            "accent",
            f"Writing '{playlist_name or dj_set.name}' to {len(targets)} DJ app(s)...",
            progress=0,
            maximum=max(1, len(targets)),
        )
        report = write_set_to_dj_apps(
            dj_set,
            self._library,
            targets,
            playlist_name=playlist_name,
            folder_path=folder_path,
            embed_mix_cues=embed_mix_cues,
            incremental_merge=incremental_merge,
            ensure_unique_playlist=ensure_unique_playlist,
            create_backup=create_backup,
            backup_dir=self._backup_dir,
            dry_run=dry_run,
            progress_cb=lambda c, t, m: self._set_export_status(
                "Exporting", "accent", m, progress=c, maximum=max(1, t)
            ),
        )
        self._apply_export_report_status(report)
        return report

    def start_write_set_to_apps(
        self,
        targets: list[tuple[FormatId, str]],
        *,
        playlist_name: Optional[str] = None,
        folder_path: Optional[str] = None,
        embed_mix_cues: bool = True,
        incremental_merge: bool = True,
        ensure_unique_playlist: bool = True,
        create_backup: bool = True,
        dry_run: bool = False,
    ) -> Optional[SetExportWorker]:
        """Run multi-app DJ playlist export asynchronously while updating the Export Status Bar."""
        if self._library is None:
            raise ValueError("No source library loaded.")
        dj_set = self.get_dj_set()
        if not dj_set.entries:
            raise ValueError("Setlist is empty. Add or auto-design tracks before writing to DJ apps.")
        if not targets:
            raise ValueError("At least one target DJ app must be specified.")
        if self._export_worker is not None and self._export_worker.isRunning():
            return None

        self._set_export_busy(True)
        verb = "Dry-run previewing" if dry_run else "Writing"
        self._set_export_status(
            "Exporting",
            "accent",
            f"{verb} '{playlist_name or dj_set.name}' to {len(targets)} DJ app(s)...",
            progress=0,
            maximum=max(1, len(targets)),
        )

        worker = SetExportWorker(
            dj_set,
            self._library,
            targets,
            playlist_name=playlist_name,
            folder_path=folder_path,
            embed_mix_cues=embed_mix_cues,
            incremental_merge=incremental_merge,
            ensure_unique_playlist=ensure_unique_playlist,
            create_backup=create_backup,
            backup_dir=self._backup_dir,
            dry_run=dry_run,
            parent=self,
        )
        worker.progress_updated.connect(self._on_export_progress)
        worker.finished_report.connect(self._on_export_finished)
        worker.failed.connect(self._on_export_failed)
        self._export_worker = worker
        worker.start()
        return worker

    def wait_for_export_worker(self, timeout_ms: int = 5000) -> None:
        """Wait for any running DJ app export worker before closing."""
        if self._export_worker is not None and self._export_worker.isRunning():
            self._export_worker.wait(timeout_ms)

    def save_set_to_file(self, path: str | Path) -> Path:
        """Save current DJSet to a .djset.json file."""
        dj_set = self.get_dj_set()
        dj_set.updated_at = _utc_now_iso()
        self._dj_set = copy.deepcopy(dj_set)
        return dj_set.save_json(path)

    def load_set_from_file(self, path: str | Path) -> DJSet:
        """Load a DJSet from a .djset.json file and populate the UI."""
        loaded = DJSet.load_json(path)
        self.set_dj_set(loaded)
        return loaded

    def export_m3u8_to_file(self, path: str | Path) -> Path:
        """Export current setlist as an M3U8 playlist."""
        if self._library is None:
            raise ValueError("No source library loaded.")
        return export_m3u8(self.get_dj_set(), self._library, path)

    def export_sheet_html_to_file(self, path: str | Path) -> Path:
        """Export current setlist as a standalone dark-studio HTML set sheet."""
        if self._library is None:
            raise ValueError("No source library loaded.")
        out = Path(path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(export_set_sheet_html(self.get_dj_set(), self._library), encoding="utf-8")
        return out

    def export_sheet_markdown_to_file(self, path: str | Path) -> Path:
        """Export current setlist as a printable Markdown set sheet."""
        if self._library is None:
            raise ValueError("No source library loaded.")
        out = Path(path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(export_set_sheet_markdown(self.get_dj_set(), self._library), encoding="utf-8")
        return out

    # ------------------------------------------------------------------
    # UI Construction
    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(6)

        root.addWidget(self._build_top_bar())

        self.body_splitter = QSplitter(Qt.Orientation.Horizontal)
        self.body_splitter.setChildrenCollapsible(False)
        self.body_splitter.addWidget(self._build_pool_column())
        self.body_splitter.addWidget(self._build_setlist_column())
        self.body_splitter.addWidget(self._build_inspector_column())
        self.body_splitter.setStretchFactor(0, 3)
        self.body_splitter.setStretchFactor(1, 6)
        self.body_splitter.setStretchFactor(2, 4)
        self.body_splitter.setSizes([265, 570, 410])
        root.addWidget(self.body_splitter, 1)

        self.timeline_widget = SetTimelineWidget(self)
        self.timeline_widget.track_selected.connect(self._on_timeline_track_selected)
        self.timeline_widget.transition_selected.connect(self._on_timeline_transition_selected)
        root.addWidget(self.timeline_widget)

        self.audio_preview_bar = AudioPreviewBar(self)
        root.addWidget(self.audio_preview_bar)

        self.export_status_bar = self._build_export_status_bar()
        root.addWidget(self.export_status_bar)

    def _build_export_status_bar(self) -> QFrame:
        bar = QFrame()
        bar.setObjectName("FooterBar")
        layout = QHBoxLayout(bar)
        layout.setContentsMargins(10, 5, 10, 5)
        layout.setSpacing(8)

        self.export_status_badge = make_badge("Ready")
        layout.addWidget(self.export_status_badge)

        self.export_status_label = QLabel("Ready — write setlist to DJ apps or export sheets")
        self.export_status_label.setObjectName("MutedLabel")
        self.export_status_label.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
        )
        layout.addWidget(self.export_status_label, 1)

        self.export_progress_bar = QProgressBar()
        self.export_progress_bar.setRange(0, 100)
        self.export_progress_bar.setValue(0)
        self.export_progress_bar.setFixedWidth(190)
        self.export_progress_bar.setFixedHeight(16)
        layout.addWidget(self.export_progress_bar)

        self.view_last_report_btn = QPushButton("View Report")
        self.view_last_report_btn.setEnabled(False)
        self.view_last_report_btn.setStyleSheet("padding: 3px 10px;")
        self.view_last_report_btn.clicked.connect(self._on_view_last_report)
        layout.addWidget(self.view_last_report_btn)

        return bar

    def _set_export_busy(self, busy: bool) -> None:
        self.write_to_apps_btn.setEnabled(not busy)
        self.export_set_btn.setEnabled(not busy)

    def _set_export_status(
        self,
        badge_text: str,
        tone: str,
        message: str,
        *,
        progress: Optional[int] = None,
        maximum: Optional[int] = None,
    ) -> None:
        self.export_status_badge.setText(badge_text)
        self.export_status_badge.setProperty("tone", tone)
        self.export_status_badge.style().unpolish(self.export_status_badge)
        self.export_status_badge.style().polish(self.export_status_badge)
        self.export_status_label.setText(message)
        self.export_status_label.setToolTip(message)
        if maximum is not None:
            self.export_progress_bar.setRange(0, max(1, maximum))
        if progress is not None:
            self.export_progress_bar.setValue(progress)
        self.export_status_changed.emit(message)

    def _apply_export_report_status(self, report: ConversionReport) -> None:
        self.last_export_report = report
        self.view_last_report_btn.setEnabled(True)
        total = len(report.results)
        ok_cnt = sum(1 for r in report.results if r.success)
        is_dry = any(r.dry_run for r in report.results)
        target_names = ", ".join(r.target_format.value for r in report.results)

        if is_dry and ok_cnt == total:
            badge_text, tone = "Dry-Run OK", "accent"
            msg = f"Dry-run preview OK across {ok_cnt}/{total} DJ app(s) ({report.selected_tracks} tracks)"
        elif ok_cnt == total and total > 0:
            badge_text, tone = "Exported", "success"
            msg = f"Wrote playlist to {ok_cnt}/{total} DJ app(s): {target_names} ({report.selected_tracks} tracks)"
        elif ok_cnt > 0:
            badge_text, tone = "Partial", "warning"
            msg = f"Wrote playlist to {ok_cnt}/{total} DJ app(s); see View Report for details"
        else:
            badge_text, tone = "Failed", "danger"
            first_err = next((r.error for r in report.results if r.error), "Export failed")
            msg = f"DJ app export failed: {first_err}"

        self._set_export_status(
            badge_text,
            tone,
            msg,
            progress=max(1, total),
            maximum=max(1, total),
        )

    def _on_export_progress(self, current: int, total: int, message: str) -> None:
        self._set_export_status(
            "Exporting",
            "accent",
            message,
            progress=current,
            maximum=max(1, total),
        )

    def _on_export_finished(self, report: ConversionReport) -> None:
        self._set_export_busy(False)
        self._apply_export_report_status(report)
        self.export_finished.emit(report)
        if self.show_report_dialog_on_complete:
            ConversionReportDialog(report, self).exec()

    def _on_export_failed(self, error: str) -> None:
        self._set_export_busy(False)
        self._set_export_status(
            "Failed",
            "danger",
            f"DJ app export failed: {error}",
            progress=0,
            maximum=1,
        )
        if self.show_report_dialog_on_complete:
            QMessageBox.critical(self, "Write to DJ Apps Failed", error)

    def _on_view_last_report(self) -> None:
        if self.last_export_report is not None:
            ConversionReportDialog(self.last_export_report, self).exec()

    def _build_top_bar(self) -> QFrame:
        bar = QFrame()
        bar.setObjectName("TopSourceBar")
        layout = QHBoxLayout(bar)
        layout.setContentsMargins(10, 7, 10, 7)
        layout.setSpacing(8)

        layout.addWidget(QLabel("Set:"))
        self.set_name_edit = QLineEdit("Untitled Set")
        self.set_name_edit.setPlaceholderText("Set name...")
        self.set_name_edit.setMinimumWidth(120)
        self.set_name_edit.setMaximumWidth(175)
        self.set_name_edit.textChanged.connect(self._on_set_metadata_changed)
        layout.addWidget(self.set_name_edit)

        layout.addWidget(QLabel("Curve:"))
        self.energy_preset_combo = QComboBox()
        self.energy_preset_combo.setMinimumWidth(155)
        self.energy_preset_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToContents
        )
        for preset in EnergyCurvePreset:
            self.energy_preset_combo.addItem(
                ENERGY_PRESET_LABELS.get(preset, preset.value),
                preset.value,
            )
        self.energy_preset_combo.currentIndexChanged.connect(self._on_set_metadata_changed)
        layout.addWidget(self.energy_preset_combo)

        layout.addWidget(QLabel("Target:"))
        self.target_duration_spin = QSpinBox()
        self.target_duration_spin.setRange(0, 360)
        self.target_duration_spin.setSingleStep(15)
        self.target_duration_spin.setValue(0)
        self.target_duration_spin.setSpecialValueText("All")
        self.target_duration_spin.setSuffix(" min")
        self.target_duration_spin.setToolTip("Target duration in minutes (0 = All tracks)")
        self.target_duration_spin.setMinimumWidth(78)
        layout.addWidget(self.target_duration_spin)

        layout.addStretch()

        self.auto_design_btn = QPushButton("Auto-Design Set")
        self.auto_design_btn.setProperty("variant", "primary")
        self.auto_design_btn.setToolTip("Automatically select and order tracks matching the energy curve")
        self.auto_design_btn.clicked.connect(self.auto_design_set)
        layout.addWidget(self.auto_design_btn)

        self.smart_reorder_btn = QPushButton("Smart Reorder")
        self.smart_reorder_btn.setProperty("variant", "secondary")
        self.smart_reorder_btn.setToolTip("Optimize ordering of tracks currently in the setlist")
        self.smart_reorder_btn.clicked.connect(self.smart_reorder_set)
        layout.addWidget(self.smart_reorder_btn)

        self.save_set_btn = QPushButton("Save Set...")
        self.save_set_btn.clicked.connect(self._on_save_set_clicked)
        layout.addWidget(self.save_set_btn)

        self.load_set_btn = QPushButton("Load Set...")
        self.load_set_btn.clicked.connect(self._on_load_set_clicked)
        layout.addWidget(self.load_set_btn)

        self.export_set_btn = QPushButton("Export Set")
        self.export_set_btn.setProperty("variant", "secondary")
        self.export_menu = QMenu(self)
        self.export_menu.setStyleSheet(
            f"QMenu {{ background-color: {COLORS['bg_card']}; border: 1px solid {COLORS['border']}; }}"
            f"QMenu::item {{ padding: 6px 16px; color: {COLORS['text_primary']}; }}"
            f"QMenu::item:selected {{ background-color: {COLORS['bg_hover']}; color: {COLORS['accent']}; }}"
        )
        self.action_write_to_dj_apps = QAction("Write New Playlist to DJ Apps...", self)
        self.action_write_to_dj_apps.triggered.connect(self._on_write_to_dj_apps)
        self.action_export_dj_library = QAction("Export to DJ Library...", self)
        self.action_export_dj_library.triggered.connect(self._on_export_dj_library)
        self.action_send_dual_usb = QAction("Send to Dual USB Tab", self)
        self.action_send_dual_usb.triggered.connect(self.send_to_dual_usb)
        self.action_export_m3u8 = QAction("Export M3U8 Playlist...", self)
        self.action_export_m3u8.triggered.connect(self._on_export_m3u8)
        self.action_export_sheet_html = QAction("Export Set Sheet (HTML)...", self)
        self.action_export_sheet_html.triggered.connect(self._on_export_sheet_html)
        self.action_export_sheet_md = QAction("Export Set Sheet (Markdown)...", self)
        self.action_export_sheet_md.triggered.connect(self._on_export_sheet_markdown)

        self.export_menu.addAction(self.action_write_to_dj_apps)
        self.export_menu.addAction(self.action_export_dj_library)
        self.export_menu.addAction(self.action_send_dual_usb)
        self.export_menu.addSeparator()
        self.export_menu.addAction(self.action_export_m3u8)
        self.export_menu.addAction(self.action_export_sheet_html)
        self.export_menu.addAction(self.action_export_sheet_md)
        self.export_set_btn.setMenu(self.export_menu)
        layout.addWidget(self.export_set_btn)

        return bar

    def _build_pool_column(self) -> QFrame:
        panel = QFrame()
        panel.setObjectName("InspectorPanel")
        panel.setMinimumWidth(235)
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)

        hdr_row = QHBoxLayout()
        hdr = QLabel("Library Pool")
        hdr.setObjectName("SectionHeader")
        hdr_row.addWidget(hdr)
        hdr_row.addStretch()
        self.pool_count_badge = make_badge("0 tracks")
        hdr_row.addWidget(self.pool_count_badge)
        layout.addLayout(hdr_row)

        pl_row = QHBoxLayout()
        pl_row.setSpacing(4)
        pl_row.addWidget(QLabel("Playlist:"))
        self.pool_playlist_combo = QComboBox()
        self.pool_playlist_combo.setMinimumWidth(140)
        self.pool_playlist_combo.addItem("All Library Tracks", "")
        self.pool_playlist_combo.currentIndexChanged.connect(self._on_pool_playlist_changed)
        pl_row.addWidget(self.pool_playlist_combo, 1)
        layout.addLayout(pl_row)

        pl_btn_row = QHBoxLayout()
        pl_btn_row.setSpacing(4)
        self.load_playlist_btn = QPushButton("Load As-Is")
        self.load_playlist_btn.setToolTip("Load the selected playlist into the setlist keeping its original order")
        self.load_playlist_btn.clicked.connect(self.load_selected_playlist_as_is)
        self.design_around_playlist_btn = QPushButton("Design Around")
        self.design_around_playlist_btn.setProperty("variant", "secondary")
        self.design_around_playlist_btn.setToolTip(
            "Design a harmonic/energy set around the selected playlist, bridging rough transitions from the library"
        )
        self.design_around_playlist_btn.clicked.connect(lambda: self.design_around_selected_playlist())
        pl_btn_row.addWidget(self.load_playlist_btn)
        pl_btn_row.addWidget(self.design_around_playlist_btn)
        layout.addLayout(pl_btn_row)
        self._update_playlist_action_buttons()

        self.pool_search_edit = QLineEdit()
        self.pool_search_edit.setPlaceholderText("Filter pool (title, artist, key, BPM)...")
        self.pool_search_edit.setClearButtonEnabled(True)
        self.pool_search_edit.textChanged.connect(self._refresh_pool_table)
        layout.addWidget(self.pool_search_edit)

        self.compatible_next_chk = QCheckBox("Compatible Next Tracks")
        self.compatible_next_chk.setToolTip(
            "Sort library pool by harmonic, BPM & energy compatibility after the selected set track"
        )
        self.compatible_next_chk.toggled.connect(self._refresh_pool_table)
        layout.addWidget(self.compatible_next_chk)

        self.pool_table = QTableWidget(0, 5)
        self.pool_table.setHorizontalHeaderLabels(["Track", "BPM", "Key", "E", "Match"])
        p_hdr = self.pool_table.horizontalHeader()
        p_hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for col in (1, 2, 3, 4):
            p_hdr.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
        self.pool_table.verticalHeader().setVisible(False)
        self.pool_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.pool_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.pool_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.pool_table.setAlternatingRowColors(True)
        self.pool_table.cellDoubleClicked.connect(self._on_pool_double_clicked)
        layout.addWidget(self.pool_table, 1)

        self.add_to_set_btn = QPushButton("Add to Set ->")
        self.add_to_set_btn.setProperty("variant", "secondary")
        self.add_to_set_btn.clicked.connect(self.add_selected_pool_track)
        layout.addWidget(self.add_to_set_btn)

        return panel

    def _build_setlist_column(self) -> QFrame:
        panel = QFrame()
        panel.setObjectName("InspectorPanel")
        panel.setMinimumWidth(420)
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)

        hdr_row = QHBoxLayout()
        hdr_row.setSpacing(6)
        hdr = QLabel("Ordered Setlist")
        hdr.setObjectName("SectionHeader")
        hdr.setMinimumWidth(110)
        hdr_row.addWidget(hdr)
        hdr_row.addStretch()

        self.metrics_tracks_badge = make_badge("0 tracks", "accent")
        self.metrics_runtime_badge = make_badge("00:00")
        self.metrics_bpm_badge = make_badge("Avg BPM: —")
        self.metrics_flow_badge = make_badge("Flow: —")
        hdr_row.addWidget(self.metrics_tracks_badge)
        hdr_row.addWidget(self.metrics_runtime_badge)
        hdr_row.addWidget(self.metrics_bpm_badge)
        hdr_row.addWidget(self.metrics_flow_badge)
        layout.addLayout(hdr_row)

        self.set_table = QTableWidget(0, 10)
        self.set_table.setHorizontalHeaderLabels(
            ["#", "Track", "Artist", "BPM", "Key", "Energy", "Mix In", "Mix Out", "Flow", "Notes"]
        )
        s_hdr = self.set_table.horizontalHeader()
        s_hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        s_hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        s_hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.Interactive)
        self.set_table.setColumnWidth(2, 82)
        for col in (3, 4, 5, 6, 7, 8):
            s_hdr.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
        s_hdr.setSectionResizeMode(9, QHeaderView.ResizeMode.Interactive)
        self.set_table.setColumnWidth(9, 72)
        s_hdr.setStretchLastSection(True)
        self.set_table.verticalHeader().setVisible(False)
        self.set_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.set_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.set_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.set_table.setAlternatingRowColors(True)
        self.set_table.itemSelectionChanged.connect(self._on_set_selection_changed)
        self.set_table.cellDoubleClicked.connect(lambda _r, _c: self.preview_selected_track())
        layout.addWidget(self.set_table, 1)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(6)
        self.move_up_btn = QPushButton("Move Up")
        self.move_up_btn.clicked.connect(self.move_selected_up)
        self.move_down_btn = QPushButton("Move Down")
        self.move_down_btn.clicked.connect(self.move_selected_down)
        self.remove_btn = QPushButton("Remove")
        self.remove_btn.setProperty("variant", "danger")
        self.remove_btn.clicked.connect(self.remove_selected_entry)
        self.clear_btn = QPushButton("Clear")
        self.clear_btn.clicked.connect(self.clear_set)

        btn_row.addWidget(self.move_up_btn)
        btn_row.addWidget(self.move_down_btn)
        btn_row.addWidget(self.remove_btn)
        btn_row.addWidget(self.clear_btn)
        btn_row.addStretch()

        self.warnings_badge = make_badge("0 warnings")
        self.warnings_badge.setVisible(False)
        btn_row.addWidget(self.warnings_badge)

        self.write_to_apps_btn = QPushButton("Write to DJ Apps...")
        self.write_to_apps_btn.setProperty("variant", "primary")
        self.write_to_apps_btn.setToolTip(
            "Write this finished set as a new playlist directly into your DJ app libraries"
        )
        self.write_to_apps_btn.clicked.connect(self._on_write_to_dj_apps)
        btn_row.addWidget(self.write_to_apps_btn)

        layout.addLayout(btn_row)

        return panel

    def _build_inspector_column(self) -> QScrollArea:
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setMinimumWidth(330)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        panel = QFrame()
        panel.setObjectName("InspectorPanel")
        panel.setStyleSheet(
            "QGroupBox { margin-top: 7px; padding: 6px 6px 5px 6px; }"
        )
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(8, 5, 8, 5)
        layout.setSpacing(3)

        hdr_row = QHBoxLayout()
        hdr = QLabel("Transition & Cue Inspector")
        hdr.setObjectName("SectionHeader")
        hdr_row.addWidget(hdr)
        hdr_row.addStretch()
        self.inspector_flow_badge = make_badge("—")
        hdr_row.addWidget(self.inspector_flow_badge)
        layout.addLayout(hdr_row)

        self.inspector_track_label = QLabel("Select a track in the setlist")
        self.inspector_track_label.setStyleSheet("font-weight: 700; color: #F1F5F9;")
        self.inspector_track_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        layout.addWidget(self.inspector_track_label)

        self.inspector_transition_label = QLabel("Next transition: —")
        self.inspector_transition_label.setObjectName("MutedLabel")
        self.inspector_transition_label.setWordWrap(True)
        layout.addWidget(self.inspector_transition_label)

        # Cue picker table + Mix-In / Mix-Out click-to-set buttons
        cue_box = QGroupBox("Track Cues")
        cue_layout = QVBoxLayout(cue_box)
        cue_layout.setContentsMargins(6, 4, 6, 4)
        cue_layout.setSpacing(4)

        self.cue_table = QTableWidget(0, 3)
        self.cue_table.setHorizontalHeaderLabels(["Cue", "Type", "Time"])
        c_hdr = self.cue_table.horizontalHeader()
        c_hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        c_hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        c_hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.cue_table.verticalHeader().setVisible(False)
        self.cue_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.cue_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.cue_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.cue_table.setMinimumHeight(56)
        self.cue_table.setMaximumHeight(68)
        self.cue_table.cellDoubleClicked.connect(self._on_cue_double_clicked)
        cue_layout.addWidget(self.cue_table)

        cue_btn_row = QHBoxLayout()
        cue_btn_row.setSpacing(6)
        self.set_cue_mix_in_btn = QPushButton("Set Mix-In")
        self.set_cue_mix_in_btn.setStyleSheet("padding: 4px 10px;")
        self.set_cue_mix_in_btn.clicked.connect(self._apply_selected_cue_mix_in)
        self.set_cue_mix_out_btn = QPushButton("Set Mix-Out")
        self.set_cue_mix_out_btn.setStyleSheet("padding: 4px 10px;")
        self.set_cue_mix_out_btn.clicked.connect(self._apply_selected_cue_mix_out)
        cue_btn_row.addWidget(self.set_cue_mix_in_btn)
        cue_btn_row.addWidget(self.set_cue_mix_out_btn)
        cue_layout.addLayout(cue_btn_row)
        layout.addWidget(cue_box)

        # Mix / Transition Parameters
        params_box = QGroupBox("Mix && Transition Controls")
        params_grid = QGridLayout(params_box)
        params_grid.setContentsMargins(6, 4, 6, 4)
        params_grid.setSpacing(4)
        params_grid.setColumnStretch(1, 1)
        params_grid.setColumnStretch(3, 1)

        params_grid.addWidget(QLabel("Mix-In:"), 0, 0)
        self.mix_in_spin = QDoubleSpinBox()
        self.mix_in_spin.setRange(-1.0, 3600.0)
        self.mix_in_spin.setDecimals(2)
        self.mix_in_spin.setSingleStep(1.0)
        self.mix_in_spin.setSpecialValueText("Unset")
        self.mix_in_spin.setSuffix(" s")
        self.mix_in_spin.setMinimumWidth(80)
        self.mix_in_spin.valueChanged.connect(self._on_inspector_edited)
        params_grid.addWidget(self.mix_in_spin, 0, 1)

        params_grid.addWidget(QLabel("Mix-Out:"), 0, 2)
        self.mix_out_spin = QDoubleSpinBox()
        self.mix_out_spin.setRange(-1.0, 3600.0)
        self.mix_out_spin.setDecimals(2)
        self.mix_out_spin.setSingleStep(1.0)
        self.mix_out_spin.setSpecialValueText("Unset")
        self.mix_out_spin.setSuffix(" s")
        self.mix_out_spin.setMinimumWidth(80)
        self.mix_out_spin.valueChanged.connect(self._on_inspector_edited)
        params_grid.addWidget(self.mix_out_spin, 0, 3)

        params_grid.addWidget(QLabel("Overlap:"), 1, 0)
        self.overlap_spin = QDoubleSpinBox()
        self.overlap_spin.setRange(0.0, 120.0)
        self.overlap_spin.setDecimals(1)
        self.overlap_spin.setSingleStep(2.0)
        self.overlap_spin.setSuffix(" s")
        self.overlap_spin.setMinimumWidth(80)
        self.overlap_spin.valueChanged.connect(self._on_inspector_edited)
        params_grid.addWidget(self.overlap_spin, 1, 1)

        params_grid.addWidget(QLabel("Style:"), 1, 2)
        self.transition_type_combo = QComboBox()
        self.transition_type_combo.setMinimumWidth(88)
        for tt in TransitionType:
            self.transition_type_combo.addItem(
                TRANSITION_TYPE_LABELS.get(tt, tt.value),
                tt.value,
            )
        self.transition_type_combo.currentIndexChanged.connect(self._on_inspector_edited)
        params_grid.addWidget(self.transition_type_combo, 1, 3)

        layout.addWidget(params_box)

        self.notes_edit = QPlainTextEdit()
        self.notes_edit.setPlaceholderText("DJ notes (cue reminders, phrasing, EQ swap hints)...")
        self.notes_edit.setMinimumHeight(32)
        self.notes_edit.setMaximumHeight(40)
        self.notes_edit.textChanged.connect(self._on_inspector_edited)
        layout.addWidget(self.notes_edit)

        # Audio preview triggers
        preview_row = QHBoxLayout()
        preview_row.setSpacing(6)
        self.preview_track_btn = QPushButton("Preview Track")
        self.preview_track_btn.setProperty("variant", "secondary")
        self.preview_track_btn.setStyleSheet("padding: 5px 10px;")
        self.preview_track_btn.clicked.connect(self.preview_selected_track)
        self.preview_transition_btn = QPushButton("Preview Transition (A -> B)")
        self.preview_transition_btn.setProperty("variant", "primary")
        self.preview_transition_btn.setStyleSheet("padding: 5px 10px;")
        self.preview_transition_btn.clicked.connect(self.preview_selected_transition)
        preview_row.addWidget(self.preview_track_btn)
        preview_row.addWidget(self.preview_transition_btn)
        layout.addLayout(preview_row)

        self.discover_similar_btn = QPushButton("Discover Similar Tracks...")
        self.discover_similar_btn.setProperty("variant", "secondary")
        self.discover_similar_btn.setStyleSheet("padding: 4px 10px;")
        self.discover_similar_btn.clicked.connect(self._on_discover_similar_clicked)
        layout.addWidget(self.discover_similar_btn)

        layout.addStretch()
        scroll.setWidget(panel)
        return scroll

    # ------------------------------------------------------------------
    # Refresh & Synchronization
    # ------------------------------------------------------------------
    def _selected_set_row(self) -> int:
        rows = self.set_table.selectionModel().selectedRows()
        if not rows:
            return -1
        row = rows[0].row()
        if 0 <= row < len(self._dj_set.entries):
            return row
        return -1

    def _select_set_row(self, row: int) -> None:
        if 0 <= row < self.set_table.rowCount():
            self.set_table.selectRow(row)
        else:
            self.set_table.clearSelection()
            self._sync_selection_dependents(-1)

    def _reference_track_for_pool(self) -> Optional[Track]:
        if self._library is None or not self._dj_set.entries:
            return None
        row = self._selected_set_row()
        if row < 0:
            row = len(self._dj_set.entries) - 1
        tid = self._dj_set.entries[row].track_id
        return self._library.tracks.get(tid)

    def _refresh_all(self, select_row: Optional[int] = None) -> None:
        current_row = self._selected_set_row() if select_row is None else select_row
        self._recompute_analysis()
        self._refresh_set_table(select_row=current_row)
        self._refresh_pool_table()
        self._refresh_metrics()
        self._sync_selection_dependents(self._selected_set_row())

    def _recompute_analysis(self) -> None:
        if self._library is None:
            self._analysis = None
            return
        self._analysis = analyze_set(self._dj_set, self._library)

    def selected_pool_playlist(self) -> Optional[str]:
        """Return the selected playlist slash-path from the pool selector, or None for All Tracks."""
        if not hasattr(self, "pool_playlist_combo"):
            return None
        raw = str(self.pool_playlist_combo.currentData() or "").strip()
        return raw or None

    def _refresh_playlist_combo(self, preferred_path: Optional[str] = None) -> None:
        if not hasattr(self, "pool_playlist_combo"):
            return
        keep_path = preferred_path if preferred_path is not None else (self.selected_pool_playlist() or "")
        self.pool_playlist_combo.blockSignals(True)
        try:
            self.pool_playlist_combo.clear()
            self.pool_playlist_combo.addItem("All Library Tracks", "")
            if self._library is not None:
                for path, count in list_library_playlists(self._library):
                    self.pool_playlist_combo.addItem(f"{path} ({count})", path)
            idx = self.pool_playlist_combo.findData(keep_path)
            self.pool_playlist_combo.setCurrentIndex(idx if idx >= 0 else 0)
        finally:
            self.pool_playlist_combo.blockSignals(False)
        self._update_playlist_action_buttons()

    def _update_playlist_action_buttons(self) -> None:
        if not hasattr(self, "load_playlist_btn"):
            return
        has_pl = self.selected_pool_playlist() is not None and self._library is not None
        self.load_playlist_btn.setEnabled(has_pl)
        self.design_around_playlist_btn.setEnabled(has_pl)

    def _on_pool_playlist_changed(self) -> None:
        self._update_playlist_action_buttons()
        self._refresh_pool_table()

    def _refresh_pool_table(self) -> None:
        self.pool_table.setRowCount(0)
        self._pool_tracks = []
        self._pool_scores = {}

        if self._library is None:
            self.pool_count_badge.setText("0 tracks")
            return

        selected_pl = self.selected_pool_playlist()
        pl_track_ids: Optional[set[str]] = None
        if selected_pl is not None:
            try:
                _, pl_node = resolve_playlist(self._library, selected_pl)
                pl_track_ids = {tid for tid in pl_node.track_ids if tid in self._library.tracks}
            except ValueError:
                pl_track_ids = None

        query = self.pool_search_edit.text().strip().lower()
        candidates: list[Track] = []
        # When "Compatible Next Tracks" is enabled, search across the full library so the DJ can
        # discover compatible bridge/fill tracks around their selected playlist.
        restrict_to_playlist = pl_track_ids is not None and not self.compatible_next_chk.isChecked()
        source_iterable = (
            [self._library.tracks[tid] for tid in pl_node.track_ids if tid in self._library.tracks]
            if (restrict_to_playlist and pl_track_ids is not None)
            else self._library.tracks.values()
        )
        seen_cand_ids: set[str] = set()
        for track in source_iterable:
            if track.track_id in seen_cand_ids:
                continue
            seen_cand_ids.add(track.track_id)
            if query:
                norm_key = normalize_key(track.musical_key, "camelot") if track.musical_key else ""
                haystack = " ".join(
                    [
                        track.title,
                        track.artist,
                        track.genre,
                        track.musical_key,
                        norm_key,
                        f"{track.bpm:.1f}" if track.bpm else "",
                    ]
                ).lower()
                if query not in haystack:
                    continue
            candidates.append(track)

        ref_track = self._reference_track_for_pool() if self.compatible_next_chk.isChecked() else None
        if ref_track is not None:
            ranked = suggest_next_tracks(
                ref_track,
                candidates,
                exclude_ids=set(),
                limit=len(candidates) + 1,
            )
            ordered_tracks: list[Track] = []
            for cand, ts, _rank in ranked:
                ordered_tracks.append(cand)
                self._pool_scores[cand.track_id] = ts
            # Include ref_track itself at the bottom if it matched the search query
            for cand in candidates:
                if cand.track_id == ref_track.track_id:
                    ordered_tracks.append(cand)
                    break
            self._pool_tracks = ordered_tracks
        else:
            self._pool_tracks = candidates

        for track in self._pool_tracks:
            row = self.pool_table.rowCount()
            self.pool_table.insertRow(row)

            label = track.title or Path(track.file_path).stem or track.track_id
            if track.artist:
                label = f"{label} — {track.artist}"
            title_item = QTableWidgetItem(label)
            title_item.setData(Qt.ItemDataRole.UserRole, track.track_id)
            in_pl_suffix = " (In selected playlist)" if (pl_track_ids is not None and track.track_id in pl_track_ids) else ""
            title_item.setToolTip(f"{label}{in_pl_suffix}")
            self.pool_table.setItem(row, 0, title_item)

            bpm_str = f"{track.bpm:.1f}" if track.bpm else "—"
            self.pool_table.setItem(row, 1, QTableWidgetItem(bpm_str))

            cam_key = normalize_key(track.musical_key, "camelot") if track.musical_key else "—"
            self.pool_table.setItem(row, 2, QTableWidgetItem(cam_key or "—"))

            energy_val = estimate_track_energy(track)
            self.pool_table.setItem(row, 3, QTableWidgetItem(str(energy_val)))

            ts = self._pool_scores.get(track.track_id)
            if ts is not None:
                match_item = QTableWidgetItem(f"{ts.overall_score:.0f}%")
                match_item.setForeground(QColor(RATING_COLORS.get(ts.rating, COLORS["text_secondary"])))
                match_item.setToolTip(f"{ts.harmonic_label} | BPM {ts.bpm_relation}")
            elif ref_track is not None and track.track_id == ref_track.track_id:
                match_item = QTableWidgetItem("Ref")
                match_item.setForeground(QColor(COLORS["text_muted"]))
            else:
                match_item = QTableWidgetItem("—")
                match_item.setForeground(QColor(COLORS["text_muted"]))
            self.pool_table.setItem(row, 4, match_item)

        if restrict_to_playlist and pl_track_ids is not None:
            self.pool_count_badge.setText(f"{len(self._pool_tracks)} / {len(pl_track_ids)} (PL)")
        else:
            self.pool_count_badge.setText(f"{len(self._pool_tracks)} / {len(self._library.tracks)}")

    def _refresh_set_table(self, select_row: int = -1) -> None:
        self.set_table.blockSignals(True)
        try:
            self.set_table.setRowCount(0)
            transitions = self._analysis.transitions if self._analysis is not None else []
            for idx, entry in enumerate(self._dj_set.entries):
                row = self.set_table.rowCount()
                self.set_table.insertRow(row)
                self._populate_set_row(row, entry, transitions[idx] if idx < len(transitions) else None)

            if 0 <= select_row < self.set_table.rowCount():
                self.set_table.selectRow(select_row)
            elif self.set_table.rowCount() > 0 and select_row >= self.set_table.rowCount():
                self.set_table.selectRow(self.set_table.rowCount() - 1)
        finally:
            self.set_table.blockSignals(False)

    def _populate_set_row(
        self,
        row: int,
        entry: SetEntry,
        next_score: Optional[TransitionScore],
    ) -> None:
        track = self._library.tracks.get(entry.track_id) if self._library else None
        title = (track.title if track else None) or entry.track_id
        artist = (track.artist if track else "") or "—"
        bpm_str = f"{track.bpm:.1f}" if (track and track.bpm) else "—"
        key_str = (
            normalize_key(track.musical_key, "camelot")
            if (track and track.musical_key)
            else "—"
        ) or "—"
        energy_str = str(estimate_track_energy(track)) if track else "—"
        mix_in_str = format_ms_short(entry.mix_in_ms) if entry.mix_in_ms is not None else "—"
        mix_out_str = format_ms_short(entry.mix_out_ms) if entry.mix_out_ms is not None else "—"
        notes_preview = entry.notes.replace("\n", " ").strip()
        if len(notes_preview) > 28:
            notes_preview = notes_preview[:27] + "…"

        anchor_ids = set(self._dj_set.extra.get("anchor_track_ids") or [])
        if anchor_ids:
            is_anchor = entry.track_id in anchor_ids
            idx_text = f"{row + 1} ★" if is_anchor else str(row + 1)
            idx_item = QTableWidgetItem(idx_text)
            if is_anchor:
                idx_item.setForeground(QColor(COLORS["accent"]))
                idx_item.setToolTip("Anchor track from source playlist")
            else:
                idx_item.setForeground(QColor(COLORS["text_secondary"]))
                idx_item.setToolTip("Added from library")
        else:
            idx_item = QTableWidgetItem(str(row + 1))
        idx_item.setData(Qt.ItemDataRole.UserRole, entry.track_id)
        self.set_table.setItem(row, 0, idx_item)
        self.set_table.setItem(row, 1, QTableWidgetItem(title))
        self.set_table.setItem(row, 2, QTableWidgetItem(artist))
        self.set_table.setItem(row, 3, QTableWidgetItem(bpm_str))
        self.set_table.setItem(row, 4, QTableWidgetItem(key_str))
        self.set_table.setItem(row, 5, QTableWidgetItem(energy_str))
        self.set_table.setItem(row, 6, QTableWidgetItem(mix_in_str))
        self.set_table.setItem(row, 7, QTableWidgetItem(mix_out_str))

        if next_score is not None:
            flow_item = QTableWidgetItem(f"{next_score.overall_score:.0f}%")
            flow_item.setForeground(
                QColor(RATING_COLORS.get(next_score.rating, COLORS["text_secondary"]))
            )
            flow_item.setToolTip(
                f"{next_score.rating.upper()}: {next_score.harmonic_label} | BPM {next_score.bpm_relation}"
            )
        else:
            flow_item = QTableWidgetItem("Finale" if row == len(self._dj_set.entries) - 1 else "—")
            flow_item.setForeground(QColor(COLORS["text_muted"]))
        self.set_table.setItem(row, 8, flow_item)
        self.set_table.setItem(row, 9, QTableWidgetItem(notes_preview))

    def _refresh_metrics(self) -> None:
        count = len(self._dj_set.entries)
        self.metrics_tracks_badge.setText(f"{count} track{'s' if count != 1 else ''}")

        if self._analysis is None or count == 0:
            self.metrics_runtime_badge.setText("00:00")
            self.metrics_bpm_badge.setText("Avg BPM: —")
            self.metrics_flow_badge.setText("Flow: —")
            self.metrics_flow_badge.setProperty("tone", "")
            self.metrics_flow_badge.style().unpolish(self.metrics_flow_badge)
            self.metrics_flow_badge.style().polish(self.metrics_flow_badge)
            self.warnings_badge.setVisible(False)
            self.timeline_widget.set_data([], None, -1)
            return

        dur_str = format_ms_short(self._analysis.estimated_duration_ms)
        self.metrics_runtime_badge.setText(f"Est {dur_str}")

        if self._analysis.avg_bpm is not None:
            self.metrics_bpm_badge.setText(f"Avg {self._analysis.avg_bpm:.1f} BPM")
        else:
            self.metrics_bpm_badge.setText("Avg BPM: —")

        avg_flow = self._analysis.average_score
        self.metrics_flow_badge.setText(f"Flow {avg_flow:.0f}%")
        if avg_flow >= 80.0:
            tone = "success"
        elif avg_flow >= 60.0:
            tone = "accent"
        elif avg_flow >= 40.0:
            tone = "warning"
        else:
            tone = "danger"
        self.metrics_flow_badge.setProperty("tone", tone)
        self.metrics_flow_badge.style().unpolish(self.metrics_flow_badge)
        self.metrics_flow_badge.style().polish(self.metrics_flow_badge)

        if self._analysis.warnings:
            wn = len(self._analysis.warnings)
            self.warnings_badge.setText(f"{wn} warning{'s' if wn != 1 else ''}")
            self.warnings_badge.setProperty("tone", "warning")
            self.warnings_badge.setToolTip("\n".join(self._analysis.warnings))
            self.warnings_badge.style().unpolish(self.warnings_badge)
            self.warnings_badge.style().polish(self.warnings_badge)
            self.warnings_badge.setVisible(True)
        else:
            self.warnings_badge.setVisible(False)

        tracks = [
            self._library.tracks[e.track_id]
            for e in self._dj_set.entries
            if self._library is not None and e.track_id in self._library.tracks
        ]
        self.timeline_widget.set_data(tracks, self._analysis, self._selected_set_row())

    def _sync_selection_dependents(self, row: int) -> None:
        self.timeline_widget.set_selected_index(row)
        self._populate_inspector(row)

        track: Optional[Track] = None
        mix_in_ms: Optional[float] = None
        mix_out_ms: Optional[float] = None
        if 0 <= row < len(self._dj_set.entries) and self._library is not None:
            entry = self._dj_set.entries[row]
            track = self._library.tracks.get(entry.track_id)
            mix_in_ms = entry.mix_in_ms
            mix_out_ms = entry.mix_out_ms
        self.audio_preview_bar.set_track_context(track, mix_in_ms, mix_out_ms)

        if self.compatible_next_chk.isChecked():
            self._refresh_pool_table()

    def _populate_inspector(self, row: int) -> None:
        self._updating_inspector = True
        try:
            self.cue_table.setRowCount(0)
            self._inspector_cues = []

            if not (0 <= row < len(self._dj_set.entries)) or self._library is None:
                self.inspector_track_label.setText("No set track selected")
                self.inspector_transition_label.setText("Next transition: —")
                self.inspector_flow_badge.setText("—")
                self.inspector_flow_badge.setProperty("tone", "")
                self.inspector_flow_badge.style().unpolish(self.inspector_flow_badge)
                self.inspector_flow_badge.style().polish(self.inspector_flow_badge)
                self.mix_in_spin.setValue(-1.0)
                self.mix_out_spin.setValue(-1.0)
                self.overlap_spin.setValue(16.0)
                self.notes_edit.setPlainText("")
                self._set_inspector_enabled(False)
                return

            self._set_inspector_enabled(True)
            entry = self._dj_set.entries[row]
            track = self._library.tracks.get(entry.track_id)
            if track is not None:
                disp = f"#{row + 1} {track.artist} — {track.title}" if track.artist else f"#{row + 1} {track.title}"
            else:
                disp = f"#{row + 1} {entry.track_id}"
            self.inspector_track_label.setText(disp)
            self.inspector_track_label.setToolTip(disp)

            # Transition info to next track
            if (
                self._analysis is not None
                and row < len(self._analysis.transitions)
                and row + 1 < len(self._dj_set.entries)
            ):
                ts = self._analysis.transitions[row]
                next_entry = self._dj_set.entries[row + 1]
                next_track = self._library.tracks.get(next_entry.track_id)
                next_name = (next_track.title if next_track else None) or next_entry.track_id
                delta_str = f"{ts.bpm_delta:+.1f} BPM" if ts.bpm_delta is not None else "BPM n/a"
                self.inspector_transition_label.setText(
                    f"-> {next_name}: {ts.harmonic_label}, {delta_str} ({ts.bpm_relation})"
                )
                self.inspector_flow_badge.setText(f"{ts.overall_score:.0f}% {ts.rating.upper()}")
                tone_map = {
                    "excellent": "success",
                    "good": "accent",
                    "caution": "warning",
                    "clash": "danger",
                }
                self.inspector_flow_badge.setProperty("tone", tone_map.get(ts.rating, ""))
                self.preview_transition_btn.setEnabled(True)
            else:
                self.inspector_transition_label.setText("Finale track (no outgoing transition)")
                self.inspector_flow_badge.setText("Finale")
                self.inspector_flow_badge.setProperty("tone", "")
                self.preview_transition_btn.setEnabled(False)
            self.inspector_flow_badge.style().unpolish(self.inspector_flow_badge)
            self.inspector_flow_badge.style().polish(self.inspector_flow_badge)

            # Cues table
            if track is not None:
                cues = sorted(track.cues, key=lambda c: c.position_ms)
                self._inspector_cues = cues
                for cue in cues:
                    c_row = self.cue_table.rowCount()
                    self.cue_table.insertRow(c_row)
                    name = cue.name.strip() or _cue_type_label(cue)
                    self.cue_table.setItem(c_row, 0, QTableWidgetItem(name))
                    self.cue_table.setItem(c_row, 1, QTableWidgetItem(_cue_type_label(cue)))
                    self.cue_table.setItem(c_row, 2, QTableWidgetItem(format_ms_short(cue.position_ms)))
                if cues:
                    self.cue_table.selectRow(0)

            self.mix_in_spin.setValue(entry.mix_in_ms / 1000.0 if entry.mix_in_ms is not None else -1.0)
            self.mix_out_spin.setValue(entry.mix_out_ms / 1000.0 if entry.mix_out_ms is not None else -1.0)
            self.overlap_spin.setValue(float(entry.overlap_sec))
            t_idx = self.transition_type_combo.findData(entry.transition_type.value)
            if t_idx >= 0:
                self.transition_type_combo.setCurrentIndex(t_idx)
            self.notes_edit.setPlainText(entry.notes)
        finally:
            self._updating_inspector = False

    def _set_inspector_enabled(self, enabled: bool) -> None:
        self.cue_table.setEnabled(enabled)
        self.set_cue_mix_in_btn.setEnabled(enabled)
        self.set_cue_mix_out_btn.setEnabled(enabled)
        self.mix_in_spin.setEnabled(enabled)
        self.mix_out_spin.setEnabled(enabled)
        self.overlap_spin.setEnabled(enabled)
        self.transition_type_combo.setEnabled(enabled)
        self.notes_edit.setEnabled(enabled)
        self.preview_track_btn.setEnabled(enabled)
        if hasattr(self, "discover_similar_btn"):
            self.discover_similar_btn.setEnabled(enabled)
        if not enabled:
            self.preview_transition_btn.setEnabled(False)

    # ------------------------------------------------------------------
    # Set Building & Manipulation Actions
    # ------------------------------------------------------------------
    def _on_set_metadata_changed(self) -> None:
        if self._updating_ui:
            return
        self._dj_set.name = self.set_name_edit.text().strip() or "Untitled Set"
        preset_raw = self.energy_preset_combo.currentData()
        if preset_raw is not None:
            self._dj_set.energy_preset = EnergyCurvePreset(str(preset_raw))
        self._dj_set.updated_at = _utc_now_iso()
        self._recompute_analysis()
        self._refresh_metrics()

    def auto_design_set(self) -> None:
        """Auto-design an ordered DJ set from the loaded library (or selected playlist) using the chosen curve & duration."""
        if self._library is None or not self._library.tracks:
            QMessageBox.information(
                self, "No Library Loaded", "Load a DJ library or the Demo Library first."
            )
            return
        selected_pl = self.selected_pool_playlist()
        if selected_pl is not None:
            self.design_around_selected_playlist(mode="expand")
            return
        preset = EnergyCurvePreset(str(self.energy_preset_combo.currentData()))
        dur_val = self.target_duration_spin.value()
        target_min = float(dur_val) if dur_val > 0 else None
        raw_name = self.set_name_edit.text().strip()
        set_name = raw_name if (raw_name and raw_name != "Untitled Set") else "Auto-Designed Set"

        designed = auto_order_set(
            list(self._library.tracks.values()),
            name=set_name,
            preset=preset,
            target_duration_min=target_min,
        )
        self.set_dj_set(designed)

    def load_selected_playlist_as_is(self) -> None:
        """Load the playlist currently chosen in the pool selector keeping its original track order."""
        if self._library is None:
            return
        pl_path = self.selected_pool_playlist()
        if pl_path is None:
            QMessageBox.information(
                self, "Select a Playlist", "Choose a playlist from the Pool Playlist dropdown first."
            )
            return
        preset = EnergyCurvePreset(str(self.energy_preset_combo.currentData()))
        loaded = load_set_from_playlist(self._library, pl_path, preset=preset)
        self.set_dj_set(loaded)

    def design_around_selected_playlist(
        self,
        mode: str = "expand",
        preserve_anchor_order: bool = False,
    ) -> None:
        """Design a set anchored around the selected playlist using the full library for bridges/expansion."""
        if self._library is None:
            return
        pl_path = self.selected_pool_playlist()
        if pl_path is None:
            QMessageBox.information(
                self, "Select a Playlist", "Choose a playlist from the Pool Playlist dropdown first."
            )
            return
        preset = EnergyCurvePreset(str(self.energy_preset_combo.currentData()))
        dur_val = self.target_duration_spin.value()
        target_min = float(dur_val) if dur_val > 0 else None
        raw_name = self.set_name_edit.text().strip()
        custom_name = raw_name if (raw_name and raw_name != "Untitled Set" and not raw_name.endswith(")")) else None

        designed = design_set_around_playlist(
            self._library,
            pl_path,
            mode=mode,
            preset=preset,
            target_duration_min=target_min,
            name=custom_name,
            preserve_anchor_order=preserve_anchor_order,
        )
        self.set_dj_set(designed)

    def open_playlist_in_designer(
        self,
        playlist_path: str,
        *,
        auto_design: bool = True,
        mode: str = "expand",
    ) -> None:
        """Select ``playlist_path`` in the Set Designer pool and load or design a set around it."""
        if self._library is None:
            return
        resolved_path, _ = resolve_playlist(self._library, playlist_path)
        self._refresh_playlist_combo(preferred_path=resolved_path)
        if auto_design:
            self.design_around_selected_playlist(mode=mode)
        else:
            self.load_selected_playlist_as_is()

    def smart_reorder_set(self) -> None:
        """Reorder only the tracks currently in the setlist for optimal harmonic/BPM/energy flow."""
        if self._library is None or not self._dj_set.entries:
            return
        tracks: list[Track] = []
        notes_by_id: dict[str, str] = {}
        for entry in self._dj_set.entries:
            tr = self._library.tracks.get(entry.track_id)
            if tr is not None:
                tracks.append(tr)
                if entry.notes:
                    notes_by_id[entry.track_id] = entry.notes
        if len(tracks) < 2:
            return

        preset = EnergyCurvePreset(str(self.energy_preset_combo.currentData()))
        set_name = self.set_name_edit.text().strip() or self._dj_set.name
        reordered = auto_order_set(
            tracks,
            name=set_name,
            preset=preset,
            target_duration_min=None,
        )
        for entry in reordered.entries:
            if entry.track_id in notes_by_id:
                entry.notes = notes_by_id[entry.track_id]
        self.set_dj_set(reordered)

    def add_selected_pool_track(self) -> None:
        """Append the currently selected pool track to the setlist."""
        rows = self.pool_table.selectionModel().selectedRows()
        if not rows:
            return
        self.add_pool_row_to_set(rows[0].row())

    def _on_pool_double_clicked(self, row: int, _col: int) -> None:
        self.add_pool_row_to_set(row)

    def add_pool_row_to_set(self, pool_row: int) -> None:
        """Append the track at pool_row in the pool table into the setlist."""
        if self._library is None or not (0 <= pool_row < len(self._pool_tracks)):
            return
        self.append_track_to_set(self._pool_tracks[pool_row])

    def append_track_to_set(self, track: Track) -> None:
        """Append ``track`` to the setlist (promoting into library pool if newly discovered)."""
        if self._library is None:
            self._library = Library(source_format=FormatId.DJCU_ARCHIVE, source_path="")
        if track.track_id not in self._library.tracks:
            self._library.add_track(copy.deepcopy(track))
        stored_track = self._library.tracks[track.track_id]
        mix_in_ms, mix_out_ms = default_mix_points(stored_track)
        t_type = TransitionType.BLEND
        if self._dj_set.entries:
            prev = self._library.tracks.get(self._dj_set.entries[-1].track_id)
            if prev is not None:
                ts = score_transition(prev, stored_track)
                if ts.bpm_relation == "large_jump":
                    t_type = TransitionType.ECHO_OUT if ts.harmonic_score >= 60.0 else TransitionType.CUT
                elif ts.bpm_relation in ("half_time", "double_time"):
                    t_type = TransitionType.DROP_SWAP
                elif ts.overall_score < 80.0:
                    t_type = TransitionType.EQ_SWAP

        self._dj_set.entries.append(
            SetEntry(
                track_id=stored_track.track_id,
                mix_in_ms=mix_in_ms,
                mix_out_ms=mix_out_ms,
                overlap_sec=16.0,
                transition_type=t_type,
                notes="",
            )
        )
        self._dj_set.updated_at = _utc_now_iso()
        self._refresh_all(select_row=len(self._dj_set.entries) - 1)

    def append_transition_pair(
        self,
        track_a: Track,
        track_b: Track,
        metadata: Optional[dict] = None,
    ) -> None:
        """Append a matched Deck A / Deck B pair from the Mashup & Transition Finder into the setlist."""
        meta = dict(metadata or {})
        if self._library is None:
            self._library = Library(source_format=FormatId.DJCU_ARCHIVE, source_path="")
        if track_a.track_id not in self._library.tracks:
            self._library.add_track(copy.deepcopy(track_a))
        if track_b.track_id not in self._library.tracks:
            self._library.add_track(copy.deepcopy(track_b))

        stored_a = self._library.tracks[track_a.track_id]
        stored_b = self._library.tracks[track_b.track_id]
        def_in_a, def_out_a = default_mix_points(stored_a)
        def_in_b, def_out_b = default_mix_points(stored_b)

        raw_t_type = meta.get("transition_type")
        t_type: TransitionType
        if isinstance(raw_t_type, TransitionType):
            t_type = raw_t_type
        elif isinstance(raw_t_type, str) and raw_t_type:
            try:
                t_type = TransitionType(raw_t_type)
            except ValueError:
                t_type = TransitionType.BLEND
        else:
            ts = score_transition(stored_a, stored_b)
            if ts.bpm_relation == "large_jump":
                t_type = TransitionType.ECHO_OUT if ts.harmonic_score >= 60.0 else TransitionType.CUT
            elif ts.bpm_relation in ("half_time", "double_time"):
                t_type = TransitionType.DROP_SWAP
            elif ts.overall_score < 80.0:
                t_type = TransitionType.EQ_SWAP
            else:
                t_type = TransitionType.BLEND

        overlap_raw = meta.get("overlap_sec")
        overlap_sec = float(overlap_raw) if overlap_raw is not None else 16.0
        overlap_sec = max(0.0, min(120.0, overlap_sec))

        mode = str(meta.get("mode") or "transition").lower()
        mix_out_a = meta.get("mix_out_a_ms")
        if mix_out_a is None:
            mix_out_a = meta.get("start_a_ms") if mode == "mashup" else def_out_a
        mix_in_a = meta.get("mix_in_a_ms")
        if mix_in_a is None:
            mix_in_a = meta.get("start_a_ms") if mode == "mashup" else def_in_a
        mix_in_b = meta.get("mix_in_b_ms")
        if mix_in_b is None:
            mix_in_b = meta.get("start_b_ms") if mode == "mashup" else def_in_b

        note_parts: list[str] = []
        if meta.get("label"):
            note_parts.append(str(meta["label"]))
        if meta.get("mix_tip"):
            note_parts.append(str(meta["mix_tip"]))
        note_text = " — ".join(p for p in note_parts if p).strip()
        note_a = str(meta.get("notes_a") or note_text)
        note_b = str(meta.get("notes_b") or (f"Mashup layer with {stored_a.title}" if mode == "mashup" else ""))

        if self._dj_set.entries and self._dj_set.entries[-1].track_id == stored_a.track_id:
            entry_a = self._dj_set.entries[-1]
            if mix_out_a is not None:
                entry_a.mix_out_ms = float(mix_out_a)
            entry_a.overlap_sec = overlap_sec
            entry_a.transition_type = t_type
            if note_a:
                entry_a.notes = f"{entry_a.notes} | {note_a}".strip(" |") if entry_a.notes else note_a
            idx_a = len(self._dj_set.entries) - 1
        else:
            self._dj_set.entries.append(
                SetEntry(
                    track_id=stored_a.track_id,
                    mix_in_ms=float(mix_in_a) if mix_in_a is not None else None,
                    mix_out_ms=float(mix_out_a) if mix_out_a is not None else None,
                    overlap_sec=overlap_sec,
                    transition_type=t_type,
                    notes=note_a,
                )
            )
            idx_a = len(self._dj_set.entries) - 1

        self._dj_set.entries.append(
            SetEntry(
                track_id=stored_b.track_id,
                mix_in_ms=float(mix_in_b) if mix_in_b is not None else None,
                mix_out_ms=def_out_b,
                overlap_sec=16.0,
                transition_type=TransitionType.BLEND,
                notes=note_b,
            )
        )
        self._dj_set.updated_at = _utc_now_iso()
        self._refresh_all(select_row=idx_a)

    def _on_discover_similar_clicked(self) -> None:
        row = self._selected_set_row()
        if not (0 <= row < len(self._dj_set.entries)) or self._library is None:
            return
        track = self._library.tracks.get(self._dj_set.entries[row].track_id)
        if track is not None:
            self.discover_similar_requested.emit(track)

    def move_selected_up(self) -> None:
        row = self._selected_set_row()
        if row <= 0:
            return
        entries = self._dj_set.entries
        entries[row - 1], entries[row] = entries[row], entries[row - 1]
        self._dj_set.updated_at = _utc_now_iso()
        self._refresh_all(select_row=row - 1)

    def move_selected_down(self) -> None:
        row = self._selected_set_row()
        if row < 0 or row >= len(self._dj_set.entries) - 1:
            return
        entries = self._dj_set.entries
        entries[row + 1], entries[row] = entries[row], entries[row + 1]
        self._dj_set.updated_at = _utc_now_iso()
        self._refresh_all(select_row=row + 1)

    def remove_selected_entry(self) -> None:
        row = self._selected_set_row()
        if not (0 <= row < len(self._dj_set.entries)):
            return
        self._dj_set.entries.pop(row)
        self._dj_set.updated_at = _utc_now_iso()
        next_row = min(row, len(self._dj_set.entries) - 1)
        self._refresh_all(select_row=next_row)

    def clear_set(self) -> None:
        if not self._dj_set.entries:
            return
        self._dj_set.entries.clear()
        self._dj_set.updated_at = _utc_now_iso()
        self._refresh_all(select_row=-1)

    # ------------------------------------------------------------------
    # Inspector & Timeline Handlers
    # ------------------------------------------------------------------
    def _on_set_selection_changed(self) -> None:
        self._sync_selection_dependents(self._selected_set_row())

    def _on_timeline_track_selected(self, idx: int) -> None:
        self._select_set_row(idx)

    def _on_timeline_transition_selected(self, idx: int) -> None:
        self._select_set_row(idx)

    def _selected_inspector_cue(self) -> Optional[CuePoint]:
        rows = self.cue_table.selectionModel().selectedRows()
        if not rows:
            return self._inspector_cues[0] if self._inspector_cues else None
        idx = rows[0].row()
        if 0 <= idx < len(self._inspector_cues):
            return self._inspector_cues[idx]
        return None

    def _apply_selected_cue_mix_in(self) -> None:
        cue = self._selected_inspector_cue()
        if cue is None:
            return
        self.mix_in_spin.setValue(round(cue.position_ms / 1000.0, 2))

    def _apply_selected_cue_mix_out(self) -> None:
        cue = self._selected_inspector_cue()
        if cue is None:
            return
        self.mix_out_spin.setValue(round(cue.position_ms / 1000.0, 2))

    def _on_cue_double_clicked(self, cue_row: int, _col: int) -> None:
        if not (0 <= cue_row < len(self._inspector_cues)):
            return
        set_row = self._selected_set_row()
        if not (0 <= set_row < len(self._dj_set.entries)) or self._library is None:
            return
        track = self._library.tracks.get(self._dj_set.entries[set_row].track_id)
        if track is None or not track.file_path:
            return
        cue = self._inspector_cues[cue_row]
        title = f"{track.artist} - {track.title}" if track.artist else track.title
        self.audio_preview_bar.controller.play_track(
            track.file_path,
            title=title,
            start_ms=int(max(0.0, cue.position_ms)),
        )

    def _on_inspector_edited(self) -> None:
        if self._updating_inspector:
            return
        row = self._selected_set_row()
        if not (0 <= row < len(self._dj_set.entries)):
            return
        entry = self._dj_set.entries[row]
        mix_in_s = self.mix_in_spin.value()
        mix_out_s = self.mix_out_spin.value()
        entry.mix_in_ms = round(mix_in_s * 1000.0, 1) if mix_in_s >= 0.0 else None
        entry.mix_out_ms = round(mix_out_s * 1000.0, 1) if mix_out_s >= 0.0 else None
        entry.overlap_sec = float(self.overlap_spin.value())
        entry.transition_type = TransitionType(str(self.transition_type_combo.currentData()))
        entry.notes = self.notes_edit.toPlainText()
        self._dj_set.updated_at = _utc_now_iso()

        self._recompute_analysis()
        transitions = self._analysis.transitions if self._analysis is not None else []
        self._populate_set_row(row, entry, transitions[row] if row < len(transitions) else None)
        self._refresh_metrics()

        self.audio_preview_bar.update_mix_points(entry.mix_in_ms, entry.mix_out_ms)

    # ------------------------------------------------------------------
    # Audio Preview Triggers
    # ------------------------------------------------------------------
    def preview_selected_track(self) -> None:
        row = self._selected_set_row()
        if not (0 <= row < len(self._dj_set.entries)) or self._library is None:
            return
        entry = self._dj_set.entries[row]
        track = self._library.tracks.get(entry.track_id)
        if track is None:
            return
        title = f"{track.artist} - {track.title}" if track.artist else track.title
        start_ms = int(max(0.0, entry.mix_in_ms)) if entry.mix_in_ms is not None else 0
        self.audio_preview_bar.controller.play_track(
            track.file_path,
            title=title,
            start_ms=start_ms,
        )

    def preview_selected_transition(self) -> None:
        row = self._selected_set_row()
        if not (0 <= row < len(self._dj_set.entries) - 1) or self._library is None:
            return
        entry_a = self._dj_set.entries[row]
        entry_b = self._dj_set.entries[row + 1]
        track_a = self._library.tracks.get(entry_a.track_id)
        track_b = self._library.tracks.get(entry_b.track_id)
        if track_a is None or track_b is None:
            return
        self.audio_preview_bar.controller.preview_transition(
            track_a.file_path,
            track_b.file_path,
            mix_out_ms=entry_a.mix_out_ms,
            mix_in_ms=entry_b.mix_in_ms,
            overlap_sec=entry_a.overlap_sec,
            label_a=track_a.title or track_a.track_id,
            label_b=track_b.title or track_b.track_id,
        )

    # ------------------------------------------------------------------
    # Save / Load / Export Actions
    # ------------------------------------------------------------------
    def _on_save_set_clicked(self) -> None:
        default_name = f"{self.set_name_edit.text().strip() or 'dj_set'}.djset.json"
        chosen, _ = QFileDialog.getSaveFileName(
            self,
            "Save DJ Set",
            default_name,
            "DJCU2 Set Files (*.djset.json);;JSON Files (*.json)",
        )
        if not chosen:
            return
        try:
            saved = self.save_set_to_file(chosen)
            self._set_export_status("Saved", "success", f"Saved DJ set: {saved}")
        except Exception as exc:
            self._set_export_status("Failed", "danger", f"Save set failed: {exc}")
            QMessageBox.critical(self, "Save Set Failed", str(exc))

    def _on_load_set_clicked(self) -> None:
        chosen, _ = QFileDialog.getOpenFileName(
            self,
            "Load DJ Set",
            "",
            "DJCU2 Set Files (*.djset.json *.json);;All Files (*.*)",
        )
        if not chosen:
            return
        try:
            self.load_set_from_file(chosen)
        except Exception as exc:
            QMessageBox.critical(self, "Load Set Failed", str(exc))

    def send_to_dual_usb(self) -> Optional[Library]:
        """Build a standalone set Library and emit send_to_dual_usb_requested."""
        if self._library is None:
            QMessageBox.warning(self, "No Library Loaded", "Load a DJ library first.")
            return None
        dj_set = self.get_dj_set()
        if not dj_set.entries:
            QMessageBox.warning(self, "Empty Set", "Add or auto-design tracks before sending to Dual USB.")
            return None
        set_lib = build_set_library(dj_set, self._library, embed_mix_cues=True)
        self.send_to_dual_usb_requested.emit(set_lib)
        return set_lib

    def _on_export_dj_library(self) -> None:
        if self._library is None or not self._dj_set.entries:
            QMessageBox.warning(
                self, "Nothing to Export", "Load a library and add or auto-design tracks first."
            )
            return
        dlg = ExportSetLibraryDialog(self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        path = dlg.target_path()
        if not path:
            QMessageBox.warning(self, "Output Path Required", "Specify an output path.")
            return
        try:
            self.start_write_set_to_apps(
                [(dlg.selected_format(), path)],
                embed_mix_cues=dlg.embed_mix_cues(),
                incremental_merge=True,
                ensure_unique_playlist=False,
                create_backup=True,
                dry_run=False,
            )
        except Exception as exc:
            self._set_export_status("Failed", "danger", f"Export failed: {exc}")
            QMessageBox.critical(self, "Export Failed", str(exc))

    def _on_write_to_dj_apps(self) -> None:
        if self._library is None or not self._dj_set.entries:
            QMessageBox.warning(
                self, "Nothing to Write", "Load a library and add or auto-design tracks first."
            )
            return
        dlg = WriteSetToAppsDialog(
            self.set_name_edit.text().strip() or self._dj_set.name,
            source_library=self._library,
            parent=self,
        )
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        targets = dlg.selected_targets()
        if not targets:
            QMessageBox.warning(
                self, "No Target Selected", "Check at least one DJ app and specify its library path."
            )
            return
        try:
            self.start_write_set_to_apps(
                targets,
                playlist_name=dlg.playlist_name(),
                folder_path=dlg.folder_path(),
                embed_mix_cues=dlg.embed_mix_cues(),
                incremental_merge=dlg.incremental_merge(),
                ensure_unique_playlist=dlg.ensure_unique_playlist(),
                create_backup=dlg.create_backup(),
                dry_run=dlg.dry_run_requested,
            )
        except Exception as exc:
            self._set_export_status("Failed", "danger", f"Write to DJ apps failed: {exc}")
            QMessageBox.critical(self, "Write to DJ Apps Failed", str(exc))

    def _on_export_m3u8(self) -> None:
        if self._library is None or not self._dj_set.entries:
            QMessageBox.warning(self, "Nothing to Export", "Add or auto-design tracks first.")
            return
        default_name = f"{self.set_name_edit.text().strip() or 'dj_set'}.m3u8"
        chosen, _ = QFileDialog.getSaveFileName(
            self, "Export M3U8 Playlist", default_name, "M3U8 Playlists (*.m3u8)"
        )
        if chosen:
            try:
                out = self.export_m3u8_to_file(chosen)
                self._set_export_status(
                    "Exported", "success", f"Exported M3U8 playlist: {out}", progress=1, maximum=1
                )
            except Exception as exc:
                self._set_export_status("Failed", "danger", f"M3U8 export failed: {exc}")
                QMessageBox.critical(self, "M3U8 Export Failed", str(exc))

    def _on_export_sheet_html(self) -> None:
        if self._library is None or not self._dj_set.entries:
            QMessageBox.warning(self, "Nothing to Export", "Add or auto-design tracks first.")
            return
        default_name = f"{self.set_name_edit.text().strip() or 'dj_set'}_sheet.html"
        chosen, _ = QFileDialog.getSaveFileName(
            self, "Export Set Sheet (HTML)", default_name, "HTML Files (*.html)"
        )
        if chosen:
            try:
                out = self.export_sheet_html_to_file(chosen)
                self._set_export_status(
                    "Exported", "success", f"Exported HTML set sheet: {out}", progress=1, maximum=1
                )
            except Exception as exc:
                self._set_export_status("Failed", "danger", f"HTML export failed: {exc}")
                QMessageBox.critical(self, "HTML Export Failed", str(exc))

    def _on_export_sheet_markdown(self) -> None:
        if self._library is None or not self._dj_set.entries:
            QMessageBox.warning(self, "Nothing to Export", "Add or auto-design tracks first.")
            return
        default_name = f"{self.set_name_edit.text().strip() or 'dj_set'}_sheet.md"
        chosen, _ = QFileDialog.getSaveFileName(
            self, "Export Set Sheet (Markdown)", default_name, "Markdown Files (*.md)"
        )
        if chosen:
            try:
                out = self.export_sheet_markdown_to_file(chosen)
                self._set_export_status(
                    "Exported", "success", f"Exported Markdown set sheet: {out}", progress=1, maximum=1
                )
            except Exception as exc:
                self._set_export_status("Failed", "danger", f"Markdown export failed: {exc}")
                QMessageBox.critical(self, "Markdown Export Failed", str(exc))
