"""PySide6 GUI tests for the DJ Set Designer tab in DJCU2-Win."""

from __future__ import annotations

import json
import os
from pathlib import Path
import time
import wave
import xml.etree.ElementTree as ET

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from djcu2.adapters import get_adapter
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
from djcu2.core.set_designer import EnergyCurvePreset, TransitionType, suggest_next_tracks
from djcu2.gui.main_window import MainWindow
from djcu2.gui.set_designer_panel import SetDesignerPanel
from djcu2.gui.theme import apply_theme


@pytest.fixture(scope="session")
def qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    if not app.styleSheet():
        apply_theme(app)
    return app


def _process_until(predicate, timeout_s: float = 5.0) -> None:
    app = QApplication.instance()
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if app is not None:
            app.processEvents()
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("Timed out waiting for GUI audio condition")


def _write_test_wav(path: Path, duration_s: float = 1.2, sample_rate: int = 22050) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    n_frames = int(duration_s * sample_rate)
    silence = b"\x00\x00" * n_frames
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(silence)
    return path


def test_set_designer_tab_exists_and_demo_library_populates_pool(
    qapp: QApplication, tmp_path: Path
) -> None:
    win = MainWindow(backup_dir=str(tmp_path / "backups"), auto_detect=False)
    try:
        assert win.mode_tabs.count() == 5
        assert win.mode_tabs.tabText(2) == "Set Designer"
        assert isinstance(win.set_designer_panel, SetDesignerPanel)

        win.load_demo_library()
        qapp.processEvents()

        panel = win.set_designer_panel
        assert panel.pool_table.rowCount() == 12
        assert "12 / 12" in panel.pool_count_badge.text()

        # Pool search filters cleanly
        panel.pool_search_edit.setText("Solaris")
        qapp.processEvents()
        assert panel.pool_table.rowCount() == 1
        panel.pool_search_edit.clear()
        qapp.processEvents()
        assert panel.pool_table.rowCount() == 12
    finally:
        win.close()
        win.deleteLater()
        qapp.processEvents()


def test_auto_design_set_and_manual_manipulation_updates_timeline_and_metrics(
    qapp: QApplication, tmp_path: Path
) -> None:
    win = MainWindow(backup_dir=str(tmp_path / "backups"), auto_detect=False)
    try:
        win.load_demo_library()
        panel = win.set_designer_panel
        win.mode_tabs.setCurrentWidget(panel)

        panel.set_name_edit.setText("Friday Night Peak")
        idx = panel.energy_preset_combo.findData(EnergyCurvePreset.GRADUAL_BUILD.value)
        assert idx >= 0
        panel.energy_preset_combo.setCurrentIndex(idx)

        panel.auto_design_btn.click()
        qapp.processEvents()

        assert panel.set_table.rowCount() == 12
        assert "12 tracks" in panel.metrics_tracks_badge.text()
        assert "Flow " in panel.metrics_flow_badge.text()
        assert "Avg " in panel.metrics_bpm_badge.text()
        assert len(panel.timeline_widget._tracks) == 12
        assert panel._analysis is not None
        assert len(panel._analysis.transitions) == 11

        # Timeline <-> Set table selection sync
        panel.timeline_widget.track_selected.emit(2)
        qapp.processEvents()
        assert panel.set_table.currentRow() == 2

        # Move Up swaps row 2 to row 1
        tid_row2 = panel.get_dj_set().entries[2].track_id
        panel.move_up_btn.click()
        qapp.processEvents()
        assert panel.set_table.currentRow() == 1
        assert panel.get_dj_set().entries[1].track_id == tid_row2

        # Move Down restores row 1 to row 2
        panel.move_down_btn.click()
        qapp.processEvents()
        assert panel.set_table.currentRow() == 2
        assert panel.get_dj_set().entries[2].track_id == tid_row2

        # Remove reduces count to 11 and updates timeline
        panel.remove_btn.click()
        qapp.processEvents()
        assert panel.set_table.rowCount() == 11
        assert "11 tracks" in panel.metrics_tracks_badge.text()
        assert len(panel.timeline_widget._tracks) == 11

        # Clear empties set, then add manually via double-click and button
        panel.clear_btn.click()
        qapp.processEvents()
        assert panel.set_table.rowCount() == 0
        assert "0 tracks" in panel.metrics_tracks_badge.text()

        panel.pool_table.selectRow(0)
        panel.add_to_set_btn.click()
        panel._on_pool_double_clicked(1, 0)
        qapp.processEvents()
        assert panel.set_table.rowCount() == 2
        assert len(panel.timeline_widget._tracks) == 2

        # Smart reorder works on current subset
        panel.smart_reorder_btn.click()
        qapp.processEvents()
        assert panel.set_table.rowCount() == 2
    finally:
        win.close()
        win.deleteLater()
        qapp.processEvents()


