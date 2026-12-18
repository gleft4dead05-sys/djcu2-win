"""Mixed In Key-style Mashup & Transition Finder engine for DJCU2-Win."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
import csv
from dataclasses import dataclass, field
from enum import Enum
import heapq
import io
import math
import re
from typing import Any, Optional

from djcu2.core.model import CuePoint, CueType, Library, Track
from djcu2.core.set_designer import (
    TransitionType,
    _score_bpm as _transition_score_bpm,
    default_mix_points,
    estimate_track_energy,
    parse_camelot,
    resolve_playlist,
    score_transition,
)


class TrackRole(str, Enum):
    """Detected DJ mixing role of a track."""

    ACAPELLA = "acapella"
    INSTRUMENTAL = "instrumental"
    CLUB_MIX = "club_mix"
    STANDARD = "standard"


class MashupHarmonyType(str, Enum):
    """Harmonic compatibility category for layering two tracks in a mashup."""

    PERFECT_LOCK = "perfect_lock"
    RELATIVE_PAIR = "relative_pair"
    ADJACENT_BLEND = "adjacent_blend"
    NATURAL_PITCH_LOCK = "natural_pitch_lock"
    TRANSPOSE_1ST = "transpose_1st"
    TRANSPOSE_2ST = "transpose_2st"
    CLASH = "clash"


class TransitionTechnique(str, Enum):
    """Mixed In Key-style harmonic/tempo transition technique."""

    PERFECT_MATCH = "perfect_match"
    SMOOTH_FLOW = "smooth_flow"
    MOOD_SWITCH = "mood_switch"
    ENERGY_BOOST_2 = "energy_boost_2"
    ENERGY_BOOST_7 = "energy_boost_7"
    DIAGONAL_PIVOT = "diagonal_pivot"
    HALF_DOUBLE_BRIDGE = "half_double_bridge"
    CREATIVE_CUT = "creative_cut"


_ACAPELLA_RE = re.compile(
    r"(?:\bac+ap+el+a\b|\ba\s+capp?ella\b|\bpella\b|\bvocal\s+(?:stem|only|track|tool|mix|version|cut|edit)\b"
    r"|\bvocals?\s+only\b|\bvox\s+(?:stem|only|tool)\b|\blead\s+vocal\b"
    r"|[\(\[\{]\s*(?:vocals?|vox)\s*[\)\]\}])",
    re.IGNORECASE,
)
_INSTRUMENTAL_RE = re.compile(
    r"(?:\binstrumental\b|\binst(?:r)?\.?\b|\bkaraoke\b|\bbacking\s+track\b"
    r"|\bno\s+vocals?\b|\bbeats?\s+only\b|\briddim\b|\bdrum\s+tool\b|\bpercussion\s+tool\b"
    r"|\bdj\s+tool\b|\bclub\s+dub\b|\bdub\s+(?:mix|version|edit|cut)\b"
    r"|[\(\[\{]\s*(?:dub|beat|inst(?:r)?)\s*[\)\]\}])",
    re.IGNORECASE,
)
_BEAT_OR_DUB_META_RE = re.compile(r"(?:\bbeat\b|\bdub\b)", re.IGNORECASE)
_CLUB_MIX_RE = re.compile(
    r"(?:\bextended\b|\bclub\s+(?:mix|edit|version)\b|\boriginal\s+mix\b|\bremix\b"
    r"|\bvip\b|\bbootleg\b|\brework\b|\brefix\b|\bmashup\b|\bedit\b|\b12[\"\u2033]?\s*(?:inch)?\b"
    r"|\bintro\s+edit\b|\bdj\s+intro\b|\btransition\b)",
    re.IGNORECASE,
)

_ROLE_DECK_A_PRIORITY: dict[TrackRole, int] = {
    TrackRole.INSTRUMENTAL: 0,
    TrackRole.CLUB_MIX: 1,
    TrackRole.STANDARD: 2,
    TrackRole.ACAPELLA: 3,
}

_TECHNIQUE_LABELS: dict[TransitionTechnique, str] = {
    TransitionTechnique.PERFECT_MATCH: "Perfect Match",
    TransitionTechnique.SMOOTH_FLOW: "Smooth Flow (±1)",
    TransitionTechnique.MOOD_SWITCH: "Mood Switch (A↔B)",
    TransitionTechnique.ENERGY_BOOST_2: "Energy Boost (+2)",
    TransitionTechnique.ENERGY_BOOST_7: "Semitone Lift (+7)",
    TransitionTechnique.DIAGONAL_PIVOT: "Diagonal Pivot",
    TransitionTechnique.HALF_DOUBLE_BRIDGE: "Half/Double-Time Bridge",
    TransitionTechnique.CREATIVE_CUT: "Creative Cut / FX",
}

_VALID_ROLE_FILTERS = {"all", "vocal_inst", "acapella", "instrumental"}
_VALID_ENERGY_DIRECTIONS = {"any", "build", "cooldown", "peak"}
_NATURAL_PITCH_TOLERANCE_ST = 0.35


def _effective_bpm(track: Track) -> Optional[float]:
    if track.bpm is not None and track.bpm > 0:
        return float(track.bpm)
    if track.beatgrid and track.beatgrid.primary_bpm and track.beatgrid.primary_bpm > 0:
        return float(track.beatgrid.primary_bpm)
    return None


def _rating_for_score(overall: float) -> str:
    if overall >= 80.0:
        return "excellent"
    if overall >= 60.0:
        return "good"
    if overall >= 40.0:
        return "caution"
    return "clash"


def _format_ms(ms: Optional[float]) -> str:
    if ms is None:
        return "-"
    total_sec = max(0, int(round(ms / 1000.0)))
    hours, rem = divmod(total_sec, 3600)
    minutes, seconds = divmod(rem, 60)
    if hours > 0:
        return f"{hours}:{minutes:02d}:{seconds:02d}"
    return f"{minutes:02d}:{seconds:02d}"


def _escape_md(text: str) -> str:
    return (text or "").replace("|", "\\|").replace("\r", " ").replace("\n", " ").strip()


def detect_track_role(track: Track) -> TrackRole:
    """Classify a track as acapella, instrumental, club_mix, or standard from metadata."""
    title = track.title or ""
    grouping = track.grouping or ""
    comment = track.comment or ""
    genre = track.genre or ""

    meta_text = f"{title} {grouping} {comment} {genre}"
    non_genre_text = f"{title} {grouping} {comment}"

    # 1) Acapella / vocal stem check
    if _ACAPELLA_RE.search(meta_text):
        return TrackRole.ACAPELLA
    if grouping.strip().lower() in {"vocal", "vocals", "vox"}:
        return TrackRole.ACAPELLA
    if genre.strip().lower() in {"acapella", "a cappella", "vocals", "vocal"}:
        return TrackRole.ACAPELLA

    # 2) Instrumental / dub / beat check
    if _INSTRUMENTAL_RE.search(meta_text):
        return TrackRole.INSTRUMENTAL
    if _BEAT_OR_DUB_META_RE.search(non_genre_text) and "dubstep" not in non_genre_text.lower():
        return TrackRole.INSTRUMENTAL
    if genre.strip().lower() in {"instrumental", "instrumentals", "beat", "beats", "dub"}:
        return TrackRole.INSTRUMENTAL

    # 3) Club / extended / remix check
    if _CLUB_MIX_RE.search(non_genre_text):
        return TrackRole.CLUB_MIX

    return TrackRole.STANDARD


def transpose_camelot(key: str, semitones: int) -> Optional[str]:
    """Transpose a musical/Camelot key by ``semitones`` along the exact Circle of Fifths.

    Moving up ``+1`` semitone corresponds to ``+7`` steps on the Camelot wheel
    (preserving inner/outer letter ``A``/``B``).
    """
    parsed = parse_camelot(key)
    if parsed is None:
        return None
    num, letter = parsed
    new_num = (num - 1 + 7 * int(semitones)) % 12 + 1
    return f"{new_num}{letter}"


def natural_pitch_semitones(bpm_from: float, bpm_to: float) -> float:
    """Return the natural pitch shift in semitones when changing tempo without Key Lock."""
    if bpm_from <= 0 or bpm_to <= 0:
        raise ValueError(f"BPM values must be positive, got bpm_from={bpm_from!r}, bpm_to={bpm_to!r}.")
    return 12.0 * math.log2(float(bpm_to) / float(bpm_from))


def bar_duration_ms(bpm: float, bars: int = 16) -> float:
    """Return the duration in milliseconds of ``bars`` 4/4 bars at ``bpm``."""
    if bpm <= 0:
        raise ValueError(f"BPM must be positive, got {bpm!r}.")
    if bars <= 0:
        return 0.0
    return (240_000.0 * float(bars)) / float(bpm)


def _find_keyword_cue(track: Track, keywords: tuple[str, ...]) -> Optional[CuePoint]:
    cues = sorted(track.cues, key=lambda c: c.position_ms)
    for cue in cues:
        name_l = cue.name.lower()
        if any(kw in name_l for kw in keywords):
            return cue
    return None


def _clamp_anchor_ms(track: Track, pos_ms: Optional[float]) -> float:
    if pos_ms is None or pos_ms < 0:
        return 0.0
    val = float(pos_ms)
    if track.duration_ms is not None and track.duration_ms > 0 and val >= track.duration_ms:
        return round(max(0.0, float(track.duration_ms) - 1000.0), 1)
    return round(val, 1)


def suggest_mashup_anchors(track_a: Track, track_b: Track) -> tuple[float, float, int, str]:
    """Suggest aligned start anchors (ms), phrase bar length, and EQ/layering tip for a mashup."""
    role_a = detect_track_role(track_a)
    role_b = detect_track_role(track_b)

    vocal_keywords = ("vocal", "hook", "chorus", "verse", "coro", "vox", "acapella", "lead")
    bed_keywords = ("intro", "kick", "groove", "downbeat", "start", "mix in", "bass drop", "drop")

    def _pick_anchor(track: Track, role: TrackRole, is_top_layer: bool) -> tuple[float, str]:
        if role == TrackRole.ACAPELLA or is_top_layer:
            vocal_cue = _find_keyword_cue(track, vocal_keywords)
            if vocal_cue is not None:
                return _clamp_anchor_ms(track, vocal_cue.position_ms), vocal_cue.name
        bed_cue = _find_keyword_cue(track, bed_keywords)
        if bed_cue is not None:
            return _clamp_anchor_ms(track, bed_cue.position_ms), bed_cue.name
        mix_in, _ = default_mix_points(track)
        if mix_in is not None:
            return _clamp_anchor_ms(track, mix_in), ""
        if track.beatgrid and track.beatgrid.first_beat_ms is not None:
            return _clamp_anchor_ms(track, track.beatgrid.first_beat_ms), ""
        return 0.0, ""

    a_is_top = role_a == TrackRole.ACAPELLA and role_b != TrackRole.ACAPELLA
    b_is_top = role_b == TrackRole.ACAPELLA or (not a_is_top and role_a in (TrackRole.INSTRUMENTAL, TrackRole.CLUB_MIX))

    start_a_ms, cue_a_name = _pick_anchor(track_a, role_a, is_top_layer=a_is_top)
    start_b_ms, cue_b_name = _pick_anchor(track_b, role_b, is_top_layer=b_is_top)

    bpm_a = _effective_bpm(track_a) or _effective_bpm(track_b) or 124.0
    durations = [d for d in (track_a.duration_ms, track_b.duration_ms) if d is not None and d > 0]
    min_dur_ms = min(durations) if durations else 240_000.0

    if min_dur_ms < 120_000.0 or bpm_a < 95.0:
        phrase_bars = 8
    elif (
        bpm_a >= 150.0
        or (min_dur_ms >= 240_000.0 and TrackRole.CLUB_MIX in (role_a, role_b) and TrackRole.ACAPELLA not in (role_a, role_b))
    ):
        phrase_bars = 32
    else:
        phrase_bars = 16

    anchor_parts: list[str] = []
    if cue_a_name:
        anchor_parts.append(f"Deck A '{cue_a_name}'")
    if cue_b_name:
        anchor_parts.append(f"Deck B '{cue_b_name}'")
    anchor_prefix = f"Align {' + '.join(anchor_parts)} on beat 1. " if anchor_parts else ""

    roles_pair = {role_a, role_b}
    if TrackRole.ACAPELLA in roles_pair and (TrackRole.INSTRUMENTAL in roles_pair or TrackRole.CLUB_MIX in roles_pair):
        eq_tip = (
            f"Layer vocal over beat for {phrase_bars} bars; high-pass acapella around 180 Hz "
            "and gently dip 1–3 kHz on the bed so lyrics sit cleanly in front."
        )
    elif TrackRole.ACAPELLA in roles_pair:
        eq_tip = (
            f"Drop acapella on a {phrase_bars}-bar phrase downbeat; roll off sub-bass on the vocal "
            "and use vocal/instrumental stems or mid-cut on the backing track."
        )
    elif TrackRole.INSTRUMENTAL in roles_pair:
        eq_tip = (
            f"Run the instrumental bed underneath for {phrase_bars} bars; cut low-end on the vocal track "
            "and blend mids smoothly across the phrase."
        )
    else:
        eq_tip = (
            f"Lock {phrase_bars}-bar phrases; cut low EQ completely on Deck B and isolate vocals/highs "
            "(or engage Stems Vocal mode) to prevent bass clash."
        )

    return start_a_ms, start_b_ms, phrase_bars, f"{anchor_prefix}{eq_tip}"


def suggest_transition_blueprint(
    track_a: Track,
    track_b: Track,
    technique: TransitionTechnique,
) -> tuple[Optional[float], Optional[float], float, int, TransitionType, str]:
    """Return a concrete mix blueprint ``(mix_out_a_ms, mix_in_b_ms, overlap_sec, recommended_bars, transition_type, mix_tip)``."""
    _, mix_out_a_ms = default_mix_points(track_a)
    mix_in_b_ms, _ = default_mix_points(track_b)

    bpm_ref = _effective_bpm(track_a) or _effective_bpm(track_b) or 124.0
    role_a = detect_track_role(track_a)
    role_b = detect_track_role(track_b)
    long_club = (role_a == TrackRole.CLUB_MIX or role_b == TrackRole.CLUB_MIX) and bpm_ref >= 120.0

    if technique == TransitionTechnique.PERFECT_MATCH:
        bars = 32 if (bpm_ref >= 160.0 or long_club) else 16
        t_type = TransitionType.BLEND
        tip = (
            f"Same Camelot key — ride a long {bars}-bar phrase blend, bring Deck B highs/mids in smoothly, "
            "and swap basslines halfway on the phrase boundary."
        )
    elif technique == TransitionTechnique.SMOOTH_FLOW:
        bars = 16
        t_type = TransitionType.BLEND
        tip = (
            f"Adjacent Camelot (±1) — layer a {bars}-bar blend; keep Deck B lows cut until bar 9, "
            "then swap bass cleanly on beat 1."
        )
    elif technique == TransitionTechnique.MOOD_SWITCH:
        bars = 16
        t_type = TransitionType.EQ_SWAP
        tip = (
            f"Relative Major/Minor shift — cue Deck B during Deck A's outro breakdown for {bars} bars "
            "and swap mids/bass on the phrase downbeat to flip the mood."
        )
    elif technique == TransitionTechnique.ENERGY_BOOST_2:
        bars = 8
        t_type = TransitionType.EQ_SWAP
        tip = (
            f"+2 Camelot whole-tone lift — tighten to an {bars}-bar percussive overlap and perform a decisive "
            "bass swap on the drop to maximize crowd energy."
        )
    elif technique == TransitionTechnique.ENERGY_BOOST_7:
        bars = 8
        t_type = TransitionType.DROP_SWAP
        tip = (
            f"+7 Camelot semitone lift — keep melodic overlap short ({bars} bars) with high-pass sweep on Deck A "
            "and drop-swap into Deck B on beat 1 for a dramatic hands-up moment."
        )
    elif technique == TransitionTechnique.DIAGONAL_PIVOT:
        bars = 8
        t_type = TransitionType.EQ_SWAP
        tip = (
            f"Diagonal Camelot pivot — blend rhythm/percussion over {bars} bars while trimming competing melodies, "
            "then hand off the groove on the phrase change."
        )
    elif technique == TransitionTechnique.HALF_DOUBLE_BRIDGE:
        bars = 8
        t_type = TransitionType.DROP_SWAP
        tip = (
            f"Half/Double-Time tempo bridge — sync half/double downbeats over an {bars}-bar build "
            "and drop-swap (or 1/2-beat echo out Deck A) cleanly on beat 1."
        )
    else:
        bars = 4
        t_type = TransitionType.ECHO_OUT
        tip = (
            f"Creative transition — loop a {bars}-bar percussive outro on Deck A and use a 1/2-beat echo-out "
            "or clean drum-break cut into Deck B to avoid harmonic/tempo friction."
        )

    overlap_sec = round(bar_duration_ms(bpm_ref, bars) / 1000.0, 1)
    return mix_out_a_ms, mix_in_b_ms, overlap_sec, bars, t_type, tip


@dataclass
class MashupCandidate:
    """Scored two-track mashup pairing with harmonic, BPM, role, and anchor guidance."""

    track_a_id: str
    track_b_id: str
    track_a_title: str
    track_a_artist: str
    track_b_title: str
    track_b_artist: str
    key_a: str
    key_b: str
    bpm_a: Optional[float]
    bpm_b: Optional[float]
    effective_bpm_b: Optional[float]
    bpm_ratio_label: str
    bpm_shift_pct: Optional[float]
    key_shift_semitones: int
    transposed_key_b: str
    natural_pitch_match: bool
    harmony_type: MashupHarmonyType
    harmony_label: str
    harmonic_score: float
    bpm_score: float
    role_bonus: float
    overall_score: float
    rating: str
    role_a: TrackRole
    role_b: TrackRole
    start_a_ms: float
    start_b_ms: float
    phrase_bars: int
    mix_tip: str
    badges: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Serialize MashupCandidate to a JSON-friendly dictionary."""
        return {
            "track_a_id": self.track_a_id,
            "track_b_id": self.track_b_id,
            "track_a_title": self.track_a_title,
            "track_a_artist": self.track_a_artist,
            "track_b_title": self.track_b_title,
            "track_b_artist": self.track_b_artist,
            "key_a": self.key_a,
            "key_b": self.key_b,
            "bpm_a": self.bpm_a,
            "bpm_b": self.bpm_b,
            "effective_bpm_b": self.effective_bpm_b,
            "bpm_ratio_label": self.bpm_ratio_label,
            "bpm_shift_pct": self.bpm_shift_pct,
            "key_shift_semitones": self.key_shift_semitones,
            "transposed_key_b": self.transposed_key_b,
            "natural_pitch_match": self.natural_pitch_match,
            "harmony_type": self.harmony_type.value,
            "harmony_label": self.harmony_label,
            "harmonic_score": self.harmonic_score,
            "bpm_score": self.bpm_score,
            "role_bonus": self.role_bonus,
            "overall_score": self.overall_score,
            "rating": self.rating,
            "role_a": self.role_a.value,
            "role_b": self.role_b.value,
            "start_a_ms": self.start_a_ms,
            "start_b_ms": self.start_b_ms,
            "phrase_bars": self.phrase_bars,
            "mix_tip": self.mix_tip,
            "badges": list(self.badges),
        }


