"""Canonical domain models for DJCU2-Win."""

from __future__ import annotations

import copy
from dataclasses import asdict, dataclass, field
from enum import Enum
import posixpath
import re
from typing import Any, Iterator, Optional
from urllib.parse import unquote


class FormatId(str, Enum):
    """Supported DJ library / archive formats."""

    REKORDBOX_XML = "rekordbox_xml"
    REKORDBOX_USB = "rekordbox_usb"
    TRAKTOR_NML = "traktor_nml"
    SERATO = "serato"
    VIRTUALDJ = "virtualdj"
    ENGINE_DJ = "engine_dj"
    DJAY_PRO = "djay_pro"
    ITUNES_XML = "itunes_xml"
    DJCU_ARCHIVE = "djcu_archive"


class CueType(str, Enum):
    """Supported cue point / marker types."""

    HOT_CUE = "hot_cue"
    MEMORY_CUE = "memory_cue"
    LOOP = "loop"
    FADE_IN = "fade_in"
    FADE_OUT = "fade_out"
    LOAD = "load"
    GRID = "grid"


@dataclass
class RGBColor:
    """24-bit RGB color representation."""

    r: int
    g: int
    b: int

    def __post_init__(self) -> None:
        self.r = max(0, min(255, int(self.r)))
        self.g = max(0, min(255, int(self.g)))
        self.b = max(0, min(255, int(self.b)))

    def to_hex(self) -> str:
        """Return uppercase #RRGGBB string."""
        return f"#{self.r:02X}{self.g:02X}{self.b:02X}"

    def to_int(self) -> int:
        """Return 24-bit packed integer 0xRRGGBB."""
        return (self.r << 16) | (self.g << 8) | self.b

    @classmethod
    def from_hex(cls, s: str) -> "RGBColor":
        """Parse a hex color string (#RRGGBB, 0xRRGGBB, #AARRGGBB, or #RGB)."""
        cleaned = s.strip()
        if cleaned.startswith("#"):
            cleaned = cleaned[1:]
        elif cleaned.lower().startswith("0x"):
            cleaned = cleaned[2:]
        if len(cleaned) == 3:
            cleaned = "".join(ch * 2 for ch in cleaned)
        elif len(cleaned) == 8:
            # Strip alpha prefix (AARRGGBB -> RRGGBB)
            cleaned = cleaned[2:]
        if len(cleaned) != 6:
            raise ValueError(f"Invalid hex color: {s!r}")
        value = int(cleaned, 16)
        return cls((value >> 16) & 0xFF, (value >> 8) & 0xFF, value & 0xFF)

    @classmethod
    def from_int(cls, value: int) -> "RGBColor":
        """Construct RGBColor from 24-bit (or 32-bit ARGB) integer."""
        return cls((value >> 16) & 0xFF, (value >> 8) & 0xFF, value & 0xFF)


@dataclass
class CuePoint:
    """Canonical cue point, memory cue, or loop."""

    position_ms: float
    cue_type: CueType = CueType.HOT_CUE
    slot: Optional[int] = None
    end_ms: Optional[float] = None
    name: str = ""
    color: Optional[RGBColor] = None
    active_loop: bool = False

    @property
    def is_loop(self) -> bool:
        """Return True if this cue represents a loop region."""
        return self.cue_type == CueType.LOOP or (
            self.end_ms is not None and self.end_ms > self.position_ms
        )


@dataclass
class BeatMarker:
    """Single beatgrid anchor marker."""

    position_ms: float
    bpm: float
    beat_number: int = 1
    meter: str = "4/4"


