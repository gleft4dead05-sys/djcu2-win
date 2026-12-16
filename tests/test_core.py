"""Unit tests for djcu2.core, djcu2.adapters.base/registry, and djcu2.cli."""

from __future__ import annotations

import json
from pathlib import Path
import struct

from mutagen.flac import FLAC
from mutagen.id3 import ID3, COMM, TKEY, TXXX
from mutagen.mp3 import MP3
import pytest

from djcu2 import adapters as adapter_registry
from djcu2.adapters.base import AdapterCapabilities, BaseAdapter
from djcu2.cli import main as cli_main
from djcu2.core.backup import BackupManager
from djcu2.core.demo import create_demo_library
from djcu2.core.engine import ConversionEngine
from djcu2.core.mik import MixedInKeyEnricher
from djcu2.core.model import (
    BeatGrid,
    BeatMarker,
    ConversionOptions,
    ConversionReport,
    CuePoint,
    CueType,
    FormatId,
    Library,
    PathRemapRule,
    PlaylistNode,
    RGBColor,
    TargetResult,
    Track,
)
from djcu2.core.translate import (
    apply_path_remaps,
    engine_ordinal_to_key,
    file_uri_to_windows_path,
    key_to_engine_ordinal,
    key_to_traktor_index,
    nearest_rekordbox_color,
    normalize_key,
    prepare_library_for_conversion,
    traktor_index_to_key,
    windows_path_to_file_uri,
)


def _create_minimal_mp3(path: Path) -> None:
    """Write a minimal valid MPEG-1 Layer III frame so mutagen MP3() can tag it."""
    # MPEG1 Layer3, 128kbps (index 9), 44100Hz (index 0), no padding -> frame size 417 bytes
    header = bytes([0xFF, 0xFB, 0x90, 0x00])
    frame = header + b"\x00" * (417 - 4)
    path.write_bytes(frame * 3)


def _create_minimal_flac(path: Path) -> None:
    """Write a minimal valid FLAC stream (fLaC + STREAMINFO last block) for mutagen FLAC()."""
    # STREAMINFO is 34 bytes: min/max block=4096, min/max frame=0, sample_rate=44100, ch=2, bps=16, total=0
    streaminfo = bytearray(34)
    struct.pack_into(">HH", streaminfo, 0, 4096, 4096)
    # bytes 10..17: 20-bit sample_rate (44100), 3-bit ch-1 (1), 5-bit bps-1 (15), 36-bit total_samples (0)
    packed = (44100 << 44) | (1 << 41) | (15 << 36) | 0
    struct.pack_into(">Q", streaminfo, 10, packed)
    # Metadata block header: last=1 (0x80), type=0 (STREAMINFO), length=34
    block_hdr = bytes([0x80, 0x00, 0x00, 34])
    path.write_bytes(b"fLaC" + block_hdr + bytes(streaminfo))


# ---------------------------------------------------------------------------
# model.py tests
# ---------------------------------------------------------------------------


def test_rgb_color_conversions() -> None:
    c = RGBColor(255, 16, 0)
    assert c.to_hex() == "#FF1000"
    assert c.to_int() == 0xFF1000
    assert RGBColor.from_hex("#ff1000") == c
    assert RGBColor.from_hex("0xFF1000") == c
    assert RGBColor.from_hex("#80FF1000") == c
    assert RGBColor.from_hex("#F10") == RGBColor(255, 17, 0)
    clamped = RGBColor(-10, 300, 128)
    assert (clamped.r, clamped.g, clamped.b) == (0, 255, 128)