@dataclass
class TransitionCandidate:
    """Scored directed Deck A -> Deck B transition with MIK technique and mix blueprint."""

    from_track_id: str
    to_track_id: str
    from_title: str
    from_artist: str
    to_title: str
    to_artist: str
    key_a: str
    key_b: str
    bpm_a: Optional[float]
    bpm_b: Optional[float]
    bpm_delta: Optional[float]
    bpm_delta_pct: Optional[float]
    bpm_relation: str
    energy_a: int
    energy_b: int
    energy_delta: int
    technique: TransitionTechnique
    technique_label: str
    camelot_move: str
    harmonic_score: float
    bpm_score: float
    overall_score: float
    rating: str
    mix_out_a_ms: Optional[float]
    mix_in_b_ms: Optional[float]
    overlap_sec: float
    recommended_bars: int
    transition_type: TransitionType
    mix_tip: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize TransitionCandidate to a JSON-friendly dictionary."""
        return {
            "from_track_id": self.from_track_id,
            "to_track_id": self.to_track_id,
            "from_title": self.from_title,
            "from_artist": self.from_artist,
            "to_title": self.to_title,
            "to_artist": self.to_artist,
            "key_a": self.key_a,
            "key_b": self.key_b,
            "bpm_a": self.bpm_a,
            "bpm_b": self.bpm_b,
            "bpm_delta": self.bpm_delta,
            "bpm_delta_pct": self.bpm_delta_pct,
            "bpm_relation": self.bpm_relation,
            "energy_a": self.energy_a,
            "energy_b": self.energy_b,
            "energy_delta": self.energy_delta,
            "technique": self.technique.value,
            "technique_label": self.technique_label,
            "camelot_move": self.camelot_move,
            "harmonic_score": self.harmonic_score,
            "bpm_score": self.bpm_score,
            "overall_score": self.overall_score,
            "rating": self.rating,
            "mix_out_a_ms": self.mix_out_a_ms,
            "mix_in_b_ms": self.mix_in_b_ms,
            "overlap_sec": self.overlap_sec,
            "recommended_bars": self.recommended_bars,
            "transition_type": self.transition_type.value,
            "mix_tip": self.mix_tip,
        }


def _evaluate_mashup_bpm(
    bpm_a: Optional[float],
    bpm_b: Optional[float],
    *,
    max_bpm_pct: float,
    allow_half_double: bool,
) -> tuple[Optional[float], str, Optional[float], float]:
    """Return ``(effective_bpm_b, ratio_label, signed_bpm_shift_pct, bpm_score)``."""
    if bpm_a is None or bpm_b is None or bpm_a <= 0 or bpm_b <= 0:
        return bpm_b, "1x", None, 50.0

    ratios: list[tuple[float, str]] = [(1.0, "1x")]
    if allow_half_double:
        ratios.extend([(0.5, "0.5x Half-Time"), (2.0, "2x Double-Time")])

    best_eff = bpm_b
    best_label = "1x"
    best_signed_pct = ((bpm_a - bpm_b) / bpm_b) * 100.0
    best_abs_pct = abs(best_signed_pct)

    for ratio, label in ratios[1:]:
        eff = bpm_b * ratio
        signed_pct = ((bpm_a - eff) / eff) * 100.0
        abs_pct = abs(signed_pct)
        if abs_pct + 1e-6 < best_abs_pct:
            best_eff = eff
            best_label = label
            best_signed_pct = signed_pct
            best_abs_pct = abs_pct

    eff_rounded = round(best_eff, 2)
    pct_rounded = round(best_signed_pct, 2)
    tol = max(0.5, float(max_bpm_pct))

    if best_abs_pct <= tol + 1e-6:
        if best_abs_pct <= 0.5:
            score = 100.0
        elif best_abs_pct <= 2.0:
            score = 98.0 - (best_abs_pct - 0.5) * 2.0
        elif best_abs_pct <= 4.0:
            score = 95.0 - (best_abs_pct - 2.0) * 3.5
        elif best_abs_pct <= 6.5:
            score = 88.0 - (best_abs_pct - 4.0) * 4.0
        else:
            span = max(1.5, tol - 6.5)
            score = max(72.0, 78.0 - ((best_abs_pct - 6.5) / span) * 6.0)
    else:
        score = max(0.0, 55.0 - (best_abs_pct - tol) * 4.0)

    if best_label != "1x":
        score = max(0.0, score - 4.0)

    return eff_rounded, best_label, pct_rounded, round(score, 1)


def _evaluate_mashup_harmony(
    key_a_raw: str,
    key_b_raw: str,
    bpm_a: Optional[float],
    effective_bpm_b: Optional[float],
    *,
    max_transpose_semitones: int,
) -> tuple[str, str, MashupHarmonyType, str, float, int, str, bool]:
    """Evaluate harmonic compatibility, including natural vinyl pitch lock and key-locked transpose."""
    cam_a = parse_camelot(key_a_raw)
    cam_b = parse_camelot(key_b_raw)
    key_a = f"{cam_a[0]}{cam_a[1]}" if cam_a else (key_a_raw or "").strip()
    key_b = f"{cam_b[0]}{cam_b[1]}" if cam_b else (key_b_raw or "").strip()

    if cam_a is None or cam_b is None:
        return (
            key_a,
            key_b,
            MashupHarmonyType.CLASH,
            "Unknown Key",
            45.0,
            0,
            key_b,
            False,
        )

    num_a, let_a = cam_a
    num_b, let_b = cam_b
    diff = (num_b - num_a) % 12
    same_letter = let_a == let_b

    # Candidate tuple: (score, harmony_type, harmony_label, key_shift_st, transposed_key_b, natural_pitch_match)
    options: list[tuple[float, MashupHarmonyType, str, int, str, bool]] = []

    # 1) Direct key-locked relationships (0 semitone shift)
    if diff == 0 and same_letter:
        options.append(
            (100.0, MashupHarmonyType.PERFECT_LOCK, f"Perfect Lock ({key_a})", 0, key_b, False)
        )
    elif diff == 0 and not same_letter:
        options.append(
            (95.0, MashupHarmonyType.RELATIVE_PAIR, f"Relative Pair ({key_a} / {key_b})", 0, key_b, False)
        )
    elif diff in (1, 11) and same_letter:
        options.append(
            (88.0, MashupHarmonyType.ADJACENT_BLEND, f"Adjacent Blend ({key_a} / {key_b})", 0, key_b, False)
        )

    # 2) Natural Vinyl Pitch Lock (Key Lock OFF on Deck B: BPM adjustment shifts key ±1 st naturally)
    if bpm_a is not None and effective_bpm_b is not None and bpm_a > 0 and effective_bpm_b > 0:
        nat_st = natural_pitch_semitones(effective_bpm_b, bpm_a)
        for target_st in (1, -1):
            err_st = abs(nat_st - target_st)
            if err_st <= _NATURAL_PITCH_TOLERANCE_ST:
                shifted_b = transpose_camelot(key_b, target_st)
                parsed_sb = parse_camelot(shifted_b or "")
                if parsed_sb is not None and parsed_sb[0] == num_a:
                    is_exact = parsed_sb[1] == let_a
                    base = 95.0 if is_exact else 92.0
                    n_score = round(base - err_st * 4.0, 1)
                    relation_str = "Exact" if is_exact else "Relative"
                    options.append(
                        (
                            n_score,
                            MashupHarmonyType.NATURAL_PITCH_LOCK,
                            f"Natural Pitch Lock ({target_st:+d} st → {shifted_b}, {relation_str})",
                            target_st,
                            shifted_b or key_b,
                            True,
                        )
                    )

    # 3) Digital Key-Locked Transpose (±1 / ±2 semitones)
    max_st = max(0, min(2, int(max_transpose_semitones)))
    if max_st >= 1:
        for st in (1, -1):
            t_key = transpose_camelot(key_b, st)
            parsed_tb = parse_camelot(t_key or "")
            if parsed_tb is not None and parsed_tb[0] == num_a:
                is_exact = parsed_tb[1] == let_a
                t_score = 86.0 if is_exact else 81.0
                rel = "Exact" if is_exact else "Relative"
                options.append(
                    (
                        t_score,
                        MashupHarmonyType.TRANSPOSE_1ST,
                        f"Key Shift {st:+d} st → {t_key} ({rel})",
                        st,
                        t_key or key_b,
                        False,
                    )
                )

    if max_st >= 2:
        for st in (2, -2):
            t_key = transpose_camelot(key_b, st)
            parsed_tb = parse_camelot(t_key or "")
            if parsed_tb is not None and parsed_tb[0] == num_a:
                is_exact = parsed_tb[1] == let_a
                t_score = 78.0 if is_exact else 73.0
                rel = "Exact" if is_exact else "Relative"
                options.append(
                    (
                        t_score,
                        MashupHarmonyType.TRANSPOSE_2ST,
                        f"Key Shift {st:+d} st → {t_key} ({rel})",
                        st,
                        t_key or key_b,
                        False,
                    )
                )

    if not options:
        return (
            key_a,
            key_b,
            MashupHarmonyType.CLASH,
            f"Harmonic Clash ({key_a} vs {key_b})",
            25.0,
            0,
            key_b,
            False,
        )

    best = max(options, key=lambda item: (item[0], 1 if item[5] else 0, -abs(item[3])))
    score, h_type, h_label, shift_st, trans_key_b, nat_match = best
    return key_a, key_b, h_type, h_label, score, shift_st, trans_key_b, nat_match


def _compute_role_bonus(role_a: TrackRole, role_b: TrackRole) -> tuple[float, Optional[str]]:
    if role_a == role_b:
        if role_a == TrackRole.ACAPELLA:
            return -8.0, None
        return 0.0, None
    if role_a == TrackRole.ACAPELLA:
        if role_b == TrackRole.INSTRUMENTAL:
            return 10.0, "Vocal + Instrumental"
        if role_b == TrackRole.CLUB_MIX:
            return 7.0, "Vocal + Club Mix"
        return 4.0, "Acapella Layer"
    if role_b == TrackRole.ACAPELLA:
        if role_a == TrackRole.INSTRUMENTAL:
            return 10.0, "Vocal + Instrumental"
        if role_a == TrackRole.CLUB_MIX:
            return 7.0, "Vocal + Club Mix"
        return 4.0, "Acapella Layer"
    if role_a == TrackRole.INSTRUMENTAL or role_b == TrackRole.INSTRUMENTAL:
        return 3.0, "Instrumental Bed"
    return 0.0, None


def score_mashup_pair(
    track_a: Track,
    track_b: Track,
    *,
    max_bpm_pct: float = 8.0,
    allow_half_double: bool = True,
    max_transpose_semitones: int = 2,
) -> MashupCandidate:
    """Score two tracks as a simultaneous DJ mashup (Deck A bed + Deck B layer)."""
    bpm_a = _effective_bpm(track_a)
    bpm_b = _effective_bpm(track_b)
    eff_bpm_b, bpm_ratio_label, bpm_shift_pct, bpm_score = _evaluate_mashup_bpm(
        bpm_a,
        bpm_b,
        max_bpm_pct=max_bpm_pct,
        allow_half_double=allow_half_double,
    )

    (
        key_a,
        key_b,
        harmony_type,
        harmony_label,
        harmonic_score,
        key_shift_semitones,
        transposed_key_b,
        natural_pitch_match,
    ) = _evaluate_mashup_harmony(
        track_a.musical_key,
        track_b.musical_key,
        bpm_a,
        eff_bpm_b,
        max_transpose_semitones=max_transpose_semitones,
    )

    role_a = detect_track_role(track_a)
    role_b = detect_track_role(track_b)
    role_bonus, role_badge = _compute_role_bonus(role_a, role_b)

    weighted = 0.60 * harmonic_score + 0.40 * bpm_score
    min_dim = min(harmonic_score, bpm_score)
    if min_dim < 40.0:
        base = min(weighted, min_dim + 25.0)
        effective_bonus = role_bonus if role_bonus < 0 else role_bonus * 0.25
    else:
        base = weighted
        effective_bonus = role_bonus

    overall_score = round(max(0.0, min(100.0, base + effective_bonus)), 1)
    rating = _rating_for_score(overall_score)

    badges: list[str] = []
    if natural_pitch_match:
        badges.append("Natural Pitch Lock")
    elif harmony_type == MashupHarmonyType.PERFECT_LOCK:
        badges.append("Perfect Key")
    elif harmony_type == MashupHarmonyType.RELATIVE_PAIR:
        badges.append("Relative Key")
    elif harmony_type == MashupHarmonyType.ADJACENT_BLEND:
        badges.append("Adjacent Key")
    elif harmony_type in (MashupHarmonyType.TRANSPOSE_1ST, MashupHarmonyType.TRANSPOSE_2ST):
        badges.append(f"Key Shift {key_shift_semitones:+d} st")

    if bpm_ratio_label == "0.5x Half-Time":
        badges.append("Half-Time")
    elif bpm_ratio_label == "2x Double-Time":
        badges.append("Double-Time")
    elif bpm_shift_pct is not None and abs(bpm_shift_pct) <= 1.0:
        badges.append("BPM Lock")

    if role_badge:
        badges.append(role_badge)

    start_a_ms, start_b_ms, phrase_bars, anchor_tip = suggest_mashup_anchors(track_a, track_b)
    tip_prefixes: list[str] = []
    if natural_pitch_match and bpm_shift_pct is not None:
        tip_prefixes.append(
            f"Turn Key Lock OFF on Deck B ({bpm_shift_pct:+.1f}% pitch naturally shifts {key_b} → {transposed_key_b})."
        )
    elif key_shift_semitones != 0:
        tip_prefixes.append(
            f"Keep Key Lock ON on Deck B and shift {key_shift_semitones:+d} st ({key_b} → {transposed_key_b})."
        )
    if bpm_ratio_label != "1x" and eff_bpm_b is not None:
        tip_prefixes.append(f"Sync Deck B at {bpm_ratio_label} ({eff_bpm_b:.1f} BPM).")

    mix_tip = " ".join(tip_prefixes + [anchor_tip]).strip()

    return MashupCandidate(
        track_a_id=track_a.track_id,
        track_b_id=track_b.track_id,
        track_a_title=track_a.title or track_a.track_id,
        track_a_artist=track_a.artist or "",
        track_b_title=track_b.title or track_b.track_id,
        track_b_artist=track_b.artist or "",
        key_a=key_a,
        key_b=key_b,
        bpm_a=bpm_a,
        bpm_b=bpm_b,
        effective_bpm_b=eff_bpm_b,
        bpm_ratio_label=bpm_ratio_label,
        bpm_shift_pct=bpm_shift_pct,
        key_shift_semitones=key_shift_semitones,
        transposed_key_b=transposed_key_b,
        natural_pitch_match=natural_pitch_match,
        harmony_type=harmony_type,
        harmony_label=harmony_label,
        harmonic_score=harmonic_score,
        bpm_score=bpm_score,
        role_bonus=role_bonus,
        overall_score=overall_score,
        rating=rating,
        role_a=role_a,
        role_b=role_b,
        start_a_ms=start_a_ms,
        start_b_ms=start_b_ms,
        phrase_bars=phrase_bars,
        mix_tip=mix_tip,
        badges=badges,
    )


def _passes_role_filter(role_a: TrackRole, role_b: TrackRole, role_filter: str) -> bool:
    if role_filter == "all":
        return True
    if role_filter == "vocal_inst":
        return (
            role_a == TrackRole.ACAPELLA and role_b in (TrackRole.INSTRUMENTAL, TrackRole.CLUB_MIX)
        ) or (
            role_b == TrackRole.ACAPELLA and role_a in (TrackRole.INSTRUMENTAL, TrackRole.CLUB_MIX)
        )
    if role_filter == "acapella":
        return TrackRole.ACAPELLA in (role_a, role_b)
    if role_filter == "instrumental":
        return TrackRole.INSTRUMENTAL in (role_a, role_b)
    return True


def _orient_mashup_pair(
    t1: Track,
    r1: TrackRole,
    t2: Track,
    r2: TrackRole,
) -> tuple[Track, Track]:
    """Order an unordered pair so instrumental/club beds sit on Deck A and vocals sit on Deck B."""
    p1 = _ROLE_DECK_A_PRIORITY[r1]
    p2 = _ROLE_DECK_A_PRIORITY[r2]
    if p1 < p2:
        return t1, t2
    if p2 < p1:
        return t2, t1
    return (t1, t2) if t1.track_id <= t2.track_id else (t2, t1)


def _extract_pool_tracks(library: Library, playlist_path: Optional[str]) -> list[Track]:
    if not playlist_path:
        return list(library.tracks.values())
    _, node = resolve_playlist(library, playlist_path)
    tracks: list[Track] = []
    seen: set[str] = set()
    for tid in node.track_ids:
        tr = library.tracks.get(tid)
        if tr is not None and tid not in seen:
            seen.add(tid)
            tracks.append(tr)
    return tracks


def _bpm_window_indices(
    sorted_bpms: list[float],
    target_bpm: float,
    max_pct: float,
) -> tuple[int, int]:
    """Return ``(lo, hi)`` slice indices of tracks whose BPM satisfies ``|target - b| / b <= max_pct/100``."""
    p = max(0.0, float(max_pct)) / 100.0
    eps = 1e-6
    low_bpm = target_bpm / (1.0 + p + eps)
    high_bpm = target_bpm / (1.0 - p - eps) if p < 0.99 else float("inf")
    lo = bisect_left(sorted_bpms, low_bpm)
    hi = bisect_right(sorted_bpms, high_bpm)
    return lo, hi


def _symmetric_bpm_window_indices(
    sorted_bpms: list[float],
    base_bpm: float,
    mult: float,
    max_pct: float,
) -> tuple[int, int]:
    """Return slice covering ``|a - b*mult| / (b*mult) <= p`` OR ``|b - a*mult| / (a*mult) <= p``."""
    p = min(0.95, max(0.0, float(max_pct)) / 100.0)
    eps = 1e-6
    c1 = base_bpm / max(1e-9, mult)
    c2 = base_bpm * mult
    low_bpm = min(c1 / (1.0 + p + eps), c2 * (1.0 - p - eps))
    high_bpm = max(c1 / (1.0 - p - eps), c2 * (1.0 + p + eps))
    return bisect_left(sorted_bpms, low_bpm), bisect_right(sorted_bpms, high_bpm)


def _merge_index_ranges(ranges: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Merge overlapping ``[lo, hi)`` index intervals so no index is visited twice."""
    filtered = [(lo, hi) for lo, hi in ranges if lo < hi]
    if len(filtered) <= 1:
        return filtered
    filtered.sort()
    merged: list[tuple[int, int]] = [filtered[0]]
    for lo, hi in filtered[1:]:
        prev_lo, prev_hi = merged[-1]
        if lo <= prev_hi:
            if hi > prev_hi:
                merged[-1] = (prev_lo, hi)
        else:
            merged.append((lo, hi))
    return merged