@dataclass
class BeatGrid:
    """Static or dynamic (multi-anchor) beatgrid."""

    markers: list[BeatMarker] = field(default_factory=list)
    locked: bool = False

    @property
    def is_dynamic(self) -> bool:
        """Return True when the beatgrid contains multiple anchor markers."""
        return len(self.markers) > 1

    @property
    def primary_bpm(self) -> Optional[float]:
        """Return the BPM of the first beat marker, if any."""
        return self.markers[0].bpm if self.markers else None

    @property
    def first_beat_ms(self) -> Optional[float]:
        """Return the position (ms) of the first beat marker, if any."""
        return self.markers[0].position_ms if self.markers else None


def canonicalize_path(path: str) -> str:
    """Normalize a local (Windows or POSIX), UNC, or file:// path into a comparable lowercase key."""
    if not path:
        return ""
    raw = path.strip()
    if raw.lower().startswith("file://"):
        # Handle file://localhost/C:/..., file:///C:/..., file://localhost/home/..., file:///home/...
        rest = raw[7:]
        if rest.lower().startswith("localhost/"):
            rest = rest[len("localhost") :]  # keep leading "/" for POSIX paths
        if rest.startswith("/") and len(rest) > 2 and rest[2] == ":" and rest[1].isalpha():
            rest = rest[1:]
        raw = unquote(rest)
    is_unc = raw.startswith("\\\\") or (raw.startswith("//") and not raw.startswith("///"))
    norm = raw.replace("\\", "/")
    norm = re.sub(r"/+", "/", norm)
    if is_unc and not norm.startswith("//"):
        norm = "/" + norm
    if is_unc:
        body = posixpath.normpath(norm[2:])
        result = "//" + body.lstrip("/")
    else:
        result = posixpath.normpath(norm)
    return result.lower()


@dataclass
class Track:
    """Canonical track metadata, cues, and beatgrid."""

    track_id: str
    file_path: str
    title: str = ""
    artist: str = ""
    album: str = ""
    genre: str = ""
    grouping: str = ""
    remixer: str = ""
    label: str = ""
    composer: str = ""
    comment: str = ""
    bpm: Optional[float] = None
    musical_key: str = ""
    duration_ms: Optional[float] = None
    sample_rate: int = 44100
    bitrate: Optional[int] = None
    file_size: Optional[int] = None
    year: Optional[int] = None
    track_number: Optional[int] = None
    rating: int = 0
    play_count: int = 0
    color: Optional[RGBColor] = None
    date_added: Optional[str] = None
    cues: list[CuePoint] = field(default_factory=list)
    beatgrid: BeatGrid = field(default_factory=BeatGrid)
    energy: Optional[int] = None
    loudness_lufs: Optional[float] = None
    true_peak_dbtp: Optional[float] = None
    gain_db: Optional[float] = None
    extra: dict[str, Any] = field(default_factory=dict)

    def canonical_path_key(self) -> str:
        """Return a normalized lowercase path key for cross-library track matching."""
        return canonicalize_path(self.file_path)


@dataclass
class PlaylistNode:
    """Hierarchical playlist or folder node."""

    name: str
    is_folder: bool = False
    track_ids: list[str] = field(default_factory=list)
    children: list["PlaylistNode"] = field(default_factory=list)
    node_id: str = ""
    smart_rules: Optional[dict[str, Any]] = None

    def iter_playlists(self, include_folders: bool = False) -> Iterator[tuple[str, "PlaylistNode"]]:
        """Yield (slash_path, node) pairs for all playlists beneath this node."""

        def _walk(node: PlaylistNode, prefix: str, is_root: bool) -> Iterator[tuple[str, PlaylistNode]]:
            if is_root and node.is_folder and node.name.upper() == "ROOT":
                for child in node.children:
                    yield from _walk(child, "", False)
                return
            current_path = f"{prefix}/{node.name}" if prefix else node.name
            if not node.is_folder:
                yield (current_path, node)
            elif include_folders:
                yield (current_path, node)
            for child in node.children:
                yield from _walk(child, current_path, False)

        yield from _walk(self, "", True)


