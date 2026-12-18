"""Comprehensive tests for djcu2.core.set_designer and `djcu2 set design` CLI."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from djcu2.adapters import get_adapter
from djcu2.cli import main as cli_main
from djcu2.core.demo import create_demo_library
from djcu2.core.engine import ConversionEngine
from djcu2.core.model import (
    BeatGrid,
    BeatMarker,
    ConversionOptions,
    CuePoint,
    CueType,
    FormatId,
    Library,
    PlaylistNode,
    Track,
)
from djcu2.core.set_designer import (
    DJSet,
    EnergyCurvePreset,
    SetEntry,
    TransitionType,
    analyze_set,
    auto_order_set,
    build_set_library,
    default_mix_points,
    design_set_around_playlist,
    estimate_track_energy,
    export_m3u8,
    export_set_sheet_html,
    export_set_sheet_markdown,
    list_library_playlists,
    load_set_from_playlist,
    parse_camelot,
    resolve_playlist,
    resolve_unique_playlist_name,
    score_transition,
    suggest_next_tracks,
    target_energy_curve,
    write_set_to_dj_apps,
)


def _mk_track(
    tid: str,
    *,
    title: str = "",
    artist: str = "DJ Test",
    bpm: float | None = 124.0,
    key: str = "8A",
    energy: int | None = None,
    genre: str = "House",
    duration_ms: float | None = 300000.0,
    cues: list[CuePoint] | None = None,
) -> Track:
    return Track(
        track_id=tid,
        file_path=rf"C:\Music\{tid}.mp3",
        title=title or f"Track {tid}",
        artist=artist,
        genre=genre,
        bpm=bpm,
        musical_key=key,
        duration_ms=duration_ms,
        energy=energy,
        cues=cues or [],
    )


# ---------------------------------------------------------------------------
# Key parsing, energy estimation, curves, and default mix points
# ---------------------------------------------------------------------------


def test_parse_camelot_variants() -> None:
    assert parse_camelot("8A") == (8, "A")
    assert parse_camelot("08a") == (8, "A")
    assert parse_camelot("12B") == (12, "B")
    assert parse_camelot("1m") == (8, "A")
    assert parse_camelot("1d") == (8, "B")
    assert parse_camelot("Am") == (8, "A")
    assert parse_camelot("C") == (8, "B")
    assert parse_camelot("F#m") == (11, "A")
    assert parse_camelot("8A - Energy 7") == (8, "A")
    assert parse_camelot("") is None
    assert parse_camelot("not_a_key") is None


def test_estimate_track_energy() -> None:
    explicit = _mk_track("e1", bpm=120.0, energy=9)
    assert estimate_track_energy(explicit) == 9
    clamped_high = _mk_track("e2", energy=42)
    assert estimate_track_energy(clamped_high) == 10
    clamped_low = _mk_track("e3", energy=-3)
    assert estimate_track_energy(clamped_low) == 1

    chill = _mk_track("c1", bpm=100.0, genre="Chill Lounge")
    peak = _mk_track("p1", bpm=140.0, genre="Hard Techno")
    assert 1 <= estimate_track_energy(chill) <= 10
    assert 1 <= estimate_track_energy(peak) <= 10
    assert estimate_track_energy(peak) > estimate_track_energy(chill)


def test_target_energy_curve_presets() -> None:
    assert target_energy_curve(0, EnergyCurvePreset.WARMUP_PEAK_COOLDOWN) == []
    one = target_energy_curve(1, EnergyCurvePreset.STEADY_PEAK)
    assert len(one) == 1 and 1.0 <= one[0] <= 10.0

    for preset in EnergyCurvePreset:
        curve = target_energy_curve(12, preset)
        assert len(curve) == 12
        assert all(1.0 <= v <= 10.0 for v in curve)

    gradual = target_energy_curve(8, EnergyCurvePreset.GRADUAL_BUILD)
    assert all(gradual[i] <= gradual[i + 1] for i in range(len(gradual) - 1))

    wpc = target_energy_curve(10, EnergyCurvePreset.WARMUP_PEAK_COOLDOWN)
    assert max(wpc) > wpc[0]
    assert max(wpc) > wpc[-1]

    chill = target_energy_curve(6, EnergyCurvePreset.CHILL_LOUNGE)
    steady = target_energy_curve(6, EnergyCurvePreset.STEADY_PEAK)
    assert max(chill) < min(steady)


def test_default_mix_points() -> None:
    lib = create_demo_library()
    t101 = lib.tracks["101"]
    mix_in, mix_out = default_mix_points(t101)
    assert mix_in == 42.0
    assert mix_out == 278751.0

    bare = Track(
        track_id="b1",
        file_path=r"C:\Music\bare.mp3",
        duration_ms=240000.0,
        beatgrid=BeatGrid(markers=[BeatMarker(position_ms=125.0, bpm=125.0)]),
    )
    b_in, b_out = default_mix_points(bare)
    assert b_in == 125.0
    assert b_out == 208000.0

    empty = Track(track_id="empty", file_path=r"C:\Music\empty.mp3")
    assert default_mix_points(empty) == (None, None)


# ---------------------------------------------------------------------------
# Transition scoring rules
# ---------------------------------------------------------------------------


def test_score_transition_camelot_rules() -> None:
    base = _mk_track("a", bpm=124.0, key="8A", energy=7)

    same = score_transition(base, _mk_track("b", bpm=124.0, key="8A", energy=7))
    assert same.harmonic_score == 100.0
    assert same.bpm_score == 100.0
    assert same.overall_score == 100.0
    assert same.rating == "excellent"

    adj_up = score_transition(base, _mk_track("b", bpm=124.0, key="9A", energy=7))
    adj_dn = score_transition(base, _mk_track("b", bpm=124.0, key="7A", energy=7))
    assert adj_up.harmonic_score == 95.0
    assert adj_dn.harmonic_score == 95.0

    wrap = score_transition(
        _mk_track("w1", bpm=124.0, key="12A"),
        _mk_track("w2", bpm=124.0, key="1A"),
    )
    assert wrap.harmonic_score == 95.0

    rel = score_transition(base, _mk_track("b", bpm=124.0, key="8B", energy=7))
    assert rel.harmonic_score == 92.0

    boost = score_transition(base, _mk_track("b", bpm=124.0, key="10A", energy=8))
    assert boost.harmonic_score == 82.0
    assert boost.energy_delta == 1

    diag = score_transition(base, _mk_track("b", bpm=124.0, key="9B", energy=7))
    assert diag.harmonic_score == 75.0

    semi = score_transition(base, _mk_track("b", bpm=124.0, key="3A", energy=7))
    assert semi.harmonic_score == 70.0

    clash = score_transition(base, _mk_track("b", bpm=124.0, key="2A", energy=7))
    assert clash.harmonic_score <= 35.0


def test_score_transition_bpm_rules_and_ratings() -> None:
    base = _mk_track("a", bpm=100.0, key="8A")

    s_smooth = score_transition(base, _mk_track("b", bpm=103.0, key="8A"))
    assert s_smooth.bpm_score == 100.0
    assert s_smooth.rating == "excellent"

    s_mod = score_transition(base, _mk_track("b", bpm=106.0, key="8A"))
    assert s_mod.bpm_score == 85.0

    s_stretch = score_transition(base, _mk_track("b", bpm=110.0, key="8A"))
    assert s_stretch.bpm_score == 65.0

    s_double = score_transition(
        _mk_track("d1", bpm=87.0, key="8A"),
        _mk_track("d2", bpm=174.0, key="8A"),
    )
    assert s_double.bpm_score == 80.0
    assert s_double.bpm_relation == "double_time"

    s_half = score_transition(
        _mk_track("h1", bpm=140.0, key="8A"),
        _mk_track("h2", bpm=70.0, key="8A"),
    )
    assert s_half.bpm_score == 80.0
    assert s_half.bpm_relation == "half_time"

    s_caution = score_transition(
        _mk_track("c1", bpm=124.0, key="8A"),
        _mk_track("c2", bpm=124.0, key="2A"),
    )
    assert s_caution.rating == "caution"
    assert 40.0 <= s_caution.overall_score < 60.0

    s_clash = score_transition(
        _mk_track("x1", bpm=120.0, key="8A"),
        _mk_track("x2", bpm=175.0, key="2A"),
    )
    assert s_clash.rating == "clash"
    assert s_clash.overall_score < 40.0


# ---------------------------------------------------------------------------
# Persistence, analysis, suggestion, and auto-ordering
# ---------------------------------------------------------------------------


def test_djset_save_and_load_json(tmp_path: Path) -> None:
    dj_set = DJSet(
        name="Club Warmup",
        description="Friday rooftop",
        energy_preset=EnergyCurvePreset.GRADUAL_BUILD,
        entries=[
            SetEntry(
                track_id="102",
                mix_in_ms=115.0,
                mix_out_ms=318500.0,
                overlap_sec=24.0,
                transition_type=TransitionType.EQ_SWAP,
                notes="Bring bass in on bar 16",
            ),
            SetEntry(
                track_id="101",
                mix_in_ms=42.0,
                mix_out_ms=278751.0,
                overlap_sec=16.0,
                transition_type=TransitionType.BLEND,
                notes="Loop vocal hook",
            ),
        ],
        extra={"venue": "Skydeck"},
    )
    out = tmp_path / "rooftop.djset.json"
    dj_set.save_json(out)
    assert out.is_file()

    loaded = DJSet.load_json(out)
    assert loaded.name == dj_set.name
    assert loaded.description == dj_set.description
    assert loaded.energy_preset == EnergyCurvePreset.GRADUAL_BUILD
    assert loaded.extra == {"venue": "Skydeck"}
    assert len(loaded.entries) == 2
    assert loaded.entries[0].transition_type == TransitionType.EQ_SWAP
    assert loaded.entries[0].overlap_sec == 24.0
    assert loaded.entries[0].notes == "Bring bass in on bar 16"


def test_analyze_set_metrics_and_warnings() -> None:
    lib = create_demo_library()
    dj_set = DJSet(
        name="Mixed Flow",
        energy_preset=EnergyCurvePreset.WARMUP_PEAK_COOLDOWN,
        entries=[
            SetEntry(track_id="101", mix_in_ms=42.0, mix_out_ms=278751.0),
            SetEntry(track_id="301", mix_in_ms=22.0, mix_out_ms=220712.0),
            SetEntry(track_id="missing_999"),
        ],
    )
    analysis = analyze_set(dj_set, lib)
    assert len(analysis.transitions) == 2
    assert len(analysis.energy_points) == 3
    assert len(analysis.target_energy_curve) == 3
    assert len(analysis.bpm_points) == 3
    assert len(analysis.key_points) == 3
    assert analysis.min_bpm == 124.0
    assert analysis.max_bpm == 174.0
    assert analysis.estimated_duration_ms > 0.0
    assert any("missing_999" in w for w in analysis.warnings)


def test_suggest_next_tracks() -> None:
    curr = _mk_track("cur", bpm=124.0, key="8A", energy=7)
    best = _mk_track("best", bpm=124.0, key="9A", energy=7)
    good = _mk_track("good", bpm=126.0, key="8B", energy=8)
    clash = _mk_track("clash", bpm=174.0, key="2A", energy=9)
    excluded = _mk_track("excl", bpm=124.0, key="8A", energy=7)

    results = suggest_next_tracks(
        curr,
        [clash, good, excluded, best, curr],
        exclude_ids={"excl"},
        target_energy=7,
        limit=3,
    )
    ids = [tr.track_id for tr, _, _ in results]
    assert "cur" not in ids
    assert "excl" not in ids
    assert ids[0] == "best"
    assert ids[-1] == "clash"


def test_auto_order_set_improves_flow_and_respects_constraints() -> None:
    # Deliberately scrambled tracks across two compatible harmonic chains
    tracks = [
        _mk_track("t1", bpm=174.0, key="2A", energy=9, duration_ms=240000.0),
        _mk_track("t2", bpm=122.0, key="8A", energy=5, duration_ms=240000.0),
        _mk_track("t3", bpm=175.0, key="3A", energy=9, duration_ms=240000.0),
        _mk_track("t4", bpm=124.0, key="9A", energy=7, duration_ms=240000.0),
        _mk_track("t5", bpm=126.0, key="10A", energy=8, duration_ms=240000.0),
        _mk_track("t6", bpm=172.0, key="1A", energy=8, duration_ms=240000.0),
    ]
    lib = Library(source_format=FormatId.REKORDBOX_XML)
    for t in tracks:
        lib.add_track(t)

    naive_set = DJSet(entries=[SetEntry(track_id=t.track_id) for t in tracks])
    naive_analysis = analyze_set(naive_set, lib)

    ordered_set = auto_order_set(
        tracks,
        preset=EnergyCurvePreset.GRADUAL_BUILD,
        start_track_id="t2",
    )
    assert ordered_set.entries[0].track_id == "t2"
    assert len(ordered_set.entries) == len(tracks)
    ordered_analysis = analyze_set(ordered_set, lib)
    assert ordered_analysis.average_score > naive_analysis.average_score

    # Duration targeting on demo library
    demo = create_demo_library()
    short_set = auto_order_set(
        list(demo.tracks.values()),
        preset=EnergyCurvePreset.WARMUP_PEAK_COOLDOWN,
        target_duration_min=20.0,
    )
    assert 2 <= len(short_set.entries) < len(demo.tracks)


# ---------------------------------------------------------------------------
# build_set_library + adapter round-trip + exports + CLI
# ---------------------------------------------------------------------------


def test_build_set_library_and_adapter_round_trip(tmp_path: Path) -> None:
    demo = create_demo_library()
    dj_set = auto_order_set(
        [demo.tracks["101"], demo.tracks["102"], demo.tracks["103"]],
        name="House Warmup",
        preset=EnergyCurvePreset.GRADUAL_BUILD,
    )
    dj_set.entries[0].notes = "Open with low-cut"

    set_lib = build_set_library(dj_set, demo, embed_mix_cues=True)
    assert len(set_lib.tracks) == 3
    playlists = list(set_lib.root_playlist.iter_playlists())
    assert len(playlists) == 1
    pl_path, pl_node = playlists[0]
    assert pl_path == "House Warmup"
    assert pl_node.track_ids == [e.track_id for e in dj_set.entries]

    # Verify Mix In cue embedded on track 102 (which didn't have an explicit Mix In memory cue)
    t102_cues = [c.name for c in set_lib.tracks["102"].cues]
    assert "Mix In" in t102_cues
    assert "Mix Out" in t102_cues

    # Round-trip through ConversionEngine -> Rekordbox XML & Traktor NML
    rb_out = tmp_path / "house_set_rb.xml"
    nml_out = tmp_path / "house_set.nml"
    report = ConversionEngine().convert_library(
        set_lib,
        [
            (FormatId.REKORDBOX_XML, str(rb_out)),
            (FormatId.TRAKTOR_NML, str(nml_out)),
        ],
        ConversionOptions(create_backup=False),
    )
    assert all(r.success for r in report.results)

    rb_read = get_adapter(FormatId.REKORDBOX_XML).read(str(rb_out))
    rb_pls = list(rb_read.root_playlist.iter_playlists())
    assert len(rb_pls) == 1
    assert rb_pls[0][0] == "House Warmup"
    assert len(rb_pls[0][1].track_ids) == 3

    nml_read = get_adapter(FormatId.TRAKTOR_NML).read(str(nml_out))
    nml_pls = list(nml_read.root_playlist.iter_playlists())
    assert len(nml_pls) == 1
    assert len(nml_pls[0][1].track_ids) == 3


def test_export_m3u8_and_set_sheets(tmp_path: Path) -> None:
    demo = create_demo_library()
    dj_set = auto_order_set(
        [demo.tracks["101"], demo.tracks["102"], demo.tracks["103"]],
        name="Terrace <Session> & Friends",
        preset=EnergyCurvePreset.STEADY_PEAK,
    )
    dj_set.entries[0].notes = "Watch <drop> & bass"

    m3u_path = export_m3u8(dj_set, demo, tmp_path / "terrace.m3u8")
    m3u_text = m3u_path.read_text(encoding="utf-8")
    assert m3u_text.startswith("#EXTM3U")
    assert "#PLAYLIST:Terrace <Session> & Friends" in m3u_text
    assert m3u_text.count("#EXTINF:") == 3

    md = export_set_sheet_markdown(dj_set, demo)
    assert "# Terrace <Session> & Friends" in md
    assert "| 1 |" in md
    assert "Midnight Groove" in md

    html_doc = export_set_sheet_html(dj_set, demo)
    assert "<!DOCTYPE html>" in html_doc
    assert "<svg" in html_doc
    assert "Terrace &lt;Session&gt; &amp; Friends" in html_doc
    assert "Watch &lt;drop&gt; &amp; bass" in html_doc


def test_cli_set_design_demo_and_source(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    set_json = tmp_path / "demo.djset.json"
    m3u_path = tmp_path / "set.m3u8"
    md_path = tmp_path / "sheet.md"
    html_path = tmp_path / "sheet.html"
    rb_path = tmp_path / "set_rb.xml"

    rc = cli_main(
        [
            "set",
            "design",
            "--demo",
            "--preset",
            "warmup_peak_cooldown",
            "--save-set",
            str(set_json),
            "--export-m3u8",
            str(m3u_path),
            "--export-sheet-md",
            str(md_path),
            "--export-sheet-html",
            str(html_path),
            "--to",
            f"rekordbox_xml={rb_path}",
            "--no-backup",
            "--json",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["set"]["energy_preset"] == "warmup_peak_cooldown"
    assert len(payload["set"]["entries"]) == 12
    assert len(payload["analysis"]["transitions"]) == 11
    assert set_json.is_file()
    assert m3u_path.is_file()
    assert md_path.is_file()
    assert html_path.is_file()
    assert rb_path.is_file()

    # Load from generated Rekordbox XML as --from / --source with --start-track
    first_id = payload["set"]["entries"][0]["track_id"]
    rc2 = cli_main(
        [
            "set",
            "design",
            "--from",
            "rekordbox_xml",
            "--source",
            str(rb_path),
            "--preset",
            "gradual_build",
            "--start-track",
            first_id,
            "--duration-min",
            "25",
            "--json",
        ]
    )
    assert rc2 == 0
    payload2 = json.loads(capsys.readouterr().out)
    assert payload2["set"]["energy_preset"] == "gradual_build"
    assert payload2["set"]["entries"][0]["track_id"] == first_id
    assert 1 <= len(payload2["set"]["entries"]) <= 12

    # Non-JSON human-readable output
    rc3 = cli_main(["set", "design", "--demo", "--preset", "chill_lounge"])
    assert rc3 == 0
    out_md = capsys.readouterr().out
    assert "Ordered Setlist" in out_md

    # Missing source returns 2
    assert cli_main(["set", "design"]) == 2
    assert cli_main(["set"]) == 2


def test_load_set_from_playlist_and_resolve() -> None:
    demo = create_demo_library()
    playlists = list_library_playlists(demo)
    assert len(playlists) >= 2
    first_path, first_count = playlists[0]
    assert first_count > 0

    resolved_path, node = resolve_playlist(demo, first_path.lower())
    assert resolved_path == first_path

    # Leaf name resolution also works
    _, leaf_node = resolve_playlist(demo, node.name)
    assert leaf_node.name == node.name

    with pytest.raises(ValueError, match="Playlist not found"):
        resolve_playlist(demo, "NonExistent/Playlist")

    loaded = load_set_from_playlist(demo, first_path)
    assert loaded.name == node.name
    assert [e.track_id for e in loaded.entries] == node.track_ids
    assert loaded.extra["source_playlist"] == first_path
    assert loaded.extra["anchor_track_ids"] == node.track_ids


def test_design_set_around_playlist_preserve_reorder_and_expand_bridges() -> None:
    lib = Library(source_format=FormatId.REKORDBOX_XML)
    # 2-track playlist with a rough key + BPM jump (8A @ 120 BPM -> 2A @ 136 BPM)
    a1 = _mk_track("a1", bpm=120.0, key="8A", energy=5, duration_ms=300000.0)
    a2 = _mk_track("a2", bpm=136.0, key="2A", energy=8, duration_ms=300000.0)
    # Strong bridge track in full library (9A @ 128 BPM) -> smoother harmonic & BPM step
    bridge = _mk_track("bridge", bpm=128.0, key="9A", energy=6, duration_ms=300000.0)
    # Extra library tracks for warm-up and cool-down duration expansion
    warmup = _mk_track("warmup", bpm=118.0, key="8A", energy=3, duration_ms=300000.0)
    cooldown = _mk_track("cooldown", bpm=132.0, key="1A", energy=4, duration_ms=300000.0)
    for tr in (a1, a2, bridge, warmup, cooldown):
        lib.add_track(tr)

    lib.root_playlist = PlaylistNode(
        name="ROOT",
        is_folder=True,
        children=[
            PlaylistNode(name="Club", is_folder=True, children=[
                PlaylistNode(name="Core Anchors", is_folder=False, track_ids=["a1", "a2"])
            ])
        ],
    )

    preserved = design_set_around_playlist(lib, "Club/Core Anchors", mode="preserve_order")
    assert [e.track_id for e in preserved.entries] == ["a1", "a2"]

    reordered = design_set_around_playlist(
        lib, "Club/Core Anchors", mode="reorder_only", preset=EnergyCurvePreset.GRADUAL_BUILD
    )
    assert set(e.track_id for e in reordered.entries) == {"a1", "a2"}
    assert reordered.extra["playlist_mode"] == "reorder_only"

    # Expand with bridging (no duration target): should insert a bridge between a1 and a2
    expanded_bridge = design_set_around_playlist(
        lib,
        "Club/Core Anchors",
        mode="expand",
        preset=EnergyCurvePreset.GRADUAL_BUILD,
        preserve_anchor_order=True,
        max_bridge_tracks=1,
    )
    ids_bridge = [e.track_id for e in expanded_bridge.entries]
    assert "a1" in ids_bridge and "a2" in ids_bridge
    assert len(ids_bridge) >= 3
    assert ids_bridge[0] == "a1" and ids_bridge[-1] == "a2"
    assert expanded_bridge.extra["anchor_track_ids"] == ["a1", "a2"]
    raw_flow = analyze_set(preserved, lib).average_score
    bridged_flow = analyze_set(expanded_bridge, lib).average_score
    assert bridged_flow > raw_flow

    # Expand further to ~22 min target duration -> adds extra library tracks while keeping anchors
    expanded_dur = design_set_around_playlist(
        lib,
        "Club/Core Anchors",
        mode="expand",
        preset=EnergyCurvePreset.WARMUP_PEAK_COOLDOWN,
        target_duration_min=22.0,
        preserve_anchor_order=True,
    )
    ids_dur = [e.track_id for e in expanded_dur.entries]
    assert set(["a1", "a2"]).issubset(ids_dur)
    assert len(ids_dur) >= 4
    assert len(expanded_dur.extra["added_track_ids"]) >= 2


def test_cli_set_design_around_playlist(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    demo = create_demo_library()
    pl_path, _ = list_library_playlists(demo)[0]
    _, pl_node = resolve_playlist(demo, pl_path)
    save_path = tmp_path / "around_pl.djset.json"

    rc = cli_main(
        [
            "set",
            "design",
            "--demo",
            "--around-playlist",
            pl_path,
            "--playlist-mode",
            "expand",
            "--duration-min",
            "40",
            "--save-set",
            str(save_path),
            "--json",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    returned_ids = [e["track_id"] for e in payload["set"]["entries"]]
    for anchor_tid in pl_node.track_ids:
        assert anchor_tid in returned_ids
    assert payload["set"]["extra"]["source_playlist"] == pl_path
    assert len(returned_ids) >= len(pl_node.track_ids)
    assert save_path.is_file()


def _seed_existing_dj_library(tmp_path: Path) -> Library:
    existing_track = _mk_track(
        "ex1",
        bpm=120.0,
        key="5A",
        energy=5,
        duration_ms=210000.0,
    )
    existing_track.title = "Original Resident Opener"
    existing_track.artist = "Resident DJ"
    existing_track.file_path = "C:/Music/Existing/resident_opener.mp3"
    lib = Library(source_format=FormatId.REKORDBOX_XML)
    lib.add_track(existing_track)
    lib.root_playlist = PlaylistNode(
        name="ROOT",
        is_folder=True,
        children=[
            PlaylistNode(name="Existing Crate", is_folder=False, track_ids=["ex1"])
        ],
    )
    return lib


def test_write_set_to_dj_apps_merges_new_playlist_across_ecosystems(tmp_path: Path) -> None:
    assert (
        resolve_unique_playlist_name(
            {"DJCU2 Sets/Friday Peak", "DJCU2 Sets/Friday Peak (2)"},
            "Friday Peak",
            "DJCU2 Sets",
        )
        == "Friday Peak (3)"
    )

    existing_seed = _seed_existing_dj_library(tmp_path)
    targets: list[tuple[FormatId, str]] = [
        (FormatId.REKORDBOX_XML, str(tmp_path / "rb" / "rekordbox.xml")),
        (FormatId.TRAKTOR_NML, str(tmp_path / "traktor" / "collection.nml")),
        (FormatId.VIRTUALDJ, str(tmp_path / "vdj" / "database.xml")),
        (FormatId.ENGINE_DJ, str(tmp_path / "engine" / "Engine Library")),
        (FormatId.SERATO, str(tmp_path / "serato" / "_Serato_")),
        (FormatId.DJAY_PRO, str(tmp_path / "djay" / "MediaLibrary.db")),
        (FormatId.ITUNES_XML, str(tmp_path / "itunes" / "iTunes Library.xml")),
    ]
    ConversionEngine().convert_library(
        existing_seed,
        targets,
        ConversionOptions(incremental_merge=False, create_backup=False),
    )

    demo = create_demo_library()
    dj_set = auto_order_set(
        [demo.tracks["101"], demo.tracks["102"], demo.tracks["103"]],
        name="Friday Peak",
        preset=EnergyCurvePreset.GRADUAL_BUILD,
    )
    backup_dir = tmp_path / "backups"

    # Dry-run should not alter existing Rekordbox XML
    rb_file = Path(targets[0][1])
    rb_before = rb_file.read_bytes()
    dry_report = write_set_to_dj_apps(
        dj_set,
        demo,
        targets[:2],
        playlist_name="Friday Peak",
        folder_path="DJCU2 Sets",
        backup_dir=str(backup_dir),
        dry_run=True,
    )
    assert all(r.success and r.dry_run for r in dry_report.results)
    assert rb_file.read_bytes() == rb_before

    # Real merge write across all 7 ecosystems
    rep1 = write_set_to_dj_apps(
        dj_set,
        demo,
        targets,
        playlist_name="Friday Peak",
        folder_path="DJCU2 Sets",
        incremental_merge=True,
        ensure_unique_playlist=True,
        create_backup=True,
        backup_dir=str(backup_dir),
    )
    assert len(rep1.results) == len(targets)
    assert all(r.success for r in rep1.results)
    assert all(r.backup_path for r in rep1.results)

    expected_titles = [demo.tracks[e.track_id].title for e in dj_set.entries]
    for fmt, target_path in targets:
        read_lib = get_adapter(fmt).read(target_path)
        pls = {p: node for p, node in read_lib.root_playlist.iter_playlists()}
        assert "Existing Crate" in pls, f"{fmt.value} dropped Existing Crate: {list(pls)}"
        assert "DJCU2 Sets/Friday Peak" in pls, f"{fmt.value} missing new set playlist: {list(pls)}"
        written_titles = [
            read_lib.tracks[tid].title for tid in pls["DJCU2 Sets/Friday Peak"].track_ids
        ]
        assert written_titles == expected_titles

    # Writing again with the same name creates "Friday Peak (2)" instead of overwriting
    rep2 = write_set_to_dj_apps(
        dj_set,
        demo,
        targets[:2],
        playlist_name="Friday Peak",
        folder_path="DJCU2 Sets",
        incremental_merge=True,
        ensure_unique_playlist=True,
        backup_dir=str(backup_dir),
    )
    assert all(r.success for r in rep2.results)
    assert any("Friday Peak (2)" in w for r in rep2.results for w in r.warnings)
    for fmt, target_path in targets[:2]:
        read_lib2 = get_adapter(fmt).read(target_path)
        pls2 = {p: node for p, node in read_lib2.root_playlist.iter_playlists()}
        assert "Existing Crate" in pls2
        assert "DJCU2 Sets/Friday Peak" in pls2
        assert "DJCU2 Sets/Friday Peak (2)" in pls2


def test_cli_set_write_to_existing_dj_apps(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    existing_seed = _seed_existing_dj_library(tmp_path)
    rb_path = tmp_path / "rb" / "rekordbox.xml"
    nml_path = tmp_path / "traktor" / "collection.nml"
    ConversionEngine().convert_library(
        existing_seed,
        [(FormatId.REKORDBOX_XML, str(rb_path)), (FormatId.TRAKTOR_NML, str(nml_path))],
        ConversionOptions(incremental_merge=False, create_backup=False),
    )

    demo = create_demo_library()
    dj_set = auto_order_set(
        [demo.tracks["101"], demo.tracks["102"], demo.tracks["103"]],
        name="Live Set",
        preset=EnergyCurvePreset.STEADY_PEAK,
    )
    set_file = tmp_path / "live.djset.json"
    dj_set.save_json(set_file)

    rc = cli_main(
        [
            "set",
            "write",
            str(set_file),
            "--demo",
            "--to",
            f"rekordbox_xml={rb_path}",
            "--to",
            f"traktor_nml={nml_path}",
            "--playlist-name",
            "Live Set",
            "--folder",
            "DJCU2 Sets",
            "--backup-dir",
            str(tmp_path / "backups"),
            "--json",
        ]
    )
    assert rc == 0
    report_payload = json.loads(capsys.readouterr().out)
    assert len(report_payload["results"]) == 2
    assert all(r["success"] for r in report_payload["results"])

    for fmt, p in ((FormatId.REKORDBOX_XML, rb_path), (FormatId.TRAKTOR_NML, nml_path)):
        lib_back = get_adapter(fmt).read(str(p))
        pls = {pl_p: node for pl_p, node in lib_back.root_playlist.iter_playlists()}
        assert "Existing Crate" in pls
        assert "DJCU2 Sets/Live Set" in pls