def test_cue_and_beatgrid_properties() -> None:
    hot = CuePoint(position_ms=1000.0, cue_type=CueType.HOT_CUE, slot=0)
    assert not hot.is_loop
    loop = CuePoint(position_ms=1000.0, cue_type=CueType.LOOP, slot=1, end_ms=5000.0)
    assert loop.is_loop
    hot_with_end = CuePoint(position_ms=1000.0, cue_type=CueType.HOT_CUE, end_ms=3000.0)
    assert hot_with_end.is_loop

    empty_grid = BeatGrid()
    assert not empty_grid.is_dynamic
    assert empty_grid.primary_bpm is None
    assert empty_grid.first_beat_ms is None

    static_grid = BeatGrid(markers=[BeatMarker(position_ms=25.0, bpm=128.0)], locked=True)
    assert not static_grid.is_dynamic
    assert static_grid.primary_bpm == 128.0
    assert static_grid.first_beat_ms == 25.0

    dyn_grid = BeatGrid(
        markers=[
            BeatMarker(position_ms=25.0, bpm=120.0),
            BeatMarker(position_ms=60025.0, bpm=124.0),
        ]
    )
    assert dyn_grid.is_dynamic
    assert dyn_grid.primary_bpm == 120.0


def test_track_canonical_path_and_library_filtering() -> None:
    t1 = Track(track_id="1", file_path=r"C:\Music\House\Track A.mp3", title="A")
    t2 = Track(track_id="2", file_path=r"C:\Music\Techno\Track B.mp3", title="B")
    t3 = Track(track_id="3", file_path=r"\\NAS\Audio\Track C.flac", title="C")
    assert t1.canonical_path_key() == "c:/music/house/track a.mp3"
    assert t3.canonical_path_key() == "//nas/audio/track c.flac"

    lib = Library(source_format=FormatId.REKORDBOX_XML)
    lib.add_track(t1)
    lib.add_track(t2)
    lib.add_track(t3)

    assert lib.find_track_by_path("file://localhost/C:/Music/House/Track%20A.mp3") == t1
    assert lib.find_track_by_path(r"c:/music/techno/track b.mp3") == t2
    assert lib.find_track_by_path(r"C:\missing.mp3") is None

    p_house = PlaylistNode(name="House", track_ids=["1"])
    p_tech = PlaylistNode(name="Techno", track_ids=["2"])
    folder = PlaylistNode(name="Club", is_folder=True, children=[p_house, p_tech])
    p_open = PlaylistNode(name="Open", track_ids=["3"])
    lib.root_playlist = PlaylistNode(name="ROOT", is_folder=True, children=[folder, p_open])

    listed = [(p, n.name) for p, n in lib.root_playlist.iter_playlists()]
    assert listed == [
        ("Club/House", "House"),
        ("Club/Techno", "Techno"),
        ("Open", "Open"),
    ]

    filtered = lib.filter_by_playlists({"Club/House"})
    assert list(filtered.tracks.keys()) == ["1"]
    assert [(p, n.name) for p, n in filtered.root_playlist.iter_playlists()] == [
        ("Club/House", "House")
    ]

    # Folder-level selection includes children
    filtered_folder = lib.filter_by_playlists({"Club"})
    assert set(filtered_folder.tracks.keys()) == {"1", "2"}


def test_conversion_report_serialization() -> None:
    report = ConversionReport(
        source_format=FormatId.REKORDBOX_XML,
        source_path=r"C:\rb.xml",
        started_at="2026-01-01T00:00:00Z",
        finished_at="2026-01-01T00:00:02Z",
        total_source_tracks=12,
        selected_tracks=6,
        mik_enriched_tracks=2,
        results=[
            TargetResult(
                target_format=FormatId.TRAKTOR_NML,
                target_path=r"C:\out.nml",
                success=True,
                tracks_written=6,
                tracks_added=6,
                playlists_written=2,
                hot_cues_written=10,
                dry_run=True,
            )
        ],
    )
    d = report.to_dict()
    assert d["source_format"] == "rekordbox_xml"
    assert d["results"][0]["target_format"] == "traktor_nml"
    md = report.to_markdown()
    assert "DRY-RUN OK" in md
    assert "traktor_nml" in md


# ---------------------------------------------------------------------------
# translate.py tests
# ---------------------------------------------------------------------------


