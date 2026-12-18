"""PySide6 GUI integration tests for the Mashup & Transition Finder tab in DJCU2-Win."""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
import struct
import time
import wave

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication

from djcu2.core.mashup_finder import (
    MashupCandidate,
    TransitionCandidate,
    TransitionTechnique,
)
from djcu2.core.model import (
    BeatGrid,
    BeatMarker,
    CuePoint,
    CueType,
    FormatId,
    Library,
    PlaylistNode,
    RGBColor,
    Track,
)
from djcu2.gui.main_window import MainWindow
from djcu2.gui.mashup_panel import MashupTransitionPanel
from djcu2.gui.theme import apply_theme


@pytest.fixture(scope="session")
def qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    if not app.styleSheet():
        apply_theme(app)
    return app


def _process_until(predicate, timeout_s: float = 8.0) -> None:
    app = QApplication.instance()
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if app is not None:
            app.processEvents()
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("Timed out waiting for async Mashup GUI condition")


def _write_tone_wav(path: Path, freq_hz: float = 220.0, duration_s: float = 1.2, sample_rate: int = 22050) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    n_frames = int(duration_s * sample_rate)
    frames = bytearray()
    for i in range(n_frames):
        # Mix bass + mid + hi harmonics so 3-band RGB waveform has energy in all bands
        t = i / float(sample_rate)
        sample = (
            0.45 * math.sin(2.0 * math.pi * 90.0 * t)
            + 0.35 * math.sin(2.0 * math.pi * freq_hz * t)
            + 0.20 * math.sin(2.0 * math.pi * 4200.0 * t)
        )
        val = int(max(-32000, min(32000, sample * 16000)))
        frames.extend(struct.pack("<h", val))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(frames))
    return path


def test_mashup_tab_exists_and_demo_library_search(
    qapp: QApplication, tmp_path: Path
) -> None:
    win = MainWindow(backup_dir=str(tmp_path / "backups"), auto_detect=False)
    try:
        assert win.mode_tabs.count() == 5
        assert "Mashup" in win.mode_tabs.tabText(4) and "Transitions" in win.mode_tabs.tabText(4)
        assert isinstance(win.mashup_panel, MashupTransitionPanel)

        win.load_demo_library()
        qapp.processEvents()

        panel = win.mashup_panel
        assert panel.seed_combo.count() == 1 + 12
        assert panel.playlist_combo.count() >= 5
        assert panel.results_table.rowCount() >= 1
        assert "match" in panel.results_count_badge.text()
        assert panel.mashup_filters_widget.isVisibleTo(panel) or not panel.mashup_filters_widget.isHidden()
        assert panel.transition_filters_widget.isHidden()
        assert panel.find_btn.text() == "Find Mashups"
        assert panel.send_to_set_btn.isEnabled()
        assert isinstance(panel.selected_candidate(), MashupCandidate)

        # Switch to Transition Finder mode
        t_idx = panel.mode_combo.findData("transition")
        assert t_idx >= 0
        panel.mode_combo.setCurrentIndex(t_idx)
        qapp.processEvents()

        assert panel.find_btn.text() == "Find Transitions"
        assert panel.mashup_filters_widget.isHidden()
        assert not panel.transition_filters_widget.isHidden()
        assert panel.results_table.rowCount() >= 1
        assert isinstance(panel.selected_candidate(), TransitionCandidate)

        # Verify signed BPM delta formatting on a slowdown transition (e.g. 124 -> 121 BPM = -2.4%)
        slowdown_row = next(
            (
                i
                for i, c in enumerate(panel.get_results())
                if isinstance(c, TransitionCandidate)
                and c.bpm_delta is not None
                and c.bpm_delta < 0
                and c.bpm_delta_pct is not None
                and c.bpm_delta_pct >= 0.1
            ),
            None,
        )
        assert slowdown_row is not None
        panel.results_table.selectRow(slowdown_row)
        qapp.processEvents()
        slow_cand = panel.get_results()[slowdown_row]
        assert isinstance(slow_cand, TransitionCandidate)
        expected_neg = f"-{abs(slow_cand.bpm_delta_pct):.1f}%"
        assert expected_neg in panel.results_table.item(slowdown_row, 4).text()
        assert expected_neg in panel.blueprint_label.text()

        # Apply energy direction filter ("build")
        build_idx = panel.energy_dir_combo.findData("build")
        panel.energy_dir_combo.setCurrentIndex(build_idx)
        qapp.processEvents()
        for cand in panel.get_results():
            assert isinstance(cand, TransitionCandidate)
            assert cand.energy_delta >= 0

        # Apply playlist filter ("Club Sets/House")
        panel.energy_dir_combo.setCurrentIndex(0)
        house_idx = panel.playlist_combo.findData("Club Sets/House")
        assert house_idx >= 1
        panel.playlist_combo.setCurrentIndex(house_idx)
        qapp.processEvents()
        for cand in panel.get_results():
            assert cand.from_track_id in {"101", "102", "103"}
            assert cand.to_track_id in {"101", "102", "103"}
    finally:
        win.close()
        win.deleteLater()
        qapp.processEvents()


