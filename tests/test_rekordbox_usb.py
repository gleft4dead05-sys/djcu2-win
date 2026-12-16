"""Unit tests for RekordboxUSBAdapter (DeviceSQL export.pdb + USBANLZ PMAI)."""

from __future__ import annotations

import base64
import copy
import hashlib
from pathlib import Path
import struct

import pytest

from djcu2.adapters import get_adapter
from djcu2.adapters.archive import DJCUArchiveAdapter
from djcu2.adapters.engine_dj import EngineDJAdapter
from djcu2.adapters.rekordbox_usb import (
    PDB_PAGE_SIZE,
    SETTING_FILENAMES,
    RekordboxUSBAdapter,
    build_usbanlz_files,
    compute_anlz_subdir,
    decode_device_sql_string,
    encode_device_sql_string,
    parse_export_pdb,
    parse_usbanlz_file,
    validate_rekordbox_usb,
    validate_settings_dat_bytes,
)
from djcu2.core.demo import create_demo_library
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


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _sample_usb_library(usb_root: Path) -> Library:
    contents = usb_root / "Contents"
    (contents / "Artist A" / "Club EP").mkdir(parents=True, exist_ok=True)
    (contents / "Bjork" / "Post").mkdir(parents=True, exist_ok=True)
    audio1 = contents / "Artist A" / "Club EP" / "Track_One.mp3"
    audio2 = contents / "Bjork" / "Post" / "Hyperballad.flac"
    audio1.write_bytes(b"FAKE_MP3_1" * 64)
    audio2.write_bytes(b"FAKE_FLAC_2" * 64)

    t1 = Track(
        track_id="1",
        file_path=str(audio1),
        title="Track One",
        artist="Artist A",
        album="Club EP",
        genre="House",
        grouping="Peak Hour",
        remixer="Remixer R",
        label="Defected",
        composer="Composer C",
        comment="Warmup groove",
        bpm=124.25,
        musical_key="8A",
        duration_ms=360000.0,
        sample_rate=44100,
        bitrate=320,
        file_size=audio1.stat().st_size,
        year=2024,
        track_number=2,
        rating=5,
        play_count=17,
        color=RGBColor(230, 40, 40),
        date_added="2025-01-15",
        beatgrid=BeatGrid(
            markers=[
                BeatMarker(position_ms=120.0, bpm=124.25, beat_number=1, meter="4/4"),
                BeatMarker(position_ms=60120.0, bpm=126.5, beat_number=1, meter="4/4"),
            ]
        ),
        cues=[
            CuePoint(
                position_ms=1500.0,
                cue_type=CueType.HOT_CUE,
                slot=0,
                name="Intro Beat",
                color=RGBColor(40, 226, 20),
            ),
            CuePoint(
                position_ms=32000.0,
                cue_type=CueType.HOT_CUE,
                slot=7,
                name="Slot H Drop",
                color=RGBColor(12, 200, 145),
            ),
            CuePoint(
                position_ms=45000.0,
                cue_type=CueType.MEMORY_CUE,
                slot=None,
                name="Bäsline Break",
                color=RGBColor(255, 200, 0),
            ),
            CuePoint(
                position_ms=64000.0,
                cue_type=CueType.LOOP,
                slot=1,
                end_ms=72000.0,
                name="Vocal Loop",
                color=RGBColor(48, 90, 255),
            ),
            CuePoint(
                position_ms=128000.0,
                cue_type=CueType.LOOP,
                slot=None,
                end_ms=136000.0,
                name="Outro Memory Loop",
                color=RGBColor(170, 50, 255),
            ),
        ],
    )

    t2 = Track(
        track_id="2",
        file_path=str(audio2),
        title="Björk — Hyperballad",
        artist="Björk",
        album="Post",
        genre="Electronic",
        label="One Little Indian",
        bpm=132.5,
        musical_key="11B",
        duration_ms=295000.0,
        sample_rate=48000,
        bitrate=1040,
        file_size=audio2.stat().st_size,
        year=1995,
        rating=4,
        play_count=9,
        color=RGBColor(48, 90, 255),
        beatgrid=BeatGrid(
            markers=[BeatMarker(position_ms=50.0, bpm=132.5, beat_number=1, meter="4/4")]
        ),
        cues=[
            CuePoint(
                position_ms=10000.0,
                cue_type=CueType.HOT_CUE,
                slot=0,
                name="Kick 東京",
                color=RGBColor(255, 115, 0),
            )
        ],
    )

    root = PlaylistNode(
        name="ROOT",
        is_folder=True,
        children=[
            PlaylistNode(
                name="Club",
                is_folder=True,
                children=[
                    PlaylistNode(name="House Warmup", is_folder=False, track_ids=["1"]),
                    PlaylistNode(name="Peak Techno", is_folder=False, track_ids=["1", "2"]),
                ],
            ),
            PlaylistNode(name="Favorites", is_folder=False, track_ids=["2"]),
        ],
    )

    lib = Library(source_format=FormatId.REKORDBOX_USB, root_playlist=root)
    lib.add_track(t1)
    lib.add_track(t2)
    return lib


def test_adapter_registration_and_capabilities() -> None:
    adapter = get_adapter(FormatId.REKORDBOX_USB)
    assert isinstance(adapter, RekordboxUSBAdapter)
    assert adapter.format_id == FormatId.REKORDBOX_USB
    assert adapter.display_name == "Rekordbox USB (CDJ/XDJ)"
    caps = adapter.capabilities
    assert caps.can_read is True
    assert caps.can_write is True
    assert caps.supports_hot_cues is True
    assert caps.supports_memory_cues is True
    assert caps.supports_loops is True
    assert caps.supports_dynamic_beatgrid is True
    assert caps.supports_track_colors is True
    assert caps.supports_cue_colors is True
    assert caps.supports_nested_playlists is True
    assert caps.is_directory_target is True


