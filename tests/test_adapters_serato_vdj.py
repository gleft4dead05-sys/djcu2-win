"""Tests for SeratoAdapter and VirtualDJAdapter."""

from __future__ import annotations

import base64
from pathlib import Path
import struct

from mutagen.flac import FLAC
from mutagen.id3 import GEOB, ID3, TIT2, TPE1
import pytest

from djcu2.adapters.djay_itunes import DjayProAdapter
from djcu2.adapters.serato import (
    SeratoAdapter,
    decode_beatgrid,
    decode_markers2,
    decode_markers_legacy,
    decode_serato_b64,
    encode_beatgrid,
    encode_markers2,
    encode_markers_legacy,
)
from djcu2.adapters.virtualdj import VirtualDJAdapter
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


def _create_minimal_mp3(path: Path, title: str = "", artist: str = "") -> Path:
    """Create a minimal valid MP3 file with an ID3v2 header and one MPEG frame."""
    id3_header = b"ID3\x03\x00\x00\x00\x00\x00\x00"
    mpeg_frame = b"\xff\xfb\x90\x00" + (b"\x00" * 413)
    path.write_bytes(id3_header + mpeg_frame)
    if title or artist:
        tags = ID3(str(path))
        if title:
            tags.add(TIT2(encoding=3, text=title))
        if artist:
            tags.add(TPE1(encoding=3, text=artist))
        tags.save(str(path))
    return path


def _create_minimal_flac(path: Path) -> Path:
    """Create a minimal valid FLAC file with a single STREAMINFO block."""
    streaminfo_pack = ((44100 << 44) | (1 << 41) | (15 << 36) | 44100).to_bytes(8, "big")
    streaminfo = (
        struct.pack(">HH", 4096, 4096)
        + b"\x00\x00\x00"
        + b"\x00\x00\x00"
        + streaminfo_pack
        + (b"\x00" * 16)
    )
    flac_bytes = b"fLaC" + b"\x80\x00\x00\x22" + streaminfo
    path.write_bytes(flac_bytes)
    return path


def _build_sample_library(mp3_path: Path, missing_path: Path) -> Library:
    lib = Library(source_format=FormatId.REKORDBOX_XML, source_path="demo")

    t1 = Track(
        track_id="t1",
        file_path=str(mp3_path),
        title="Midnight Groove",
        artist="DJ Alpha",
        album="Club Nights",
        genre="Tech House",
        grouping="Peak Time",
        remixer="Beta Remix",
        label="Bassline Recs",
        composer="A. Composer",
        comment="Warm crowd reaction",
        bpm=126.0,
        musical_key="8A",
        duration_ms=245120.0,
        sample_rate=44100,
        bitrate=320,
        year=2024,
        track_number=3,
        rating=5,
        play_count=12,
        color=RGBColor(255, 80, 20),
        date_added="2024-06-15",
        cues=[
            CuePoint(position_ms=1500.0, cue_type=CueType.HOT_CUE, slot=0, name="Intro", color=RGBColor(230, 40, 40)),
            CuePoint(position_ms=32000.0, cue_type=CueType.HOT_CUE, slot=2, name="Drop 1", color=RGBColor(0, 210, 220)),
            CuePoint(
                position_ms=64000.0,
                end_ms=72000.0,
                cue_type=CueType.LOOP,
                slot=0,
                name="Build Loop",
                color=RGBColor(40, 226, 20),
                active_loop=True,
            ),
        ],
        beatgrid=BeatGrid(
            locked=True,
            markers=[
                BeatMarker(position_ms=500.0, bpm=126.0, beat_number=1),
                BeatMarker(position_ms=10500.0, bpm=128.0, beat_number=1),
            ],
        ),
    )

    t2 = Track(
        track_id="t2",
        file_path=str(missing_path),
        title="Offline Anthem",
        artist="DJ Offline",
        album="Demos",
        genre="Techno",
        bpm=132.0,
        musical_key="5A",
        duration_ms=300000.0,
        rating=4,
        play_count=3,
        color=RGBColor(48, 90, 255),
        date_added="2024-07-01",
        cues=[
            CuePoint(position_ms=4000.0, cue_type=CueType.HOT_CUE, slot=1, name="Kick", color=RGBColor(255, 200, 0)),
            CuePoint(
                position_ms=16000.0,
                end_ms=20000.0,
                cue_type=CueType.LOOP,
                slot=1,
                name="4-Bar",
                color=RGBColor(170, 50, 255),
            ),
        ],
        beatgrid=BeatGrid(
            locked=False,
            markers=[BeatMarker(position_ms=250.0, bpm=132.0, beat_number=1)],
        ),
    )

    lib.add_track(t1)
    lib.add_track(t2)

    club_folder = PlaylistNode(
        name="Club",
        is_folder=True,
        children=[
            PlaylistNode(name="Tech House", is_folder=False, track_ids=["t1"]),
            PlaylistNode(
                name="Late Night",
                is_folder=True,
                children=[PlaylistNode(name="Peak", is_folder=False, track_ids=["t1", "t2"])],
            ),
        ],
    )
    warmup = PlaylistNode(name="Warmup", is_folder=False, track_ids=["t2"])
    lib.root_playlist.children.extend([club_folder, warmup])
    return lib