def test_seed_handoff_and_send_pair_to_set_designer(
    qapp: QApplication, tmp_path: Path
) -> None:
    win = MainWindow(backup_dir=str(tmp_path / "backups"), auto_detect=False)
    try:
        lib = win.load_demo_library()
        qapp.processEvents()

        seed = lib.tracks["101"]  # Midnight Groove, 124 BPM, 8A
        win.find_mashups_for_track(seed, mode="mashup")
        qapp.processEvents()

        panel = win.mashup_panel
        assert win.mode_tabs.currentWidget() is panel
        assert panel.mode_combo.currentData() == "mashup"
        assert panel.seed_combo.currentData() == "101"
        assert panel.results_table.rowCount() >= 1
        for cand in panel.get_results():
            assert isinstance(cand, MashupCandidate)
            assert "101" in (cand.track_a_id, cand.track_b_id)

        # Send top pair to Set Designer
        top_cand = panel.selected_candidate()
        assert isinstance(top_cand, MashupCandidate)
        panel.send_to_set_btn.click()
        qapp.processEvents()

        assert win.mode_tabs.currentWidget() is win.set_designer_panel
        entries = win.set_designer_panel.get_dj_set().entries
        assert len(entries) == 2
        assert entries[0].track_id == top_cand.track_a_id
        assert entries[1].track_id == top_cand.track_b_id
        assert entries[0].notes  # Mashup mix tip carried into Set Designer notes

        # Chain a transition starting from entries[1] — bridge track should NOT duplicate
        bridge_track = lib.tracks[entries[1].track_id]
        win.find_mashups_for_track(bridge_track, mode="transition")
        qapp.processEvents()
        assert panel.mode_combo.currentData() == "transition"
        assert panel.seed_combo.currentData() == bridge_track.track_id
        if panel.results_table.rowCount() > 0:
            next_cand = panel.selected_candidate()
            assert isinstance(next_cand, TransitionCandidate)
            assert next_cand.from_track_id == bridge_track.track_id
            panel.send_to_set_btn.click()
            qapp.processEvents()
            chained_entries = win.set_designer_panel.get_dj_set().entries
            assert len(chained_entries) == 3
            assert chained_entries[1].track_id == bridge_track.track_id
            assert chained_entries[2].track_id == next_cand.to_track_id
    finally:
        win.close()
        win.deleteLater()
        qapp.processEvents()


