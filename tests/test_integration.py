"""End-to-end integration tests for DJCU2-Win across all 9 formats, Dual USB, MIK, safety, CLI, and GUI."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sqlite3
import struct
import subprocess
import sys
import time
import zipfile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from mutagen.id3 import COMM, GEOB, ID3, TALB, TBPM, TCON, TIT2, TKEY, TPE1, TXXX
from mutagen.mp3 import MP3
import pytest
from PySide6.QtWidgets import QApplication

from djcu2.adapters import get_adapter, list_adapters
from djcu2.adapters.serato import encode_beatgrid, encode_markers2
from djcu2.core.backup import BackupManager
from djcu2.core.demo import create_demo_library
from djcu2.core.engine import ConversionEngine
from djcu2.core.mik import MixedInKeyEnricher
from djcu2.core.model import (
    BeatGrid,
    BeatMarker,
    ConversionOptions,
    CuePoint,
    CueType,
    FormatId,
    Library,
    PathRemapRule,
    PlaylistNode,
    RGBColor,
    Track,
)
from djcu2.core.translate import normalize_key
from djcu2.core.usb import (
    DualUSBOptions,
    DualUSBSyncEngine,
    DualUSBSyncMode,
)
from djcu2.gui.main_window import MainWindow
from djcu2.gui.theme import apply_theme

PROJECT_ROOT = Path(__file__).resolve().parent.parent
BRAIN_ARTIFACT_DIR = Path(
    r"C:\Users\DB Cooper\.gemini\antigravity\brain\ca8738de-0a9e-431d-8f01-d20a9b8fe2fe"
)
USB_BRAIN_ARTIFACT_DIR = Path(
    r"C:\Users\DB Cooper\.gemini\antigravity\brain\4982bbb0-cafe-48c5-b4ca-a3c3c740afbb"
)


def _target_path_for(base_dir: Path, fmt: FormatId, stem: str = "lib") -> Path:
    adapter = get_adapter(fmt)
    if adapter.capabilities.is_directory_target:
        return base_dir / f"{stem}_{fmt.value}"
    ext = adapter.capabilities.default_extension or ".dat"
    if not ext.startswith("."):
        ext = "." + ext
    return base_dir / f"{stem}_{fmt.value}{ext}"


def _create_minimal_mp3(path: Path, payload_tag: bytes = b"\x00") -> Path:
    """Create a minimal valid MP3 (ID3v2 + MPEG-1 Layer III frames) in tmp_path."""
    path.parent.mkdir(parents=True, exist_ok=True)
    id3_header = b"ID3\x03\x00\x00\x00\x00\x00\x00"
    body = (payload_tag * ((413 // len(payload_tag)) + 1))[:413]
    mpeg_frame = b"\xff\xfb\x90\x00" + body
    path.write_bytes(id3_header + mpeg_frame * 4)
    return path


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _process_until(predicate, timeout_s: float = 15.0) -> None:
    app = QApplication.instance()
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if app is not None:
            app.processEvents()
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("Timed out waiting for GUI async worker")


# ---------------------------------------------------------------------------
# 1. Full Cross-Format Conversion Matrix (Demo Library -> All 9 Formats)
# ---------------------------------------------------------------------------


def test_full_cross_format_conversion_matrix(tmp_path: Path) -> None:
    """Convert Demo Library to all 9 formats, read back, and verify fidelity per capabilities."""
    demo = create_demo_library()
    adapters = list_adapters()
    assert len(adapters) == 9
    assert any(a.format_id == FormatId.REKORDBOX_USB for a in adapters)

    demo_playlist_paths = {p for p, _ in demo.root_playlist.iter_playlists()}
    assert demo_playlist_paths == {
        "Club Sets/House",
        "Club Sets/Techno",
        "Bass & Breaks/Drum & Bass",
        "Open Format",
    }

    targets: list[tuple[FormatId, str]] = [
        (fmt, str(_target_path_for(tmp_path / "matrix", fmt))) for fmt in FormatId
    ]

    opts = ConversionOptions(
        key_format="camelot",
        create_backup=False,
        incremental_merge=False,
    )
    report = ConversionEngine().convert_library(demo, targets, opts)

    assert report.total_source_tracks == 12
    assert report.selected_tracks == 12
    assert len(report.results) == 9
    assert all(r.success for r in report.results), [
        (r.target_format.value, r.error) for r in report.results if not r.success
    ]

    for res in report.results:
        fmt = res.target_format
        adapter = get_adapter(fmt)
        caps = adapter.capabilities
        read_back = adapter.read(res.target_path)

        # Tracks & metadata
        assert len(read_back.tracks) == 12, f"{fmt.value} track count mismatch"

        # Nested playlists
        rb_playlists = {p for p, _ in read_back.root_playlist.iter_playlists()}
        assert rb_playlists == demo_playlist_paths, f"{fmt.value} playlists mismatch: {rb_playlists}"

        # Verify representative tracks & capability-scoped features
        t101 = read_back.find_track_by_path(demo.tracks["101"].file_path)
        t102 = read_back.find_track_by_path(demo.tracks["102"].file_path)
        t401 = read_back.find_track_by_path(demo.tracks["401"].file_path)
        assert t101 is not None and t102 is not None and t401 is not None

        assert t101.title == "Midnight Groove (Extended Mix)"
        assert t101.artist == "Velvet Horizon"
        assert t101.bpm == pytest.approx(124.0, abs=0.1)

        if fmt != FormatId.ITUNES_XML:
            assert normalize_key(t101.musical_key, "camelot") == "8A"

        if fmt != FormatId.SERATO:
            # Serato database V2 has no native star-rating TLV field
            assert t101.rating == 5, f"{fmt.value} lost rating"

        if caps.supports_track_colors:
            assert t101.color is not None, f"{fmt.value} lost track color"

        if caps.supports_hot_cues:
            hot_cues = [c for c in t101.cues if c.cue_type == CueType.HOT_CUE]
            assert len(hot_cues) == 4, f"{fmt.value} hot cues mismatch: {hot_cues}"
            assert any(abs(c.position_ms - 31010.0) < 20.0 for c in hot_cues)
            if caps.supports_cue_colors:
                assert any(c.color is not None for c in hot_cues)

        if caps.supports_memory_cues:
            mem_cues = [c for c in t101.cues if c.cue_type == CueType.MEMORY_CUE]
            assert len(mem_cues) == 1, f"{fmt.value} memory cues mismatch"
            assert mem_cues[0].position_ms == pytest.approx(278751.0, abs=20.0)

        if caps.supports_loops:
            loops = [c for c in t101.cues if c.is_loop]
            assert len(loops) == 1, f"{fmt.value} loops mismatch"
            assert loops[0].position_ms == pytest.approx(247783.0, abs=20.0)
            assert loops[0].end_ms is not None
            assert loops[0].end_ms == pytest.approx(255525.0, abs=20.0)

        if caps.supports_dynamic_beatgrid:
            assert t401.beatgrid.is_dynamic, f"{fmt.value} lost dynamic beatgrid on 401"
            if fmt == FormatId.REKORDBOX_USB:
                # Standard Pioneer PQTZ preserves all 3 tempo transitions (98/112/126 BPM)
                assert len(t401.beatgrid.markers) >= 3, f"{fmt.value} expected >= 3 beatgrid anchors"
            else:
                assert len(t401.beatgrid.markers) == 4, f"{fmt.value} expected 4 beatgrid anchors"
            assert t401.beatgrid.markers[1].bpm == pytest.approx(112.0, abs=0.2)
            assert t401.beatgrid.markers[2].bpm == pytest.approx(126.0, abs=0.2)
        elif fmt != FormatId.ITUNES_XML:
            # Non-dynamic formats should still preserve primary beatgrid/BPM
            assert t401.bpm == pytest.approx(98.0, abs=0.5)


# ---------------------------------------------------------------------------
# 2. Real Audio File Test (MP3 + Serato Markers2 + BeatGrid + Mixed In Key)
# ---------------------------------------------------------------------------


def test_real_mp3_serato_and_mik_enrichment_to_targets(tmp_path: Path) -> None:
    """Synthesize MP3 with Serato Markers2 + BeatGrid + MIK tags, enrich, and convert to 5 targets."""
    audio_dir = tmp_path / "audio"
    audio_dir.mkdir(parents=True, exist_ok=True)
    mp3_path = _create_minimal_mp3(audio_dir / "Club_Weapon.mp3")

    serato_cues = [
        CuePoint(500.0, CueType.HOT_CUE, slot=0, name="Intro", color=RGBColor(40, 226, 20)),
        CuePoint(32500.0, CueType.HOT_CUE, slot=1, name="Drop", color=RGBColor(230, 40, 40)),
        CuePoint(
            64500.0,
            CueType.LOOP,
            slot=0,
            end_ms=72500.0,
            name="Build Loop",
            color=RGBColor(0, 210, 220),
            active_loop=True,
        ),
    ]
    serato_grid = BeatGrid(
        markers=[
            BeatMarker(position_ms=500.0, bpm=126.0, beat_number=1),
            BeatMarker(position_ms=32500.0, bpm=128.0, beat_number=1),
        ],
        locked=True,
    )
    track_color = RGBColor(255, 115, 0)

    # Write ID3v2 tags + Serato GEOB frames + Mixed In Key tags onto the real MP3
    mp3_audio = MP3(str(mp3_path))
    tags = ID3()
    tags.add(TIT2(encoding=3, text=["Club Weapon"]))
    tags.add(TPE1(encoding=3, text=["Studio Tester"]))
    tags.add(TALB(encoding=3, text=["Integration EP"]))
    tags.add(TCON(encoding=3, text=["Tech House"]))
    tags.add(TBPM(encoding=3, text=["126"]))
    # Mixed In Key tags: key + energy in COMM and extra cue in TXXX:MIK_CUES
    tags.add(TKEY(encoding=3, text=["Am"]))
    tags.add(COMM(encoding=3, lang="eng", desc="", text=["8A - Energy 7"]))
    tags.add(
        TXXX(
            encoding=3,
            desc="MIK_CUES",
            text=[
                json.dumps(
                    [
                        {
                            "position_ms": 48000.0,
                            "cue_type": "hot_cue",
                            "slot": 4,
                            "name": "MIK Breakdown",
                            "color": "#AA32FF",
                        }
                    ]
                )
            ],
        )
    )
    tags.add(
        GEOB(
            encoding=0,
            mime="application/octet-stream",
            desc="Serato Markers2",
            data=encode_markers2(serato_cues, track_color=track_color, bpm_locked=True),
        )
    )
    tags.add(
        GEOB(
            encoding=0,
            mime="application/octet-stream",
            desc="Serato BeatGrid",
            data=encode_beatgrid(serato_grid),
        )
    )
    mp3_audio.tags = tags
    mp3_audio.save()

    # Build a Serato library pointing to the MP3 (write DB/crate without clobbering tags, or seed DB)
    serato_dir = tmp_path / "_Serato_"
    seed_lib = Library(source_format=FormatId.SERATO)
    seed_track = Track(
        track_id="mp3_1",
        file_path=str(mp3_path),
        title="Club Weapon",
        artist="Studio Tester",
        album="Integration EP",
        genre="Tech House",
        bpm=126.0,
        musical_key="",  # Intentionally blank so MixedInKeyEnricher populates it
        duration_ms=240000.0,
        cues=serato_cues,
        beatgrid=serato_grid,
        color=track_color,
    )
    seed_lib.add_track(seed_track)
    seed_lib.root_playlist = PlaylistNode(
        name="ROOT",
        is_folder=True,
        children=[PlaylistNode(name="MIK Tests", track_ids=["mp3_1"])],
    )
    get_adapter(FormatId.SERATO).write(
        seed_lib, str(serato_dir), ConversionOptions(create_backup=False)
    )

    # Read Serato library back from disk (reads Serato Markers2 + BeatGrid from the MP3)
    read_serato = get_adapter(FormatId.SERATO).read(str(serato_dir))
    loaded_track = read_serato.find_track_by_path(str(mp3_path))
    assert loaded_track is not None
    assert loaded_track.beatgrid.is_dynamic
    assert len(loaded_track.beatgrid.markers) == 2

    # Explicitly test MixedInKeyEnricher directly as well
    direct_track = Track(track_id="check", file_path=str(mp3_path))
    assert MixedInKeyEnricher().enrich_track(direct_track, override_key=True, import_cues=True)
    assert direct_track.musical_key == "8A"
    assert direct_track.energy == 7
    assert any(c.name == "MIK Breakdown" for c in direct_track.cues)

    # Convert from Serato source through ConversionEngine with MIK enrichment enabled
    out_dir = tmp_path / "mik_out"
    target_formats = [
        FormatId.REKORDBOX_XML,
        FormatId.TRAKTOR_NML,
        FormatId.ENGINE_DJ,
        FormatId.VIRTUALDJ,
        FormatId.DJCU_ARCHIVE,
    ]
    targets = [(fmt, str(_target_path_for(out_dir, fmt, "mik"))) for fmt in target_formats]
    opts = ConversionOptions(
        enrich_mixed_in_key=True,
        mik_override_key=True,
        mik_import_cues=True,
        key_format="camelot",
        create_backup=False,
    )
    report = ConversionEngine().convert(FormatId.SERATO, str(serato_dir), targets, opts)

    assert report.mik_enriched_tracks == 1
    assert all(r.success for r in report.results)

    for res in report.results:
        rb = get_adapter(res.target_format).read(res.target_path)
        t = rb.find_track_by_path(str(mp3_path))
        assert t is not None, f"Missing MP3 track in {res.target_format.value}"
        assert normalize_key(t.musical_key, "camelot") == "8A"
        hot = [c for c in t.cues if c.cue_type == CueType.HOT_CUE]
        loops = [c for c in t.cues if c.is_loop]
        assert any(c.name == "Intro" for c in hot)
        assert any(c.name == "Drop" for c in hot)
        assert any(c.name == "MIK Breakdown" for c in hot)
        assert len(loops) == 1
        assert loops[0].end_ms == pytest.approx(72500.0, abs=20.0)
        assert t.beatgrid.is_dynamic

    # Verify Engine DJ m.db SQLite tables exist and have PerformanceData
    eng_db = Path(dict(targets)[FormatId.ENGINE_DJ]) / "Database2" / "m.db"
    assert eng_db.is_file()
    con = sqlite3.connect(str(eng_db))
    try:
        perf_rows = con.execute("SELECT COUNT(*) FROM PerformanceData").fetchone()[0]
        assert perf_rows == 1
    finally:
        con.close()


# ---------------------------------------------------------------------------
# 3. Multi-Target Conversion, Dry-Run, and Incremental Merge
# ---------------------------------------------------------------------------


def test_multi_target_dry_run_and_incremental_merge(tmp_path: Path) -> None:
    """1 source -> 4 targets simultaneously, Dry-Run writes zero files, Incremental Merge preserves existing."""
    demo = create_demo_library()
    src_xml = tmp_path / "source_rekordbox.xml"
    get_adapter(FormatId.REKORDBOX_XML).write(
        demo, str(src_xml), ConversionOptions(create_backup=False)
    )

    # 4 simultaneous targets
    four_formats = [
        FormatId.TRAKTOR_NML,
        FormatId.VIRTUALDJ,
        FormatId.ENGINE_DJ,
        FormatId.DJCU_ARCHIVE,
    ]
    out_dir = tmp_path / "multi_targets"
    targets = [(fmt, str(_target_path_for(out_dir, fmt, "multi"))) for fmt in four_formats]
    backup_dir = tmp_path / "backups"

    # A) Dry-Run must write ZERO files and create ZERO backups
    dry_opts = ConversionOptions(
        selected_playlists=["Club Sets/House"],
        dry_run=True,
        create_backup=True,
        backup_dir=str(backup_dir),
    )
    dry_report = ConversionEngine().convert(FormatId.REKORDBOX_XML, str(src_xml), targets, dry_opts)
    assert dry_report.selected_tracks == 3
    assert all(r.success and r.dry_run and r.tracks_written == 3 for r in dry_report.results)
    assert not out_dir.exists() or list(out_dir.rglob("*")) == []
    assert BackupManager(str(backup_dir)).list_backups() == []

    # B) Seed all 4 targets with an unrelated pre-existing track & playlist
    existing_lib = Library(source_format=FormatId.REKORDBOX_XML)
    existing_track = Track(
        track_id="keep_1",
        file_path=r"C:\Existing\Resident_Warmup.mp3",
        title="Resident Warmup",
        artist="Local DJ",
        bpm=118.0,
        musical_key="4A",
    )
    existing_lib.add_track(existing_track)
    existing_lib.root_playlist = PlaylistNode(
        name="ROOT",
        is_folder=True,
        children=[PlaylistNode(name="Resident Favorites", track_ids=["keep_1"])],
    )
    for fmt, tgt_path in targets:
        get_adapter(fmt).write(
            existing_lib,
            tgt_path,
            ConversionOptions(incremental_merge=False, create_backup=False),
        )

    # C) Incremental Merge of ONLY "Club Sets/House" (3 tracks) into the 4 seeded targets
    merge_opts = ConversionOptions(
        selected_playlists=["Club Sets/House"],
        incremental_merge=True,
        create_backup=True,
        backup_dir=str(backup_dir),
        dry_run=False,
    )
    merge_report = ConversionEngine().convert(
        FormatId.REKORDBOX_XML, str(src_xml), targets, merge_opts
    )
    assert merge_report.selected_tracks == 3
    assert all(r.success and r.backup_path is not None for r in merge_report.results)

    for res in merge_report.results:
        merged = get_adapter(res.target_format).read(res.target_path)
        assert len(merged.tracks) == 4, f"{res.target_format.value} expected 1 existing + 3 merged"
        assert merged.find_track_by_path(r"C:\Existing\Resident_Warmup.mp3") is not None
        assert merged.find_track_by_path(demo.tracks["101"].file_path) is not None
        pl_paths = {p for p, _ in merged.root_playlist.iter_playlists()}
        assert "Resident Favorites" in pl_paths
        assert "Club Sets/House" in pl_paths


# ---------------------------------------------------------------------------
# 4. Safety Guarantees (Source Hash Unchanged, Auto-Backup, Byte-for-Byte Restore)
# ---------------------------------------------------------------------------


def test_safety_source_hash_unchanged_and_backup_restore(tmp_path: Path) -> None:
    """Verify source SHA-256 is untouched and BackupManager restores overwritten targets byte-for-byte."""
    demo = create_demo_library()
    src_xml = tmp_path / "immutable_source.xml"
    get_adapter(FormatId.REKORDBOX_XML).write(
        demo, str(src_xml), ConversionOptions(create_backup=False)
    )
    src_hash_before = _sha256_file(src_xml)

    # Also test a real MP3 read via Serato stays byte-identical
    audio_dir = tmp_path / "safe_audio"
    audio_dir.mkdir()
    mp3_file = _create_minimal_mp3(audio_dir / "Untouched.mp3")
    mp3_hash_before = _sha256_file(mp3_file)

    target_nml = tmp_path / "target_collection.nml"
    original_bytes = b"<?xml version=\"1.0\" encoding=\"UTF-8\"?><NML VERSION=\"19\"><HEAD/><COLLECTION ENTRIES=\"0\"/></NML>"
    target_nml.write_bytes(original_bytes)
    original_target_hash = _sha256_file(target_nml)

    backup_dir = tmp_path / "safety_backups"
    opts = ConversionOptions(
        incremental_merge=False,
        create_backup=True,
        backup_dir=str(backup_dir),
    )
    report = ConversionEngine().convert(
        FormatId.REKORDBOX_XML,
        str(src_xml),
        [(FormatId.TRAKTOR_NML, str(target_nml))],
        opts,
    )
    assert report.results[0].success
    assert _sha256_file(src_xml) == src_hash_before
    assert _sha256_file(mp3_file) == mp3_hash_before
    assert _sha256_file(target_nml) != original_target_hash

    backup_path = report.results[0].backup_path
    assert backup_path is not None

    mgr = BackupManager(str(backup_dir))
    entries = mgr.list_backups()
    assert len(entries) == 1
    assert entries[0].backup_path == backup_path

    # Restore original target byte-for-byte
    mgr.restore_backup(backup_path)
    assert target_nml.read_bytes() == original_bytes
    assert _sha256_file(target_nml) == original_target_hash


# ---------------------------------------------------------------------------
# 5. Cross-Platform Path Remapping & MP3 Cue Offset Compensation
# ---------------------------------------------------------------------------


def test_cross_platform_path_remap_and_cue_offset(tmp_path: Path) -> None:
    """Remap /Users/dj/Music -> D:\\DJMusic and shift cues/beatgrids by +26.0 ms."""
    src_lib = Library(source_format=FormatId.REKORDBOX_XML)
    t = Track(
        track_id="mac_1",
        file_path="/Users/dj/Music/Techno/Berlin_Night.mp3",
        title="Berlin Night",
        artist="Mac DJ",
        bpm=132.0,
        musical_key="6A",
        duration_ms=300000.0,
        cues=[
            CuePoint(1000.0, CueType.HOT_CUE, slot=0, name="Start", color=RGBColor(230, 40, 40)),
            CuePoint(50000.0, CueType.MEMORY_CUE, name="Break", color=RGBColor(0, 210, 220)),
            CuePoint(100000.0, CueType.LOOP, slot=1, end_ms=108000.0, name="Loop"),
        ],
        beatgrid=BeatGrid(markers=[BeatMarker(position_ms=100.0, bpm=132.0)]),
    )
    src_lib.add_track(t)
    src_lib.root_playlist = PlaylistNode(
        name="ROOT",
        is_folder=True,
        children=[PlaylistNode(name="Tour Set", track_ids=["mac_1"])],
    )

    rb_out = tmp_path / "remapped_rb.xml"
    nml_out = tmp_path / "remapped_traktor.nml"
    opts = ConversionOptions(
        cue_offset_ms=26.0,
        path_remaps=[PathRemapRule("/Users/dj/Music", r"D:\DJMusic")],
        create_backup=False,
    )
    report = ConversionEngine().convert_library(
        src_lib,
        [(FormatId.REKORDBOX_XML, str(rb_out)), (FormatId.TRAKTOR_NML, str(nml_out))],
        opts,
    )
    assert all(r.success for r in report.results)

    for fmt, path in [(FormatId.REKORDBOX_XML, rb_out), (FormatId.TRAKTOR_NML, nml_out)]:
        rb = get_adapter(fmt).read(str(path))
        assert len(rb.tracks) == 1
        rt = next(iter(rb.tracks.values()))
        assert rt.file_path == r"D:\DJMusic\Techno\Berlin_Night.mp3"
        hot = next(c for c in rt.cues if c.cue_type == CueType.HOT_CUE)
        mem = next(c for c in rt.cues if c.cue_type == CueType.MEMORY_CUE)
        loop = next(c for c in rt.cues if c.is_loop)
        assert hot.position_ms == pytest.approx(1026.0, abs=1.0)
        assert mem.position_ms == pytest.approx(50026.0, abs=1.0)
        assert loop.position_ms == pytest.approx(100026.0, abs=1.0)
        assert loop.end_ms == pytest.approx(108026.0, abs=1.0)
        assert rt.beatgrid.first_beat_ms == pytest.approx(126.0, abs=1.0)


# ---------------------------------------------------------------------------
# 6. CLI End-to-End Subprocess Tests
# ---------------------------------------------------------------------------


def _run_cli(*cli_args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "djcu2", *cli_args],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_cli_end_to_end_demo_inspect_convert_backups_restore(tmp_path: Path) -> None:
    """Exercise `python -m djcu2` demo, inspect, convert, backups, and restore end-to-end."""
    # 1. demo (summary + export)
    p_demo = _run_cli("demo", "--json")
    assert p_demo.returncode == 0, p_demo.stderr
    demo_summary = json.loads(p_demo.stdout)
    assert demo_summary["tracks"] == 12

    demo_xml = tmp_path / "cli_demo.xml"
    backup_dir = tmp_path / "cli_backups"
    p_demo_export = _run_cli(
        "demo",
        "--to",
        f"rekordbox_xml={demo_xml}",
        "--backup-dir",
        str(backup_dir),
        "--json",
    )
    assert p_demo_export.returncode == 0, p_demo_export.stderr
    assert demo_xml.is_file()

    # 2. inspect
    p_inspect = _run_cli("inspect", "rekordbox_xml", str(demo_xml), "--json")
    assert p_inspect.returncode == 0, p_inspect.stderr
    inspected = json.loads(p_inspect.stdout)
    assert inspected["tracks"] == 12
    assert len(inspected["playlists"]) == 4

    # 3. convert (seed target first so backup is created on overwrite)
    target_djcu = tmp_path / "cli_target.djcu"
    seed_bytes = b"ORIGINAL_SEED_ARCHIVE"
    target_djcu.write_bytes(seed_bytes)

    p_convert = _run_cli(
        "convert",
        "--from",
        "rekordbox_xml",
        "--source",
        str(demo_xml),
        "--to",
        f"djcu_archive={target_djcu}",
        "--playlist",
        "Open Format",
        "--backup-dir",
        str(backup_dir),
        "--json",
    )
    assert p_convert.returncode == 0, p_convert.stderr
    conv_report = json.loads(p_convert.stdout)
    assert conv_report["selected_tracks"] == 3
    assert conv_report["results"][0]["success"] is True
    assert zipfile.is_zipfile(target_djcu)

    # 4. backups
    p_backups = _run_cli("backups", "--backup-dir", str(backup_dir), "--json")
    assert p_backups.returncode == 0, p_backups.stderr
    backups = json.loads(p_backups.stdout)
    assert len(backups) == 1
    backup_snap = backups[0]["backup_path"]

    # 5. restore
    p_restore = _run_cli("restore", backup_snap, "--backup-dir", str(backup_dir))
    assert p_restore.returncode == 0, p_restore.stderr
    assert "Restored backup to:" in p_restore.stdout
    assert target_djcu.read_bytes() == seed_bytes


# ---------------------------------------------------------------------------
# 7. GUI Smoke & Visual Verification (1280x820 + Multi-Target Conversion)
# ---------------------------------------------------------------------------


def test_gui_mainwindow_demo_multi_target_and_screenshot(tmp_path: Path) -> None:
    """Launch MainWindow at 1280x820, load demo, run multi-target conversion, capture screenshot."""
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    apply_theme(app)

    win = MainWindow(backup_dir=str(tmp_path / "gui_backups"), auto_detect=False)
    win.show_report_dialog_on_complete = False
    try:
        assert win.width() == 1280
        assert win.height() == 820

        win.load_demo_library()
        assert win.track_table.rowCount() == 12

        # Select a dynamic-beatgrid track for rich Cue & Beatgrid Inspector display
        for row in range(win.track_table.rowCount()):
            if "Golden Era to Club" in win.track_table.item(row, 0).text():
                win.track_table.selectRow(row)
                break
        app.processEvents()
        assert "Dynamic Grid" in win.inspector_grid_badge.text()

        # Configure 4 simultaneous targets into tmp_path
        gui_out = tmp_path / "gui_exports"
        chosen = [
            FormatId.REKORDBOX_XML,
            FormatId.TRAKTOR_NML,
            FormatId.ENGINE_DJ,
            FormatId.DJCU_ARCHIVE,
        ]
        target_paths: dict[FormatId, Path] = {}
        for fmt, card in win.target_cards.items():
            if fmt in chosen:
                p = _target_path_for(gui_out, fmt, "gui")
                card.set_target_path(str(p))
                card.set_selected(True)
                target_paths[fmt] = p
            else:
                card.set_selected(False)

        win.show()
        app.processEvents()

        win.convert_btn.click()
        _process_until(lambda: win.last_report is not None)

        report = win.last_report
        assert report is not None
        assert len(report.results) == 4
        assert all(r.success for r in report.results)
        for p in target_paths.values():
            assert p.exists(), f"GUI multi-target missing output {p}"

        app.processEvents()
        pixmap = win.grab()
        assert not pixmap.isNull()
        assert pixmap.width() == 1280
        assert pixmap.height() == 820

        local_shot = tmp_path / "gui_verified_multi_target.png"
        assert pixmap.save(str(local_shot), "PNG")
        assert local_shot.stat().st_size > 10_000

        if BRAIN_ARTIFACT_DIR.parent.exists():
            BRAIN_ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)
            brain_shot = BRAIN_ARTIFACT_DIR / "gui_verified_multi_target.png"
            if app.platformName() == "offscreen" and sys.platform == "win32":
                # Render crisp native Windows fonts without flashing a window
                script = (
                    "import tempfile, time\n"
                    "from pathlib import Path\n"
                    "from PySide6.QtCore import Qt\n"
                    "from PySide6.QtWidgets import QApplication\n"
                    "from djcu2.core.model import FormatId\n"
                    "from djcu2.gui.main_window import MainWindow\n"
                    "from djcu2.gui.theme import apply_theme\n"
                    "app = QApplication([])\n"
                    "apply_theme(app)\n"
                    "with tempfile.TemporaryDirectory() as td:\n"
                    "    tp = Path(td)\n"
                    "    win = MainWindow(backup_dir=str(tp / 'bak'), auto_detect=False)\n"
                    "    win.show_report_dialog_on_complete = False\n"
                    "    win.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)\n"
                    "    win.load_demo_library()\n"
                    "    for r in range(win.track_table.rowCount()):\n"
                    "        if 'Golden Era to Club' in win.track_table.item(r, 0).text():\n"
                    "            win.track_table.selectRow(r)\n"
                    "            break\n"
                    "    for fmt, card in win.target_cards.items():\n"
                    "        if fmt in (FormatId.REKORDBOX_XML, FormatId.TRAKTOR_NML, FormatId.ENGINE_DJ, FormatId.DJCU_ARCHIVE):\n"
                    "            ext = card.adapter.capabilities.default_extension or ''\n"
                    "            p = tp / fmt.value if card.adapter.capabilities.is_directory_target else tp / f'{fmt.value}{ext}'\n"
                    "            card.set_target_path(str(p))\n"
                    "            card.set_selected(True)\n"
                    "        else:\n"
                    "            card.set_selected(False)\n"
                    "    win.show()\n"
                    "    app.processEvents()\n"
                    "    win.convert_btn.click()\n"
                    "    dl = time.monotonic() + 15.0\n"
                    "    while time.monotonic() < dl and win.last_report is None:\n"
                    "        app.processEvents()\n"
                    "        time.sleep(0.02)\n"
                    "    app.processEvents()\n"
                    f"    assert win.grab().save({str(brain_shot)!r}, 'PNG')\n"
                    "    win.close()\n"
                )
                env = {k: v for k, v in os.environ.items() if k != "QT_QPA_PLATFORM"}
                proc = subprocess.run(
                    [sys.executable, "-c", script],
                    cwd=str(PROJECT_ROOT),
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                assert proc.returncode == 0, proc.stderr
            else:
                assert pixmap.save(str(brain_shot), "PNG")
            assert brain_shot.is_file()
    finally:
        win.close()
        app.processEvents()


# ---------------------------------------------------------------------------
# 8. Dual Rekordbox + Engine DJ USB End-to-End Integration Tests
# ---------------------------------------------------------------------------


def _build_dual_usb_mp3_library(src_dir: Path) -> Library:
    """Create a 2-track Library backed by real tagged MP3 files with dynamic beatgrids, cues, loops."""
    src_dir.mkdir(parents=True, exist_ok=True)
    mp3_1 = _create_minimal_mp3(src_dir / "Solaris_Sunset_Drive.mp3", b"SOLARIS_1")
    mp3_2 = _create_minimal_mp3(src_dir / "Apex_Transition_Weapon.mp3", b"APEX_2")

    for mp3_path, title, artist, album, genre, bpm_txt, key_txt in [
        (mp3_1, "Sunset Drive", "Solaris Crew", "Coastline EP", "House", "124", "8A"),
        (mp3_2, "Transition Weapon", "Apex Twin", "Club Tools", "Techno", "120", "5A"),
    ]:
        audio = MP3(str(mp3_path))
        tags = ID3()
        tags.add(TIT2(encoding=3, text=[title]))
        tags.add(TPE1(encoding=3, text=[artist]))
        tags.add(TALB(encoding=3, text=[album]))
        tags.add(TCON(encoding=3, text=[genre]))
        tags.add(TBPM(encoding=3, text=[bpm_txt]))
        tags.add(TKEY(encoding=3, text=[key_txt]))
        audio.tags = tags
        audio.save()

    t1 = Track(
        track_id="u1",
        file_path=str(mp3_1),
        title="Sunset Drive",
        artist="Solaris Crew",
        album="Coastline EP",
        genre="House",
        bpm=124.0,
        musical_key="8A",
        duration_ms=240000.0,
        sample_rate=44100,
        bitrate=320,
        file_size=mp3_1.stat().st_size,
        rating=5,
        play_count=12,
        color=RGBColor(0, 210, 220),
        cues=[
            CuePoint(1000.0, CueType.HOT_CUE, slot=0, name="Intro", color=RGBColor(40, 226, 20)),
            CuePoint(32000.0, CueType.HOT_CUE, slot=1, name="Drop", color=RGBColor(230, 40, 40)),
            CuePoint(128000.0, CueType.MEMORY_CUE, name="Break", color=RGBColor(255, 200, 0)),
            CuePoint(
                192000.0,
                CueType.LOOP,
                slot=2,
                end_ms=200000.0,
                name="Outro Loop",
                color=RGBColor(48, 90, 255),
                active_loop=True,
            ),
        ],
        beatgrid=BeatGrid(
            markers=[BeatMarker(position_ms=100.0, bpm=124.0, beat_number=1)],
            locked=True,
        ),
    )
    t2 = Track(
        track_id="u2",
        file_path=str(mp3_2),
        title="Transition Weapon",
        artist="Apex Twin",
        album="Club Tools",
        genre="Techno",
        bpm=120.0,
        musical_key="5A",
        duration_ms=270000.0,
        sample_rate=44100,
        bitrate=320,
        file_size=mp3_2.stat().st_size,
        rating=4,
        play_count=7,
        color=RGBColor(255, 115, 0),
        cues=[
            CuePoint(500.0, CueType.HOT_CUE, slot=0, name="Start", color=RGBColor(40, 226, 20)),
            CuePoint(64000.0, CueType.HOT_CUE, slot=3, name="Tempo Shift", color=RGBColor(170, 50, 255)),
            CuePoint(
                96000.0,
                CueType.LOOP,
                slot=0,
                end_ms=104000.0,
                name="Mid Loop",
                color=RGBColor(0, 210, 220),
            ),
        ],
        beatgrid=BeatGrid(
            markers=[
                BeatMarker(position_ms=500.0, bpm=120.0, beat_number=1),
                BeatMarker(position_ms=60500.0, bpm=128.0, beat_number=1),
                BeatMarker(position_ms=120500.0, bpm=134.0, beat_number=1),
            ],
            locked=False,
        ),
    )

    root = PlaylistNode(
        name="ROOT",
        is_folder=True,
        children=[
            PlaylistNode(
                name="Club Sets",
                is_folder=True,
                children=[PlaylistNode(name="Peak Hour", track_ids=["u1", "u2"])],
            ),
            PlaylistNode(name="Warmup", track_ids=["u1"]),
        ],
    )
    lib = Library(source_format=FormatId.REKORDBOX_XML, root_playlist=root)
    lib.add_track(t1)
    lib.add_track(t2)
    return lib


def _assert_dual_usb_libraries_match(
    usb_root: Path,
    expected_playlists: set[str],
) -> None:
    """Read back both RekordboxUSBAdapter and EngineDJAdapter and verify identical fidelity."""
    rb_lib = get_adapter(FormatId.REKORDBOX_USB).read(str(usb_root))
    eng_lib = get_adapter(FormatId.ENGINE_DJ).read(str(usb_root / "Engine Library"))

    assert len(rb_lib.tracks) == 2
    assert len(eng_lib.tracks) == 2

    rb_paths = sorted(t.canonical_path_key() for t in rb_lib.tracks.values())
    eng_paths = sorted(t.canonical_path_key() for t in eng_lib.tracks.values())
    assert rb_paths == eng_paths
    contents_root = (usb_root / "Contents").resolve()
    for lib in (rb_lib, eng_lib):
        for t in lib.tracks.values():
            fp = Path(t.file_path)
            assert fp.is_file(), f"Resolved shared audio path does not exist: {fp}"
            assert contents_root in fp.resolve().parents

    rb_playlists = {p for p, _ in rb_lib.root_playlist.iter_playlists()}
    eng_playlists = {p for p, _ in eng_lib.root_playlist.iter_playlists()}
    assert rb_playlists == expected_playlists
    assert eng_playlists == expected_playlists

    for label, lib in [("rekordbox_usb", rb_lib), ("engine_dj", eng_lib)]:
        by_title = {t.title: t for t in lib.tracks.values()}
        assert set(by_title.keys()) == {"Sunset Drive", "Transition Weapon"}, label

        t1 = by_title["Sunset Drive"]
        t2 = by_title["Transition Weapon"]

        assert normalize_key(t1.musical_key, "camelot") == "8A"
        assert normalize_key(t2.musical_key, "camelot") == "5A"

        t1_hot = [c for c in t1.cues if c.cue_type == CueType.HOT_CUE]
        t1_loops = [c for c in t1.cues if c.is_loop]
        assert len(t1_hot) == 2, f"{label} t1 hot cues: {t1_hot}"
        assert any(abs(c.position_ms - 32000.0) < 20.0 and c.name == "Drop" for c in t1_hot)
        assert len(t1_loops) == 1, f"{label} t1 loops: {t1_loops}"
        assert t1_loops[0].position_ms == pytest.approx(192000.0, abs=20.0)
        assert t1_loops[0].end_ms == pytest.approx(200000.0, abs=20.0)

        t2_hot = [c for c in t2.cues if c.cue_type == CueType.HOT_CUE]
        t2_loops = [c for c in t2.cues if c.is_loop]
        assert len(t2_hot) == 2, f"{label} t2 hot cues: {t2_hot}"
        assert any(abs(c.position_ms - 64000.0) < 20.0 and c.name == "Tempo Shift" for c in t2_hot)
        assert len(t2_loops) == 1
        assert t2_loops[0].position_ms == pytest.approx(96000.0, abs=20.0)
        assert t2_loops[0].end_ms == pytest.approx(104000.0, abs=20.0)

        assert t2.beatgrid.is_dynamic, f"{label} lost dynamic beatgrid"
        assert len(t2.beatgrid.markers) == 3, f"{label} beatgrid markers: {t2.beatgrid.markers}"
        assert t2.beatgrid.markers[0].bpm == pytest.approx(120.0, abs=0.2)
        assert t2.beatgrid.markers[1].bpm == pytest.approx(128.0, abs=0.2)
        assert t2.beatgrid.markers[2].bpm == pytest.approx(134.0, abs=0.2)


def test_dual_usb_from_source_single_copy_roundtrip_and_incremental_resync(
    tmp_path: Path,
) -> None:
    """DUAL_FROM_SOURCE writes single shared audio copy, valid DBs/ANLZ/manifest, and skips on re-sync."""
    src_lib = _build_dual_usb_mp3_library(tmp_path / "source_mp3s")
    usb_root = tmp_path / "dual_usb"
    backup_dir = tmp_path / "usb_backups"

    engine = DualUSBSyncEngine()
    opts = DualUSBOptions(
        mode=DualUSBSyncMode.DUAL_FROM_SOURCE,
        audio_subdir="Contents",
        copy_audio_files=True,
        verify_audio_hash=True,
        conversion_options=ConversionOptions(
            key_format="camelot",
            create_backup=True,
            backup_dir=str(backup_dir),
            dry_run=False,
        ),
    )

    report = engine.sync(str(usb_root), opts, source_library=src_lib)
    assert report.success is True, report.error
    assert report.tracks_synced == 2
    assert report.audio_files_copied == 2
    assert report.audio_files_skipped_existing == 0
    assert report.audio_files_missing == 0
    assert report.bytes_copied > 0
    assert report.bytes_saved_by_sharing == report.bytes_copied
    assert report.rekordbox_result is not None and report.rekordbox_result.success
    assert report.engine_result is not None and report.engine_result.success

    # Verify all required Dual USB artifacts exist on disk
    assert (usb_root / "PIONEER" / "rekordbox" / "export.pdb").is_file()
    assert (usb_root / "PIONEER" / "rekordbox" / "rekordbox.xml").is_file()
    assert (usb_root / "PIONEER" / "DEVSETTING.DAT").is_file()
    assert list((usb_root / "PIONEER" / "USBANLZ").rglob("ANLZ0000.DAT"))
    assert list((usb_root / "PIONEER" / "USBANLZ").rglob("ANLZ0000.EXT"))
    assert (usb_root / "Engine Library" / "Database2" / "m.db").is_file()
    manifest_file = usb_root / "DJCU2_USB_MANIFEST.json"
    assert manifest_file.is_file()
    manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    assert manifest["tracks_synced"] == 2
    assert len(manifest["audio_files"]) == 2

    # Zero audio duplication: exactly 2 MP3s on entire USB, both under Contents/
    usb_mp3s = list(usb_root.rglob("*.mp3"))
    assert len(usb_mp3s) == 2
    assert all((usb_root / "Contents").resolve() in p.resolve().parents for p in usb_mp3s)

    # Read back via BOTH adapters and verify full fidelity
    _assert_dual_usb_libraries_match(usb_root, {"Club Sets/Peak Hour", "Warmup"})

    # Incremental re-sync skips already-copied audio cleanly
    resync_report = engine.sync(str(usb_root), opts, source_library=src_lib)
    assert resync_report.success is True, resync_report.error
    assert resync_report.audio_files_copied == 0
    assert resync_report.audio_files_skipped_existing == 2
    assert len(list(usb_root.rglob("*.mp3"))) == 2


def test_dual_usb_add_engine_to_rekordbox_and_add_rekordbox_to_engine(
    tmp_path: Path,
) -> None:
    """Verify both in-place add modes keep existing DB SHA-256 identical with zero audio duplication."""
    # A) ADD_ENGINE_TO_REKORDBOX_USB
    rb_usb = tmp_path / "existing_rb_usb"
    seed_rb_lib = _build_dual_usb_mp3_library(rb_usb / "Contents" / "Seeded")
    get_adapter(FormatId.REKORDBOX_USB).write(
        seed_rb_lib,
        str(rb_usb),
        ConversionOptions(create_backup=False, key_format="camelot"),
    )
    pdb_path = rb_usb / "PIONEER" / "rekordbox" / "export.pdb"
    assert pdb_path.is_file()
    pdb_hash_before = _sha256_file(pdb_path)

    add_eng_report = DualUSBSyncEngine().sync(
        str(rb_usb),
        DualUSBOptions(
            mode=DualUSBSyncMode.ADD_ENGINE_TO_REKORDBOX_USB,
            conversion_options=ConversionOptions(create_backup=False, key_format="camelot"),
        ),
    )
    assert add_eng_report.success is True, add_eng_report.error
    assert add_eng_report.rekordbox_result is None
    assert add_eng_report.engine_result is not None and add_eng_report.engine_result.success
    assert add_eng_report.audio_files_copied == 0
    assert add_eng_report.audio_files_in_place == 2
    assert _sha256_file(pdb_path) == pdb_hash_before
    assert len(list(rb_usb.rglob("*.mp3"))) == 2

    mdb_a = rb_usb / "Engine Library" / "Database2" / "m.db"
    assert mdb_a.is_file()
    con = sqlite3.connect(str(mdb_a))
    try:
        stored_paths = [r[0] for r in con.execute("SELECT path FROM Track").fetchall()]
    finally:
        con.close()
    assert len(stored_paths) == 2
    assert all(p.startswith("../Contents/") for p in stored_paths), stored_paths
    _assert_dual_usb_libraries_match(rb_usb, {"Club Sets/Peak Hour", "Warmup"})

    # B) ADD_REKORDBOX_TO_ENGINE_USB
    eng_usb = tmp_path / "existing_eng_usb"
    seed_eng_lib = _build_dual_usb_mp3_library(eng_usb / "Contents" / "Seeded")
    get_adapter(FormatId.ENGINE_DJ).write(
        seed_eng_lib,
        str(eng_usb / "Engine Library"),
        ConversionOptions(create_backup=False, key_format="camelot"),
    )
    mdb_b = eng_usb / "Engine Library" / "Database2" / "m.db"
    assert mdb_b.is_file()
    mdb_hash_before = _sha256_file(mdb_b)

    add_rb_report = DualUSBSyncEngine().sync(
        str(eng_usb),
        DualUSBOptions(
            mode=DualUSBSyncMode.ADD_REKORDBOX_TO_ENGINE_USB,
            conversion_options=ConversionOptions(create_backup=False, key_format="camelot"),
        ),
    )
    assert add_rb_report.success is True, add_rb_report.error
    assert add_rb_report.engine_result is None
    assert add_rb_report.rekordbox_result is not None and add_rb_report.rekordbox_result.success
    assert add_rb_report.audio_files_copied == 0
    assert add_rb_report.audio_files_in_place == 2
    assert _sha256_file(mdb_b) == mdb_hash_before
    assert len(list(eng_usb.rglob("*.mp3"))) == 2
    assert (eng_usb / "PIONEER" / "rekordbox" / "export.pdb").is_file()
    _assert_dual_usb_libraries_match(eng_usb, {"Club Sets/Peak Hour", "Warmup"})


def test_cli_usb_inspect_dry_run_and_sync_end_to_end(tmp_path: Path) -> None:
    """Exercise `python -m djcu2 usb inspect`, `usb sync --dry-run`, and `usb sync` end-to-end."""
    src_lib = _build_dual_usb_mp3_library(tmp_path / "cli_usb_src")
    src_xml = tmp_path / "cli_usb_source.xml"
    get_adapter(FormatId.REKORDBOX_XML).write(
        src_lib, str(src_xml), ConversionOptions(create_backup=False)
    )

    usb_root = tmp_path / "cli_usb_target"
    usb_root.mkdir()
    backup_dir = tmp_path / "cli_usb_backups"

    p_pre = _run_cli("usb", "inspect", str(usb_root), "--json")
    assert p_pre.returncode == 0, p_pre.stderr
    pre_info = json.loads(p_pre.stdout)
    assert pre_info["has_rekordbox"] is False
    assert pre_info["has_engine_dj"] is False

    p_dry = _run_cli(
        "usb",
        "sync",
        str(usb_root),
        "--from",
        "rekordbox_xml",
        "--source",
        str(src_xml),
        "--dry-run",
        "--no-backup",
        "--json",
    )
    assert p_dry.returncode == 0, p_dry.stderr
    dry_report = json.loads(p_dry.stdout)
    assert dry_report["success"] is True
    assert dry_report["dry_run"] is True
    assert dry_report["tracks_synced"] == 2
    assert dry_report["audio_files_copied"] == 2
    assert not (usb_root / "PIONEER").exists()
    assert not (usb_root / "Engine Library").exists()
    assert not (usb_root / "Contents").exists()

    p_sync = _run_cli(
        "usb",
        "sync",
        str(usb_root),
        "--from",
        "rekordbox_xml",
        "--source",
        str(src_xml),
        "--backup-dir",
        str(backup_dir),
        "--json",
    )
    assert p_sync.returncode == 0, p_sync.stderr
    sync_report = json.loads(p_sync.stdout)
    assert sync_report["success"] is True
    assert sync_report["dry_run"] is False
    assert sync_report["tracks_synced"] == 2
    assert sync_report["audio_files_copied"] == 2
    assert (usb_root / "PIONEER" / "rekordbox" / "export.pdb").is_file()
    assert (usb_root / "Engine Library" / "Database2" / "m.db").is_file()
    assert (usb_root / "DJCU2_USB_MANIFEST.json").is_file()
    assert len(list(usb_root.rglob("*.mp3"))) == 2

    p_post = _run_cli("usb", "inspect", str(usb_root), "--json")
    assert p_post.returncode == 0, p_post.stderr
    post_info = json.loads(p_post.stdout)
    assert post_info["has_rekordbox"] is True
    assert post_info["has_engine_dj"] is True


def test_gui_mainwindow_dual_usb_tab_sync_and_screenshot(tmp_path: Path) -> None:
    """Launch MainWindow (1280x820), switch to Dual USB tab, sync real MP3s, capture verified PNG."""
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    apply_theme(app)

    src_lib = _build_dual_usb_mp3_library(tmp_path / "gui_usb_src")
    usb_root = tmp_path / "gui_dual_usb_stick"
    usb_root.mkdir()

    win = MainWindow(backup_dir=str(tmp_path / "gui_usb_backups"), auto_detect=False)
    win.show_report_dialog_on_complete = False
    win.dual_usb_panel.show_report_dialog_on_complete = False
    try:
        assert win.width() == 1280
        assert win.height() == 820

        win.set_library(src_lib)
        win.mode_tabs.setCurrentIndex(1)
        panel = win.dual_usb_panel
        panel.set_target_path(str(usb_root))
        panel.verify_hash_chk.setChecked(True)
        win.show()
        app.processEvents()

        panel.sync_btn.click()
        _process_until(lambda: panel.last_report is not None)

        report = panel.last_report
        assert report is not None
        assert report.success is True, report.error
        assert report.tracks_synced == 2
        assert report.audio_files_copied == 2
        assert (usb_root / "PIONEER" / "rekordbox" / "export.pdb").is_file()
        assert (usb_root / "Engine Library" / "Database2" / "m.db").is_file()
        assert (usb_root / "DJCU2_USB_MANIFEST.json").is_file()
        assert panel.rekordbox_badge.text() == "Rekordbox USB: Found"
        assert panel.engine_badge.text() == "Engine DJ: Found"
        assert panel.last_sync_status_badge.text() == "SYNCED OK"

        app.processEvents()
        pixmap = win.grab()
        assert not pixmap.isNull()
        assert pixmap.width() == 1280
        assert pixmap.height() == 820

        local_shot = tmp_path / "gui_verified_dual_usb.png"
        assert pixmap.save(str(local_shot), "PNG")
        assert local_shot.stat().st_size > 10_000

        if USB_BRAIN_ARTIFACT_DIR.parent.exists():
            USB_BRAIN_ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)
            brain_shot = USB_BRAIN_ARTIFACT_DIR / "gui_verified_dual_usb.png"
            if app.platformName() == "offscreen" and sys.platform == "win32":
                script = (
                    "import tempfile, time\n"
                    "from pathlib import Path\n"
                    "from PySide6.QtCore import Qt\n"
                    "from PySide6.QtWidgets import QApplication\n"
                    "from djcu2.core.model import (\n"
                    "    BeatGrid, BeatMarker, CuePoint, CueType, FormatId, Library, PlaylistNode, RGBColor, Track\n"
                    ")\n"
                    "from djcu2.gui.main_window import MainWindow\n"
                    "from djcu2.gui.theme import apply_theme\n"
                    "app = QApplication([])\n"
                    "apply_theme(app)\n"
                    "def mk_mp3(p, tag):\n"
                    "    p.parent.mkdir(parents=True, exist_ok=True)\n"
                    "    body = (tag * ((413 // len(tag)) + 1))[:413]\n"
                    "    p.write_bytes(b'ID3\\x03\\x00\\x00\\x00\\x00\\x00\\x00' + (b'\\xff\\xfb\\x90\\x00' + body) * 4)\n"
                    "    return p\n"
                    "with tempfile.TemporaryDirectory() as td:\n"
                    "    tp = Path(td)\n"
                    "    m1 = mk_mp3(tp / 'src' / 'Solaris_Sunset_Drive.mp3', b'SOLARIS_1')\n"
                    "    m2 = mk_mp3(tp / 'src' / 'Apex_Transition_Weapon.mp3', b'APEX_2')\n"
                    "    lib = Library(\n"
                    "        source_format=FormatId.REKORDBOX_XML,\n"
                    "        root_playlist=PlaylistNode(name='ROOT', is_folder=True, children=[\n"
                    "            PlaylistNode(name='Club Sets', is_folder=True, children=[PlaylistNode(name='Peak Hour', track_ids=['u1', 'u2'])]),\n"
                    "            PlaylistNode(name='Warmup', track_ids=['u1']),\n"
                    "        ]),\n"
                    "    )\n"
                    "    lib.add_track(Track(track_id='u1', file_path=str(m1), title='Sunset Drive', artist='Solaris Crew', album='Coastline EP', genre='House', bpm=124.0, musical_key='8A', duration_ms=240000.0, file_size=m1.stat().st_size, cues=[CuePoint(1000.0, CueType.HOT_CUE, slot=0, name='Intro')], beatgrid=BeatGrid(markers=[BeatMarker(100.0, 124.0)])))\n"
                    "    lib.add_track(Track(track_id='u2', file_path=str(m2), title='Transition Weapon', artist='Apex Twin', album='Club Tools', genre='Techno', bpm=120.0, musical_key='5A', duration_ms=270000.0, file_size=m2.stat().st_size, cues=[CuePoint(500.0, CueType.HOT_CUE, slot=0, name='Start')], beatgrid=BeatGrid(markers=[BeatMarker(500.0, 120.0), BeatMarker(60500.0, 128.0)])))\n"
                    "    usb = tp / 'usb'\n"
                    "    usb.mkdir()\n"
                    "    win = MainWindow(backup_dir=str(tp / 'bak'), auto_detect=False)\n"
                    "    win.show_report_dialog_on_complete = False\n"
                    "    win.dual_usb_panel.show_report_dialog_on_complete = False\n"
                    "    win.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)\n"
                    "    win.set_library(lib)\n"
                    "    win.mode_tabs.setCurrentIndex(1)\n"
                    "    win.dual_usb_panel.set_target_path(str(usb))\n"
                    "    win.dual_usb_panel.verify_hash_chk.setChecked(True)\n"
                    "    win.show()\n"
                    "    app.processEvents()\n"
                    "    win.dual_usb_panel.sync_btn.click()\n"
                    "    dl = time.monotonic() + 15.0\n"
                    "    while time.monotonic() < dl and win.dual_usb_panel.last_report is None:\n"
                    "        app.processEvents()\n"
                    "        time.sleep(0.02)\n"
                    "    app.processEvents()\n"
                    "    assert win.dual_usb_panel.last_report is not None and win.dual_usb_panel.last_report.success\n"
                    f"    assert win.grab().save({str(brain_shot)!r}, 'PNG')\n"
                    "    win.close()\n"
                )
                env = {k: v for k, v in os.environ.items() if k != "QT_QPA_PLATFORM"}
                proc = subprocess.run(
                    [sys.executable, "-c", script],
                    cwd=str(PROJECT_ROOT),
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                assert proc.returncode == 0, proc.stderr
            else:
                assert pixmap.save(str(brain_shot), "PNG")
            assert brain_shot.is_file()
    finally:
        win.close()
        app.processEvents()


# ---------------------------------------------------------------------------
# 9. Cross-Format Playlist Hierarchy, Sibling Order & Track Order Parity
# ---------------------------------------------------------------------------


def _flatten_playlist_signature(lib: Library) -> list[tuple[str, bool, list[str]]]:
    """Return pre-order list of (slash_path, is_folder, [canonical_track_path, ...])."""
    out: list[tuple[str, bool, list[str]]] = []

    def _walk(node: PlaylistNode, prefix: str, is_root: bool) -> None:
        if is_root and node.is_folder and node.name.upper() == "ROOT":
            for child in node.children:
                _walk(child, "", False)
            return
        cur_path = f"{prefix}/{node.name}" if prefix else node.name
        track_keys = [
            lib.tracks[tid].canonical_path_key()
            for tid in node.track_ids
            if tid in lib.tracks
        ]
        out.append((cur_path, bool(node.is_folder), track_keys))
        for child in node.children:
            _walk(child, cur_path, False)

    _walk(lib.root_playlist, "", True)
    return out


def test_cross_format_playlist_hierarchy_sibling_and_track_order_parity(
    tmp_path: Path,
) -> None:
    """Chained conversion across all 9 formats preserves exact folder hierarchy,
    non-alphabetical sibling order, and non-sorted track order at every hop.
    """
    audio_dir = tmp_path / "audio_parity"
    specs = [
        ("90", "Zebra_Opener.mp3", "Zebra Opener", "Artist Z"),
        ("12", "Alpha_Groove.mp3", "Alpha Groove", "Artist A"),
        ("55", "Mango_Break.mp3", "Mango Break", "Artist M"),
        ("3", "Bravo_Tool.mp3", "Bravo Tool", "Artist B"),
        ("77", "Echo_Dub.mp3", "Echo Dub", "Artist E"),
        ("41", "Delta_Closer.mp3", "Delta Closer", "Artist D"),
    ]
    src_lib = Library(source_format=FormatId.ENGINE_DJ)
    for tid, fname, title, artist in specs:
        mp3_path = _create_minimal_mp3(audio_dir / fname, tid.encode("ascii"))
        src_lib.add_track(
            Track(
                track_id=tid,
                file_path=str(mp3_path),
                title=title,
                artist=artist,
                bpm=124.0,
                musical_key="8A",
                duration_ms=210000.0,
                file_size=mp3_path.stat().st_size,
            )
        )

    # Non-alphabetical folders & sibling playlists, non-ID-sorted / non-title-sorted track lists
    src_lib.root_playlist = PlaylistNode(
        name="ROOT",
        is_folder=True,
        children=[
            PlaylistNode(
                name="Zebra Sets",
                is_folder=True,
                children=[
                    PlaylistNode(name="Warmup Late", track_ids=["55", "12", "90"]),
                    PlaylistNode(
                        name="Mainstage",
                        is_folder=True,
                        children=[
                            PlaylistNode(name="Peak B", track_ids=["77", "3", "41", "12"]),
                            PlaylistNode(name="Peak A", track_ids=["41", "90"]),
                        ],
                    ),
                    PlaylistNode(name="Afterhours", track_ids=["3", "55"]),
                ],
            ),
            PlaylistNode(name="Alpha Opener", track_ids=["90", "41", "3", "77", "12", "55"]),
            PlaylistNode(name="Middle Crates", track_ids=["12", "77"]),
        ],
    )

    expected_sig = _flatten_playlist_signature(src_lib)

    chain: list[FormatId] = [
        FormatId.ENGINE_DJ,
        FormatId.REKORDBOX_USB,
        FormatId.REKORDBOX_XML,
        FormatId.TRAKTOR_NML,
        FormatId.SERATO,
        FormatId.VIRTUALDJ,
        FormatId.DJAY_PRO,
        FormatId.ITUNES_XML,
        FormatId.DJCU_ARCHIVE,
        FormatId.ENGINE_DJ,
    ]

    opts = ConversionOptions(
        key_format="camelot",
        create_backup=False,
        incremental_merge=False,
    )
    engine = ConversionEngine()
    current_lib = src_lib
    chain_dir = tmp_path / "chain"

    for hop_idx, fmt in enumerate(chain):
        target_path = str(_target_path_for(chain_dir, fmt, f"hop{hop_idx}"))
        report = engine.convert_library(current_lib, [(fmt, target_path)], opts)
        assert report.results and report.results[0].success, (
            f"Hop {hop_idx} ({fmt.value}) write failed: "
            f"{report.results[0].error if report.results else 'no result'}"
        )
        read_back = get_adapter(fmt).read(report.results[0].target_path)
        actual_sig = _flatten_playlist_signature(read_back)
        assert actual_sig == expected_sig, (
            f"Playlist parity mismatch after hop {hop_idx} ({fmt.value}):\n"
            f"expected={expected_sig}\nactual={actual_sig}"
        )
        current_lib = read_back

    # Also verify incremental merge preserves incoming sibling & track order across formats
    merge_src = Library(source_format=FormatId.ENGINE_DJ)
    for tid, fname, title, artist in specs:
        merge_src.add_track(copy_track := Track(
            track_id=tid,
            file_path=str(audio_dir / fname),
            title=title,
            artist=artist,
            bpm=124.0,
            musical_key="8A",
            duration_ms=210000.0,
        ))
        assert copy_track.track_id == tid
    merge_src.root_playlist = PlaylistNode(
        name="ROOT",
        is_folder=True,
        children=[
            PlaylistNode(name="Alpha Opener", track_ids=["55", "90", "12"]),
            PlaylistNode(name="Zebra Sets", is_folder=True, children=[
                PlaylistNode(name="Afterhours", track_ids=["55", "3"]),
            ]),
        ],
    )
    merge_opts = ConversionOptions(create_backup=False, incremental_merge=True)
    for fmt in (FormatId.ENGINE_DJ, FormatId.REKORDBOX_USB, FormatId.REKORDBOX_XML):
        base_target = str(_target_path_for(chain_dir, fmt, f"hop{chain.index(fmt)}"))
        rep = engine.convert_library(merge_src, [(fmt, base_target)], merge_opts)
        assert rep.results and rep.results[0].success, rep.results[0].error
        merged_rb = get_adapter(fmt).read(rep.results[0].target_path)
        top_names = [c.name for c in merged_rb.root_playlist.children]
        assert top_names == ["Alpha Opener", "Zebra Sets", "Middle Crates"], (
            f"{fmt.value} merge top order: {top_names}"
        )
        alpha_node = merged_rb.root_playlist.children[0]
        alpha_titles = [merged_rb.tracks[tid].title for tid in alpha_node.track_ids]
        expected_alpha_prefix = ["Mango Break", "Zebra Opener", "Alpha Groove"]
        if fmt == FormatId.ENGINE_DJ:
            assert alpha_titles[:3] == expected_alpha_prefix, f"{fmt.value} merge track order: {alpha_titles}"
        else:
            assert alpha_titles == expected_alpha_prefix, f"{fmt.value} merge track order: {alpha_titles}"
        zebra_folder = merged_rb.root_playlist.children[1]
        assert [c.name for c in zebra_folder.children] == ["Afterhours", "Warmup Late", "Mainstage"], (
            f"{fmt.value} merge Zebra Sets order: {[c.name for c in zebra_folder.children]}"
        )
        afterhours_titles = [merged_rb.tracks[tid].title for tid in zebra_folder.children[0].track_ids]
        assert afterhours_titles[:2] == ["Mango Break", "Bravo Tool"], (
            f"{fmt.value} merge Afterhours track order: {afterhours_titles}"
        )

