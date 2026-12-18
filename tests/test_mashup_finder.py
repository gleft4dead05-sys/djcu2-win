"""Comprehensive unit and CLI tests for djcu2.core.mashup_finder."""

from __future__ import annotations

import csv
import io
import json
import math
from pathlib import Path
import time
import tracemalloc

import pytest

from djcu2.adapters import get_adapter
from djcu2.cli import main as cli_main
from djcu2.core.demo import create_demo_library
from djcu2.core.mashup_finder import (
    MashupCandidate,
    MashupHarmonyType,
    TrackRole,
    TransitionCandidate,
    TransitionTechnique,
    bar_duration_ms,
    detect_track_role,
    export_mashups_csv,
    export_mashups_markdown,
    export_transitions_csv,
    export_transitions_markdown,
    find_mashups,
    find_transitions,
    natural_pitch_semitones,
    score_mashup_pair,
    score_transition_pair,
    suggest_mashup_anchors,
    suggest_transition_blueprint,
    transpose_camelot,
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
    Track,
)
from djcu2.core.set_designer import TransitionType


def _mk_track(
    tid: str,
    *,
    title: str = "",
    artist: str = "DJ Test",
    bpm: float | None = 124.0,
    key: str = "8A",
    energy: int | None = 7,
    genre: str = "House",
    grouping: str = "",
    comment: str = "",
    duration_ms: float | None = 300_000.0,
    cues: list[CuePoint] | None = None,
    beatgrid: BeatGrid | None = None,
) -> Track:
    return Track(
        track_id=tid,
        file_path=rf"C:\Music\{tid}.mp3",
        title=title or f"Track {tid}",
        artist=artist,
        genre=genre,
        grouping=grouping,
        comment=comment,
        bpm=bpm,
        musical_key=key,
        duration_ms=duration_ms,
        energy=energy,
        cues=cues or [],
        beatgrid=beatgrid or BeatGrid(),
    )


def _mk_library(tracks: list[Track], playlists: list[PlaylistNode] | None = None) -> Library:
    lib = Library(source_format=FormatId.REKORDBOX_XML, source_path="memory.xml")
    for t in tracks:
        lib.add_track(t)
    if playlists:
        lib.root_playlist = PlaylistNode(name="ROOT", is_folder=True, children=playlists)
    return lib


# ---------------------------------------------------------------------------
# Helpers: Role detection, Circle of Fifths transpose, pitch & bar math
# ---------------------------------------------------------------------------


def test_detect_track_role() -> None:
    assert detect_track_role(_mk_track("1", title="Midnight Sky (Studio Acapella)")) == TrackRole.ACAPELLA
    assert detect_track_role(_mk_track("2", title="Hook", comment="DIY A Cappella 124")) == TrackRole.ACAPELLA
    assert detect_track_role(_mk_track("3", title="Song", grouping="Vocal")) == TrackRole.ACAPELLA
    assert detect_track_role(_mk_track("4", title="Vocal Stem 01")) == TrackRole.ACAPELLA

    assert detect_track_role(_mk_track("5", title="Groove (Instrumental)")) == TrackRole.INSTRUMENTAL
    assert detect_track_role(_mk_track("6", title="Warehouse (Club Dub)")) == TrackRole.INSTRUMENTAL
    assert detect_track_role(_mk_track("7", title="Trap Beat", grouping="Inst")) == TrackRole.INSTRUMENTAL
    assert detect_track_role(_mk_track("8", title="Karaoke Backing Track")) == TrackRole.INSTRUMENTAL

    assert detect_track_role(_mk_track("9", title="Midnight Groove (Extended Mix)")) == TrackRole.CLUB_MIX
    assert detect_track_role(_mk_track("10", title="Anthem (Club Remix)")) == TrackRole.CLUB_MIX
    assert detect_track_role(_mk_track("11", title="Jungle Relay (VIP)")) == TrackRole.CLUB_MIX

    # Genres like "Vocal House" or "Dubstep" should not falsely trigger acapella/instrumental
    assert detect_track_role(_mk_track("12", title="Sunlit Terrace", genre="Vocal House")) == TrackRole.STANDARD
    assert detect_track_role(_mk_track("13", title="Bass Cannon", genre="Dubstep")) == TrackRole.STANDARD