def test_key_translations_and_ordinals() -> None:
    assert normalize_key("Am", "camelot") == "8A"
    assert normalize_key("8A", "open_key") == "1m"
    assert normalize_key("1d", "camelot") == "8B"
    assert normalize_key("C major", "camelot") == "8B"
    assert normalize_key("F#m", "camelot") == "11A"
    assert normalize_key("11A", "musical") == "F#m"
    assert normalize_key("8A - Energy 7", "camelot") == "8A"
    assert normalize_key("Am", "keep") == "Am"

    # Full 24-key roundtrips for Engine DJ & Traktor
    seen_engine = set()
    seen_traktor = set()
    for num in range(1, 13):
        for letter in ("A", "B"):
            cam = f"{num}{letter}"
            eng = key_to_engine_ordinal(cam)
            trk = key_to_traktor_index(cam)
            assert eng is not None and 0 <= eng <= 23
            assert trk is not None and 0 <= trk <= 23
            seen_engine.add(eng)
            seen_traktor.add(trk)
            assert engine_ordinal_to_key(eng) == cam
            assert traktor_index_to_key(trk) == cam
    assert len(seen_engine) == 24
    assert len(seen_traktor) == 24


def test_color_uri_and_path_remap() -> None:
    rb_red = nearest_rekordbox_color(RGBColor(240, 35, 42))
    assert rb_red == RGBColor(230, 40, 40)

    win_path = r"C:\Users\DJ\Music\My Track #1.mp3"
    uri = windows_path_to_file_uri(win_path)
    assert uri == "file://localhost/C:/Users/DJ/Music/My%20Track%20%231.mp3"
    assert file_uri_to_windows_path(uri) == win_path

    remapped = apply_path_remaps(
        r"D:\OldDrive\Sets\Track.mp3",
        [PathRemapRule(r"d:\olddrive", r"E:\NewSSD")],
    )
    assert remapped == r"E:\NewSSD\Sets\Track.mp3"


def test_prepare_library_for_conversion() -> None:
    lib = create_demo_library()
    opts = ConversionOptions(
        selected_playlists=["Club Sets/House"],
        include_memory_cues=False,
        include_colors=False,
        include_ratings_plays=False,
        key_format="open_key",
        cue_offset_ms=26.0,
        path_remaps=[PathRemapRule(r"C:\Users\DJ\Music\DemoCollection", r"D:\GigUSB")],
    )
    prepared = prepare_library_for_conversion(lib, opts)
    assert len(prepared.tracks) == 3
    t101 = prepared.tracks["101"]
    assert t101.file_path == r"D:\GigUSB\House\Velvet_Horizon_Midnight_Groove.mp3"
    assert t101.musical_key == "1m"
    assert t101.color is None
    assert t101.rating == 0
    assert t101.play_count == 0
    assert all(c.cue_type != CueType.MEMORY_CUE for c in t101.cues)
    assert all(c.color is None for c in t101.cues)
    assert t101.cues[0].position_ms == pytest.approx(42.0 + 26.0)
    assert t101.beatgrid.first_beat_ms == pytest.approx(42.0 + 26.0)
    # Original library untouched
    assert lib.tracks["101"].rating == 5


# ---------------------------------------------------------------------------
# mik.py tests
# ---------------------------------------------------------------------------