class _TopKPairHeap:
    """Bounded min-heap retaining only the top ``cap`` candidate index pairs in O(cap) memory."""

    def __init__(self, cap: int) -> None:
        self.cap = max(1, cap)
        self._heap: list[tuple[tuple[float, ...], int, int]] = []

    def is_full(self) -> bool:
        return len(self._heap) >= self.cap

    def min_overall_score(self) -> float:
        if len(self._heap) < self.cap:
            return 0.0
        return self._heap[0][0][0]

    def push(self, rank_key: tuple[float, ...], idx_a: int, idx_b: int) -> None:
        if len(self._heap) < self.cap:
            heapq.heappush(self._heap, (rank_key, idx_a, idx_b))
        elif rank_key > self._heap[0][0]:
            heapq.heapreplace(self._heap, (rank_key, idx_a, idx_b))

    def pairs(self) -> list[tuple[int, int]]:
        return [(idx_a, idx_b) for _, idx_a, idx_b in self._heap]


def _bucket_sort_key(cam: Optional[tuple[int, str]]) -> tuple[int, int, str]:
    return (0, cam[0], cam[1]) if cam is not None else (1, 0, "")


def _is_harmonically_plausible_mashup(
    cam_a: Optional[tuple[int, str]],
    cam_b: Optional[tuple[int, str]],
    max_transpose_semitones: int,
) -> bool:
    if cam_a is None or cam_b is None:
        return True
    diff = (cam_b[0] - cam_a[0]) % 12
    if diff == 0:
        return True
    if diff in (1, 11) and cam_a[1] == cam_b[1]:
        return True
    # ±1 semitone corresponds to Camelot diff 7 or 5 (needed for both natural pitch lock & ±1 transpose)
    if diff in (5, 7):
        return True
    # ±2 semitones corresponds to Camelot diff 2 or 10
    if max_transpose_semitones >= 2 and diff in (2, 10):
        return True
    return False