def test_compatible_next_tracks_sorting_and_cue_inspector_notes(
    qapp: QApplication, tmp_path: Path
) -> None:
    win = MainWindow(backup_dir=str(tmp_path / "backups"), auto_detect=False)
    try:
        lib = win.load_demo_library()
        panel = win.set_designer_panel

        # Add track 101 ("Midnight Groove", 124 BPM, 8A)
        row_101 = next(
            r for r, t in enumerate(panel._pool_tracks) if t.track_id == "101"
        )
        panel.add_pool_row_to_set(row_101)
        panel.set_table.selectRow(0)
        qapp.processEvents()

        # Enable Compatible Next Tracks sorting
        panel.compatible_next_chk.setChecked(True)
        qapp.processEvents()

        expected_first = suggest_next_tracks(
            lib.tracks["101"], list(lib.tracks.values()), exclude_ids=set(), limit=12
        )[0][0].track_id
        assert panel._pool_tracks[0].track_id == expected_first
        assert panel.pool_table.item(0, 4).text().endswith("%")
        assert panel.pool_table.item(panel.pool_table.rowCount() - 1, 4).text() == "Ref"

        # Add a second track so transition controls and preview transition are enabled
        panel.add_pool_row_to_set(0)
        panel.set_table.selectRow(0)
        qapp.processEvents()

        # Click cue row 1 and assign Mix-In, then cue row 4 and assign Mix-Out
        assert panel.cue_table.rowCount() >= 5
        panel.cue_table.selectRow(1)
        panel.set_cue_mix_in_btn.click()
        panel.cue_table.selectRow(4)
        panel.set_cue_mix_out_btn.click()
        qapp.processEvents()

        # Edit overlap, transition style, and DJ notes
        panel.overlap_spin.setValue(24.0)
        eq_idx = panel.transition_type_combo.findData(TransitionType.EQ_SWAP.value)
        panel.transition_type_combo.setCurrentIndex(eq_idx)
        panel.notes_edit.setPlainText("Cut lows at phrase 2")
        qapp.processEvents()

        entry0 = panel.get_dj_set().entries[0]
        assert entry0.mix_in_ms == pytest.approx(panel.mix_in_spin.value() * 1000.0, abs=10.0)
        assert entry0.mix_out_ms == pytest.approx(panel.mix_out_spin.value() * 1000.0, abs=10.0)
        assert entry0.overlap_sec == 24.0
        assert entry0.transition_type == TransitionType.EQ_SWAP
        assert entry0.notes == "Cut lows at phrase 2"
        assert "Cut lows at phrase 2" in panel.set_table.item(0, 9).text()
    finally:
        win.close()
        win.deleteLater()
        qapp.processEvents()