def test_mik_enricher_mp3_and_flac(tmp_path: Path) -> None:
    mp3_path = tmp_path / "sample.mp3"
    _create_minimal_mp3(mp3_path)
    audio = MP3(str(mp3_path))
    audio.tags = ID3()
    audio.tags.add(TKEY(encoding=3, text=["Am"]))
    audio.tags.add(COMM(encoding=3, lang="eng", desc="", text=["8A - Energy 7"]))
    audio.tags.add(
        TXXX(
            encoding=3,
            desc="MIK_CUES",
            text=[
                json.dumps(
                    [
                        {
                            "position_ms": 12000.0,
                            "name": "MIK Energy Peak",
                            "slot": 5,
                            "color": "#FF0000",
                        }
                    ]
                )
            ],
        )
    )
    audio.save()

    flac_path = tmp_path / "sample.flac"
    _create_minimal_flac(flac_path)
    flac = FLAC(str(flac_path))
    flac["INITIALKEY"] = "11A"
    flac["ENERGY"] = "9"
    flac.save()

    lib = Library(source_format=FormatId.REKORDBOX_XML)
    t1 = Track(track_id="1", file_path=str(mp3_path), title="MP3 Track")
    t2 = Track(track_id="2", file_path=str(flac_path), title="FLAC Track", musical_key="1A")
    t3 = Track(track_id="3", file_path=str(tmp_path / "missing.mp3"), title="Missing")
    lib.add_track(t1)
    lib.add_track(t2)
    lib.add_track(t3)

    enricher = MixedInKeyEnricher()
    count = enricher.enrich_library(lib, override_key=False, import_cues=True)
    assert count == 2
    assert t1.musical_key == "8A"
    assert t1.energy == 7
    assert len(t1.cues) == 1
    assert t1.cues[0].name == "MIK Energy Peak"
    # Existing key preserved when override_key=False, energy added
    assert t2.musical_key == "1A"
    assert t2.energy == 9

    assert enricher.enrich_track(t2, override_key=True)
    assert t2.musical_key == "11A"


# ---------------------------------------------------------------------------
# backup.py tests
# ---------------------------------------------------------------------------


def test_backup_manager_file_and_dir(tmp_path: Path) -> None:
    backup_dir = tmp_path / "backups"
    mgr = BackupManager(str(backup_dir))

    # Non-existent target returns None
    assert mgr.create_backup(str(tmp_path / "nope.xml"), FormatId.REKORDBOX_XML) is None

    # File backup & restore
    target_file = tmp_path / "collection.nml"
    target_file.write_text("<NML>original</NML>", encoding="utf-8")
    snap_file = mgr.create_backup(str(target_file), FormatId.TRAKTOR_NML)
    assert snap_file is not None
    target_file.write_text("<NML>corrupted</NML>", encoding="utf-8")
    mgr.restore_backup(snap_file)
    assert target_file.read_text(encoding="utf-8") == "<NML>original</NML>"

    # Directory backup & restore
    target_dir = tmp_path / "_Serato_"
    (target_dir / "Subcrates").mkdir(parents=True)
    (target_dir / "Subcrates" / "House.crate").write_bytes(b"CRATE1")
    snap_dir = mgr.create_backup(str(target_dir), FormatId.SERATO)
    assert snap_dir is not None
    (target_dir / "Subcrates" / "House.crate").write_bytes(b"MODIFIED")
    (target_dir / "Subcrates" / "Extra.crate").write_bytes(b"EXTRA")
    mgr.restore_backup(snap_dir)
    assert (target_dir / "Subcrates" / "House.crate").read_bytes() == b"CRATE1"
    assert not (target_dir / "Subcrates" / "Extra.crate").exists()

    listed = mgr.list_backups()
    assert len(listed) == 2
    assert listed[0].backup_path == snap_dir  # newest first
    assert mgr.delete_backup(snap_file)
    assert len(mgr.list_backups()) == 1


# ---------------------------------------------------------------------------
# demo.py & engine.py & registry & cli.py tests
# ---------------------------------------------------------------------------


def test_demo_library_structure() -> None:
    lib = create_demo_library()
    assert len(lib.tracks) == 12
    playlists = list(lib.root_playlist.iter_playlists())
    paths = [p for p, _ in playlists]
    assert paths == [
        "Club Sets/House",
        "Club Sets/Techno",
        "Bass & Breaks/Drum & Bass",
        "Open Format",
    ]
    dyn_count = sum(1 for t in lib.tracks.values() if t.beatgrid.is_dynamic)
    static_count = sum(1 for t in lib.tracks.values() if not t.beatgrid.is_dynamic and t.beatgrid.markers)
    assert dyn_count >= 4
    assert static_count >= 6
    assert any(c.cue_type == CueType.MEMORY_CUE for t in lib.tracks.values() for c in t.cues)
    assert any(c.is_loop for t in lib.tracks.values() for c in t.cues)


