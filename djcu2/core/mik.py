"""Mixed In Key tag and cue enrichment via mutagen."""

from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any, Optional

import mutagen

from djcu2.core.model import CuePoint, CueType, Library, RGBColor, Track
from djcu2.core.translate import normalize_key

_KEY_ENERGY_RE = re.compile(
    r"^\s*(?P<key>(?:1[0-2]|[1-9])[AB]|(?:1[0-2]|[1-9])[md]|[A-G][#b]?m?)\s*"
    r"(?:[-/]\s*(?:Energy\s*)?(?P<energy>10|[1-9]))?\s*$",
    re.IGNORECASE,
)
_ENERGY_ONLY_RE = re.compile(r"\bEnergy\s*[:=]?\s*(10|[1-9])\b", re.IGNORECASE)


def _parse_key_energy(text: str) -> tuple[str, Optional[int]]:
    if not text:
        return "", None
    cleaned = text.strip()
    match = _KEY_ENERGY_RE.match(cleaned)
    if match:
        raw_key = match.group("key") or ""
        energy_str = match.group("energy")
        energy = int(energy_str) if energy_str else None
        norm = normalize_key(raw_key, "camelot") if raw_key else ""
        return norm, energy
    energy_match = _ENERGY_ONLY_RE.search(cleaned)
    energy = int(energy_match.group(1)) if energy_match else None
    # Also try extracting leading token as key if separated by space or dash
    first_token = re.split(r"[\s\-/|]+", cleaned)[0]
    norm = normalize_key(first_token, "camelot")
    if norm == first_token and not re.match(r"^(?:1[0-2]|[1-9])[ABmd]$", first_token, re.I):
        norm = ""
    return norm, energy


def _extract_text_values(audio: Any) -> dict[str, list[str]]:
    """Extract normalized tag buckets from ID3, Vorbis/FLAC, or MP4 mutagen objects."""
    buckets: dict[str, list[str]] = {
        "key": [],
        "comment": [],
        "grouping": [],
        "energy": [],
        "cues": [],
    }
    tags = getattr(audio, "tags", None)
    if tags is None:
        return buckets

    # ID3 tags (MP3, AIFF, WAV with ID3)
    if hasattr(tags, "getall"):
        for frame in tags.getall("TKEY"):
            buckets["key"].extend(str(t) for t in getattr(frame, "text", []))
        for frame in tags.getall("TIT1"):
            buckets["grouping"].extend(str(t) for t in getattr(frame, "text", []))
        for frame in tags.getall("COMM"):
            buckets["comment"].extend(str(t) for t in getattr(frame, "text", []))
        for frame in tags.getall("TXXX"):
            desc = (getattr(frame, "desc", "") or "").strip().lower()
            vals = [str(t) for t in getattr(frame, "text", [])]
            if desc in ("initialkey", "initial key", "key"):
                buckets["key"].extend(vals)
            elif desc in ("energy", "energylevel", "energy level", "mik_energy"):
                buckets["energy"].extend(vals)
            elif desc in ("mik_cues", "cuepoints", "mik cues"):
                buckets["cues"].extend(vals)
        return buckets

    # VorbisComment (FLAC / OGG) or MP4
    for raw_k, raw_v in tags.items():
        k = str(raw_k).lower()
        values = raw_v if isinstance(raw_v, (list, tuple)) else [raw_v]
        str_vals: list[str] = []
        for item in values:
            if isinstance(item, bytes):
                str_vals.append(item.decode("utf-8", errors="replace"))
            else:
                str_vals.append(str(item))
        if k in ("initialkey", "key", "----:com.apple.itunes:initialkey"):
            buckets["key"].extend(str_vals)
        elif k in ("energy", "energylevel", "----:com.apple.itunes:energy"):
            buckets["energy"].extend(str_vals)
        elif k in ("comment", "description", "\xa9cmt"):
            buckets["comment"].extend(str_vals)
        elif k in ("grouping", "contentgroup", "\xa9grp"):
            buckets["grouping"].extend(str_vals)
        elif k in ("mik_cues", "----:com.apple.itunes:mik_cues"):
            buckets["cues"].extend(str_vals)
    return buckets


def _parse_mik_cues(raw_cues: list[str]) -> list[CuePoint]:
    parsed: list[CuePoint] = []
    for raw in raw_cues:
        try:
            payload = json.loads(raw)
        except ValueError:
            continue
        items = payload if isinstance(payload, list) else [payload]
        for idx, item in enumerate(items):
            if not isinstance(item, dict):
                continue
            pos = item.get("position_ms")
            if pos is None:
                continue
            cue_type_str = str(item.get("cue_type", "hot_cue")).lower()
            try:
                cue_type = CueType(cue_type_str)
            except ValueError:
                cue_type = CueType.HOT_CUE
            color_val = item.get("color")
            color = None
            if isinstance(color_val, str) and color_val:
                try:
                    color = RGBColor.from_hex(color_val)
                except ValueError:
                    color = None
            elif isinstance(color_val, dict):
                color = RGBColor(
                    int(color_val.get("r", 0)),
                    int(color_val.get("g", 0)),
                    int(color_val.get("b", 0)),
                )
            parsed.append(
                CuePoint(
                    position_ms=float(pos),
                    cue_type=cue_type,
                    slot=item.get("slot", idx),
                    end_ms=float(item["end_ms"]) if item.get("end_ms") is not None else None,
                    name=str(item.get("name", "")),
                    color=color,
                    active_loop=bool(item.get("active_loop", False)),
                )
            )
    return parsed


class MixedInKeyEnricher:
    """Reads Mixed In Key metadata & cue tags from audio files using mutagen."""

    def enrich_track(
        self,
        track: Track,
        override_key: bool = False,
        import_cues: bool = True,
    ) -> bool:
        """Enrich a single Track in-place from its audio file tags. Return True if modified."""
        if not track.file_path:
            return False
        path = Path(track.file_path)
        if not path.is_file():
            return False
        try:
            audio = mutagen.File(str(path), easy=False)
        except Exception:
            return False
        if audio is None:
            return False

        buckets = _extract_text_values(audio)
        found_key = ""
        found_energy: Optional[int] = None

        for val in buckets["key"]:
            k, e = _parse_key_energy(val)
            if k and not found_key:
                found_key = k
            if e is not None and found_energy is None:
                found_energy = e

        for val in buckets["energy"]:
            m = re.search(r"(10|[1-9])", val)
            if m and found_energy is None:
                found_energy = int(m.group(1))

        for val in buckets["grouping"] + buckets["comment"]:
            k, e = _parse_key_energy(val)
            if k and not found_key:
                found_key = k
            if e is not None and found_energy is None:
                found_energy = e

        modified = False
        if found_key and (override_key or not track.musical_key):
            track.musical_key = found_key
            modified = True

        if found_energy is not None and (track.energy is None or override_key):
            track.energy = found_energy
            modified = True

        if import_cues and buckets["cues"]:
            mik_cues = _parse_mik_cues(buckets["cues"])
            if mik_cues:
                existing_positions = {round(c.position_ms, 1) for c in track.cues}
                for cue in mik_cues:
                    if round(cue.position_ms, 1) not in existing_positions:
                        track.cues.append(cue)
                        existing_positions.add(round(cue.position_ms, 1))
                        modified = True

        return modified

    def enrich_library(
        self,
        library: Library,
        override_key: bool = False,
        import_cues: bool = True,
    ) -> int:
        """Enrich all tracks in library; return count of tracks updated."""
        count = 0
        for track in library.tracks.values():
            if self.enrich_track(track, override_key=override_key, import_cues=import_cues):
                count += 1
        return count
