"""Unit tests for RekordboxXMLAdapter and TraktorNMLAdapter."""

from __future__ import annotations

from pathlib import Path
import xml.etree.ElementTree as ET

import pytest

from djcu2.adapters.archive import DJCUArchiveAdapter
from djcu2.adapters.djay_itunes import ITunesXMLAdapter
from djcu2.adapters.rekordbox_xml import RekordboxXMLAdapter
from djcu2.adapters.traktor_nml import (
    TraktorNMLAdapter,
    path_to_traktor_location,
    traktor_location_to_path,
    traktor_primary_key_for_path,
)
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


def _sample_library() -> Library:
    t1 = Track(
        track_id="1",
        file_path=r"C:\Music\House\Track One (Original Mix).mp3",
        title="Track One",
        artist="Artist A",
        album="Club EP",
        genre="House",
        grouping="Peak",
        remixer="Remixer R",
        label="Defected",
        composer="Comp A",
        comment="Warmup groove",
        bpm=124.0,
        musical_key="8A",
        duration_ms=360000.0,
        sample_rate=44100,
        bitrate=320,
        file_size=14400000,
        year=2024,
        track_number=2,
        rating=5,
        play_count=17,
        color=RGBColor(230, 40, 40),
        date_added="2025-01-15",
        beatgrid=BeatGrid(
            markers=[
                BeatMarker(position_ms=120.0, bpm=124.0, beat_number=1, meter="4/4"),
                BeatMarker(position_ms=60120.0, bpm=126.0, beat_number=1, meter="4/4"),
            ]
        ),
        cues=[
            CuePoint(
                position_ms=1500.0,
                cue_type=CueType.HOT_CUE,
                slot=0,
                name="Intro",
                color=RGBColor(40, 226, 20),
            ),
            CuePoint(
                position_ms=32000.0,
                cue_type=CueType.HOT_CUE,
                slot=3,
                name="Drop",
                color=RGBColor(230, 40, 40),
            ),
            CuePoint(
                position_ms=45000.0,
                cue_type=CueType.MEMORY_CUE,
                slot=None,
                name="Break",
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
                name="Outro Loop",
            ),
            CuePoint(position_ms=500.0, cue_type=CueType.LOAD, name="Load"),
            CuePoint(position_ms=2000.0, cue_type=CueType.FADE_IN, name="Fade In"),
            CuePoint(position_ms=340000.0, cue_type=CueType.FADE_OUT, name="Fade Out"),
        ],
    )

    t2 = Track(
        track_id="2",
        file_path=r"D:\DJ Sets\Techno\Björk - Hyperballad.flac",
        title="Hyperballad",
        artist="Björk",
        genre="Techno",
        bpm=132.5,
        musical_key="11B",
        duration_ms=295000.0,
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
                name="Kick",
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

    lib = Library(source_format=FormatId.REKORDBOX_XML, root_playlist=root)
    lib.add_track(t1)
    lib.add_track(t2)
    return lib


# ---------------------------------------------------------------------------
# Rekordbox XML tests
# ---------------------------------------------------------------------------


def test_rekordbox_xml_roundtrip(tmp_path: Path) -> None:
    adapter = RekordboxXMLAdapter()
    src_lib = _sample_library()
    xml_path = tmp_path / "rekordbox_out.xml"

    res = adapter.write(src_lib, str(xml_path), ConversionOptions(incremental_merge=False))
    assert res.success is True
    assert res.tracks_written == 2
    assert res.tracks_added == 2
    assert res.tracks_updated == 0
    assert res.playlists_written == 3
    assert res.hot_cues_written == 3
    assert res.memory_cues_written == 4  # 1 memory + load + fade_in + fade_out
    assert res.loops_written == 2
    assert res.beatgrids_written == 2
    assert res.dynamic_beatgrids_written == 1
    assert xml_path.is_file()

    # Verify XML structure directly
    tree = ET.parse(xml_path)
    root = tree.getroot()
    assert root.tag == "DJ_PLAYLISTS"
    tracks_xml = root.findall("./COLLECTION/TRACK")
    assert len(tracks_xml) == 2
    loc_uris = {el.get("Name"): el.get("Location") for el in tracks_xml}
    assert loc_uris["Track One"] == "file://localhost/C:/Music/House/Track%20One%20%28Original%20Mix%29.mp3" or (
        loc_uris["Track One"].startswith("file://localhost/C:/Music/House/Track%20One")
    )
    assert "Bj%C3%B6rk" in loc_uris["Hyperballad"]

    # Read back and verify full fidelity
    read_lib = adapter.read(str(xml_path))
    assert read_lib.source_format == FormatId.REKORDBOX_XML
    assert len(read_lib.tracks) == 2

    rt1 = read_lib.find_track_by_path(r"C:\Music\House\Track One (Original Mix).mp3")
    assert rt1 is not None
    assert rt1.title == "Track One"
    assert rt1.artist == "Artist A"
    assert rt1.album == "Club EP"
    assert rt1.genre == "House"
    assert rt1.grouping == "Peak"
    assert rt1.remixer == "Remixer R"
    assert rt1.label == "Defected"
    assert rt1.composer == "Comp A"
    assert rt1.comment == "Warmup groove"
    assert rt1.bpm == pytest.approx(124.0)
    assert rt1.musical_key == "8A"
    assert rt1.duration_ms == pytest.approx(360000.0)
    assert rt1.bitrate == 320
    assert rt1.year == 2024
    assert rt1.track_number == 2
    assert rt1.rating == 5
    assert rt1.play_count == 17
    assert rt1.color == RGBColor(230, 40, 40)
    assert rt1.date_added == "2025-01-15"

    assert rt1.beatgrid.is_dynamic is True
    assert len(rt1.beatgrid.markers) == 2
    assert rt1.beatgrid.markers[0].position_ms == pytest.approx(120.0)
    assert rt1.beatgrid.markers[0].bpm == pytest.approx(124.0)
    assert rt1.beatgrid.markers[1].position_ms == pytest.approx(60120.0)
    assert rt1.beatgrid.markers[1].bpm == pytest.approx(126.0)

    hot_cues = [c for c in rt1.cues if c.cue_type == CueType.HOT_CUE]
    mem_cues = [c for c in rt1.cues if c.cue_type == CueType.MEMORY_CUE]
    loops = [c for c in rt1.cues if c.cue_type == CueType.LOOP]
    assert len(hot_cues) == 2
    assert {c.slot for c in hot_cues} == {0, 3}
    assert len(mem_cues) == 1
    assert mem_cues[0].name == "Break"
    assert len(loops) == 2
    hot_loop = next(lp for lp in loops if lp.slot == 1)
    assert hot_loop.position_ms == pytest.approx(64000.0)
    assert hot_loop.end_ms == pytest.approx(72000.0)
    assert hot_loop.color == RGBColor(48, 90, 255)
    assert any(c.cue_type == CueType.LOAD for c in rt1.cues)
    assert any(c.cue_type == CueType.FADE_IN for c in rt1.cues)
    assert any(c.cue_type == CueType.FADE_OUT for c in rt1.cues)

    rt2 = read_lib.find_track_by_path(r"D:\DJ Sets\Techno\Björk - Hyperballad.flac")
    assert rt2 is not None
    assert rt2.artist == "Björk"

    pl_paths = {p: node.track_ids for p, node in read_lib.root_playlist.iter_playlists()}
    assert set(pl_paths.keys()) == {"Club/House Warmup", "Club/Peak Techno", "Favorites"}
    assert len(pl_paths["Club/Peak Techno"]) == 2


def test_rekordbox_xml_keytype1_location_playlist_and_unc(tmp_path: Path) -> None:
    xml_content = """<?xml version="1.0" encoding="UTF-8"?>
<DJ_PLAYLISTS Version="1.0.0">
  <PRODUCT Name="rekordbox" Version="6.0.0" Company="AlphaTheta"/>
  <COLLECTION Entries="1">
    <TRACK TrackID="10" Name="UNC Track" Artist="Net DJ" Location="file://localhost//nas/audio/UNC%20Track.wav" AverageBpm="128.00" Rating="153"/>
  </COLLECTION>
  <PLAYLISTS>
    <NODE Type="0" Name="ROOT" Count="1">
      <NODE Name="Network Set" Type="1" KeyType="1" Entries="1">
        <TRACK Key="file://localhost//nas/audio/UNC%20Track.wav"/>
      </NODE>
    </NODE>
  </PLAYLISTS>
</DJ_PLAYLISTS>
"""
    xml_path = tmp_path / "unc.xml"
    xml_path.write_text(xml_content, encoding="utf-8")

    lib = RekordboxXMLAdapter().read(str(xml_path))
    assert "10" in lib.tracks
    t = lib.tracks["10"]
    assert t.file_path == r"\\nas\audio\UNC Track.wav"
    assert t.rating == 3
    playlists = dict(lib.root_playlist.iter_playlists())
    assert playlists["Network Set"].track_ids == ["10"]


def test_rekordbox_xml_incremental_merge_and_dry_run(tmp_path: Path) -> None:
    adapter = RekordboxXMLAdapter()
    target_xml = tmp_path / "collection.xml"

    # Existing library with an unrelated track & playlist plus one overlapping track
    existing = Library(
        source_format=FormatId.REKORDBOX_XML,
        root_playlist=PlaylistNode(
            name="ROOT",
            is_folder=True,
            children=[
                PlaylistNode(name="Keep Me", is_folder=False, track_ids=["99"]),
                PlaylistNode(name="Club", is_folder=True, children=[
                    PlaylistNode(name="House Warmup", is_folder=False, track_ids=["99"]),
                ]),
            ],
        ),
    )
    existing.add_track(
        Track(
            track_id="99",
            file_path=r"E:\Archive\Old Classic.mp3",
            title="Old Classic",
            artist="Vintage",
            bpm=120.0,
        )
    )
    existing.add_track(
        Track(
            track_id="50",
            file_path=r"C:\Music\House\Track One (Original Mix).mp3",
            title="Old Title",
            artist="Old Artist",
            bpm=124.0,
        )
    )
    adapter.write(existing, str(target_xml), ConversionOptions(incremental_merge=False))
    original_bytes = target_xml.read_bytes()

    incoming = _sample_library()

    # Dry run must NOT modify the file
    dry_res = adapter.write(
        incoming,
        str(target_xml),
        ConversionOptions(
            incremental_merge=True,
            selected_playlists=["Club/House Warmup"],
            dry_run=True,
        ),
    )
    assert dry_res.success is True
    assert dry_res.dry_run is True
    assert dry_res.tracks_updated == 1
    assert dry_res.tracks_added == 0
    assert dry_res.tracks_written == 2
    assert target_xml.read_bytes() == original_bytes

    # Real incremental merge for selected playlist only
    merge_res = adapter.write(
        incoming,
        str(target_xml),
        ConversionOptions(
            incremental_merge=True,
            selected_playlists=["Club/House Warmup"],
            dry_run=False,
        ),
    )
    assert merge_res.success is True
    assert merge_res.tracks_updated == 1
    assert merge_res.tracks_added == 0
    assert merge_res.tracks_written == 2

    merged = adapter.read(str(target_xml))
    assert merged.find_track_by_path(r"E:\Archive\Old Classic.mp3") is not None
    updated_t1 = merged.find_track_by_path(r"C:\Music\House\Track One (Original Mix).mp3")
    assert updated_t1 is not None
    assert updated_t1.title == "Track One"
    assert updated_t1.track_id == "50"  # Existing TrackID preserved

    pls = dict(merged.root_playlist.iter_playlists())
    assert "Keep Me" in pls
    assert pls["Keep Me"].track_ids == ["99"]
    assert pls["Club/House Warmup"].track_ids == ["50"]


def test_rekordbox_xml_option_filters_and_detect(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = RekordboxXMLAdapter()
    lib = _sample_library()
    out_xml = tmp_path / "filtered.xml"

    opts = ConversionOptions(
        incremental_merge=False,
        include_hot_cues=False,
        include_memory_cues=False,
        include_loops=False,
        include_beatgrids=False,
        include_colors=False,
        include_ratings_plays=False,
        include_playlists=False,
        path_remaps=[PathRemapRule(source_prefix=r"C:\Music", target_prefix=r"Z:\Remapped")],
    )
    res = adapter.write(lib, str(out_xml), opts)
    assert res.success is True
    assert res.hot_cues_written == 0
    assert res.memory_cues_written == 0
    assert res.loops_written == 0
    assert res.beatgrids_written == 0
    assert res.playlists_written == 0

    read_back = adapter.read(str(out_xml))
    t1 = read_back.find_track_by_path(r"Z:\Remapped\House\Track One (Original Mix).mp3")
    assert t1 is not None
    assert t1.cues == []
    assert t1.beatgrid.markers == []
    assert t1.color is None
    assert t1.rating == 0
    assert t1.play_count == 0
    assert list(read_back.root_playlist.iter_playlists()) == []

    # Safe detection using tmp_path APPDATA
    fake_appdata = tmp_path / "AppData"
    rb_dir = fake_appdata / "Pioneer" / "rekordbox"
    rb_dir.mkdir(parents=True)
    fake_xml = rb_dir / "rekordbox.xml"
    fake_xml.write_text("<DJ_PLAYLISTS Version='1.0.0'/>", encoding="utf-8")
    monkeypatch.setenv("APPDATA", str(fake_appdata))
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "EmptyHome")

    detected = adapter.detect_default_paths()
    assert str(fake_xml) in detected


def test_rekordbox_xml_invalid_input(tmp_path: Path) -> None:
    bad_xml = tmp_path / "bad.xml"
    bad_xml.write_text("<NOT_REKORDBOX/>", encoding="utf-8")
    with pytest.raises(ValueError, match="DJ_PLAYLISTS"):
        RekordboxXMLAdapter().read(str(bad_xml))


# ---------------------------------------------------------------------------
# Traktor NML tests
# ---------------------------------------------------------------------------


def test_traktor_location_encoding_windows_unc_posix() -> None:
    assert path_to_traktor_location(r"C:\Music\House\Track.mp3") == (
        "C:",
        "/:Music/:House/:",
        "Track.mp3",
    )
    assert traktor_location_to_path("C:", "/:Music/:House/:", "Track.mp3") == r"C:\Music\House\Track.mp3"

    assert path_to_traktor_location(r"D:\Root.wav") == ("D:", "/:", "Root.wav")
    assert traktor_location_to_path("D:", "/:", "Root.wav") == r"D:\Root.wav"

    assert path_to_traktor_location(r"\\nas\dj\Set\Tune.flac") == (
        "//nas/dj",
        "/:Set/:",
        "Tune.flac",
    )
    assert traktor_location_to_path("//nas/dj", "/:Set/:", "Tune.flac") == r"\\nas\dj\Set\Tune.flac"

    assert path_to_traktor_location("/Users/dj/Music/Song.mp3") == (
        "Macintosh HD",
        "/:Users/:dj/:Music/:",
        "Song.mp3",
    )
    assert traktor_location_to_path("Macintosh HD", "/:Users/:dj/:Music/:", "Song.mp3") == "/Users/dj/Music/Song.mp3"
    assert traktor_location_to_path("", "/:Users/:dj/:Music/:", "Song.mp3") == "/Users/dj/Music/Song.mp3"

    assert traktor_primary_key_for_path(r"C:\Music\House\Track.mp3") == "C:/:Music/:House/:Track.mp3"


def test_traktor_nml_roundtrip(tmp_path: Path) -> None:
    adapter = TraktorNMLAdapter()
    src_lib = _sample_library()
    nml_path = tmp_path / "collection.nml"

    res = adapter.write(src_lib, str(nml_path), ConversionOptions(incremental_merge=False))
    assert res.success is True
    assert res.tracks_written == 2
    assert res.tracks_added == 2
    assert res.playlists_written == 3
    assert res.hot_cues_written == 3
    assert res.memory_cues_written == 4
    assert res.loops_written == 2
    assert res.beatgrids_written == 2
    assert any("cue" in w.lower() and "color" in w.lower() for w in res.warnings)
    assert nml_path.is_file()

    tree = ET.parse(nml_path)
    root = tree.getroot()
    assert root.tag == "NML"
    assert root.get("VERSION") == "19"
    root_folder = root.find("./PLAYLISTS/NODE")
    assert root_folder is not None
    assert root_folder.get("NAME") == "$ROOT"

    read_lib = adapter.read(str(nml_path))
    assert read_lib.source_format == FormatId.TRAKTOR_NML
    assert len(read_lib.tracks) == 2

    rt1 = read_lib.find_track_by_path(r"C:\Music\House\Track One (Original Mix).mp3")
    assert rt1 is not None
    assert rt1.title == "Track One"
    assert rt1.artist == "Artist A"
    assert rt1.album == "Club EP"
    assert rt1.genre == "House"
    assert rt1.label == "Defected"
    assert rt1.comment == "Warmup groove"
    assert rt1.remixer == "Remixer R"
    assert rt1.bpm == pytest.approx(124.0)
    assert rt1.musical_key == "8A"
    assert rt1.duration_ms == pytest.approx(360000.0)
    assert rt1.bitrate == 320
    assert rt1.year == 2024
    assert rt1.track_number == 2
    assert rt1.rating == 5
    assert rt1.play_count == 17
    assert rt1.color == RGBColor(255, 0, 0)

    assert len(rt1.beatgrid.markers) == 2
    assert rt1.beatgrid.markers[0].position_ms == pytest.approx(120.0)
    assert rt1.beatgrid.markers[1].position_ms == pytest.approx(60120.0)

    hot_cues = [c for c in rt1.cues if c.cue_type == CueType.HOT_CUE]
    mem_cues = [c for c in rt1.cues if c.cue_type == CueType.MEMORY_CUE]
    loops = [c for c in rt1.cues if c.cue_type == CueType.LOOP]
    assert len(hot_cues) == 2
    assert {c.slot for c in hot_cues} == {0, 3}
    assert len(mem_cues) == 1
    assert mem_cues[0].position_ms == pytest.approx(45000.0)
    assert len(loops) == 2
    hot_loop = next(lp for lp in loops if lp.slot == 1)
    assert hot_loop.position_ms == pytest.approx(64000.0)
    assert hot_loop.end_ms == pytest.approx(72000.0)
    assert any(c.cue_type == CueType.LOAD for c in rt1.cues)
    assert any(c.cue_type == CueType.FADE_IN for c in rt1.cues)
    assert any(c.cue_type == CueType.FADE_OUT for c in rt1.cues)

    pl_paths = {p: node.track_ids for p, node in read_lib.root_playlist.iter_playlists()}
    assert set(pl_paths.keys()) == {"Club/House Warmup", "Club/Peak Techno", "Favorites"}
    assert len(pl_paths["Club/Peak Techno"]) == 2


def test_traktor_nml_musical_key_fallback_and_merge_dry_run(tmp_path: Path) -> None:
    adapter = TraktorNMLAdapter()
    target_nml = tmp_path / "collection.nml"

    # Seed NML using MUSICAL_KEY numeric VALUE=21 (Am / 8A) instead of INFO KEY
    seed_xml = """<?xml version="1.0" encoding="UTF-8"?>
<NML VERSION="19">
  <HEAD COMPANY="www.native-instruments.com" PROGRAM="Traktor"/>
  <COLLECTION ENTRIES="2">
    <ENTRY TITLE="Old Song" ARTIST="Legacy">
      <LOCATION DIR="/:Archive/:" FILE="Old Song.mp3" VOLUME="E:"/>
      <INFO GENRE="Breaks" RATING="102" PLAYCOUNT="3"/>
      <TEMPO BPM="130.000000" BPM_QUALITY="100.000000"/>
      <MUSICAL_KEY VALUE="21"/>
    </ENTRY>
    <ENTRY TITLE="Before Update" ARTIST="Old">
      <LOCATION DIR="/:Music/:House/:" FILE="Track One (Original Mix).mp3" VOLUME="C:"/>
      <INFO GENRE="House"/>
      <TEMPO BPM="124.000000"/>
    </ENTRY>
  </COLLECTION>
  <PLAYLISTS>
    <NODE TYPE="FOLDER" NAME="$ROOT">
      <SUBNODES COUNT="1">
        <NODE TYPE="PLAYLIST" NAME="Legacy Crate">
          <PLAYLIST ENTRIES="1" TYPE="LIST" UUID="legacy-uuid">
            <ENTRY>
              <PRIMARYKEY TYPE="TRACK" KEY="E:/:Archive/:Old Song.mp3"/>
            </ENTRY>
          </PLAYLIST>
        </NODE>
      </SUBNODES>
    </NODE>
  </PLAYLISTS>
</NML>
"""
    target_nml.write_text(seed_xml, encoding="utf-8")
    seed_lib = adapter.read(str(target_nml))
    old_song = seed_lib.find_track_by_path(r"E:\Archive\Old Song.mp3")
    assert old_song is not None
    assert old_song.musical_key == "8A"
    assert old_song.rating == 2

    incoming = _sample_library()

    # Dry run does not touch disk
    dry_res = adapter.write(
        incoming,
        str(target_nml),
        ConversionOptions(incremental_merge=True, dry_run=True),
    )
    assert dry_res.success is True
    assert dry_res.dry_run is True
    assert dry_res.tracks_updated == 1
    assert dry_res.tracks_added == 1
    assert dry_res.tracks_written == 3
    assert target_nml.read_text(encoding="utf-8") == seed_xml

    # Real incremental merge
    merge_res = adapter.write(
        incoming,
        str(target_nml),
        ConversionOptions(incremental_merge=True, dry_run=False),
    )
    assert merge_res.success is True
    assert merge_res.tracks_updated == 1
    assert merge_res.tracks_added == 1
    assert merge_res.tracks_written == 3

    merged = adapter.read(str(target_nml))
    assert merged.find_track_by_path(r"E:\Archive\Old Song.mp3") is not None
    updated = merged.find_track_by_path(r"C:\Music\House\Track One (Original Mix).mp3")
    assert updated is not None
    assert updated.title == "Track One"
    pls = dict(merged.root_playlist.iter_playlists())
    assert "Legacy Crate" in pls
    assert "Club/House Warmup" in pls
    assert "Favorites" in pls


def test_traktor_nml_detect_and_cross_roundtrip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    traktor = TraktorNMLAdapter()
    rb = RekordboxXMLAdapter()

    fake_home = tmp_path / "UserHome"
    traktor_dir = fake_home / "Documents" / "Native Instruments" / "Traktor 3.11.0"
    traktor_dir.mkdir(parents=True)
    fake_nml = traktor_dir / "collection.nml"
    fake_nml.write_text("<NML VERSION='19'/>", encoding="utf-8")

    monkeypatch.setattr(Path, "home", lambda: fake_home)
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.delenv("OneDrive", raising=False)

    detected = traktor.detect_default_paths()
    assert str(fake_nml) in detected

    # Cross-adapter roundtrip: Rekordbox -> Traktor -> Rekordbox
    rb_file1 = tmp_path / "step1.xml"
    nml_file = tmp_path / "step2.nml"
    rb_file2 = tmp_path / "step3.xml"

    rb.write(_sample_library(), str(rb_file1), ConversionOptions(incremental_merge=False))
    lib_from_rb = rb.read(str(rb_file1))
    traktor.write(lib_from_rb, str(nml_file), ConversionOptions(incremental_merge=False))
    lib_from_traktor = traktor.read(str(nml_file))
    rb.write(lib_from_traktor, str(rb_file2), ConversionOptions(incremental_merge=False))
    final_lib = rb.read(str(rb_file2))

    assert len(final_lib.tracks) == 2
    t1 = final_lib.find_track_by_path(r"C:\Music\House\Track One (Original Mix).mp3")
    assert t1 is not None
    assert t1.musical_key == "8A"
    assert len([c for c in t1.cues if c.cue_type == CueType.HOT_CUE]) == 2
    assert len([c for c in t1.cues if c.cue_type == CueType.LOOP]) == 2
    assert len(dict(final_lib.root_playlist.iter_playlists())) == 3


def _build_non_alpha_playlist_library(base_dir: Path) -> Library:
    t1 = Track(track_id="t1", file_path=str(base_dir / "1_Alpha.mp3"), title="Alpha", bpm=120.0)
    t2 = Track(track_id="t2", file_path=str(base_dir / "2_Beta.mp3"), title="Beta", bpm=124.0)
    t3 = Track(track_id="t3", file_path=str(base_dir / "3_Gamma.mp3"), title="Gamma", bpm=128.0)

    root = PlaylistNode(
        name="ROOT",
        is_folder=True,
        children=[
            PlaylistNode(name="Zebra", is_folder=False, track_ids=["t3", "t1", "t2"]),
            PlaylistNode(
                name="FolderB",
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
    lib = Library(source_format=FormatId.TRAKTOR_NML, root_playlist=root)
    for t in (t1, t2, t3):
        lib.add_track(t)
    return lib


def test_traktor_playlist_order_hybrid_and_incremental_merge(tmp_path: Path) -> None:
    adapter = TraktorNMLAdapter()
    nml_path = tmp_path / "order.nml"
    lib = _build_non_alpha_playlist_library(tmp_path / "Audio")

    adapter.write(lib, str(nml_path), ConversionOptions(incremental_merge=False))
    read_lib = adapter.read(str(nml_path))

    assert [c.name for c in read_lib.root_playlist.children] == [
        "Zebra",
        "FolderB",
        "Alpha",
        "EmptyFolder",
    ]
    zebra = read_lib.root_playlist.children[0]
    assert [read_lib.tracks[tid].title for tid in zebra.track_ids] == ["Gamma", "Alpha", "Beta"]

    folder_b = read_lib.root_playlist.children[1]
    assert folder_b.is_folder is True
    assert [c.name for c in folder_b.children] == [
        "FolderB (Tracks)",
        "Zulu",
        "Bravo",
        "EmptySub",
    ]
    assert [read_lib.tracks[tid].title for tid in folder_b.children[0].track_ids] == [
        "Gamma",
        "Alpha",
    ]
    assert [read_lib.tracks[tid].title for tid in folder_b.children[1].track_ids] == [
        "Beta",
        "Gamma",
    ]
    assert read_lib.root_playlist.children[2].track_ids == []
    assert read_lib.root_playlist.children[3].is_folder is True
    assert read_lib.root_playlist.children[3].children == []

    # Incremental merge into pre-existing NML preserves incoming sibling/track order first
    # and keeps untouched existing playlists/subfolders after.
    seed = Library(source_format=FormatId.TRAKTOR_NML)
    s_old = Track(track_id="old1", file_path=str(tmp_path / "Audio" / "0_Old.mp3"), title="Old", bpm=118.0)
    s_1 = Track(track_id="s1", file_path=str(tmp_path / "Audio" / "1_Alpha.mp3"), title="Alpha", bpm=120.0)
    seed.add_track(s_old)
    seed.add_track(s_1)
    seed.root_playlist = PlaylistNode(
        name="ROOT",
        is_folder=True,
        children=[
            PlaylistNode(name="KeepTop", is_folder=False, track_ids=["old1"]),
            PlaylistNode(
                name="FolderB",
                is_folder=True,
                children=[
                    PlaylistNode(name="OldSub", is_folder=False, track_ids=["old1"]),
                    PlaylistNode(name="Zulu", is_folder=False, track_ids=["s1", "old1"]),
                ],
            ),
        ],
    )
    merge_nml = tmp_path / "merge.nml"
    adapter.write(seed, str(merge_nml), ConversionOptions(incremental_merge=False))

    incoming = Library(source_format=FormatId.TRAKTOR_NML)
    t_a = Track(track_id="1", file_path=str(tmp_path / "Audio" / "1_Alpha.mp3"), title="Alpha", bpm=120.0)
    t_b = Track(track_id="2", file_path=str(tmp_path / "Audio" / "2_Beta.mp3"), title="Beta", bpm=124.0)
    incoming.add_track(t_a)
    incoming.add_track(t_b)
    incoming.root_playlist = PlaylistNode(
        name="ROOT",
        is_folder=True,
        children=[
            PlaylistNode(name="NewFirst", is_folder=False, track_ids=["2", "1"]),
            PlaylistNode(
                name="FolderB",
                is_folder=True,
                children=[PlaylistNode(name="Zulu", is_folder=False, track_ids=["2", "1"])],
            ),
        ],
    )
    adapter.write(incoming, str(merge_nml), ConversionOptions(incremental_merge=True))

    merged = adapter.read(str(merge_nml))
    assert [c.name for c in merged.root_playlist.children] == ["NewFirst", "FolderB", "KeepTop"]
    fb = merged.root_playlist.children[1]
    assert [c.name for c in fb.children] == ["Zulu", "OldSub"]
    assert [merged.tracks[tid].title for tid in fb.children[0].track_ids] == ["Beta", "Alpha"]
    assert [merged.tracks[tid].title for tid in fb.children[1].track_ids] == ["Old"]


@pytest.mark.parametrize("adapter_cls,ext", [(ITunesXMLAdapter, ".xml"), (DJCUArchiveAdapter, ".djcu")])
def test_itunes_and_archive_playlist_order_hybrid_and_merge(
    tmp_path: Path, adapter_cls: type, ext: str
) -> None:
    adapter = adapter_cls()
    target = tmp_path / f"order{ext}"
    lib = _build_non_alpha_playlist_library(tmp_path / "Audio")

    adapter.write(lib, str(target), ConversionOptions(incremental_merge=False))
    read_lib = adapter.read(str(target))

    assert [c.name for c in read_lib.root_playlist.children] == [
        "Zebra",
        "FolderB",
        "Alpha",
        "EmptyFolder",
    ]
    assert [read_lib.tracks[tid].title for tid in read_lib.root_playlist.children[0].track_ids] == [
        "Gamma",
        "Alpha",
        "Beta",
    ]
    fb = read_lib.root_playlist.children[1]
    assert [c.name for c in fb.children] == ["FolderB (Tracks)", "Zulu", "Bravo", "EmptySub"]
    assert [read_lib.tracks[tid].title for tid in fb.children[0].track_ids] == ["Gamma", "Alpha"]

    # Incremental merge with colliding track_id="1" for different files + nested folder merge
    seed = Library(source_format=adapter.format_id)
    seed.add_track(Track(track_id="1", file_path=str(tmp_path / "Audio" / "Existing.mp3"), title="Existing", bpm=115.0))
    seed.root_playlist = PlaylistNode(
        name="ROOT",
        is_folder=True,
        children=[
            PlaylistNode(name="KeepMe", is_folder=False, track_ids=["1"]),
            PlaylistNode(
                name="MixFolder",
                is_folder=True,
                children=[
                    PlaylistNode(name="OldSub", is_folder=False, track_ids=["1"]),
                    PlaylistNode(name="Zulu", is_folder=False, track_ids=["1"]),
                ],
            ),
        ],
    )
    merge_target = tmp_path / f"merge{ext}"
    adapter.write(seed, str(merge_target), ConversionOptions(incremental_merge=False))

    incoming = Library(source_format=adapter.format_id)
    incoming.add_track(Track(track_id="1", file_path=str(tmp_path / "Audio" / "Incoming1.mp3"), title="Incoming1", bpm=124.0))
    incoming.add_track(Track(track_id="2", file_path=str(tmp_path / "Audio" / "Incoming2.mp3"), title="Incoming2", bpm=126.0))
    incoming.root_playlist = PlaylistNode(
        name="ROOT",
        is_folder=True,
        children=[
            PlaylistNode(name="NewFirst", is_folder=False, track_ids=["2", "1"]),
            PlaylistNode(
                name="MixFolder",
                is_folder=True,
                children=[PlaylistNode(name="Zulu", is_folder=False, track_ids=["2", "1"])],
            ),
        ],
    )
    adapter.write(incoming, str(merge_target), ConversionOptions(incremental_merge=True))

    merged = adapter.read(str(merge_target))
    assert len(merged.tracks) == 3
    assert [c.name for c in merged.root_playlist.children] == ["NewFirst", "MixFolder", "KeepMe"]
    mf = merged.root_playlist.children[1]
    assert [c.name for c in mf.children] == ["Zulu", "OldSub"]
    assert [merged.tracks[tid].title for tid in mf.children[0].track_ids] == ["Incoming2", "Incoming1"]
    assert [merged.tracks[tid].title for tid in mf.children[1].track_ids] == ["Existing"]
    assert [merged.tracks[tid].title for tid in merged.root_playlist.children[2].track_ids] == ["Existing"]