def test_devicesql_string_roundtrip() -> None:
    samples = [
        "",
        "House",
        "A" * 126,
        "B" * 200,  # Long ASCII (> 126 bytes, 0x40 header)
        "Björk — Hyperballad",  # UTF-16LE (0x90 header)
        "東京テクノ Night",
    ]
    for s in samples:
        encoded = encode_device_sql_string(s)
        assert decode_device_sql_string(encoded, 0) == s


def test_binary_export_pdb_and_usbanlz_roundtrip(tmp_path: Path) -> None:
    usb_root = tmp_path / "usb_drive"
    lib = _sample_usb_library(usb_root)
    adapter = RekordboxUSBAdapter()

    res = adapter.write(lib, str(usb_root), ConversionOptions(create_backup=False))
    assert res.success is True
    assert res.tracks_written == 2
    assert res.playlists_written == 3
    assert res.hot_cues_written == 3
    assert res.memory_cues_written == 1
    assert res.loops_written == 2
    assert res.beatgrids_written == 2
    assert res.dynamic_beatgrids_written == 1

    pdb_path = usb_root / "PIONEER" / "rekordbox" / "export.pdb"
    ext_pdb_path = usb_root / "PIONEER" / "rekordbox" / "exportExt.pdb"
    xml_path = usb_root / "PIONEER" / "rekordbox" / "rekordbox.xml"
    assert pdb_path.is_file()
    assert ext_pdb_path.is_file()
    assert xml_path.is_file()

    for sname in SETTING_FILENAMES:
        sp = usb_root / "PIONEER" / sname
        assert sp.is_file(), f"Missing {sname}"
        assert validate_settings_dat_bytes(sname, sp.read_bytes())

    assert validate_rekordbox_usb(str(usb_root)) == []

    # Verify DeviceSQL binary structure (Little-Endian 4096-byte pages + IndexPages + empty_candidates)
    pdb_bytes = pdb_path.read_bytes()
    assert len(pdb_bytes) % PDB_PAGE_SIZE == 0
    _, len_page, num_tables, next_unused, _, _, _ = struct.unpack_from("<7I", pdb_bytes, 0)
    assert len_page == 4096
    assert num_tables == 20
    assert next_unused > len(pdb_bytes) // PDB_PAGE_SIZE

    parsed_pdb = parse_export_pdb(pdb_bytes)
    assert len(parsed_pdb["tracks"]) == 2
    assert parsed_pdb["tracks"][0]["file_path"] == "/Contents/Artist A/Club EP/Track_One.mp3"
    assert parsed_pdb["tracks"][0]["tempo_centi"] == 12425
    expected_subdir = compute_anlz_subdir("/Contents/Artist A/Club EP/Track_One.mp3")
    assert parsed_pdb["tracks"][0]["analyze_path"] == f"/PIONEER/USBANLZ/{expected_subdir}/ANLZ0000.DAT"

    # Verify Big-Endian PMAI ANLZ0000.DAT, ANLZ0000.EXT, and ANLZ0000.2EX
    dat_rel = parsed_pdb["tracks"][0]["analyze_path"].lstrip("/")
    dat_file = usb_root.joinpath(*dat_rel.split("/"))
    ext_file = dat_file.with_suffix(".EXT")
    two_ex_file = dat_file.with_suffix(".2EX")
    assert dat_file.is_file()
    assert ext_file.is_file()
    assert two_ex_file.is_file()
    assert dat_file.read_bytes()[:4] == b"PMAI"
    assert ext_file.read_bytes()[:4] == b"PMAI"
    assert two_ex_file.read_bytes()[:4] == b"PMAI"

    dat_parsed = parse_usbanlz_file(dat_file.read_bytes())
    ext_parsed = parse_usbanlz_file(ext_file.read_bytes())
    assert dat_parsed["ppth"] == "/Contents/Artist A/Club EP/Track_One.mp3"
    assert ext_parsed["ppth"] == "/Contents/Artist A/Club EP/Track_One.mp3"
    assert dat_parsed["beatgrid"].is_dynamic is True
    assert len(ext_parsed["cues"]) == 5

    # Read back strictly read-only from multiple accepted entry points
    pdb_hash_before = _sha256(pdb_path)
    for source in (
        str(usb_root),
        str(usb_root / "PIONEER"),
        str(pdb_path),
    ):
        rb_lib = adapter.read(source)
        assert rb_lib.source_format == FormatId.REKORDBOX_USB
        assert len(rb_lib.tracks) == 2

        rt1 = rb_lib.find_track_by_path(str(usb_root / "Contents" / "Artist A" / "Club EP" / "Track_One.mp3"))
        rt2 = rb_lib.find_track_by_path(str(usb_root / "Contents" / "Bjork" / "Post" / "Hyperballad.flac"))
        assert rt1 is not None and rt2 is not None

        assert rt1.title == "Track One"
        assert rt1.artist == "Artist A"
        assert rt1.album == "Club EP"
        assert rt1.genre == "House"
        assert rt1.label == "Defected"
        assert rt1.remixer == "Remixer R"
        assert rt1.composer == "Composer C"
        assert rt1.bpm == pytest.approx(124.25, abs=0.01)
        assert rt1.musical_key == "8A"
        assert rt1.rating == 5
        assert rt1.play_count == 17
        assert rt1.bitrate == 320
        assert rt1.sample_rate == 44100
        assert rt1.duration_ms == pytest.approx(360000.0, abs=1000.0)
        assert rt1.color is not None

        assert rt2.title == "Björk — Hyperballad"
        assert rt2.artist == "Björk"
        assert rt2.sample_rate == 48000
        assert rt2.beatgrid.is_dynamic is False
        assert rt2.beatgrid.primary_bpm == pytest.approx(132.5, abs=0.01)

        # Dynamic beatgrid preserved
        assert rt1.beatgrid.is_dynamic is True
        assert len(rt1.beatgrid.markers) == 2
        assert rt1.beatgrid.markers[0].bpm == pytest.approx(124.25, abs=0.01)
        assert rt1.beatgrid.markers[1].bpm == pytest.approx(126.5, abs=0.01)

        # Hot cues 0..7, memory cues, loops, RGB colors, UTF-16BE labels
        hot = {c.slot: c for c in rt1.cues if c.cue_type == CueType.HOT_CUE}
        assert set(hot.keys()) == {0, 7}
        assert hot[7].name == "Slot H Drop"
        assert hot[7].color == RGBColor(12, 200, 145)

        mem = [c for c in rt1.cues if c.cue_type == CueType.MEMORY_CUE]
        assert len(mem) == 1
        assert mem[0].name == "Bäsline Break"
        assert mem[0].color == RGBColor(255, 200, 0)

        loops = [c for c in rt1.cues if c.is_loop]
        assert len(loops) == 2
        hot_loop = next(c for c in loops if c.slot == 1)
        mem_loop = next(c for c in loops if c.slot is None)
        assert hot_loop.end_ms == pytest.approx(72000.0, abs=5.0)
        assert hot_loop.color == RGBColor(48, 90, 255)
        assert mem_loop.end_ms == pytest.approx(136000.0, abs=5.0)

        rt2_hot = [c for c in rt2.cues if c.cue_type == CueType.HOT_CUE]
        assert rt2_hot[0].name == "Kick 東京"

        # Nested playlists preserved
        pl_map = {path: node for path, node in rb_lib.root_playlist.iter_playlists()}
        assert set(pl_map.keys()) == {"Club/House Warmup", "Club/Peak Techno", "Favorites"}
        assert len(pl_map["Club/Peak Techno"].track_ids) == 2

    assert _sha256(pdb_path) == pdb_hash_before