class _MockTargetAdapter(BaseAdapter):
    format_id = FormatId.DJCU_ARCHIVE
    display_name = "Mock Archive"
    description = "Mock adapter for isolated core tests"
    capabilities = AdapterCapabilities(default_extension=".djcu")

    def read(self, source_path: str) -> Library:
        return create_demo_library()

    def write(self, library: Library, target_path: str, options: ConversionOptions) -> TargetResult:
        if not options.dry_run:
            p = Path(target_path)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(
                json.dumps({"tracks": sorted(library.tracks.keys())}),
                encoding="utf-8",
            )
        return TargetResult(
            target_format=self.format_id,
            target_path=target_path,
            success=True,
            tracks_written=len(library.tracks),
            tracks_added=len(library.tracks),
            playlists_written=len(list(library.root_playlist.iter_playlists())),
            dry_run=options.dry_run,
        )


class _FailingAdapter(BaseAdapter):
    format_id = FormatId.TRAKTOR_NML
    display_name = "Failing Mock"
    capabilities = AdapterCapabilities(default_extension=".nml")

    def read(self, source_path: str) -> Library:
        raise NotImplementedError

    def write(self, library: Library, target_path: str, options: ConversionOptions) -> TargetResult:
        raise RuntimeError("Simulated target failure")


def test_engine_convert_backups_dry_run_and_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def _fake_get_adapter(fmt):
        coerced = fmt if isinstance(fmt, FormatId) else FormatId(fmt)
        if coerced == FormatId.DJCU_ARCHIVE:
            return _MockTargetAdapter()
        if coerced == FormatId.TRAKTOR_NML:
            return _FailingAdapter()
        return _MockTargetAdapter()

    monkeypatch.setattr("djcu2.core.engine.get_adapter", _fake_get_adapter)
    monkeypatch.setattr("djcu2.cli.get_adapter", _fake_get_adapter)

    backup_dir = tmp_path / "backups"
    target_out = tmp_path / "exports" / "out.djcu"
    target_out.parent.mkdir(parents=True)
    target_out.write_text("OLD_ARCHIVE", encoding="utf-8")

    # 1) Dry run must NOT touch existing file or create backup
    dry_opts = ConversionOptions(
        selected_playlists=["Open Format"],
        backup_dir=str(backup_dir),
        create_backup=True,
        dry_run=True,
    )
    dry_report = ConversionEngine().convert(
        FormatId.REKORDBOX_XML,
        str(tmp_path / "unused.xml"),
        [(FormatId.DJCU_ARCHIVE, str(target_out))],
        dry_opts,
    )
    assert dry_report.selected_tracks == 3
    assert dry_report.results[0].dry_run is True
    assert target_out.read_text(encoding="utf-8") == "OLD_ARCHIVE"
    assert BackupManager(str(backup_dir)).list_backups() == []

    # 2) Real run creates backup, writes target, and isolates failing second target
    progress_events: list[tuple[int, int, str]] = []
    real_opts = ConversionOptions(
        selected_playlists=["Club Sets/House"],
        backup_dir=str(backup_dir),
        create_backup=True,
        dry_run=False,
    )
    real_report = ConversionEngine().convert(
        FormatId.REKORDBOX_XML,
        str(tmp_path / "unused.xml"),
        [
            (FormatId.DJCU_ARCHIVE, str(target_out)),
            (FormatId.TRAKTOR_NML, str(tmp_path / "fail.nml")),
        ],
        real_opts,
        progress_cb=lambda cur, tot, msg: progress_events.append((cur, tot, msg)),
    )
    assert len(progress_events) >= 3
    assert real_report.results[0].success is True
    assert real_report.results[0].backup_path is not None
    assert json.loads(target_out.read_text(encoding="utf-8"))["tracks"] == ["101", "102", "103"]
    assert real_report.results[1].success is False
    assert "Simulated target failure" in (real_report.results[1].error or "")

    # 3) CLI commands: demo, backups, restore, convert
    assert cli_main(["demo", "--json"]) == 0
    demo_out = json.loads(capsys.readouterr().out)
    assert demo_out["tracks"] == 12

    assert cli_main(["backups", "--backup-dir", str(backup_dir), "--json"]) == 0
    backups_json = json.loads(capsys.readouterr().out)
    assert len(backups_json) == 1

    restored_copy = tmp_path / "restored.djcu"
    assert (
        cli_main(
            [
                "restore",
                backups_json[0]["backup_path"],
                "--to",
                str(restored_copy),
                "--backup-dir",
                str(backup_dir),
            ]
        )
        == 0
    )
    assert restored_copy.read_text(encoding="utf-8") == "OLD_ARCHIVE"
    assert "Restored backup to:" in capsys.readouterr().out

    assert cli_main(["detect", "--json"]) == 0
    _ = json.loads(capsys.readouterr().out)

    assert cli_main(["inspect", "djcu_archive", str(target_out), "--json"]) == 0
    inspect_out = json.loads(capsys.readouterr().out)
    assert inspect_out["tracks"] == 12

    cli_target = tmp_path / "cli_out.djcu"
    assert (
        cli_main(
            [
                "convert",
                "--demo",
                "--to",
                f"djcu_archive={cli_target}",
                "--playlist",
                "Open Format",
                "--no-backup",
                "--json",
            ]
        )
        == 0
    )
    cli_report = json.loads(capsys.readouterr().out)
    assert cli_report["selected_tracks"] == 3
    assert json.loads(cli_target.read_text(encoding="utf-8"))["tracks"] == ["401", "402", "403"]

    # Registry smoke check (does not fail if some sibling adapters aren't written yet)
    _ = adapter_registry.detect_all_sources()