def test_transpose_camelot_circle_of_fifths() -> None:
    # Required exact Circle of Fifths checks
    assert transpose_camelot("8A", 1) == "3A"
    assert transpose_camelot("8A", -1) == "1A"
    assert transpose_camelot("8A", 2) == "10A"
    assert transpose_camelot("8A", -2) == "6A"
    assert transpose_camelot("12B", 1) == "7B"

    # Musical / Open Key normalization + identity + octave wrap
    assert transpose_camelot("Am", 0) == "8A"
    assert transpose_camelot("Am", 1) == "3A"
    assert transpose_camelot("C", 1) == "3B"
    assert transpose_camelot("8A", 12) == "8A"
    assert transpose_camelot("8A", -12) == "8A"

    # Full 12-semitone chromatic cycle visits all 12 numbers uniquely
    visited = {transpose_camelot("8A", st) for st in range(12)}
    assert visited == {f"{n}A" for n in range(1, 13)}

    # Invalid / empty keys return None
    assert transpose_camelot("", 1) is None
    assert transpose_camelot("not_a_key", 1) is None


def test_natural_pitch_semitones_and_bar_duration() -> None:
    assert natural_pitch_semitones(120.0, 120.0) == pytest.approx(0.0, abs=1e-9)
    assert natural_pitch_semitones(120.0, 240.0) == pytest.approx(12.0, abs=1e-9)
    assert natural_pitch_semitones(120.0, 60.0) == pytest.approx(-12.0, abs=1e-9)

    bpm_up_1st = 120.0 * (2.0 ** (1.0 / 12.0))
    assert natural_pitch_semitones(120.0, bpm_up_1st) == pytest.approx(1.0, abs=1e-6)

    with pytest.raises(ValueError):
        natural_pitch_semitones(0.0, 120.0)
    with pytest.raises(ValueError):
        natural_pitch_semitones(120.0, -10.0)

    assert bar_duration_ms(120.0, 16) == pytest.approx(32_000.0)
    assert bar_duration_ms(128.0, 16) == pytest.approx(30_000.0)
    assert bar_duration_ms(120.0, 0) == 0.0
    with pytest.raises(ValueError):
        bar_duration_ms(0.0, 16)


def test_suggest_mashup_anchors_and_transition_blueprint() -> None:
    inst = _mk_track(
        "inst",
        title="Groove (Instrumental)",
        bpm=124.0,
        key="8A",
        cues=[CuePoint(120.0, CueType.HOT_CUE, slot=0, name="Intro Beat")],
    )
    acap = _mk_track(
        "acap",
        title="Skyline (Acapella)",
        bpm=124.0,
        key="8A",
        cues=[
            CuePoint(50.0, CueType.HOT_CUE, slot=0, name="Start"),
            CuePoint(15_500.0, CueType.HOT_CUE, slot=1, name="Vocal Hook"),
        ],
    )
    start_a, start_b, bars, tip = suggest_mashup_anchors(inst, acap)
    assert start_a == pytest.approx(120.0)
    assert start_b == pytest.approx(15_500.0)
    assert bars in (8, 16, 32)
    assert "Vocal Hook" in tip and "Intro Beat" in tip

    # Fallback when cues are absent
    plain_a = _mk_track("pa", bpm=124.0, beatgrid=BeatGrid(markers=[BeatMarker(45.0, 124.0)]))
    plain_b = _mk_track("pb", bpm=124.0, duration_ms=90_000.0)
    sa, sb, pbars, ptip = suggest_mashup_anchors(plain_a, plain_b)
    assert sa == pytest.approx(45.0)
    assert sb == pytest.approx(0.0)
    assert pbars == 8
    assert ptip

    # Transition blueprint for every technique
    for tech in TransitionTechnique:
        mix_out, mix_in, overlap, rec_bars, t_type, mtip = suggest_transition_blueprint(inst, acap, tech)
        assert mix_out is not None
        assert mix_in is not None
        assert overlap > 0
        assert rec_bars in (4, 8, 16, 32)
        assert isinstance(t_type, TransitionType)
        assert len(mtip) > 10