def test_multipage_pagination_and_row_groups(tmp_path: Path) -> None:
    """Verify >35 tracks span multiple 4096-byte pages and multiple 16-row groups."""
    usb_root = tmp_path / "big_usb"
    lib = Library(source_format=FormatId.REKORDBOX_USB)
    pl_ids: list[str] = []
    for i in range(1, 41):
        audio = usb_root / "Contents" / f"Artist_{i:02d}" / f"Track_{i:02d}.mp3"
        audio.parent.mkdir(parents=True, exist_ok=True)
        audio.write_bytes(b"MP3" * 16)
        tid = str(i)
        pl_ids.append(tid)
        lib.add_track(
            Track(
                track_id=tid,
                file_path=str(audio),
                title=f"Long Title Number {i:02d} (Extended Club Mix)",
                artist=f"Artist {i:02d}",
                album=f"Album {i:02d}",
                genre="Techno",
                bpm=130.0 + i * 0.1,
                duration_ms=240000.0,
            )
        )
    lib.root_playlist = PlaylistNode(
        name="ROOT",
        is_folder=True,
        children=[PlaylistNode(name="Big Crate", track_ids=pl_ids)],
    )

    adapter = RekordboxUSBAdapter()
    res = adapter.write(lib, str(usb_root), ConversionOptions(create_backup=False))
    assert res.success is True
    assert res.tracks_written == 40

    pdb_bytes = (usb_root / "PIONEER" / "rekordbox" / "export.pdb").read_bytes()
    assert len(pdb_bytes) > PDB_PAGE_SIZE * 4  # Multiple data pages allocated

    rb = adapter.read(str(usb_root))
    assert len(rb.tracks) == 40
    pls = dict(rb.root_playlist.iter_playlists())
    assert len(pls["Big Crate"].track_ids) == 40


def test_xml_fallback_when_pdb_absent(tmp_path: Path) -> None:
    usb_root = tmp_path / "xml_only_usb"
    lib = _sample_usb_library(usb_root)
    adapter = RekordboxUSBAdapter()
    adapter.write(lib, str(usb_root), ConversionOptions(create_backup=False))

    pdb_path = usb_root / "PIONEER" / "rekordbox" / "export.pdb"
    pdb_path.unlink()
    assert not pdb_path.exists()

    fallback = adapter.read(str(usb_root))
    assert fallback.source_format == FormatId.REKORDBOX_USB
    assert len(fallback.tracks) == 2
    assert {p for p, _ in fallback.root_playlist.iter_playlists()} == {
        "Club/House Warmup",
        "Club/Peak Techno",
        "Favorites",
    }