def test_save_load_exports_and_send_to_dual_usb(
    qapp: QApplication, tmp_path: Path
) -> None:
    win = MainWindow(backup_dir=str(tmp_path / "backups"), auto_detect=False)
    try:
        win.load_demo_library()
        panel = win.set_designer_panel
        panel.set_name_edit.setText("Warehouse Set")
        panel.target_duration_spin.setValue(20)
        panel.auto_design_btn.click()
        qapp.processEvents()

        panel.set_table.selectRow(0)
        panel.notes_edit.setPlainText("Open with filter sweep")
        qapp.processEvents()

        # 1) Save & Load .djset.json
        set_file = tmp_path / "warehouse.djset.json"
        panel.save_set_to_file(set_file)
        assert set_file.is_file()
        parsed_json = json.loads(set_file.read_text(encoding="utf-8"))
        assert parsed_json["name"] == "Warehouse Set"

        expected_entries = len(panel.get_dj_set().entries)
        assert 1 <= expected_entries < 12
        panel.clear_btn.click()
        assert panel.set_table.rowCount() == 0

        panel.load_set_from_file(set_file)
        qapp.processEvents()
        assert panel.set_table.rowCount() == expected_entries
        assert panel.set_name_edit.text() == "Warehouse Set"
        assert panel.get_dj_set().entries[0].notes == "Open with filter sweep"

        # 2) Export M3U8, HTML Set Sheet, Markdown Set Sheet
        m3u8_path = panel.export_m3u8_to_file(tmp_path / "warehouse.m3u8")
        html_path = panel.export_sheet_html_to_file(tmp_path / "warehouse.html")
        md_path = panel.export_sheet_markdown_to_file(tmp_path / "warehouse.md")

        assert m3u8_path.read_text(encoding="utf-8").startswith("#EXTM3U")
        html_txt = html_path.read_text(encoding="utf-8")
        assert "Warehouse Set" in html_txt and "<svg" in html_txt
        md_txt = md_path.read_text(encoding="utf-8")
        assert "# Warehouse Set" in md_txt and "Open with filter sweep" in md_txt

        # 3) Export to Rekordbox XML via ConversionEngine
        rb_out = tmp_path / "warehouse_rb.xml"
        report = panel.export_to_dj_format(FormatId.REKORDBOX_XML, str(rb_out))
        assert len(report.results) == 1
        assert report.results[0].success is True
        assert rb_out.is_file()
        tree = ET.parse(rb_out)
        assert tree.getroot().tag == "DJ_PLAYLISTS"
        read_back = get_adapter(FormatId.REKORDBOX_XML).read(str(rb_out))
        assert len(read_back.tracks) == expected_entries

        # 4) Send to Dual USB Tab handoff
        emitted_lib = panel.send_to_dual_usb()
        qapp.processEvents()
        assert emitted_lib is not None
        assert win.mode_tabs.currentWidget() is win.dual_usb_panel
        eff = win.dual_usb_panel._effective_source_library()
        assert eff is not None
        assert len(eff.tracks) == expected_entries
    finally:
        win.close()
        win.deleteLater()
        qapp.processEvents()


def test_audio_preview_start_transition_and_shutdown_on_real_wav(
    qapp: QApplication, tmp_path: Path
) -> None:
    wav_a = _write_test_wav(tmp_path / "audio" / "track_a.wav", duration_s=1.2)
    wav_b = _write_test_wav(tmp_path / "audio" / "track_b.wav", duration_s=1.2)

    lib = Library(
        source_format=FormatId.REKORDBOX_XML,
        source_path=str(tmp_path / "src.xml"),
        root_playlist=PlaylistNode(
            name="ROOT",
            is_folder=True,
            children=[PlaylistNode(name="Test", is_folder=False, track_ids=["a", "b"])],
        ),
    )
    lib.add_track(
        Track(
            track_id="a",
            file_path=str(wav_a),
            title="Track A",
            artist="DJ One",
            bpm=124.0,
            musical_key="8A",
            duration_ms=1200.0,
            energy=6,
            cues=[CuePoint(position_ms=200.0, cue_type=CueType.HOT_CUE, slot=0, name="Intro", color=RGBColor(16, 185, 129))],
            beatgrid=BeatGrid(markers=[BeatMarker(position_ms=0.0, bpm=124.0)]),
        )
    )
    lib.add_track(
        Track(
            track_id="b",
            file_path=str(wav_b),
            title="Track B",
            artist="DJ Two",
            bpm=125.0,
            musical_key="9A",
            duration_ms=1200.0,
            energy=7,
            cues=[CuePoint(position_ms=100.0, cue_type=CueType.HOT_CUE, slot=0, name="Drop", color=RGBColor(0, 194, 255))],
            beatgrid=BeatGrid(markers=[BeatMarker(position_ms=0.0, bpm=125.0)]),
        )
    )

    win = MainWindow(backup_dir=str(tmp_path / "backups"), auto_detect=False)
    try:
        win.set_library(lib)
        panel = win.set_designer_panel
        panel.auto_design_btn.click()
        panel.set_table.selectRow(0)
        panel.overlap_spin.setValue(0.6)
        qapp.processEvents()

        ctrl = panel.audio_preview_bar.controller
        if ctrl.is_available:
            panel.preview_selected_track()
            _process_until(lambda: ctrl.state == "playing")
            assert panel.audio_preview_bar.status_badge.text() == "Playing"

            panel.preview_selected_transition()
            _process_until(lambda: ctrl.state == "transition")
            assert panel.audio_preview_bar.status_badge.text() == "Transition"

            _process_until(lambda: not ctrl._is_transitioning, timeout_s=4.0)
        else:
            # Defensive fallback still handles calls without crashing
            panel.preview_selected_track()
            panel.preview_selected_transition()
    finally:
        win.close()
        qapp.processEvents()
        assert win.set_designer_panel.audio_preview_bar.controller.state == "stopped"
        win.deleteLater()
        qapp.processEvents()