def _mashup_bucket_max_harmonic(
    cam_1: Optional[tuple[int, str]],
    cam_2: Optional[tuple[int, str]],
    max_transpose_semitones: int,
) -> float:
    if cam_1 is None or cam_2 is None:
        return 45.0
    n1, l1 = cam_1
    n2, l2 = cam_2
    diff = (n2 - n1) % 12
    same_letter = l1 == l2
    best = 25.0
    if diff == 0 and same_letter:
        best = 100.0
    elif diff == 0 and not same_letter:
        best = 95.0
    elif diff in (1, 11) and same_letter:
        best = 88.0
    if diff in (5, 7):
        best = max(best, 95.0 if same_letter else 92.0)
    if max_transpose_semitones >= 2 and diff in (2, 10):
        best = max(best, 78.0 if same_letter else 73.0)
    return best


def _tightened_bpm_pct(
    max_bpm_pct: float,
    req_bpm_score: float,
    allow_half_double: bool,
) -> float:
    """Narrow BPM scan tolerance dynamically once the top-K heap is saturated."""
    # Note: half/double incurs -4.0 penalty on bpm_score
    eff_req = req_bpm_score + (4.0 if allow_half_double else 0.0)
    if eff_req <= 72.0:
        return max_bpm_pct
    if eff_req > 98.0:
        return min(max_bpm_pct, 0.5)
    if eff_req > 95.0:
        return min(max_bpm_pct, 2.0)
    if eff_req > 88.0:
        return min(max_bpm_pct, 4.0)
    if eff_req > 78.0:
        return min(max_bpm_pct, 6.5)
    return max_bpm_pct