# ---------------------------------------------------------------------------
# Mashup scoring & finder
# ---------------------------------------------------------------------------


def test_score_mashup_pair_harmony_types() -> None:
    base = _mk_track("a", bpm=124.0, key="8A")

    # Perfect Lock
    c_perf = score_mashup_pair(base, _mk_track("b1", bpm=124.0, key="8A"))
    assert c_perf.harmony_type == MashupHarmonyType.PERFECT_LOCK
    assert c_perf.harmonic_score == 100.0
    assert c_perf.key_shift_semitones == 0
    assert c_perf.overall_score == 100.0
    assert c_perf.rating == "excellent"

    # Relative Pair
    c_rel = score_mashup_pair(base, _mk_track("b2", bpm=124.0, key="8B"))
    assert c_rel.harmony_type == MashupHarmonyType.RELATIVE_PAIR
    assert c_rel.harmonic_score == 95.0
    assert c_rel.key_shift_semitones == 0

    # Adjacent Blend
    c_adj = score_mashup_pair(base, _mk_track("b3", bpm=124.0, key="9A"))
    assert c_adj.harmony_type == MashupHarmonyType.ADJACENT_BLEND
    assert c_adj.harmonic_score == 88.0

    # Key-Locked Transpose ±1 st (3A -1st -> 8A) at same BPM (no natural pitch lock)
    c_t1 = score_mashup_pair(base, _mk_track("b4", bpm=124.0, key="3A"))
    assert c_t1.harmony_type == MashupHarmonyType.TRANSPOSE_1ST
    assert c_t1.key_shift_semitones == -1
    assert c_t1.transposed_key_b == "8A"
    assert not c_t1.natural_pitch_match

    # Key-Locked Transpose ±2 st (6A +2st -> 8A)
    c_t2 = score_mashup_pair(base, _mk_track("b5", bpm=124.0, key="6A"))
    assert c_t2.harmony_type == MashupHarmonyType.TRANSPOSE_2ST
    assert c_t2.key_shift_semitones == 2
    assert c_t2.transposed_key_b == "8A"

    # Disabling transpose forces 3A and 6A to CLASH when BPMs are equal
    c_t1_off = score_mashup_pair(base, _mk_track("b4", bpm=124.0, key="3A"), max_transpose_semitones=0)
    assert c_t1_off.harmony_type == MashupHarmonyType.CLASH
    c_t2_off = score_mashup_pair(base, _mk_track("b5", bpm=124.0, key="6A"), max_transpose_semitones=1)
    assert c_t2_off.harmony_type == MashupHarmonyType.CLASH

    # True harmonic clash (8A vs 4A at same BPM -> diff=8, not reachable in ±2 st)
    c_clash = score_mashup_pair(base, _mk_track("b6", bpm=124.0, key="4A"))
    assert c_clash.harmony_type == MashupHarmonyType.CLASH
    assert c_clash.overall_score <= 55.0

    # JSON serialization
    payload = json.dumps(c_perf.to_dict())
    parsed = json.loads(payload)
    assert parsed["harmony_type"] == "perfect_lock"
    assert parsed["role_a"] == "standard"