def test_dry_run_and_incremental_merge(tmp_path: Path) -> None:
    usb_root = tmp_path / "merge_usb"
    adapter = RekordboxUSBAdapter()
    lib1 = _sample_usb_library(usb_root)

    # 1. Dry-run creates ZERO files on disk
    dry_res = adapter.write(
        lib1,
        str(usb_root),
        ConversionOptions(dry_run=True, create_backup=False),
    )
    assert dry_res.success is True
    assert dry_res.dry_run is True
    assert dry_res.tracks_written == 2
    assert dry_res.tracks_added == 2
    assert dry_res.playlists_written == 3
    assert not (usb_root / "PIONEER").exists()

    # 2. Seed initial USB library
    res1 = adapter.write(
        lib1,
        str(usb_root),
        ConversionOptions(incremental_merge=False, create_backup=False),
    )
    assert res1.tracks_added == 2

    # 3. Incremental merge: update Track One + add Track Three in new playlist
    audio3 = usb_root / "Contents" / "New Artist" / "Track_Three.mp3"
    audio3.parent.mkdir(parents=True, exist_ok=True)
    audio3.write_bytes(b"MP3_3" * 32)
    t1_updated = Track(
        track_id="u1",
        file_path=str(usb_root / "Contents" / "Artist A" / "Club EP" / "Track_One.mp3"),
        title="Track One (Remastered)",
        artist="Artist A",
        bpm=125.0,
        musical_key="9A",
        duration_ms=360000.0,
        cues=[CuePoint(5000.0, CueType.HOT_CUE, slot=2, name="New Cue", color=RGBColor(230, 40, 40))],
    )
    t3 = Track(
        track_id="u3",
        file_path=str(audio3),
        title="Track Three",
        artist="New Artist",
        bpm=128.0,
        musical_key="5A",
        duration_ms=210000.0,
    )
    lib2 = Library(
        source_format=FormatId.REKORDBOX_USB,
        root_playlist=PlaylistNode(
            name="ROOT",
            is_folder=True,
            children=[PlaylistNode(name="New Additions", track_ids=["u1", "u3"])],
        ),
    )
    lib2.add_track(t1_updated)
    lib2.add_track(t3)

    merge_res = adapter.write(
        lib2,
        str(usb_root),
        ConversionOptions(incremental_merge=True, create_backup=False),
    )
    assert merge_res.success is True
    assert merge_res.tracks_updated == 1
    assert merge_res.tracks_added == 1
    assert merge_res.tracks_written == 3

    merged = adapter.read(str(usb_root))
    assert len(merged.tracks) == 3
    rt1 = merged.find_track_by_path(str(usb_root / "Contents" / "Artist A" / "Club EP" / "Track_One.mp3"))
    assert rt1 is not None
    assert rt1.title == "Track One (Remastered)"
    assert any(c.name == "New Cue" for c in rt1.cues)
    assert {p for p, _ in merged.root_playlist.iter_playlists()} == {
        "Club/House Warmup",
        "Club/Peak Techno",
        "Favorites",
        "New Additions",
    }


def test_demo_library_roundtrip_preserves_dynamic_beatgrid_and_cues(tmp_path: Path) -> None:
    demo = create_demo_library()
    usb_root = tmp_path / "demo_usb"
    adapter = RekordboxUSBAdapter()

    res = adapter.write(demo, str(usb_root), ConversionOptions(create_backup=False))
    assert res.success is True
    assert res.tracks_written == 12

    rb = adapter.read(str(usb_root))
    assert len(rb.tracks) == 12
    assert {p for p, _ in rb.root_playlist.iter_playlists()} == {
        p for p, _ in demo.root_playlist.iter_playlists()
    }

    t101 = rb.find_track_by_path(demo.tracks["101"].file_path)
    t401 = rb.find_track_by_path(demo.tracks["401"].file_path)
    assert t101 is not None and t401 is not None
    assert len([c for c in t101.cues if c.cue_type == CueType.HOT_CUE]) == 4
    assert len([c for c in t101.cues if c.cue_type == CueType.MEMORY_CUE]) == 1
    assert len([c for c in t101.cues if c.is_loop]) == 1
    assert t401.beatgrid.is_dynamic is True
    assert len(t401.beatgrid.markers) >= 3
    # Demo tracks live at C:\Users\DJ\... outside usb_root, so filter out the off-USB FilePath warning
    struct_errors = [
        e for e in validate_rekordbox_usb(str(usb_root)) if "has invalid FilePath" not in e
    ]
    assert struct_errors == []


def test_dat_only_fallback_and_conversion_options(tmp_path: Path) -> None:
    """Verify PCOB+PQTZ in ANLZ0000.DAT works without .EXT and ConversionOptions flags work."""
    usb_root = tmp_path / "dat_only_usb"
    lib = _sample_usb_library(usb_root)
    adapter = RekordboxUSBAdapter()

    # Write with all features enabled, then delete .EXT files to test .DAT PCOB+PQTZ reading
    adapter.write(lib, str(usb_root), ConversionOptions(create_backup=False))
    for ext_file in (usb_root / "PIONEER" / "USBANLZ").rglob("ANLZ0000.EXT"):
        ext_file.unlink()

    rb_dat = adapter.read(str(usb_root / "PIONEER" / "rekordbox"))
    rt1 = rb_dat.find_track_by_path(
        str(usb_root / "Contents" / "Artist A" / "Club EP" / "Track_One.mp3")
    )
    assert rt1 is not None
    assert len([c for c in rt1.cues if c.cue_type == CueType.HOT_CUE]) == 2
    assert len([c for c in rt1.cues if c.cue_type == CueType.MEMORY_CUE]) == 1
    assert len([c for c in rt1.cues if c.is_loop]) == 2
    assert rt1.beatgrid.is_dynamic is True

    # Write filtered subset with cue_offset_ms and disabled flags
    filtered_usb = tmp_path / "filtered_usb"
    opts = ConversionOptions(
        selected_playlists=["Favorites"],
        include_hot_cues=True,
        include_memory_cues=False,
        include_loops=False,
        include_beatgrids=False,
        include_colors=False,
        include_ratings_plays=False,
        cue_offset_ms=50.0,
        key_format="open_key",
        create_backup=False,
    )
    res = adapter.write(lib, str(filtered_usb), opts)
    assert res.success is True
    assert res.tracks_written == 1
    assert res.playlists_written == 1

    filtered_read = adapter.read(str(filtered_usb))
    assert len(filtered_read.tracks) == 1
    ft2 = next(iter(filtered_read.tracks.values()))
    assert ft2.rating == 0
    assert ft2.play_count == 0
    assert ft2.color is None
    assert ft2.beatgrid.markers == []
    assert ft2.cues[0].position_ms == pytest.approx(10050.0, abs=1.0)


