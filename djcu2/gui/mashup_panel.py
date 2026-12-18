"""Mixed In Key-style Mashup & Transition Finder GUI tab with dual-deck waveforms and live audition."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Optional, Union

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QAction, QColor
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
    QMenu,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QSlider,
    QSpinBox,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from djcu2.core.mashup_finder import (
    MashupCandidate,
    MashupHarmonyType,
    TrackRole,
    TransitionCandidate,
    TransitionTechnique,
    detect_track_role,
    export_mashups_csv,
    export_mashups_markdown,
    export_transitions_csv,
    export_transitions_markdown,
    find_mashups,
    find_transitions,
)
from djcu2.core.model import Library, Track
from djcu2.core.set_designer import (
    TransitionType,
    estimate_track_energy,
    list_library_playlists,
)
from djcu2.core.translate import normalize_key
from djcu2.core.waveform import extract_waveform_from_track_extra, get_cached_waveform
from djcu2.gui.audio_preview import SetAudioPreviewController
from djcu2.gui.theme import COLORS
from djcu2.gui.waveform_widget import WaveformWidget
from djcu2.gui.widgets import format_ms_short, make_badge
from djcu2.gui.worker import WaveformWorker

Candidate = Union[MashupCandidate, TransitionCandidate]

_TECHNIQUE_LABELS: dict[TransitionTechnique, str] = {
    TransitionTechnique.PERFECT_MATCH: "Perfect Match (Same Key)",
    TransitionTechnique.SMOOTH_FLOW: "Smooth Flow (±1 Camelot)",
    TransitionTechnique.MOOD_SWITCH: "Mood Switch (Relative Maj/Min)",
    TransitionTechnique.ENERGY_BOOST_2: "Energy Boost (+2 Whole Step)",
    TransitionTechnique.ENERGY_BOOST_7: "Energy Boost (+7 Semitone)",
    TransitionTechnique.DIAGONAL_PIVOT: "Diagonal Pivot (±1 + Mode)",
    TransitionTechnique.HALF_DOUBLE_BRIDGE: "Half / Double-Time Bridge",
    TransitionTechnique.CREATIVE_CUT: "Creative Cut / FX Transition",
}

_ROLE_LABELS: dict[TrackRole, str] = {
    TrackRole.ACAPELLA: "Acapella / Vocal",
    TrackRole.INSTRUMENTAL: "Instrumental / Dub",
    TrackRole.CLUB_MIX: "Club / Extended",
    TrackRole.STANDARD: "Standard Track",
}

_AUDITION_STATE_LABELS: dict[str, tuple[str, str]] = {
    "stopped": ("Stopped", ""),
    "playing": ("Playing", "accent"),
    "paused": ("Paused", "warning"),
    "transition": ("Transition", "dynamic"),
    "mashup": ("Mashup Live", "success"),
}


def _score_color(score: float) -> QColor:
    if score >= 85.0:
        return QColor(COLORS["success"])
    if score >= 75.0:
        return QColor(COLORS["accent"])
    if score >= 65.0:
        return QColor(COLORS["warning"])
    return QColor(COLORS["text_secondary"])


def _score_tone(score: float) -> str:
    if score >= 85.0:
        return "success"
    if score >= 75.0:
        return "accent"
    if score >= 65.0:
        return "warning"
    return "danger"


def _format_deck_cell(title: str, artist: str, key: str, bpm: Optional[float]) -> str:
    name = f"{title} — {artist}" if artist else title
    meta_parts: list[str] = []
    if key:
        meta_parts.append(key)
    if bpm and bpm > 0:
        meta_parts.append(f"{bpm:.1f}")
    if meta_parts:
        return f"{name}  [{' · '.join(meta_parts)}]"
    return name


def _format_signed_bpm_pct(
    bpm_delta: Optional[float],
    bpm_delta_pct: Optional[float],
    fallback: str = "—",
) -> str:
    if bpm_delta_pct is None:
        return fallback
    mag = abs(float(bpm_delta_pct))
    if mag < 0.05:
        return "0.0%"
    if bpm_delta is not None and bpm_delta < 0:
        return f"-{mag:.1f}%"
    if bpm_delta is not None and bpm_delta > 0:
        return f"+{mag:.1f}%"
    return f"{float(bpm_delta_pct):+.1f}%"


class MashupTransitionPanel(QWidget):
    """Dark-studio Mashup & Transition Finder with dual-deck RGB waveforms and live audition."""

    AUTO_SEARCH_MAX_TRACKS = 500

    send_pair_to_set_requested = Signal(object, object, object)
    status_message = Signal(str)

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._library: Optional[Library] = None
        self._results: list[Candidate] = []
        self._selected_track_a: Optional[Track] = None
        self._selected_track_b: Optional[Track] = None
        self._selected_candidate: Optional[Candidate] = None

        self._controller: Optional[SetAudioPreviewController] = None
        self._pending_volume: int = 80
        self._pending_balance: float = 0.5

        # Dual-deck async waveform workers + retired cleanup list
        self._waveform_worker_a: Optional[WaveformWorker] = None
        self._waveform_worker_b: Optional[WaveformWorker] = None
        self._retired_waveform_workers: list[WaveformWorker] = []
        self._waveform_req_key_a: str = ""
        self._waveform_req_key_b: str = ""

        self._build_ui()
        self._on_mode_changed(trigger_search=False)
        self._update_comparison_card(None)

    def _ensure_controller(self) -> SetAudioPreviewController:
        if self._controller is None:
            ctrl = SetAudioPreviewController(self)
            ctrl.set_volume(self._pending_volume)
            ctrl.set_mashup_balance(self._pending_balance)
            ctrl.playback_state_changed.connect(self._on_playback_state_changed)
            ctrl.position_changed.connect(self._on_playback_position_changed)
            ctrl.track_loaded.connect(self._on_audio_track_loaded)
            ctrl.error_occurred.connect(self._on_audio_error)
            self._controller = ctrl
        return self._controller

    @property
    def controller(self) -> SetAudioPreviewController:
        """Expose the underlying dual-deck QtMultimedia audio preview controller."""
        return self._ensure_controller()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    def set_library(self, library: Optional[Library]) -> None:
        """Bind a loaded Library, populate seed/playlist selectors, and refresh matches."""
        self._library = library
        self._populate_library_combos()
        if library is None or not library.tracks:
            self._populate_results([])
            self.status_message.emit("Mashup & Transitions ready — load a library to scan.")
            return
        if len(library.tracks) <= self.AUTO_SEARCH_MAX_TRACKS:
            self.run_search()
            return
        self._populate_results([])
        self.results_count_badge.setText("Ready")
        verb = "Find Mashups" if self._current_mode() == "mashup" else "Find Transitions"
        self.blueprint_label.setText(
            f"Library loaded ({len(library.tracks):,} tracks). Select a Seed Track, "
            f"narrow by Playlist, or click '{verb}' to scan."
        )
        self.status_message.emit(
            f"Mashup & Transitions ready ({len(library.tracks):,} tracks) — select a Seed or click '{verb}'."
        )

    def find_for_seed(self, track: Track, *, mode: str = "mashup") -> None:
        """Switch mode, select ``track`` as seed (clearing playlist filter), and run search."""
        m_idx = self.mode_combo.findData(mode)
        if m_idx >= 0:
            self.mode_combo.blockSignals(True)
            self.mode_combo.setCurrentIndex(m_idx)
            self.mode_combo.blockSignals(False)
            self._on_mode_changed(trigger_search=False)

        # Ensure track exists in seed_combo
        s_idx = self.seed_combo.findData(track.track_id)
        if s_idx < 0:
            label = self._format_seed_item(track)
            self.seed_combo.blockSignals(True)
            self.seed_combo.addItem(label, track.track_id)
            s_idx = self.seed_combo.count() - 1
            self.seed_combo.blockSignals(False)

        self.seed_combo.blockSignals(True)
        self.seed_combo.setCurrentIndex(s_idx)
        self.seed_combo.blockSignals(False)

        # Reset playlist filter to Entire Library so seed isn't hidden
        self.playlist_combo.blockSignals(True)
        self.playlist_combo.setCurrentIndex(0)
        self.playlist_combo.blockSignals(False)

        self.run_search()

    def run_search(self) -> None:
        """Execute Mashup Finder or Transition Finder using current filter bar settings."""
        if self._library is None or not self._library.tracks:
            self._populate_results([])
            self.status_message.emit("Load a DJ library or Demo Library to find mashups and transitions.")
            return

        mode = self._current_mode()
        seed_id = self.seed_combo.currentData() or None
        playlist_path = self.playlist_combo.currentData() or None
        min_score = float(self.min_score_spin.value())
        max_bpm_pct = float(self.max_bpm_spin.value())
        allow_hd = self.half_double_chk.isChecked()

        if mode == "mashup":
            max_transpose = int(self.transpose_combo.currentData() or 0)
            role_filter = str(self.role_combo.currentData() or "all")
            results: list[Candidate] = list(
                find_mashups(
                    self._library,
                    seed_track_id=seed_id,
                    playlist_path=playlist_path,
                    min_score=min_score,
                    max_bpm_pct=max_bpm_pct,
                    allow_half_double=allow_hd,
                    max_transpose_semitones=max_transpose,
                    role_filter=role_filter,
                    limit=80,
                )
            )
            self._populate_results(results)
            self.status_message.emit(
                f"Mashup Finder: found {len(results)} compatible pair(s)"
                + (f" for seed track" if seed_id else "")
                + "."
            )
        else:
            raw_tech = self.technique_combo.currentData()
            tech_filter: Optional[TransitionTechnique] = None
            if raw_tech:
                try:
                    tech_filter = (
                        raw_tech
                        if isinstance(raw_tech, TransitionTechnique)
                        else TransitionTechnique(str(raw_tech))
                    )
                except ValueError:
                    tech_filter = None
            energy_dir = str(self.energy_dir_combo.currentData() or "any")
            results = list(
                find_transitions(
                    self._library,
                    seed_track_id=seed_id,
                    playlist_path=playlist_path,
                    technique_filter=tech_filter,
                    min_score=min_score,
                    max_bpm_pct=max_bpm_pct,
                    allow_half_double=allow_hd,
                    energy_direction=energy_dir,
                    limit=80,
                )
            )
            self._populate_results(results)
            self.status_message.emit(
                f"Transition Finder: found {len(results)} harmonic transition(s)"
                + (f" from seed track" if seed_id else "")
                + "."
            )

    def get_results(self) -> list[Candidate]:
        """Return currently displayed MashupCandidate or TransitionCandidate list."""
        return list(self._results)

    def selected_candidate(self) -> Optional[Candidate]:
        """Return currently selected candidate row, or None."""
        return self._selected_candidate

    def export_report_to_file(self, path: str | Path) -> Path:
        """Export current Mashup or Transition results to Markdown, CSV, or JSON."""
        out = Path(path)
        out.parent.mkdir(parents=True, exist_ok=True)
        ext = out.suffix.lower()
        mode = self._current_mode()

        if ext == ".json":
            payload = {
                "mode": mode,
                "count": len(self._results),
                "results": [c.to_dict() for c in self._results],
            }
            out.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        elif ext == ".csv":
            if mode == "mashup":
                txt = export_mashups_csv(self._results)  # type: ignore[arg-type]
            else:
                txt = export_transitions_csv(self._results)  # type: ignore[arg-type]
            out.write_text(txt, encoding="utf-8")
        else:
            if mode == "mashup":
                txt = export_mashups_markdown(self._results)  # type: ignore[arg-type]
            else:
                txt = export_transitions_markdown(self._results)  # type: ignore[arg-type]
            out.write_text(txt, encoding="utf-8")

        self.status_message.emit(f"Exported {len(self._results)} {mode} result(s) to {out}")
        return out

    def shutdown_audio(self) -> None:
        """Stop dual-deck audio playback and cleanly interrupt/wait on all waveform workers."""
        if self._controller is not None:
            self._controller.shutdown()
        for worker in (self._waveform_worker_a, self._waveform_worker_b):
            if worker is not None and worker.isRunning():
                worker.requestInterruption()
                worker.wait(3000)
        self._waveform_worker_a = None
        self._waveform_worker_b = None
        for worker in list(self._retired_waveform_workers):
            if worker.isRunning():
                worker.requestInterruption()
                worker.wait(3000)
        self._retired_waveform_workers.clear()

    # ------------------------------------------------------------------
    # UI Construction
    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(6)

        root.addWidget(self._build_top_bar())

        self.main_splitter = QSplitter(Qt.Orientation.Vertical)
        self.main_splitter.setChildrenCollapsible(False)
        self.main_splitter.addWidget(self._build_results_panel())
        self.main_splitter.addWidget(self._build_studio_deck_panel())
        self.main_splitter.setStretchFactor(0, 5)
        self.main_splitter.setStretchFactor(1, 4)
        self.main_splitter.setSizes([325, 315])
        root.addWidget(self.main_splitter, 1)

    def _build_top_bar(self) -> QFrame:
        bar = QFrame()
        bar.setObjectName("TopSourceBar")
        outer = QVBoxLayout(bar)
        outer.setContentsMargins(10, 8, 10, 8)
        outer.setSpacing(6)

        # Row 1: Mode, Seed, Playlist, Actions
        row1 = QHBoxLayout()
        row1.setSpacing(8)

        row1.addWidget(QLabel("Mode:"))
        self.mode_combo = QComboBox()
        self.mode_combo.setMinimumWidth(215)
        self.mode_combo.addItem("Mashup Finder (Layer 2 Tracks)", "mashup")
        self.mode_combo.addItem("Transition Finder (Deck A -> Deck B)", "transition")
        self.mode_combo.currentIndexChanged.connect(lambda _idx: self._on_mode_changed(trigger_search=True))
        row1.addWidget(self.mode_combo)

        row1.addWidget(QLabel("Seed:"))
        self.seed_combo = QComboBox()
        self.seed_combo.setMinimumWidth(190)
        self.seed_combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.seed_combo.addItem("All Pairs (Scan Library)", None)
        self.seed_combo.currentIndexChanged.connect(lambda _idx: self.run_search())
        row1.addWidget(self.seed_combo, 2)

        row1.addWidget(QLabel("Playlist:"))
        self.playlist_combo = QComboBox()
        self.playlist_combo.setMinimumWidth(145)
        self.playlist_combo.addItem("Entire Library", None)
        self.playlist_combo.currentIndexChanged.connect(lambda _idx: self.run_search())
        row1.addWidget(self.playlist_combo, 1)

        self.find_btn = QPushButton("Find Mashups")
        self.find_btn.setProperty("variant", "primary")
        self.find_btn.clicked.connect(self.run_search)
        row1.addWidget(self.find_btn)

        self.export_btn = QPushButton("Export Report...")
        self.export_btn.setProperty("variant", "secondary")
        self.export_btn.clicked.connect(self._on_export_clicked)
        row1.addWidget(self.export_btn)

        outer.addLayout(row1)

        # Row 2: Shared Numeric Filters + Mode-Specific Filters + Count Badge
        row2 = QHBoxLayout()
        row2.setSpacing(8)

        row2.addWidget(QLabel("Min Score:"))
        self.min_score_spin = QSpinBox()
        self.min_score_spin.setRange(0, 100)
        self.min_score_spin.setValue(65)
        self.min_score_spin.setSuffix("%")
        self.min_score_spin.setFixedWidth(78)
        self.min_score_spin.valueChanged.connect(lambda _v: self.run_search())
        row2.addWidget(self.min_score_spin)

        row2.addWidget(QLabel("Max BPM Δ:"))
        self.max_bpm_spin = QDoubleSpinBox()
        self.max_bpm_spin.setRange(0.5, 25.0)
        self.max_bpm_spin.setDecimals(1)
        self.max_bpm_spin.setSingleStep(0.5)
        self.max_bpm_spin.setValue(8.0)
        self.max_bpm_spin.setSuffix("%")
        self.max_bpm_spin.setFixedWidth(86)
        self.max_bpm_spin.valueChanged.connect(lambda _v: self.run_search())
        row2.addWidget(self.max_bpm_spin)

        self.half_double_chk = QCheckBox("Half / Double-Time")
        self.half_double_chk.setChecked(True)
        self.half_double_chk.setToolTip("Allow 0.5x half-time and 2x double-time BPM locks")
        self.half_double_chk.toggled.connect(lambda _c: self.run_search())
        row2.addWidget(self.half_double_chk)

        # Mashup-only filter group
        self.mashup_filters_widget = QWidget()
        mf_layout = QHBoxLayout(self.mashup_filters_widget)
        mf_layout.setContentsMargins(6, 0, 0, 0)
        mf_layout.setSpacing(8)

        mf_layout.addWidget(QLabel("Key Shift:"))
        self.transpose_combo = QComboBox()
        self.transpose_combo.setMinimumWidth(140)
        self.transpose_combo.addItem("0 st (Exact / Relative)", 0)
        self.transpose_combo.addItem("±1 st (Pitch / Shift)", 1)
        self.transpose_combo.addItem("±2 st (Up to ±2 st)", 2)
        self.transpose_combo.setCurrentIndex(2)
        self.transpose_combo.currentIndexChanged.connect(lambda _idx: self.run_search())
        mf_layout.addWidget(self.transpose_combo)

        mf_layout.addWidget(QLabel("Role:"))
        self.role_combo = QComboBox()
        self.role_combo.setMinimumWidth(145)
        self.role_combo.addItem("All Pairs", "all")
        self.role_combo.addItem("Vocal + Instrumental", "vocal_inst")
        self.role_combo.addItem("Includes Acapella", "acapella")
        self.role_combo.addItem("Includes Instrumental", "instrumental")
        self.role_combo.currentIndexChanged.connect(lambda _idx: self.run_search())
        mf_layout.addWidget(self.role_combo)
        row2.addWidget(self.mashup_filters_widget)

        # Transition-only filter group
        self.transition_filters_widget = QWidget()
        tf_layout = QHBoxLayout(self.transition_filters_widget)
        tf_layout.setContentsMargins(6, 0, 0, 0)
        tf_layout.setSpacing(8)

        tf_layout.addWidget(QLabel("Technique:"))
        self.technique_combo = QComboBox()
        self.technique_combo.setMinimumWidth(180)
        self.technique_combo.addItem("All Techniques", None)
        for tech in TransitionTechnique:
            self.technique_combo.addItem(_TECHNIQUE_LABELS.get(tech, tech.value), tech)
        self.technique_combo.currentIndexChanged.connect(lambda _idx: self.run_search())
        tf_layout.addWidget(self.technique_combo)

        tf_layout.addWidget(QLabel("Energy:"))
        self.energy_dir_combo = QComboBox()
        self.energy_dir_combo.setMinimumWidth(130)
        self.energy_dir_combo.addItem("Any Energy", "any")
        self.energy_dir_combo.addItem("Build Energy (↑)", "build")
        self.energy_dir_combo.addItem("Cooldown (↓)", "cooldown")
        self.energy_dir_combo.addItem("Peak Hour (E7+)", "peak")
        self.energy_dir_combo.currentIndexChanged.connect(lambda _idx: self.run_search())
        tf_layout.addWidget(self.energy_dir_combo)
        row2.addWidget(self.transition_filters_widget)

        row2.addStretch()

        self.results_count_badge = make_badge("0 matches", "accent")
        row2.addWidget(self.results_count_badge)

        outer.addLayout(row2)
        return bar

    def _build_results_panel(self) -> QFrame:
        panel = QFrame()
        panel.setObjectName("InspectorPanel")
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)

        hdr_row = QHBoxLayout()
        hdr_row.setSpacing(8)
        self.results_header_label = QLabel("Mashup Candidates")
        self.results_header_label.setObjectName("SectionHeader")
        hdr_row.addWidget(self.results_header_label)

        self.results_hint_label = QLabel(
            "Select a pair to inspect Dual-Deck waveforms, Camelot harmony, and audition live"
        )
        self.results_hint_label.setObjectName("MutedLabel")
        hdr_row.addWidget(self.results_hint_label, 1)
        layout.addLayout(hdr_row)

        self.results_table = QTableWidget(0, 7)
        self.results_table.setHorizontalHeaderLabels(
            [
                "Score",
                "Harmony",
                "Deck A",
                "Deck B",
                "Pitch / Key Shift",
                "Phrase / Bars",
                "Mix / EQ Tip",
            ]
        )
        hdr = self.results_table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.Interactive)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.Interactive)
        hdr.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(5, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(6, QHeaderView.ResizeMode.Stretch)
        self.results_table.setColumnWidth(2, 240)
        self.results_table.setColumnWidth(3, 240)

        self.results_table.verticalHeader().setVisible(False)
        self.results_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.results_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.results_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.results_table.setAlternatingRowColors(True)
        self.results_table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.results_table.customContextMenuRequested.connect(self._on_results_context_menu)
        self.results_table.itemSelectionChanged.connect(self._on_result_selection_changed)
        self.results_table.cellDoubleClicked.connect(self._on_result_double_clicked)
        layout.addWidget(self.results_table, 1)

        return panel

    def _build_studio_deck_panel(self) -> QFrame:
        panel = QFrame()
        panel.setObjectName("InspectorPanel")
        panel.setStyleSheet(
            f"""
            QSlider::groove:horizontal {{
                background: {COLORS["bg_input"]};
                border: 1px solid {COLORS["border"]};
                height: 6px;
                border-radius: 3px;
            }}
            QSlider::sub-page:horizontal {{
                background: {COLORS["accent"]};
                border-radius: 3px;
            }}
            QSlider::handle:horizontal {{
                background: {COLORS["text_primary"]};
                border: 1px solid {COLORS["accent"]};
                width: 12px;
                height: 12px;
                margin: -4px 0;
                border-radius: 6px;
            }}
            """
        )
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(6)

        # Studio section header
        hdr_row = QHBoxLayout()
        hdr_row.setSpacing(8)
        hdr_lbl = QLabel("Dual-Deck Studio Comparison & Live Audition")
        hdr_lbl.setObjectName("SectionHeader")
        hdr_row.addWidget(hdr_lbl)

        self.pair_score_badge = make_badge("No Pair Selected")
        hdr_row.addWidget(self.pair_score_badge)

        self.natural_pitch_badge = make_badge("Natural Vinyl Pitch Lock", "dynamic")
        self.natural_pitch_badge.setVisible(False)
        hdr_row.addWidget(self.natural_pitch_badge)

        hdr_row.addStretch()

        self.waveform_mode_btn = QPushButton("RGB")
        self.waveform_mode_btn.setProperty("variant", "chip")
        self.waveform_mode_btn.setToolTip("Cycle dual-deck waveform color mode (RGB / Blue / Neon)")
        self.waveform_mode_btn.setFixedWidth(52)
        self.waveform_mode_btn.clicked.connect(self._cycle_waveform_color_mode)
        hdr_row.addWidget(self.waveform_mode_btn)
        layout.addLayout(hdr_row)

        # Side-by-side Deck A & Deck B cards
        decks_row = QHBoxLayout()
        decks_row.setSpacing(8)

        deck_a_card = self._build_deck_subcard("A")
        deck_b_card = self._build_deck_subcard("B")
        decks_row.addWidget(deck_a_card, 1)
        decks_row.addWidget(deck_b_card, 1)
        layout.addLayout(decks_row)

        # Mix Blueprint summary card
        blueprint_frame = QFrame()
        blueprint_frame.setObjectName("BlueprintCard")
        blueprint_frame.setStyleSheet(
            f"QFrame#BlueprintCard {{ background-color: #111622; border: 1px solid {COLORS['border']}; border-radius: 6px; }}"
        )
        bp_layout = QHBoxLayout(blueprint_frame)
        bp_layout.setContentsMargins(10, 7, 10, 7)
        bp_layout.setSpacing(10)

        bp_tag = make_badge("BLUEPRINT", "accent")
        bp_layout.addWidget(bp_tag, 0, Qt.AlignmentFlag.AlignVCenter)

        self.blueprint_label = QLabel(
            "Select a mashup or transition pair above to view its Camelot harmony, pitch/key shift, phrase alignment, and EQ guide."
        )
        self.blueprint_label.setWordWrap(True)
        self.blueprint_label.setStyleSheet(f"color: {COLORS['text_primary']}; font-size: 11px; border: none;")
        bp_layout.addWidget(self.blueprint_label, 1)
        layout.addWidget(blueprint_frame)

        # Audition Transport & Crossfader Bar
        transport_row = QHBoxLayout()
        transport_row.setSpacing(8)

        self.audition_status_badge = make_badge("Stopped")
        transport_row.addWidget(self.audition_status_badge)

        self.audition_mashup_btn = QPushButton("Audition Mashup (A + B)")
        self.audition_mashup_btn.setProperty("variant", "secondary")
        self.audition_mashup_btn.setToolTip("Play Deck A and Deck B simultaneously from their aligned phrase anchors")
        self.audition_mashup_btn.clicked.connect(self.audition_selected_mashup)
        transport_row.addWidget(self.audition_mashup_btn)

        self.audition_transition_btn = QPushButton("Preview Transition (A -> B)")
        self.audition_transition_btn.setProperty("variant", "secondary")
        self.audition_transition_btn.setToolTip("Crossfade Deck A mix-out into Deck B mix-in")
        self.audition_transition_btn.clicked.connect(self.audition_selected_transition)
        transport_row.addWidget(self.audition_transition_btn)

        self.pause_btn = QPushButton("Pause")
        self.pause_btn.setMinimumWidth(64)
        self.pause_btn.clicked.connect(self._on_pause_clicked)
        transport_row.addWidget(self.pause_btn)

        self.stop_btn = QPushButton("Stop")
        self.stop_btn.clicked.connect(self._on_stop_clicked)
        transport_row.addWidget(self.stop_btn)

        # Crossfader (Deck A <-> Deck B)
        cf_a = QLabel("A")
        cf_a.setStyleSheet(f"font-weight: 700; color: {COLORS['accent']};")
        transport_row.addWidget(cf_a)

        self.crossfader_slider = QSlider(Qt.Orientation.Horizontal)
        self.crossfader_slider.setRange(0, 100)
        self.crossfader_slider.setValue(50)
        self.crossfader_slider.setFixedWidth(108)
        self.crossfader_slider.setToolTip("Equal-power Mashup Crossfader (0 = Deck A solo, 50 = 50/50, 100 = Deck B solo)")
        self.crossfader_slider.valueChanged.connect(self._on_crossfader_changed)
        transport_row.addWidget(self.crossfader_slider)

        cf_b = QLabel("B")
        cf_b.setStyleSheet(f"font-weight: 700; color: {COLORS['dynamic_grid']};")
        transport_row.addWidget(cf_b)

        self.crossfader_value_label = QLabel("50/50")
        self.crossfader_value_label.setObjectName("MutedLabel")
        self.crossfader_value_label.setFixedWidth(36)
        transport_row.addWidget(self.crossfader_value_label)

        # Master Volume
        vol_lbl = QLabel("Vol")
        vol_lbl.setObjectName("MutedLabel")
        transport_row.addWidget(vol_lbl)

        self.volume_slider = QSlider(Qt.Orientation.Horizontal)
        self.volume_slider.setRange(0, 100)
        self.volume_slider.setValue(80)
        self.volume_slider.setFixedWidth(74)
        self.volume_slider.valueChanged.connect(self._on_volume_changed)
        transport_row.addWidget(self.volume_slider)

        transport_row.addStretch()

        self.send_to_set_btn = QPushButton("Send Pair to Set Designer")
        self.send_to_set_btn.setProperty("variant", "primary")
        self.send_to_set_btn.setToolTip("Append Deck A and Deck B with cue anchors & mix notes to Set Designer")
        self.send_to_set_btn.clicked.connect(self.send_selected_pair_to_set)
        transport_row.addWidget(self.send_to_set_btn)

        layout.addLayout(transport_row)
        return panel

    def _build_deck_subcard(self, deck: str) -> QFrame:
        is_a = deck.upper() == "A"
        accent_hex = COLORS["accent"] if is_a else COLORS["dynamic_grid"]
        tone = "accent" if is_a else "dynamic"

        card = QFrame()
        card.setObjectName(f"Deck{deck.upper()}Card")
        card.setStyleSheet(
            f"QFrame#Deck{deck.upper()}Card {{"
            f"  background-color: {COLORS['bg_card']};"
            f"  border: 1px solid {COLORS['border']};"
            f"  border-left: 3px solid {accent_hex};"
            f"  border-radius: 7px;"
            f"}}"
        )
        layout = QVBoxLayout(card)
        layout.setContentsMargins(8, 6, 8, 6)
        layout.setSpacing(5)

        hdr = QHBoxLayout()
        hdr.setSpacing(6)

        deck_badge = make_badge(f"DECK {deck.upper()}", tone)
        hdr.addWidget(deck_badge)

        title_lbl = QLabel(f"No Deck {deck.upper()} track selected")
        title_lbl.setStyleSheet(f"font-weight: 700; color: {COLORS['text_primary']};")
        title_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        hdr.addWidget(title_lbl, 1)

        key_pill = make_badge("—", tone)
        hdr.addWidget(key_pill)

        bpm_pill = make_badge("— BPM")
        hdr.addWidget(bpm_pill)

        role_pill = make_badge("—")
        hdr.addWidget(role_pill)

        layout.addLayout(hdr)

        wf = WaveformWidget(self)
        wf.setMinimumHeight(70)
        wf.setMaximumHeight(82)
        wf.seek_requested.connect(lambda ms, d=deck.lower(): self._on_deck_waveform_seek(d, ms))
        layout.addWidget(wf)

        if is_a:
            self.deck_a_title_label = title_lbl
            self.deck_a_key_pill = key_pill
            self.deck_a_bpm_pill = bpm_pill
            self.deck_a_role_pill = role_pill
            self.waveform_a = wf
        else:
            self.deck_b_title_label = title_lbl
            self.deck_b_key_pill = key_pill
            self.deck_b_bpm_pill = bpm_pill
            self.deck_b_role_pill = role_pill
            self.waveform_b = wf

        return card

    # ------------------------------------------------------------------
    # Filter Bar & Library Sync
    # ------------------------------------------------------------------
    def _current_mode(self) -> str:
        return str(self.mode_combo.currentData() or "mashup")

    def _format_seed_item(self, track: Track) -> str:
        key_s = normalize_key(track.musical_key, "camelot") if track.musical_key else "—"
        bpm_s = f"{track.bpm:.1f}" if track.bpm else "—"
        artist_part = f" — {track.artist}" if track.artist else ""
        return f"{track.title}{artist_part} ({key_s or '—'} · {bpm_s})"

    def _populate_library_combos(self) -> None:
        prev_seed = self.seed_combo.currentData()
        prev_pl = self.playlist_combo.currentData()

        self.seed_combo.setUpdatesEnabled(False)
        self.playlist_combo.setUpdatesEnabled(False)
        self.seed_combo.blockSignals(True)
        self.playlist_combo.blockSignals(True)
        try:
            self.seed_combo.clear()
            self.seed_combo.addItem("All Pairs (Scan Library)", None)

            self.playlist_combo.clear()
            self.playlist_combo.addItem("Entire Library", None)

            if self._library is not None:
                for tr in self._library.tracks.values():
                    self.seed_combo.addItem(self._format_seed_item(tr), tr.track_id)
                for pl_path, count in list_library_playlists(self._library):
                    self.playlist_combo.addItem(f"{pl_path} ({count})", pl_path)

            s_idx = self.seed_combo.findData(prev_seed)
            self.seed_combo.setCurrentIndex(s_idx if s_idx >= 0 else 0)
            p_idx = self.playlist_combo.findData(prev_pl)
            self.playlist_combo.setCurrentIndex(p_idx if p_idx >= 0 else 0)
        finally:
            self.seed_combo.blockSignals(False)
            self.playlist_combo.blockSignals(False)
            self.seed_combo.setUpdatesEnabled(True)
            self.playlist_combo.setUpdatesEnabled(True)

    def _on_mode_changed(self, *, trigger_search: bool = True) -> None:
        is_mashup = self._current_mode() == "mashup"
        self.mashup_filters_widget.setVisible(is_mashup)
        self.transition_filters_widget.setVisible(not is_mashup)
        self.find_btn.setText("Find Mashups" if is_mashup else "Find Transitions")
        self.results_header_label.setText(
            "Mashup Candidates (Layer Deck A + Deck B)" if is_mashup else "Transition Blueprints (Deck A -> Deck B)"
        )
        self.results_table.setHorizontalHeaderLabels(
            [
                "Score",
                "Harmony" if is_mashup else "Technique",
                "Deck A",
                "Deck B",
                "Pitch / Key Shift" if is_mashup else "BPM / Energy Δ",
                "Phrase / Bars",
                "Mix / EQ Tip",
            ]
        )
        if trigger_search and self._library is not None:
            has_scope = (
                self.seed_combo.currentData() is not None
                or self.playlist_combo.currentData() is not None
                or bool(self._results)
            )
            if len(self._library.tracks) <= self.AUTO_SEARCH_MAX_TRACKS or has_scope:
                self.run_search()
            else:
                self.results_count_badge.setText("Ready")
                verb = "Find Mashups" if is_mashup else "Find Transitions"
                self.blueprint_label.setText(
                    f"Library loaded ({len(self._library.tracks):,} tracks). Select a Seed Track, "
                    f"narrow by Playlist, or click '{verb}' to scan."
                )

    # ------------------------------------------------------------------
    # Results Table Population & Selection
    # ------------------------------------------------------------------
    def _populate_results(self, results: list[Candidate]) -> None:
        self._results = list(results)
        self.results_table.blockSignals(True)
        try:
            self.results_table.setRowCount(0)
            for cand in self._results:
                row = self.results_table.rowCount()
                self.results_table.insertRow(row)
                if isinstance(cand, MashupCandidate):
                    self._populate_mashup_row(row, cand)
                else:
                    self._populate_transition_row(row, cand)
        finally:
            self.results_table.blockSignals(False)

        n = len(self._results)
        noun = "match" if n == 1 else "matches"
        self.results_count_badge.setText(f"{n} {noun}")
        self.export_btn.setEnabled(n > 0)

        if n > 0:
            self.results_table.selectRow(0)
            self._update_comparison_card(self._results[0])
        else:
            self._update_comparison_card(None)

    def _populate_mashup_row(self, row: int, cand: MashupCandidate) -> None:
        score_item = QTableWidgetItem(f"{cand.overall_score:.0f}%")
        score_item.setForeground(_score_color(cand.overall_score))
        score_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        score_item.setData(Qt.ItemDataRole.UserRole, (cand.track_a_id, cand.track_b_id))
        self.results_table.setItem(row, 0, score_item)

        harm_text = cand.harmony_label
        if cand.natural_pitch_match and "Natural" not in harm_text:
            harm_text = f"{harm_text} ★"
        harm_item = QTableWidgetItem(harm_text)
        if cand.natural_pitch_match or cand.harmony_type == MashupHarmonyType.PERFECT_LOCK:
            harm_item.setForeground(QColor(COLORS["success"]))
        elif cand.harmony_type in (MashupHarmonyType.RELATIVE_PAIR, MashupHarmonyType.ADJACENT_BLEND):
            harm_item.setForeground(QColor(COLORS["accent"]))
        else:
            harm_item.setForeground(QColor(COLORS["dynamic_grid"]))
        if cand.badges:
            harm_item.setToolTip(" · ".join(cand.badges))
        self.results_table.setItem(row, 1, harm_item)

        deck_a_txt = _format_deck_cell(cand.track_a_title, cand.track_a_artist, cand.key_a, cand.bpm_a)
        deck_b_txt = _format_deck_cell(cand.track_b_title, cand.track_b_artist, cand.key_b, cand.bpm_b)
        item_a = QTableWidgetItem(deck_a_txt)
        item_a.setToolTip(deck_a_txt)
        item_b = QTableWidgetItem(deck_b_txt)
        item_b.setToolTip(deck_b_txt)
        self.results_table.setItem(row, 2, item_a)
        self.results_table.setItem(row, 3, item_b)

        pitch_str = f"{cand.bpm_shift_pct:+.1f}%" if cand.bpm_shift_pct is not None else "—"
        if cand.bpm_ratio_label and cand.bpm_ratio_label != "1x":
            pitch_str = f"{pitch_str} ({cand.bpm_ratio_label})"
        if cand.key_shift_semitones != 0:
            shift_tag = f"{cand.key_shift_semitones:+d} st"
            if cand.natural_pitch_match:
                shift_tag += " Natural"
            elif cand.transposed_key_b:
                shift_tag += f" -> {cand.transposed_key_b}"
            pitch_cell = f"{pitch_str} · {shift_tag}"
        else:
            pitch_cell = f"{pitch_str} · 0 st"
        pitch_item = QTableWidgetItem(pitch_cell)
        pitch_item.setToolTip(pitch_cell)
        self.results_table.setItem(row, 4, pitch_item)

        phrase_cell = f"{cand.phrase_bars} bars @ {format_ms_short(cand.start_a_ms)} / {format_ms_short(cand.start_b_ms)}"
        self.results_table.setItem(row, 5, QTableWidgetItem(phrase_cell))

        tip_item = QTableWidgetItem(cand.mix_tip)
        tip_item.setToolTip(cand.mix_tip)
        self.results_table.setItem(row, 6, tip_item)

    def _populate_transition_row(self, row: int, cand: TransitionCandidate) -> None:
        score_item = QTableWidgetItem(f"{cand.overall_score:.0f}%")
        score_item.setForeground(_score_color(cand.overall_score))
        score_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        score_item.setData(Qt.ItemDataRole.UserRole, (cand.from_track_id, cand.to_track_id))
        self.results_table.setItem(row, 0, score_item)

        tech_text = cand.technique_label
        if cand.camelot_move:
            tech_text = f"{tech_text} ({cand.camelot_move})"
        tech_item = QTableWidgetItem(tech_text)
        if cand.technique in (TransitionTechnique.PERFECT_MATCH, TransitionTechnique.SMOOTH_FLOW):
            tech_item.setForeground(QColor(COLORS["success"]))
        elif cand.technique in (TransitionTechnique.ENERGY_BOOST_2, TransitionTechnique.ENERGY_BOOST_7):
            tech_item.setForeground(QColor(COLORS["warning"]))
        elif cand.technique == TransitionTechnique.MOOD_SWITCH:
            tech_item.setForeground(QColor(COLORS["accent"]))
        else:
            tech_item.setForeground(QColor(COLORS["dynamic_grid"]))
        tech_item.setToolTip(tech_text)
        self.results_table.setItem(row, 1, tech_item)

        deck_a_txt = _format_deck_cell(cand.from_title, cand.from_artist, cand.key_a, cand.bpm_a)
        deck_b_txt = _format_deck_cell(cand.to_title, cand.to_artist, cand.key_b, cand.bpm_b)
        item_a = QTableWidgetItem(deck_a_txt)
        item_a.setToolTip(deck_a_txt)
        item_b = QTableWidgetItem(deck_b_txt)
        item_b.setToolTip(deck_b_txt)
        self.results_table.setItem(row, 2, item_a)
        self.results_table.setItem(row, 3, item_b)

        bpm_part = _format_signed_bpm_pct(
            cand.bpm_delta,
            cand.bpm_delta_pct,
            fallback=cand.bpm_relation or "—",
        )
        energy_part = f"E{cand.energy_a}->E{cand.energy_b} ({cand.energy_delta:+d})"
        delta_cell = f"{bpm_part} · {energy_part}"
        delta_item = QTableWidgetItem(delta_cell)
        delta_item.setToolTip(delta_cell)
        self.results_table.setItem(row, 4, delta_item)

        style_name = cand.transition_type.value.replace("_", " ").title()
        phrase_cell = f"{cand.recommended_bars} bars · {style_name}"
        self.results_table.setItem(row, 5, QTableWidgetItem(phrase_cell))

        tip_item = QTableWidgetItem(cand.mix_tip)
        tip_item.setToolTip(cand.mix_tip)
        self.results_table.setItem(row, 6, tip_item)

    def _on_result_selection_changed(self) -> None:
        rows = self.results_table.selectionModel().selectedRows()
        if not rows:
            self._update_comparison_card(None)
            return
        r = rows[0].row()
        if 0 <= r < len(self._results):
            self._update_comparison_card(self._results[r])
        else:
            self._update_comparison_card(None)

    def _on_result_double_clicked(self, _row: int, _col: int) -> None:
        if self._current_mode() == "mashup":
            self.audition_selected_mashup()
        else:
            self.audition_selected_transition()

    def _on_results_context_menu(self, pos: Any) -> None:
        item = self.results_table.itemAt(pos)
        if item is not None:
            self.results_table.selectRow(item.row())
        if self._selected_candidate is None or self._selected_track_a is None or self._selected_track_b is None:
            return

        menu = QMenu(self)
        menu.setStyleSheet(
            f"QMenu {{ background-color: {COLORS['bg_card']}; border: 1px solid {COLORS['border']}; }}"
            f"QMenu::item {{ padding: 6px 16px; color: {COLORS['text_primary']}; }}"
            f"QMenu::item:selected {{ background-color: {COLORS['bg_hover']}; color: {COLORS['accent']}; }}"
        )
        act_mashup = QAction("Audition Mashup (A + B)", self)
        act_mashup.triggered.connect(self.audition_selected_mashup)
        act_trans = QAction("Preview Transition (A -> B)", self)
        act_trans.triggered.connect(self.audition_selected_transition)
        act_send = QAction("Send Pair to Set Designer", self)
        act_send.triggered.connect(self.send_selected_pair_to_set)

        tr_a = self._selected_track_a
        tr_b = self._selected_track_b
        act_seed_a = QAction(f"Use Deck A as Seed ({tr_a.title})", self)
        act_seed_a.triggered.connect(lambda: self.find_for_seed(tr_a, mode=self._current_mode()))
        act_seed_b = QAction(f"Use Deck B as Seed ({tr_b.title})", self)
        act_seed_b.triggered.connect(lambda: self.find_for_seed(tr_b, mode=self._current_mode()))

        menu.addAction(act_mashup)
        menu.addAction(act_trans)
        menu.addAction(act_send)
        menu.addSeparator()
        menu.addAction(act_seed_a)
        menu.addAction(act_seed_b)
        menu.exec(self.results_table.viewport().mapToGlobal(pos))

    # ------------------------------------------------------------------
    # Dual-Deck Comparison Card & Async Waveforms
    # ------------------------------------------------------------------
    def _set_badge_state(self, badge: QLabel, text: str, tone: str = "") -> None:
        badge.setText(text)
        badge.setProperty("tone", tone)
        badge.style().unpolish(badge)
        badge.style().polish(badge)

    def _update_comparison_card(self, cand: Optional[Candidate]) -> None:
        self._selected_candidate = cand
        if cand is None or self._library is None:
            self._selected_track_a = None
            self._selected_track_b = None
            self._set_badge_state(self.pair_score_badge, "No Pair Selected", "")
            self.natural_pitch_badge.setVisible(False)

            self.deck_a_title_label.setText("No Deck A track selected")
            self.deck_a_title_label.setToolTip("")
            self._set_badge_state(self.deck_a_key_pill, "—", "accent")
            self.deck_a_bpm_pill.setText("— BPM")
            self.deck_a_role_pill.setText("—")

            self.deck_b_title_label.setText("No Deck B track selected")
            self.deck_b_title_label.setToolTip("")
            self._set_badge_state(self.deck_b_key_pill, "—", "dynamic")
            self.deck_b_bpm_pill.setText("— BPM")
            self.deck_b_role_pill.setText("—")

            self.waveform_a.set_track(None)
            self.waveform_b.set_track(None)
            self._retire_waveform_worker("a")
            self._retire_waveform_worker("b")

            self.blueprint_label.setText(
                "Select a mashup or transition pair above to view its Camelot harmony, pitch/key shift, phrase alignment, and EQ guide."
            )
            self.audition_mashup_btn.setEnabled(False)
            self.audition_transition_btn.setEnabled(False)
            self.send_to_set_btn.setEnabled(False)
            return

        if isinstance(cand, MashupCandidate):
            tr_a = self._library.tracks.get(cand.track_a_id)
            tr_b = self._library.tracks.get(cand.track_b_id)
        else:
            tr_a = self._library.tracks.get(cand.from_track_id)
            tr_b = self._library.tracks.get(cand.to_track_id)

        self._selected_track_a = tr_a
        self._selected_track_b = tr_b

        has_both = tr_a is not None and tr_b is not None
        self.audition_mashup_btn.setEnabled(has_both)
        self.audition_transition_btn.setEnabled(has_both)
        self.send_to_set_btn.setEnabled(has_both)

        # Populate deck headers & blueprint
        if isinstance(cand, MashupCandidate):
            self._set_badge_state(
                self.pair_score_badge,
                f"{cand.overall_score:.0f}% · {cand.harmony_label}",
                _score_tone(cand.overall_score),
            )
            self.natural_pitch_badge.setVisible(bool(cand.natural_pitch_match))

            a_disp = f"{cand.track_a_title} — {cand.track_a_artist}" if cand.track_a_artist else cand.track_a_title
            b_disp = f"{cand.track_b_title} — {cand.track_b_artist}" if cand.track_b_artist else cand.track_b_title
            self.deck_a_title_label.setText(a_disp)
            self.deck_a_title_label.setToolTip(a_disp)
            self.deck_b_title_label.setText(b_disp)
            self.deck_b_title_label.setToolTip(b_disp)

            self._set_badge_state(self.deck_a_key_pill, cand.key_a or "—", "accent")
            b_key_txt = (
                f"{cand.key_b} -> {cand.transposed_key_b}"
                if (cand.key_shift_semitones != 0 and cand.transposed_key_b)
                else (cand.key_b or "—")
            )
            self._set_badge_state(self.deck_b_key_pill, b_key_txt, "dynamic")

            self.deck_a_bpm_pill.setText(f"{cand.bpm_a:.1f} BPM" if cand.bpm_a else "— BPM")
            b_bpm_txt = f"{cand.bpm_b:.1f} BPM" if cand.bpm_b else "— BPM"
            if cand.bpm_ratio_label and cand.bpm_ratio_label != "1x":
                b_bpm_txt += f" ({cand.bpm_ratio_label})"
            self.deck_b_bpm_pill.setText(b_bpm_txt)

            self.deck_a_role_pill.setText(_ROLE_LABELS.get(cand.role_a, cand.role_a.value))
            self.deck_b_role_pill.setText(_ROLE_LABELS.get(cand.role_b, cand.role_b.value))

            pitch_str = f"{cand.bpm_shift_pct:+.1f}%" if cand.bpm_shift_pct is not None else "n/a"
            if cand.natural_pitch_match:
                key_line = (
                    f"Natural Vinyl Pitch Lock: pitching Deck B ({pitch_str}) without Key Lock naturally lands "
                    f"{cand.key_b} -> {cand.transposed_key_b} ({cand.key_shift_semitones:+d} st) to lock with {cand.key_a}."
                )
            elif cand.key_shift_semitones != 0:
                key_line = (
                    f"Key Shift Deck B {cand.key_shift_semitones:+d} st ({cand.key_b} -> {cand.transposed_key_b}) "
                    f"with Key Lock ON · Pitch {pitch_str}."
                )
            else:
                key_line = f"Direct Camelot match ({cand.key_a or '—'} + {cand.key_b or '—'}) · Pitch {pitch_str} (0 st shift)."

            anchor_line = (
                f"Phrase Lock: {cand.phrase_bars} bars | Start A @ {format_ms_short(cand.start_a_ms)} · "
                f"Start B @ {format_ms_short(cand.start_b_ms)}."
            )
            self.blueprint_label.setText(f"{key_line}  {anchor_line}  EQ / Stem Guide: {cand.mix_tip}")

            self.waveform_a.set_track(tr_a, mix_in_ms=cand.start_a_ms)
            self.waveform_b.set_track(tr_b, mix_in_ms=cand.start_b_ms)
        else:
            self._set_badge_state(
                self.pair_score_badge,
                f"{cand.overall_score:.0f}% · {cand.technique_label}",
                _score_tone(cand.overall_score),
            )
            self.natural_pitch_badge.setVisible(False)

            a_disp = f"{cand.from_title} — {cand.from_artist}" if cand.from_artist else cand.from_title
            b_disp = f"{cand.to_title} — {cand.to_artist}" if cand.to_artist else cand.to_title
            self.deck_a_title_label.setText(a_disp)
            self.deck_a_title_label.setToolTip(a_disp)
            self.deck_b_title_label.setText(b_disp)
            self.deck_b_title_label.setToolTip(b_disp)

            self._set_badge_state(self.deck_a_key_pill, cand.key_a or "—", "accent")
            self._set_badge_state(self.deck_b_key_pill, cand.key_b or "—", "dynamic")
            self.deck_a_bpm_pill.setText(f"{cand.bpm_a:.1f} BPM" if cand.bpm_a else "— BPM")
            self.deck_b_bpm_pill.setText(f"{cand.bpm_b:.1f} BPM" if cand.bpm_b else "— BPM")

            role_a_s = _ROLE_LABELS.get(detect_track_role(tr_a), "") if tr_a is not None else ""
            role_b_s = _ROLE_LABELS.get(detect_track_role(tr_b), "") if tr_b is not None else ""
            self.deck_a_role_pill.setText(f"E{cand.energy_a}" + (f" · {role_a_s.split(' ')[0]}" if role_a_s else ""))
            self.deck_b_role_pill.setText(f"E{cand.energy_b}" + (f" · {role_b_s.split(' ')[0]}" if role_b_s else ""))

            bpm_pct_s = _format_signed_bpm_pct(
                cand.bpm_delta,
                cand.bpm_delta_pct,
                fallback=cand.bpm_relation or "—",
            )
            style_s = cand.transition_type.value.replace("_", " ").title()
            self.blueprint_label.setText(
                f"{cand.technique_label} ({cand.camelot_move or 'Key n/a'}) · Tempo {bpm_pct_s} · "
                f"Energy E{cand.energy_a}->E{cand.energy_b} ({cand.energy_delta:+d}) | "
                f"Mix-Out A @ {format_ms_short(cand.mix_out_a_ms)} -> Mix-In B @ {format_ms_short(cand.mix_in_b_ms)} "
                f"({cand.recommended_bars} bars / {cand.overlap_sec:.0f}s {style_s}).  Tip: {cand.mix_tip}"
            )

            self.waveform_a.set_track(tr_a, mix_out_ms=cand.mix_out_a_ms)
            self.waveform_b.set_track(tr_b, mix_in_ms=cand.mix_in_b_ms)

        self._request_deck_waveform("a", tr_a)
        self._request_deck_waveform("b", tr_b)

    def _retire_waveform_worker(self, deck: str) -> None:
        worker = self._waveform_worker_a if deck == "a" else self._waveform_worker_b
        if deck == "a":
            self._waveform_worker_a = None
        else:
            self._waveform_worker_b = None
        if worker is None:
            return
        if worker.isRunning():
            worker.requestInterruption()
            self._retired_waveform_workers.append(worker)
            worker.finished.connect(lambda wk=worker: self._cleanup_retired_waveform_worker(wk))
        else:
            worker.deleteLater()

    def _cleanup_retired_waveform_worker(self, worker: WaveformWorker) -> None:
        if worker in self._retired_waveform_workers:
            self._retired_waveform_workers.remove(worker)
        worker.deleteLater()

    def _request_deck_waveform(self, deck: str, track: Optional[Track]) -> None:
        self._retire_waveform_worker(deck)
        wf_widget = self.waveform_a if deck == "a" else self.waveform_b
        if track is None:
            if deck == "a":
                self._waveform_req_key_a = ""
            else:
                self._waveform_req_key_b = ""
            return

        req_key = f"{deck}|{track.track_id}|{track.file_path}"
        if deck == "a":
            self._waveform_req_key_a = req_key
        else:
            self._waveform_req_key_b = req_key

        stored = extract_waveform_from_track_extra(track)
        if stored is not None:
            wf_widget.set_waveform(stored)
            return

        raw_path = (track.file_path or "").strip()
        if not raw_path or raw_path.lower().startswith(("http://", "https://")):
            return

        cached = get_cached_waveform(raw_path)
        if cached is not None:
            wf_widget.set_waveform(cached)
            return

        try:
            exists = Path(raw_path).is_file()
        except OSError:
            exists = False
        if not exists:
            return

        wf_widget.set_loading(True)
        worker = WaveformWorker(track, req_key, parent=self)
        worker.waveform_ready.connect(
            lambda key, wf, d=deck: self._on_deck_waveform_ready(d, key, wf)
        )
        worker.failed.connect(
            lambda key, err, d=deck: self._on_deck_waveform_failed(d, key, err)
        )
        if deck == "a":
            self._waveform_worker_a = worker
        else:
            self._waveform_worker_b = worker
        worker.start()

    def _on_deck_waveform_ready(self, deck: str, req_key: str, wf: object) -> None:
        expected = self._waveform_req_key_a if deck == "a" else self._waveform_req_key_b
        if req_key != expected:
            return
        widget = self.waveform_a if deck == "a" else self.waveform_b
        widget.set_waveform(wf)  # type: ignore[arg-type]

    def _on_deck_waveform_failed(self, deck: str, req_key: str, _err: str) -> None:
        expected = self._waveform_req_key_a if deck == "a" else self._waveform_req_key_b
        if req_key != expected:
            return
        widget = self.waveform_a if deck == "a" else self.waveform_b
        widget.set_loading(False)

    def _cycle_waveform_color_mode(self) -> None:
        nxt = self.waveform_a.cycle_color_mode()
        self.waveform_b.set_color_mode(nxt)
        self.waveform_mode_btn.setText(nxt.upper())

    def _on_deck_waveform_seek(self, deck: str, target_ms: int) -> None:
        track = self._selected_track_a if deck == "a" else self._selected_track_b
        if track is None or not track.file_path:
            return
        label = f"{track.artist} - {track.title}" if track.artist else track.title
        self._ensure_controller().play_track(
            track.file_path, title=f"Deck {deck.upper()}: {label}", start_ms=target_ms
        )

    # ------------------------------------------------------------------
    # Audition, Crossfader, Set Handoff & Export
    # ------------------------------------------------------------------
    def audition_selected_mashup(self) -> None:
        """Play Deck A and Deck B simultaneously via SetAudioPreviewController.preview_mashup."""
        cand = self._selected_candidate
        tr_a = self._selected_track_a
        tr_b = self._selected_track_b
        if cand is None or tr_a is None or tr_b is None:
            return
        start_a = float(cand.start_a_ms) if isinstance(cand, MashupCandidate) else float(cand.mix_out_a_ms or 0.0)
        start_b = float(cand.start_b_ms) if isinstance(cand, MashupCandidate) else float(cand.mix_in_b_ms or 0.0)
        balance = self.crossfader_slider.value() / 100.0
        self._ensure_controller().preview_mashup(
            tr_a.file_path,
            tr_b.file_path,
            start_a_ms=start_a,
            start_b_ms=start_b,
            balance=balance,
            label_a=tr_a.title or tr_a.track_id,
            label_b=tr_b.title or tr_b.track_id,
        )

    def audition_selected_transition(self) -> None:
        """Crossfade Deck A into Deck B via SetAudioPreviewController.preview_transition."""
        cand = self._selected_candidate
        tr_a = self._selected_track_a
        tr_b = self._selected_track_b
        if cand is None or tr_a is None or tr_b is None:
            return
        if isinstance(cand, TransitionCandidate):
            mix_out_a = cand.mix_out_a_ms
            mix_in_b = cand.mix_in_b_ms
            overlap_sec = cand.overlap_sec
        else:
            mix_out_a = cand.start_a_ms
            mix_in_b = cand.start_b_ms
            overlap_sec = 16.0
        self._ensure_controller().preview_transition(
            tr_a.file_path,
            tr_b.file_path,
            mix_out_ms=mix_out_a,
            mix_in_ms=mix_in_b,
            overlap_sec=overlap_sec,
            label_a=tr_a.title or tr_a.track_id,
            label_b=tr_b.title or tr_b.track_id,
        )

    def _on_pause_clicked(self) -> None:
        if self._controller is not None:
            self._controller.toggle_play_pause()

    def _on_stop_clicked(self) -> None:
        if self._controller is not None:
            self._controller.stop()

    def _on_volume_changed(self, value: int) -> None:
        self._pending_volume = int(value)
        if self._controller is not None:
            self._controller.set_volume(self._pending_volume)

    def _on_crossfader_changed(self, value: int) -> None:
        bal = max(0.0, min(1.0, value / 100.0))
        self._pending_balance = bal
        if self._controller is not None:
            self._controller.set_mashup_balance(bal)
        pct_b = int(value)
        pct_a = 100 - pct_b
        self.crossfader_value_label.setText(f"{pct_a}/{pct_b}")

    def _on_playback_state_changed(self, state: str) -> None:
        label, tone = _AUDITION_STATE_LABELS.get(state, ("Stopped", ""))
        self._set_badge_state(self.audition_status_badge, label, tone)
        if state == "paused":
            self.pause_btn.setText("Resume")
        else:
            self.pause_btn.setText("Pause")

    def _on_playback_position_changed(self, pos_ms: int, dur_ms: int) -> None:
        ctrl = self._controller
        if ctrl is None:
            return
        if ctrl.state in ("mashup", "transition"):
            self.waveform_a.set_position_ms(pos_ms, dur_ms if dur_ms > 0 else None)
            if ctrl.deck_b is not None:
                pos_b = int(max(0, ctrl.deck_b.position()))
                dur_b = int(max(0, ctrl.deck_b.duration()))
                self.waveform_b.set_position_ms(pos_b, dur_b if dur_b > 0 else None)
        else:
            if self._selected_track_b and ctrl.current_path == self._selected_track_b.file_path:
                self.waveform_b.set_position_ms(pos_ms, dur_ms if dur_ms > 0 else None)
            else:
                self.waveform_a.set_position_ms(pos_ms, dur_ms if dur_ms > 0 else None)

    def _on_audio_track_loaded(self, title: str) -> None:
        self.status_message.emit(f"Auditioning: {title}")

    def _on_audio_error(self, message: str) -> None:
        self._set_badge_state(self.audition_status_badge, "Offline", "warning")
        self.status_message.emit(f"Audio audition: {message}")

    def send_selected_pair_to_set(self) -> None:
        """Emit send_pair_to_set_requested with Deck A, Deck B, and mix blueprint metadata."""
        cand = self._selected_candidate
        tr_a = self._selected_track_a
        tr_b = self._selected_track_b
        if cand is None or tr_a is None or tr_b is None:
            return

        if isinstance(cand, MashupCandidate):
            meta: dict[str, Any] = {
                "mode": "mashup",
                "label": f"Mashup ({cand.harmony_label}, {cand.overall_score:.0f}%)",
                "start_a_ms": cand.start_a_ms,
                "start_b_ms": cand.start_b_ms,
                "mix_out_a_ms": cand.start_a_ms,
                "mix_in_b_ms": cand.start_b_ms,
                "overlap_sec": 32.0,
                "transition_type": TransitionType.EQ_SWAP,
                "key_shift_semitones": cand.key_shift_semitones,
                "natural_pitch_match": cand.natural_pitch_match,
                "mix_tip": cand.mix_tip,
            }
        else:
            meta = {
                "mode": "transition",
                "label": f"{cand.technique_label} ({cand.camelot_move}, {cand.overall_score:.0f}%)",
                "mix_out_a_ms": cand.mix_out_a_ms,
                "mix_in_b_ms": cand.mix_in_b_ms,
                "overlap_sec": cand.overlap_sec,
                "transition_type": cand.transition_type,
                "mix_tip": cand.mix_tip,
            }

        self.send_pair_to_set_requested.emit(tr_a, tr_b, meta)

    def _on_export_clicked(self) -> None:
        if not self._results:
            QMessageBox.information(
                self, "No Results to Export", "Run Mashup Finder or Transition Finder first."
            )
            return
        mode = self._current_mode()
        default_name = f"djcu2_{mode}s_report.md"
        chosen, flt = QFileDialog.getSaveFileName(
            self,
            "Export Mashup & Transition Report",
            default_name,
            "Markdown Report (*.md);;CSV Spreadsheet (*.csv);;JSON Data (*.json)",
        )
        if not chosen:
            return
        out = Path(chosen)
        if not out.suffix:
            if "CSV" in flt:
                out = out.with_suffix(".csv")
            elif "JSON" in flt:
                out = out.with_suffix(".json")
            else:
                out = out.with_suffix(".md")
        try:
            self.export_report_to_file(out)
        except Exception as exc:
            QMessageBox.critical(self, "Export Failed", str(exc))