def test_mashup_roles_natural_pitch_and_report_exports(
    qapp: QApplication, tmp_path: Path
) -> None:
    lib = Library(
        source_format=FormatId.REKORDBOX_XML,
        source_path=str(tmp_path / "studio.xml"),
        root_playlist=PlaylistNode(
            name="ROOT",
            is_folder=True,
            children=[PlaylistNode(name="Studio Crates", is_folder=False, track_ids=["inst", "vox", "vinyl_a", "vinyl_b"])],
        ),
    )
    lib.add_track(
        Track(
            track_id="inst",
            file_path=str(tmp_path / "inst.mp3"),
            title="Deep Pulse (Instrumental)",
            artist="Groove Lab",
            bpm=124.0,
            musical_key="8A",
            duration_ms=260_000.0,
            energy=7,
        )
    )
    lib.add_track(
        Track(
            track_id="vox",
            file_path=str(tmp_path / "vox.mp3"),
            title="Midnight Voice (Studio Acapella)",
            artist="Nova Vocal",
            bpm=124.0,
            musical_key="8A",
            duration_ms=210_000.0,
            energy=6,
        )
    )
    # Natural Vinyl Pitch Lock pair: 113.26 BPM in 1A pitched +5.95% (+1 semitone) -> 120 BPM in 8A!
    lib.add_track(
        Track(
            track_id="vinyl_a",
            file_path=str(tmp_path / "vinyl_a.mp3"),
            title="Analog Sun",
            artist="Deck One",
            bpm=120.0,
            musical_key="8A",
            duration_ms=250_000.0,
            energy=7,
        )
    )
    lib.add_track(
        Track(
            track_id="vinyl_b",
            file_path=str(tmp_path / "vinyl_b.mp3"),
            title="Tape Echo",
            artist="Deck Two",
            bpm=113.26,
            musical_key="1A",
            duration_ms=245_000.0,
            energy=7,
        )
    )

    win = MainWindow(backup_dir=str(tmp_path / "backups"), auto_detect=False)
    try:
        win.set_library(lib)
        qapp.processEvents()
        panel = win.mashup_panel

        # Role filter: Vocal + Instrumental isolates inst + vox
        vi_idx = panel.role_combo.findData("vocal_inst")
        panel.role_combo.setCurrentIndex(vi_idx)
        qapp.processEvents()
        assert panel.results_table.rowCount() == 1
        cand = panel.selected_candidate()
        assert isinstance(cand, MashupCandidate)
        assert {cand.track_a_id, cand.track_b_id} == {"inst", "vox"}

        # Reset role filter and locate Natural Pitch Lock match
        panel.role_combo.setCurrentIndex(0)
        qapp.processEvents()
        nat_row = next(
            (i for i, c in enumerate(panel.get_results()) if isinstance(c, MashupCandidate) and c.natural_pitch_match),
            None,
        )
        assert nat_row is not None
        panel.results_table.selectRow(nat_row)
        qapp.processEvents()
        assert not panel.natural_pitch_badge.isHidden()
        assert "Natural Vinyl Pitch Lock" in panel.blueprint_label.text()

        # Export Mashup reports (MD, CSV, JSON)
        md_out = panel.export_report_to_file(tmp_path / "mashups.md")
        csv_out = panel.export_report_to_file(tmp_path / "mashups.csv")
        json_out = panel.export_report_to_file(tmp_path / "mashups.json")
        assert "Mashup" in md_out.read_text(encoding="utf-8")
        assert "," in csv_out.read_text(encoding="utf-8")
        parsed_m = json.loads(json_out.read_text(encoding="utf-8"))
        assert parsed_m["mode"] == "mashup"
        assert parsed_m["count"] == len(panel.get_results())

        # Switch to Transition mode and export reports
        panel.mode_combo.setCurrentIndex(panel.mode_combo.findData("transition"))
        panel.min_score_spin.setValue(50)
        qapp.processEvents()
        assert panel.results_table.rowCount() >= 1
        t_md = panel.export_report_to_file(tmp_path / "transitions.md")
        t_csv = panel.export_report_to_file(tmp_path / "transitions.csv")
        t_json = panel.export_report_to_file(tmp_path / "transitions.json")
        assert "Transition" in t_md.read_text(encoding="utf-8")
        assert "," in t_csv.read_text(encoding="utf-8")
        parsed_t = json.loads(t_json.read_text(encoding="utf-8"))
        assert parsed_t["mode"] == "transition"
        assert parsed_t["count"] >= 1
    finally:
        win.close()
        win.deleteLater()
        qapp.processEvents()