@dataclass
class Library:
    """Canonical DJ library container."""

    source_format: FormatId
    source_path: str = ""
    tracks: dict[str, Track] = field(default_factory=dict)
    root_playlist: PlaylistNode = field(
        default_factory=lambda: PlaylistNode(name="ROOT", is_folder=True)
    )
    metadata: dict[str, Any] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    def add_track(self, track: Track) -> None:
        """Insert or replace a track keyed by track_id."""
        self.tracks[track.track_id] = track

    def find_track_by_path(self, path: str) -> Optional[Track]:
        """Find a track whose canonical path matches the supplied path."""
        target_key = canonicalize_path(path)
        if not target_key:
            return None
        for track in self.tracks.values():
            if track.canonical_path_key() == target_key:
                return track
        return None

    def filter_by_playlists(self, playlist_paths: set[str]) -> "Library":
        """Return a new Library containing only the selected playlists and their tracks."""
        normalized_targets = {p.strip("/") for p in playlist_paths if p and p.strip("/")}
        kept_track_ids: set[str] = set()

        def _filter_node(node: PlaylistNode, prefix: str, is_root: bool) -> Optional[PlaylistNode]:
            if is_root and node.is_folder and node.name.upper() == "ROOT":
                new_children: list[PlaylistNode] = []
                for child in node.children:
                    filtered = _filter_node(child, "", False)
                    if filtered is not None:
                        new_children.append(filtered)
                return PlaylistNode(
                    name=node.name,
                    is_folder=True,
                    track_ids=[],
                    children=new_children,
                    node_id=node.node_id,
                    smart_rules=copy.deepcopy(node.smart_rules),
                )

            current_path = f"{prefix}/{node.name}" if prefix else node.name
            direct_match = current_path in normalized_targets
            ancestor_match = any(
                current_path.startswith(target + "/") for target in normalized_targets
            )

            if not node.is_folder:
                if direct_match or ancestor_match:
                    kept_track_ids.update(node.track_ids)
                    return PlaylistNode(
                        name=node.name,
                        is_folder=False,
                        track_ids=list(node.track_ids),
                        children=[],
                        node_id=node.node_id,
                        smart_rules=copy.deepcopy(node.smart_rules),
                    )
                return None

            new_children = []
            for child in node.children:
                filtered = _filter_node(child, current_path, False)
                if filtered is not None:
                    new_children.append(filtered)
            keep_folder_tracks = (direct_match or ancestor_match) and bool(node.track_ids)
            if keep_folder_tracks:
                kept_track_ids.update(node.track_ids)
            if direct_match or new_children or keep_folder_tracks:
                return PlaylistNode(
                    name=node.name,
                    is_folder=True,
                    track_ids=list(node.track_ids) if keep_folder_tracks else [],
                    children=new_children,
                    node_id=node.node_id,
                    smart_rules=copy.deepcopy(node.smart_rules),
                )
            return None

        filtered_root = _filter_node(self.root_playlist, "", True)
        if filtered_root is None:
            filtered_root = PlaylistNode(name="ROOT", is_folder=True)

        filtered_tracks: dict[str, Track] = {
            tid: copy.deepcopy(track)
            for tid, track in self.tracks.items()
            if tid in kept_track_ids
        }

        return Library(
            source_format=self.source_format,
            source_path=self.source_path,
            tracks=filtered_tracks,
            root_playlist=filtered_root,
            metadata=copy.deepcopy(self.metadata),
            warnings=list(self.warnings),
        )


@dataclass
class PathRemapRule:
    """Prefix replacement rule for remapping audio file paths across machines/drives."""

    source_prefix: str
    target_prefix: str


class NormalizationMode(str, Enum):
    """Volume normalization mode for library conversion and USB sync."""

    OFF = "off"
    METADATA = "metadata"
    AUDIO = "audio"
    BOTH = "both"