# ---------------------------------------------------------------------------
# Serato Binary Codec Unit Tests
# ---------------------------------------------------------------------------


def test_serato_markers2_codec_and_4n1_b64():
    cues = [
        CuePoint(position_ms=1234.0, cue_type=CueType.HOT_CUE, slot=0, name="Start", color=RGBColor(255, 0, 0)),
        CuePoint(
            position_ms=10000.0,
            end_ms=14000.0,
            cue_type=CueType.LOOP,
            slot=2,
            name="Hook",
            color=RGBColor(0, 255, 128),
            active_loop=True,
        ),
    ]
    encoded = encode_markers2(cues, track_color=RGBColor(10, 20, 30), bpm_locked=True)
    assert encoded.startswith(b"\x01\x01")
    b64_part = encoded[2:].decode("ascii")
    lines = b64_part.split("\n")
    assert all(len(line) <= 72 for line in lines)
    assert len(lines[0]) == 72

    # Verify inner payload contains 0x07 + 470 null bytes trailer
    inner = decode_serato_b64(encoded[2:])
    assert inner.endswith(b"\x07" + (b"\x00" * 470))

    # Simulate Serato's 4n+1 Base64 quirk (extra trailing 'A')
    b64_nospace = b64_part.replace("\n", "").rstrip("=")
    pad_needed = (4 - len(b64_nospace) % 4) % 4
    b64_4n = b64_nospace + ("=" * pad_needed)
    b64_4n1 = b64_4n.rstrip("=") + ("A" * ((1 - len(b64_4n.rstrip("=")) % 4) % 4))
    assert len(b64_4n1) % 4 == 1
    decoded_4n1 = decode_serato_b64(b64_4n1)
    assert decoded_4n1.startswith(b"\x01\x01")

    parsed_cues, track_color, bpm_locked = decode_markers2(encoded)
    assert bpm_locked is True
    assert track_color == RGBColor(10, 20, 30)
    assert len(parsed_cues) == 2
    assert parsed_cues[0].slot == 0
    assert parsed_cues[0].position_ms == 1234.0
    assert parsed_cues[0].name == "Start"
    assert parsed_cues[0].color == RGBColor(255, 0, 0)
    assert parsed_cues[1].is_loop is True
    assert parsed_cues[1].slot == 2
    assert parsed_cues[1].position_ms == 10000.0
    assert parsed_cues[1].end_ms == 14000.0
    assert parsed_cues[1].active_loop is True
    assert parsed_cues[1].name == "Hook"


def test_serato_legacy_markers_and_beatgrid_codecs():
    cues = [
        CuePoint(position_ms=2500.0, cue_type=CueType.HOT_CUE, slot=0, color=RGBColor(200, 10, 20)),
        CuePoint(position_ms=8000.0, end_ms=12000.0, cue_type=CueType.LOOP, slot=0, color=RGBColor(20, 150, 240), active_loop=True),
    ]
    raw_legacy = encode_markers_legacy(cues, track_color=RGBColor(12, 34, 56))
    assert raw_legacy[:2] == b"\x02\x05"
    parsed_cues, parsed_color = decode_markers_legacy(raw_legacy)
    assert parsed_color == RGBColor(12, 34, 56)
    assert len(parsed_cues) == 2
    assert parsed_cues[0].position_ms == 2500.0
    assert parsed_cues[1].is_loop is True
    assert parsed_cues[1].end_ms == 12000.0
    assert parsed_cues[1].active_loop is True

    bg = BeatGrid(
        markers=[
            BeatMarker(position_ms=500.0, bpm=120.0),
            BeatMarker(position_ms=4500.0, bpm=130.0),
        ]
    )
    raw_bg = encode_beatgrid(bg)
    decoded_bg = decode_beatgrid(raw_bg)
    assert decoded_bg.is_dynamic is True
    assert len(decoded_bg.markers) == 2
    assert decoded_bg.markers[0].position_ms == pytest.approx(500.0, abs=1.0)
    assert decoded_bg.markers[0].bpm == pytest.approx(120.0, abs=0.1)
    assert decoded_bg.markers[1].position_ms == pytest.approx(4500.0, abs=1.0)
    assert decoded_bg.markers[1].bpm == pytest.approx(130.0, abs=0.1)