def test_is_engine_stem_track_and_prepare_library_ignores_stems() -> None:
    from djcu2.core.translate import is_engine_stem_track

    assert is_engine_stem_track("Stems/Track.stem.mp4") is True
    assert is_engine_stem_track("../Engine Library/Stems/abc.stem.m4a") is True
    assert is_engine_stem_track(r"D:\Music\Track.mp3", file_type="stems") is True
    assert is_engine_stem_track(r"D:\Music\Track.stems") is True
    assert is_engine_stem_track(r"C:\Music\Tracks\Base_Song.mp3", file_type="mp3") is False

    lib = Library(
        source_format=FormatId.ENGINE_DJ,
        root_playlist=PlaylistNode(
            name="ROOT",
            is_folder=True,
            children=[PlaylistNode(name="Set", track_ids=["base1", "stem1", "stem2"])],
        ),
    )
    lib.add_track(Track(track_id="base1", file_path=r"D:\Contents\Artist\Base.mp3", title="Base"))
    lib.add_track(
        Track(
            track_id="stem1",
            file_path=r"D:\Engine Library\Stems\Base.stem.mp4",
            title="Base (Stems)",
        )
    )
    lib.add_track(
        Track(
            track_id="stem2",
            file_path=r"D:\Music\HiddenStem.mp4",
            title="Hidden Stem",
            extra={"file_type": "stems"},
        )
    )

    prepared = prepare_library_for_conversion(lib, ConversionOptions())
    assert list(prepared.tracks.keys()) == ["base1"]
    pls = dict(prepared.root_playlist.iter_playlists())
    assert pls["Set"].track_ids == ["base1"]
    assert any("Ignored 2 Engine DJ stem track(s)" in w for w in prepared.warnings)
