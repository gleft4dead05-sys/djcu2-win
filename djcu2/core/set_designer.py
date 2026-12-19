"""DJ Set Designer: harmonic/BPM transition scoring, energy curves, auto-ordering, and exports."""

from __future__ import annotations

import copy
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
import html
import json
import math
from pathlib import Path
import re
from typing import Any, Callable, Optional, TYPE_CHECKING

from djcu2.core.model import (
    CuePoint,
    CueType,
    FormatId,
    Library,
    PlaylistNode,
    RGBColor,
    Track,
)

if TYPE_CHECKING:
    from djcu2.core.model import ConversionReport
from djcu2.core.translate import normalize_key

_CAMELOT_RE = re.compile(r"^(1[0-2]|[1-9])([AB])$")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class EnergyCurvePreset(str, Enum):
    """Preset energy arc shapes for DJ set planning."""

    WARMUP_PEAK_COOLDOWN = "warmup_peak_cooldown"
    GRADUAL_BUILD = "gradual_build"
    STEADY_PEAK = "steady_peak"
    ROLLERCOASTER = "rollercoaster"
    CHILL_LOUNGE = "chill_lounge"


class TransitionType(str, Enum):
    """Supported DJ transition styles between consecutive tracks."""

    BLEND = "blend"
    EQ_SWAP = "eq_swap"
    DROP_SWAP = "drop_swap"
    CUT = "cut"
    ECHO_OUT = "echo_out"
    LOOP_MIX = "loop_mix"


