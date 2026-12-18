"""PySide6 GUI tests for Dual Rekordbox + Engine DJ USB sync in DJCU2-Win."""

from __future__ import annotations

import json
import os
from pathlib import Path
import struct
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from djcu2.core.model import (
    BeatGrid,
    BeatMarker,
    CuePoint,
    CueType,
    FormatId,
    Library,
    PlaylistNode,
    RGBColor,
    TargetResult,
    Track,
)
from djcu2.core.usb import DualUSBReport, DualUSBSyncMode, USBDriveInfo
from djcu2.gui.main_window import MainWindow
from djcu2.gui.theme import apply_theme
from djcu2.gui.usb_panel import DualUSBPanel, DualUSBReportDialog


@pytest.fixture(scope="session")
def qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    if not app.styleSheet():
        apply_theme(app)
    return app


def _process_until(predicate, timeout_s: float = 15.0) -> None:
    app = QApplication.instance()
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if app is not None:
            app.processEvents()
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("Timed out waiting for async Dual USB GUI condition")


def _write_minimal_mp3(path: Path, frames: int = 12) -> Path:
    """Write a minimal valid MPEG-1 Layer III CBR 128kbps 44.1kHz MP3 file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    # MPEG1 Layer3 128kbps 44100Hz padding=0 -> frame size = 417 bytes
    frame_header = bytes([0xFF, 0xFB, 0x90, 0x00])
    frame_body = b"\x00" * (417 - 4)
    # ID3v2 header (10 bytes, size 0) + MPEG frames
    id3 = b"ID3\x03\x00\x00\x00\x00\x00\x00"
    data = id3 + (frame_header + frame_body) * frames
    path.write_bytes(data)
    return path


def _build_real_audio_library(tmp_path: Path) -> Library:
    mp3_a = _write_minimal_mp3(tmp_path / "src_music" / "Track Alpha.mp3", frames=15)
    mp3_b = _write_minimal_mp3(tmp_path / "src_music" / "Track Beta.mp3", frames=20)

    t1 = Track(
        track_id="1",
        file_path=str(mp3_a),
        title="Track Alpha",
        artist="Artist One",
        album="Club EP",
        genre="House",
        bpm=126.0,
        musical_key="8A",
        duration_ms=210_000.0,
        bitrate=128,
        file_size=mp3_a.stat().st_size,
        rating=5,
        color=RGBColor(0, 194, 255),
        cues=[
            CuePoint(position_ms=15000.0, cue_type=CueType.HOT_CUE, slot=0, name="Intro", color=RGBColor(239, 68, 68)),
            CuePoint(position_ms=60000.0, cue_type=CueType.LOOP, slot=1, end_ms=68000.0, name="Build Loop"),
            CuePoint(position_ms=90000.0, cue_type=CueType.MEMORY_CUE, name="Drop"),
        ],
        beatgrid=BeatGrid(markers=[BeatMarker(position_ms=100.0, bpm=126.0, beat_number=1)]),
    )
    t2 = Track(
        track_id="2",
        file_path=str(mp3_b),
        title="Track Beta",
        artist="Artist Two",
        album="Night LP",
        genre="Techno",
        bpm=132.0,
        musical_key="4A",
        duration_ms=240_000.0,
        bitrate=128,
        file_size=mp3_b.stat().st_size,
        rating=4,
        cues=[
            CuePoint(position_ms=12000.0, cue_type=CueType.HOT_CUE, slot=0, name="Start"),
        ],
        beatgrid=BeatGrid(
            markers=[
                BeatMarker(position_ms=50.0, bpm=132.0, beat_number=1),
                BeatMarker(position_ms=64000.0, bpm=134.0, beat_number=1),
            ]
        ),
    )

    root = PlaylistNode(
        name="ROOT",
        is_folder=True,
        children=[
            PlaylistNode(name="Warmup", is_folder=False, track_ids=["1"]),
            PlaylistNode(name="Peak Hour", is_folder=False, track_ids=["1", "2"]),
        ],
    )
    lib = Library(source_format=FormatId.REKORDBOX_XML, source_path=str(tmp_path / "src.xml"), root_playlist=root)
    lib.add_track(t1)
    lib.add_track(t2)
    return lib


def test_mainwindow_tabs_and_rekordbox_usb_inference(qapp: QApplication, tmp_path: Path) -> None:
    win = MainWindow(backup_dir=str(tmp_path / "backups"), auto_detect=False)
    try:
        assert win.mode_tabs.count() == 5
        assert win.mode_tabs.tabText(0) == "Library Converter"
        assert "Dual USB" in win.mode_tabs.tabText(1)
        assert win.mode_tabs.tabText(2) == "Set Designer"
        assert "Mashup" in win.mode_tabs.tabText(4) and "Transitions" in win.mode_tabs.tabText(4)
        assert isinstance(win.dual_usb_panel, DualUSBPanel)

        usb_dir = tmp_path / "usb_stick"
        pdb = usb_dir / "PIONEER" / "rekordbox" / "export.pdb"
        pdb.parent.mkdir(parents=True, exist_ok=True)
        pdb.write_bytes(b"\x00" * 16)

        assert MainWindow._infer_format_from_path(str(usb_dir)) == FormatId.REKORDBOX_USB
        assert MainWindow._infer_format_from_path(str(usb_dir / "PIONEER")) == FormatId.REKORDBOX_USB
        assert MainWindow._infer_format_from_path(str(pdb)) == FormatId.REKORDBOX_USB

        eng_dir = tmp_path / "engine_lib"
        (eng_dir / "Database2").mkdir(parents=True)
        assert MainWindow._infer_format_from_path(str(eng_dir)) == FormatId.ENGINE_DJ
    finally:
        win.close()
        win.deleteLater()
        qapp.processEvents()


def test_dual_usb_panel_drive_inspection_and_ntfs_warning(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ntfs_dir = tmp_path / "ntfs_usb"
    ntfs_dir.mkdir()
    fat_dir = tmp_path / "fat_usb"
    fat_dir.mkdir()

    fake_drives = [
        USBDriveInfo(
            root_path=str(ntfs_dir),
            label="WIN_NTFS",
            filesystem="NTFS",
            drive_type="removable",
            total_bytes=64 * 1024**3,
            free_bytes=40 * 1024**3,
            has_rekordbox=False,
            has_engine_dj=False,
            warnings=["NTFS is not supported by Pioneer CDJ/XDJ or Engine OS hardware."],
        ),
        USBDriveInfo(
            root_path=str(fat_dir),
            label="CLUB_FAT32",
            filesystem="FAT32",
            drive_type="removable",
            total_bytes=32 * 1024**3,
            free_bytes=20 * 1024**3,
            has_rekordbox=True,
            has_engine_dj=True,
            rekordbox_pdb_path=str(fat_dir / "PIONEER" / "rekordbox" / "export.pdb"),
            engine_db_path=str(fat_dir / "Engine Library" / "Database2" / "m.db"),
            warnings=[],
        ),
    ]

    monkeypatch.setattr("djcu2.gui.usb_panel.detect_usb_drives", lambda: list(fake_drives))
    monkeypatch.setattr(
        "djcu2.gui.usb_panel.inspect_usb_target",
        lambda p: fake_drives[0] if str(ntfs_dir) in p else fake_drives[1],
    )

    panel = DualUSBPanel(backup_dir=str(tmp_path / "backups"), auto_detect=True)
    try:
        assert panel.usb_combo.count() == 2
        assert "NTFS" in panel.fs_badge.text()
        assert panel.fs_badge.property("tone") == "danger"
        assert panel.drive_warning_label.isVisibleTo(panel) or "NTFS" in panel.drive_warning_label.text()
        assert "Not Found" in panel.rekordbox_badge.text()
        assert "Not Found" in panel.engine_badge.text()

        # Select second drive (FAT32 with both Rekordbox + Engine DJ)
        panel.usb_combo.setCurrentIndex(1)
        qapp.processEvents()
        assert panel.fs_badge.text() == "FAT32"
        assert panel.fs_badge.property("tone") == "success"
        assert panel.rekordbox_badge.text() == "Rekordbox USB: Found"
        assert panel.rekordbox_badge.property("tone") == "success"
        assert panel.engine_badge.text() == "Engine DJ: Found"
        assert panel.engine_badge.property("tone") == "success"
        assert not panel.drive_warning_label.isVisible()
        assert "20.0 GB" in panel.free_space_bar.format()
    finally:
        panel.close()


def test_dual_usb_panel_library_and_playlist_sync_from_mainwindow(
    qapp: QApplication, tmp_path: Path
) -> None:
    win = MainWindow(backup_dir=str(tmp_path / "backups"), auto_detect=False)
    try:
        win.load_demo_library()
        panel = win.dual_usb_panel

        eff_all = panel._effective_source_library()
        assert eff_all is not None
        assert len(eff_all.tracks) == 12
        assert "0 B" not in panel.savings_saved_label.text()

        # Select only the first leaf playlist in MainWindow
        win.select_no_playlists()
        for item in win._iter_playlist_items():
            is_folder = bool(item.data(0, Qt.ItemDataRole.UserRole + 1))
            if not is_folder:
                item.setCheckState(0, Qt.CheckState.Checked)
                break
        qapp.processEvents()

        eff_filtered = panel._effective_source_library()
        assert eff_filtered is not None
        assert 0 < len(eff_filtered.tracks) < 12

        opts = panel.build_options(dry_run=True)
        assert opts.conversion_options.selected_playlists is not None
        assert len(opts.conversion_options.selected_playlists) == 1

        # Unchecking "Use selected playlists" exports full library
        panel.use_selected_playlists_chk.setChecked(False)
        qapp.processEvents()
        opts_unfiltered = panel.build_options(dry_run=False)
        assert opts_unfiltered.conversion_options.selected_playlists is None
    finally:
        win.close()
        win.deleteLater()
        qapp.processEvents()


def test_dual_usb_panel_workflow_modes_and_options(qapp: QApplication, tmp_path: Path) -> None:
    panel = DualUSBPanel(backup_dir=str(tmp_path / "backups"), auto_detect=False)
    try:
        assert panel.selected_mode() == DualUSBSyncMode.DUAL_FROM_SOURCE

        panel.mode_add_engine_radio.setChecked(True)
        qapp.processEvents()
        assert panel.selected_mode() == DualUSBSyncMode.ADD_ENGINE_TO_REKORDBOX_USB
        assert panel.build_options().mode == DualUSBSyncMode.ADD_ENGINE_TO_REKORDBOX_USB

        panel.mode_add_rekordbox_radio.setChecked(True)
        qapp.processEvents()
        assert panel.selected_mode() == DualUSBSyncMode.ADD_REKORDBOX_TO_ENGINE_USB

        panel.audio_subdir_edit.setText("DJAudio")
        panel.copy_audio_chk.setChecked(False)
        panel.verify_hash_chk.setChecked(True)
        panel.auto_backup_chk.setChecked(False)
        panel.cue_offset_spin.setValue(24.5)
        idx = panel.key_format_combo.findData("open_key")
        panel.key_format_combo.setCurrentIndex(idx)

        opts = panel.build_options(dry_run=True)
        assert opts.audio_subdir == "DJAudio"
        assert opts.copy_audio_files is False
        assert opts.verify_audio_hash is True
        assert opts.conversion_options.create_backup is False
        assert opts.conversion_options.cue_offset_ms == pytest.approx(24.5)
        assert opts.conversion_options.key_format == "open_key"
        assert opts.conversion_options.dry_run is True
    finally:
        panel.close()


def test_dual_usb_report_dialog_export_json_and_markdown(qapp: QApplication, tmp_path: Path) -> None:
    drive = USBDriveInfo(
        root_path=str(tmp_path / "usb"),
        label="MY_USB",
        filesystem="FAT32",
        drive_type="removable",
        total_bytes=64 * 1024**3,
        free_bytes=50 * 1024**3,
        has_rekordbox=True,
        has_engine_dj=True,
    )
    report = DualUSBReport(
        usb_root=str(tmp_path / "usb"),
        mode=DualUSBSyncMode.DUAL_FROM_SOURCE,
        drive_info=drive,
        started_at="2026-12-11T20:00:00Z",
        finished_at="2026-12-11T20:00:02Z",
        tracks_synced=2,
        audio_files_copied=2,
        audio_files_skipped_existing=0,
        audio_files_in_place=0,
        audio_files_missing=0,
        bytes_copied=1024 * 1024,
        bytes_saved_by_sharing=1024 * 1024,
        rekordbox_result=TargetResult(
            target_format=FormatId.REKORDBOX_USB,
            target_path=str(tmp_path / "usb" / "PIONEER" / "rekordbox" / "export.pdb"),
            success=True,
            tracks_written=2,
            tracks_added=2,
            playlists_written=2,
            hot_cues_written=2,
        ),
        engine_result=TargetResult(
            target_format=FormatId.ENGINE_DJ,
            target_path=str(tmp_path / "usb" / "Engine Library" / "Database2" / "m.db"),
            success=True,
            tracks_written=2,
            tracks_added=2,
            playlists_written=2,
            hot_cues_written=2,
        ),
        manifest_path=str(tmp_path / "usb" / "DJCU2_USB_MANIFEST.json"),
        success=True,
        dry_run=False,
    )

    dlg = DualUSBReportDialog(report)
    assert dlg.table.rowCount() == 2
    assert "DJCU2-Win Dual USB Sync Report" in dlg.preview_edit.toPlainText()

    json_out = tmp_path / "dual_usb.json"
    md_out = tmp_path / "dual_usb.md"
    dlg.export_json(str(json_out))
    dlg.export_markdown(str(md_out))

    parsed = json.loads(json_out.read_text(encoding="utf-8"))
    assert parsed["tracks_synced"] == 2
    assert parsed["bytes_saved_by_sharing"] == 1024 * 1024
    assert "Rekordbox USB" in md_out.read_text(encoding="utf-8")


def test_dual_usb_live_dry_run_and_real_sync_with_real_mp3(
    qapp: QApplication, tmp_path: Path
) -> None:
    lib = _build_real_audio_library(tmp_path)
    usb_root = tmp_path / "dual_usb_stick"
    usb_root.mkdir()

    win = MainWindow(backup_dir=str(tmp_path / "backups"), auto_detect=False)
    win.dual_usb_panel.show_report_dialog_on_complete = False
    try:
        win.set_library(lib)
        win.mode_tabs.setCurrentIndex(1)
        panel = win.dual_usb_panel
        panel.set_target_path(str(usb_root))
        panel.verify_hash_chk.setChecked(True)
        qapp.processEvents()

        # 1) Dry-Run USB Preview writes nothing
        panel.dry_run_btn.click()
        _process_until(lambda: panel.last_report is not None)
        dry = panel.last_report
        assert dry is not None
        assert dry.success is True
        assert dry.dry_run is True
        assert dry.tracks_synced == 2
        assert dry.audio_files_copied == 2
        assert not (usb_root / "PIONEER").exists()
        assert not (usb_root / "Engine Library").exists()
        assert not (usb_root / "Contents").exists()

        # 2) Real Dual USB Sync
        panel.last_report = None
        panel.sync_btn.click()
        _process_until(lambda: panel.last_report is not None)
        real = panel.last_report
        assert real is not None
        assert real.success is True, f"Sync failed: {real.error}"
        assert real.dry_run is False
        assert real.tracks_synced == 2
        assert real.audio_files_copied == 2
        assert real.bytes_saved_by_sharing > 0
        assert (usb_root / "PIONEER" / "rekordbox" / "export.pdb").is_file()
        assert (usb_root / "Engine Library" / "Database2" / "m.db").is_file()
        assert (usb_root / "DJCU2_USB_MANIFEST.json").is_file()
        assert panel.rekordbox_badge.text() == "Rekordbox USB: Found"
        assert panel.engine_badge.text() == "Engine DJ: Found"
        assert panel.last_sync_status_badge.text() == "SYNCED OK"
    finally:
        win.close()
        win.deleteLater()
        qapp.processEvents()