def test_score_mashup_natural_vinyl_pitch_lock() -> None:
    # Deck A = 128 BPM in 4A, Deck B = 121 BPM in 9A.
    # Speeding Deck B from 121 -> 128 BPM (+5.79%) naturally raises pitch by +0.973 st (+1 st).
    # 9A + 1 st = (9 - 1 + 7) % 12 + 1 = 4A (EXACT MATCH!).
    deck_a = _mk_track("a", title="Iron Cathedral", bpm=128.0, key="4A")
    deck_b = _mk_track("b", title="Sunlit Terrace", bpm=121.0, key="9A")
    cand = score_mashup_pair(deck_a, deck_b)

    assert cand.harmony_type == MashupHarmonyType.NATURAL_PITCH_LOCK
    assert cand.natural_pitch_match is True
    assert cand.key_shift_semitones == 1
    assert cand.transposed_key_b == "4A"
    assert cand.harmonic_score >= 93.0
    assert "Natural Pitch Lock" in cand.badges
    assert cand.bpm_shift_pct == pytest.approx(5.79, abs=0.05)

    # Reverse direction: Deck A = 121 BPM in 9A, Deck B = 128 BPM in 4A (-5.47% -> -0.973 st -> 9A)
    cand_rev = score_mashup_pair(deck_b, deck_a)
    assert cand_rev.harmony_type == MashupHarmonyType.NATURAL_PITCH_LOCK
    assert cand_rev.natural_pitch_match is True
    assert cand_rev.key_shift_semitones == -1
    assert cand_rev.transposed_key_b == "9A"
    assert "Natural Pitch Lock" in cand_rev.badges

    # Relative Natural Pitch Lock: 121 BPM in 9B pitched up to 128 BPM -> 4B (relative to 4A!)
    deck_b_rel = _mk_track("b_rel", bpm=121.0, key="9B")
    cand_rel = score_mashup_pair(deck_a, deck_b_rel)
    assert cand_rel.harmony_type == MashupHarmonyType.NATURAL_PITCH_LOCK
    assert cand_rel.natural_pitch_match is True
    assert cand_rel.transposed_key_b == "4B"


def test_score_mashup_half_double_and_role_bonus() -> None:
    # Half-Time: Deck A = 87 BPM, Deck B = 174 BPM -> 0.5x Half-Time (effective 87 BPM)
    hiphop = _mk_track("hh", title="Boom Bap (Instrumental)", bpm=87.0, key="7A")
    dnb = _mk_track("dnb", title="Roller (Acapella)", bpm=174.0, key="7A")

    cand_half = score_mashup_pair(hiphop, dnb, allow_half_double=True)
    assert cand_half.bpm_ratio_label == "0.5x Half-Time"
    assert cand_half.effective_bpm_b == pytest.approx(87.0)
    assert cand_half.bpm_shift_pct == pytest.approx(0.0)
    assert cand_half.role_bonus == 10.0
    assert "Half-Time" in cand_half.badges
    assert "Vocal + Instrumental" in cand_half.badges

    # Double-Time: Deck A = 174 BPM, Deck B = 87 BPM -> 2x Double-Time (effective 174 BPM)
    cand_double = score_mashup_pair(dnb, hiphop, allow_half_double=True)
    assert cand_double.bpm_ratio_label == "2x Double-Time"
    assert cand_double.effective_bpm_b == pytest.approx(174.0)
    assert "Double-Time" in cand_double.badges

    # Disabling half/double drops score dramatically
    cand_no_hd = score_mashup_pair(hiphop, dnb, allow_half_double=False)
    assert cand_no_hd.bpm_ratio_label == "1x"
    assert cand_no_hd.overall_score < cand_half.overall_score - 30.0