# ---------------------------------------------------------------------------
# SeratoAdapter End-to-End Tests
# ---------------------------------------------------------------------------


def test_serato_adapter_roundtrip_mp3_and_offline_fallback(tmp_path: Path):
    mp3_path = _create_minimal_mp3(tmp_path / "audio" / "track1.mp3" if False else tmp_path / "track1.mp3")
    missing_path = tmp_path / "nonexistent" / "offline_track.mp3"
    lib = _build_sample_library(mp3_path, missing_path)

    serato_dir = tmp_path / "_Serato_"
    adapter = SeratoAdapter()
    opts = ConversionOptions(incremental_merge=False)
    res = adapter.write(lib, str(serato_dir), opts)

    assert res.success is True
    assert res.tracks_written == 2
    assert res.playlists_written == 3
    assert (serato_dir / "database V2").is_file()
    assert (serato_dir / "Subcrates" / "Club%%Tech House.crate").is_file()
    assert (serato_dir / "Subcrates" / "Club%%Late Night%%Peak.crate").is_file()
    assert (serato_dir / "Subcrates" / "Warmup.crate").is_file()
    assert (serato_dir / "djcu2_markers.json").is_file()
    assert any("djcu2_markers.json" in w for w in res.warnings)

    # Verify real GEOB frames were written into the MP3 file
    tags = ID3(str(mp3_path))
    geob_descs = {f.desc for f in tags.getall("GEOB")}
    assert {"Serato Markers2", "Serato Markers_", "Serato BeatGrid"} <= geob_descs

    # Read back and verify full roundtrip
    read_lib = adapter.read(str(serato_dir))
    assert read_lib.source_format == FormatId.SERATO
    assert len(read_lib.tracks) == 2

    rt1 = read_lib.find_track_by_path(str(mp3_path))
    assert rt1 is not None
    assert rt1.title == "Midnight Groove"
    assert rt1.artist == "DJ Alpha"
    assert rt1.album == "Club Nights"
    assert rt1.genre == "Tech House"
    assert rt1.grouping == "Peak Time"
    assert rt1.remixer == "Beta Remix"
    assert rt1.label == "Bassline Recs"
    assert rt1.composer == "A. Composer"
    assert rt1.comment == "Warm crowd reaction"
    assert rt1.musical_key == "8A"
    assert rt1.bpm == pytest.approx(126.0, abs=0.05)
    assert rt1.duration_ms == pytest.approx(245120.0, abs=5.0)
    assert rt1.color == RGBColor(255, 80, 20)
    assert rt1.beatgrid.locked is True
    assert rt1.beatgrid.is_dynamic is True
    assert len(rt1.cues) == 3
    assert rt1.cues[0].name == "Intro"
    assert rt1.cues[2].is_loop is True
    assert rt1.cues[2].active_loop is True

    # Offline track recovered cleanly via djcu2_markers.json
    rt2 = read_lib.find_track_by_path(str(missing_path))
    assert rt2 is not None
    assert rt2.title == "Offline Anthem"
    assert len(rt2.cues) == 2
    assert rt2.beatgrid.primary_bpm == pytest.approx(132.0, abs=0.05)

    # Verify nested playlists restored
    pl_map = {path: node for path, node in read_lib.root_playlist.iter_playlists()}
    assert set(pl_map.keys()) == {"Club/Tech House", "Club/Late Night/Peak", "Warmup"}
    assert len(pl_map["Club/Late Night/Peak"].track_ids) == 2


def test_serato_adapter_flac_embedding(tmp_path: Path):
    flac_path = _create_minimal_flac(tmp_path / "track_flac.flac")
    lib = Library(source_format=FormatId.SERATO)
    lib.add_track(
        Track(
            track_id="f1",
            file_path=str(flac_path),
            title="FLAC Beat",
            artist="Lossless",
            bpm=124.0,
            color=RGBColor(0, 128, 255),
            cues=[CuePoint(position_ms=2000.0, cue_type=CueType.HOT_CUE, slot=0, name="One", color=RGBColor(255, 0, 0))],
            beatgrid=BeatGrid(markers=[BeatMarker(position_ms=100.0, bpm=124.0)]),
        )
    )

    serato_dir = tmp_path / "_Serato_"
    adapter = SeratoAdapter()
    res = adapter.write(lib, str(serato_dir), ConversionOptions(incremental_merge=False))
    assert res.success is True

    flac_obj = FLAC(str(flac_path))
    assert "SERATO_MARKERS_V2" in flac_obj
    assert "SERATO_BEATGRID" in flac_obj

    read_lib = adapter.read(str(serato_dir))
    rt = read_lib.find_track_by_path(str(flac_path))
    assert rt is not None
    assert len(rt.cues) == 1
    assert rt.cues[0].name == "One"
    assert rt.beatgrid.primary_bpm == pytest.approx(124.0, abs=0.05)


