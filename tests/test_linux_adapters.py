"""Cross-platform Windows & Linux tests for all 9 DJ format adapters."""

from __future__ import annotations

from pathlib import Path, PurePosixPath
import sys
import xml.etree.ElementTree as ET

import pytest

from djcu2.adapters import get_adapter, list_adapters
from djcu2.adapters.archive import DJCUArchiveAdapter
from djcu2.adapters.base import file_uri_to_path, path_to_file_uri
from djcu2.adapters.djay_itunes import DjayProAdapter, ITunesXMLAdapter
from djcu2.adapters.engine_dj import (
    EngineDJAdapter,
    _from_engine_relpath,
    _to_engine_relpath,
)
from djcu2.adapters.rekordbox_usb import (
    RekordboxUSBAdapter,
    _from_pdb_file_path,
    _to_pdb_file_path,
    validate_rekordbox_usb,
)
from djcu2.adapters.rekordbox_xml import (
    RekordboxXMLAdapter,
    _location_to_path,
    _path_to_location,
)
from djcu2.adapters.serato import SeratoAdapter
from djcu2.adapters.traktor_nml import (
    TraktorNMLAdapter,
    _primary_key_to_path,
    path_to_traktor_location,
    traktor_location_to_path,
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

POSIX_TRACK_PATH = "/home/dj/Music/Track One.mp3"


def _posix_sample_library(track_path: str = POSIX_TRACK_PATH) -> Library:
    track = Track(
        track_id="1",
        file_path=track_path,
        title="Track One",
        artist="Linux DJ",
        album="Club EP",
        genre="House",
        bpm=124.0,
        musical_key="8A",
        duration_ms=240000.0,
        sample_rate=44100,
        bitrate=320,
        year=2025,
        rating=5,
        play_count=4,
        color=RGBColor(230, 40, 40),
        date_added="2025-02-01",
        beatgrid=BeatGrid(
            markers=[BeatMarker(position_ms=100.0, bpm=124.0, beat_number=1, meter="4/4")]
        ),
        cues=[
            CuePoint(
                position_ms=2000.0,
                cue_type=CueType.HOT_CUE,
                slot=0,
                name="Intro",
                color=RGBColor(40, 226, 20),
            ),
            CuePoint(
                position_ms=32000.0,
                end_ms=40000.0,
                cue_type=CueType.LOOP,
                slot=1,
                name="Main Loop",
                color=RGBColor(48, 90, 255),
            ),
        ],
    )
    root = PlaylistNode(
        name="ROOT",
        is_folder=True,
        children=[
            PlaylistNode(
                name="Linux Sets",
                is_folder=True,
                children=[
                    PlaylistNode(name="Peak Hour", is_folder=False, track_ids=["1"]),
                ],
            )
        ],
    )
    lib = Library(source_format=FormatId.REKORDBOX_XML, root_playlist=root)
    lib.add_track(track)
    return lib


# ---------------------------------------------------------------------------
# URI & Path Helper Tests
# ---------------------------------------------------------------------------


def test_rekordbox_xml_uri_roundtrip_posix_windows_unc() -> None:
    posix_path = "/home/dj/Music/Deep House.mp3"
    posix_uri = "file://localhost/home/dj/Music/Deep%20House.mp3"
    assert _path_to_location(posix_path) == posix_uri
    assert _location_to_path(posix_uri) == posix_path
    assert _location_to_path("file:///home/dj/Music/Deep%20House.mp3") == posix_path
    # Re-normalizing an existing POSIX URI must preserve forward slashes
    assert path_to_file_uri(posix_uri) == posix_uri
    assert file_uri_to_path(posix_uri) == posix_path

    # Windows & UNC paths remain unchanged
    win_path = r"C:\Music\House\Track One.mp3"
    win_uri = "file://localhost/C:/Music/House/Track%20One.mp3"
    assert _path_to_location(win_path) == win_uri
    assert _location_to_path(win_uri) == win_path

    unc_path = r"\\nas\audio\UNC Track.wav"
    unc_uri = "file://localhost//nas/audio/UNC%20Track.wav"
    assert _path_to_location(unc_path) == unc_uri
    assert _location_to_path(unc_uri) == unc_path


def test_traktor_nml_posix_location_roundtrip() -> None:
    vol, dir_attr, fname = path_to_traktor_location(POSIX_TRACK_PATH)
    assert vol == ""
    assert dir_attr == "/:home/:dj/:Music/:"
    assert fname == "Track One.mp3"
    assert traktor_location_to_path(vol, dir_attr, fname) == POSIX_TRACK_PATH
    assert traktor_location_to_path("/", dir_attr, fname) == POSIX_TRACK_PATH
    assert _primary_key_to_path(f"{vol}{dir_attr}{fname}") == POSIX_TRACK_PATH
    assert _primary_key_to_path(f"/{dir_attr}{fname}") == POSIX_TRACK_PATH


def test_rekordbox_usb_posix_path_resolution() -> None:
    posix_usb = PurePosixPath("/media/dj/MYUSB")

    # Track stored inside POSIX USB mount becomes /Contents/...
    on_usb = "/media/dj/MYUSB/Contents/Linux DJ/Track One.mp3"
    pdb_rel = _to_pdb_file_path(on_usb, posix_usb)  # type: ignore[arg-type]
    assert pdb_rel == "/Contents/Linux DJ/Track One.mp3"
    assert _from_pdb_file_path(pdb_rel, posix_usb) == on_usb  # type: ignore[arg-type]

    # Already USB-relative /Contents/... stays /Contents/...
    assert _to_pdb_file_path("/Contents/Linux DJ/Track One.mp3", posix_usb) == "/Contents/Linux DJ/Track One.mp3"  # type: ignore[arg-type]

    # Off-USB POSIX track preserves POSIX slashes cleanly
    off_pdb = _to_pdb_file_path(POSIX_TRACK_PATH, posix_usb)  # type: ignore[arg-type]
    assert off_pdb == POSIX_TRACK_PATH
    assert _from_pdb_file_path(off_pdb, posix_usb) == POSIX_TRACK_PATH  # type: ignore[arg-type]


def test_engine_dj_posix_path_resolution() -> None:
    posix_eng = PurePosixPath("/media/dj/MYUSB/Engine Library")

    # Track on POSIX USB resolves cleanly with ../Contents/...
    on_usb = "/media/dj/MYUSB/Contents/Linux DJ/Track One.mp3"
    rel = _to_engine_relpath(on_usb, posix_eng)  # type: ignore[arg-type]
    assert rel == "../Contents/Linux DJ/Track One.mp3"
    assert _from_engine_relpath(rel, posix_eng) == on_usb  # type: ignore[arg-type]
    assert _from_engine_relpath("../../Contents/Linux DJ/Track One.mp3", posix_eng) == on_usb  # type: ignore[arg-type]

    # POSIX track with Windows-hosted Engine Library root must not gain a Windows drive prefix
    win_root = Path(r"C:\Users\dj\Music\Engine Library")
    stored = _to_engine_relpath(POSIX_TRACK_PATH, win_root)
    assert stored == POSIX_TRACK_PATH
    assert _from_engine_relpath(stored, win_root) == POSIX_TRACK_PATH


# ---------------------------------------------------------------------------
# Full POSIX Round-Trip Tests Across All 9 Adapters
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("format_id", "rel_target"),
    [
        (FormatId.REKORDBOX_XML, "out_rekordbox.xml"),
        (FormatId.TRAKTOR_NML, "collection.nml"),
        (FormatId.VIRTUALDJ, "VirtualDJ"),
        (FormatId.ITUNES_XML, "iTunes Music Library.xml"),
        (FormatId.DJAY_PRO, "MediaLibrary.db"),
        (FormatId.ENGINE_DJ, "Engine Library"),
        (FormatId.SERATO, "_Serato_"),
        (FormatId.DJCU_ARCHIVE, "export.djcu"),
        (FormatId.REKORDBOX_USB, "usb_drive"),
    ],
)
def test_posix_audio_path_roundtrip_all_nine_adapters(
    tmp_path: Path, format_id: FormatId, rel_target: str
) -> None:
    adapter = get_adapter(format_id)
    src_lib = _posix_sample_library(POSIX_TRACK_PATH)
    target = tmp_path / rel_target

    opts = ConversionOptions(incremental_merge=False, create_backup=False)
    res = adapter.write(src_lib, str(target), opts)
    assert res.success is True, f"{format_id} write failed: {res.error}"
    assert res.tracks_written == 1

    read_lib = adapter.read(str(target))
    assert len(read_lib.tracks) == 1
    rt = next(iter(read_lib.tracks.values()))
    assert rt.file_path == POSIX_TRACK_PATH
    assert "\\" not in rt.file_path
    assert rt.title == "Track One"
    assert rt.artist == "Linux DJ"

    if format_id == FormatId.REKORDBOX_XML:
        tree = ET.parse(target)
        loc = tree.getroot().find("./COLLECTION/TRACK").attrib["Location"]  # type: ignore[union-attr]
        assert loc == "file://localhost/home/dj/Music/Track%20One.mp3"
    elif format_id == FormatId.TRAKTOR_NML:
        tree = ET.parse(target)
        loc_el = tree.getroot().find("./COLLECTION/ENTRY/LOCATION")
        assert loc_el is not None
        assert loc_el.attrib["VOLUME"] == ""
        assert loc_el.attrib["DIR"] == "/:home/:dj/:Music/:"
        assert loc_el.attrib["FILE"] == "Track One.mp3"
    elif format_id == FormatId.REKORDBOX_USB:
        assert validate_rekordbox_usb(str(target)) == []
        comp_xml = target / "PIONEER" / "rekordbox" / "rekordbox.xml"
        assert comp_xml.is_file()
        comp_lib = RekordboxXMLAdapter().read(str(comp_xml))
        assert next(iter(comp_lib.tracks.values())).file_path == POSIX_TRACK_PATH

    playlists = dict(read_lib.root_playlist.iter_playlists())
    assert "Linux Sets/Peak Hour" in playlists
    assert len(playlists["Linux Sets/Peak Hour"].track_ids) == 1