def test_find_mashups_demo_seed_playlist_roles_and_dedup() -> None:
    demo = create_demo_library()
    results = find_mashups(demo, min_score=65.0)
    assert len(results) >= 4
    # Must be sorted descending by overall_score
    scores = [c.overall_score for c in results]
    assert scores == sorted(scores, reverse=True)
    # No duplicate unordered pairs
    unordered = {frozenset((c.track_a_id, c.track_b_id)) for c in results}
    assert len(unordered) == len(results)
    # Demo naturally includes the 102 (121/9A) + 202 (128/4A) Natural Pitch Lock!
    assert any(c.harmony_type == MashupHarmonyType.NATURAL_PITCH_LOCK for c in results)

    # Seed mode: seed is always Deck A
    seeded = find_mashups(demo, seed_track_id="101", min_score=65.0)
    assert seeded
    assert all(c.track_a_id == "101" for c in seeded)
    assert all(c.track_b_id != "101" for c in seeded)

    # Playlist scoping
    house_only = find_mashups(demo, playlist_path="Club Sets/House", min_score=65.0)
    assert house_only
    for c in house_only:
        assert c.track_a_id in {"101", "102", "103"}
        assert c.track_b_id in {"101", "102", "103"}

    # Role filter + Deck A/B orientation (Instrumental on Deck A, Acapella on Deck B)
    lib_roles = _mk_library(
        [
            _mk_track("v1", title="Anthem (Acapella)", bpm=124.0, key="8A"),
            _mk_track("i1", title="Deep Bed (Instrumental)", bpm=124.0, key="8A"),
            _mk_track("c1", title="Club Tool (Extended Mix)", bpm=125.0, key="8A"),
            _mk_track("s1", title="Normal Song", bpm=124.0, key="8A"),
        ]
    )
    vi = find_mashups(lib_roles, role_filter="vocal_inst", min_score=60.0)
    assert len(vi) == 2  # (i1, v1) and (c1, v1)
    for c in vi:
        assert c.role_a in (TrackRole.INSTRUMENTAL, TrackRole.CLUB_MIX)
        assert c.role_b == TrackRole.ACAPELLA
    # Instrumental + Acapella ranks above Club Mix + Acapella
    assert vi[0].track_a_id == "i1"
    assert vi[0].track_b_id == "v1"

    acap_only = find_mashups(lib_roles, role_filter="acapella", min_score=60.0)
    assert len(acap_only) == 3  # i1+v1, c1+v1, s1+v1

    inst_only = find_mashups(lib_roles, role_filter="instrumental", min_score=60.0)
    assert all(TrackRole.INSTRUMENTAL in (c.role_a, c.role_b) for c in inst_only)

    # Error handling
    with pytest.raises(ValueError):
        find_mashups(demo, seed_track_id="missing_id")
    with pytest.raises(ValueError):
        find_mashups(demo, role_filter="invalid_role")
    with pytest.raises(ValueError):
        find_mashups(demo, playlist_path="NoSuchPlaylist")


def test_find_mashups_large_library_prefiltering_speed() -> None:
    keys = [f"{n}{l}" for n in range(1, 13) for l in ("A", "B")]
    tracks = [
        _mk_track(
            f"t{i:04d}",
            title=f"Track {i}",
            bpm=90.0 + (i % 90),
            key=keys[i % len(keys)],
        )
        for i in range(500)
    ]
    lib = _mk_library(tracks)
    t0 = time.perf_counter()
    res = find_mashups(lib, min_score=75.0, max_bpm_pct=5.0, limit=50)
    elapsed = time.perf_counter() - t0
    assert len(res) == 50
    assert elapsed < 3.0


# ---------------------------------------------------------------------------
# Transition scoring & finder
# ---------------------------------------------------------------------------