def test_serato_dry_run_and_incremental_merge(tmp_path: Path):
    mp3_a = _create_minimal_mp3(tmp_path / "a.mp3")
    mp3_b = _create_minimal_mp3(tmp_path / "b.mp3")
    serato_dir = tmp_path / "_Serato_"
    adapter = SeratoAdapter()

    # Dry run must write zero files
    lib_a = Library(source_format=FormatId.SERATO)
    lib_a.add_track(Track(track_id="a", file_path=str(mp3_a), title="Track A", bpm=120.0))
    lib_a.root_playlist.children.append(PlaylistNode(name="Set A", track_ids=["a"]))
    dry_res = adapter.write(lib_a, str(serato_dir), ConversionOptions(dry_run=True))
    assert dry_res.dry_run is True
    assert dry_res.tracks_written == 1
    assert not serato_dir.exists()

    # Real write A
    adapter.write(lib_a, str(serato_dir), ConversionOptions(incremental_merge=False))

    # Incremental merge B
    lib_b = Library(source_format=FormatId.SERATO)
    lib_b.add_track(Track(track_id="b", file_path=str(mp3_b), title="Track B", bpm=125.0))
    lib_b.root_playlist.children.append(PlaylistNode(name="Set B", track_ids=["b"]))
    merge_res = adapter.write(lib_b, str(serato_dir), ConversionOptions(incremental_merge=True))
    assert merge_res.tracks_added == 1
    assert merge_res.tracks_written == 1

    merged = adapter.read(str(serato_dir))
    assert len(merged.tracks) == 2
    pl_names = {p for p, _ in merged.root_playlist.iter_playlists()}
    assert pl_names == {"Set A", "Set B"}


def test_serato_detect_default_paths_isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    fake_serato = tmp_path / "Music" / "_Serato_"
    fake_serato.mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))

    detected = SeratoAdapter().detect_default_paths()
    assert str(fake_serato) in detected


# ---------------------------------------------------------------------------
# VirtualDJAdapter End-to-End Tests
# ---------------------------------------------------------------------------


def test_virtualdj_adapter_roundtrip_and_nested_playlists(tmp_path: Path):
    mp3_path = tmp_path / "Music" / "song1.mp3"
    missing_path = tmp_path / "Music" / "song2.mp3"
    lib = _build_sample_library(mp3_path, missing_path)

    vdj_dir = tmp_path / "VirtualDJ"
    adapter = VirtualDJAdapter()
    res = adapter.write(lib, str(vdj_dir), ConversionOptions(incremental_merge=False))

    assert res.success is True
    assert res.tracks_written == 2
    assert res.playlists_written == 3
    assert (vdj_dir / "database.xml").is_file()
    assert (vdj_dir / "Folders" / "Club" / "Tech House.vdjfolder").is_file()
    assert (vdj_dir / "Folders" / "Club" / "Late Night" / "Peak.vdjfolder").is_file()
    assert (vdj_dir / "Playlists" / "Warmup.m3u").is_file()

    # Verify Scan Bpm beat period encoding in XML
    xml_text = (vdj_dir / "database.xml").read_text(encoding="utf-8")
    assert "VirtualDJ_Database" in xml_text
    assert 'Type="beatgrid"' in xml_text

    # Read back
    read_lib = adapter.read(str(vdj_dir))
    assert read_lib.source_format == FormatId.VIRTUALDJ
    assert len(read_lib.tracks) == 2

    rt1 = read_lib.find_track_by_path(str(mp3_path))
    assert rt1 is not None
    assert rt1.title == "Midnight Groove"
    assert rt1.artist == "DJ Alpha"
    assert rt1.album == "Club Nights"
    assert rt1.genre == "Tech House"
    assert rt1.musical_key == "8A"
    assert rt1.bpm == pytest.approx(126.0, abs=0.05)
    assert rt1.duration_ms == pytest.approx(245120.0, abs=5.0)
    assert rt1.rating == 5
    assert rt1.play_count == 12
    assert rt1.color == RGBColor(255, 80, 20)
    assert rt1.beatgrid.is_dynamic is True
    assert rt1.beatgrid.markers[0].bpm == pytest.approx(126.0, abs=0.05)
    assert rt1.beatgrid.markers[1].bpm == pytest.approx(128.0, abs=0.05)
    assert len(rt1.cues) == 3
    assert rt1.cues[0].slot == 0
    assert rt1.cues[0].name == "Intro"
    assert rt1.cues[2].is_loop is True
    assert rt1.cues[2].end_ms == pytest.approx(72000.0, abs=1.0)

    pl_map = {path: node for path, node in read_lib.root_playlist.iter_playlists()}
    assert set(pl_map.keys()) == {"Club/Tech House", "Club/Late Night/Peak", "Warmup"}
    assert len(pl_map["Club/Late Night/Peak"].track_ids) == 2


