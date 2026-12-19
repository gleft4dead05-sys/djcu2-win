"""Unit and workflow tests for djcu2.core.usb, Engine DJ relative paths, and CLI usb commands."""

from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import struct

import pytest

from djcu2.adapters import get_adapter
from djcu2.adapters.engine_dj import EngineDJAdapter, _from_engine_relpath, _to_engine_relpath
from djcu2.cli import main as cli_main
from djcu2.core.backup import BackupManager
from djcu2.core.model import (
    BeatGrid,
    BeatMarker,
    ConversionOptions,
    CuePoint,
    CueType,
    FormatId,
    Library,
    PlaylistNode,
    RGBColor,
    Track,
)
from djcu2.core.usb import (
    DRIVE_FIXED,
    DRIVE_REMOVABLE,
    DualUSBOptions,
    DualUSBSyncEngine,
    DualUSBSyncMode,
    detect_usb_drives,
    inspect_usb_target,
)


def _create_minimal_mp3(path: Path, payload_tag: bytes = b"A") -> None:
    """Write a valid MPEG-1 Layer III frame sequence so audio files have distinct content."""
    path.parent.mkdir(parents=True, exist_ok=True)
    header = bytes([0xFF, 0xFB, 0x90, 0x00])
    body = (payload_tag * ((417 - 4) // len(payload_tag) + 1))[: 417 - 4]
    path.write_bytes((header + body) * 4)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _build_source_library(src_dir: Path) -> Library:
    f1 = src_dir / "Artist One" / "track_one.mp3"
    f2 = src_dir / "Artist Two" / "track_two.mp3"
    _create_minimal_mp3(f1, b"TRACK1")
    _create_minimal_mp3(f2, b"TRACK2")

    t1 = Track(
        track_id="t1",
        file_path=str(f1),
        title="Sunrise: Mix?",
        artist='DJ <Alpha> / "One"',
        album="Summer*2026.",
        genre="House",
        bpm=124.0,
        musical_key="8A",
        duration_ms=210000.0,
        sample_rate=44100,
        bitrate=320,
        color=RGBColor(230, 40, 40),
        cues=[
            CuePoint(
                position_ms=1000.0,
                cue_type=CueType.HOT_CUE,
                slot=0,
                name="Intro",
                color=RGBColor(255, 115, 0),
            ),
            CuePoint(
                position_ms=16000.0,
                cue_type=CueType.LOOP,
                slot=1,
                end_ms=24000.0,
                name="Main Loop",
                color=RGBColor(48, 90, 255),
                active_loop=True,
            ),
        ],
        beatgrid=BeatGrid(
            markers=[BeatMarker(position_ms=50.0, bpm=124.0, beat_number=1)],
            locked=True,
        ),
    )
    t2 = Track(
        track_id="t2",
        file_path=str(f2),
        title="Midnight Acid",
        artist="Modular X",
        album="Warehouse EP",
        genre="Techno",
        bpm=132.0,
        musical_key="5A",
        duration_ms=185000.0,
        sample_rate=44100,
        bitrate=320,
        cues=[
            CuePoint(
                position_ms=500.0,
                cue_type=CueType.HOT_CUE,
                slot=0,
                name="Start",
                color=RGBColor(40, 226, 20),
            ),
        ],
        beatgrid=BeatGrid(
            markers=[
                BeatMarker(position_ms=500.0, bpm=128.0, beat_number=1),
                BeatMarker(position_ms=32000.0, bpm=132.0, beat_number=1),
            ],
            locked=False,
        ),
    )

    root = PlaylistNode(name="ROOT", is_folder=True)
    folder = PlaylistNode(name="Sets", is_folder=True)
    pl = PlaylistNode(name="Friday Night", is_folder=False, track_ids=["t1", "t2"])
    folder.children.append(pl)
    root.children.append(folder)

    lib = Library(source_format=FormatId.DJCU_ARCHIVE, root_playlist=root)
    lib.add_track(t1)
    lib.add_track(t2)
    return lib


# ---------------------------------------------------------------------------
# Drive detection & NTFS warning tests
# ---------------------------------------------------------------------------


def test_drive_detection_and_ntfs_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    usb_fat = tmp_path / "USB_FAT"
    usb_ntfs = tmp_path / "USB_NTFS"
    (usb_fat / "PIONEER" / "rekordbox").mkdir(parents=True)
    (usb_fat / "PIONEER" / "rekordbox" / "export.pdb").write_bytes(b"PDB")
    (usb_ntfs / "Engine Library" / "Database2").mkdir(parents=True)
    (usb_ntfs / "Engine Library" / "Database2" / "m.db").write_bytes(b"SQLITE")

    fat_root = str(usb_fat)
    ntfs_root = str(usb_ntfs)
    fixed_root = str(tmp_path / "FIXED")
    missing_card_root = str(tmp_path / "EMPTY_READER")

    monkeypatch.setattr("djcu2.core.usb.is_windows", lambda *a, **kw: True)
    monkeypatch.setattr(
        "djcu2.core.usb._win32_get_logical_drives",
        lambda: [fixed_root, fat_root, ntfs_root, missing_card_root],
    )
    monkeypatch.setattr(
        "djcu2.core.usb._win32_get_drive_type",
        lambda root: DRIVE_FIXED if root == fixed_root else DRIVE_REMOVABLE,
    )

    def _fake_vol_info(root: str) -> tuple[str, str]:
        if root.rstrip("\\").lower() in str(usb_fat).lower():
            return ("DJ_STICK", "FAT32")
        if root.rstrip("\\").lower() in str(usb_ntfs).lower():
            return ("WIN_BACKUP", "NTFS")
        return ("SYS", "NTFS")

    monkeypatch.setattr("djcu2.core.usb._win32_get_volume_info", _fake_vol_info)
    monkeypatch.setattr(
        "djcu2.core.usb._volume_root_for_path",
        lambda p: str(p),
    )

    drives = detect_usb_drives()
    roots = [d.root_path for d in drives]
    assert fat_root in roots
    assert ntfs_root in roots
    assert fixed_root not in roots
    assert missing_card_root not in roots

    fat_info = next(d for d in drives if d.root_path == fat_root)
    assert fat_info.filesystem == "FAT32"
    assert fat_info.label == "DJ_STICK"
    assert fat_info.drive_type == "removable"
    assert fat_info.has_rekordbox is True
    assert fat_info.has_engine_dj is False
    assert fat_info.warnings == []
    assert fat_info.total_bytes > 0

    ntfs_info = next(d for d in drives if d.root_path == ntfs_root)
    assert ntfs_info.filesystem == "NTFS"
    assert ntfs_info.has_engine_dj is True
    assert ntfs_info.has_rekordbox is False
    assert any("NTFS" in w and "FAT32" in w for w in ntfs_info.warnings)

    # inspect_usb_target on non-existent subfolder still succeeds cleanly
    new_sub = tmp_path / "future_usb"
    info_new = inspect_usb_target(str(new_sub))
    assert info_new.total_bytes > 0
    assert info_new.has_rekordbox is False
    assert info_new.has_engine_dj is False


# ---------------------------------------------------------------------------
# Engine DJ relative path resolution tests
# ---------------------------------------------------------------------------


def test_engine_dj_relpath_supports_both_conventions(tmp_path: Path) -> None:
    usb_root = tmp_path / "usb"
    eng_root = usb_root / "Engine Library"
    audio_file = usb_root / "Contents" / "Artist" / "Album" / "song.mp3"
    _create_minimal_mp3(audio_file)

    # Writer still produces standard ../Contents/... relative to Engine Library/
    assert _to_engine_relpath(str(audio_file), eng_root) == "../Contents/Artist/Album/song.mp3"

    # Reader resolves both ../Contents/... (Engine Library/) and ../../Contents/... (Database2/)
    assert Path(_from_engine_relpath("../Contents/Artist/Album/song.mp3", eng_root)) == audio_file
    assert Path(_from_engine_relpath("../../Contents/Artist/Album/song.mp3", eng_root)) == audio_file

    # Even when audio file is offline, ../../Contents/... resolves relative to Database2/
    offline_rel = "../../Contents/Offline/track.mp3"
    assert Path(_from_engine_relpath(offline_rel, eng_root)) == (
        usb_root / "Contents" / "Offline" / "track.mp3"
    )
    # Multi-level ../ offline paths outside Contents/ still resolve against Engine Library/
    deep_rel = "../../Other/track.mp3"
    assert Path(_from_engine_relpath(deep_rel, eng_root)) == (
        tmp_path / "Other" / "track.mp3"
    )

    # Full EngineDJAdapter.read() roundtrip when m.db stores ../../Contents/...
    lib = Library(source_format=FormatId.DJCU_ARCHIVE)
    lib.add_track(
        Track(
            track_id="1",
            file_path=str(audio_file),
            title="RelPath Test",
            artist="Artist",
            bpm=125.0,
            duration_ms=120000.0,
        )
    )
    adapter = EngineDJAdapter()
    adapter.write(lib, str(eng_root), ConversionOptions())
    db_path = eng_root / "Database2" / "m.db"
    con = sqlite3.connect(str(db_path))
    con.execute("UPDATE Track SET path = ?", ("../../Contents/Artist/Album/song.mp3",))
    con.commit()
    con.close()

    read_lib = adapter.read(str(eng_root))
    assert read_lib.find_track_by_path(str(audio_file)) is not None


# ---------------------------------------------------------------------------
# Dual USB Sync Engine tests (requires RekordboxUSBAdapter)
# ---------------------------------------------------------------------------


def test_dual_usb_sync_single_copy_incremental_backups_and_dry_run(tmp_path: Path) -> None:
    src_dir = tmp_path / "source_music"
    usb_root = tmp_path / "usb_drive"
    backup_dir = tmp_path / "backups"
    lib = _build_source_library(src_dir)
    engine = DualUSBSyncEngine()

    # 1) Dry-run leaves disk completely untouched
    dry_opts = DualUSBOptions(
        mode=DualUSBSyncMode.DUAL_FROM_SOURCE,
        conversion_options=ConversionOptions(
            dry_run=True,
            create_backup=True,
            backup_dir=str(backup_dir),
        ),
    )
    dry_report = engine.sync(str(usb_root), dry_opts, source_library=lib)
    assert dry_report.success is True
    assert dry_report.dry_run is True
    assert dry_report.tracks_synced == 2
    assert dry_report.audio_files_copied == 2
    assert dry_report.bytes_saved_by_sharing > 0
    assert dry_report.manifest_path is None
    assert not (usb_root / "Contents").exists()
    assert not (usb_root / "PIONEER").exists()
    assert not (usb_root / "Engine Library").exists()
    assert not (usb_root / "DJCU2_USB_MANIFEST.json").exists()
    assert BackupManager(str(backup_dir)).list_backups() == []

    # 2) Real sync copies audio once under Contents/<Artist>/<Album>/<Filename>
    real_opts = DualUSBOptions(
        mode=DualUSBSyncMode.DUAL_FROM_SOURCE,
        conversion_options=ConversionOptions(
            dry_run=False,
            create_backup=True,
            backup_dir=str(backup_dir),
        ),
    )
    report = engine.sync(str(usb_root), real_opts, source_library=lib)
    assert report.success is True
    assert report.tracks_synced == 2
    assert report.audio_files_copied == 2
    assert report.audio_files_skipped_existing == 0
    assert report.audio_files_missing == 0
    assert report.bytes_copied == report.bytes_saved_by_sharing
    assert report.rekordbox_result is not None and report.rekordbox_result.success
    assert report.engine_result is not None and report.engine_result.success
    assert (usb_root / "PIONEER" / "rekordbox" / "export.pdb").is_file()
    assert (usb_root / "Engine Library" / "Database2" / "m.db").is_file()
    assert (usb_root / "DJCU2_USB_MANIFEST.json").is_file()

    # Verify single copy only (no audio duplicated inside Engine Library/)
    usb_mp3s = list(usb_root.rglob("*.mp3"))
    assert len(usb_mp3s) == 2
    for mp3 in usb_mp3s:
        assert "Contents" in mp3.parts
        assert "Engine Library" not in mp3.parts

    # Verify FAT32 sanitization removed <>:"/\|?* and trailing dot
    assert not any(any(ch in part for ch in '<>:"|?*') for mp3 in usb_mp3s for part in mp3.parts[len(usb_root.parts):])

    # Verify both adapters read back the shared USB audio paths
    rb_lib = get_adapter(FormatId.REKORDBOX_USB).read(str(usb_root))
    eng_lib = get_adapter(FormatId.ENGINE_DJ).read(str(usb_root / "Engine Library"))
    assert len(rb_lib.tracks) == 2
    assert len(eng_lib.tracks) == 2
    rb_paths = sorted(t.canonical_path_key() for t in rb_lib.tracks.values())
    eng_paths = sorted(t.canonical_path_key() for t in eng_lib.tracks.values())
    assert rb_paths == eng_paths

    # Verify report serialization & markdown
    report_dict = report.to_dict()
    json.dumps(report_dict)
    md = report.to_markdown()
    assert "Dual USB Sync Report" in md
    assert "Rekordbox USB" in md
    assert "Engine DJ" in md

    # 3) Incremental re-sync skips unchanged audio and creates backups of existing DBs
    resync_opts = DualUSBOptions(
        mode=DualUSBSyncMode.DUAL_FROM_SOURCE,
        verify_audio_hash=True,
        conversion_options=ConversionOptions(
            dry_run=False,
            create_backup=True,
            backup_dir=str(backup_dir),
        ),
    )
    resync_report = engine.sync(str(usb_root), resync_opts, source_library=lib)
    assert resync_report.success is True
    assert resync_report.audio_files_copied == 0
    assert resync_report.audio_files_skipped_existing == 2
    backups = BackupManager(str(backup_dir)).list_backups()
    assert len(backups) == 2
    assert any(b.format_name == FormatId.REKORDBOX_USB.value for b in backups)
    assert any(b.format_name == FormatId.ENGINE_DJ.value for b in backups)


def test_dual_usb_collision_suffixing_and_missing_audio_warning(tmp_path: Path) -> None:
    src_a = tmp_path / "dir_a" / "shared_name.mp3"
    src_b = tmp_path / "dir_b" / "shared_name.mp3"
    _create_minimal_mp3(src_a, b"FIRST")
    _create_minimal_mp3(src_b, b"SECOND")

    lib = Library(source_format=FormatId.DJCU_ARCHIVE)
    lib.add_track(
        Track(
            track_id="a",
            file_path=str(src_a),
            title="Same Name A",
            artist="SameArtist",
            album="SameAlbum",
            bpm=120.0,
            duration_ms=100000.0,
        )
    )
    lib.add_track(
        Track(
            track_id="b",
            file_path=str(src_b),
            title="Same Name B",
            artist="SameArtist",
            album="SameAlbum",
            bpm=122.0,
            duration_ms=100000.0,
        )
    )
    lib.add_track(
        Track(
            track_id="missing",
            file_path=str(tmp_path / "does_not_exist.mp3"),
            title="Offline Track",
            artist="Ghost",
            bpm=126.0,
            duration_ms=100000.0,
        )
    )

    usb_root = tmp_path / "usb_collision"
    report = DualUSBSyncEngine().sync(
        str(usb_root),
        DualUSBOptions(conversion_options=ConversionOptions(create_backup=False)),
        source_library=lib,
    )
    assert report.success is True
    assert report.audio_files_copied == 2
    assert report.audio_files_missing == 1
    assert any("Missing/offline audio file" in w for w in report.warnings)

    copied = sorted(p.name for p in (usb_root / "Contents" / "SameArtist" / "SameAlbum").glob("*.mp3"))
    assert copied == ["shared_name.mp3", "shared_name_2.mp3"]


def test_add_engine_to_rekordbox_usb_keeps_pioneer_read_only(tmp_path: Path) -> None:
    usb_root = tmp_path / "rb_usb"
    rb_audio = usb_root / "Contents" / "Artist" / "Album" / "club.mp3"
    _create_minimal_mp3(rb_audio, b"RB_AUDIO")

    lib = Library(source_format=FormatId.DJCU_ARCHIVE)
    lib.add_track(
        Track(
            track_id="rb1",
            file_path=str(rb_audio),
            title="Club Anthem",
            artist="Artist",
            album="Album",
            bpm=126.0,
            musical_key="9A",
            duration_ms=200000.0,
            cues=[CuePoint(position_ms=2000.0, cue_type=CueType.HOT_CUE, slot=0, name="Drop")],
            beatgrid=BeatGrid(markers=[BeatMarker(position_ms=100.0, bpm=126.0)], locked=True),
        )
    )
    lib.root_playlist.children.append(
        PlaylistNode(name="Mainstage", is_folder=False, track_ids=["rb1"])
    )

    rb_adapter = get_adapter(FormatId.REKORDBOX_USB)
    rb_adapter.write(lib, str(usb_root), ConversionOptions())
    pdb_path = usb_root / "PIONEER" / "rekordbox" / "export.pdb"
    pdb_hash_before = _sha256(pdb_path)

    report = DualUSBSyncEngine().sync(
        str(usb_root),
        DualUSBOptions(
            mode=DualUSBSyncMode.ADD_ENGINE_TO_REKORDBOX_USB,
            conversion_options=ConversionOptions(create_backup=False),
        ),
    )
    assert report.success is True
    assert report.rekordbox_result is None
    assert report.engine_result is not None and report.engine_result.success
    assert report.audio_files_in_place == 1
    assert report.audio_files_copied == 0
    assert _sha256(pdb_path) == pdb_hash_before

    eng_lib = get_adapter(FormatId.ENGINE_DJ).read(str(usb_root / "Engine Library"))
    assert eng_lib.find_track_by_path(str(rb_audio)) is not None
    assert len(list(usb_root.rglob("*.mp3"))) == 1


def test_add_rekordbox_to_engine_usb_keeps_engine_read_only(tmp_path: Path) -> None:
    usb_root = tmp_path / "eng_usb"
    eng_audio = usb_root / "Contents" / "Denon" / "EP" / "prime.mp3"
    _create_minimal_mp3(eng_audio, b"ENG_AUDIO")

    lib = Library(source_format=FormatId.DJCU_ARCHIVE)
    lib.add_track(
        Track(
            track_id="e1",
            file_path=str(eng_audio),
            title="Prime Time",
            artist="Denon",
            album="EP",
            bpm=130.0,
            musical_key="4A",
            duration_ms=190000.0,
            cues=[CuePoint(position_ms=1500.0, cue_type=CueType.HOT_CUE, slot=0, name="Cue 1")],
            beatgrid=BeatGrid(markers=[BeatMarker(position_ms=50.0, bpm=130.0)], locked=True),
        )
    )
    lib.root_playlist.children.append(
        PlaylistNode(name="Prime Crate", is_folder=False, track_ids=["e1"])
    )

    eng_adapter = get_adapter(FormatId.ENGINE_DJ)
    eng_adapter.write(lib, str(usb_root / "Engine Library"), ConversionOptions())
    mdb_path = usb_root / "Engine Library" / "Database2" / "m.db"
    mdb_hash_before = _sha256(mdb_path)

    report = DualUSBSyncEngine().sync(
        str(usb_root),
        DualUSBOptions(
            mode=DualUSBSyncMode.ADD_REKORDBOX_TO_ENGINE_USB,
            conversion_options=ConversionOptions(create_backup=False),
        ),
    )
    assert report.success is True
    assert report.engine_result is None
    assert report.rekordbox_result is not None and report.rekordbox_result.success
    assert report.audio_files_in_place == 1
    assert report.audio_files_copied == 0
    assert _sha256(mdb_path) == mdb_hash_before

    rb_lib = get_adapter(FormatId.REKORDBOX_USB).read(str(usb_root))
    assert rb_lib.find_track_by_path(str(eng_audio)) is not None
    assert len(list(usb_root.rglob("*.mp3"))) == 1


# ---------------------------------------------------------------------------
# CLI usb subcommands tests
# ---------------------------------------------------------------------------


def test_cli_usb_drives_inspect_and_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    usb_root = tmp_path / "cli_usb"
    usb_root.mkdir()

    monkeypatch.setattr("djcu2.core.usb.is_windows", lambda *a, **kw: True)
    monkeypatch.setattr("djcu2.core.usb._win32_get_logical_drives", lambda: [str(usb_root)])
    monkeypatch.setattr("djcu2.core.usb._win32_get_drive_type", lambda _: DRIVE_REMOVABLE)
    monkeypatch.setattr("djcu2.core.usb._win32_get_volume_info", lambda _: ("CLI_USB", "exFAT"))
    monkeypatch.setattr("djcu2.core.usb._volume_root_for_path", lambda p: str(p))

    assert cli_main(["usb", "drives", "--json"]) == 0
    drives_out = json.loads(capsys.readouterr().out)
    assert len(drives_out) == 1
    assert drives_out[0]["filesystem"] == "exFAT"

    assert cli_main(["usb", "inspect", str(usb_root), "--json"]) == 0
    inspect_out = json.loads(capsys.readouterr().out)
    assert inspect_out["label"] == "CLI_USB"
    assert inspect_out["has_rekordbox"] is False

    # Prepare a tiny DJCU archive source for CLI usb sync
    src_audio = tmp_path / "src" / "cli_track.mp3"
    _create_minimal_mp3(src_audio, b"CLI")
    src_lib = Library(source_format=FormatId.DJCU_ARCHIVE)
    src_lib.add_track(
        Track(
            track_id="cli1",
            file_path=str(src_audio),
            title="CLI Anthem",
            artist="CLI Artist",
            album="CLI Album",
            bpm=128.0,
            duration_ms=150000.0,
        )
    )
    archive_path = tmp_path / "source.djcu"
    get_adapter(FormatId.DJCU_ARCHIVE).write(src_lib, str(archive_path), ConversionOptions())

    # Dry-run via CLI
    assert (
        cli_main(
            [
                "usb",
                "sync",
                str(usb_root),
                "--from",
                "djcu_archive",
                "--source",
                str(archive_path),
                "--dry-run",
                "--no-backup",
                "--json",
            ]
        )
        == 0
    )
    dry_json = json.loads(capsys.readouterr().out)
    assert dry_json["dry_run"] is True
    assert dry_json["audio_files_copied"] == 1
    assert not (usb_root / "PIONEER").exists()

    # Real CLI sync
    assert (
        cli_main(
            [
                "usb",
                "sync",
                "--usb",
                str(usb_root),
                "--from",
                "djcu_archive",
                "--source",
                str(archive_path),
                "--no-backup",
                "--json",
            ]
        )
        == 0
    )
    sync_json = json.loads(capsys.readouterr().out)
    assert sync_json["success"] is True
    assert sync_json["audio_files_copied"] == 1
    assert (usb_root / "PIONEER" / "rekordbox" / "export.pdb").is_file()
    assert (usb_root / "Engine Library" / "Database2" / "m.db").is_file()


def test_add_rekordbox_to_engine_usb_ignores_engine_stems(tmp_path: Path) -> None:
    usb_root = tmp_path / "engine_stems_usb"
    base_audio = usb_root / "Contents" / "DJ" / "Base_Track.mp3"
    _create_minimal_mp3(base_audio, b"BASE")

    eng_root = usb_root / "Engine Library"
    stems_dir = eng_root / "Stems"
    stems_dir.mkdir(parents=True)
    stem_file = stems_dir / "Base_Track.stem.mp4"
    stem_file.write_bytes(b"STEM_BLOB")

    eng_lib = Library(
        source_format=FormatId.ENGINE_DJ,
        root_playlist=PlaylistNode(
            name="ROOT",
            is_folder=True,
            children=[PlaylistNode(name="Main", track_ids=["b1"])],
        ),
    )
    eng_lib.add_track(Track(track_id="b1", file_path=str(base_audio), title="Base Track", artist="DJ", bpm=126.0))
    get_adapter(FormatId.ENGINE_DJ).write(eng_lib, str(eng_root), ConversionOptions(create_backup=False))

    # Simulate Engine DJ Desktop having added a pre-rendered stem row directly in m.db
    con = sqlite3.connect(str(eng_root / "Database2" / "m.db"))
    con.execute(
        "INSERT INTO Track (path, filename, fileType, title, artist) VALUES (?, ?, ?, ?, ?)",
        ("Stems/Base_Track.stem.mp4", "Base_Track.stem.mp4", "stems", "Base Track (Stems)", "DJ"),
    )
    con.commit()
    con.close()

    report = DualUSBSyncEngine().sync(
        str(usb_root),
        DualUSBOptions(
            mode=DualUSBSyncMode.ADD_REKORDBOX_TO_ENGINE_USB,
            conversion_options=ConversionOptions(create_backup=False),
        ),
    )
    assert report.success is True
    assert report.tracks_synced == 1
    assert any("Ignored 1 Engine DJ stem track(s)" in w for w in report.warnings)
    assert any("Engine Library/Stems/" in w for w in report.warnings)

    rb_lib = get_adapter(FormatId.REKORDBOX_USB).read(str(usb_root))
    assert len(rb_lib.tracks) == 1
    assert next(iter(rb_lib.tracks.values())).title == "Base Track"
    assert stem_file.read_bytes() == b"STEM_BLOB"


def test_add_rekordbox_to_engine_usb_transfers_real_waveforms(tmp_path: Path) -> None:
    usb_root = tmp_path / "wf_sync_usb"
    a1 = usb_root / "Contents" / "DJ" / "Bass_Track.mp3"
    a2 = usb_root / "Contents" / "DJ" / "High_Track.mp3"
    _create_minimal_mp3(a1, b"BASS")
    _create_minimal_mp3(a2, b"HIGH")

    wf1 = bytes(([255, 60, 20] * 512) + ([15, 15, 15] * 512))
    wf2 = bytes(([15, 15, 15] * 512) + ([30, 170, 255] * 512))

    eng_lib = Library(source_format=FormatId.ENGINE_DJ)
    eng_lib.add_track(
        Track(
            track_id="e1",
            file_path=str(a1),
            title="Bass Track",
            duration_ms=120000.0,
            bpm=126.0,
            extra={"waveform_overview_rgb_b64": base64.b64encode(wf1).decode("ascii")},
        )
    )
    eng_lib.add_track(
        Track(
            track_id="e2",
            file_path=str(a2),
            title="High Track",
            duration_ms=120000.0,
            bpm=126.0,
            extra={"waveform_overview_rgb_b64": base64.b64encode(wf2).decode("ascii")},
        )
    )
    eng_root = usb_root / "Engine Library"
    get_adapter(FormatId.ENGINE_DJ).write(eng_lib, str(eng_root), ConversionOptions(create_backup=False))

    report = DualUSBSyncEngine().sync(
        str(usb_root),
        DualUSBOptions(
            mode=DualUSBSyncMode.ADD_REKORDBOX_TO_ENGINE_USB,
            conversion_options=ConversionOptions(create_backup=False),
        ),
    )
    assert report.success is True
    assert report.tracks_synced == 2

    two_ex_files = sorted((usb_root / "PIONEER" / "USBANLZ").rglob("ANLZ0000.2EX"))
    ext_files = sorted((usb_root / "PIONEER" / "USBANLZ").rglob("ANLZ0000.EXT"))
    assert len(two_ex_files) == 2
    assert len(ext_files) == 2

    pwv6_bodies: list[bytes] = []
    for f2 in two_ex_files:
        raw = f2.read_bytes()
        hlen, flen = struct.unpack_from(">II", raw, 4)
        pos = hlen
        while pos + 12 <= flen:
            tag = raw[pos : pos + 4]
            sh, st = struct.unpack_from(">II", raw, pos + 4)
            body = raw[pos + sh : pos + st]
            if tag == b"PWV6":
                assert len(body) == 1200 * 3
                assert all(0 <= b <= 72 for b in body)
                pwv6_bodies.append(body)
            elif tag == b"PWV7":
                assert all(0 <= b <= 127 for b in body)
            pos += st
    assert len(pwv6_bodies) == 2
    assert pwv6_bodies[0] != pwv6_bodies[1]

    for fe in ext_files:
        raw = fe.read_bytes()
        hlen, flen = struct.unpack_from(">II", raw, 4)
        pos = hlen
        while pos + 12 <= flen:
            tag = raw[pos : pos + 4]
            sh, st = struct.unpack_from(">II", raw, pos + 4)
            body = raw[pos + sh : pos + st]
            if tag == b"PWV4":
                assert len(body) == 1200 * 6
                for i in range(0, len(body), 6):
                    assert all(0 <= body[i + k] <= 127 for k in (0, 2, 3, 4, 5))
            pos += st


def test_dual_usb_sync_preserves_playlist_hierarchy_sibling_and_track_order(tmp_path: Path) -> None:
    """Verify non-alphabetical folder/playlist sibling order and non-sorted track order across all 3 sync modes."""
    src_dir = tmp_path / "src_audio"
    tracks_meta: list[tuple[str, str, Path]] = []
    for i in range(1, 5):
        f = src_dir / f"Artist_{i}" / f"track_{i:02d}.mp3"
        _create_minimal_mp3(f, f"T{i}".encode("ascii"))
        tracks_meta.append((f"id_{i}", f"Title {i:02d}", f))

    def _build_ordered_lib() -> Library:
        root = PlaylistNode(
            name="ROOT",
            is_folder=True,
            children=[
                PlaylistNode(
                    name="Zebra Folder",
                    is_folder=True,
                    children=[
                        PlaylistNode(name="Zulu Set", is_folder=False, track_ids=["id_4", "id_1", "id_3"]),
                        PlaylistNode(name="Alpha Set", is_folder=False, track_ids=["id_2", "id_4"]),
                    ],
                ),
                PlaylistNode(name="Middle Crate", is_folder=False, track_ids=["id_3", "id_2", "id_1", "id_4"]),
                PlaylistNode(
                    name="Alpha Folder",
                    is_folder=True,
                    children=[
                        PlaylistNode(name="Beta Set", is_folder=False, track_ids=["id_1", "id_3"]),
                    ],
                ),
            ],
        )
        lib = Library(source_format=FormatId.DJCU_ARCHIVE, root_playlist=root)
        for tid, title, fpath in tracks_meta:
            lib.add_track(
                Track(
                    track_id=tid,
                    file_path=str(fpath),
                    title=title,
                    artist="Order DJ",
                    album="Order EP",
                    bpm=126.0,
                    duration_ms=180000.0,
                )
            )
        return lib

    def _pl_snapshot(lib: Library) -> list[tuple[str, bool, list[str]]]:
        out: list[tuple[str, bool, list[str]]] = []

        def _walk(node: PlaylistNode, prefix: str) -> None:
            path = f"{prefix}/{node.name}" if prefix else node.name
            out.append((path, node.is_folder, [lib.tracks[tid].title for tid in node.track_ids]))
            for ch in node.children:
                _walk(ch, path)

        for ch in lib.root_playlist.children:
            _walk(ch, "")
        return out

    src_lib = _build_ordered_lib()
    expected = _pl_snapshot(src_lib)
    engine = DualUSBSyncEngine()

    # 1) DUAL_FROM_SOURCE
    usb_dual = tmp_path / "usb_dual"
    r_dual = engine.sync(
        str(usb_dual),
        DualUSBOptions(
            mode=DualUSBSyncMode.DUAL_FROM_SOURCE,
            conversion_options=ConversionOptions(create_backup=False),
        ),
        source_library=src_lib,
    )
    assert r_dual.success is True
    rb_dual = get_adapter(FormatId.REKORDBOX_USB).read(str(usb_dual))
    eng_dual = get_adapter(FormatId.ENGINE_DJ).read(str(usb_dual / "Engine Library"))
    assert _pl_snapshot(rb_dual) == expected
    assert _pl_snapshot(eng_dual) == expected

    # 2) ADD_REKORDBOX_TO_ENGINE_USB (Engine DJ USB -> Rekordbox USB)
    usb_e2r = tmp_path / "usb_eng_to_rb"
    eng_src_lib = _build_ordered_lib()
    for tid, tr in eng_src_lib.tracks.items():
        dst = usb_e2r / "Contents" / Path(tr.file_path).name
        _create_minimal_mp3(dst, tid.encode("ascii"))
        tr.file_path = str(dst)
    get_adapter(FormatId.ENGINE_DJ).write(
        eng_src_lib, str(usb_e2r / "Engine Library"), ConversionOptions(create_backup=False)
    )
    r_e2r = engine.sync(
        str(usb_e2r),
        DualUSBOptions(
            mode=DualUSBSyncMode.ADD_REKORDBOX_TO_ENGINE_USB,
            conversion_options=ConversionOptions(create_backup=False),
        ),
    )
    assert r_e2r.success is True
    rb_e2r = get_adapter(FormatId.REKORDBOX_USB).read(str(usb_e2r))
    assert _pl_snapshot(rb_e2r) == expected

    # 3) ADD_ENGINE_TO_REKORDBOX_USB (Rekordbox USB -> Engine DJ USB)
    usb_r2e = tmp_path / "usb_rb_to_eng"
    rb_src_lib = _build_ordered_lib()
    for tid, tr in rb_src_lib.tracks.items():
        dst = usb_r2e / "Contents" / Path(tr.file_path).name
        _create_minimal_mp3(dst, tid.encode("ascii"))
        tr.file_path = str(dst)
    get_adapter(FormatId.REKORDBOX_USB).write(
        rb_src_lib, str(usb_r2e), ConversionOptions(create_backup=False)
    )
    r_r2e = engine.sync(
        str(usb_r2e),
        DualUSBOptions(
            mode=DualUSBSyncMode.ADD_ENGINE_TO_REKORDBOX_USB,
            conversion_options=ConversionOptions(create_backup=False),
        ),
    )
    assert r_r2e.success is True
    eng_r2e = get_adapter(FormatId.ENGINE_DJ).read(str(usb_r2e / "Engine Library"))
    assert _pl_snapshot(eng_r2e) == expected