def test_score_transition_pair_all_mik_techniques() -> None:
    a = _mk_track("a", bpm=124.0, key="8A", energy=6)

    cases = [
        (_mk_track("b1", bpm=124.0, key="8A", energy=7), TransitionTechnique.PERFECT_MATCH),
        (_mk_track("b2", bpm=125.0, key="9A", energy=7), TransitionTechnique.SMOOTH_FLOW),
        (_mk_track("b3", bpm=123.0, key="7A", energy=5), TransitionTechnique.SMOOTH_FLOW),
        (_mk_track("b4", bpm=124.0, key="8B", energy=7), TransitionTechnique.MOOD_SWITCH),
        (_mk_track("b5", bpm=126.0, key="10A", energy=8), TransitionTechnique.ENERGY_BOOST_2),
        (_mk_track("b6", bpm=124.0, key="3A", energy=9), TransitionTechnique.ENERGY_BOOST_7),
        (_mk_track("b7", bpm=124.0, key="9B", energy=7), TransitionTechnique.DIAGONAL_PIVOT),
        (_mk_track("b8", bpm=62.0, key="8A", energy=5), TransitionTechnique.HALF_DOUBLE_BRIDGE),
        (_mk_track("b9", bpm=124.0, key="4A", energy=7), TransitionTechnique.CREATIVE_CUT),
    ]
    for target, expected_tech in cases:
        cand = score_transition_pair(a, target)
        assert isinstance(cand, TransitionCandidate)
        assert cand.technique == expected_tech, f"Expected {expected_tech} for {target.track_id}, got {cand.technique}"
        assert cand.energy_a == 6
        assert cand.energy_delta == (target.energy or 0) - 6
        assert cand.overlap_sec > 0
        assert cand.camelot_move
        # JSON serializable
        data = json.loads(json.dumps(cand.to_dict()))
        assert data["technique"] == expected_tech.value


def test_find_transitions_directed_filters_and_energy() -> None:
    tracks = [
        _mk_track("t1", title="Opener", bpm=124.0, key="8A", energy=5),
        _mk_track("t2", title="Groove", bpm=125.0, key="9A", energy=7),
        _mk_track("t3", title="Booster", bpm=126.0, key="10A", energy=9),
        _mk_track("t4", title="Mood", bpm=124.0, key="8B", energy=4),
        _mk_track("t5", title="HalfTime", bpm=62.0, key="8A", energy=6),
    ]
    pl = PlaylistNode(name="Main", is_folder=False, track_ids=["t1", "t2", "t3", "t4"])
    lib = _mk_library(tracks, [pl])

    # Directed check: t1 (8A) -> t3 (10A) is ENERGY_BOOST_2 (+2), whereas t3 -> t1 is clash!
    boost_only = find_transitions(lib, technique_filter=TransitionTechnique.ENERGY_BOOST_2, min_score=70.0)
    assert any(c.from_track_id == "t1" and c.to_track_id == "t3" for c in boost_only)
    assert not any(c.from_track_id == "t3" and c.to_track_id == "t1" for c in boost_only)

    # Energy direction filters
    builds = find_transitions(lib, seed_track_id="t1", energy_direction="build", min_score=70.0)
    assert builds and all(c.energy_delta >= 0 for c in builds)

    cooldowns = find_transitions(lib, seed_track_id="t1", energy_direction="cooldown", min_score=70.0)
    assert cooldowns and all(c.energy_delta <= 0 for c in cooldowns)
    assert any(c.to_track_id == "t4" for c in cooldowns)

    peaks = find_transitions(lib, seed_track_id="t1", energy_direction="peak", min_score=70.0)
    assert peaks and all(c.energy_b >= 7 for c in peaks)

    # Half/double toggle
    with_hd = find_transitions(lib, seed_track_id="t1", allow_half_double=True, min_score=70.0)
    assert any(c.technique == TransitionTechnique.HALF_DOUBLE_BRIDGE for c in with_hd)
    without_hd = find_transitions(lib, seed_track_id="t1", allow_half_double=False, min_score=70.0)
    assert not any(c.technique == TransitionTechnique.HALF_DOUBLE_BRIDGE for c in without_hd)

    # Playlist scoping excludes t5
    pl_res = find_transitions(lib, playlist_path="Main", min_score=70.0)
    assert all(c.from_track_id != "t5" and c.to_track_id != "t5" for c in pl_res)

    # Invalid filters raise ValueError
    with pytest.raises(ValueError):
        find_transitions(lib, energy_direction="sideways")
    with pytest.raises(ValueError):
        find_transitions(lib, seed_track_id="nope")