def test_virtualdj_dry_run_and_incremental_merge(tmp_path: Path):
    vdj_dir = tmp_path / "VirtualDJ"
    adapter = VirtualDJAdapter()

    lib1 = Library(source_format=FormatId.VIRTUALDJ)
    lib1.add_track(Track(track_id="1", file_path=str(tmp_path / "one.mp3"), title="One", bpm=122.0))
    lib1.root_playlist.children.append(PlaylistNode(name="Crate One", track_ids=["1"]))

    dry = adapter.write(lib1, str(vdj_dir), ConversionOptions(dry_run=True))
    assert dry.dry_run is True
    assert not vdj_dir.exists()

    adapter.write(lib1, str(vdj_dir), ConversionOptions(incremental_merge=False))

    lib2 = Library(source_format=FormatId.VIRTUALDJ)
    lib2.add_track(Track(track_id="2", file_path=str(tmp_path / "two.mp3"), title="Two", bpm=128.0))
    lib2.root_playlist.children.append(PlaylistNode(name="Crate Two", track_ids=["2"]))

    merge = adapter.write(lib2, str(vdj_dir), ConversionOptions(incremental_merge=True))
    assert merge.tracks_added == 1

    merged = adapter.read(str(vdj_dir))
    assert len(merged.tracks) == 2
    assert {p for p, _ in merged.root_playlist.iter_playlists()} == {"Crate One", "Crate Two"}


def test_virtualdj_detect_default_paths_isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    fake_vdj = tmp_path / "Documents" / "VirtualDJ"
    fake_vdj.mkdir(parents=True)
    (fake_vdj / "database.xml").write_text("<VirtualDJ_Database />", encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))

    detected = VirtualDJAdapter().detect_default_paths()
    assert str(fake_vdj) in detected


def test_serato_legacy_only_mp3_and_option_filters(tmp_path: Path):
    mp3_path = _create_minimal_mp3(tmp_path / "legacy.mp3", title="Legacy Track", artist="Old Skool")
    cues = [
        CuePoint(position_ms=3000.0, cue_type=CueType.HOT_CUE, slot=0, color=RGBColor(255, 0, 0)),
        CuePoint(position_ms=10000.0, end_ms=15000.0, cue_type=CueType.LOOP, slot=0, color=RGBColor(0, 255, 0)),
    ]
    tags = ID3(str(mp3_path))
    tags.add(GEOB(encoding=0, mime="application/octet-stream", desc="Serato Markers_", data=encode_markers_legacy(cues, RGBColor(100, 150, 200))))
    tags.add(GEOB(encoding=0, mime="application/octet-stream", desc="Serato BeatGrid", data=encode_beatgrid(BeatGrid(markers=[BeatMarker(position_ms=200.0, bpm=125.0)]))))
    tags.save(str(mp3_path))

    serato_dir = tmp_path / "_Serato_"
    serato_dir.mkdir()
    adapter = SeratoAdapter()
    # Write a DB entry pointing to legacy.mp3 without overwriting its Markers_
    (serato_dir / "database V2").write_bytes(adapter._serialize_database([Track(track_id="1", file_path=str(mp3_path))], include_colors=True))

    lib = adapter.read(str(serato_dir))
    rt = lib.find_track_by_path(str(mp3_path))
    assert rt is not None
    assert rt.title == "Legacy Track"
    assert rt.artist == "Old Skool"
    assert rt.color == RGBColor(100, 150, 200)
    assert len(rt.cues) == 2
    assert rt.beatgrid.primary_bpm == pytest.approx(125.0, abs=0.05)

    # Verify option filters when writing
    out_dir = tmp_path / "_Serato_Filtered_"
    res = adapter.write(
        lib,
        str(out_dir),
        ConversionOptions(
            incremental_merge=False,
            include_hot_cues=False,
            include_loops=False,
            include_beatgrids=False,
            include_colors=False,
            include_playlists=False,
        ),
    )
    assert res.hot_cues_written == 0
    assert res.loops_written == 0
    assert res.beatgrids_written == 0


