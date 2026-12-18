"""PySide6 GUI tests for DJCU2-Win."""

from __future__ import annotations

import json
import os
from pathlib import Path
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from djcu2.adapters import list_adapters
from djcu2.core.backup import BackupManager
from djcu2.core.demo import create_demo_library
from djcu2.core.model import (
    ConversionReport,
    FormatId,
    PathRemapRule,
    TargetResult,
)
from djcu2.gui.main_window import MainWindow
from djcu2.gui.theme import apply_dark_title_bar, apply_theme, get_stylesheet
from djcu2.gui.widgets import (
    BackupManagerDialog,
    ConversionReportDialog,
    PathRemapDialog,
)


@pytest.fixture(scope="session")
def qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    if not app.styleSheet():
        apply_theme(app)
    return app


def _process_until(predicate, timeout_s: float = 10.0) -> None:
    app = QApplication.instance()
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if app is not None:
            app.processEvents()
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("Timed out waiting for async GUI condition")


def test_mainwindow_creation_and_theme(qapp: QApplication, tmp_path: Path) -> None:
    win = MainWindow(backup_dir=str(tmp_path / "backups"), auto_detect=False)
    try:
        assert win.width() == 1280
        assert win.height() == 820
        assert set(win.target_cards.keys()) == set(FormatId)
        assert "QMainWindow" in get_stylesheet()
        # Safe on offscreen/Windows
        apply_dark_title_bar(win)
    finally:
        win.close()


def test_load_demo_library_and_inspector(qapp: QApplication, tmp_path: Path) -> None:
    win = MainWindow(backup_dir=str(tmp_path / "backups"), auto_detect=False)
    try:
        win.load_demo_btn.click()
        assert win.track_table.rowCount() == 12
        assert win.playlist_tree.topLevelItemCount() == 3
        assert len(win.get_selected_playlist_paths()) == 4

        # Find "Sunlit Terrace" (dynamic beatgrid track)
        target_row = None
        for r in range(win.track_table.rowCount()):
            if "Sunlit Terrace" in win.track_table.item(r, 0).text():
                target_row = r
                break
        assert target_row is not None
        win.track_table.selectRow(target_row)
        qapp.processEvents()

        assert "Sunlit Terrace" in win.inspector_track_label.text()
        assert "Dynamic Grid" in win.inspector_grid_badge.text()
        assert win.cue_pad_strip.pads[0]._cue is not None
        assert "Memory Cues (1)" in win.cue_pad_strip._mem_label.text()
        assert "Loops (1)" in win.cue_pad_strip._loop_label.text()

        # Clicking a hot cue pad highlights that cue on the timeline
        win.cue_pad_strip.pads[0].clicked.emit(win.cue_pad_strip.pads[0]._cue)
        qapp.processEvents()
        assert win.cue_timeline._selected_cue is win.cue_pad_strip.pads[0]._cue

        # Live search filtering
        win.track_search_edit.setText("Solaris")
        qapp.processEvents()
        assert win.track_table.rowCount() == 1

        win.track_search_edit.clear()
        qapp.processEvents()
        assert win.track_table.rowCount() == 12
    finally:
        win.close()


def test_playlist_filtering_controls(qapp: QApplication, tmp_path: Path) -> None:
    win = MainWindow(backup_dir=str(tmp_path / "backups"), auto_detect=False)
    try:
        win.load_demo_library()
        all_playlists = win.get_selected_playlist_paths()
        assert len(all_playlists) >= 4

        win.select_no_playlists()
        qapp.processEvents()
        assert win.get_selected_playlist_paths() == []
        assert win.track_table.rowCount() == 0

        win.invert_playlist_selection()
        qapp.processEvents()
        assert len(win.get_selected_playlist_paths()) == len(all_playlists)
        assert win.track_table.rowCount() == 12

        # Uncheck all, then check only the first leaf playlist
        win.select_no_playlists()
        for item in win._iter_playlist_items():
            is_folder = bool(item.data(0, Qt.ItemDataRole.UserRole + 1))
            if not is_folder:
                item.setCheckState(0, Qt.CheckState.Checked)
                break
        qapp.processEvents()
        assert len(win.get_selected_playlist_paths()) == 1
        assert 0 < win.track_table.rowCount() < 12
    finally:
        win.close()