# ---------------------------------------------------------------------------
# Markdown & CSV exports
# ---------------------------------------------------------------------------


def test_exports_markdown_and_csv() -> None:
    demo = create_demo_library()
    mashups = find_mashups(demo, min_score=65.0, limit=5)
    transitions = find_transitions(demo, min_score=70.0, limit=5)

    m_md = export_mashups_markdown(mashups, title="Custom Mashups")
    assert "# Custom Mashups" in m_md
    assert "| # | Score | Harmony |" in m_md
    assert "No mashup candidates" in export_mashups_markdown([])

    m_csv = export_mashups_csv(mashups)
    m_rows = list(csv.DictReader(io.StringIO(m_csv)))
    assert len(m_rows) == len(mashups)
    assert m_rows[0]["track_a_id"] == mashups[0].track_a_id
    assert m_rows[0]["harmony_type"] == mashups[0].harmony_type.value

    t_md = export_transitions_markdown(transitions, title="Custom Transitions")
    assert "# Custom Transitions" in t_md
    assert "| # | Score | Technique |" in t_md
    assert "No transition candidates" in export_transitions_markdown([])

    t_csv = export_transitions_csv(transitions)
    t_rows = list(csv.DictReader(io.StringIO(t_csv)))
    assert len(t_rows) == len(transitions)
    assert t_rows[0]["from_track_id"] == transitions[0].from_track_id
    assert t_rows[0]["technique"] == transitions[0].technique.value


# ---------------------------------------------------------------------------
# CLI subcommands: `djcu2 mashup` and `djcu2 transitions`
# ---------------------------------------------------------------------------