def test_virtualdj_xml_target_and_special_pois(tmp_path: Path):
    vdj_dir = tmp_path / "VDJ"
    vdj_dir.mkdir()
    xml_path = vdj_dir / "database.xml"
    xml_path.write_text(
        """<?xml version="1.0" encoding="utf-8"?>
<VirtualDJ_Database Version="8.5">
  <Song FilePath="C:\\Music\\mix.mp3">
    <Tags Author="DJ V" Title="Remix Test" Bpm="128.0" Key="8A" />
    <Infos SongLength="180.5" PlayCount="4" />
    <Scan Version="801" Bpm="0.468750" Key="8A" />
    <Poi Type="automix" Pos="10.0" Point="fadeIn" Name="In" />
    <Poi Type="automix" Pos="170.0" Point="fadeOut" Name="Out" />
    <Poi Type="remix" Pos="45.0" Num="3" Name="VocalChop" Color="#FF00FF" />
    <Poi Type="loop" Pos="60.0" Size="4.0" Num="2" Name="Loop2" />
  </Song>
</VirtualDJ_Database>
""",
        encoding="utf-8",
    )

    adapter = VirtualDJAdapter()
    lib = adapter.read(str(xml_path))
    rt = lib.find_track_by_path(r"C:\Music\mix.mp3")
    assert rt is not None
    assert rt.bpm == pytest.approx(128.0, abs=0.01)
    assert rt.play_count == 4
    types = {c.cue_type for c in rt.cues}
    assert {CueType.FADE_IN, CueType.FADE_OUT, CueType.HOT_CUE, CueType.LOOP} <= types

    out_xml = tmp_path / "VDJ_Out" / "database.xml"
    res = adapter.write(lib, str(out_xml), ConversionOptions(incremental_merge=False))
    assert res.success is True
    assert out_xml.is_file()
    rt_back = adapter.read(str(out_xml)).find_track_by_path(r"C:\Music\mix.mp3")
    assert rt_back is not None
    assert len(rt_back.cues) == 4


def _build_non_alpha_lib(tmp_path: Path, fmt: FormatId) -> Library:
    p1 = _create_minimal_mp3(tmp_path / "1_Alpha.mp3", title="Alpha", artist="A")
    p2 = _create_minimal_mp3(tmp_path / "2_Beta.mp3", title="Beta", artist="B")
    p3 = _create_minimal_mp3(tmp_path / "3_Gamma.mp3", title="Gamma", artist="C")

    t1 = Track(track_id="t1", file_path=str(p1), title="Alpha", artist="A", bpm=120.0)
    t2 = Track(track_id="t2", file_path=str(p2), title="Beta", artist="B", bpm=124.0)
    t3 = Track(track_id="t3", file_path=str(p3), title="Gamma", artist="C", bpm=128.0)

    root = PlaylistNode(
        name="ROOT",
        is_folder=True,
        children=[
            PlaylistNode(name="Zebra", is_folder=False, track_ids=["t3", "t1", "t2"]),
            PlaylistNode(
                name="Club",
                is_folder=True,
                track_ids=["t3", "t1"],
                children=[
                    PlaylistNode(name="Zulu", is_folder=False, track_ids=["t2", "t3"]),
                    PlaylistNode(name="Bravo", is_folder=False, track_ids=["t1"]),
                    PlaylistNode(name="EmptySub", is_folder=True, children=[]),
                ],
            ),
            PlaylistNode(name="Alpha", is_folder=False, track_ids=[]),
            PlaylistNode(name="EmptyFolder", is_folder=True, children=[]),
        ],
    )
    lib = Library(source_format=fmt, root_playlist=root)
    for t in (t1, t2, t3):
        lib.add_track(t)
    return lib