def test_design_set_around_existing_playlist_in_gui_and_mainwindow_handoff(
    qapp: QApplication, tmp_path: Path
) -> None:
    from djcu2.core.demo import create_demo_library
    from djcu2.core.set_designer import list_library_playlists, resolve_playlist

    demo = create_demo_library()
    playlists = list_library_playlists(demo)
    assert playlists
    chosen_path, chosen_count = playlists[0]
    _, chosen_node = resolve_playlist(demo, chosen_path)

    win = MainWindow(backup_dir=str(tmp_path / "backups"), auto_detect=False)
    try:
        win.load_demo_library()
        qapp.processEvents()
        panel = win.set_designer_panel

        # Playlist combo lists "All Library Tracks" + every demo playlist
        assert panel.pool_playlist_combo.count() == 1 + len(playlists)
        assert not panel.load_playlist_btn.isEnabled()
        assert not panel.design_around_playlist_btn.isEnabled()

        # Selecting a playlist filters Pool table to that playlist's tracks
        idx = panel.pool_playlist_combo.findData(chosen_path)
        assert idx >= 1
        panel.pool_playlist_combo.setCurrentIndex(idx)
        qapp.processEvents()
        assert panel.load_playlist_btn.isEnabled()
        assert panel.design_around_playlist_btn.isEnabled()
        assert panel.pool_table.rowCount() == chosen_count
        assert "(PL)" in panel.pool_count_badge.text()

        # Load As-Is preserves exact playlist order
        panel.load_playlist_btn.click()
        qapp.processEvents()
        loaded_ids = [e.track_id for e in panel.get_dj_set().entries]
        assert loaded_ids == chosen_node.track_ids
        assert "★" in panel.set_table.item(0, 0).text()

        # Design Around retains every anchor track and can expand when Target duration is higher
        panel.target_duration_spin.setValue(45)
        panel.design_around_playlist_btn.click()
        qapp.processEvents()
        designed_ids = [e.track_id for e in panel.get_dj_set().entries]
        for tid in chosen_node.track_ids:
            assert tid in designed_ids
        assert len(designed_ids) >= len(chosen_node.track_ids)

        # Compatible Next Tracks expands pool search to full library for discovery
        panel.compatible_next_chk.setChecked(True)
        qapp.processEvents()
        assert panel.pool_table.rowCount() == len(demo.tracks)

        # MainWindow handoff from Library Converter Playlists & Crates panel switches to Tab 2
        win.mode_tabs.setCurrentIndex(0)
        target_path_2 = playlists[1][0] if len(playlists) > 1 else chosen_path
        for item in win._iter_playlist_items():
            if item.data(0, Qt.ItemDataRole.UserRole) == target_path_2:
                win.playlist_tree.setCurrentItem(item)
                break
        returned = win.design_set_from_selected_playlist(auto_design=True, mode="expand")
        qapp.processEvents()
        assert returned == target_path_2
        assert win.mode_tabs.currentWidget() is panel
        assert panel.selected_pool_playlist() == target_path_2
        assert panel.get_dj_set().extra.get("source_playlist") == target_path_2
    finally:
        win.close()
        win.deleteLater()
        qapp.processEvents()


