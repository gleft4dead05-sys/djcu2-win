"""Translation helpers for musical keys, colors, Windows file URIs, path remaps, and library preparation."""

from __future__ import annotations

import copy
import math
import re
from typing import Optional
from urllib.parse import quote, unquote

from djcu2.core.model import (
    BeatGrid,
    ConversionOptions,
    CuePoint,
    CueType,
    Library,
    PathRemapRule,
    PlaylistNode,
    RGBColor,
)

# Canonical table of the 24 keys:
# (camelot, open_key, musical_sharp, musical_flat, traktor_idx, engine_ordinal)
_KEY_TABLE: list[tuple[str, str, str, str, int, int]] = [
    # Major keys (Camelot B / Open Key d)
    ("8B", "1d", "C", "C", 0, 0),
    ("3B", "8d", "C#", "Db", 1, 2),
    ("10B", "3d", "D", "D", 2, 4),
    ("5B", "10d", "D#", "Eb", 3, 6),
    ("12B", "5d", "E", "E", 4, 8),
    ("7B", "12d", "F", "F", 5, 10),
    ("2B", "7d", "F#", "Gb", 6, 12),
    ("9B", "2d", "G", "G", 7, 14),
    ("4B", "9d", "G#", "Ab", 8, 16),
    ("11B", "4d", "A", "A", 9, 18),
    ("6B", "11d", "A#", "Bb", 10, 20),
    ("1B", "6d", "B", "B", 11, 22),
    # Minor keys (Camelot A / Open Key m)
    ("5A", "10m", "Cm", "Cm", 12, 1),
    ("12A", "5m", "C#m", "Dbm", 13, 3),
    ("7A", "12m", "Dm", "Dm", 14, 5),
    ("2A", "7m", "D#m", "Ebm", 15, 7),
    ("9A", "2m", "Em", "Em", 16, 9),
    ("4A", "9m", "Fm", "Fm", 17, 11),
    ("11A", "4m", "F#m", "Gbm", 18, 13),
    ("6A", "11m", "Gm", "Gm", 19, 15),
    ("1A", "6m", "G#m", "Abm", 20, 17),
    ("8A", "1m", "Am", "Am", 21, 19),
    ("3A", "8m", "A#m", "Bbm", 22, 21),
    ("10A", "3m", "Bm", "Bm", 23, 23),
]

_LOOKUP: dict[str, tuple[str, str, str, str, int, int]] = {}
_TRAKTOR_TO_ROW: dict[int, tuple[str, str, str, str, int, int]] = {}
_ENGINE_TO_ROW: dict[int, tuple[str, str, str, str, int, int]] = {}


def _build_key_indices() -> None:
    for row in _KEY_TABLE:
        camelot, open_key, sharp, flat, traktor_idx, engine_ord = row
        _TRAKTOR_TO_ROW[traktor_idx] = row
        _ENGINE_TO_ROW[engine_ord] = row
        # Strip leading zero variants too (e.g. 08A / 8A)
        c_num = camelot[:-1]
        c_let = camelot[-1]
        o_num = open_key[:-1]
        o_let = open_key[-1]
        aliases = {
            camelot.lower(),
            f"{int(c_num):02d}{c_let}".lower(),
            open_key.lower(),
            f"{int(o_num):02d}{o_let}".lower(),
            sharp.lower(),
            flat.lower(),
        }
        for name in (sharp, flat):
            if name.endswith("m"):
                root = name[:-1]
                aliases.add(f"{root}min".lower())
                aliases.add(f"{root} minor".lower())
                aliases.add(f"{root}-minor".lower())
            else:
                aliases.add(f"{name}maj".lower())
                aliases.add(f"{name} major".lower())
                aliases.add(f"{name}-major".lower())
        # Enharmonic Cb/Fb/E#/B#
        enharmonic = {
            "Cb": "B",
            "Cbm": "Abm",
            "Fb": "E",
            "Fbm": "Em",
            "E#": "F",
            "E#m": "Fm",
            "B#": "C",
            "B#m": "Cm",
        }
        for k, v in enharmonic.items():
            if v.lower() in (sharp.lower(), flat.lower()):
                aliases.add(k.lower())
        for alias in aliases:
            _LOOKUP[alias] = row


_build_key_indices()