def test_dual_deck_waveforms_live_mashup_audition_crossfader_and_shutdown(
    qapp: QApplication, tmp_path: Path
) -> None:
    wav_a = _write_tone_wav(tmp_path / "wav" / "deck_a_inst.wav", freq_hz=260.0, duration_s=1.2)
    wav_b = _write_tone_wav(tmp_path / "wav" / "deck_b_vox.wav", freq_hz=520.0, duration_s=1.2)

    lib = Library(
        source_format=FormatId.REKORDBOX_XML,
        source_path=str(tmp_path / "wav_lib.xml"),
        root_playlist=PlaylistNode(
            name="ROOT",
            is_folder=True,
            children=[PlaylistNode(name="Live Audition", is_folder=False, track_ids=["a", "b"])],
        ),
    )
    lib.add_track(
        Track(
            track_id="a",
            file_path=str(wav_a),
            title="Solar Beat (Instrumental)",
            artist="Deck A Artist",
            bpm=124.0,
            musical_key="8A",
            duration_ms=1200.0,
            energy=7,
            cues=[CuePoint(position_ms=100.0, cue_type=CueType.HOT_CUE, slot=0, name="Intro", color=RGBColor(16, 185, 129))],
            beatgrid=BeatGrid(markers=[BeatMarker(position_ms=0.0, bpm=124.0)]),
        )
    )
    lib.add_track(
        Track(
            track_id="b",
            file_path=str(wav_b),
            title="Starlight Hook (Acapella)",
            artist="Deck B Vocalist",
            bpm=124.0,
            musical_key="8A",
            duration_ms=1200.0,
            energy=7,
            cues=[CuePoint(position_ms=120.0, cue_type=CueType.HOT_CUE, slot=0, name="Vocal", color=RGBColor(0, 194, 255))],
            beatgrid=BeatGrid(markers=[BeatMarker(position_ms=0.0, bpm=124.0)]),
        )
    )

    win = MainWindow(backup_dir=str(tmp_path / "backups"), auto_detect=False)
    try:
        win.set_library(lib)
        panel = win.mashup_panel
        win.mode_tabs.setCurrentWidget(panel)
        qapp.processEvents()

        assert panel.results_table.rowCount() == 1

        # Wait for both Deck A & Deck B async waveforms to compute
        _process_until(
            lambda: panel.waveform_a.waveform is not None and panel.waveform_b.waveform is not None,
            timeout_s=8.0,
        )
        assert not panel.waveform_a.waveform.is_empty()
        assert not panel.waveform_b.waveform.is_empty()

        # Cycle dual-deck waveform color mode
        panel.waveform_mode_btn.click()
        qapp.processEvents()
        assert panel.waveform_a.color_mode == "blue"
        assert panel.waveform_b.color_mode == "blue"
        assert panel.waveform_mode_btn.text() == "BLUE"

        # Test crossfader & live Mashup Audition
        ctrl = panel.controller
        panel.crossfader_slider.setValue(30)
        qapp.processEvents()
        assert ctrl.mashup_balance == pytest.approx(0.30, abs=0.01)
        assert panel.crossfader_value_label.text() == "70/30"

        if ctrl.is_available:
            panel.audition_mashup_btn.click()
            _process_until(lambda: ctrl.state == "mashup", timeout_s=4.0)
            assert panel.audition_status_badge.text() == "Mashup Live"

            panel.crossfader_slider.setValue(75)
            qapp.processEvents()
            assert ctrl.mashup_balance == pytest.approx(0.75, abs=0.01)

            panel.pause_btn.click()
            _process_until(lambda: ctrl.state == "paused", timeout_s=4.0)
            assert panel.pause_btn.text() == "Resume"

            panel.pause_btn.click()
            _process_until(lambda: ctrl.state == "mashup", timeout_s=4.0)

            panel.audition_transition_btn.click()
            _process_until(lambda: ctrl.state == "transition", timeout_s=4.0)

            panel.stop_btn.click()
            _process_until(lambda: ctrl.state == "stopped", timeout_s=4.0)
        else:
            panel.audition_mashup_btn.click()
            panel.audition_transition_btn.click()
            panel.stop_btn.click()
    finally:
        win.close()
        qapp.processEvents()
        assert win.mashup_panel.controller.state == "stopped"
        assert win.mashup_panel._waveform_worker_a is None
        assert win.mashup_panel._waveform_worker_b is None
        assert not win.mashup_panel._retired_waveform_workers
        win.deleteLater()
        qapp.processEvents()


def test_large_library_skips_auto_scan_on_load_and_manual_search_works(
    qapp: QApplication, tmp_path: Path
) -> None:
    keys = [f"{n}{l}" for n in range(1, 13) for l in ("A", "B")]
    lib = Library(source_format=FormatId.DJCU_ARCHIVE, source_path="")
    for i in range(600):
        lib.add_track(
            Track(
                track_id=f"tr_{i:04d}",
                file_path=str(tmp_path / f"tr_{i:04d}.mp3"),
                title=f"Club Track {i}",
                artist="VA",
                bpm=122.0 + (i % 8),
                musical_key=keys[i % len(keys)],
            )
        )

    panel = MashupTransitionPanel()
    try:
        panel.set_library(lib)
        qapp.processEvents()

        # Does NOT auto-scan all pairs above AUTO_SEARCH_MAX_TRACKS
        assert panel.results_count_badge.text() == "Ready"
        assert panel.results_table.rowCount() == 0
        assert "600 tracks" in panel.blueprint_label.text()

        # Manual search runs cleanly and returns ranked matches
        panel.find_btn.click()
        qapp.processEvents()
        assert panel.results_table.rowCount() > 0
        assert "match" in panel.results_count_badge.text()
    finally:
        panel.shutdown_audio()
        panel.deleteLater()
        qapp.processEvents()