def _fast_mashup_harmony_score(
    cam_a: Optional[tuple[int, str]],
    cam_b: Optional[tuple[int, str]],
    bpm_a: Optional[float],
    eff_bpm_b: Optional[float],
    max_transpose_semitones: int,
) -> tuple[float, int, bool]:
    """Allocation-free mirror of ``_evaluate_mashup_harmony`` returning ``(score, shift_st, natural)``."""
    if cam_a is None or cam_b is None:
        return 45.0, 0, False
    if cam_a == cam_b:
        return 100.0, 0, False

    num_a, let_a = cam_a
    num_b, let_b = cam_b
    diff = (num_b - num_a) % 12
    same_letter = let_a == let_b

    if diff == 0:
        return 95.0, 0, False
    if diff in (1, 11) and same_letter:
        return 88.0, 0, False

    if diff in (5, 7):
        st = 1 if diff == 5 else -1  # +7 on wheel gives diff=(num_b - (num_b+7))%12 == 5
        if bpm_a is not None and eff_bpm_b is not None and bpm_a > 0 and eff_bpm_b > 0:
            nat_st = natural_pitch_semitones(eff_bpm_b, bpm_a)
            err_st = abs(nat_st - st)
            if err_st <= _NATURAL_PITCH_TOLERANCE_ST:
                base = 95.0 if same_letter else 92.0
                return round(base - err_st * 4.0, 1), st, True
        if max_transpose_semitones >= 1:
            return (86.0 if same_letter else 81.0), st, False
        return 25.0, 0, False

    if max_transpose_semitones >= 2 and diff in (2, 10):
        st = 2 if diff == 10 else -2
        return (78.0 if same_letter else 73.0), st, False

    return 25.0, 0, False


def _fast_mashup_score(
    bpm_a: Optional[float],
    cam_a: Optional[tuple[int, str]],
    role_a: TrackRole,
    bpm_b: Optional[float],
    cam_b: Optional[tuple[int, str]],
    role_b: TrackRole,
    *,
    max_bpm_pct: float,
    allow_half_double: bool,
    max_transpose_semitones: int,
    min_score: float,
) -> Optional[tuple[float, float, float, int]]:
    """Zero-allocation numeric scorer mirroring ``score_mashup_pair``."""
    eff_bpm_b, _, bpm_shift_pct, bpm_score = _evaluate_mashup_bpm(
        bpm_a,
        bpm_b,
        max_bpm_pct=max_bpm_pct,
        allow_half_double=allow_half_double,
    )
    if bpm_shift_pct is not None and abs(bpm_shift_pct) > max_bpm_pct + 1e-6:
        return None

    harmonic_score, key_shift_st, _ = _fast_mashup_harmony_score(
        cam_a,
        cam_b,
        bpm_a,
        eff_bpm_b,
        max_transpose_semitones,
    )
    role_bonus, _ = _compute_role_bonus(role_a, role_b)
    weighted = 0.60 * harmonic_score + 0.40 * bpm_score
    min_dim = min(harmonic_score, bpm_score)
    if min_dim < 40.0:
        base = min(weighted, min_dim + 25.0)
        eff_bonus = role_bonus if role_bonus < 0 else role_bonus * 0.25
    else:
        base = weighted
        eff_bonus = role_bonus

    overall = round(max(0.0, min(100.0, base + eff_bonus)), 1)
    if overall < min_score:
        return None
    return (overall, harmonic_score, bpm_score, float(-abs(key_shift_st)))


def find_mashups(
    library: Library,
    *,
    seed_track_id: Optional[str] = None,
    playlist_path: Optional[str] = None,
    min_score: float = 65.0,
    max_bpm_pct: float = 8.0,
    allow_half_double: bool = True,
    max_transpose_semitones: int = 2,
    role_filter: str = "all",
    limit: int = 60,
    max_pairs: int = 120_000,
) -> list[MashupCandidate]:
    """Scan a library or playlist in O(limit) memory to find top compatible two-track mashup pairs."""
    if limit <= 0:
        return []

    rf = (role_filter or "all").strip().lower()
    if rf not in _VALID_ROLE_FILTERS:
        raise ValueError(f"Unknown role_filter {role_filter!r}; expected one of {sorted(_VALID_ROLE_FILTERS)}.")

    pool = _extract_pool_tracks(library, playlist_path)
    if not pool:
        return []

    max_st = max(0, min(2, int(max_transpose_semitones)))
    n_pool = len(pool)
    pool_tids = [t.track_id for t in pool]
    pool_roles = [detect_track_role(t) for t in pool]
    pool_bpms = [_effective_bpm(t) for t in pool]
    pool_cams = [parse_camelot(t.musical_key) for t in pool]

    heap_cap = max(limit * 4, limit + 120)
    top_heap = _TopKPairHeap(heap_cap)

    if seed_track_id is not None:
        seed = library.tracks.get(seed_track_id)
        if seed is None:
            raise ValueError(f"Seed track not found in library: {seed_track_id!r}")
        seed_idx: Optional[int] = None
        for idx, tid in enumerate(pool_tids):
            if tid == seed_track_id:
                seed_idx = idx
                break
        seed_role = pool_roles[seed_idx] if seed_idx is not None else detect_track_role(seed)
        seed_bpm = pool_bpms[seed_idx] if seed_idx is not None else _effective_bpm(seed)
        seed_cam = pool_cams[seed_idx] if seed_idx is not None else parse_camelot(seed.musical_key)
        prune_clashes = min_score > 55.0

        for j, other in enumerate(pool):
            if other.track_id == seed.track_id:
                continue
            r_other = pool_roles[j]
            if not _passes_role_filter(seed_role, r_other, rf):
                continue
            c_other = pool_cams[j]
            if prune_clashes and not _is_harmonically_plausible_mashup(seed_cam, c_other, max_st):
                continue
            scored = _fast_mashup_score(
                seed_bpm,
                seed_cam,
                seed_role,
                pool_bpms[j],
                c_other,
                r_other,
                max_bpm_pct=max_bpm_pct,
                allow_half_double=allow_half_double,
                max_transpose_semitones=max_st,
                min_score=min_score,
            )
            if scored is not None:
                top_heap.push(scored, -1 if seed_idx is None else seed_idx, j)

        winners: list[MashupCandidate] = []
        for idx_a, idx_b in top_heap.pairs():
            ta = seed if idx_a < 0 else pool[idx_a]
            tb = pool[idx_b]
            cand = score_mashup_pair(
                ta,
                tb,
                max_bpm_pct=max_bpm_pct,
                allow_half_double=allow_half_double,
                max_transpose_semitones=max_st,
            )
            if cand.bpm_shift_pct is not None and abs(cand.bpm_shift_pct) > max_bpm_pct + 1e-6:
                continue
            if cand.overall_score >= min_score:
                winners.append(cand)
        winners.sort(
            key=lambda c: (
                -c.overall_score,
                -c.harmonic_score,
                -c.bpm_score,
                abs(c.key_shift_semitones),
                c.track_a_title.lower(),
                c.track_b_title.lower(),
                c.track_a_id,
                c.track_b_id,
            )
        )
        return winners[:limit]

    # All-pairs scan: group BPM-known indices into Camelot key buckets sorted by BPM
    with_bpm_buckets: dict[Optional[tuple[int, str]], list[int]] = {}
    without_bpm_indices: list[int] = []
    for idx in range(n_pool):
        if pool_bpms[idx] is not None:
            with_bpm_buckets.setdefault(pool_cams[idx], []).append(idx)
        else:
            without_bpm_indices.append(idx)

    bucket_bpms: dict[Optional[tuple[int, str]], list[float]] = {}
    for b_key, idx_list in with_bpm_buckets.items():
        idx_list.sort(key=lambda i: (pool_bpms[i] or 0.0, pool_tids[i]))
        bucket_bpms[b_key] = [float(pool_bpms[i] or 0.0) for i in idx_list]

    acapella_indices: set[int] = (
        {i for i in range(n_pool) if pool_roles[i] == TrackRole.ACAPELLA}
        if rf != "instrumental"
        else set()
    )
    has_acapella = bool(acapella_indices)
    has_inst = any(r == TrackRole.INSTRUMENTAL for r in pool_roles)
    if rf == "vocal_inst":
        max_possible_role_bonus = 10.0
    elif has_acapella and has_inst:
        max_possible_role_bonus = 10.0
    elif has_acapella:
        max_possible_role_bonus = 7.0
    elif has_inst:
        max_possible_role_bonus = 3.0
    else:
        max_possible_role_bonus = 0.0

    prune_clashes = min_score > 55.0
    pairs_checked = 0
    mults = (1.0, 2.0, 0.5) if allow_half_double else (1.0,)

    def _orient_indices(i1: int, i2: int) -> tuple[int, int]:
        p1 = _ROLE_DECK_A_PRIORITY[pool_roles[i1]]
        p2 = _ROLE_DECK_A_PRIORITY[pool_roles[i2]]
        if p1 < p2:
            return i1, i2
        if p2 < p1:
            return i2, i1
        return (i1, i2) if pool_tids[i1] <= pool_tids[i2] else (i2, i1)

    def _eval_pair_indices(i1: int, i2: int) -> None:
        nonlocal pairs_checked
        pairs_checked += 1
        r1 = pool_roles[i1]
        r2 = pool_roles[i2]
        if not _passes_role_filter(r1, r2, rf):
            return
        ia, ib = _orient_indices(i1, i2)
        scored = _fast_mashup_score(
            pool_bpms[ia],
            pool_cams[ia],
            pool_roles[ia],
            pool_bpms[ib],
            pool_cams[ib],
            pool_roles[ib],
            max_bpm_pct=max_bpm_pct,
            allow_half_double=allow_half_double,
            max_transpose_semitones=max_st,
            min_score=min_score,
        )
        if scored is not None:
            top_heap.push(scored, ia, ib)

    # Pass 1: Prioritize acapella tracks (at most O(A * window) pairs, guaranteeing vocal+inst mashups surface first)
    if acapella_indices and rf != "instrumental":
        bucket_keys_sorted = sorted(with_bpm_buckets.keys(), key=_bucket_sort_key)
        for idx_a in sorted(acapella_indices):
            b_a = pool_bpms[idx_a]
            if b_a is None:
                continue
            cam_a = pool_cams[idx_a]
            for b_key in bucket_keys_sorted:
                if pairs_checked >= max_pairs:
                    break
                if prune_clashes and not _is_harmonically_plausible_mashup(cam_a, b_key, max_st):
                    continue
                target_list = with_bpm_buckets[b_key]
                target_bpms = bucket_bpms[b_key]
                ranges = [_symmetric_bpm_window_indices(target_bpms, b_a, m, max_bpm_pct) for m in mults]
                for lo, hi in _merge_index_ranges(ranges):
                    for pos in range(lo, hi):
                        idx_b = target_list[pos]
                        if idx_b == idx_a:
                            continue
                        if idx_b in acapella_indices and idx_b < idx_a:
                            continue
                        _eval_pair_indices(idx_a, idx_b)
                        if pairs_checked >= max_pairs:
                            break
                    if pairs_checked >= max_pairs:
                        break
            if pairs_checked >= max_pairs:
                break

    # Pass 2: Scan canonical Camelot bucket pairs ordered by highest harmonic ceiling
    if rf not in ("vocal_inst", "acapella") and pairs_checked < max_pairs:
        non_acap_max_role_bonus = 3.0 if has_inst else 0.0
        bucket_keys = sorted(with_bpm_buckets.keys(), key=_bucket_sort_key)
        bucket_pairs: list[tuple[float, Optional[tuple[int, str]], Optional[tuple[int, str]]]] = []
        for idx1, k1 in enumerate(bucket_keys):
            for idx2 in range(idx1, len(bucket_keys)):
                k2 = bucket_keys[idx2]
                if prune_clashes and not _is_harmonically_plausible_mashup(k1, k2, max_st):
                    continue
                max_harm = _mashup_bucket_max_harmonic(k1, k2, max_st)
                bucket_pairs.append((max_harm, k1, k2))
        bucket_pairs.sort(key=lambda item: (-item[0], _bucket_sort_key(item[1]), _bucket_sort_key(item[2])))

        for max_harm, k1, k2 in bucket_pairs:
            if pairs_checked >= max_pairs:
                break
            bucket_upper = min(100.0, 0.60 * max_harm + 40.0 + non_acap_max_role_bonus)
            if top_heap.is_full() and bucket_upper < top_heap.min_overall_score():
                continue

            list1 = with_bpm_buckets[k1]
            bpms1 = bucket_bpms[k1]
            if k1 == k2:
                n_b = len(list1)
                for i in range(n_b):
                    if pairs_checked >= max_pairs:
                        break
                    idx1 = list1[i]
                    if idx1 in acapella_indices:
                        continue
                    eff_tol = max_bpm_pct
                    if top_heap.is_full():
                        req_bpm = (top_heap.min_overall_score() - non_acap_max_role_bonus - 0.60 * max_harm) / 0.40
                        eff_tol = _tightened_bpm_pct(max_bpm_pct, req_bpm, allow_half_double)
                    b1 = bpms1[i]
                    p = min(0.95, eff_tol / 100.0)
                    hi_1x = bisect_right(bpms1, b1 / max(1e-9, 1.0 - p - 1e-6))
                    ranges = [(i + 1, hi_1x)]
                    if allow_half_double:
                        lo_2x, hi_2x = _symmetric_bpm_window_indices(bpms1, b1, 0.5, eff_tol)
                        ranges.append((max(i + 1, lo_2x), hi_2x))
                    for lo, hi in _merge_index_ranges(ranges):
                        for j in range(lo, hi):
                            idx2 = list1[j]
                            if idx2 in acapella_indices:
                                continue
                            _eval_pair_indices(idx1, idx2)
                            if pairs_checked >= max_pairs:
                                break
                        if pairs_checked >= max_pairs:
                            break
            else:
                list2 = with_bpm_buckets[k2]
                bpms2 = bucket_bpms[k2]
                for i, idx1 in enumerate(list1):
                    if pairs_checked >= max_pairs:
                        break
                    if idx1 in acapella_indices:
                        continue
                    eff_tol = max_bpm_pct
                    if top_heap.is_full():
                        req_bpm = (top_heap.min_overall_score() - non_acap_max_role_bonus - 0.60 * max_harm) / 0.40
                        eff_tol = _tightened_bpm_pct(max_bpm_pct, req_bpm, allow_half_double)
                    b1 = bpms1[i]
                    ranges = [_symmetric_bpm_window_indices(bpms2, b1, m, eff_tol) for m in mults]
                    for lo, hi in _merge_index_ranges(ranges):
                        for j in range(lo, hi):
                            idx2 = list2[j]
                            if idx2 in acapella_indices:
                                continue
                            _eval_pair_indices(idx1, idx2)
                            if pairs_checked >= max_pairs:
                                break
                        if pairs_checked >= max_pairs:
                            break

    # Unknown-BPM pass (only if min_score <= 90.0 and budget remains)
    if without_bpm_indices and min_score <= 90.0 and pairs_checked < max_pairs:
        all_with_bpm = [i for i in range(n_pool) if pool_bpms[i] is not None]
        for pos1, idx1 in enumerate(without_bpm_indices):
            if pairs_checked >= max_pairs:
                break
            c1 = pool_cams[idx1]
            for pos2 in range(pos1 + 1, len(without_bpm_indices)):
                idx2 = without_bpm_indices[pos2]
                if prune_clashes and not _is_harmonically_plausible_mashup(c1, pool_cams[idx2], max_st):
                    continue
                _eval_pair_indices(idx1, idx2)
                if pairs_checked >= max_pairs:
                    break
            for idx2 in all_with_bpm:
                if pairs_checked >= max_pairs:
                    break
                if prune_clashes and not _is_harmonically_plausible_mashup(c1, pool_cams[idx2], max_st):
                    continue
                _eval_pair_indices(idx1, idx2)

    # Materialize ONLY top-K winning pairs
    winners = []
    seen_winner_keys: set[tuple[str, str]] = set()
    for idx_a, idx_b in top_heap.pairs():
        ta = pool[idx_a]
        tb = pool[idx_b]
        w_key = (ta.track_id, tb.track_id) if ta.track_id <= tb.track_id else (tb.track_id, ta.track_id)
        if w_key in seen_winner_keys:
            continue
        seen_winner_keys.add(w_key)
        cand = score_mashup_pair(
            ta,
            tb,
            max_bpm_pct=max_bpm_pct,
            allow_half_double=allow_half_double,
            max_transpose_semitones=max_st,
        )
        if cand.bpm_shift_pct is not None and abs(cand.bpm_shift_pct) > max_bpm_pct + 1e-6:
            continue
        if cand.overall_score >= min_score:
            winners.append(cand)

    winners.sort(
        key=lambda c: (
            -c.overall_score,
            -c.harmonic_score,
            -c.bpm_score,
            abs(c.key_shift_semitones),
            c.track_a_title.lower(),
            c.track_b_title.lower(),
            c.track_a_id,
            c.track_b_id,
        )
    )
    return winners[:limit]