def test_detect_default_paths_is_read_only() -> None:
    adapter = RekordboxUSBAdapter()
    detected = adapter.detect_default_paths()
    assert isinstance(detected, list)


def test_large_library_over_2048_tracks_and_extreme_values(tmp_path: Path) -> None:
    """Regression test for >2,048 tracks/artists/albums (uint16 index_shift overflow) & extreme fields."""
    usb_root = tmp_path / "large_usb"
    lib = Library(source_format=FormatId.ENGINE_DJ)
    track_count = 2100

    for i in range(1, track_count + 1):
        audio_path = usb_root / "Contents" / f"Artist_{i:04d}" / f"Album_{i:04d}" / f"Track_{i:04d}.mp3"
        cues = []
        beatgrid = BeatGrid()
        if i == 1:
            cues = [
                CuePoint(
                    position_ms=1000.0,
                    cue_type=CueType.HOT_CUE,
                    slot=0,
                    name="Intro",
                    color=RGBColor(40, 226, 20),
                )
            ]
            beatgrid = BeatGrid(
                markers=[BeatMarker(position_ms=100.0, bpm=126.0, beat_number=99999)]
            )

        lib.add_track(
            Track(
                track_id=str(i),
                file_path=str(audio_path),
                title=f"Track Title {i:04d}",
                artist=f"Artist {i:04d}",
                album=f"Album {i:04d}",
                genre="House",
                comment=("長いコメント " * 600) if i == 1 else "",
                bpm=126.0,
                musical_key="8A",
                duration_ms=90_000_000.0 if i == 1 else 240_000.0,
                file_size=6_000_000_000 if i == 1 else 8_000_000,
                year=99999 if i == 1 else 2024,
                play_count=100_000 if i == 1 else 1,
                cues=cues,
                beatgrid=beatgrid,
            )
        )

    adapter = RekordboxUSBAdapter()
    res = adapter.write(lib, str(usb_root), ConversionOptions(create_backup=False))
    assert res.success is True
    assert res.tracks_written == track_count

    pdb_path = usb_root / "PIONEER" / "rekordbox" / "export.pdb"
    pdb_bytes = pdb_path.read_bytes()
    assert len(pdb_bytes) % PDB_PAGE_SIZE == 0
    assert validate_rekordbox_usb(str(usb_root)) == []

    rb = adapter.read(str(usb_root))
    assert len(rb.tracks) == track_count
    artists = {t.artist for t in rb.tracks.values() if t.artist}
    albums = {t.album for t in rb.tracks.values() if t.album}
    assert len(artists) == track_count
    assert len(albums) == track_count


def _extract_raw_anlz_sections(data: bytes) -> dict[str, tuple[int, int, bytes]]:
    hlen, flen = struct.unpack_from(">II", data, 4)
    pos = hlen
    sections: dict[str, tuple[int, int, bytes]] = {}
    while pos + 12 <= min(len(data), flen):
        tag = data[pos : pos + 4].decode("ascii", "replace")
        sh, st = struct.unpack_from(">II", data, pos + 4)
        sections[tag] = (sh, st, data[pos : pos + st])
        pos += st
    return sections


def _assert_valid_pioneer_waveform_invariants(
    dat_bytes: bytes, ext_bytes: bytes, two_ex_bytes: bytes, expected_detail_cols: int
) -> dict[str, bytes]:
    sdat = _extract_raw_anlz_sections(dat_bytes)
    sext = _extract_raw_anlz_sections(ext_bytes)
    s2ex = _extract_raw_anlz_sections(two_ex_bytes)

    # PWAV: 400B, low 5 bits height (0..31), high 3 bits whiteness (0..7)
    pwav_body = sdat["PWAV"][2][sdat["PWAV"][0] :]
    assert len(pwav_body) == 400
    assert all(0 <= (b & 0x1F) <= 31 and 0 <= ((b >> 5) & 0x07) <= 7 for b in pwav_body)

    # PWV2: 100B, all values strictly in 0..15
    pwv2_body = sdat["PWV2"][2][sdat["PWV2"][0] :]
    assert len(pwv2_body) == 100
    assert all(0 <= b <= 15 for b in pwv2_body)

    # PWV3: detail_cols bytes, same (whiteness3 << 5) | height5 layout
    pwv3_body = sext["PWV3"][2][sext["PWV3"][0] :]
    assert len(pwv3_body) == expected_detail_cols
    assert all(0 <= (b & 0x1F) <= 31 and 0 <= ((b >> 5) & 0x07) <= 7 for b in pwv3_body)

    # PWV4: 1200 x 6B, d0 and d2..d5 strictly in 0..127 (NEVER >= 128), d1 == (-d0)&0xFF if d0 > 0 else 0
    pwv4_body = sext["PWV4"][2][sext["PWV4"][0] :]
    assert len(pwv4_body) == 1200 * 6
    for i in range(0, len(pwv4_body), 6):
        d0, d1, d2, d3, d4, d5 = pwv4_body[i : i + 6]
        assert 0 <= d0 <= 127
        assert d1 == (((-d0) & 0xFF) if d0 > 0 else 0)
        assert 0 <= d2 <= 127
        assert 0 <= d3 <= 127
        assert 0 <= d4 <= 127
        assert 0 <= d5 <= 127

    # PWV5: detail_cols x 2B BE, low 2 bits == 0
    pwv5_body = sext["PWV5"][2][sext["PWV5"][0] :]
    assert len(pwv5_body) == expected_detail_cols * 2
    for i in range(0, len(pwv5_body), 2):
        val = struct.unpack_from(">H", pwv5_body, i)[0]
        assert (val & 0x03) == 0

    # PWV6: 1200 x 3B, ALL bytes strictly in 0..72 (NEVER >= 128)
    pwv6_body = s2ex["PWV6"][2][s2ex["PWV6"][0] :]
    assert len(pwv6_body) == 1200 * 3
    assert all(0 <= b <= 72 for b in pwv6_body)

    # PWV7: detail_cols x 3B, ALL bytes strictly in 0..127 (NEVER >= 128)
    pwv7_body = s2ex["PWV7"][2][s2ex["PWV7"][0] :]
    assert len(pwv7_body) == expected_detail_cols * 3
    assert all(0 <= b <= 127 for b in pwv7_body)

    # PWVC: exact Rekordbox calibration header (0, 80, 100, 100)
    sh_c, st_c, raw_c = s2ex["PWVC"]
    assert (sh_c, st_c) == (14, 20)
    assert struct.unpack(">4H", raw_c[12:20]) == (0, 80, 100, 100)

    return {
        "PWAV": pwav_body,
        "PWV2": pwv2_body,
        "PWV3": pwv3_body,
        "PWV4": pwv4_body,
        "PWV5": pwv5_body,
        "PWV6": pwv6_body,
        "PWV7": pwv7_body,
    }