def test_dry_run_and_real_conversion_to_tmp_path(qapp: QApplication, tmp_path: Path) -> None:
    win = MainWindow(backup_dir=str(tmp_path / "backups"), auto_detect=False)
    win.show_report_dialog_on_complete = False
    try:
        win.load_demo_library()

        available_formats = [
            a.format_id for a in list_adapters() if a.capabilities.can_write
        ]
        # Prefer Rekordbox XML and Traktor NML (or up to 3 available writable targets)
        chosen_formats = [
            f for f in (FormatId.REKORDBOX_XML, FormatId.TRAKTOR_NML, FormatId.VIRTUALDJ)
            if f in available_formats
        ]
        if not chosen_formats:
            chosen_formats = available_formats[:2]
        assert len(chosen_formats) >= 1

        target_outputs: dict[FormatId, Path] = {}
        for fmt in chosen_formats:
            card = win.target_cards[fmt]
            ext = card.adapter.capabilities.default_extension or ".out"
            out_path = (
                tmp_path / f"out_{fmt.value}"
                if card.adapter.capabilities.is_directory_target
                else tmp_path / f"out_{fmt.value}{ext}"
            )
            card.set_target_path(str(out_path))
            card.set_selected(True)
            target_outputs[fmt] = out_path

        # 1) Dry-Run Preview: writes zero files
        win.dry_run_btn.click()
        _process_until(lambda: win.last_report is not None)
        dry_report = win.last_report
        assert dry_report is not None
        assert len(dry_report.results) == len(chosen_formats)
        assert all(r.success and r.dry_run for r in dry_report.results)
        for p in target_outputs.values():
            assert not p.exists(), f"Dry-run must not write {p}"

        # 2) Real Multi-Target Conversion into tmp_path
        win.last_report = None
        win.convert_btn.click()
        _process_until(lambda: win.last_report is not None)
        real_report = win.last_report
        assert real_report is not None
        assert all(r.success and not r.dry_run for r in real_report.results)
        for p in target_outputs.values():
            assert p.exists(), f"Real conversion should have created {p}"
    finally:
        win.close()


def test_dialogs_path_remap_backup_and_report(qapp: QApplication, tmp_path: Path) -> None:
    # PathRemapDialog
    dlg_remap = PathRemapDialog([PathRemapRule("/Users/dj/Music", "D:\\DJMusic")])
    dlg_remap._append_row("/Volumes/USB", "E:\\USB")
    rules = dlg_remap.get_rules()
    assert len(rules) == 2
    assert rules[1].target_prefix == "E:\\USB"

    # BackupManagerDialog
    sample_file = tmp_path / "library.xml"
    sample_file.write_text("<DJ_PLAYLISTS/>", encoding="utf-8")
    mgr = BackupManager(str(tmp_path / "backups"))
    bpath = mgr.create_backup(str(sample_file), FormatId.REKORDBOX_XML)
    assert bpath is not None

    dlg_bak = BackupManagerDialog(mgr)
    assert dlg_bak.table.rowCount() == 1

    # ConversionReportDialog
    demo = create_demo_library()
    report = ConversionReport(
        source_format=demo.source_format,
        source_path=demo.source_path,
        started_at="2026-12-11T19:00:00Z",
        finished_at="2026-12-11T19:00:01Z",
        total_source_tracks=len(demo.tracks),
        selected_tracks=len(demo.tracks),
        mik_enriched_tracks=0,
        results=[
            TargetResult(
                target_format=FormatId.REKORDBOX_XML,
                target_path=str(tmp_path / "rb.xml"),
                success=True,
                tracks_written=12,
                tracks_added=12,
                playlists_written=4,
                hot_cues_written=30,
            )
        ],
    )
    dlg_rep = ConversionReportDialog(report)
    assert dlg_rep.table.rowCount() == 1

    json_out = tmp_path / "report.json"
    md_out = tmp_path / "report.md"
    dlg_rep.export_json(str(json_out))
    dlg_rep.export_markdown(str(md_out))
    assert json.loads(json_out.read_text(encoding="utf-8"))["selected_tracks"] == 12
    assert "DJCU2-Win Conversion Report" in md_out.read_text(encoding="utf-8")


def test_scan_worker_reads_exported_library(qapp: QApplication, tmp_path: Path) -> None:
    from djcu2.adapters import get_adapter
    from djcu2.core.model import ConversionOptions

    demo = create_demo_library()
    rb_path = tmp_path / "rekordbox_source.xml"
    get_adapter(FormatId.REKORDBOX_XML).write(demo, str(rb_path), ConversionOptions())
    assert rb_path.exists()

    win = MainWindow(backup_dir=str(tmp_path / "backups"), auto_detect=False)
    try:
        idx = win.source_format_combo.findData(FormatId.REKORDBOX_XML.value)
        assert idx >= 0
        win.source_format_combo.setCurrentIndex(idx)
        win.source_path_edit.setText(str(rb_path))
        win.start_scan()
        _process_until(lambda: win._library is not None)
        assert win.track_table.rowCount() == 12
    finally:
        win.close()