def _classify_transition_technique(
    cam_a: Optional[tuple[int, str]],
    cam_b: Optional[tuple[int, str]],
    bpm_relation: str,
    harmonic_score: float,
) -> tuple[TransitionTechnique, str]:
    if bpm_relation in ("half_time", "double_time") and harmonic_score >= 70.0:
        tech = TransitionTechnique.HALF_DOUBLE_BRIDGE
    elif cam_a is None or cam_b is None:
        tech = TransitionTechnique.CREATIVE_CUT
    else:
        diff = (cam_b[0] - cam_a[0]) % 12
        same_letter = cam_a[1] == cam_b[1]
        if diff == 0 and same_letter:
            tech = TransitionTechnique.PERFECT_MATCH
        elif diff in (1, 11) and same_letter:
            tech = TransitionTechnique.SMOOTH_FLOW
        elif diff == 0 and not same_letter:
            tech = TransitionTechnique.MOOD_SWITCH
        elif diff == 2 and same_letter:
            tech = TransitionTechnique.ENERGY_BOOST_2
        elif diff == 7 and same_letter:
            tech = TransitionTechnique.ENERGY_BOOST_7
        elif diff in (1, 11) and not same_letter:
            tech = TransitionTechnique.DIAGONAL_PIVOT
        else:
            tech = TransitionTechnique.CREATIVE_CUT

    if cam_a is None or cam_b is None:
        move = f"{f'{cam_a[0]}{cam_a[1]}' if cam_a else '?'} → {f'{cam_b[0]}{cam_b[1]}' if cam_b else '?'}"
        return tech, move

    key_a = f"{cam_a[0]}{cam_a[1]}"
    key_b = f"{cam_b[0]}{cam_b[1]}"
    diff = (cam_b[0] - cam_a[0]) % 12
    same_letter = cam_a[1] == cam_b[1]

    if diff == 0 and same_letter:
        move = f"{key_a} → {key_b} (0)"
    elif diff == 0 and not same_letter:
        move = f"{key_a} → {key_b} ({cam_a[1]}→{cam_b[1]})"
    elif diff == 1 and same_letter:
        move = f"{key_a} → {key_b} (+1)"
    elif diff == 11 and same_letter:
        move = f"{key_a} → {key_b} (-1)"
    elif diff == 2 and same_letter:
        move = f"{key_a} → {key_b} (+2)"
    elif diff == 7 and same_letter:
        move = f"{key_a} → {key_b} (+7 / +1 st)"
    elif diff == 1 and not same_letter:
        move = f"{key_a} → {key_b} (+1 {cam_a[1]}→{cam_b[1]})"
    elif diff == 11 and not same_letter:
        move = f"{key_a} → {key_b} (-1 {cam_a[1]}→{cam_b[1]})"
    else:
        move = f"{key_a} → {key_b} (+{diff})"
    return tech, move


def score_transition_pair(track_a: Track, track_b: Track) -> TransitionCandidate:
    """Score a directed Deck A -> Deck B DJ transition and classify its Mixed In Key technique."""
    ts = score_transition(track_a, track_b)
    cam_a = parse_camelot(track_a.musical_key)
    cam_b = parse_camelot(track_b.musical_key)
    key_a = f"{cam_a[0]}{cam_a[1]}" if cam_a else (track_a.musical_key or "").strip()
    key_b = f"{cam_b[0]}{cam_b[1]}" if cam_b else (track_b.musical_key or "").strip()

    bpm_a = _effective_bpm(track_a)
    bpm_b = _effective_bpm(track_b)
    energy_a = estimate_track_energy(track_a)
    energy_b = estimate_track_energy(track_b)
    energy_delta = energy_b - energy_a

    technique, camelot_move = _classify_transition_technique(
        cam_a, cam_b, ts.bpm_relation, ts.harmonic_score
    )
    mix_out_a_ms, mix_in_b_ms, overlap_sec, recommended_bars, transition_type, mix_tip = (
        suggest_transition_blueprint(track_a, track_b, technique)
    )

    return TransitionCandidate(
        from_track_id=track_a.track_id,
        to_track_id=track_b.track_id,
        from_title=track_a.title or track_a.track_id,
        from_artist=track_a.artist or "",
        to_title=track_b.title or track_b.track_id,
        to_artist=track_b.artist or "",
        key_a=key_a,
        key_b=key_b,
        bpm_a=bpm_a,
        bpm_b=bpm_b,
        bpm_delta=ts.bpm_delta,
        bpm_delta_pct=ts.bpm_delta_pct,
        bpm_relation=ts.bpm_relation,
        energy_a=energy_a,
        energy_b=energy_b,
        energy_delta=energy_delta,
        technique=technique,
        technique_label=_TECHNIQUE_LABELS[technique],
        camelot_move=camelot_move,
        harmonic_score=ts.harmonic_score,
        bpm_score=ts.bpm_score,
        overall_score=ts.overall_score,
        rating=ts.rating,
        mix_out_a_ms=mix_out_a_ms,
        mix_in_b_ms=mix_in_b_ms,
        overlap_sec=overlap_sec,
        recommended_bars=recommended_bars,
        transition_type=transition_type,
        mix_tip=mix_tip,
    )