def test_usbanlz_real_and_fallback_waveforms_match_pioneer_byte_invariants(tmp_path: Path) -> None:
    opts = ConversionOptions(create_backup=False)
    detail_cols = 150 * 60  # 60s track -> 9,000 cols

    # Track A: loud bass kicks in first half (low=255), quiet breakdown in second half (10)
    wf_a = bytearray(1024 * 3)
    for i in range(1024):
        ofs = i * 3
        if i < 512:
            wf_a[ofs], wf_a[ofs + 1], wf_a[ofs + 2] = 255, 80, 20
        else:
            wf_a[ofs], wf_a[ofs + 1], wf_a[ofs + 2] = 10, 12, 15

    # Track B: quiet intro first half (15), bright high-hat outro second half (high=255)
    wf_b = bytearray(1024 * 3)
    for i in range(1024):
        ofs = i * 3
        if i < 512:
            wf_b[ofs], wf_b[ofs + 1], wf_b[ofs + 2] = 15, 10, 10
        else:
            wf_b[ofs], wf_b[ofs + 1], wf_b[ofs + 2] = 40, 180, 255

    tr_a = Track(
        track_id="a",
        file_path=str(tmp_path / "a.mp3"),
        title="Track A",
        duration_ms=60000.0,
        bpm=126.0,
        extra={"waveform_overview_rgb_b64": base64.b64encode(bytes(wf_a)).decode("ascii")},
    )
    tr_b = Track(
        track_id="b",
        file_path=str(tmp_path / "b.mp3"),
        title="Track B",
        duration_ms=60000.0,
        bpm=126.0,
        extra={"waveform_overview_rgb_b64": base64.b64encode(bytes(wf_b)).decode("ascii")},
    )
    tr_fallback = Track(
        track_id="f",
        file_path=str(tmp_path / "f.mp3"),
        title="Fallback Track",
        duration_ms=60000.0,
        bpm=126.0,
    )

    dat_a, ext_a, two_ex_a = build_usbanlz_files("/Contents/a.mp3", tr_a, opts)
    dat_b, ext_b, two_ex_b = build_usbanlz_files("/Contents/b.mp3", tr_b, opts)
    dat_f, ext_f, two_ex_f = build_usbanlz_files("/Contents/f.mp3", tr_fallback, opts)

    tags_a = _assert_valid_pioneer_waveform_invariants(dat_a, ext_a, two_ex_a, detail_cols)
    tags_b = _assert_valid_pioneer_waveform_invariants(dat_b, ext_b, two_ex_b, detail_cols)
    _assert_valid_pioneer_waveform_invariants(dat_f, ext_f, two_ex_f, detail_cols)

    # Distinct tracks MUST produce distinct waveforms in EVERY Pioneer waveform tag
    for tag in ("PWAV", "PWV2", "PWV3", "PWV4", "PWV5", "PWV6", "PWV7"):
        assert tags_a[tag] != tags_b[tag], f"{tag} was identical across distinct tracks"

    # PWAV height check: loud first half > quiet second half on Track A
    assert (tags_a["PWAV"][10] & 0x1F) > (tags_a["PWAV"][350] & 0x1F)

    # PWV5 Red=Low / Blue=High check: bass-heavy col 10 on Track A has red3 > blue3
    p5_val = struct.unpack_from(">H", tags_a["PWV5"], 10 * 2)[0]
    red3 = (p5_val >> 13) & 0x07
    blue3 = (p5_val >> 7) & 0x07
    assert red3 > blue3

    # End-to-end Engine DJ -> Rekordbox USB -> Engine DJ + .djcu archive roundtrip
    usb_root = tmp_path / "wf_roundtrip_usb"
    audio_a = usb_root / "Contents" / "a.mp3"
    audio_b = usb_root / "Contents" / "b.mp3"
    audio_a.parent.mkdir(parents=True, exist_ok=True)
    audio_a.write_bytes(b"AUDIO_A")
    audio_b.write_bytes(b"AUDIO_B")
    tr_a.file_path = str(audio_a)
    tr_b.file_path = str(audio_b)

    lib_src = Library(source_format=FormatId.ENGINE_DJ)
    lib_src.add_track(tr_a)
    lib_src.add_track(tr_b)

    rb_adapter = RekordboxUSBAdapter()
    rb_adapter.write(lib_src, str(usb_root), opts)
    assert validate_rekordbox_usb(str(usb_root)) == []

    rb_read = rb_adapter.read(str(usb_root))
    rt_a = rb_read.find_track_by_path(str(audio_a))
    rt_b = rb_read.find_track_by_path(str(audio_b))
    assert rt_a is not None and rt_b is not None
    assert "waveform_overview_rgb_b64" in rt_a.extra
    assert "waveform_overview_rgb_b64" in rt_b.extra
    assert rt_a.extra["waveform_overview_rgb_b64"] != rt_b.extra["waveform_overview_rgb_b64"]

    eng_dir = tmp_path / "Engine Library Out"
    eng_res = EngineDJAdapter().write(rb_read, str(eng_dir), opts)
    assert eng_res.success is True
    eng_read = EngineDJAdapter().read(str(eng_dir))
    assert eng_read.find_track_by_path(str(audio_a)).extra["waveform_overview_rgb_b64"] != (
        eng_read.find_track_by_path(str(audio_b)).extra["waveform_overview_rgb_b64"]
    )

    arc_path = tmp_path / "out.djcu"
    arc_res = DJCUArchiveAdapter().write(lib_src, str(arc_path), opts)
    assert arc_res.success is True
    assert arc_path.is_file()


