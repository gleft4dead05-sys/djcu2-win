"""Music Discovery GUI tab: local crate digging, untracked folders, online search, preview & wishlist."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any, Callable, Optional

from PySide6.QtCore import Qt, QUrl, Signal
from PySide6.QtGui import QAction, QColor, QDesktopServices
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from djcu2.core.discovery import (
    CrateWishlist,
    DiscoveredTrack,
    DiscoverySource,
    discover_hidden_gems,
    discover_similar_in_library,
    scan_untracked_local_folder,
)
from djcu2.core.model import Library, Track
from djcu2.core.translate import normalize_key
from djcu2.gui.audio_preview import AudioPreviewBar
from djcu2.gui.theme import COLORS
from djcu2.gui.widgets import format_ms_short, make_badge
from djcu2.gui.worker import DiscoveryWorker

_SOURCE_LABELS: dict[DiscoverySource, str] = {
    DiscoverySource.LOCAL_LIBRARY: "Library",
    DiscoverySource.LOCAL_UNTRACKED: "Local File",
    DiscoverySource.DEEZER: "Deezer",
    DiscoverySource.ITUNES: "iTunes",
}


class MusicDiscoveryPanel(QWidget):
    """Dark-studio Music Discovery tab with local digging, online search, 30s preview & wishlist."""

    add_track_to_set_requested = Signal(object)
    status_message = Signal(str)

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._library: Optional[Library] = None
        self._seed_track: Optional[Track] = None
        self._results: list[DiscoveredTrack] = []
        self._wishlist: CrateWishlist = CrateWishlist(name="Discovery Crate")
        self._worker: Optional[DiscoveryWorker] = None
        self._http_get_json: Optional[Callable[[str, float], dict[str, Any]]] = None

        self._build_ui()
        self._on_mode_changed()
        self._refresh_wishlist_table()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    def set_library(self, library: Optional[Library]) -> None:
        """Bind a loaded Library for local discovery and owned-track filtering."""
        self._library = library
        if library is None:
            self._set_status("Ready", "", "No library loaded — online discovery still available", 0, 100)
        else:
            self._set_status(
                "Ready",
                "accent",
                f"Library ready ({len(library.tracks)} tracks) — pick a discovery mode",
                0,
                100,
            )

    def get_wishlist(self) -> CrateWishlist:
        """Return a copy of the saved Discovery Crate wishlist."""
        return copy.deepcopy(self._wishlist)

    def get_results(self) -> list[DiscoveredTrack]:
        """Return current discovery result items."""
        return list(self._results)

    def discover_from_seed(self, track: Track, *, mode: str = "similar_local") -> None:
        """Seed discovery with ``track`` and execute discovery in ``mode`` immediately."""
        self._seed_track = copy.deepcopy(track)
        self._update_seed_strip()
        if not self.query_edit.text().strip():
            seed_q = " ".join(p for p in (track.artist, track.genre or track.title) if p).strip()
            self.query_edit.setText(seed_q)
        if track.bpm and track.bpm > 0:
            self.target_bpm_spin.setValue(float(track.bpm))

        idx = self.mode_combo.findData(mode)
        if idx >= 0:
            self.mode_combo.setCurrentIndex(idx)
        self.run_discovery()

    def clear_seed(self) -> None:
        self._seed_track = None
        self.target_bpm_spin.setValue(0.0)
        self._update_seed_strip()

    def wait_for_worker(self, timeout_ms: int = 5000) -> None:
        if self._worker is not None and self._worker.isRunning():
            self._worker.wait(timeout_ms)

    def shutdown_audio(self) -> None:
        self.audio_preview_bar.shutdown()

    # ------------------------------------------------------------------
    # UI Construction
    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(6)

        root.addWidget(self._build_top_bar())

        self.main_splitter = QSplitter(Qt.Orientation.Horizontal)
        self.main_splitter.setChildrenCollapsible(False)
        self.main_splitter.addWidget(self._build_results_panel())
        self.main_splitter.addWidget(self._build_wishlist_panel())
        self.main_splitter.setStretchFactor(0, 7)
        self.main_splitter.setStretchFactor(1, 3)
        self.main_splitter.setSizes([860, 380])
        root.addWidget(self.main_splitter, 1)

        self.audio_preview_bar = AudioPreviewBar(self)
        root.addWidget(self.audio_preview_bar)

        root.addWidget(self._build_status_bar())

    def _build_top_bar(self) -> QFrame:
        bar = QFrame()
        bar.setObjectName("TopSourceBar")
        outer = QVBoxLayout(bar)
        outer.setContentsMargins(10, 8, 10, 8)
        outer.setSpacing(6)

        row1 = QHBoxLayout()
        row1.setSpacing(8)
        row1.addWidget(QLabel("Mode:"))
        self.mode_combo = QComboBox()
        self.mode_combo.setMinimumWidth(185)
        self.mode_combo.addItem("Online New Tracks", "online")
        self.mode_combo.addItem("Similar in My Library", "similar_local")
        self.mode_combo.addItem("Hidden Gems (Unplayed)", "hidden_gems")
        self.mode_combo.addItem("Untracked Local Folder", "untracked_folder")
        self.mode_combo.currentIndexChanged.connect(self._on_mode_changed)
        row1.addWidget(self.mode_combo)

        row1.addWidget(QLabel("Query / Genre:"))
        self.query_edit = QLineEdit()
        self.query_edit.setPlaceholderText("Artist, track, genre, or Camelot key (e.g. Daft Punk, melodic techno, 8A)...")
        self.query_edit.setClearButtonEnabled(True)
        self.query_edit.returnPressed.connect(self.run_discovery)
        row1.addWidget(self.query_edit, 1)

        row1.addWidget(QLabel("Target BPM:"))
        self.target_bpm_spin = QDoubleSpinBox()
        self.target_bpm_spin.setRange(0.0, 200.0)
        self.target_bpm_spin.setDecimals(1)
        self.target_bpm_spin.setSingleStep(1.0)
        self.target_bpm_spin.setSpecialValueText("Any")
        self.target_bpm_spin.setValue(0.0)
        self.target_bpm_spin.setMinimumWidth(78)
        row1.addWidget(self.target_bpm_spin)

        self.exclude_owned_chk = QCheckBox("Exclude Owned")
        self.exclude_owned_chk.setChecked(True)
        self.exclude_owned_chk.setToolTip("Hide online results matching tracks already in your library")
        row1.addWidget(self.exclude_owned_chk)

        self.discover_btn = QPushButton("Discover")
        self.discover_btn.setProperty("variant", "primary")
        self.discover_btn.clicked.connect(self.run_discovery)
        row1.addWidget(self.discover_btn)
        outer.addLayout(row1)

        self.folder_row_widget = QWidget()
        folder_row = QHBoxLayout(self.folder_row_widget)
        folder_row.setContentsMargins(0, 0, 0, 0)
        folder_row.setSpacing(8)
        folder_row.addWidget(QLabel("Local Audio Folder:"))
        self.folder_edit = QLineEdit()
        self.folder_edit.setPlaceholderText("Pick a local music/downloads folder to find tracks not yet in your DJ library...")
        folder_row.addWidget(self.folder_edit, 1)
        self.folder_browse_btn = QPushButton("Browse...")
        self.folder_browse_btn.clicked.connect(self._on_browse_folder)
        folder_row.addWidget(self.folder_browse_btn)
        outer.addWidget(self.folder_row_widget)

        self.seed_strip = QWidget()
        seed_row = QHBoxLayout(self.seed_strip)
        seed_row.setContentsMargins(0, 0, 0, 0)
        seed_row.setSpacing(8)
        self.seed_badge = make_badge("Seed Track", "accent")
        seed_row.addWidget(self.seed_badge)
        self.seed_label = QLabel("")
        self.seed_label.setStyleSheet("font-weight: 600; color: #E2E8F0;")
        seed_row.addWidget(self.seed_label, 1)
        self.clear_seed_btn = QPushButton("Clear Seed")
        self.clear_seed_btn.setStyleSheet("padding: 3px 10px;")
        self.clear_seed_btn.clicked.connect(self.clear_seed)
        seed_row.addWidget(self.clear_seed_btn)
        self.seed_strip.setVisible(False)
        outer.addWidget(self.seed_strip)

        return bar

    def _build_results_panel(self) -> QFrame:
        panel = QFrame()
        panel.setObjectName("InspectorPanel")
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)

        hdr_row = QHBoxLayout()
        hdr = QLabel("Discovered Tracks")
        hdr.setObjectName("SectionHeader")
        hdr_row.addWidget(hdr)
        hdr_row.addStretch()
        self.results_count_badge = make_badge("0 tracks")
        hdr_row.addWidget(self.results_count_badge)
        layout.addLayout(hdr_row)

        self.results_table = QTableWidget(0, 8)
        self.results_table.setHorizontalHeaderLabels(
            ["Source", "Title", "Artist", "BPM", "Key", "Genre", "Match", "Reason"]
        )
        hdr = self.results_table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.Interactive)
        self.results_table.setColumnWidth(2, 130)
        for col in (3, 4, 5, 6):
            hdr.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(7, QHeaderView.ResizeMode.Stretch)
        self.results_table.verticalHeader().setVisible(False)
        self.results_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.results_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.results_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.results_table.setAlternatingRowColors(True)
        self.results_table.itemSelectionChanged.connect(self._update_action_buttons)
        self.results_table.cellDoubleClicked.connect(lambda _r, _c: self.preview_selected_result())
        layout.addWidget(self.results_table, 1)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(6)
        self.preview_btn = QPushButton("Preview Audio")
        self.preview_btn.setProperty("variant", "secondary")
        self.preview_btn.clicked.connect(self.preview_selected_result)
        self.add_to_set_btn = QPushButton("Add to Set Designer")
        self.add_to_set_btn.setProperty("variant", "primary")
        self.add_to_set_btn.setToolTip("Promote local/untracked track directly into the Set Designer setlist")
        self.add_to_set_btn.clicked.connect(self.add_selected_to_set)
        self.add_wishlist_btn = QPushButton("+ Save to Wishlist")
        self.add_wishlist_btn.clicked.connect(self.add_selected_to_wishlist)

        self.buy_links_btn = QPushButton("Buy / Dig Links")
        self.buy_menu = QMenu(self)
        self.buy_menu.setStyleSheet(
            f"QMenu {{ background-color: {COLORS['bg_card']}; border: 1px solid {COLORS['border']}; }}"
            f"QMenu::item {{ padding: 6px 16px; color: {COLORS['text_primary']}; }}"
            f"QMenu::item:selected {{ background-color: {COLORS['bg_hover']}; color: {COLORS['accent']}; }}"
        )
        for key, label in (
            ("direct", "Open Track Page (Deezer / Apple Music)"),
            ("beatport", "Search Beatport"),
            ("bandcamp", "Search Bandcamp"),
            ("traxsource", "Search Traxsource"),
            ("juno", "Search Juno Download"),
            ("youtube", "Search YouTube"),
        ):
            act = QAction(label, self)
            act.triggered.connect(lambda _checked=False, k=key: self._open_buy_link(k))
            self.buy_menu.addAction(act)
        self.buy_links_btn.setMenu(self.buy_menu)

        btn_row.addWidget(self.preview_btn)
        btn_row.addWidget(self.add_to_set_btn)
        btn_row.addWidget(self.add_wishlist_btn)
        btn_row.addWidget(self.buy_links_btn)
        btn_row.addStretch()
        layout.addLayout(btn_row)

        self._update_action_buttons()
        return panel

    def _build_wishlist_panel(self) -> QFrame:
        panel = QFrame()
        panel.setObjectName("InspectorPanel")
        panel.setMinimumWidth(290)
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)

        hdr_row = QHBoxLayout()
        hdr = QLabel("Crate Wishlist")
        hdr.setObjectName("SectionHeader")
        hdr_row.addWidget(hdr)
        hdr_row.addStretch()
        self.wishlist_count_badge = make_badge("0 items")
        hdr_row.addWidget(self.wishlist_count_badge)
        layout.addLayout(hdr_row)

        self.wishlist_table = QTableWidget(0, 4)
        self.wishlist_table.setHorizontalHeaderLabels(["Title", "Artist", "BPM", "Source"])
        w_hdr = self.wishlist_table.horizontalHeader()
        w_hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        w_hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Interactive)
        self.wishlist_table.setColumnWidth(1, 90)
        w_hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        w_hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        self.wishlist_table.verticalHeader().setVisible(False)
        self.wishlist_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.wishlist_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.wishlist_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.wishlist_table.setAlternatingRowColors(True)
        self.wishlist_table.cellDoubleClicked.connect(lambda _r, _c: self._preview_selected_wishlist())
        layout.addWidget(self.wishlist_table, 1)

        row_top = QHBoxLayout()
        row_top.setSpacing(6)
        self.remove_wishlist_btn = QPushButton("Remove")
        self.remove_wishlist_btn.clicked.connect(self._on_remove_wishlist_item)
        self.clear_wishlist_btn = QPushButton("Clear")
        self.clear_wishlist_btn.setProperty("variant", "danger")
        self.clear_wishlist_btn.clicked.connect(self._on_clear_wishlist)
        row_top.addWidget(self.remove_wishlist_btn)
        row_top.addWidget(self.clear_wishlist_btn)
        row_top.addStretch()
        layout.addLayout(row_top)

        row_io = QHBoxLayout()
        row_io.setSpacing(6)
        self.save_wishlist_btn = QPushButton("Save JSON...")
        self.save_wishlist_btn.clicked.connect(self._on_save_wishlist)
        self.load_wishlist_btn = QPushButton("Load JSON...")
        self.load_wishlist_btn.clicked.connect(self._on_load_wishlist)
        self.export_wishlist_btn = QPushButton("Export MD/CSV...")
        self.export_wishlist_btn.clicked.connect(self._on_export_wishlist)
        row_io.addWidget(self.save_wishlist_btn)
        row_io.addWidget(self.load_wishlist_btn)
        row_io.addWidget(self.export_wishlist_btn)
        layout.addLayout(row_io)

        return panel

    def _build_status_bar(self) -> QFrame:
        bar = QFrame()
        bar.setObjectName("FooterBar")
        layout = QHBoxLayout(bar)
        layout.setContentsMargins(10, 5, 10, 5)
        layout.setSpacing(8)

        self.status_badge = make_badge("Ready")
        layout.addWidget(self.status_badge)

        self.status_label = QLabel("Select a discovery mode and click Discover")
        self.status_label.setObjectName("MutedLabel")
        self.status_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        layout.addWidget(self.status_label, 1)

        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setFixedWidth(180)
        self.progress_bar.setFixedHeight(16)
        layout.addWidget(self.progress_bar)

        return bar

    # ------------------------------------------------------------------
    # Mode & Discovery Execution
    # ------------------------------------------------------------------
    def _current_mode(self) -> str:
        return str(self.mode_combo.currentData() or "online")

    def _on_mode_changed(self) -> None:
        mode = self._current_mode()
        self.folder_row_widget.setVisible(mode == "untracked_folder")
        self.exclude_owned_chk.setEnabled(mode == "online")
        self.target_bpm_spin.setEnabled(mode in ("online", "hidden_gems"))

    def _on_browse_folder(self) -> None:
        chosen = QFileDialog.getExistingDirectory(
            self, "Select Local Music Folder", self.folder_edit.text().strip() or str(Path.home())
        )
        if chosen:
            self.folder_edit.setText(chosen)

    def _update_seed_strip(self) -> None:
        if self._seed_track is None:
            self.seed_strip.setVisible(False)
            self.seed_label.setText("")
            return
        bpm_s = f"{self._seed_track.bpm:.1f} BPM" if self._seed_track.bpm else "BPM —"
        key_s = normalize_key(self._seed_track.musical_key, "camelot") if self._seed_track.musical_key else "Key —"
        artist_s = f"{self._seed_track.artist} — " if self._seed_track.artist else ""
        self.seed_label.setText(f"{artist_s}{self._seed_track.title} ({bpm_s} · {key_s or '—'})")
        self.seed_strip.setVisible(True)

    def _set_status(
        self,
        badge: str,
        tone: str,
        message: str,
        progress: Optional[int] = None,
        maximum: Optional[int] = None,
    ) -> None:
        self.status_badge.setText(badge)
        self.status_badge.setProperty("tone", tone)
        self.status_badge.style().unpolish(self.status_badge)
        self.status_badge.style().polish(self.status_badge)
        self.status_label.setText(message)
        self.status_label.setToolTip(message)
        if maximum is not None:
            self.progress_bar.setRange(0, max(0, maximum))
        if progress is not None:
            self.progress_bar.setValue(progress)
        self.status_message.emit(message)

    def run_discovery(self) -> Optional[DiscoveryWorker]:
        """Run discovery in the active mode (synchronously for library modes, async for online/folder)."""
        mode = self._current_mode()
        query = self.query_edit.text().strip()
        bpm_val = float(self.target_bpm_spin.value())
        target_bpm = bpm_val if bpm_val > 0 else None

        if mode == "similar_local":
            if self._library is None or not self._library.tracks:
                QMessageBox.information(self, "No Library Loaded", "Load a DJ library or Demo Library first.")
                return None
            seed = self._resolve_seed_track(query)
            if seed is None:
                QMessageBox.information(self, "Select Seed", "Pick a track or type a query matching a track first.")
                return None
            self._seed_track = copy.deepcopy(seed)
            self._update_seed_strip()
            results = discover_similar_in_library(seed, self._library, prefer_unplayed=True)
            self._populate_results(results)
            self._set_status(
                "Ready", "success", f"Found {len(results)} similar track(s) in library", 1, 1
            )
            return None

        if mode == "hidden_gems":
            if self._library is None or not self._library.tracks:
                QMessageBox.information(self, "No Library Loaded", "Load a DJ library or Demo Library first.")
                return None
            bpm_range = (max(40.0, target_bpm - 6.0), target_bpm + 6.0) if target_bpm else None
            cam_test = normalize_key(query, "camelot") if query else ""
            key_filter = cam_test if cam_test else None
            genre_filter = None if key_filter else (query or None)
            results = discover_hidden_gems(
                self._library,
                max_play_count=1,
                bpm_range=bpm_range,
                key_filter=key_filter,
                genre_filter=genre_filter,
            )
            if not results:
                results = discover_hidden_gems(
                    self._library,
                    max_play_count=5,
                    bpm_range=bpm_range,
                    key_filter=key_filter,
                    genre_filter=genre_filter,
                )
            self._populate_results(results)
            self._set_status(
                "Ready", "success", f"Surfaced {len(results)} hidden gem(s) in library", 1, 1
            )
            return None

        if mode == "untracked_folder":
            folder = self.folder_edit.text().strip()
            if not folder or not Path(folder).is_dir():
                QMessageBox.warning(self, "Folder Required", "Select a valid local audio folder to scan.")
                return None

        if self._worker is not None and self._worker.isRunning():
            return None

        self.discover_btn.setEnabled(False)
        self._set_status("Searching", "accent", "Discovering tracks...", 0, 0)
        worker = DiscoveryWorker(
            mode,
            library=self._library,
            seed_track=self._seed_track,
            query=query,
            genre="" if self._seed_track else query,
            target_bpm=target_bpm,
            exclude_owned=self.exclude_owned_chk.isChecked(),
            folder_path=self.folder_edit.text().strip(),
            http_get_json=self._http_get_json,
            parent=self,
        )
        worker.progress_message.connect(
            lambda msg: self._set_status("Searching", "accent", msg)
        )
        worker.finished_results.connect(self._on_worker_finished)
        worker.failed.connect(self._on_worker_failed)
        self._worker = worker
        worker.start()
        return worker

    def _resolve_seed_track(self, query: str) -> Optional[Track]:
        if self._seed_track is not None:
            return self._seed_track
        if self._library is None or not self._library.tracks:
            return None
        q = query.lower()
        if q:
            for tr in self._library.tracks.values():
                if q in f"{tr.artist} {tr.title} {tr.genre}".lower():
                    return tr
        return next(iter(self._library.tracks.values()))

    def _on_worker_finished(self, tracks: list, warnings: list) -> None:
        self.discover_btn.setEnabled(True)
        self._populate_results(tracks)
        if warnings:
            self._set_status(
                "Partial" if tracks else "Warning",
                "warning",
                f"Found {len(tracks)} track(s) ({warnings[0]})",
                1,
                1,
            )
        else:
            self._set_status(
                "Done",
                "success",
                f"Discovered {len(tracks)} track(s)",
                1,
                1,
            )

    def _on_worker_failed(self, err: str) -> None:
        self.discover_btn.setEnabled(True)
        self._set_status("Failed", "danger", f"Discovery failed: {err}", 0, 1)

    def _populate_results(self, tracks: list[DiscoveredTrack]) -> None:
        self._results = list(tracks)
        self.results_table.setRowCount(0)
        for item in self._results:
            row = self.results_table.rowCount()
            self.results_table.insertRow(row)

            src_label = _SOURCE_LABELS.get(item.source, item.source.value)
            src_item = QTableWidgetItem(src_label)
            src_item.setData(Qt.ItemDataRole.UserRole, item.id)
            self.results_table.setItem(row, 0, src_item)
            self.results_table.setItem(row, 1, QTableWidgetItem(item.title))
            self.results_table.setItem(row, 2, QTableWidgetItem(item.artist or "—"))
            self.results_table.setItem(
                row, 3, QTableWidgetItem(f"{item.bpm:.1f}" if item.bpm else "—")
            )
            self.results_table.setItem(row, 4, QTableWidgetItem(item.musical_key or "—"))
            self.results_table.setItem(row, 5, QTableWidgetItem(item.genre or "—"))

            match_item = QTableWidgetItem(f"{item.match_score:.0f}%")
            if item.match_score >= 80:
                match_item.setForeground(QColor(COLORS["success"]))
            elif item.match_score >= 60:
                match_item.setForeground(QColor(COLORS["accent"]))
            else:
                match_item.setForeground(QColor(COLORS["warning"]))
            self.results_table.setItem(row, 6, match_item)

            reason_item = QTableWidgetItem(item.reason)
            reason_item.setToolTip(item.reason)
            self.results_table.setItem(row, 7, reason_item)

        self.results_count_badge.setText(f"{len(self._results)} track{'s' if len(self._results) != 1 else ''}")
        if self._results:
            self.results_table.selectRow(0)
        self._update_action_buttons()

    def _selected_result(self) -> Optional[DiscoveredTrack]:
        rows = self.results_table.selectionModel().selectedRows()
        if not rows:
            return None
        r = rows[0].row()
        if 0 <= r < len(self._results):
            return self._results[r]
        return None

    def _update_action_buttons(self) -> None:
        item = self._selected_result()
        has_item = item is not None
        has_audio = bool(item and (item.file_path or item.preview_url))
        has_local_file = bool(item and item.file_path)
        self.preview_btn.setEnabled(has_audio)
        self.add_to_set_btn.setEnabled(has_local_file)
        self.add_wishlist_btn.setEnabled(has_item)
        self.buy_links_btn.setEnabled(has_item)

    # ------------------------------------------------------------------
    # Actions: Preview, Add to Set, Buy Links, Wishlist
    # ------------------------------------------------------------------
    def preview_selected_result(self) -> None:
        item = self._selected_result()
        if item is None:
            return
        src = item.file_path or item.preview_url
        if not src:
            self._set_status("Warning", "warning", "No local file or preview URL available for this track")
            return
        label = f"{item.artist} - {item.title}" if item.artist else item.title
        track_ctx = item.to_track() if item.file_path else None
        self.audio_preview_bar.set_track_context(track_ctx, None, None)
        self.audio_preview_bar.controller.play_track(src, title=label, start_ms=0)

    def add_selected_to_set(self) -> Optional[Track]:
        item = self._selected_result()
        if item is None or not item.file_path:
            return None
        tr = item.to_track()
        self.add_track_to_set_requested.emit(tr)
        self._set_status("Added", "success", f"Added '{tr.title}' to Set Designer")
        return tr

    def add_selected_to_wishlist(self) -> bool:
        item = self._selected_result()
        if item is None:
            return False
        added = self._wishlist.add_item(item)
        if added:
            self._refresh_wishlist_table()
            self._set_status("Saved", "success", f"Added '{item.title}' to Crate Wishlist")
        else:
            self._set_status("Info", "accent", f"'{item.title}' is already in Crate Wishlist")
        return added

    def _open_buy_link(self, provider_key: str) -> None:
        item = self._selected_result()
        if item is None:
            return
        links = item.buy_links()
        url = links.get(provider_key) or links.get("beatport")
        if url:
            QDesktopServices.openUrl(QUrl(url))

    def _refresh_wishlist_table(self) -> None:
        self.wishlist_table.setRowCount(0)
        for it in self._wishlist.items:
            row = self.wishlist_table.rowCount()
            self.wishlist_table.insertRow(row)
            t_item = QTableWidgetItem(it.title)
            t_item.setData(Qt.ItemDataRole.UserRole, it.id)
            self.wishlist_table.setItem(row, 0, t_item)
            self.wishlist_table.setItem(row, 1, QTableWidgetItem(it.artist or "—"))
            self.wishlist_table.setItem(row, 2, QTableWidgetItem(f"{it.bpm:.1f}" if it.bpm else "—"))
            self.wishlist_table.setItem(row, 3, QTableWidgetItem(_SOURCE_LABELS.get(it.source, it.source.value)))
        n = len(self._wishlist.items)
        self.wishlist_count_badge.setText(f"{n} item{'s' if n != 1 else ''}")

    def _preview_selected_wishlist(self) -> None:
        rows = self.wishlist_table.selectionModel().selectedRows()
        if not rows:
            return
        r = rows[0].row()
        if not (0 <= r < len(self._wishlist.items)):
            return
        it = self._wishlist.items[r]
        src = it.file_path or it.preview_url
        if src:
            label = f"{it.artist} - {it.title}" if it.artist else it.title
            self.audio_preview_bar.controller.play_track(src, title=label, start_ms=0)

    def _on_remove_wishlist_item(self) -> None:
        rows = self.wishlist_table.selectionModel().selectedRows()
        if not rows:
            return
        r = rows[0].row()
        if 0 <= r < len(self._wishlist.items):
            removed = self._wishlist.items[r]
            self._wishlist.remove_item(removed.id)
            self._refresh_wishlist_table()

    def _on_clear_wishlist(self) -> None:
        if self._wishlist.items:
            self._wishlist.clear()
            self._refresh_wishlist_table()

    def _on_save_wishlist(self) -> None:
        chosen, _ = QFileDialog.getSaveFileName(
            self, "Save Crate Wishlist", "discovery_crate.json", "JSON Files (*.json)"
        )
        if chosen:
            out = self._wishlist.save_json(chosen)
            self._set_status("Saved", "success", f"Saved Crate Wishlist to {out}")

    def _on_load_wishlist(self) -> None:
        chosen, _ = QFileDialog.getOpenFileName(
            self, "Load Crate Wishlist", "", "JSON Files (*.json);;All Files (*.*)"
        )
        if chosen:
            self._wishlist = CrateWishlist.load_json(chosen)
            self._refresh_wishlist_table()
            self._set_status("Loaded", "success", f"Loaded {len(self._wishlist.items)} item(s) from {chosen}")

    def _on_export_wishlist(self) -> None:
        if not self._wishlist.items:
            QMessageBox.information(self, "Empty Wishlist", "Add discovered tracks to Crate Wishlist first.")
            return
        chosen, flt = QFileDialog.getSaveFileName(
            self,
            "Export Crate Wishlist",
            "discovery_crate.md",
            "Markdown Files (*.md);;CSV Files (*.csv)",
        )
        if not chosen:
            return
        out = Path(chosen)
        out.parent.mkdir(parents=True, exist_ok=True)
        if out.suffix.lower() == ".csv" or "CSV" in flt:
            out.write_text(self._wishlist.export_csv(), encoding="utf-8")
        else:
            out.write_text(self._wishlist.export_markdown(), encoding="utf-8")
        self._set_status("Exported", "success", f"Exported Crate Wishlist to {out}")