def _transition_bucket_harmonic(
    cam_a: Optional[tuple[int, str]],
    cam_b: Optional[tuple[int, str]],
) -> float:
    if cam_a is None or cam_b is None:
        return 50.0
    diff = (cam_b[0] - cam_a[0]) % 12
    same_letter = cam_a[1] == cam_b[1]
    if diff == 0 and same_letter:
        return 100.0
    if diff in (1, 11) and same_letter:
        return 95.0
    if diff == 0 and not same_letter:
        return 92.0
    if diff == 2 and same_letter:
        return 82.0
    if diff in (1, 11) and not same_letter:
        return 75.0
    if diff == 7 and same_letter:
        return 70.0
    if diff in (5, 10) and same_letter:
        return 30.0
    return 25.0


def _fast_transition_score(
    bpm_a: Optional[float],
    cam_a: Optional[tuple[int, str]],
    energy_a: int,
    bpm_b: Optional[float],
    cam_b: Optional[tuple[int, str]],
    energy_b: int,
    *,
    technique_filter: Optional[TransitionTechnique],
    max_bpm_pct: float,
    allow_half_double: bool,
    energy_direction: str,
    min_score: float,
) -> Optional[tuple[float, float, float]]:
    """Zero-allocation numeric scorer mirroring ``score_transition_pair``."""
    energy_delta = energy_b - energy_a
    if energy_direction == "build" and energy_delta < 0:
        return None
    if energy_direction == "cooldown" and energy_delta > 0:
        return None
    if energy_direction == "peak" and energy_b < 7:
        return None

    h_score = _transition_bucket_harmonic(cam_a, cam_b)
    bpm_score, _, bpm_pct, bpm_rel = _transition_score_bpm(bpm_a, bpm_b)
    if bpm_rel in ("half_time", "double_time"):
        if not allow_half_double:
            return None
    elif bpm_pct is not None and bpm_pct > max_bpm_pct + 1e-6:
        return None

    weighted = 0.55 * h_score + 0.45 * bpm_score
    min_dim = min(h_score, bpm_score)
    overall = min(weighted, min_dim + 30.0) if min_dim < 40.0 else weighted
    overall = round(max(0.0, min(100.0, overall)), 1)
    if overall < min_score:
        return None

    if technique_filter is not None:
        tech, _ = _classify_transition_technique(cam_a, cam_b, bpm_rel, h_score)
        if tech != technique_filter:
            return None

    return (overall, h_score, bpm_score)


def _passes_transition_energy(energy_a: int, energy_b: int, energy_direction: str) -> bool:
    if energy_direction == "any":
        return True
    if energy_direction == "build":
        return energy_b >= energy_a
    if energy_direction == "cooldown":
        return energy_b <= energy_a
    if energy_direction == "peak":
        return energy_b >= 7
    return True


def _passes_transition_bpm(
    cand: TransitionCandidate,
    *,
    max_bpm_pct: float,
    allow_half_double: bool,
) -> bool:
    if cand.bpm_relation in ("half_time", "double_time"):
        return allow_half_double
    if cand.bpm_delta_pct is not None and cand.bpm_delta_pct > max_bpm_pct + 1e-6:
        return False
    return True


def find_transitions(
    library: Library,
    *,
    seed_track_id: Optional[str] = None,
    playlist_path: Optional[str] = None,
    technique_filter: Optional[TransitionTechnique] = None,
    min_score: float = 70.0,
    max_bpm_pct: float = 8.0,
    allow_half_double: bool = True,
    energy_direction: str = "any",
    limit: int = 60,
    max_pairs: int = 120_000,
) -> list[TransitionCandidate]:
    """Scan a library or playlist in O(limit) memory to find ranked directed Deck A -> Deck B transitions."""
    if limit <= 0:
        return []

    ed = (energy_direction or "any").strip().lower()
    if ed not in _VALID_ENERGY_DIRECTIONS:
        raise ValueError(
            f"Unknown energy_direction {energy_direction!r}; expected one of {sorted(_VALID_ENERGY_DIRECTIONS)}."
        )

    if isinstance(technique_filter, str):
        technique_filter = TransitionTechnique(technique_filter)

    pool = _extract_pool_tracks(library, playlist_path)
    if not pool:
        return []

    n_pool = len(pool)
    pool_tids = [t.track_id for t in pool]
    pool_bpms = [_effective_bpm(t) for t in pool]
    pool_cams = [parse_camelot(t.musical_key) for t in pool]
    pool_energies = [estimate_track_energy(t) for t in pool]

    heap_cap = max(limit * 4, limit + 120)
    top_heap = _TopKPairHeap(heap_cap)

    if seed_track_id is not None:
        seed = library.tracks.get(seed_track_id)
        if seed is None:
            raise ValueError(f"Seed track not found in library: {seed_track_id!r}")
        seed_idx: Optional[int] = None
        for idx, tid in enumerate(pool_tids):
            if tid == seed_track_id:
                seed_idx = idx
                break
        s_bpm = pool_bpms[seed_idx] if seed_idx is not None else _effective_bpm(seed)
        s_cam = pool_cams[seed_idx] if seed_idx is not None else parse_camelot(seed.musical_key)
        s_energy = pool_energies[seed_idx] if seed_idx is not None else estimate_track_energy(seed)

        for j, other in enumerate(pool):
            if other.track_id == seed.track_id:
                continue
            scored = _fast_transition_score(
                s_bpm,
                s_cam,
                s_energy,
                pool_bpms[j],
                pool_cams[j],
                pool_energies[j],
                technique_filter=technique_filter,
                max_bpm_pct=max_bpm_pct,
                allow_half_double=allow_half_double,
                energy_direction=ed,
                min_score=min_score,
            )
            if scored is not None:
                top_heap.push(scored, -1 if seed_idx is None else seed_idx, j)

        winners: list[TransitionCandidate] = []
        for idx_a, idx_b in top_heap.pairs():
            ta = seed if idx_a < 0 else pool[idx_a]
            tb = pool[idx_b]
            cand = score_transition_pair(ta, tb)
            if cand.overall_score < min_score:
                continue
            if technique_filter is not None and cand.technique != technique_filter:
                continue
            if not _passes_transition_bpm(cand, max_bpm_pct=max_bpm_pct, allow_half_double=allow_half_double):
                continue
            if not _passes_transition_energy(cand.energy_a, cand.energy_b, ed):
                continue
            winners.append(cand)
        winners.sort(
            key=lambda c: (
                -c.overall_score,
                -c.harmonic_score,
                -c.bpm_score,
                c.from_title.lower(),
                c.to_title.lower(),
                c.from_track_id,
                c.to_track_id,
            )
        )
        return winners[:limit]

    # All-pairs directed scan grouped into Camelot buckets sorted by BPM
    with_bpm_buckets: dict[Optional[tuple[int, str]], list[int]] = {}
    without_bpm_indices: list[int] = []
    for idx in range(n_pool):
        if pool_bpms[idx] is not None:
            with_bpm_buckets.setdefault(pool_cams[idx], []).append(idx)
        else:
            without_bpm_indices.append(idx)

    bucket_bpms: dict[Optional[tuple[int, str]], list[float]] = {}
    for b_key, idx_list in with_bpm_buckets.items():
        idx_list.sort(key=lambda i: (pool_bpms[i] or 0.0, pool_tids[i]))
        bucket_bpms[b_key] = [float(pool_bpms[i] or 0.0) for i in idx_list]

    bucket_keys = sorted(with_bpm_buckets.keys(), key=_bucket_sort_key)
    directed_buckets: list[tuple[float, Optional[tuple[int, str]], Optional[tuple[int, str]]]] = []
    for ka in bucket_keys:
        for kb in bucket_keys:
            h_val = _transition_bucket_harmonic(ka, kb)
            bucket_upper = 0.55 * h_val + 45.0
            if bucket_upper < min_score:
                continue
            if technique_filter is not None:
                direct_tech, _ = _classify_transition_technique(ka, kb, "exact", h_val)
                matches_direct = direct_tech == technique_filter
                matches_hd = (
                    technique_filter == TransitionTechnique.HALF_DOUBLE_BRIDGE
                    and allow_half_double
                    and h_val >= 70.0
                )
                if not matches_direct and not matches_hd:
                    continue
            directed_buckets.append((h_val, ka, kb))

    directed_buckets.sort(key=lambda item: (-item[0], _bucket_sort_key(item[1]), _bucket_sort_key(item[2])))
    pct_frac = max(0.0, float(max_bpm_pct)) / 100.0
    pairs_checked = 0

    for h_val, ka, kb in directed_buckets:
        if pairs_checked >= max_pairs:
            break
        bucket_upper = 0.55 * h_val + 45.0
        if top_heap.is_full() and bucket_upper < top_heap.min_overall_score():
            continue

        list_a = with_bpm_buckets[ka]
        bpms_a = bucket_bpms[ka]
        list_b = with_bpm_buckets[kb]
        bpms_b = bucket_bpms[kb]

        for i, idx_a in enumerate(list_a):
            if pairs_checked >= max_pairs:
                break
            ba = bpms_a[i]
            eff_pct = pct_frac
            if top_heap.is_full():
                req_bpm = (top_heap.min_overall_score() - 0.55 * h_val) / 0.45
                if req_bpm > 85.0:
                    eff_pct = min(pct_frac, 0.03)
                elif req_bpm > 65.0:
                    eff_pct = min(pct_frac, 0.06)

            ranges: list[tuple[int, int]] = [
                (
                    bisect_left(bpms_b, ba * max(0.0, 1.0 - eff_pct - 1e-6)),
                    bisect_right(bpms_b, ba * (1.0 + eff_pct + 1e-6)),
                )
            ]
            if allow_half_double:
                for mult in (0.5, 2.0):
                    center = ba * mult
                    ranges.append(
                        (
                            bisect_left(bpms_b, center * (1.0 - 0.041)),
                            bisect_right(bpms_b, center * (1.0 + 0.041)),
                        )
                    )

            ea = pool_energies[idx_a]
            for lo, hi in _merge_index_ranges(ranges):
                for j in range(lo, hi):
                    idx_b = list_b[j]
                    if idx_b == idx_a:
                        continue
                    pairs_checked += 1
                    eb = pool_energies[idx_b]
                    if not _passes_transition_energy(ea, eb, ed):
                        if pairs_checked >= max_pairs:
                            break
                        continue
                    scored = _fast_transition_score(
                        ba,
                        ka,
                        ea,
                        bpms_b[j],
                        kb,
                        eb,
                        technique_filter=technique_filter,
                        max_bpm_pct=max_bpm_pct,
                        allow_half_double=allow_half_double,
                        energy_direction=ed,
                        min_score=min_score,
                    )
                    if scored is not None:
                        top_heap.push(scored, idx_a, idx_b)
                    if pairs_checked >= max_pairs:
                        break
                if pairs_checked >= max_pairs:
                    break

    if without_bpm_indices and min_score <= 80.0 and pairs_checked < max_pairs:
        all_with_bpm = [i for i in range(n_pool) if pool_bpms[i] is not None]
        for idx_a in without_bpm_indices:
            if pairs_checked >= max_pairs:
                break
            for idx_b in range(n_pool):
                if idx_b == idx_a:
                    continue
                pairs_checked += 1
                scored = _fast_transition_score(
                    pool_bpms[idx_a],
                    pool_cams[idx_a],
                    pool_energies[idx_a],
                    pool_bpms[idx_b],
                    pool_cams[idx_b],
                    pool_energies[idx_b],
                    technique_filter=technique_filter,
                    max_bpm_pct=max_bpm_pct,
                    allow_half_double=allow_half_double,
                    energy_direction=ed,
                    min_score=min_score,
                )
                if scored is not None:
                    top_heap.push(scored, idx_a, idx_b)
                if pairs_checked >= max_pairs:
                    break
        for idx_a in all_with_bpm:
            if pairs_checked >= max_pairs:
                break
            for idx_b in without_bpm_indices:
                pairs_checked += 1
                scored = _fast_transition_score(
                    pool_bpms[idx_a],
                    pool_cams[idx_a],
                    pool_energies[idx_a],
                    pool_bpms[idx_b],
                    pool_cams[idx_b],
                    pool_energies[idx_b],
                    technique_filter=technique_filter,
                    max_bpm_pct=max_bpm_pct,
                    allow_half_double=allow_half_double,
                    energy_direction=ed,
                    min_score=min_score,
                )
                if scored is not None:
                    top_heap.push(scored, idx_a, idx_b)
                if pairs_checked >= max_pairs:
                    break

    winners = []
    seen_directed: set[tuple[str, str]] = set()
    for idx_a, idx_b in top_heap.pairs():
        ta = pool[idx_a]
        tb = pool[idx_b]
        key = (ta.track_id, tb.track_id)
        if key in seen_directed:
            continue
        seen_directed.add(key)
        cand = score_transition_pair(ta, tb)
        if cand.overall_score < min_score:
            continue
        if technique_filter is not None and cand.technique != technique_filter:
            continue
        if not _passes_transition_bpm(cand, max_bpm_pct=max_bpm_pct, allow_half_double=allow_half_double):
            continue
        if not _passes_transition_energy(cand.energy_a, cand.energy_b, ed):
            continue
        winners.append(cand)

    winners.sort(
        key=lambda c: (
            -c.overall_score,
            -c.harmonic_score,
            -c.bpm_score,
            c.from_title.lower(),
            c.to_title.lower(),
            c.from_track_id,
            c.to_track_id,
        )
    )
    return winners[:limit]