def _resolve_key_row(raw_key: str) -> Optional[tuple[str, str, str, str, int, int]]:
    if not raw_key:
        return None
    cleaned = re.sub(r"\s+", " ", raw_key.strip()).lower()
    # Handle strings like "8A - Energy 7" or "8A / Am"
    if " - energy" in cleaned:
        cleaned = cleaned.split(" - energy", 1)[0].strip()
    if cleaned in _LOOKUP:
        return _LOOKUP[cleaned]
    # Try compact form without spaces (e.g. "c #m" -> "c#m")
    compact = cleaned.replace(" ", "")
    if compact in _LOOKUP:
        return _LOOKUP[compact]
    # Numeric Traktor/Engine ordinal? Only when explicitly prefixed
    return None


def normalize_key(raw_key: str, target_format: str = "camelot") -> str:
    """Convert a musical key between Camelot, Open Key, and standard musical notation."""
    if not raw_key or not raw_key.strip():
        return ""
    fmt = (target_format or "camelot").strip().lower()
    if fmt in ("keep", "original", "raw", "none"):
        return raw_key.strip()
    row = _resolve_key_row(raw_key)
    if row is None:
        return raw_key.strip()
    camelot, open_key, sharp, flat, _, _ = row
    if fmt in ("camelot",):
        return camelot
    if fmt in ("open_key", "openkey", "open"):
        return open_key
    if fmt in ("musical", "standard", "classical", "sharp"):
        return sharp
    if fmt in ("flat", "musical_flat"):
        return flat
    return camelot


def key_to_engine_ordinal(raw_key: str) -> Optional[int]:
    """Convert a key string to Engine DJ 0..23 ordinal."""
    row = _resolve_key_row(raw_key)
    return row[5] if row is not None else None


def engine_ordinal_to_key(ordinal: int) -> str:
    """Convert an Engine DJ 0..23 ordinal to Camelot key string."""
    row = _ENGINE_TO_ROW.get(int(ordinal))
    return row[0] if row is not None else ""


def key_to_traktor_index(raw_key: str) -> Optional[int]:
    """Convert a key string to Traktor NML MUSICAL_KEY VALUE (0..23)."""
    row = _resolve_key_row(raw_key)
    return row[4] if row is not None else None


def traktor_index_to_key(idx: int) -> str:
    """Convert a Traktor NML MUSICAL_KEY VALUE (0..23) to Camelot key string."""
    row = _TRAKTOR_TO_ROW.get(int(idx))
    return row[0] if row is not None else ""


# Standard Pioneer Rekordbox hot-cue & track RGB palette
_REKORDBOX_PALETTE: list[RGBColor] = [
    RGBColor(230, 40, 40),    # Red
    RGBColor(255, 115, 0),   # Orange
    RGBColor(255, 200, 0),   # Yellow
    RGBColor(40, 226, 20),   # Green
    RGBColor(16, 177, 118),  # Emerald
    RGBColor(0, 210, 220),   # Cyan / Aqua
    RGBColor(48, 90, 255),   # Blue
    RGBColor(170, 50, 255),  # Purple
    RGBColor(255, 50, 180),  # Magenta / Pink
    RGBColor(255, 255, 255), # White
]


def nearest_rekordbox_color(color: RGBColor) -> RGBColor:
    """Map an arbitrary RGBColor to the closest color in the Pioneer Rekordbox palette."""
    best = _REKORDBOX_PALETTE[0]
    best_dist = float("inf")
    for candidate in _REKORDBOX_PALETTE:
        dr = color.r - candidate.r
        dg = color.g - candidate.g
        db = color.b - candidate.b
        dist = math.sqrt(dr * dr + dg * dg + db * db)
        if dist < best_dist:
            best_dist = dist
            best = candidate
    return RGBColor(best.r, best.g, best.b)


def path_to_file_uri(path: str) -> str:
    """Convert a macOS/Linux POSIX, Windows local, or UNC path into a file://localhost/ URI."""
    if not path:
        return ""
    stripped = path.strip()
    if stripped.lower().startswith("file://"):
        local = file_uri_to_path(stripped)
        if local:
            stripped = local
    is_unc = stripped.startswith("\\\\") or (
        stripped.startswith("//") and not stripped.startswith("///")
    )
    norm = stripped.replace("\\", "/")
    if is_unc:
        unc_body = norm.lstrip("/")
        encoded = quote(unc_body, safe="/:")
        return f"file://localhost//{encoded}"
    if norm.startswith("/") and len(norm) > 2 and norm[1].isalpha() and norm[2] == ":":
        norm = norm[1:]
    encoded = quote(norm, safe="/:")
    if not encoded.startswith("/"):
        return f"file://localhost/{encoded}"
    return f"file://localhost{encoded}"