def test_playlist_hierarchy_sibling_order_and_track_order_preserved(tmp_path: Path) -> None:
    """Non-alphabetical sibling folders/playlists, >16 tracks/playlists per page, and duplicate names."""
    from djcu2.adapters.rekordbox_xml import RekordboxXMLAdapter

    usb_root = tmp_path / "order_usb"
    lib = Library(source_format=FormatId.REKORDBOX_USB)

    # Create 22 tracks (>16 rows -> spans 2 RowGroups on a single PDB page)
    tids: list[str] = []
    for i in range(1, 23):
        audio = usb_root / "Contents" / f"Track_{i:02d}.mp3"
        audio.parent.mkdir(parents=True, exist_ok=True)
        audio.write_bytes(b"MP3DATA" * 16)
        tid = f"tr_{i:02d}"
        tids.append(tid)
        lib.add_track(
            Track(
                track_id=tid,
                file_path=str(audio),
                title=f"Song {i:02d}",
                artist=f"Artist {i:02d}",
                bpm=125.0,
                duration_ms=180000.0,
            )
        )

    # Deliberately non-ID-sorted track orders
    rev_all = list(reversed(tids))
    zig_zag = [tids[9], tids[0], tids[21], tids[4], tids[15], tids[2]]

    # Deliberately non-alphabetical folder/playlist sibling order + duplicate leaf names + >16 tree nodes
    extra_playlists = [
        PlaylistNode(name=f"Z_Extra_{k:02d}", is_folder=False, track_ids=[tids[k % 22]])
        for k in range(18, 0, -1)
    ]
    lib.root_playlist = PlaylistNode(
        name="ROOT",
        is_folder=True,
        children=[
            PlaylistNode(
                name="Zebra Folder",
                is_folder=True,
                children=[
                    PlaylistNode(name="Shared Name", is_folder=False, track_ids=zig_zag),
                    PlaylistNode(name="Zulu Set", is_folder=False, track_ids=rev_all),
                    PlaylistNode(name="Alpha Set", is_folder=False, track_ids=[tids[2], tids[18], tids[0]]),
                ],
            ),
            PlaylistNode(name="Middle Standalone", is_folder=False, track_ids=[tids[20], tids[5], tids[11]]),
            PlaylistNode(
                name="Alpha Folder",
                is_folder=True,
                children=[
                    PlaylistNode(name="Shared Name", is_folder=False, track_ids=[tids[11], tids[3], tids[19]]),
                    *extra_playlists,
                ],
            ),
        ],
    )

    adapter = RekordboxUSBAdapter()
    res = adapter.write(lib, str(usb_root), ConversionOptions(create_backup=False))
    assert res.success is True
    assert validate_rekordbox_usb(str(usb_root)) == []

    # Verify parse_export_pdb reads >16 tracks in logical slot order (not reversed RowGroups!)
    parsed_pdb = parse_export_pdb((usb_root / "PIONEER" / "rekordbox" / "export.pdb").read_bytes())
    assert [t["title"] for t in parsed_pdb["tracks"]] == [f"Song {i:02d}" for i in range(1, 23)]

    def _snapshot(root: PlaylistNode, id_to_title: dict[str, str]) -> list[tuple[str, bool, list[str]]]:
        out: list[tuple[str, bool, list[str]]] = []

        def _walk(node: PlaylistNode, prefix: str) -> None:
            path = f"{prefix}/{node.name}" if prefix else node.name
            out.append((path, node.is_folder, [id_to_title[tid] for tid in node.track_ids]))
            for ch in node.children:
                _walk(ch, path)

        for ch in root.children:
            _walk(ch, "")
        return out

    expected_snapshot = _snapshot(
        lib.root_playlist,
        {tid: tr.title for tid, tr in lib.tracks.items()},
    )

    # 1. Read back export.pdb
    rb_usb = adapter.read(str(usb_root))
    usb_snapshot = _snapshot(
        rb_usb.root_playlist,
        {tid: tr.title for tid, tr in rb_usb.tracks.items()},
    )
    assert usb_snapshot == expected_snapshot

    # 2. Read back companion PIONEER/rekordbox/rekordbox.xml
    companion_xml = usb_root / "PIONEER" / "rekordbox" / "rekordbox.xml"
    rb_xml = RekordboxXMLAdapter().read(str(companion_xml))
    xml_snapshot = _snapshot(
        rb_xml.root_playlist,
        {tid: tr.title for tid, tr in rb_xml.tracks.items()},
    )
    assert xml_snapshot == expected_snapshot

    # 3. Incremental merge preserves incoming sibling order first, untouched nodes after, and incoming track order
    merge_lib = Library(source_format=FormatId.REKORDBOX_USB)
    for i in (1, 2, 3):
        tid = f"m_{i}"
        cloned = copy.deepcopy(lib.tracks[f"tr_{i:02d}"])
        cloned.track_id = tid
        merge_lib.add_track(cloned)
    merge_lib.root_playlist = PlaylistNode(
        name="ROOT",
        is_folder=True,
        children=[
            PlaylistNode(name="Middle Standalone", is_folder=False, track_ids=["m_3", "m_1", "m_2"]),
            PlaylistNode(name="Brand New First", is_folder=False, track_ids=["m_2", "m_3"]),
        ],
    )
    adapter.write(
        merge_lib,
        str(usb_root),
        ConversionOptions(incremental_merge=True, create_backup=False),
    )
    merged = adapter.read(str(usb_root))
    top_names = [n.name for n in merged.root_playlist.children]
    assert top_names == ["Middle Standalone", "Brand New First", "Zebra Folder", "Alpha Folder"]
    merged_mid = merged.root_playlist.children[0]
    assert [merged.tracks[tid].title for tid in merged_mid.track_ids] == [
        "Song 03",
        "Song 01",
        "Song 02",
    ]