def export_mashups_markdown(
    candidates: list[MashupCandidate],
    title: str = "Mashup Finder Report",
) -> str:
    """Render mashup candidates as a clean Markdown report table."""
    lines = [
        f"# {title}",
        "",
        f"- **Candidates Found:** {len(candidates)}",
        "",
    ]
    if not candidates:
        lines.append("_No mashup candidates matched the current filters._")
        return "\n".join(lines) + "\n"

    lines.extend([
        "| # | Score | Harmony | Deck A | Deck B | BPM Match | Key Shift | Bars | Anchors | Badges | Mix Tip |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ])
    for idx, c in enumerate(candidates, start=1):
        deck_a = f"{c.track_a_title} ({c.track_a_artist or '-'}) [{c.key_a or '?'}, {f'{c.bpm_a:.1f}' if c.bpm_a else '?'} BPM]"
        deck_b = f"{c.track_b_title} ({c.track_b_artist or '-'}) [{c.key_b or '?'}, {f'{c.bpm_b:.1f}' if c.bpm_b else '?'} BPM]"
        shift_str = f"{c.bpm_shift_pct:+.1f}%" if c.bpm_shift_pct is not None else "-"
        bpm_col = f"{c.bpm_ratio_label} ({shift_str})"
        key_col = (
            f"{c.key_shift_semitones:+d} st → {c.transposed_key_b}"
            + (" [Natural]" if c.natural_pitch_match else "")
            if c.key_shift_semitones != 0
            else f"0 st ({c.key_b or '-'})"
        )
        anchors = f"A {_format_ms(c.start_a_ms)} / B {_format_ms(c.start_b_ms)}"
        badges_str = ", ".join(c.badges) if c.badges else "-"
        lines.append(
            f"| {idx} | **{c.overall_score:.1f}** ({c.rating}) | {_escape_md(c.harmony_label)} | "
            f"{_escape_md(deck_a)} | {_escape_md(deck_b)} | {_escape_md(bpm_col)} | "
            f"{_escape_md(key_col)} | {c.phrase_bars} | {anchors} | "
            f"{_escape_md(badges_str)} | {_escape_md(c.mix_tip)} |"
        )
    return "\n".join(lines) + "\n"


def export_mashups_csv(candidates: list[MashupCandidate]) -> str:
    """Serialize mashup candidates to UTF-8 CSV text."""
    fieldnames = [
        "rank",
        "overall_score",
        "rating",
        "harmony_type",
        "harmony_label",
        "track_a_id",
        "track_a_title",
        "track_a_artist",
        "key_a",
        "bpm_a",
        "role_a",
        "track_b_id",
        "track_b_title",
        "track_b_artist",
        "key_b",
        "bpm_b",
        "effective_bpm_b",
        "bpm_ratio_label",
        "bpm_shift_pct",
        "key_shift_semitones",
        "transposed_key_b",
        "natural_pitch_match",
        "role_b",
        "harmonic_score",
        "bpm_score",
        "role_bonus",
        "start_a_ms",
        "start_b_ms",
        "phrase_bars",
        "badges",
        "mix_tip",
    ]
    buf = io.StringIO(newline="")
    writer = csv.DictWriter(buf, fieldnames=fieldnames, lineterminator="\n")
    writer.writeheader()
    for idx, c in enumerate(candidates, start=1):
        row = c.to_dict()
        row["rank"] = idx
        row["badges"] = "; ".join(c.badges)
        writer.writerow({k: row.get(k, "") for k in fieldnames})
    return buf.getvalue()


def export_transitions_markdown(
    candidates: list[TransitionCandidate],
    title: str = "Transition Finder Report",
) -> str:
    """Render transition candidates as a clean Markdown report table."""
    lines = [
        f"# {title}",
        "",
        f"- **Transitions Found:** {len(candidates)}",
        "",
    ]
    if not candidates:
        lines.append("_No transition candidates matched the current filters._")
        return "\n".join(lines) + "\n"

    lines.extend([
        "| # | Score | Technique | Camelot Move | From (Deck A) | To (Deck B) | BPM Delta | Energy | Mix Out → Mix In | Overlap | Type | Mix Tip |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ])
    for idx, c in enumerate(candidates, start=1):
        from_col = f"{c.from_title} ({c.from_artist or '-'}) [{f'{c.bpm_a:.1f}' if c.bpm_a else '?'} BPM]"
        to_col = f"{c.to_title} ({c.to_artist or '-'}) [{f'{c.bpm_b:.1f}' if c.bpm_b else '?'} BPM]"
        if c.bpm_delta is not None and c.bpm_delta_pct is not None:
            bpm_col = f"{c.bpm_delta:+.1f} ({c.bpm_delta_pct:.1f}%, {c.bpm_relation})"
        else:
            bpm_col = c.bpm_relation
        energy_col = f"{c.energy_a}→{c.energy_b} ({c.energy_delta:+d})"
        cue_col = f"{_format_ms(c.mix_out_a_ms)} → {_format_ms(c.mix_in_b_ms)}"
        overlap_col = f"{c.overlap_sec:.1f}s ({c.recommended_bars} bars)"
        lines.append(
            f"| {idx} | **{c.overall_score:.1f}** ({c.rating}) | {_escape_md(c.technique_label)} | "
            f"{_escape_md(c.camelot_move)} | {_escape_md(from_col)} | {_escape_md(to_col)} | "
            f"{_escape_md(bpm_col)} | {energy_col} | {cue_col} | {overlap_col} | "
            f"`{c.transition_type.value}` | {_escape_md(c.mix_tip)} |"
        )
    return "\n".join(lines) + "\n"


def export_transitions_csv(candidates: list[TransitionCandidate]) -> str:
    """Serialize transition candidates to UTF-8 CSV text."""
    fieldnames = [
        "rank",
        "overall_score",
        "rating",
        "technique",
        "technique_label",
        "camelot_move",
        "from_track_id",
        "from_title",
        "from_artist",
        "key_a",
        "bpm_a",
        "energy_a",
        "to_track_id",
        "to_title",
        "to_artist",
        "key_b",
        "bpm_b",
        "energy_b",
        "energy_delta",
        "bpm_delta",
        "bpm_delta_pct",
        "bpm_relation",
        "harmonic_score",
        "bpm_score",
        "mix_out_a_ms",
        "mix_in_b_ms",
        "overlap_sec",
        "recommended_bars",
        "transition_type",
        "mix_tip",
    ]
    buf = io.StringIO(newline="")
    writer = csv.DictWriter(buf, fieldnames=fieldnames, lineterminator="\n")
    writer.writeheader()
    for idx, c in enumerate(candidates, start=1):
        row = c.to_dict()
        row["rank"] = idx
        writer.writerow({k: row.get(k, "") for k in fieldnames})
    return buf.getvalue()