@dataclass
class TransitionScore:
    """Compatibility and transition quality breakdown between two consecutive tracks."""

    harmonic_score: float
    harmonic_label: str
    bpm_score: float
    bpm_delta: Optional[float]
    bpm_delta_pct: Optional[float]
    bpm_relation: str
    energy_delta: Optional[int]
    overall_score: float
    rating: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize TransitionScore into JSON-friendly dict."""
        return asdict(self)


@dataclass
class SetEntry:
    """Single ordered slot within a DJSet."""

    track_id: str
    mix_in_ms: Optional[float] = None
    mix_out_ms: Optional[float] = None
    overlap_sec: float = 16.0
    transition_type: TransitionType = TransitionType.BLEND
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serialize SetEntry to a JSON-friendly dict."""
        return {
            "track_id": self.track_id,
            "mix_in_ms": self.mix_in_ms,
            "mix_out_ms": self.mix_out_ms,
            "overlap_sec": float(self.overlap_sec),
            "transition_type": self.transition_type.value,
            "notes": self.notes,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SetEntry":
        """Deserialize SetEntry from a dict."""
        raw_t = data.get("transition_type", TransitionType.BLEND.value)
        try:
            t_type = TransitionType(str(raw_t))
        except ValueError:
            t_type = TransitionType.BLEND
        mix_in = data.get("mix_in_ms")
        mix_out = data.get("mix_out_ms")
        return cls(
            track_id=str(data.get("track_id", "")),
            mix_in_ms=float(mix_in) if mix_in is not None else None,
            mix_out_ms=float(mix_out) if mix_out is not None else None,
            overlap_sec=float(data.get("overlap_sec", 16.0)),
            transition_type=t_type,
            notes=str(data.get("notes", "")),
        )


@dataclass
class DJSet:
    """Persistent DJ setlist with energy preset, mix points, and JSON serialization."""

    name: str = "Untitled Set"
    description: str = ""
    energy_preset: EnergyCurvePreset = EnergyCurvePreset.WARMUP_PEAK_COOLDOWN
    entries: list[SetEntry] = field(default_factory=list)
    created_at: str = field(default_factory=_utc_now_iso)
    updated_at: str = field(default_factory=_utc_now_iso)
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Serialize DJSet into a JSON-friendly dictionary."""
        return {
            "version": 1,
            "name": self.name,
            "description": self.description,
            "energy_preset": self.energy_preset.value,
            "entries": [entry.to_dict() for entry in self.entries],
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "extra": copy.deepcopy(self.extra),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "DJSet":
        """Reconstruct a DJSet from a parsed dictionary."""
        raw_preset = data.get("energy_preset", EnergyCurvePreset.WARMUP_PEAK_COOLDOWN.value)
        try:
            preset = EnergyCurvePreset(str(raw_preset))
        except ValueError:
            preset = EnergyCurvePreset.WARMUP_PEAK_COOLDOWN
        entries = [
            SetEntry.from_dict(item)
            for item in (data.get("entries") or [])
            if isinstance(item, dict)
        ]
        now = _utc_now_iso()
        return cls(
            name=str(data.get("name", "Untitled Set")),
            description=str(data.get("description", "")),
            energy_preset=preset,
            entries=entries,
            created_at=str(data.get("created_at") or now),
            updated_at=str(data.get("updated_at") or now),
            extra=dict(data.get("extra") or {}),
        )

    def save_json(self, path: str | Path) -> Path:
        """Save the DJSet as UTF-8 JSON (.djset.json) and return the written Path."""
        out = Path(path)
        out.parent.mkdir(parents=True, exist_ok=True)
        if not self.created_at:
            self.created_at = _utc_now_iso()
        if not self.updated_at:
            self.updated_at = self.created_at
        out.write_text(json.dumps(self.to_dict(), indent=2), encoding="utf-8")
        return out

    @classmethod
    def load_json(cls, path: str | Path) -> "DJSet":
        """Load a DJSet from a JSON file."""
        raw = Path(path).read_text(encoding="utf-8")
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError(f"Expected JSON object in set file: {path}")
        return cls.from_dict(data)


@dataclass
class SetAnalysis:
    """Computed metrics, curves, transition scores, and warnings for a DJSet."""

    transitions: list[TransitionScore]
    average_score: float
    estimated_duration_ms: float
    min_bpm: Optional[float]
    max_bpm: Optional[float]
    avg_bpm: Optional[float]
    energy_points: list[int]
    target_energy_curve: list[float]
    bpm_points: list[Optional[float]]
    key_points: list[str]
    warnings: list[str]

    def to_dict(self) -> dict[str, Any]:
        """Serialize SetAnalysis into JSON-friendly dictionary."""
        return {
            "transitions": [t.to_dict() for t in self.transitions],
            "average_score": self.average_score,
            "estimated_duration_ms": self.estimated_duration_ms,
            "min_bpm": self.min_bpm,
            "max_bpm": self.max_bpm,
            "avg_bpm": self.avg_bpm,
            "energy_points": list(self.energy_points),
            "target_energy_curve": list(self.target_energy_curve),
            "bpm_points": list(self.bpm_points),
            "key_points": list(self.key_points),
            "warnings": list(self.warnings),
        }


def parse_camelot(raw_key: str) -> Optional[tuple[int, str]]:
    """Parse any supported key notation into a Camelot (number 1..12, letter 'A'|'B') tuple."""
    if not raw_key or not raw_key.strip():
        return None
    norm = normalize_key(raw_key, "camelot").strip().upper()
    match = _CAMELOT_RE.match(norm)
    if not match:
        return None
    return int(match.group(1)), match.group(2)


def _effective_bpm(track: Track) -> Optional[float]:
    if track.bpm is not None and track.bpm > 0:
        return float(track.bpm)
    if track.beatgrid and track.beatgrid.primary_bpm and track.beatgrid.primary_bpm > 0:
        return float(track.beatgrid.primary_bpm)
    return None


def estimate_track_energy(track: Track) -> int:
    """Return track energy on a 1..10 scale using track.energy or a deterministic BPM/genre heuristic."""
    if track.energy is not None:
        return max(1, min(10, int(track.energy)))

    bpm = _effective_bpm(track)
    if bpm is None:
        score = 5
    elif bpm < 95.0:
        score = 4
    elif bpm < 113.0:
        score = 5
    elif bpm < 123.0:
        score = 6
    elif bpm < 129.0:
        score = 7
    elif bpm < 137.0:
        score = 8
    else:
        score = 9

    genre_text = f"{track.genre} {track.grouping}".lower()
    chill_tokens = ("chill", "lounge", "ambient", "downtempo", "lo-fi", "lofi", "dub", "balearic")
    deep_tokens = ("deep", "liquid", "soulful", "organic", "minimal")
    high_tokens = ("hard", "industrial", "neuro", "acid", "rave", "psy", "drum & bass", "dnb", "jungle", "peak")

    if any(tok in genre_text for tok in chill_tokens):
        score -= 2
    elif any(tok in genre_text for tok in deep_tokens):
        score -= 1

    if any(tok in genre_text for tok in high_tokens):
        score += 1

    return max(1, min(10, score))


def target_energy_curve(count: int, preset: EnergyCurvePreset) -> list[float]:
    """Generate a target energy trajectory (values 1.0..10.0) for `count` slots."""
    if count <= 0:
        return []
    if count == 1:
        single_defaults = {
            EnergyCurvePreset.WARMUP_PEAK_COOLDOWN: 6.0,
            EnergyCurvePreset.GRADUAL_BUILD: 6.0,
            EnergyCurvePreset.STEADY_PEAK: 8.5,
            EnergyCurvePreset.ROLLERCOASTER: 7.0,
            EnergyCurvePreset.CHILL_LOUNGE: 4.0,
        }
        return [single_defaults[preset]]

    points: list[float] = []
    for i in range(count):
        t = i / (count - 1)
        if preset == EnergyCurvePreset.WARMUP_PEAK_COOLDOWN:
            peak_t = 0.68
            if t <= peak_t:
                val = 5.0 + 4.0 * math.sin((t / peak_t) * (math.pi / 2.0))
            else:
                frac = (t - peak_t) / (1.0 - peak_t)
                val = 9.0 - 3.0 * (0.5 - 0.5 * math.cos(frac * math.pi))
        elif preset == EnergyCurvePreset.GRADUAL_BUILD:
            val = 4.5 + 5.0 * t
        elif preset == EnergyCurvePreset.STEADY_PEAK:
            val = 8.3 + 0.5 * math.sin(math.pi * t)
        elif preset == EnergyCurvePreset.ROLLERCOASTER:
            val = 7.0 + 2.0 * math.sin(2.5 * math.pi * t - math.pi / 6.0)
        elif preset == EnergyCurvePreset.CHILL_LOUNGE:
            val = 3.5 + 1.2 * math.sin(math.pi * t)
        else:
            val = 6.5
        clamped = max(1.0, min(10.0, round(val, 2)))
        points.append(clamped)
    return points


def default_mix_points(track: Track) -> tuple[Optional[float], Optional[float]]:
    """Infer sensible default (mix_in_ms, mix_out_ms) from track cues, beatgrid, and duration."""
    cues = sorted(track.cues, key=lambda c: c.position_ms)

    mix_in_ms: Optional[float] = None
    in_keywords = ("mix in", "mix-in", "intro", "start", "downbeat", "kick in")
    for cue in cues:
        name_l = cue.name.lower()
        if cue.cue_type in (CueType.LOAD, CueType.FADE_IN) or any(k in name_l for k in in_keywords):
            mix_in_ms = float(cue.position_ms)
            break

    if mix_in_ms is None:
        hot_cues = [c for c in cues if c.cue_type == CueType.HOT_CUE]
        slot0 = [c for c in hot_cues if c.slot == 0]
        if slot0:
            mix_in_ms = float(slot0[0].position_ms)
        elif hot_cues:
            mix_in_ms = float(hot_cues[0].position_ms)
        elif track.beatgrid and track.beatgrid.first_beat_ms is not None:
            mix_in_ms = float(track.beatgrid.first_beat_ms)
        elif track.duration_ms is not None and track.duration_ms > 0:
            mix_in_ms = 0.0

    mix_out_ms: Optional[float] = None
    out_keywords = ("mix out", "mix-out", "fade out", "outro")
    for cue in cues:
        name_l = cue.name.lower()
        if cue.cue_type == CueType.FADE_OUT or any(k in name_l for k in out_keywords):
            mix_out_ms = float(cue.position_ms)
            break

    duration = float(track.duration_ms) if (track.duration_ms is not None and track.duration_ms > 0) else None
    if mix_out_ms is None and duration is not None:
        late_mem = [
            c for c in cues
            if c.cue_type == CueType.MEMORY_CUE and c.position_ms >= duration * 0.5
        ]
        if late_mem:
            mix_out_ms = float(late_mem[-1].position_ms)
        else:
            late_loops = [
                c for c in cues
                if (c.cue_type == CueType.LOOP or c.is_loop) and c.position_ms >= duration * 0.6
            ]
            if late_loops:
                mix_out_ms = float(late_loops[-1].position_ms)
            else:
                tail = 32000.0 if duration > 64000.0 else duration * 0.25
                mix_out_ms = round(max(mix_in_ms or 0.0, duration - tail), 1)

    if mix_in_ms is not None and mix_out_ms is not None and mix_out_ms < mix_in_ms:
        mix_out_ms = duration if duration is not None else mix_in_ms

    return mix_in_ms, mix_out_ms


def _score_harmonic(key_a: str, key_b: str) -> tuple[float, str]:
    cam_a = parse_camelot(key_a)
    cam_b = parse_camelot(key_b)
    if cam_a is None or cam_b is None:
        return 50.0, "Unknown Key"

    num_a, let_a = cam_a
    num_b, let_b = cam_b
    diff = (num_b - num_a) % 12
    same_letter = let_a == let_b

    if diff == 0 and same_letter:
        return 100.0, "Same Key"
    if diff in (1, 11) and same_letter:
        return 95.0, "Adjacent (±1)"
    if diff == 0 and not same_letter:
        return 92.0, "Relative Major/Minor"
    if diff == 2 and same_letter:
        return 82.0, "Energy Boost (+2)"
    if diff in (1, 11) and not same_letter:
        return 75.0, "Diagonal (±1)"
    if diff == 7 and same_letter:
        return 70.0, "Semitone Lift (+7)"
    if diff in (5, 10) and same_letter:
        return 30.0, "Key Clash"
    return 25.0, "Key Clash"


def _score_bpm(bpm_a: Optional[float], bpm_b: Optional[float]) -> tuple[float, Optional[float], Optional[float], str]:
    if bpm_a is None or bpm_b is None or bpm_a <= 0 or bpm_b <= 0:
        return 50.0, None, None, "unknown"

    delta = round(bpm_b - bpm_a, 2)
    pct = abs(bpm_b - bpm_a) / bpm_a * 100.0
    pct_rounded = round(pct, 2)

    if pct <= 3.0:
        rel = "exact" if pct < 0.5 else "smooth"
        return 100.0, delta, pct_rounded, rel
    if pct <= 6.0:
        return 85.0, delta, pct_rounded, "moderate"
    if pct <= 10.0:
        return 65.0, delta, pct_rounded, "stretch"

    half_pct = abs(bpm_b - (bpm_a * 0.5)) / (bpm_a * 0.5) * 100.0
    if half_pct <= 4.0:
        return 80.0, delta, pct_rounded, "half_time"

    double_pct = abs(bpm_b - (bpm_a * 2.0)) / (bpm_a * 2.0) * 100.0
    if double_pct <= 4.0:
        return 80.0, delta, pct_rounded, "double_time"

    scaled = max(0.0, round(60.0 - (pct - 10.0) * 1.5, 1))
    return scaled, delta, pct_rounded, "large_jump"


def _rating_for_score(overall: float) -> str:
    if overall >= 80.0:
        return "excellent"
    if overall >= 60.0:
        return "good"
    if overall >= 40.0:
        return "caution"
    return "clash"


def score_transition(track_a: Track, track_b: Track) -> TransitionScore:
    """Compute harmonic, BPM, energy, and overall transition score from track_a into track_b."""
    h_score, h_label = _score_harmonic(track_a.musical_key, track_b.musical_key)
    bpm_score, bpm_delta, bpm_pct, bpm_rel = _score_bpm(
        _effective_bpm(track_a),
        _effective_bpm(track_b),
    )
    e_a = estimate_track_energy(track_a)
    e_b = estimate_track_energy(track_b)
    energy_delta = e_b - e_a

    weighted = 0.55 * h_score + 0.45 * bpm_score
    min_dim = min(h_score, bpm_score)
    if min_dim < 40.0:
        overall = min(weighted, min_dim + 30.0)
    else:
        overall = weighted
    overall = round(max(0.0, min(100.0, overall)), 1)

    return TransitionScore(
        harmonic_score=h_score,
        harmonic_label=h_label,
        bpm_score=bpm_score,
        bpm_delta=bpm_delta,
        bpm_delta_pct=bpm_pct,
        bpm_relation=bpm_rel,
        energy_delta=energy_delta,
        overall_score=overall,
        rating=_rating_for_score(overall),
    )


def analyze_set(dj_set: DJSet, library: Library) -> SetAnalysis:
    """Analyze a DJSet against a Library, returning transition scores, curves, and warnings."""
    entries = dj_set.entries
    n = len(entries)
    warnings: list[str] = []
    energy_points: list[int] = []
    bpm_points: list[Optional[float]] = []
    key_points: list[str] = []
    resolved_tracks: list[Optional[Track]] = []

    for idx, entry in enumerate(entries):
        track = library.tracks.get(entry.track_id)
        resolved_tracks.append(track)
        if track is None:
            warnings.append(f"Slot {idx + 1}: track_id {entry.track_id!r} not found in library.")
            energy_points.append(5)
            bpm_points.append(None)
            key_points.append("")
            continue
        energy_points.append(estimate_track_energy(track))
        bpm_points.append(_effective_bpm(track))
        key_points.append(normalize_key(track.musical_key, "camelot") if track.musical_key else "")

    transitions: list[TransitionScore] = []
    for i in range(max(0, n - 1)):
        ta = resolved_tracks[i]
        tb = resolved_tracks[i + 1]
        if ta is None or tb is None:
            score = TransitionScore(
                harmonic_score=0.0,
                harmonic_label="Missing Track",
                bpm_score=0.0,
                bpm_delta=None,
                bpm_delta_pct=None,
                bpm_relation="unknown",
                energy_delta=None,
                overall_score=0.0,
                rating="clash",
            )
        else:
            score = score_transition(ta, tb)
            if score.rating == "clash":
                warnings.append(
                    f"Transition {i + 1}->{i + 2} ({ta.title or ta.track_id} -> {tb.title or tb.track_id}): "
                    f"clash ({score.overall_score:.0f}%, {score.harmonic_label}, BPM {score.bpm_relation})."
                )
            elif score.bpm_relation == "large_jump" and score.bpm_delta_pct is not None:
                warnings.append(
                    f"Transition {i + 1}->{i + 2} ({ta.title or ta.track_id} -> {tb.title or tb.track_id}): "
                    f"large BPM jump ({score.bpm_delta_pct:.1f}%)."
                )
        transitions.append(score)

    estimated_duration_ms = 0.0
    for i, entry in enumerate(entries):
        track = resolved_tracks[i]
        duration = float(track.duration_ms) if (track and track.duration_ms and track.duration_ms > 0) else 0.0
        start = float(entry.mix_in_ms) if (entry.mix_in_ms is not None and entry.mix_in_ms >= 0) else 0.0
        if i < n - 1 and entry.mix_out_ms is not None and entry.mix_out_ms > start:
            end = min(float(entry.mix_out_ms), duration) if duration > 0 else float(entry.mix_out_ms)
            seg = max(0.0, end - start)
        else:
            end = duration if duration > 0 else (float(entry.mix_out_ms) if entry.mix_out_ms else 0.0)
            seg = max(0.0, end - start)
            if i < n - 1 and seg > 0:
                overlap_ms = min(max(0.0, float(entry.overlap_sec)) * 1000.0, seg * 0.5)
                seg -= overlap_ms
        estimated_duration_ms += seg

    valid_bpms = [b for b in bpm_points if b is not None and b > 0]
    min_bpm = min(valid_bpms) if valid_bpms else None
    max_bpm = max(valid_bpms) if valid_bpms else None
    avg_bpm = round(sum(valid_bpms) / len(valid_bpms), 2) if valid_bpms else None

    if transitions:
        average_score = round(sum(t.overall_score for t in transitions) / len(transitions), 1)
    elif n == 1:
        average_score = 100.0
    else:
        average_score = 0.0

    curve = target_energy_curve(n, dj_set.energy_preset)

    return SetAnalysis(
        transitions=transitions,
        average_score=average_score,
        estimated_duration_ms=round(estimated_duration_ms, 1),
        min_bpm=min_bpm,
        max_bpm=max_bpm,
        avg_bpm=avg_bpm,
        energy_points=energy_points,
        target_energy_curve=curve,
        bpm_points=bpm_points,
        key_points=key_points,
        warnings=warnings,
    )


def suggest_next_tracks(
    current_track: Track,
    candidates: list[Track],
    *,
    exclude_ids: Optional[set[str]] = None,
    target_energy: Optional[int] = None,
    limit: int = 10,
) -> list[tuple[Track, TransitionScore, float]]:
    """Rank candidate tracks to play next after current_track."""
    if limit <= 0:
        return []
    excluded = set(exclude_ids or set())
    excluded.add(current_track.track_id)

    ranked: list[tuple[Track, TransitionScore, float]] = []
    for cand in candidates:
        if cand.track_id in excluded:
            continue
        ts = score_transition(current_track, cand)
        if target_energy is not None:
            cand_e = estimate_track_energy(cand)
            e_fit = max(0.0, 100.0 - abs(cand_e - int(target_energy)) * 15.0)
            rank_score = round(0.80 * ts.overall_score + 0.20 * e_fit, 2)
        else:
            rank_score = round(ts.overall_score, 2)
        ranked.append((cand, ts, rank_score))

    ranked.sort(
        key=lambda item: (
            -item[2],
            -item[1].overall_score,
            -item[1].harmonic_score,
            item[0].title.lower(),
            item[0].track_id,
        )
    )
    return ranked[:limit]


def _estimated_net_track_ms(track: Track, default_overlap_sec: float) -> float:
    mix_in, mix_out = default_mix_points(track)
    if mix_in is not None and mix_out is not None and mix_out > mix_in:
        return mix_out - mix_in
    if track.duration_ms and track.duration_ms > 0:
        return max(30000.0, float(track.duration_ms) - max(0.0, default_overlap_sec) * 1000.0)
    return 240000.0


def _choose_transition_type(score: Optional[TransitionScore]) -> TransitionType:
    if score is None:
        return TransitionType.BLEND
    if score.bpm_relation == "large_jump":
        return TransitionType.ECHO_OUT if score.harmonic_score >= 60.0 else TransitionType.CUT
    if score.bpm_delta_pct is not None and score.bpm_delta_pct <= 3.0 and score.harmonic_score >= 80.0:
        return TransitionType.BLEND
    if score.bpm_relation in ("half_time", "double_time"):
        return TransitionType.DROP_SWAP
    return TransitionType.EQ_SWAP


def auto_order_set(
    tracks: list[Track],
    *,
    name: str = "Auto-Designed Set",
    preset: EnergyCurvePreset = EnergyCurvePreset.WARMUP_PEAK_COOLDOWN,
    start_track_id: Optional[str] = None,
    target_duration_min: Optional[float] = None,
    default_overlap_sec: float = 16.0,
) -> DJSet:
    """Order tracks via greedy harmonic/BPM/energy construction followed by 2-opt refinement."""
    if not tracks:
        return DJSet(name=name, energy_preset=preset, entries=[])

    # Deduplicate by track_id preserving order
    unique_tracks: list[Track] = []
    seen_ids: set[str] = set()
    for t in tracks:
        if t.track_id not in seen_ids:
            seen_ids.add(t.track_id)
            unique_tracks.append(t)

    energies: dict[str, int] = {t.track_id: estimate_track_energy(t) for t in unique_tracks}
    score_cache: dict[tuple[str, str], TransitionScore] = {}

    def get_score(a: Track, b: Track) -> TransitionScore:
        key = (a.track_id, b.track_id)
        cached = score_cache.get(key)
        if cached is None:
            cached = score_transition(a, b)
            score_cache[key] = cached
        return cached

    # Determine target slot count when target_duration_min is specified
    target_count = len(unique_tracks)
    target_ms: Optional[float] = None
    if target_duration_min is not None and target_duration_min > 0:
        target_ms = float(target_duration_min) * 60000.0
        avg_net = sum(_estimated_net_track_ms(t, default_overlap_sec) for t in unique_tracks) / len(unique_tracks)
        est_count = max(1, min(len(unique_tracks), int(round(target_ms / max(30000.0, avg_net)))))
        target_count = est_count

    curve = target_energy_curve(target_count, preset)

    # Pick starting track
    fixed_start = False
    start_track: Optional[Track] = None
    if start_track_id:
        for t in unique_tracks:
            if t.track_id == start_track_id:
                start_track = t
                fixed_start = True
                break

    if start_track is None:
        target_e0 = curve[0]
        start_track = min(
            unique_tracks,
            key=lambda t: (
                abs(energies[t.track_id] - target_e0),
                -(_effective_bpm(t) or 0.0) if preset == EnergyCurvePreset.STEADY_PEAK else (_effective_bpm(t) or 999.0),
                t.track_id,
            ),
        )

    ordered: list[Track] = [start_track]
    used_ids: set[str] = {start_track.track_id}
    remaining: list[Track] = [t for t in unique_tracks if t.track_id not in used_ids]

    # Greedy construction
    while remaining and len(ordered) < target_count:
        slot_idx = len(ordered)
        target_e = curve[slot_idx]
        curr = ordered[-1]

        best_cand = max(
            remaining,
            key=lambda c: (
                0.78 * get_score(curr, c).overall_score
                + 0.22 * max(0.0, 100.0 - abs(energies[c.track_id] - target_e) * 15.0),
                -abs(energies[c.track_id] - target_e),
                c.track_id,
            ),
        )
        ordered.append(best_cand)
        used_ids.add(best_cand.track_id)
        remaining.remove(best_cand)

    # Fine-tune length against target_duration_min if duration budget allows/needs adjustment
    if target_ms is not None and len(unique_tracks) > 1:
        def _calc_order_ms(seq: list[Track]) -> float:
            total = 0.0
            for idx, tr in enumerate(seq):
                if idx < len(seq) - 1:
                    total += _estimated_net_track_ms(tr, default_overlap_sec)
                else:
                    total += float(tr.duration_ms) if (tr.duration_ms and tr.duration_ms > 0) else _estimated_net_track_ms(tr, default_overlap_sec)
            return total

        cur_ms = _calc_order_ms(ordered)
        while remaining and cur_ms < target_ms * 0.90:
            curr = ordered[-1]
            nxt = max(remaining, key=lambda c: (get_score(curr, c).overall_score, c.track_id))
            candidate_ms = _calc_order_ms(ordered + [nxt])
            if abs(candidate_ms - target_ms) <= abs(cur_ms - target_ms):
                ordered.append(nxt)
                remaining.remove(nxt)
                cur_ms = candidate_ms
            else:
                break
        while len(ordered) > 1 and cur_ms > target_ms * 1.15:
            trimmed_ms = _calc_order_ms(ordered[:-1])
            if abs(trimmed_ms - target_ms) < abs(cur_ms - target_ms):
                ordered.pop()
                cur_ms = trimmed_ms
            else:
                break
        curve = target_energy_curve(len(ordered), preset)

    # 2-opt refinement
    n = len(ordered)
    if n >= 3:
        start_i = 1 if fixed_start else 0

        def objective(seq: list[Track]) -> float:
            trans_sum = sum(get_score(seq[k], seq[k + 1]).overall_score for k in range(n - 1))
            avg_trans = trans_sum / (n - 1)
            e_fit_sum = sum(max(0.0, 100.0 - abs(energies[seq[k].track_id] - curve[k]) * 12.0) for k in range(n))
            avg_e_fit = e_fit_sum / n
            return avg_trans + 0.25 * avg_e_fit

        best_obj = objective(ordered)
        improved = True
        passes = 0
        while improved and passes < 50:
            improved = False
            passes += 1
            for i in range(start_i, n - 1):
                for j in range(i + 1, n):
                    candidate = ordered[:i] + list(reversed(ordered[i : j + 1])) + ordered[j + 1 :]
                    cand_obj = objective(candidate)
                    if cand_obj > best_obj + 1e-6:
                        ordered = candidate
                        best_obj = cand_obj
                        improved = True

    entries: list[SetEntry] = []
    for idx, tr in enumerate(ordered):
        mix_in_ms, mix_out_ms = default_mix_points(tr)
        next_score = get_score(tr, ordered[idx + 1]) if idx < len(ordered) - 1 else None
        t_type = _choose_transition_type(next_score)
        entries.append(
            SetEntry(
                track_id=tr.track_id,
                mix_in_ms=mix_in_ms,
                mix_out_ms=mix_out_ms,
                overlap_sec=float(default_overlap_sec),
                transition_type=t_type,
                notes="",
            )
        )

    return DJSet(
        name=name,
        description=f"Auto-designed {preset.value} set ({len(entries)} tracks)",
        energy_preset=preset,
        entries=entries,
    )


def list_library_playlists(library: Library) -> list[tuple[str, int]]:
    """Return all leaf playlists in ``library`` as ``(playlist_path, valid_track_count)`` pairs."""
    result: list[tuple[str, int]] = []
    for path, node in library.root_playlist.iter_playlists():
        valid_count = sum(1 for tid in node.track_ids if tid in library.tracks)
        result.append((path, valid_count))
    return result


def resolve_playlist(library: Library, playlist_path: str) -> tuple[str, PlaylistNode]:
    """Resolve a playlist path or leaf name inside ``library.root_playlist``."""
    target = (playlist_path or "").strip()
    if not target:
        raise ValueError("Playlist path must not be empty.")

    all_playlists = list(library.root_playlist.iter_playlists())
    # 1) Exact slash-path match
    for path, node in all_playlists:
        if path == target:
            return path, node
    # 2) Case-insensitive slash-path match
    target_lower = target.lower()
    for path, node in all_playlists:
        if path.lower() == target_lower:
            return path, node
    # 3) Exact or case-insensitive leaf name match
    for path, node in all_playlists:
        if node.name == target:
            return path, node
    for path, node in all_playlists:
        if node.name.lower() == target_lower:
            return path, node

    raise ValueError(f"Playlist not found: {playlist_path!r}")


def _extract_unique_playlist_tracks(library: Library, node: PlaylistNode) -> list[Track]:
    tracks: list[Track] = []
    seen: set[str] = set()
    for tid in node.track_ids:
        tr = library.tracks.get(tid)
        if tr is not None and tid not in seen:
            seen.add(tid)
            tracks.append(tr)
    return tracks


def load_set_from_playlist(
    library: Library,
    playlist_path: str,
    *,
    name: Optional[str] = None,
    preset: EnergyCurvePreset = EnergyCurvePreset.WARMUP_PEAK_COOLDOWN,
    default_overlap_sec: float = 16.0,
) -> DJSet:
    """Load an existing playlist into a DJSet keeping its original track order."""
    resolved_path, node = resolve_playlist(library, playlist_path)
    tracks = _extract_unique_playlist_tracks(library, node)

    entries: list[SetEntry] = []
    for idx, tr in enumerate(tracks):
        mix_in_ms, mix_out_ms = default_mix_points(tr)
        next_score = score_transition(tr, tracks[idx + 1]) if idx < len(tracks) - 1 else None
        t_type = _choose_transition_type(next_score)
        entries.append(
            SetEntry(
                track_id=tr.track_id,
                mix_in_ms=mix_in_ms,
                mix_out_ms=mix_out_ms,
                overlap_sec=float(default_overlap_sec),
                transition_type=t_type,
                notes="",
            )
        )

    anchor_ids = [e.track_id for e in entries]
    return DJSet(
        name=(name or node.name or "Playlist Set").strip() or "Playlist Set",
        description=f"Loaded from playlist '{resolved_path}' ({len(entries)} tracks)",
        energy_preset=preset,
        entries=entries,
        extra={
            "source_playlist": resolved_path,
            "anchor_track_ids": anchor_ids,
            "playlist_mode": "preserve_order",
        },
    )


def design_set_around_playlist(
    library: Library,
    playlist_path: str,
    *,
    mode: str = "expand",
    preset: EnergyCurvePreset = EnergyCurvePreset.WARMUP_PEAK_COOLDOWN,
    target_duration_min: Optional[float] = None,
    default_overlap_sec: float = 16.0,
    name: Optional[str] = None,
    max_bridge_tracks: int = 1,
    preserve_anchor_order: bool = False,
) -> DJSet:
    """Design a harmonic/energy-flow set anchored around an existing playlist.

    Modes:
    - ``"preserve_order"``: Keep exact playlist order with computed mix cues and flow scores.
    - ``"reorder_only"``: Optimally sequence only the tracks belonging to the playlist.
    - ``"expand"``: Keep every track from the playlist as anchors, insert harmonic/BPM
      bridge tracks from the broader library into rough transitions, and optionally expand
      to ``target_duration_min`` with compatible library tracks.
    """
    valid_modes = {"expand", "reorder_only", "preserve_order"}
    if mode not in valid_modes:
        raise ValueError(f"Unknown playlist design mode {mode!r}; expected one of {sorted(valid_modes)}")

    resolved_path, node = resolve_playlist(library, playlist_path)
    anchor_tracks = _extract_unique_playlist_tracks(library, node)
    anchor_ids = [t.track_id for t in anchor_tracks]

    if not anchor_tracks:
        return DJSet(
            name=(name or node.name or "Playlist Set").strip() or "Playlist Set",
            description=f"Empty playlist '{resolved_path}'",
            energy_preset=preset,
            entries=[],
            extra={
                "source_playlist": resolved_path,
                "anchor_track_ids": [],
                "playlist_mode": mode,
            },
        )

    if mode == "preserve_order":
        return load_set_from_playlist(
            library,
            resolved_path,
            name=name,
            preset=preset,
            default_overlap_sec=default_overlap_sec,
        )

    if mode == "reorder_only":
        reordered = auto_order_set(
            anchor_tracks,
            name=(name or f"{node.name} (Optimized)").strip(),
            preset=preset,
            target_duration_min=target_duration_min,
            default_overlap_sec=default_overlap_sec,
        )
        reordered.description = f"Optimized playlist '{resolved_path}' ({len(reordered.entries)} tracks)"
        reordered.extra["source_playlist"] = resolved_path
        reordered.extra["anchor_track_ids"] = anchor_ids
        reordered.extra["playlist_mode"] = "reorder_only"
        return reordered

    # mode == "expand": guarantee every anchor track stays in the designed set.
    if preserve_anchor_order or len(anchor_tracks) < 2:
        ordered: list[Track] = list(anchor_tracks)
    else:
        opt_anchors = auto_order_set(
            anchor_tracks,
            name=node.name,
            preset=preset,
            target_duration_min=None,
            default_overlap_sec=default_overlap_sec,
        )
        id_map = {t.track_id: t for t in anchor_tracks}
        ordered = [id_map[e.track_id] for e in opt_anchors.entries if e.track_id in id_map]

    used_ids: set[str] = {t.track_id for t in ordered}
    pool: list[Track] = [t for t in library.tracks.values() if t.track_id not in used_ids]
    notes_by_id: dict[str, str] = {}
    score_cache: dict[tuple[str, str], TransitionScore] = {}

    def get_score(a: Track, b: Track) -> TransitionScore:
        key = (a.track_id, b.track_id)
        cached = score_cache.get(key)
        if cached is None:
            cached = score_transition(a, b)
            score_cache[key] = cached
        return cached

    # Step C: Bridge rough transitions between anchor pairs using library candidates
    if max_bridge_tracks > 0 and pool and len(ordered) >= 2:
        bridged: list[Track] = [ordered[0]]
        for idx in range(len(ordered) - 1):
            curr = bridged[-1]
            nxt = ordered[idx + 1]
            segment_tail: list[Track] = []
            bridges_added = 0

            while bridges_added < max_bridge_tracks and pool:
                orig = get_score(curr, nxt)
                needs_bridge = (
                    orig.overall_score < 65.0
                    or orig.rating in ("caution", "clash")
                    or orig.bpm_relation == "large_jump"
                )
                if not needs_bridge:
                    break

                best_cand: Optional[Track] = None
                best_min_score = -1.0
                best_avg_score = -1.0
                for cand in pool:
                    s_in = get_score(curr, cand).overall_score
                    s_out = get_score(cand, nxt).overall_score
                    pair_min = min(s_in, s_out)
                    pair_avg = 0.5 * (s_in + s_out)
                    if (
                        pair_min > best_min_score + 1e-6
                        or (
                            abs(pair_min - best_min_score) <= 1e-6
                            and (
                                pair_avg > best_avg_score + 1e-6
                                or (
                                    abs(pair_avg - best_avg_score) <= 1e-6
                                    and best_cand is not None
                                    and cand.track_id < best_cand.track_id
                                )
                            )
                        )
                    ):
                        best_cand = cand
                        best_min_score = pair_min
                        best_avg_score = pair_avg

                threshold_gain = 4.0 if orig.overall_score < 50.0 else 8.0
                if best_cand is None or best_min_score <= orig.overall_score + threshold_gain:
                    break

                pool.remove(best_cand)
                used_ids.add(best_cand.track_id)
                notes_by_id[best_cand.track_id] = (
                    f"Bridge: {curr.title or curr.track_id} -> {nxt.title or nxt.track_id}"
                )
                segment_tail.append(best_cand)
                curr = best_cand
                bridges_added += 1

            bridged.extend(segment_tail)
            bridged.append(nxt)
        ordered = bridged

    # Step D: Duration expansion with compatible warm-up / cool-down / mid-set library tracks
    if target_duration_min is not None and target_duration_min > 0 and pool and ordered:
        target_ms = float(target_duration_min) * 60000.0

        def _seq_duration_ms(seq: list[Track]) -> float:
            total = 0.0
            for k, tr in enumerate(seq):
                if k < len(seq) - 1:
                    total += _estimated_net_track_ms(tr, default_overlap_sec)
                elif tr.duration_ms and tr.duration_ms > 0:
                    total += float(tr.duration_ms)
                else:
                    total += _estimated_net_track_ms(tr, default_overlap_sec)
            return total

        cur_ms = _seq_duration_ms(ordered)
        expand_step = 0
        while pool and cur_ms < target_ms * 0.92:
            # Pick candidate insertion strategy according to energy preset
            pos_candidates: list[int] = [0, len(ordered)]
            if len(ordered) >= 2:
                weakest_idx = min(
                    range(len(ordered) - 1),
                    key=lambda idx: get_score(ordered[idx], ordered[idx + 1]).overall_score,
                )
                if get_score(ordered[weakest_idx], ordered[weakest_idx + 1]).overall_score < 75.0:
                    pos_candidates.append(weakest_idx + 1)

            if preset == EnergyCurvePreset.WARMUP_PEAK_COOLDOWN:
                preferred_pos = 0 if (expand_step % 2 == 0) else len(ordered)
            elif preset == EnergyCurvePreset.GRADUAL_BUILD:
                preferred_pos = 0 if (expand_step % 3 == 0) else len(ordered)
            else:
                preferred_pos = None

            if preferred_pos is not None and len(pos_candidates) == 2:
                eval_positions = [preferred_pos]
            else:
                eval_positions = pos_candidates

            target_curve_now = target_energy_curve(len(ordered) + 1, preset)

            best_choice: Optional[tuple[float, int, Track]] = None
            for ins_pos in eval_positions:
                target_e = target_curve_now[min(ins_pos, len(target_curve_now) - 1)]
                for cand in pool:
                    cand_e = estimate_track_energy(cand)
                    e_fit = max(0.0, 100.0 - abs(cand_e - target_e) * 14.0)
                    if ins_pos == 0:
                        flow_score = get_score(cand, ordered[0]).overall_score
                    elif ins_pos == len(ordered):
                        flow_score = get_score(ordered[-1], cand).overall_score
                    else:
                        flow_score = 0.5 * (
                            get_score(ordered[ins_pos - 1], cand).overall_score
                            + get_score(cand, ordered[ins_pos]).overall_score
                        )
                    rank = 0.78 * flow_score + 0.22 * e_fit
                    if best_choice is None or rank > best_choice[0] + 1e-6 or (
                        abs(rank - best_choice[0]) <= 1e-6 and cand.track_id < best_choice[2].track_id
                    ):
                        best_choice = (rank, ins_pos, cand)

            if best_choice is None:
                break

            _, chosen_pos, chosen_track = best_choice
            candidate_seq = ordered[:chosen_pos] + [chosen_track] + ordered[chosen_pos:]
            new_ms = _seq_duration_ms(candidate_seq)
            if cur_ms >= target_ms * 0.85 and abs(new_ms - target_ms) > abs(cur_ms - target_ms):
                break

            ordered = candidate_seq
            pool.remove(chosen_track)
            used_ids.add(chosen_track.track_id)
            notes_by_id[chosen_track.track_id] = "Library fill (set expansion)"
            cur_ms = new_ms
            expand_step += 1

    entries: list[SetEntry] = []
    for idx, tr in enumerate(ordered):
        mix_in_ms, mix_out_ms = default_mix_points(tr)
        next_score = get_score(tr, ordered[idx + 1]) if idx < len(ordered) - 1 else None
        t_type = _choose_transition_type(next_score)
        entries.append(
            SetEntry(
                track_id=tr.track_id,
                mix_in_ms=mix_in_ms,
                mix_out_ms=mix_out_ms,
                overlap_sec=float(default_overlap_sec),
                transition_type=t_type,
                notes=notes_by_id.get(tr.track_id, ""),
            )
        )

    anchor_set = set(anchor_ids)
    added_ids = [tr.track_id for tr in ordered if tr.track_id not in anchor_set]
    set_title = (name or f"{node.name} (Designed Set)").strip()
    return DJSet(
        name=set_title,
        description=(
            f"Designed around playlist '{resolved_path}' "
            f"({len(anchor_ids)} anchor + {len(added_ids)} added = {len(entries)} tracks)"
        ),
        energy_preset=preset,
        entries=entries,
        extra={
            "source_playlist": resolved_path,
            "anchor_track_ids": anchor_ids,
            "added_track_ids": added_ids,
            "playlist_mode": "expand",
        },
    )


def _cue_exists_near(track: Track, position_ms: float, name: str, tolerance_ms: float = 50.0) -> bool:
    target_name = name.strip().lower()
    for cue in track.cues:
        if abs(cue.position_ms - position_ms) <= tolerance_ms and cue.name.strip().lower() == target_name:
            return True
    return False


def build_set_library(
    dj_set: DJSet,
    source_library: Library,
    *,
    playlist_name: Optional[str] = None,
    folder_path: Optional[str] = None,
    embed_mix_cues: bool = True,
) -> Library:
    """Build a standalone Library containing only the set's ordered tracks and a single set playlist."""
    tracks: dict[str, Track] = {}
    playlist_track_ids: list[str] = []
    warnings: list[str] = []

    for entry in dj_set.entries:
        src_track = source_library.tracks.get(entry.track_id)
        if src_track is None:
            warnings.append(f"Skipped missing track_id {entry.track_id!r} while building set library.")
            continue

        if entry.track_id not in tracks:
            copied = copy.deepcopy(src_track)
            if embed_mix_cues:
                if entry.mix_in_ms is not None and not _cue_exists_near(copied, entry.mix_in_ms, "Mix In"):
                    copied.cues.append(
                        CuePoint(
                            position_ms=float(entry.mix_in_ms),
                            cue_type=CueType.MEMORY_CUE,
                            slot=None,
                            name="Mix In",
                            color=RGBColor(40, 226, 20),
                        )
                    )
                if entry.mix_out_ms is not None and not _cue_exists_near(copied, entry.mix_out_ms, "Mix Out"):
                    copied.cues.append(
                        CuePoint(
                            position_ms=float(entry.mix_out_ms),
                            cue_type=CueType.MEMORY_CUE,
                            slot=None,
                            name="Mix Out",
                            color=RGBColor(255, 115, 0),
                        )
                    )
            if entry.notes:
                copied.extra["set_notes"] = entry.notes
            copied.extra["set_transition_type"] = entry.transition_type.value
            copied.extra["set_overlap_sec"] = float(entry.overlap_sec)
            tracks[entry.track_id] = copied

        playlist_track_ids.append(entry.track_id)

    pl_name = (playlist_name or dj_set.name or "Designed Set").strip() or "Designed Set"
    set_playlist = PlaylistNode(
        name=pl_name,
        is_folder=False,
        track_ids=playlist_track_ids,
    )
    folder_parts = [p.strip() for p in re.split(r"[/\\]+", folder_path or "") if p.strip()]
    node: PlaylistNode = set_playlist
    for folder_name in reversed(folder_parts):
        node = PlaylistNode(name=folder_name, is_folder=True, children=[node])
    root = PlaylistNode(name="ROOT", is_folder=True, children=[node])

    metadata = copy.deepcopy(source_library.metadata)
    metadata["dj_set"] = dj_set.to_dict()

    return Library(
        source_format=source_library.source_format,
        source_path=source_library.source_path,
        tracks=tracks,
        root_playlist=root,
        metadata=metadata,
        warnings=warnings,
    )


def resolve_unique_playlist_name(
    existing_paths: set[str],
    playlist_name: str,
    folder_path: Optional[str] = None,
) -> str:
    """Return a playlist name that does not collide with ``existing_paths`` under ``folder_path``."""
    base = (playlist_name or "Designed Set").strip() or "Designed Set"
    folder_parts = [p.strip() for p in re.split(r"[/\\]+", folder_path or "") if p.strip()]
    prefix = "/".join(folder_parts)
    existing_lower = {p.strip("/").lower() for p in existing_paths if p and p.strip("/")}

    candidate = base
    suffix = 2
    while True:
        full_path = f"{prefix}/{candidate}" if prefix else candidate
        if full_path.lower() not in existing_lower:
            return candidate
        candidate = f"{base} ({suffix})"
        suffix += 1


def write_set_to_dj_apps(
    dj_set: DJSet,
    source_library: Library,
    targets: list[tuple[FormatId, str]],
    *,
    playlist_name: Optional[str] = None,
    folder_path: Optional[str] = None,
    embed_mix_cues: bool = True,
    incremental_merge: bool = True,
    ensure_unique_playlist: bool = True,
    create_backup: bool = True,
    backup_dir: Optional[str] = None,
    dry_run: bool = False,
    key_format: str = "camelot",
    progress_cb: Optional[Callable[[int, int, str], None]] = None,
) -> "ConversionReport":
    """Write a finished DJ set as a new playlist into one or more DJ app libraries."""
    from djcu2.adapters import get_adapter
    from djcu2.core.engine import ConversionEngine
    from djcu2.core.model import ConversionOptions, ConversionReport, TargetResult

    if not dj_set.entries:
        raise ValueError("Setlist is empty. Add or auto-design tracks before writing to DJ apps.")
    if not targets:
        raise ValueError("At least one target DJ app must be specified.")

    started_at = _utc_now_iso()
    base_name = (playlist_name or dj_set.name or "Designed Set").strip() or "Designed Set"
    engine = ConversionEngine()
    results: list[TargetResult] = []
    total = len(targets)

    for idx, (target_format, target_path) in enumerate(targets):
        adapter = get_adapter(target_format)
        effective_name = base_name
        if incremental_merge and ensure_unique_playlist and Path(target_path).exists():
            try:
                existing_lib = adapter.read(target_path)
                existing_paths = {p for p, _ in existing_lib.root_playlist.iter_playlists()}
                effective_name = resolve_unique_playlist_name(existing_paths, base_name, folder_path)
            except Exception:
                effective_name = base_name

        if progress_cb is not None:
            progress_cb(
                idx,
                max(1, total),
                f"Writing '{effective_name}' to {adapter.display_name} ({idx + 1}/{total})...",
            )

        set_lib = build_set_library(
            dj_set,
            source_library,
            playlist_name=effective_name,
            folder_path=folder_path,
            embed_mix_cues=embed_mix_cues,
        )
        opts = ConversionOptions(
            incremental_merge=incremental_merge,
            include_playlists=True,
            key_format=key_format,
            create_backup=create_backup,
            backup_dir=backup_dir,
            dry_run=dry_run,
        )
        sub_report = engine.convert_library(
            set_lib,
            [(target_format, target_path)],
            options=opts,
        )
        for res in sub_report.results:
            if effective_name != base_name:
                res.warnings.append(
                    f"Playlist '{base_name}' already existed; wrote new playlist '{effective_name}'."
                )
            results.append(res)

        if progress_cb is not None:
            verb = "Dry-run" if dry_run else "Wrote"
            progress_cb(
                idx + 1,
                max(1, total),
                f"{verb} {adapter.display_name} ({idx + 1}/{total})",
            )

    if progress_cb is not None:
        progress_cb(max(1, total), max(1, total), "Finished writing playlist to DJ apps")

    finished_at = _utc_now_iso()
    return ConversionReport(
        source_format=source_library.source_format,
        source_path=source_library.source_path,
        started_at=started_at,
        finished_at=finished_at,
        total_source_tracks=len(source_library.tracks),
        selected_tracks=len(dj_set.entries),
        results=results,
    )


def _format_ms(ms: Optional[float]) -> str:
    if ms is None:
        return "-"
    total_sec = max(0, int(round(ms / 1000.0)))
    hours, rem = divmod(total_sec, 3600)
    minutes, seconds = divmod(rem, 60)
    if hours > 0:
        return f"{hours}:{minutes:02d}:{seconds:02d}"
    return f"{minutes:02d}:{seconds:02d}"


def export_m3u8(dj_set: DJSet, library: Library, output_path: Path | str) -> Path:
    """Export the ordered DJ set to an M3U8 playlist file."""
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = ["#EXTM3U", f"#PLAYLIST:{dj_set.name}"]

    for entry in dj_set.entries:
        track = library.tracks.get(entry.track_id)
        if track is None:
            continue
        dur_sec = int(round(track.duration_ms / 1000.0)) if (track.duration_ms and track.duration_ms > 0) else -1
        artist = track.artist.strip() or "Unknown Artist"
        title = track.title.strip() or Path(track.file_path).stem or track.track_id
        lines.append(f"#EXTINF:{dur_sec},{artist} - {title}")
        lines.append(track.file_path)

    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out


def export_set_sheet_markdown(dj_set: DJSet, library: Library) -> str:
    """Render a printable Markdown DJ cue & transition sheet."""
    analysis = analyze_set(dj_set, library)
    bpm_range = (
        f"{analysis.min_bpm:.1f} - {analysis.max_bpm:.1f} (avg {analysis.avg_bpm:.1f})"
        if analysis.min_bpm is not None and analysis.max_bpm is not None and analysis.avg_bpm is not None
        else "N/A"
    )
    lines: list[str] = [
        f"# {dj_set.name}",
        "",
    ]
    if dj_set.description:
        lines.extend([dj_set.description, ""])
    lines.extend([
        f"- **Energy Preset:** `{dj_set.energy_preset.value}`",
        f"- **Tracks:** {len(dj_set.entries)}",
        f"- **Estimated Runtime:** {_format_ms(analysis.estimated_duration_ms)}",
        f"- **BPM Range:** {bpm_range}",
        f"- **Average Flow Score:** {analysis.average_score:.1f} / 100",
        "",
        "## Ordered Setlist",
        "",
        "| # | Track | Artist | BPM | Key | Energy | Mix In | Mix Out | Overlap | Transition | Next Flow | Notes |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ])

    for idx, entry in enumerate(dj_set.entries):
        track = library.tracks.get(entry.track_id)
        title = (track.title if track else None) or entry.track_id
        artist = (track.artist if track else "") or "-"
        bpm_val = analysis.bpm_points[idx]
        bpm_str = f"{bpm_val:.1f}" if bpm_val is not None else "-"
        key_str = analysis.key_points[idx] or "-"
        energy_str = str(analysis.energy_points[idx])
        mix_in_str = _format_ms(entry.mix_in_ms)
        mix_out_str = _format_ms(entry.mix_out_ms)
        overlap_str = f"{entry.overlap_sec:.0f}s"
        trans_str = entry.transition_type.value
        if idx < len(analysis.transitions):
            ts = analysis.transitions[idx]
            flow_str = f"{ts.overall_score:.0f}% ({ts.rating}: {ts.harmonic_label})"
        else:
            flow_str = "Finale"
        notes_str = entry.notes.replace("|", "\\|").replace("\n", " ").strip()
        title_md = title.replace("|", "\\|")
        artist_md = artist.replace("|", "\\|")
        lines.append(
            f"| {idx + 1} | {title_md} | {artist_md} | "
            f"{bpm_str} | {key_str} | {energy_str}/10 | {mix_in_str} | {mix_out_str} | "
            f"{overlap_str} | `{trans_str}` | {flow_str} | {notes_str} |"
        )

    if analysis.warnings:
        lines.extend(["", "## Warnings", ""])
        for w in analysis.warnings:
            lines.append(f"- {w}")

    return "\n".join(lines) + "\n"


def export_set_sheet_html(dj_set: DJSet, library: Library) -> str:
    """Render a self-contained dark-studio HTML DJ set sheet with SVG energy curve."""
    analysis = analyze_set(dj_set, library)
    bpm_range = (
        f"{analysis.min_bpm:.1f} – {analysis.max_bpm:.1f} BPM (avg {analysis.avg_bpm:.1f})"
        if analysis.min_bpm is not None and analysis.max_bpm is not None and analysis.avg_bpm is not None
        else "N/A"
    )

    rating_colors = {
        "excellent": "#22C55E",
        "good": "#38BDF8",
        "caution": "#F59E0B",
        "clash": "#EF4444",
    }

    # Build inline SVG energy curve
    svg_w, svg_h = 760, 140
    pad_x, pad_y = 28, 16
    plot_w = svg_w - 2 * pad_x
    plot_h = svg_h - 2 * pad_y
    n = len(analysis.energy_points)
    svg_parts: list[str] = [
        f'<svg viewBox="0 0 {svg_w} {svg_h}" width="100%" height="140" xmlns="http://www.w3.org/2000/svg" '
        'style="background:#0D0F14;border:1px solid #262C3A;border-radius:8px;">'
    ]
    if n >= 1:
        def _pt(idx: int, val: float) -> tuple[float, float]:
            x = pad_x + (plot_w / 2.0 if n == 1 else (idx / (n - 1)) * plot_w)
            y = pad_y + (1.0 - (max(1.0, min(10.0, val)) - 1.0) / 9.0) * plot_h
            return round(x, 1), round(y, 1)

        target_pts = [_pt(i, v) for i, v in enumerate(analysis.target_energy_curve)]
        actual_pts = [_pt(i, float(v)) for i, v in enumerate(analysis.energy_points)]
        if len(target_pts) > 1:
            t_str = " ".join(f"{x},{y}" for x, y in target_pts)
            svg_parts.append(
                f'<polyline fill="none" stroke="#64748B" stroke-width="1.5" stroke-dasharray="5,4" points="{t_str}"/>'
            )
        if len(actual_pts) > 1:
            a_str = " ".join(f"{x},{y}" for x, y in actual_pts)
            svg_parts.append(
                f'<polyline fill="none" stroke="#F59E0B" stroke-width="2.5" points="{a_str}"/>'
            )
        for i, (x, y) in enumerate(actual_pts):
            svg_parts.append(f'<circle cx="{x}" cy="{y}" r="4.5" fill="#38BDF8" stroke="#0D0F14" stroke-width="1.5"/>')
            svg_parts.append(
                f'<text x="{x}" y="{svg_h - 3}" text-anchor="middle" fill="#94A3B8" font-size="10">{i + 1}</text>'
            )
    svg_parts.append("</svg>")
    svg_html = "".join(svg_parts)

    rows_html: list[str] = []
    for idx, entry in enumerate(dj_set.entries):
        track = library.tracks.get(entry.track_id)
        title = html.escape((track.title if track else None) or entry.track_id)
        artist = html.escape((track.artist if track else "") or "—")
        bpm_val = analysis.bpm_points[idx]
        bpm_str = f"{bpm_val:.1f}" if bpm_val is not None else "—"
        key_str = html.escape(analysis.key_points[idx] or "—")
        energy_val = analysis.energy_points[idx]
        mix_in_str = html.escape(_format_ms(entry.mix_in_ms))
        mix_out_str = html.escape(_format_ms(entry.mix_out_ms))
        overlap_str = f"{entry.overlap_sec:.0f}s"
        trans_str = html.escape(entry.transition_type.value)
        notes_str = html.escape(entry.notes)
        if idx < len(analysis.transitions):
            ts = analysis.transitions[idx]
            col = rating_colors.get(ts.rating, "#94A3B8")
            flow_html = (
                f'<span style="display:inline-block;padding:2px 8px;border-radius:10px;'
                f'background:{col}22;color:{col};border:1px solid {col};font-weight:600;">'
                f'{ts.overall_score:.0f}% · {html.escape(ts.rating.upper())}</span>'
                f'<div style="font-size:11px;color:#94A3B8;margin-top:2px;">'
                f'{html.escape(ts.harmonic_label)} · {html.escape(ts.bpm_relation)}</div>'
            )
        else:
            flow_html = '<span style="color:#94A3B8;">Finale</span>'

        rows_html.append(
            "<tr>"
            f"<td>{idx + 1}</td>"
            f"<td><strong>{title}</strong></td>"
            f"<td>{artist}</td>"
            f"<td>{bpm_str}</td>"
            f"<td><span class=\"pill\">{key_str}</span></td>"
            f"<td>{energy_val}/10</td>"
            f"<td>{mix_in_str}</td>"
            f"<td>{mix_out_str}</td>"
            f"<td>{overlap_str}</td>"
            f"<td><code>{trans_str}</code></td>"
            f"<td>{flow_html}</td>"
            f"<td>{notes_str}</td>"
            "</tr>"
        )

    warnings_html = ""
    if analysis.warnings:
        items = "".join(f"<li>{html.escape(w)}</li>" for w in analysis.warnings)
        warnings_html = (
            '<section style="margin-top:20px;padding:12px 16px;background:#2A1619;'
            'border:1px solid #EF4444;border-radius:8px;">'
            '<h3 style="margin:0 0 8px 0;color:#FCA5A5;">Warnings</h3>'
            f'<ul style="margin:0;padding-left:20px;color:#FECACA;">{items}</ul></section>'
        )

    desc_html = f"<p style=\"color:#94A3B8;margin:4px 0 0 0;\">{html.escape(dj_set.description)}</p>" if dj_set.description else ""

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<title>{html.escape(dj_set.name)} — DJCU2-Win Set Sheet</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background:#0D0F14; color:#E2E8F0; margin:0; padding:24px; }}
  .container {{ max-width: 1200px; margin: 0 auto; }}
  .header {{ display:flex; justify-content:space-between; align-items:flex-end; border-bottom:1px solid #262C3A; padding-bottom:14px; margin-bottom:18px; }}
  h1 {{ margin:0; font-size:24px; color:#F8FAFC; }}
  .cards {{ display:grid; grid-template-columns:repeat(auto-fit, minmax(170px, 1fr)); gap:12px; margin-bottom:18px; }}
  .card {{ background:#151922; border:1px solid #262C3A; border-radius:8px; padding:12px; }}
  .card .label {{ font-size:11px; text-transform:uppercase; color:#94A3B8; letter-spacing:0.06em; }}
  .card .val {{ font-size:18px; font-weight:700; color:#38BDF8; margin-top:4px; }}
  table {{ width:100%; border-collapse:collapse; background:#151922; border:1px solid #262C3A; border-radius:8px; overflow:hidden; font-size:13px; }}
  th, td {{ padding:10px 8px; border-bottom:1px solid #1E2430; text-align:left; vertical-align:middle; }}
  th {{ background:#1B202C; color:#94A3B8; font-size:11px; text-transform:uppercase; letter-spacing:0.05em; }}
  .pill {{ display:inline-block; padding:2px 8px; border-radius:10px; background:#1E293B; color:#38BDF8; font-weight:600; }}
  code {{ background:#0D0F14; padding:2px 6px; border-radius:4px; color:#CBD5E1; }}
  @media print {{ body {{ background:#fff; color:#111; }} .card, table {{ background:#fff; border-color:#ccc; }} th {{ background:#f1f5f9; color:#334155; }} }}
</style>
</head>
<body>
<div class="container">
  <div class="header">
    <div>
      <h1>{html.escape(dj_set.name)}</h1>
      {desc_html}
    </div>
    <div style="color:#94A3B8;font-size:12px;">Preset: <code>{html.escape(dj_set.energy_preset.value)}</code></div>
  </div>
  <div class="cards">
    <div class="card"><div class="label">Tracks</div><div class="val">{len(dj_set.entries)}</div></div>
    <div class="card"><div class="label">Runtime</div><div class="val">{html.escape(_format_ms(analysis.estimated_duration_ms))}</div></div>
    <div class="card"><div class="label">BPM Range</div><div class="val" style="font-size:14px;">{html.escape(bpm_range)}</div></div>
    <div class="card"><div class="label">Avg Flow</div><div class="val">{analysis.average_score:.1f}%</div></div>
  </div>
  <div style="margin-bottom:18px;">
    <div style="font-size:12px;color:#94A3B8;margin-bottom:6px;">Energy Curve (Amber = Set Energy, Dashed = Target Curve)</div>
    {svg_html}
  </div>
  <table>
    <thead>
      <tr>
        <th>#</th><th>Track</th><th>Artist</th><th>BPM</th><th>Key</th><th>Energy</th>
        <th>Mix In</th><th>Mix Out</th><th>Overlap</th><th>Transition</th><th>Next Flow</th><th>Notes</th>
      </tr>
    </thead>
    <tbody>
      {"".join(rows_html)}
    </tbody>
  </table>
  {warnings_html}
</div>
</body>
</html>
"""
