"""Tests for EngineDJAdapter, DjayProAdapter, ITunesXMLAdapter, and DJCUArchiveAdapter."""

from __future__ import annotations

import base64
import json
import plistlib
import sqlite3
import struct
import zipfile
from pathlib import Path

import pytest

from djcu2.adapters import get_adapter
from djcu2.adapters.archive import DJCUArchiveAdapter
from djcu2.adapters.djay_itunes import DjayProAdapter, ITunesXMLAdapter
from djcu2.adapters.engine_dj import (
    EngineDJAdapter,
    decode_beat_data,
    decode_loops,
    decode_overview_waveform,
    decode_quick_cues,
    decode_track_data,
    encode_beat_data,
    encode_loops,
    encode_overview_waveform,
    encode_quick_cues,
    encode_track_data,
    qt_compress,
    qt_decompress,
)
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


def _sample_library(audio_root: Path) -> Library:
    """Build a realistic test Library rooted in tmp_path."""
    audio_root.mkdir(parents=True, exist_ok=True)
    f1 = audio_root / "House" / "groove.mp3"
    f2 = audio_root / "Techno" / "acid_warp.flac"
    f1.parent.mkdir(parents=True, exist_ok=True)
    f2.parent.mkdir(parents=True, exist_ok=True)

    t1 = Track(
        track_id="trk_1",
        file_path=str(f1),
        title="Midnight Groove",
        artist="DJ Alpha",
        album="Club Nights",
        genre="House",
        grouping="Peak Hour",
        remixer="Beta Mix",
        label="Studio Records",
        composer="A. Smith",
        comment="8A - Energy 7",
        bpm=124.0,
        musical_key="8A",
        duration_ms=240000.0,
        sample_rate=44100,
        bitrate=320,
        file_size=9600000,
        year=2024,
        track_number=1,
        rating=5,
        play_count=12,
        color=RGBColor(230, 40, 40),
        date_added="2026-01-15T10:00:00",
        energy=7,
        cues=[
            CuePoint(
                position_ms=1000.0,
                cue_type=CueType.HOT_CUE,
                slot=0,
                name="Intro",
                color=RGBColor(255, 115, 0),
            ),
            CuePoint(
                position_ms=32000.0,
                cue_type=CueType.HOT_CUE,
                slot=2,
                name="Drop 1",
                color=RGBColor(40, 226, 20),
            ),
            CuePoint(
                position_ms=16000.0,
                cue_type=CueType.MEMORY_CUE,
                name="Cue Memo",
                color=RGBColor(0, 210, 220),
            ),
            CuePoint(
                position_ms=64000.0,
                cue_type=CueType.LOOP,
                slot=1,
                end_ms=72000.0,
                name="Build Loop",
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
        track_id="trk_2",
        file_path=str(f2),
        title="Acid Warp",
        artist="Modular X",
        album="Warehouse EP",
        genre="Techno",
        bpm=132.0,
        musical_key="5A",
        duration_ms=180000.0,
        sample_rate=48000,
        bitrate=1411,
        year=2025,
        rating=4,
        play_count=3,
        color=RGBColor(170, 50, 255),
        cues=[
            CuePoint(
                position_ms=500.0,
                cue_type=CueType.HOT_CUE,
                slot=0,
                name="Start",
                color=RGBColor(255, 200, 0),
            ),
            CuePoint(
                position_ms=40000.0,
                cue_type=CueType.LOOP,
                slot=0,
                end_ms=48000.0,
                name="Acid Loop",
                color=RGBColor(0, 210, 220),
                active_loop=False,
            ),
        ],
        beatgrid=BeatGrid(
            markers=[
                BeatMarker(position_ms=500.0, bpm=120.0, beat_number=1),
                BeatMarker(position_ms=16500.0, bpm=132.0, beat_number=1),
                BeatMarker(position_ms=46500.0, bpm=140.0, beat_number=1),
            ],
            locked=False,
        ),
    )

    root = PlaylistNode(name="ROOT", is_folder=True)
    folder = PlaylistNode(name="Club Sets", is_folder=True)
    pl_house = PlaylistNode(name="Peak House", is_folder=False, track_ids=["trk_1"])
    pl_techno = PlaylistNode(name="Late Techno", is_folder=False, track_ids=["trk_1", "trk_2"])
    folder.children.append(pl_house)
    folder.children.append(pl_techno)
    root.children.append(folder)

    lib = Library(source_format=FormatId.DJCU_ARCHIVE, root_playlist=root)
    lib.add_track(t1)
    lib.add_track(t2)
    return lib


def test_registry_returns_expected_adapters() -> None:
    assert isinstance(get_adapter(FormatId.ENGINE_DJ), EngineDJAdapter)
    assert isinstance(get_adapter(FormatId.DJAY_PRO), DjayProAdapter)
    assert isinstance(get_adapter(FormatId.ITUNES_XML), ITunesXMLAdapter)
    assert isinstance(get_adapter(FormatId.DJCU_ARCHIVE), DJCUArchiveAdapter)


def test_engine_qt_zlib_and_binary_codecs() -> None:
    payload = b"engine-dj-performance-payload-123456"
    compressed = qt_compress(payload)
    assert struct.unpack(">I", compressed[:4])[0] == len(payload)
    assert qt_decompress(compressed) == payload

    with pytest.raises(ValueError):
        qt_decompress(b"\x00\x00\x03\xe7" + compressed[4:])

    td = encode_track_data(48000.0, 8640000, 19)
    assert decode_track_data(td) == (48000.0, 8640000, 19)

    cues = [
        CuePoint(position_ms=1500.0, cue_type=CueType.HOT_CUE, slot=0, name="Intro", color=RGBColor(255, 0, 128)),
        CuePoint(position_ms=12500.0, cue_type=CueType.HOT_CUE, slot=4, name="Drop", color=RGBColor(0, 255, 64)),
    ]
    qc = encode_quick_cues(cues, 44100.0)
    decoded_cues = decode_quick_cues(qc, 44100.0)
    assert len(decoded_cues) == 2
    assert decoded_cues[0].slot == 0
    assert decoded_cues[0].name == "Intro"
    assert decoded_cues[0].position_ms == pytest.approx(1500.0, abs=0.1)
    assert decoded_cues[0].color == RGBColor(255, 0, 128)
    assert decoded_cues[1].slot == 4
    assert decoded_cues[1].name == "Drop"

    loops = [
        CuePoint(
            position_ms=4000.0,
            end_ms=8000.0,
            cue_type=CueType.LOOP,
            slot=2,
            name="4-Bar",
            color=RGBColor(10, 120, 250),
            active_loop=True,
        )
    ]
    lp_blob, active_mask = encode_loops(loops, 44100.0)
    assert active_mask == (1 << 2)
    # loops blob is uncompressed (first 8 bytes LE == 8)
    assert struct.unpack("<Q", lp_blob[:8])[0] == 8
    decoded_loops = decode_loops(lp_blob, 44100.0, active_mask)
    assert len(decoded_loops) == 1
    assert decoded_loops[0].slot == 2
    assert decoded_loops[0].active_loop is True
    assert decoded_loops[0].position_ms == pytest.approx(4000.0, abs=0.1)
    assert decoded_loops[0].end_ms == pytest.approx(8000.0, abs=0.1)
    assert decoded_loops[0].color == RGBColor(10, 120, 250)

    dyn_grid = BeatGrid(
        markers=[
            BeatMarker(position_ms=500.0, bpm=120.0),
            BeatMarker(position_ms=16500.0, bpm=132.0),
        ]
    )
    bd = encode_beat_data(dyn_grid, 120.0, 120000.0, 44100.0)
    assert bd is not None
    decoded_grid = decode_beat_data(bd, 44100.0)
    assert decoded_grid.is_dynamic is True
    assert len(decoded_grid.markers) == 2
    assert decoded_grid.markers[0].bpm == pytest.approx(120.0, abs=0.05)
    assert decoded_grid.markers[1].bpm == pytest.approx(132.0, abs=0.05)
    assert decoded_grid.markers[1].position_ms == pytest.approx(16500.0, abs=1.0)


def test_engine_dj_roundtrip_schema_merge_and_dry_run(tmp_path: Path) -> None:
    audio_root = tmp_path / "Music"
    lib = _sample_library(audio_root)
    engine_dir = tmp_path / "Engine Library"
    adapter = EngineDJAdapter()

    # Dry run creates no database
    dry_opts = ConversionOptions(dry_run=True, key_format="camelot")
    dry_res = adapter.write(lib, str(engine_dir), dry_opts)
    assert dry_res.success is True
    assert dry_res.dry_run is True
    assert dry_res.tracks_written == 2
    assert dry_res.tracks_added == 2
    assert dry_res.hot_cues_written == 3
    assert dry_res.loops_written == 2
    assert dry_res.dynamic_beatgrids_written == 1
    assert not (engine_dir / "Database2" / "m.db").exists()

    # Real write
    opts = ConversionOptions(incremental_merge=True, key_format="camelot")
    res = adapter.write(lib, str(engine_dir), opts)
    db_path = engine_dir / "Database2" / "m.db"
    assert res.success is True
    assert db_path.is_file()

    # Verify strict DDL tables & natural keys
    con = sqlite3.connect(str(db_path))
    tables = {
        r[0]
        for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    expected_tables = {
        "Information",
        "Track",
        "Playlist",
        "PlaylistEntity",
        "PerformanceData",
        "AlbumArt",
        "MetaData",
        "MetaDataInteger",
    }
    assert expected_tables.issubset(tables)

    track_rows = con.execute(
        "SELECT id, path, originDatabaseUuid, originTrackId, originId FROM Track ORDER BY id"
    ).fetchall()
    assert len(track_rows) == 2
    for row in track_rows:
        assert row[1].startswith("../Music/")
        assert row[2]
        assert row[3] == row[0]
        assert row[4] == row[0]
    con.close()

    # Roundtrip read
    read_lib = adapter.read(str(engine_dir))
    assert len(read_lib.tracks) == 2
    t1 = read_lib.find_track_by_path(str(audio_root / "House" / "groove.mp3"))
    assert t1 is not None
    assert t1.title == "Midnight Groove"
    assert t1.musical_key == "8A"
    assert t1.beatgrid.locked is True
    assert any(c.cue_type == CueType.HOT_CUE and c.name == "Drop 1" for c in t1.cues)
    assert any(c.cue_type == CueType.LOOP and c.active_loop for c in t1.cues)

    t2 = read_lib.find_track_by_path(str(audio_root / "Techno" / "acid_warp.flac"))
    assert t2 is not None
    assert t2.beatgrid.is_dynamic is True
    assert len(t2.beatgrid.markers) == 3
    assert t2.beatgrid.markers[1].bpm == pytest.approx(132.0, abs=0.1)

    playlists = dict(read_lib.root_playlist.iter_playlists())
    assert "Club Sets/Peak House" in playlists
    assert "Club Sets/Late Techno" in playlists
    assert len(playlists["Club Sets/Late Techno"].track_ids) == 2

    # Incremental merge adds a 3rd track and updates 1st without deleting 2nd
    lib2 = Library(source_format=FormatId.DJCU_ARCHIVE)
    t1_updated = Track(
        track_id="trk_1_new",
        file_path=str(audio_root / "House" / "groove.mp3"),
        title="Midnight Groove (Remastered)",
        artist="DJ Alpha",
        bpm=125.0,
        musical_key="9A",
        duration_ms=240000.0,
    )
    t3 = Track(
        track_id="trk_3",
        file_path=str(audio_root / "Breaks" / "break.wav"),
        title="Break It",
        artist="B-Boy",
        bpm=134.0,
        musical_key="4A",
        duration_ms=200000.0,
    )
    lib2.add_track(t1_updated)
    lib2.add_track(t3)
    lib2.root_playlist.children.append(
        PlaylistNode(name="Breaks Crates", is_folder=False, track_ids=["trk_3"])
    )

    merge_res = adapter.write(lib2, str(engine_dir), ConversionOptions(incremental_merge=True))
    assert merge_res.tracks_updated == 1
    assert merge_res.tracks_added == 1

    merged_read = adapter.read(str(engine_dir))
    assert len(merged_read.tracks) == 3
    assert merged_read.find_track_by_path(str(audio_root / "House" / "groove.mp3")).title == "Midnight Groove (Remastered)"
    assert merged_read.find_track_by_path(str(audio_root / "Techno" / "acid_warp.flac")) is not None
    assert "Breaks Crates" in dict(merged_read.root_playlist.iter_playlists())


def test_djay_pro_sqlite_bundle_and_json_roundtrip(tmp_path: Path) -> None:
    lib = _sample_library(tmp_path / "Music")
    adapter = DjayProAdapter()

    # 1. Dry-run check
    bundle_dir = tmp_path / "djay Media Library.djayMediaLibrary"
    dry_res = adapter.write(lib, str(bundle_dir), ConversionOptions(dry_run=True))
    assert dry_res.success is True
    assert dry_res.dynamic_beatgrids_written == 1
    assert not bundle_dir.exists()

    # 2. Write to .djayMediaLibrary SQLite bundle
    res = adapter.write(lib, str(bundle_dir), ConversionOptions(incremental_merge=True))
    assert res.success is True
    assert (bundle_dir / "MediaLibrary.db").is_file()

    read_lib = adapter.read(str(bundle_dir))
    assert len(read_lib.tracks) == 2
    t2 = read_lib.find_track_by_path(str(tmp_path / "Music" / "Techno" / "acid_warp.flac"))
    assert t2 is not None
    assert t2.beatgrid.is_dynamic is True
    assert [m.bpm for m in t2.beatgrid.markers] == [120.0, 132.0, 140.0]
    assert t2.color == RGBColor(170, 50, 255)
    assert any(c.cue_type == CueType.LOOP and c.end_ms == 48000.0 for c in t2.cues)

    playlists = dict(read_lib.root_playlist.iter_playlists())
    assert "Club Sets/Peak House" in playlists
    assert "Club Sets/Late Techno" in playlists

    # 3. JSON mode roundtrip
    json_path = tmp_path / "library.json"
    j_res = adapter.write(lib, str(json_path), ConversionOptions(incremental_merge=False))
    assert j_res.success is True
    assert json_path.is_file()
    j_lib = adapter.read(str(json_path))
    assert len(j_lib.tracks) == 2
    assert j_lib.tracks["trk_2"].beatgrid.is_dynamic is True

    # 4. YapDatabase database2 read compatibility
    yap_db = tmp_path / "YapMediaLibrary.db"
    con = sqlite3.connect(str(yap_db))
    con.execute("CREATE TABLE database2 (collection TEXT, key TEXT, data BLOB)")
    con.execute(
        "INSERT INTO database2 VALUES (?, ?, ?)",
        (
            "mediaItems",
            "yap_1",
            json.dumps(
                {
                    "title": "Yap Track",
                    "artist": "Algoriddim",
                    "filePath": r"C:\Music\yap.mp3",
                    "bpm": 126.0,
                    "beatgrid": [
                        {"positionMs": 0.0, "bpm": 126.0},
                        {"positionMs": 32000.0, "bpm": 128.0},
                    ],
                }
            ).encode("utf-8"),
        ),
    )
    con.commit()
    con.close()
    yap_lib = adapter.read(str(yap_db))
    assert len(yap_lib.tracks) == 1
    assert yap_lib.tracks["yap_1"].beatgrid.is_dynamic is True


def test_itunes_xml_roundtrip_and_hierarchy(tmp_path: Path) -> None:
    lib = _sample_library(tmp_path / "Music")
    adapter = ITunesXMLAdapter()
    xml_path = tmp_path / "iTunes Music Library.xml"

    dry_res = adapter.write(lib, str(xml_path), ConversionOptions(dry_run=True))
    assert dry_res.success is True
    assert not xml_path.exists()

    res = adapter.write(lib, str(xml_path), ConversionOptions(incremental_merge=False))
    assert res.success is True
    assert xml_path.is_file()

    # Verify raw plist structure
    with open(xml_path, "rb") as fh:
        raw_plist = plistlib.load(fh)
    assert len(raw_plist["Tracks"]) == 2
    assert any(p.get("Folder") is True and p.get("Name") == "Club Sets" for p in raw_plist["Playlists"])
    assert any(p.get("Master") is True for p in raw_plist["Playlists"])

    read_lib = adapter.read(str(xml_path))
    assert len(read_lib.tracks) == 2
    t1 = read_lib.find_track_by_path(str(tmp_path / "Music" / "House" / "groove.mp3"))
    assert t1 is not None
    assert t1.title == "Midnight Groove"
    assert t1.rating == 5
    assert t1.play_count == 12
    assert t1.bpm == 124.0

    playlists = dict(read_lib.root_playlist.iter_playlists())
    assert "Club Sets/Peak House" in playlists
    assert "Club Sets/Late Techno" in playlists
    assert "Library" not in playlists

    # Incremental merge adds 3rd track while keeping existing
    lib2 = Library(source_format=FormatId.DJCU_ARCHIVE)
    lib2.add_track(
        Track(
            track_id="extra_1",
            file_path=str(tmp_path / "Music" / "Ambient" / "float.m4a"),
            title="Floating",
            artist="Ambient Co",
            bpm=90.0,
        )
    )
    lib2.root_playlist.children.append(
        PlaylistNode(name="Chill", is_folder=False, track_ids=["extra_1"])
    )
    merge_res = adapter.write(lib2, str(xml_path), ConversionOptions(incremental_merge=True))
    assert merge_res.tracks_added == 1

    merged = adapter.read(str(xml_path))
    assert len(merged.tracks) == 3
    merged_pls = dict(merged.root_playlist.iter_playlists())
    assert "Club Sets/Peak House" in merged_pls
    assert "Chill" in merged_pls


def test_djcu_archive_roundtrip_with_and_without_bundled_audio(tmp_path: Path) -> None:
    audio_root = tmp_path / "Audio"
    lib = _sample_library(audio_root)
    # Create one real audio file on disk and leave the second missing to test graceful warning
    f1 = Path(lib.tracks["trk_1"].file_path)
    f1.write_bytes(b"ID3\x04\x00" + b"\xff\xfb\x90\x00" * 64)

    adapter = DJCUArchiveAdapter()

    # 1. Without bundled audio
    arc_no_audio = tmp_path / "export_meta_only.djcu"
    res1 = adapter.write(
        lib,
        str(arc_no_audio),
        ConversionOptions(bundle_audio_in_archive=False, incremental_merge=False),
    )
    assert res1.success is True
    assert res1.hot_cues_written == 3
    assert res1.memory_cues_written == 1
    assert res1.loops_written == 2
    assert res1.dynamic_beatgrids_written == 1

    with zipfile.ZipFile(arc_no_audio, "r") as zf:
        assert zf.namelist() == ["manifest.json"]
        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        assert manifest["schema_version"] == 1
        assert "tracks_sha256" in manifest["checksums"]

    read1 = adapter.read(str(arc_no_audio))
    assert read1.metadata["checksums_verified"] is True
    assert len(read1.tracks) == 2
    assert read1.tracks["trk_1"].energy == 7
    assert read1.tracks["trk_2"].beatgrid.is_dynamic is True
    assert any(c.cue_type == CueType.MEMORY_CUE for c in read1.tracks["trk_1"].cues)

    # 2. With bundled audio
    arc_bundled = tmp_path / "export_with_audio.djcu"
    res2 = adapter.write(
        lib,
        str(arc_bundled),
        ConversionOptions(bundle_audio_in_archive=True, incremental_merge=False),
    )
    assert res2.success is True
    assert any("Audio file not found" in w for w in res2.warnings)

    with zipfile.ZipFile(arc_bundled, "r") as zf:
        audio_names = [n for n in zf.namelist() if n.startswith("audio/")]
        assert len(audio_names) == 1
        assert audio_names[0].endswith("groove.mp3")

    read2 = adapter.read(str(arc_bundled))
    assert read2.metadata["checksums_verified"] is True
    assert read2.metadata["bundled_audio_count"] == 1
    assert read2.tracks["trk_1"].extra["bundled_audio_path"].startswith("audio/")

    # 3. Tamper detection
    tampered = tmp_path / "tampered.djcu"
    with zipfile.ZipFile(arc_no_audio, "r") as zin, zipfile.ZipFile(tampered, "w") as zout:
        m = json.loads(zin.read("manifest.json").decode("utf-8"))
        m["tracks"][0]["title"] = "Tampered Title"
        zout.writestr("manifest.json", json.dumps(m))
    read_tampered = adapter.read(str(tampered))
    assert read_tampered.metadata["checksums_verified"] is False
    assert any("SHA-256 mismatch" in w for w in read_tampered.warnings)

    # 4. Incremental merge on .djcu archive
    lib_extra = Library(source_format=FormatId.DJCU_ARCHIVE)
    lib_extra.add_track(
        Track(
            track_id="trk_3",
            file_path=str(audio_root / "DNB" / "roller.wav"),
            title="Roller",
            artist="Sub Zero",
            bpm=174.0,
        )
    )
    lib_extra.root_playlist.children.append(
        PlaylistNode(name="DNB", is_folder=False, track_ids=["trk_3"])
    )
    merge_res = adapter.write(
        lib_extra,
        str(arc_no_audio),
        ConversionOptions(incremental_merge=True, bundle_audio_in_archive=False),
    )
    assert merge_res.tracks_added == 1
    merged_arc = adapter.read(str(arc_no_audio))
    assert len(merged_arc.tracks) == 3
    assert "DNB" in dict(merged_arc.root_playlist.iter_playlists())
    assert "Club Sets/Peak House" in dict(merged_arc.root_playlist.iter_playlists())


def test_djay_incremental_merge_and_detect_readonly(tmp_path: Path) -> None:
    lib = _sample_library(tmp_path / "Music")
    adapter = DjayProAdapter()
    db_path = tmp_path / "MediaLibrary.db"
    adapter.write(lib, str(db_path), ConversionOptions(incremental_merge=False))

    lib2 = Library(source_format=FormatId.DJAY_PRO)
    lib2.add_track(
        Track(
            track_id="trk_new",
            file_path=str(tmp_path / "Music" / "Bass" / "wobble.mp3"),
            title="Wobble",
            artist="Basshead",
            bpm=140.0,
        )
    )
    merge_res = adapter.write(lib2, str(db_path), ConversionOptions(incremental_merge=True))
    assert merge_res.tracks_added == 1
    merged = adapter.read(str(db_path))
    assert len(merged.tracks) == 3

    # Read-only detect_default_paths() smoke check (must return list[str] safely)
    for cls in (EngineDJAdapter, DjayProAdapter, ITunesXMLAdapter, DJCUArchiveAdapter):
        paths = cls().detect_default_paths()
        assert isinstance(paths, list)


def test_engine_dj_ignores_stem_tracks_and_stems_directory(tmp_path: Path) -> None:
    import sqlite3

    eng_root = tmp_path / "Engine Library"
    stems_dir = eng_root / "Stems"
    stems_dir.mkdir(parents=True)
    stem_file = stems_dir / "Groove.stem.mp4"
    stem_file.write_bytes(b"STEM_DATA")

    base_audio = tmp_path / "Contents" / "Artist" / "Base.mp3"
    base_audio.parent.mkdir(parents=True, exist_ok=True)
    base_audio.write_bytes(b"MP3_BASE")

    lib = Library(
        source_format=FormatId.ENGINE_DJ,
        root_playlist=PlaylistNode(
            name="ROOT",
            is_folder=True,
            children=[PlaylistNode(name="Club Set", track_ids=["b1"])],
        ),
    )
    lib.add_track(Track(track_id="b1", file_path=str(base_audio), title="Base Track", artist="Artist", bpm=125.0))

    adapter = EngineDJAdapter()
    adapter.write(lib, str(eng_root), ConversionOptions(create_backup=False))

    # Simulate Engine DJ Desktop writing stem rows directly into m.db
    db_path = eng_root / "Database2" / "m.db"
    con = sqlite3.connect(str(db_path))
    con.execute(
        "INSERT INTO Track (path, filename, fileType, title, artist) VALUES (?, ?, ?, ?, ?)",
        ("Stems/Groove.stem.mp4", "Groove.stem.mp4", "mp4", "Base Track (Stems)", "Artist"),
    )
    con.execute(
        "INSERT INTO Track (path, filename, fileType, title, artist) VALUES (?, ?, ?, ?, ?)",
        ("../Contents/Artist/Alt.mp4", "Alt.mp4", "stems", "Alt Stem", "Artist"),
    )
    pl_id = con.execute("SELECT id FROM Playlist WHERE title = 'Club Set'").fetchone()[0]
    db_uuid = con.execute("SELECT uuid FROM Information LIMIT 1").fetchone()[0]
    for tid_row in con.execute("SELECT id FROM Track WHERE title != 'Base Track'").fetchall():
        con.execute(
            "INSERT INTO PlaylistEntity (listId, trackId, databaseUuid, nextEntityId, membershipReference) VALUES (?, ?, ?, 0, 0)",
            (pl_id, tid_row[0], db_uuid),
        )
    con.commit()
    con.close()

    read_lib = adapter.read(str(eng_root))
    assert len(read_lib.tracks) == 1
    assert next(iter(read_lib.tracks.values())).title == "Base Track"
    pls = dict(read_lib.root_playlist.iter_playlists())
    assert len(pls["Club Set"].track_ids) == 1
    assert read_lib.metadata["ignored_stem_tracks"] == 2
    assert read_lib.metadata["engine_stems_files_detected"] == 1
    assert any("Ignored 2 Engine DJ stem track(s)" in w for w in read_lib.warnings)
    assert any("Engine Library/Stems/" in w for w in read_lib.warnings)
    assert stem_file.read_bytes() == b"STEM_DATA"


def test_engine_dj_overview_waveform_codec_external_rgb_and_merge_preserve(tmp_path: Path) -> None:
    # 1. Exact 3099B decompressed Qt-zlib overview codec roundtrip
    rgb = bytearray(1024 * 3)
    for i in range(1024):
        rgb[i * 3] = (i * 7) % 256
        rgb[i * 3 + 1] = 180 if i == 500 else (i * 3) % 150
        rgb[i * 3 + 2] = 95 if i == 900 else (i * 2) % 90
    blob = encode_overview_waveform(bytes(rgb), 44100.0, 44100 * 120)
    assert blob is not None
    raw = qt_decompress(blob)
    assert len(raw) == 3099
    n1, n2, spe = struct.unpack_from(">QQd", raw, 0)
    assert (n1, n2) == (1024, 1024)
    assert spe == pytest.approx((44100 * 120) / 1024.0, abs=0.01)
    assert raw[3096] == max(rgb[0::3])
    assert raw[3097] == max(rgb[1::3])
    assert raw[3098] == max(rgb[2::3])
    decoded_rgb, decoded_spe = decode_overview_waveform(blob)
    assert decoded_rgb == bytes(rgb)
    assert decoded_spe == pytest.approx(spe, abs=0.01)

    # 2. Adapter write + read preserves waveform via DB blob and external OverviewData/*.rgb fallback
    eng_root = tmp_path / "Engine Library"
    audio1 = tmp_path / "Music" / "bass.mp3"
    audio2 = tmp_path / "Music" / "ext_fallback.mp3"
    lib = Library(source_format=FormatId.ENGINE_DJ)
    lib.add_track(
        Track(
            track_id="w1",
            file_path=str(audio1),
            title="With DB Waveform",
            bpm=125.0,
            duration_ms=120000.0,
            extra={"waveform_overview_rgb_b64": base64.b64encode(bytes(rgb)).decode("ascii")},
        )
    )
    lib.add_track(
        Track(
            track_id="w2",
            file_path=str(audio2),
            title="With External RGB",
            bpm=128.0,
            duration_ms=180000.0,
        )
    )

    adapter = EngineDJAdapter()
    adapter.write(lib, str(eng_root), ConversionOptions(create_backup=False))

    db_path = eng_root / "Database2" / "m.db"
    con = sqlite3.connect(str(db_path))
    db_uuid = con.execute("SELECT uuid FROM Information LIMIT 1").fetchone()[0]
    w2_id = con.execute("SELECT id FROM Track WHERE title = 'With External RGB'").fetchone()[0]
    con.execute("UPDATE PerformanceData SET overviewWaveFormData = NULL WHERE trackId = ?", (w2_id,))
    con.commit()
    con.close()

    rgb2 = bytes(([200, 120, 40] * 1024))
    blob2 = encode_overview_waveform(rgb2, 44100.0, 44100 * 180)
    assert blob2 is not None
    ext_rgb_file = eng_root / "Database2" / "OverviewData" / db_uuid / f"{w2_id}.rgb"
    ext_rgb_file.parent.mkdir(parents=True, exist_ok=True)
    ext_rgb_file.write_bytes(blob2)

    read_back = adapter.read(str(eng_root))
    rt1 = read_back.find_track_by_path(str(audio1))
    rt2 = read_back.find_track_by_path(str(audio2))
    assert rt1 is not None and rt2 is not None
    assert base64.b64decode(rt1.extra["waveform_overview_rgb_b64"]) == bytes(rgb)
    assert base64.b64decode(rt2.extra["waveform_overview_rgb_b64"]) == rgb2

    # 3. Merging a waveform-less track update must keep existing DB overviewWaveFormData intact
    lib_merge = Library(source_format=FormatId.DJCU_ARCHIVE)
    lib_merge.add_track(
        Track(
            track_id="w1_upd",
            file_path=str(audio1),
            title="With DB Waveform Updated",
            bpm=125.0,
            duration_ms=120000.0,
        )
    )
    adapter.write(lib_merge, str(eng_root), ConversionOptions(incremental_merge=True, create_backup=False))
    read_after = adapter.read(str(eng_root))
    rt1_after = read_after.find_track_by_path(str(audio1))
    assert rt1_after is not None
    assert rt1_after.title == "With DB Waveform Updated"
    assert base64.b64decode(rt1_after.extra["waveform_overview_rgb_b64"]) == bytes(rgb)


def _create_raw_engine_db(db_path: Path, db_uuid: str) -> sqlite3.Connection:
    """Create a minimal Engine DJ m.db schema for raw playlist edge-case tests."""
    from djcu2.adapters.engine_dj import _ENGINE_DDL

    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(db_path))
    con.executescript(_ENGINE_DDL)
    con.execute(
        "INSERT INTO Information (uuid, schemaVersionMajor, schemaVersionMinor, schemaVersionPatch, currentPlayedIndiciator, lastRekordBoxLibraryImportReadCounter) "
        "VALUES (?, 3, 0, 3, 0, 0)",
        (db_uuid,),
    )
    con.commit()
    return con


def test_engine_dj_origin_uuid_track_resolution_and_write_roundtrip(tmp_path: Path) -> None:
    eng_root = tmp_path / "Engine Library"
    db_path = eng_root / "Database2" / "m.db"
    local_uuid = "11111111-1111-1111-1111-111111111111"
    remote_uuid = "22222222-2222-2222-2222-222222222222"
    missing_uuid = "33333333-3333-3333-3333-333333333333"

    con = _create_raw_engine_db(db_path, local_uuid)
    # Track 1: originTrackId=10 on remote_uuid (collides with local Track.id=10!)
    con.execute(
        "INSERT INTO Track (id, path, filename, title, originDatabaseUuid, originTrackId, originId) "
        "VALUES (1, '../Music/alpha.mp3', 'alpha.mp3', 'Alpha', ?, 10, 10)",
        (remote_uuid,),
    )
    # Track 2: originTrackId=20 on remote_uuid
    con.execute(
        "INSERT INTO Track (id, path, filename, title, originDatabaseUuid, originTrackId, originId) "
        "VALUES (2, '../Music/beta.mp3', 'beta.mp3', 'Beta', ?, 20, 20)",
        (remote_uuid,),
    )
    # Track 10: local track whose Track.id == 10 (same number as Alpha's originTrackId)
    con.execute(
        "INSERT INTO Track (id, path, filename, title, originDatabaseUuid, originTrackId, originId) "
        "VALUES (10, '../Music/gamma.mp3', 'gamma.mp3', 'Gamma', ?, 10, 10)",
        (local_uuid,),
    )
    con.execute(
        "INSERT INTO Playlist (id, title, parentListId, isPersisted, nextListId, isExplicitlyExported) "
        "VALUES (1, 'Cross DB Mix', 0, 1, 0, 1)"
    )
    # Linked list order: 40 (Beta via remote) -> 10 (Alpha via remote) -> 20 (Gamma via local)
    # -> 30 (Missing remote UUID, must NOT match Gamma!) -> 50 (Beta via empty UUID local fallback)
    con.execute(
        "INSERT INTO PlaylistEntity (id, listId, trackId, databaseUuid, nextEntityId, membershipReference) "
        "VALUES (40, 1, 20, ?, 10, 0)",
        (remote_uuid,),
    )
    con.execute(
        "INSERT INTO PlaylistEntity (id, listId, trackId, databaseUuid, nextEntityId, membershipReference) "
        "VALUES (10, 1, 10, ?, 20, 0)",
        (remote_uuid,),
    )
    con.execute(
        "INSERT INTO PlaylistEntity (id, listId, trackId, databaseUuid, nextEntityId, membershipReference) "
        "VALUES (20, 1, 10, ?, 30, 0)",
        (local_uuid,),
    )
    con.execute(
        "INSERT INTO PlaylistEntity (id, listId, trackId, databaseUuid, nextEntityId, membershipReference) "
        "VALUES (30, 1, 10, ?, 50, 0)",
        (missing_uuid,),
    )
    con.execute(
        "INSERT INTO PlaylistEntity (id, listId, trackId, databaseUuid, nextEntityId, membershipReference) "
        "VALUES (50, 1, 2, '', 0, 0)"
    )
    con.commit()
    con.close()

    adapter = EngineDJAdapter()
    read_lib = adapter.read(str(eng_root))
    pls = dict(read_lib.root_playlist.iter_playlists())
    assert "Cross DB Mix" in pls
    titles = [read_lib.tracks[tid].title for tid in pls["Cross DB Mix"].track_ids]
    assert titles == ["Beta", "Alpha", "Gamma", "Beta"]
    assert any("references missing trackId=10" in w for w in read_lib.warnings)

    # Write to a fresh Engine DJ target and verify origin keys & PlaylistEntity conventions
    out_dir = tmp_path / "Out Engine Library"
    res = adapter.write(read_lib, str(out_dir), ConversionOptions(incremental_merge=False, create_backup=False))
    assert res.success is True

    out_con = sqlite3.connect(str(out_dir / "Database2" / "m.db"))
    pe_rows = out_con.execute(
        "SELECT pe.trackId, pe.databaseUuid, t.title, t.originTrackId, t.originDatabaseUuid "
        "FROM PlaylistEntity pe "
        "JOIN Track t ON lower(t.originDatabaseUuid) = lower(pe.databaseUuid) AND t.originTrackId = pe.trackId"
    ).fetchall()
    assert len(pe_rows) == 3  # Duplicate Beta collapsed cleanly on write
    out_con.close()

    re_read = adapter.read(str(out_dir))
    re_pls = dict(re_read.root_playlist.iter_playlists())
    re_titles = [re_read.tracks[tid].title for tid in re_pls["Cross DB Mix"].track_ids]
    assert re_titles == ["Beta", "Alpha", "Gamma"]


def test_engine_dj_ignores_membership_reference_and_filters_unpersisted(tmp_path: Path) -> None:
    eng_root = tmp_path / "Engine Library"
    db_path = eng_root / "Database2" / "m.db"
    db_uuid = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"

    con = _create_raw_engine_db(db_path, db_uuid)
    for tid, name in [(1, "One"), (2, "Two"), (3, "Three")]:
        con.execute(
            "INSERT INTO Track (id, path, filename, title, originDatabaseUuid, originTrackId, originId) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (tid, f"../Music/{name}.mp3", f"{name}.mp3", name, db_uuid, tid, tid),
        )

    # Top-level linked order: 10 (unpersisted leaf, skip) -> 20 (unpersisted folder with persisted child, keep!)
    # -> 30 (persisted playlist with unpersisted child only, keep as playlist!)
    con.execute("INSERT INTO Playlist (id, title, parentListId, isPersisted, nextListId) VALUES (10, 'Drafts', 0, 0, 20)")
    con.execute("INSERT INTO Playlist (id, title, parentListId, isPersisted, nextListId) VALUES (20, 'Unpersisted Parent', 0, 0, 30)")
    con.execute("INSERT INTO Playlist (id, title, parentListId, isPersisted, nextListId) VALUES (30, 'Kept List', 0, 1, 0)")
    con.execute("INSERT INTO Playlist (id, title, parentListId, isPersisted, nextListId) VALUES (21, 'Live Child', 20, 1, 0)")
    con.execute("INSERT INTO Playlist (id, title, parentListId, isPersisted, nextListId) VALUES (31, 'Hidden Child', 30, 0, 0)")

    # Folder 20 has rollup rows (membershipReference != 0) plus one direct track (tid=3) in the middle of the chain
    con.execute(
        "INSERT INTO PlaylistEntity (id, listId, trackId, databaseUuid, nextEntityId, membershipReference) "
        "VALUES (100, 20, 1, ?, 101, 21)",
        (db_uuid,),
    )
    con.execute(
        "INSERT INTO PlaylistEntity (id, listId, trackId, databaseUuid, nextEntityId, membershipReference) "
        "VALUES (101, 20, 3, ?, 102, 0)",
        (db_uuid,),
    )
    con.execute(
        "INSERT INTO PlaylistEntity (id, listId, trackId, databaseUuid, nextEntityId, membershipReference) "
        "VALUES (102, 20, 2, ?, 0, 21)",
        (db_uuid,),
    )
    # Child 21 has tracks [2, 1]
    con.execute(
        "INSERT INTO PlaylistEntity (id, listId, trackId, databaseUuid, nextEntityId, membershipReference) "
        "VALUES (201, 21, 2, ?, 202, 0)",
        (db_uuid,),
    )
    con.execute(
        "INSERT INTO PlaylistEntity (id, listId, trackId, databaseUuid, nextEntityId, membershipReference) "
        "VALUES (202, 21, 1, ?, 0, 0)",
        (db_uuid,),
    )
    # Playlist 30 has track [1]
    con.execute(
        "INSERT INTO PlaylistEntity (id, listId, trackId, databaseUuid, nextEntityId, membershipReference) "
        "VALUES (301, 30, 1, ?, 0, 0)",
        (db_uuid,),
    )
    con.commit()
    con.close()

    lib = EngineDJAdapter().read(str(eng_root))
    top_names = [c.name for c in lib.root_playlist.children]
    assert top_names == ["Unpersisted Parent", "Kept List"]

    parent_node = lib.root_playlist.children[0]
    assert parent_node.is_folder is True
    assert [lib.tracks[t].title for t in parent_node.track_ids] == ["Three"]
    assert [c.name for c in parent_node.children] == ["Live Child"]
    assert [lib.tracks[t].title for t in parent_node.children[0].track_ids] == ["Two", "One"]

    kept_node = lib.root_playlist.children[1]
    assert kept_node.is_folder is False
    assert kept_node.children == []
    assert [lib.tracks[t].title for t in kept_node.track_ids] == ["One"]
    assert any("unpersisted Engine DJ playlist" in w for w in lib.warnings)


def test_engine_dj_out_of_id_order_linked_lists_and_incremental_merge(tmp_path: Path) -> None:
    music_dir = tmp_path / "Music"
    tracks = [
        Track(track_id="t1", file_path=str(music_dir / "a.mp3"), title="Track 1", bpm=120.0),
        Track(track_id="t2", file_path=str(music_dir / "b.mp3"), title="Track 2", bpm=125.0),
        Track(track_id="t3", file_path=str(music_dir / "c.mp3"), title="Track 3", bpm=130.0),
        Track(track_id="t4", file_path=str(music_dir / "d.mp3"), title="Track 4", bpm=135.0),
    ]

    # 1. Write non-alphabetical, non-ID-sorted library including hybrid folder+tracks & duplicate track
    lib1 = Library(
        source_format=FormatId.DJCU_ARCHIVE,
        root_playlist=PlaylistNode(
            name="ROOT",
            is_folder=True,
            children=[
                PlaylistNode(
                    name="Zebra Folder",
                    is_folder=True,
                    track_ids=["t4"],
                    children=[
                        PlaylistNode(name="Sub B", track_ids=["t3", "t1", "t3"]),
                        PlaylistNode(name="Sub A", track_ids=["t2"]),
                    ],
                ),
                PlaylistNode(name="Alpha List", track_ids=["t3", "t1", "t2"]),
                PlaylistNode(name="Middle Untouched", track_ids=["t1", "t4"]),
            ],
        ),
    )
    for tr in tracks[:3]:
        lib1.add_track(tr)
    lib1.add_track(tracks[3])

    eng_dir = tmp_path / "Engine Library"
    adapter = EngineDJAdapter()
    res1 = adapter.write(lib1, str(eng_dir), ConversionOptions(incremental_merge=False, create_backup=False))
    assert res1.success is True

    read1 = adapter.read(str(eng_dir))
    assert [c.name for c in read1.root_playlist.children] == [
        "Zebra Folder",
        "Alpha List",
        "Middle Untouched",
    ]
    z_folder = read1.root_playlist.children[0]
    assert z_folder.is_folder is True
    assert [read1.tracks[t].title for t in z_folder.track_ids] == ["Track 4"]
    assert [c.name for c in z_folder.children] == ["Sub B", "Sub A"]
    assert [read1.tracks[t].title for t in z_folder.children[0].track_ids] == ["Track 3", "Track 1"]
    assert [read1.tracks[t].title for t in read1.root_playlist.children[1].track_ids] == [
        "Track 3",
        "Track 1",
        "Track 2",
    ]

    # 2. Incremental merge reorders top-level siblings, inserts a new playlist in the middle,
    #    reorders tracks inside an existing playlist, and leaves 'Middle Untouched' intact.
    lib2 = Library(
        source_format=FormatId.DJCU_ARCHIVE,
        root_playlist=PlaylistNode(
            name="ROOT",
            is_folder=True,
            children=[
                PlaylistNode(name="Alpha List", track_ids=["t2", "t4", "t1"]),
                PlaylistNode(name="Inserted Fresh", track_ids=["t4", "t3"]),
                PlaylistNode(
                    name="Zebra Folder",
                    is_folder=True,
                    children=[
                        PlaylistNode(name="Sub A", track_ids=["t3", "t2"]),
                        PlaylistNode(name="Sub B", track_ids=["t1"]),
                    ],
                ),
            ],
        ),
    )
    for tr in tracks:
        lib2.add_track(tr)

    res2 = adapter.write(lib2, str(eng_dir), ConversionOptions(incremental_merge=True, create_backup=False))
    assert res2.success is True

    read2 = adapter.read(str(eng_dir))
    assert [c.name for c in read2.root_playlist.children] == [
        "Alpha List",
        "Inserted Fresh",
        "Zebra Folder",
        "Middle Untouched",
    ]
    assert [read2.tracks[t].title for t in read2.root_playlist.children[0].track_ids] == [
        "Track 2",
        "Track 4",
        "Track 1",
        "Track 3",  # Pre-existing track preserved after reordered incoming tracks
    ]
    assert [read2.tracks[t].title for t in read2.root_playlist.children[1].track_ids] == [
        "Track 4",
        "Track 3",
    ]
    z2 = read2.root_playlist.children[2]
    assert [c.name for c in z2.children] == ["Sub A", "Sub B"]
    assert [read2.tracks[t].title for t in z2.children[0].track_ids] == ["Track 3", "Track 2"]
    assert [read2.tracks[t].title for t in read2.root_playlist.children[3].track_ids] == [
        "Track 1",
        "Track 4",
    ]

    # 3. Verify scrambled SQLite IDs with out-of-ID-order nextListId / nextEntityId on direct read
    db_path = eng_dir / "Database2" / "m.db"
    con = sqlite3.connect(str(db_path))
    # Verify triggers are preserved in the DB
    trigger_names = {
        r[0]
        for r in con.execute("SELECT name FROM sqlite_master WHERE type='trigger'").fetchall()
    }
    assert {"trigger_before_insert_List", "trigger_after_insert_List"}.issubset(trigger_names)
    con.close()