def test_write_set_to_dj_apps_dialog_and_panel_multi_app_merge(
    qapp: QApplication, tmp_path: Path
) -> None:
    from djcu2.adapters import get_adapter
    from djcu2.core.demo import create_demo_library
    from djcu2.core.engine import ConversionEngine
    from djcu2.core.model import ConversionOptions
    from djcu2.gui.set_designer_panel import WriteSetToAppsDialog

    # Seed isolated existing Rekordbox XML and Traktor NML libraries in tmp_path
    seed_lib = Library(
        source_format=FormatId.REKORDBOX_XML,
        root_playlist=PlaylistNode(
            name="ROOT",
            is_folder=True,
            children=[PlaylistNode(name="Resident Favorites", is_folder=False, track_ids=["ex_1"])],
        ),
    )
    seed_lib.add_track(
        Track(
            track_id="ex_1",
            file_path="C:/Music/Existing/warm_opener.mp3",
            title="Warm Opener",
            artist="Resident",
            bpm=120.0,
            musical_key="6A",
            duration_ms=200000.0,
        )
    )
    rb_path = tmp_path / "rekordbox.xml"
    nml_path = tmp_path / "collection.nml"
    ConversionEngine().convert_library(
        seed_lib,
        [(FormatId.REKORDBOX_XML, str(rb_path)), (FormatId.TRAKTOR_NML, str(nml_path))],
        ConversionOptions(incremental_merge=False, create_backup=False),
    )

    demo = create_demo_library()
    win = MainWindow(backup_dir=str(tmp_path / "backups"), auto_detect=False)
    try:
        win.load_demo_library()
        qapp.processEvents()
        panel = win.set_designer_panel
        panel.set_name_edit.setText("Saturday Peak")
        panel.target_duration_spin.setValue(25)
        panel.auto_design_btn.click()
        qapp.processEvents()

        # Verify WriteSetToAppsDialog with strictly synthetic detected_sources
        dlg = WriteSetToAppsDialog(
            "Saturday Peak",
            source_library=demo,
            detected_sources={
                FormatId.REKORDBOX_XML: [str(rb_path)],
                FormatId.TRAKTOR_NML: [str(nml_path)],
            },
            parent=panel,
        )
        assert dlg.playlist_name() == "Saturday Peak"
        assert FormatId.REKORDBOX_XML in dlg.app_rows
        assert FormatId.TRAKTOR_NML in dlg.app_rows
        dlg.folder_edit.setText("DJCU2 Sets")
        dlg.app_rows[FormatId.REKORDBOX_XML]["chk"].setChecked(True)
        dlg.app_rows[FormatId.TRAKTOR_NML]["chk"].setChecked(True)
        dlg.dry_run_btn.click()
        assert dlg.dry_run_requested is True
        selected = dlg.selected_targets()
        assert (FormatId.REKORDBOX_XML, str(rb_path)) in selected
        assert (FormatId.TRAKTOR_NML, str(nml_path)) in selected

        # Execute real multi-app merge write via SetDesignerPanel.write_set_to_apps
        report = panel.write_set_to_apps(
            selected,
            playlist_name=dlg.playlist_name(),
            folder_path=dlg.folder_path(),
            embed_mix_cues=dlg.embed_mix_cues(),
            incremental_merge=dlg.incremental_merge(),
            ensure_unique_playlist=dlg.ensure_unique_playlist(),
            create_backup=dlg.create_backup(),
            dry_run=False,
        )
        assert len(report.results) == 2
        assert all(r.success for r in report.results)

        for fmt, p in ((FormatId.REKORDBOX_XML, rb_path), (FormatId.TRAKTOR_NML, nml_path)):
            read_back = get_adapter(fmt).read(str(p))
            pls = {pl_p for pl_p, _ in read_back.root_playlist.iter_playlists()}
            assert "Resident Favorites" in pls
            assert "DJCU2 Sets/Saturday Peak" in pls
        dlg.deleteLater()
    finally:
        win.close()
        win.deleteLater()
        qapp.processEvents()