@dataclass
class ConversionOptions:
    """Configuration flags controlling filtering, enrichment, translation, and write behavior."""

    selected_playlists: Optional[list[str]] = None
    incremental_merge: bool = True
    include_hot_cues: bool = True
    include_memory_cues: bool = True
    include_loops: bool = True
    include_beatgrids: bool = True
    include_colors: bool = True
    include_ratings_plays: bool = True
    include_playlists: bool = True
    key_format: str = "camelot"
    enrich_mixed_in_key: bool = False
    mik_override_key: bool = False
    mik_import_cues: bool = True
    cue_offset_ms: float = 0.0
    path_remaps: list[PathRemapRule] = field(default_factory=list)
    create_backup: bool = True
    backup_dir: Optional[str] = None
    dry_run: bool = False
    bundle_audio_in_archive: bool = False
    normalization_mode: NormalizationMode = NormalizationMode.OFF
    target_lufs: float = -9.0
    true_peak_dbtp: float = -1.0
    write_replaygain_tags: bool = False
    normalized_audio_dir: Optional[str] = None


@dataclass
class TargetResult:
    """Per-target execution statistics and status."""

    target_format: FormatId
    target_path: str
    success: bool
    tracks_written: int = 0
    tracks_updated: int = 0
    tracks_added: int = 0
    playlists_written: int = 0
    hot_cues_written: int = 0
    memory_cues_written: int = 0
    loops_written: int = 0
    beatgrids_written: int = 0
    dynamic_beatgrids_written: int = 0
    backup_path: Optional[str] = None
    warnings: list[str] = field(default_factory=list)
    error: Optional[str] = None
    dry_run: bool = False


@dataclass
class ConversionReport:
    """Aggregate report produced by ConversionEngine.convert()."""

    source_format: FormatId
    source_path: str
    started_at: str
    finished_at: str
    total_source_tracks: int
    selected_tracks: int
    mik_enriched_tracks: int = 0
    tracks_normalized_metadata: int = 0
    tracks_normalized_audio: int = 0
    results: list[TargetResult] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Serialize the conversion report into JSON-friendly dictionaries."""
        data = asdict(self)
        data["source_format"] = self.source_format.value
        for res in data.get("results", []):
            fmt = res.get("target_format")
            if isinstance(fmt, FormatId):
                res["target_format"] = fmt.value
        return data

    def to_markdown(self) -> str:
        """Render a human-readable Markdown summary of the conversion run."""
        lines = [
            "# DJCU2-Win Conversion Report",
            "",
            f"- **Source Format:** `{self.source_format.value}`",
            f"- **Source Path:** `{self.source_path}`",
            f"- **Started:** {self.started_at}",
            f"- **Finished:** {self.finished_at}",
            f"- **Source Tracks:** {self.total_source_tracks}",
            f"- **Selected Tracks:** {self.selected_tracks}",
            f"- **Mixed In Key Enriched:** {self.mik_enriched_tracks}",
            f"- **Tracks Normalized (Metadata):** {self.tracks_normalized_metadata}",
            f"- **Tracks Normalized (Audio):** {self.tracks_normalized_audio}",
            "",
            "## Targets",
            "",
            "| Format | Target Path | Status | Tracks (Add/Upd) | Playlists | Hot Cues | Mem Cues | Loops | Beatgrids (Dyn) |",
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
        for r in self.results:
            status = "DRY-RUN OK" if (r.success and r.dry_run) else ("OK" if r.success else f"FAILED: {r.error or ''}")
            lines.append(
                f"| `{r.target_format.value}` | `{r.target_path}` | {status} | "
                f"{r.tracks_written} ({r.tracks_added}/{r.tracks_updated}) | {r.playlists_written} | "
                f"{r.hot_cues_written} | {r.memory_cues_written} | {r.loops_written} | "
                f"{r.beatgrids_written} ({r.dynamic_beatgrids_written}) |"
            )
            for w in r.warnings:
                lines.append(f"  - Warning ({r.target_format.value}): {w}")
        return "\n".join(lines)