def test_serato_playlist_order_hybrid_and_incremental_merge(tmp_path: Path) -> None:
    audio_dir = tmp_path / "Audio"
    audio_dir.mkdir()
    lib = _build_non_alpha_lib(audio_dir, FormatId.SERATO)
    serato_dir = tmp_path / "_Serato_"
    adapter = SeratoAdapter()

    adapter.write(lib, str(serato_dir), ConversionOptions(incremental_merge=False))
    read_lib = adapter.read(str(serato_dir))

    assert [c.name for c in read_lib.root_playlist.children] == [
        "Zebra",
        "Club",
        "Alpha",
        "EmptyFolder",
    ]
    assert [read_lib.tracks[tid].title for tid in read_lib.root_playlist.children[0].track_ids] == [
        "Gamma",
        "Alpha",
        "Beta",
    ]
    club = read_lib.root_playlist.children[1]
    assert club.is_folder is True
    assert [c.name for c in club.children] == ["Club (Tracks)", "Zulu", "Bravo", "EmptySub"]
    assert [read_lib.tracks[tid].title for tid in club.children[0].track_ids] == ["Gamma", "Alpha"]
    assert [read_lib.tracks[tid].title for tid in club.children[1].track_ids] == ["Beta", "Gamma"]
    assert read_lib.root_playlist.children[2].track_ids == []
    assert read_lib.root_playlist.children[3].is_folder is True

    # Incremental merge adopts incoming sibling & track order first, preserves untouched crates after
    p_old = _create_minimal_mp3(audio_dir / "0_Old.mp3", title="Old", artist="O")
    seed_extra = Library(source_format=FormatId.SERATO)
    seed_extra.add_track(Track(track_id="old1", file_path=str(p_old), title="Old", bpm=118.0))
    seed_extra.root_playlist = PlaylistNode(
        name="ROOT",
        is_folder=True,
        children=[
            PlaylistNode(name="NewFirst", is_folder=False, track_ids=["old1"]),
            PlaylistNode(
                name="Club",
                is_folder=True,
                children=[
                    PlaylistNode(name="Zulu", is_folder=False, track_ids=["t1", "t3", "t2"]),
                ],
            ),
        ],
    )
    seed_extra.add_track(Track(track_id="t1", file_path=str(audio_dir / "1_Alpha.mp3"), title="Alpha", bpm=120.0))
    seed_extra.add_track(Track(track_id="t2", file_path=str(audio_dir / "2_Beta.mp3"), title="Beta", bpm=124.0))
    seed_extra.add_track(Track(track_id="t3", file_path=str(audio_dir / "3_Gamma.mp3"), title="Gamma", bpm=128.0))

    adapter.write(seed_extra, str(serato_dir), ConversionOptions(incremental_merge=True))
    merged = adapter.read(str(serato_dir))

    assert [c.name for c in merged.root_playlist.children] == [
        "NewFirst",
        "Club",
        "Zebra",
        "Alpha",
        "EmptyFolder",
    ]
    merged_club = merged.root_playlist.children[1]
    assert [c.name for c in merged_club.children] == [
        "Zulu",
        "Club (Tracks)",
        "Bravo",
        "EmptySub",
    ]
    assert [merged.tracks[tid].title for tid in merged_club.children[0].track_ids] == [
        "Alpha",
        "Gamma",
        "Beta",
    ]

    # Raw Serato without order sidecar handles Folder.crate + Folder%%Sub.crate cleanly
    (serato_dir / "djcu2_playlist_order.json").unlink()
    (serato_dir / "Subcrates" / "RawHybrid.crate").write_bytes(
        adapter._serialize_crate([str(audio_dir / "3_Gamma.mp3")])
    )
    (serato_dir / "Subcrates" / "RawHybrid%%Sub.crate").write_bytes(
        adapter._serialize_crate([str(audio_dir / "1_Alpha.mp3")])
    )
    raw_lib = adapter.read(str(serato_dir))
    raw_hybrid = next(c for c in raw_lib.root_playlist.children if c.name == "RawHybrid")
    assert raw_hybrid.is_folder is True
    assert [c.name for c in raw_hybrid.children] == ["RawHybrid (Tracks)", "Sub"]


def test_virtualdj_playlist_order_clean_overwrite_and_merge(tmp_path: Path) -> None:
    audio_dir = tmp_path / "Audio"
    audio_dir.mkdir()
    lib = _build_non_alpha_lib(audio_dir, FormatId.VIRTUALDJ)
    vdj_dir = tmp_path / "VirtualDJ"
    adapter = VirtualDJAdapter()

    adapter.write(lib, str(vdj_dir), ConversionOptions(incremental_merge=False))
    read_lib = adapter.read(str(vdj_dir))

    assert [c.name for c in read_lib.root_playlist.children] == [
        "Zebra",
        "Club",
        "Alpha",
        "EmptyFolder",
    ]
    assert [read_lib.tracks[tid].title for tid in read_lib.root_playlist.children[0].track_ids] == [
        "Gamma",
        "Alpha",
        "Beta",
    ]
    club = read_lib.root_playlist.children[1]
    assert [c.name for c in club.children] == ["Club (Tracks)", "Zulu", "Bravo", "EmptySub"]

    # Clean non-merge overwrite removes stale .vdjfolder and .m3u files
    fresh = Library(source_format=FormatId.VIRTUALDJ)
    fresh.add_track(Track(track_id="f1", file_path=str(audio_dir / "1_Alpha.mp3"), title="Alpha", bpm=120.0))
    fresh.root_playlist = PlaylistNode(
        name="ROOT",
        is_folder=True,
        children=[PlaylistNode(name="OnlyNew", is_folder=False, track_ids=["f1"])],
    )
    adapter.write(fresh, str(vdj_dir), ConversionOptions(incremental_merge=False))
    assert not (vdj_dir / "Folders" / "Zebra.vdjfolder").exists()
    assert not (vdj_dir / "Playlists" / "Zebra.m3u").exists()
    assert not (vdj_dir / "Folders" / "Club" / "Zulu.vdjfolder").exists()
    fresh_read = adapter.read(str(vdj_dir))
    assert [c.name for c in fresh_read.root_playlist.children] == ["OnlyNew"]

    # Incremental merge adopts incoming track order and puts incoming siblings first
    adapter.write(lib, str(vdj_dir), ConversionOptions(incremental_merge=True))
    merged = adapter.read(str(vdj_dir))
    assert [c.name for c in merged.root_playlist.children] == [
        "Zebra",
        "Club",
        "Alpha",
        "EmptyFolder",
        "OnlyNew",
    ]

    # Overwrite Zulu with reversed track order via incremental_merge=True
    upd = Library(source_format=FormatId.VIRTUALDJ)
    for tid, fname, title in (("x1", "1_Alpha.mp3", "Alpha"), ("x2", "2_Beta.mp3", "Beta"), ("x3", "3_Gamma.mp3", "Gamma")):
        upd.add_track(Track(track_id=tid, file_path=str(audio_dir / fname), title=title, bpm=122.0))
    upd.root_playlist = PlaylistNode(
        name="ROOT",
        is_folder=True,
        children=[
            PlaylistNode(
                name="Club",
                is_folder=True,
                children=[PlaylistNode(name="Zulu", is_folder=False, track_ids=["x3", "x1", "x2"])],
            )
        ],
    )
    adapter.write(upd, str(vdj_dir), ConversionOptions(incremental_merge=True))
    merged2 = adapter.read(str(vdj_dir))
    assert [c.name for c in merged2.root_playlist.children] == [
        "Club",
        "Zebra",
        "Alpha",
        "EmptyFolder",
        "OnlyNew",
    ]
    club2 = merged2.root_playlist.children[0]
    assert [c.name for c in club2.children] == ["Zulu", "Club (Tracks)", "Bravo", "EmptySub"]
    assert [merged2.tracks[tid].title for tid in club2.children[0].track_ids] == [
        "Gamma",
        "Alpha",
        "Beta",
    ]