def test_export_status_bar_live_progress_and_async_worker(
    qapp: QApplication, tmp_path: Path
) -> None:
    from djcu2.adapters import get_adapter
    from djcu2.core.engine import ConversionEngine
    from djcu2.core.model import ConversionOptions

    seed_lib = Library(
        source_format=FormatId.REKORDBOX_XML,
        root_playlist=PlaylistNode(
            name="ROOT",
            is_folder=True,
            children=[PlaylistNode(name="Resident Favorites", is_folder=False, track_ids=["ex_1"])],
        ),
    )
    seed_lib.add_track(
        Track(
            track_id="ex_1",
            file_path="C:/Music/Existing/warm_opener.mp3",
            title="Warm Opener",
            artist="Resident",
            bpm=120.0,
            musical_key="6A",
            duration_ms=200000.0,
        )
    )
    rb_path = tmp_path / "rekordbox.xml"
    nml_path = tmp_path / "collection.nml"
    ConversionEngine().convert_library(
        seed_lib,
        [(FormatId.REKORDBOX_XML, str(rb_path)), (FormatId.TRAKTOR_NML, str(nml_path))],
        ConversionOptions(incremental_merge=False, create_backup=False),
    )

    win = MainWindow(backup_dir=str(tmp_path / "backups"), auto_detect=False)
    try:
        panel = win.set_designer_panel
        panel.show_report_dialog_on_complete = False

        # Initial Ready state
        assert panel.export_status_bar.isVisibleTo(panel) or panel.export_status_bar is not None
        assert panel.export_status_badge.text() == "Ready"
        assert panel.export_progress_bar.value() == 0
        assert not panel.view_last_report_btn.isEnabled()

        win.load_demo_library()
        panel.set_name_edit.setText("Status Bar Set")
        panel.auto_design_btn.click()
        qapp.processEvents()

        # 1) Async dry-run preview via SetExportWorker
        targets = [
            (FormatId.REKORDBOX_XML, str(rb_path)),
            (FormatId.TRAKTOR_NML, str(nml_path)),
        ]
        dry_worker = panel.start_write_set_to_apps(
            targets,
            playlist_name="Status Bar Set",
            folder_path="DJCU2 Sets",
            dry_run=True,
        )
        assert dry_worker is not None
        _process_until(lambda: not dry_worker.isRunning(), timeout_s=10.0)
        qapp.processEvents()

        assert panel.export_status_badge.text() == "Dry-Run OK"
        assert panel.export_progress_bar.value() == panel.export_progress_bar.maximum() == 2
        assert panel.last_export_report is not None
        assert panel.view_last_report_btn.isEnabled()
        assert panel.write_to_apps_btn.isEnabled()
        assert panel.export_set_btn.isEnabled()

        # 2) Async real multi-app write via SetExportWorker
        status_events: list[str] = []
        panel.export_status_changed.connect(status_events.append)
        worker = panel.start_write_set_to_apps(
            targets,
            playlist_name="Status Bar Set",
            folder_path="DJCU2 Sets",
            dry_run=False,
        )
        assert worker is not None
        _process_until(lambda: not worker.isRunning(), timeout_s=10.0)
        qapp.processEvents()

        assert panel.export_status_badge.text() == "Exported"
        assert panel.export_progress_bar.value() == 2
        assert panel.export_progress_bar.maximum() == 2
        assert panel.view_last_report_btn.isEnabled()
        assert "Wrote playlist to 2/2 DJ app(s)" in panel.export_status_label.text()
        assert any("Writing" in ev for ev in status_events)
        assert "Wrote playlist to 2/2 DJ app(s)" in win.status_log.toPlainText()

        for fmt, p in ((FormatId.REKORDBOX_XML, rb_path), (FormatId.TRAKTOR_NML, nml_path)):
            read_back = get_adapter(fmt).read(str(p))
            pls = {pl_p for pl_p, _ in read_back.root_playlist.iter_playlists()}
            assert "Resident Favorites" in pls
            assert "DJCU2 Sets/Status Bar Set" in pls
    finally:
        win.close()
        win.deleteLater()
        qapp.processEvents()