def test_cli_mashup_demo_json_and_exports(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    md_out = tmp_path / "reports" / "mashups.md"
    csv_out = tmp_path / "reports" / "mashups.csv"

    rc = cli_main(
        [
            "mashup",
            "--demo",
            "--min-score",
            "65",
            "--max-bpm-pct",
            "8",
            "--max-transpose",
            "2",
            "--limit",
            "10",
            "--export-md",
            str(md_out),
            "--export-csv",
            str(csv_out),
            "--json",
        ]
    )
    assert rc == 0
    captured = capsys.readouterr()
    data = json.loads(captured.out)
    assert data["mode"] == "mashup"
    assert data["count"] == len(data["candidates"])
    assert data["count"] >= 4
    assert md_out.is_file() and "# Mashup Finder Report" in md_out.read_text(encoding="utf-8")
    assert csv_out.is_file() and "harmony_type" in csv_out.read_text(encoding="utf-8")

    # Seed + max-transpose 0 + no-half-double
    rc2 = cli_main(
        ["mashup", "--demo", "--seed", "101", "--max-transpose", "0", "--no-half-double", "--json"]
    )
    assert rc2 == 0
    data2 = json.loads(capsys.readouterr().out)
    assert all(c["track_a_id"] == "101" for c in data2["candidates"])
    assert all(c["harmony_type"] not in ("transpose_1st", "transpose_2st") for c in data2["candidates"])

    # Missing source returns exit code 2
    assert cli_main(["mashup"]) == 2
    # Bad seed returns exit code 2
    assert cli_main(["mashup", "--demo", "--seed", "nonexistent"]) == 2


def test_cli_transitions_demo_and_rekordbox_source(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    md_out = tmp_path / "transitions.md"
    csv_out = tmp_path / "transitions.csv"

    rc = cli_main(
        [
            "transitions",
            "--demo",
            "--energy",
            "build",
            "--min-score",
            "70",
            "--export-md",
            str(md_out),
            "--export-csv",
            str(csv_out),
            "--json",
        ]
    )
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data["mode"] == "transitions"
    assert data["count"] >= 1
    assert all(c["energy_delta"] >= 0 for c in data["candidates"])
    assert md_out.is_file()
    assert csv_out.is_file()

    # Write demo library to a temp Rekordbox XML and query with --from / --source
    xml_path = tmp_path / "demo_rb.xml"
    get_adapter(FormatId.REKORDBOX_XML).write(
        create_demo_library(),
        str(xml_path),
        ConversionOptions(create_backup=False),
    )
    rc_src = cli_main(
        [
            "transitions",
            "--from",
            "rekordbox_xml",
            "--source",
            str(xml_path),
            "--playlist",
            "Club Sets/House",
            "--technique",
            "smooth_flow",
            "--json",
        ]
    )
    assert rc_src == 0
    src_data = json.loads(capsys.readouterr().out)
    assert src_data["count"] >= 1
    assert all(c["technique"] == "smooth_flow" for c in src_data["candidates"])

    # Markdown stdout path (non-JSON)
    rc_md = cli_main(["transitions", "--demo", "--limit", "3"])
    assert rc_md == 0
    assert "# Transition Finder Report" in capsys.readouterr().out

    # Missing source / bad seed
    assert cli_main(["transitions"]) == 2
    assert cli_main(["transitions", "--demo", "--seed", "does_not_exist"]) == 2


def test_large_5000_track_library_bounded_memory_and_speed() -> None:
    keys = [f"{n}{l}" for n in range(1, 13) for l in ("A", "B")]
    tracks = [
        _mk_track(
            f"big_{i:04d}",
            title=f"Cluster Track {i}",
            bpm=120.0 + float(i % 13),  # dense cluster around 120-132 BPM
            key=keys[i % len(keys)],
            energy=4 + (i % 6),
        )
        for i in range(5000)
    ]
    lib = _mk_library(tracks)

    # All-pairs find_mashups: wall-clock speed + bounded tracemalloc peak
    t0 = time.perf_counter()
    mashups = find_mashups(lib, min_score=65.0, max_bpm_pct=8.0, limit=80)
    elapsed_m = time.perf_counter() - t0
    assert len(mashups) == 80
    assert mashups[0].overall_score >= 90.0
    assert elapsed_m < 3.0

    tracemalloc.start()
    try:
        m_traced = find_mashups(lib, min_score=65.0, max_bpm_pct=8.0, limit=80)
        _, peak_m = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert len(m_traced) == 80
    assert peak_m < 25 * 1024 * 1024

    # All-pairs find_transitions: wall-clock speed + bounded tracemalloc peak
    t0 = time.perf_counter()
    transitions = find_transitions(lib, min_score=70.0, max_bpm_pct=8.0, limit=80)
    elapsed_t = time.perf_counter() - t0
    assert len(transitions) == 80
    assert transitions[0].overall_score >= 90.0
    assert elapsed_t < 3.0

    tracemalloc.start()
    try:
        t_traced = find_transitions(lib, min_score=70.0, max_bpm_pct=8.0, limit=80)
        _, peak_t = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert len(t_traced) == 80
    assert peak_t < 25 * 1024 * 1024

    # Seeded scans on 5,000 tracks
    t0 = time.perf_counter()
    m_seed = find_mashups(lib, seed_track_id="big_0000", limit=60)
    t_seed = find_transitions(lib, seed_track_id="big_0000", limit=60)
    elapsed_seed = time.perf_counter() - t0
    assert len(m_seed) == 60
    assert len(t_seed) == 60
    assert elapsed_seed < 0.5

    tracemalloc.start()
    try:
        find_mashups(lib, seed_track_id="big_0000", limit=60)
        find_transitions(lib, seed_track_id="big_0000", limit=60)
        _, peak_seed = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak_seed < 10 * 1024 * 1024