@pytest.mark.parametrize("target_name", ["MediaLibrary.db", "library.json"])
def test_djay_pro_sqlite_and_json_playlist_order_and_merge(tmp_path: Path, target_name: str) -> None:
    audio_dir = tmp_path / "Audio"
    audio_dir.mkdir()
    lib = _build_non_alpha_lib(audio_dir, FormatId.DJAY_PRO)
    target = tmp_path / target_name
    adapter = DjayProAdapter()

    adapter.write(lib, str(target), ConversionOptions(incremental_merge=False))
    read_lib = adapter.read(str(target))

    assert [c.name for c in read_lib.root_playlist.children] == [
        "Zebra",
        "Club",
        "Alpha",
        "EmptyFolder",
    ]
    assert [read_lib.tracks[tid].title for tid in read_lib.root_playlist.children[0].track_ids] == [
        "Gamma",
        "Alpha",
        "Beta",
    ]
    club = read_lib.root_playlist.children[1]
    assert [c.name for c in club.children] == ["Club (Tracks)", "Zulu", "Bravo", "EmptySub"]

    # Incremental merge with colliding track_id="t1" for a brand-new file + nested folder merge
    p_new = _create_minimal_mp3(audio_dir / "4_Delta.mp3", title="Delta", artist="D")
    incoming = Library(source_format=FormatId.DJAY_PRO)
    incoming.add_track(Track(track_id="t1", file_path=str(p_new), title="Delta", bpm=130.0))
    incoming.add_track(Track(track_id="t2", file_path=str(audio_dir / "2_Beta.mp3"), title="Beta", bpm=124.0))
    incoming.root_playlist = PlaylistNode(
        name="ROOT",
        is_folder=True,
        children=[
            PlaylistNode(name="NewFirst", is_folder=False, track_ids=["t1", "t2"]),
            PlaylistNode(
                name="Club",
                is_folder=True,
                children=[PlaylistNode(name="Zulu", is_folder=False, track_ids=["t1", "t2"])],
            ),
        ],
    )
    adapter.write(incoming, str(target), ConversionOptions(incremental_merge=True))
    merged = adapter.read(str(target))

    assert len(merged.tracks) == 4
    assert [c.name for c in merged.root_playlist.children] == [
        "NewFirst",
        "Club",
        "Zebra",
        "Alpha",
        "EmptyFolder",
    ]
    assert [merged.tracks[tid].title for tid in merged.root_playlist.children[0].track_ids] == [
        "Delta",
        "Beta",
    ]
    merged_club = merged.root_playlist.children[1]
    assert [c.name for c in merged_club.children] == ["Zulu", "Club (Tracks)", "Bravo", "EmptySub"]
    assert [merged.tracks[tid].title for tid in merged_club.children[0].track_ids] == [
        "Delta",
        "Beta",
    ]
    # Untouched Zebra must still have Alpha (not overwritten by Delta's colliding t1)
    assert [merged.tracks[tid].title for tid in merged.root_playlist.children[2].track_ids] == [
        "Gamma",
        "Alpha",
        "Beta",
    ]