def file_uri_to_path(uri: str) -> str:
    """Convert a file:// URI (macOS/Linux POSIX or Windows) to a local path.

    Examples:
        ``file://localhost/Users/dj/Music/foo%20bar.mp3`` -> ``/Users/dj/Music/foo bar.mp3``
        ``file://localhost/home/dj/Music/foo%20bar.mp3`` -> ``/home/dj/Music/foo bar.mp3``
        ``file://localhost/Volumes/USB/track.mp3`` -> ``/Volumes/USB/track.mp3``
        ``file://localhost/C:/Music/foo.mp3`` -> ``C:/Music/foo.mp3``
    """
    if not uri:
        return ""
    raw = uri.strip()
    if raw.lower().startswith("file://"):
        rest = raw[7:]
        if rest.lower().startswith("localhost/"):
            rest = rest[len("localhost") :]  # preserve leading '/'
        elif rest.lower().startswith("localhost"):
            rest = rest[len("localhost") :]
        # Windows drive letter URI like /C:/Music/... -> C:/Music/...
        if rest.startswith("/") and len(rest) > 2 and rest[1].isalpha() and rest[2] == ":":
            rest = rest[1:]
        return unquote(rest)
    return raw


macos_path_to_file_uri = path_to_file_uri
file_uri_to_macos_path = file_uri_to_path


def windows_path_to_file_uri(path: str) -> str:
    """Convert a Windows local or UNC path into a Rekordbox-compatible file://localhost/ URI."""
    if not path:
        return ""
    stripped = path.strip()
    if stripped.lower().startswith("file://"):
        # Re-normalize existing URI
        local = file_uri_to_windows_path(stripped)
        if local:
            stripped = local
    is_unc = stripped.startswith("\\\\") or stripped.startswith("//")
    norm = stripped.replace("\\", "/")
    if is_unc:
        unc_body = norm.lstrip("/")
        encoded = quote(unc_body, safe="/:")
        return f"file://localhost//{encoded}"
    if norm.startswith("/") and len(norm) > 2 and norm[2] == ":":
        norm = norm[1:]
    encoded = quote(norm, safe="/:")
    if not encoded.startswith("/"):
        return f"file://localhost/{encoded}"
    return f"file://localhost{encoded}"


def file_uri_to_windows_path(uri: str) -> str:
    """Convert a file:// URI (e.g. file://localhost/C:/Music/foo.mp3) to a Windows path."""
    if not uri:
        return ""
    raw = uri.strip()
    if raw.lower().startswith("file://"):
        rest = raw[7:]
        if rest.lower().startswith("localhost/"):
            rest = rest[len("localhost/") :]
        elif rest.lower().startswith("localhost"):
            rest = rest[len("localhost") :]
        # Drive letter URI like /C:/Music/... -> C:/Music/...
        if rest.startswith("/") and len(rest) > 2 and rest[2] == ":" and not rest.startswith("//"):
            rest = rest[1:]
        decoded = unquote(rest)
    else:
        decoded = raw

    if decoded.startswith("//"):
        return "\\\\" + decoded.lstrip("/").replace("/", "\\")
    return decoded.replace("/", "\\")


def apply_path_remaps(path: str, rules: list[PathRemapRule]) -> str:
    """Apply the first matching case-insensitive prefix PathRemapRule to a path."""
    if not path or not rules:
        return path
    norm_path = path.replace("\\", "/")
    norm_path_lower = norm_path.lower()
    for rule in rules:
        src = rule.source_prefix.strip()
        if not src:
            continue
        norm_src = src.replace("\\", "/").rstrip("/")
        norm_src_lower = norm_src.lower()
        if norm_path_lower == norm_src_lower or norm_path_lower.startswith(norm_src_lower + "/"):
            remainder = norm_path[len(norm_src) :]
            tgt = rule.target_prefix.strip().rstrip("/\\")
            if "\\" in rule.target_prefix and "/" not in rule.target_prefix:
                sep_remainder = remainder.replace("/", "\\")
                return tgt + sep_remainder
            if "/" in rule.target_prefix and "\\" not in rule.target_prefix:
                sep_remainder = remainder.replace("\\", "/")
                return tgt + sep_remainder
            # Preserve original path separator style when target has no explicit separator
            if "\\" in path:
                return tgt + remainder.replace("/", "\\")
            return tgt + remainder
    return path