def test_hybrid_folder_tracks_and_orphan_cycle_resilience(tmp_path: Path) -> None:
    """Hybrid folder+tracks split into '<Folder> (Tracks)' consistently across filter, USB, and XML."""
    from djcu2.adapters.rekordbox_xml import RekordboxXMLAdapter

    usb_root = tmp_path / "hybrid_usb"
    lib = _sample_usb_library(usb_root)
    # Make 'Club' a hybrid folder with direct tracks in reverse order + child playlists
    club = lib.root_playlist.children[0]
    club.track_ids = ["2", "1"]

    # filter_by_playlists on hybrid folder must preserve direct tracks & deterministic track order
    filtered = lib.filter_by_playlists({"Club"})
    assert list(filtered.tracks.keys()) == ["1", "2"]
    assert filtered.root_playlist.children[0].track_ids == ["2", "1"]

    # Write to Rekordbox USB -> validate -> read back
    adapter = RekordboxUSBAdapter()
    res = adapter.write(lib, str(usb_root), ConversionOptions(create_backup=False))
    assert res.success is True
    assert res.playlists_written == 4  # Club (Tracks), House Warmup, Peak Techno, Favorites
    assert validate_rekordbox_usb(str(usb_root)) == []

    rb = adapter.read(str(usb_root))
    rb_club = rb.root_playlist.children[0]
    assert rb_club.is_folder is True
    assert [c.name for c in rb_club.children] == ["Club (Tracks)", "House Warmup", "Peak Techno"]
    assert [rb.tracks[tid].title for tid in rb_club.children[0].track_ids] == [
        "Björk — Hyperballad",
        "Track One",
    ]

    # Standalone Rekordbox XML write -> read produces identical hybrid split
    xml_path = tmp_path / "hybrid.xml"
    xml_adapter = RekordboxXMLAdapter()
    xml_res = xml_adapter.write(lib, str(xml_path), ConversionOptions(incremental_merge=False))
    assert xml_res.success is True
    assert xml_res.playlists_written == 4
    xml_read = xml_adapter.read(str(xml_path))
    xml_club = xml_read.root_playlist.children[0]
    assert [c.name for c in xml_club.children] == ["Club (Tracks)", "House Warmup", "Peak Techno"]
    assert [xml_read.tracks[tid].title for tid in xml_club.children[0].track_ids] == [
        "Björk — Hyperballad",
        "Track One",
    ]

    # Orphan & cycle resilience in _build_playlist_tree
    synthetic_lib = Library(source_format=FormatId.REKORDBOX_USB)
    synthetic_lib.add_track(copy.deepcopy(lib.tracks["1"]))
    tree_rows = [
        {"id": 10, "parent_id": 999, "sort_order": 0, "is_folder": False, "name": "Orphan"},
        {"id": 20, "parent_id": 21, "sort_order": 0, "is_folder": True, "name": "CycleA"},
        {"id": 21, "parent_id": 20, "sort_order": 0, "is_folder": True, "name": "CycleB"},
        {"id": 30, "parent_id": 0, "sort_order": 0, "is_folder": True, "name": "HybridPdb"},
    ]
    entry_rows = [
        {"entry_index": 1, "track_id": 1, "playlist_id": 10},
        {"entry_index": 1, "track_id": 1, "playlist_id": 30},
    ]
    adapter._build_playlist_tree(synthetic_lib, tree_rows, entry_rows, {1: "1"})
    names = [n.name for n in synthetic_lib.root_playlist.children]
    assert "Orphan" in names
    assert "HybridPdb" in names
    assert any("CycleA" in n or "CycleB" in n for n in names)
    hybrid_node = next(n for n in synthetic_lib.root_playlist.children if n.name == "HybridPdb")
    assert [c.name for c in hybrid_node.children] == ["HybridPdb (Tracks)"]
    assert len(synthetic_lib.warnings) >= 2