def test_djay_pro_json_posix_roundtrip(tmp_path: Path) -> None:
    adapter = DjayProAdapter()
    src_lib = _posix_sample_library(POSIX_TRACK_PATH)
    target = tmp_path / "djay_export.json"

    res = adapter.write(src_lib, str(target), ConversionOptions(incremental_merge=False))
    assert res.success is True
    read_lib = adapter.read(str(target))
    rt = next(iter(read_lib.tracks.values()))
    assert rt.file_path == POSIX_TRACK_PATH
    assert "\\" not in rt.file_path


# ---------------------------------------------------------------------------
# Linux Auto-Detection Tests (Mounted USB Volumes + Desktop + Wine/Proton)
# ---------------------------------------------------------------------------


def _isolate_linux_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    fake_home = tmp_path / "home" / "dj"
    fake_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    for var in ("APPDATA", "LOCALAPPDATA", "USERPROFILE", "OneDrive", "XDG_DATA_HOME", "WINEPREFIX"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("USER", "dj")
    return fake_home


def test_linux_usb_auto_detection_rekordbox_and_engine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = _isolate_linux_env(tmp_path, monkeypatch)

    usb_mount = tmp_path / "media" / "dj" / "MYUSB"
    rb_pdb = usb_mount / "PIONEER" / "rekordbox" / "export.pdb"
    rb_pdb.parent.mkdir(parents=True)
    rb_pdb.write_bytes(b"FAKE_PDB")

    eng_usb_db = usb_mount / "Engine Library" / "Database2" / "m.db"
    eng_usb_db.parent.mkdir(parents=True)
    eng_usb_db.write_bytes(b"FAKE_DB")

    eng_desktop_db = fake_home / "Music" / "Engine Library" / "Database2" / "m.db"
    eng_desktop_db.parent.mkdir(parents=True)
    eng_desktop_db.write_bytes(b"FAKE_DB")

    monkeypatch.setattr(
        "djcu2.core.platform_paths.iter_mounted_volumes",
        lambda **kwargs: [usb_mount],
    )

    rb_detected = RekordboxUSBAdapter().detect_default_paths()
    assert rb_detected == [str(usb_mount)]

    eng_detected = EngineDJAdapter().detect_default_paths()
    assert str(fake_home / "Music" / "Engine Library") in eng_detected
    assert str(usb_mount / "Engine Library") in eng_detected


def test_linux_desktop_and_wine_auto_detection_all_adapters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = _isolate_linux_env(tmp_path, monkeypatch)
    usb_mount = tmp_path / "media" / "dj" / "MYUSB"
    usb_mount.mkdir(parents=True)
    monkeypatch.setattr(
        "djcu2.core.platform_paths.iter_mounted_volumes",
        lambda **kwargs: [usb_mount],
    )

    wine_user = fake_home / ".wine" / "drive_c" / "users" / "dj"

    # Serato: ~/Music/_Serato_ + mounted USB <vol>/_Serato_ + Wine prefix
    serato_home = fake_home / "Music" / "_Serato_"
    serato_home.mkdir(parents=True)
    serato_usb = usb_mount / "_Serato_"
    serato_usb.mkdir(parents=True)
    serato_wine = wine_user / "Music" / "_Serato_"
    serato_wine.mkdir(parents=True)
    serato_paths = SeratoAdapter().detect_default_paths()
    assert str(serato_home) in serato_paths
    assert str(serato_usb) in serato_paths
    assert str(serato_wine) in serato_paths

    # Rekordbox XML: ~/Music, ~/.local/share/Pioneer/rekordbox, Wine AppData/Roaming
    rb_music = fake_home / "Music" / "rekordbox.xml"
    rb_music.write_text("<DJ_PLAYLISTS Version='1.0.0'/>", encoding="utf-8")
    rb_xdg = fake_home / ".local" / "share" / "Pioneer" / "rekordbox" / "rekordbox.xml"
    rb_xdg.parent.mkdir(parents=True)
    rb_xdg.write_text("<DJ_PLAYLISTS Version='1.0.0'/>", encoding="utf-8")
    rb_wine = wine_user / "AppData" / "Roaming" / "Pioneer" / "rekordbox" / "rekordbox.xml"
    rb_wine.parent.mkdir(parents=True)
    rb_wine.write_text("<DJ_PLAYLISTS Version='1.0.0'/>", encoding="utf-8")
    rb_paths = RekordboxXMLAdapter().detect_default_paths()
    assert str(rb_music) in rb_paths
    assert str(rb_xdg) in rb_paths
    assert str(rb_wine) in rb_paths

    # Traktor NML: ~/Documents/Native Instruments/Traktor* + Wine prefix
    traktor_native = fake_home / "Documents" / "Native Instruments" / "Traktor 3.11.1" / "collection.nml"
    traktor_native.parent.mkdir(parents=True)
    traktor_native.write_text("<NML VERSION='19'/>", encoding="utf-8")
    traktor_wine = wine_user / "Documents" / "Native Instruments" / "Traktor 4.0.0" / "collection.nml"
    traktor_wine.parent.mkdir(parents=True)
    traktor_wine.write_text("<NML VERSION='19'/>", encoding="utf-8")
    traktor_paths = TraktorNMLAdapter().detect_default_paths()
    assert str(traktor_native) in traktor_paths
    assert str(traktor_wine) in traktor_paths

    # VirtualDJ: ~/Documents/VirtualDJ + ~/.local/share/VirtualDJ + Wine prefix
    vdj_docs = fake_home / "Documents" / "VirtualDJ"
    vdj_docs.mkdir(parents=True)
    (vdj_docs / "database.xml").write_text("<VirtualDJ_Database/>", encoding="utf-8")
    vdj_xdg = fake_home / ".local" / "share" / "VirtualDJ"
    vdj_xdg.mkdir(parents=True)
    (vdj_xdg / "database.xml").write_text("<VirtualDJ_Database/>", encoding="utf-8")
    vdj_wine = wine_user / "Documents" / "VirtualDJ"
    vdj_wine.mkdir(parents=True)
    (vdj_wine / "database.xml").write_text("<VirtualDJ_Database/>", encoding="utf-8")
    vdj_paths = VirtualDJAdapter().detect_default_paths()
    assert str(vdj_docs) in vdj_paths
    assert str(vdj_xdg) in vdj_paths
    assert str(vdj_wine) in vdj_paths

    # djay Pro & iTunes XML without LOCALAPPDATA set (must not crash)
    djay_lib = fake_home / "Music" / "djay" / "djay Media Library.djayMediaLibrary"
    djay_lib.parent.mkdir(parents=True)
    djay_lib.mkdir()
    djay_paths = DjayProAdapter().detect_default_paths()
    assert str(djay_lib) in djay_paths

    itunes_xml = fake_home / "Music" / "iTunes" / "iTunes Music Library.xml"
    itunes_xml.parent.mkdir(parents=True)
    itunes_xml.write_text("<plist version='1.0'><dict/></plist>", encoding="utf-8")
    mixxx_xml = fake_home / "Music" / "Mixxx" / "iTunes Music Library.xml"
    mixxx_xml.parent.mkdir(parents=True)
    mixxx_xml.write_text("<plist version='1.0'><dict/></plist>", encoding="utf-8")
    itunes_paths = ITunesXMLAdapter().detect_default_paths()
    assert str(itunes_xml) in itunes_paths
    assert str(mixxx_xml) in itunes_paths


def test_default_export_paths_clean_on_linux(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = _isolate_linux_env(tmp_path, monkeypatch)
    custom_out = tmp_path / "exports"

    for adapter in list_adapters():
        default_p = adapter.default_export_path()
        assert str(fake_home) in default_p
        custom_p = adapter.default_export_path(str(custom_out))
        assert str(custom_out) in custom_p