def _filter_cue(cue: CuePoint, options: ConversionOptions) -> Optional[CuePoint]:
    if cue.cue_type == CueType.LOOP or (cue.is_loop and cue.cue_type != CueType.HOT_CUE):
        if not options.include_loops:
            return None
    elif cue.cue_type == CueType.HOT_CUE:
        if cue.is_loop and not options.include_loops and not options.include_hot_cues:
            return None
        if not options.include_hot_cues:
            return None
    elif cue.cue_type == CueType.MEMORY_CUE:
        if not options.include_memory_cues:
            return None

    offset = float(options.cue_offset_ms or 0.0)
    new_pos = max(0.0, cue.position_ms + offset)
    new_end = max(0.0, cue.end_ms + offset) if cue.end_ms is not None else None
    new_color = copy.deepcopy(cue.color) if options.include_colors else None
    return CuePoint(
        position_ms=new_pos,
        cue_type=cue.cue_type,
        slot=cue.slot,
        end_ms=new_end,
        name=cue.name,
        color=new_color,
        active_loop=cue.active_loop,
    )


_STEM_FILE_TYPES = {"stems", "stem", "stem.m4a", "stem.mp4"}
_STEM_EXTENSIONS = (".stems", ".stem.m4a", ".stem.mp4")
_STEM_PATH_PREFIXES = (
    "stems/",
    "./stems/",
    "../stems/",
    "../engine library/stems/",
    "engine library/stems/",
    "/engine library/stems/",
)


def is_engine_stem_track(file_path: str, file_type: str = "", filename: str = "") -> bool:
    """Return True if a track represents an Engine DJ pre-rendered Stem asset."""
    if file_type and file_type.strip().lower() in _STEM_FILE_TYPES:
        return True
    for candidate in (file_path, filename):
        if not candidate:
            continue
        norm = candidate.strip().replace("\\", "/").lower()
        if norm.endswith(_STEM_EXTENSIONS):
            return True
        if norm.startswith(_STEM_PATH_PREFIXES) or "/engine library/stems/" in norm:
            return True
    return False


def _prune_playlist_track_ids(node: PlaylistNode, removed_ids: set[str]) -> None:
    if node.track_ids:
        node.track_ids = [tid for tid in node.track_ids if tid not in removed_ids]
    for child in node.children:
        _prune_playlist_track_ids(child, removed_ids)


def prepare_library_for_conversion(library: Library, options: ConversionOptions) -> Library:
    """Return a converted/filtered copy of library ready to be written by target adapters."""
    if options.selected_playlists is not None:
        lib = library.filter_by_playlists(set(options.selected_playlists))
    else:
        lib = copy.deepcopy(library)

    stem_ids = {
        tid
        for tid, tr in lib.tracks.items()
        if is_engine_stem_track(
            tr.file_path,
            str(tr.extra.get("file_type") or ""),
            str(tr.extra.get("filename") or ""),
        )
    }
    if stem_ids:
        for tid in stem_ids:
            lib.tracks.pop(tid, None)
        _prune_playlist_track_ids(lib.root_playlist, stem_ids)
        msg = (
            f"Ignored {len(stem_ids)} Engine DJ stem track(s) during conversion "
            "(base audio tracks remain synced)."
        )
        if msg not in lib.warnings:
            lib.warnings.append(msg)

    offset = float(options.cue_offset_ms or 0.0)
    for track in lib.tracks.values():
        if options.path_remaps:
            track.file_path = apply_path_remaps(track.file_path, options.path_remaps)

        if track.musical_key and options.key_format:
            track.musical_key = normalize_key(track.musical_key, options.key_format)

        new_cues: list[CuePoint] = []
        for cue in track.cues:
            filtered_cue = _filter_cue(cue, options)
            if filtered_cue is not None:
                new_cues.append(filtered_cue)
        track.cues = new_cues

        if options.include_beatgrids:
            if offset != 0.0 and track.beatgrid.markers:
                for m in track.beatgrid.markers:
                    m.position_ms = max(0.0, m.position_ms + offset)
        else:
            track.beatgrid = BeatGrid()

        if not options.include_colors:
            track.color = None

        if not options.include_ratings_plays:
            track.rating = 0
            track.play_count = 0

    if not options.include_playlists:
        lib.root_playlist = PlaylistNode(name="ROOT", is_folder=True)

    return lib
