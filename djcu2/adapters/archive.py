"""Open-standard .djcu ZIP archive adapter with canonical manifest.json v1 and SHA-256 checksums."""

from __future__ import annotations

import copy
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
from typing import Any, Optional
import zipfile

from djcu2.adapters.base import AdapterCapabilities, BaseAdapter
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
    TargetResult,
    Track,
)
from djcu2.core.translate import prepare_library_for_conversion


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_json(obj: Any) -> str:
    canonical = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return _sha256_bytes(canonical.encode("utf-8"))


def _safe_filename(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("_")
    return cleaned or "track"


def _serialize_cue(cue: CuePoint, include_colors: bool) -> dict[str, Any]:
    return {
        "position_ms": cue.position_ms,
        "cue_type": cue.cue_type.value,
        "slot": cue.slot,
        "end_ms": cue.end_ms,
        "name": cue.name,
        "color": cue.color.to_hex() if (cue.color and include_colors) else None,
        "active_loop": cue.active_loop,
    }


def _deserialize_cue(raw: dict[str, Any]) -> CuePoint:
    color_val = raw.get("color")
    color = RGBColor.from_hex(color_val) if color_val else None
    ctype_str = str(raw.get("cue_type", "hot_cue"))
    ctype = CueType(ctype_str) if ctype_str in {t.value for t in CueType} else CueType.HOT_CUE
    return CuePoint(
        position_ms=float(raw.get("position_ms", 0.0)),
        cue_type=ctype,
        slot=raw.get("slot"),
        end_ms=float(raw["end_ms"]) if raw.get("end_ms") is not None else None,
        name=str(raw.get("name", "")),
        color=color,
        active_loop=bool(raw.get("active_loop", False)),
    )


def _serialize_track(
    track: Track,
    options: ConversionOptions,
    bundled_arcname: Optional[str] = None,
) -> dict[str, Any]:
    extra_out = dict(track.extra)
    if bundled_arcname:
        extra_out["bundled_audio_path"] = bundled_arcname
    return {
        "track_id": track.track_id,
        "file_path": track.file_path,
        "title": track.title,
        "artist": track.artist,
        "album": track.album,
        "genre": track.genre,
        "grouping": track.grouping,
        "remixer": track.remixer,
        "label": track.label,
        "composer": track.composer,
        "comment": track.comment,
        "bpm": track.bpm,
        "musical_key": track.musical_key,
        "duration_ms": track.duration_ms,
        "sample_rate": track.sample_rate,
        "bitrate": track.bitrate,
        "file_size": track.file_size,
        "year": track.year,
        "track_number": track.track_number,
        "rating": track.rating if options.include_ratings_plays else 0,
        "play_count": track.play_count if options.include_ratings_plays else 0,
        "color": track.color.to_hex() if (track.color and options.include_colors) else None,
        "date_added": track.date_added,
        "energy": track.energy,
        "loudness_lufs": track.loudness_lufs,
        "true_peak_dbtp": track.true_peak_dbtp,
        "gain_db": track.gain_db,
        "cues": [_serialize_cue(c, options.include_colors) for c in track.cues],
        "beatgrid": {
            "locked": track.beatgrid.locked,
            "markers": [
                {
                    "position_ms": m.position_ms,
                    "bpm": m.bpm,
                    "beat_number": m.beat_number,
                    "meter": m.meter,
                }
                for m in track.beatgrid.markers
            ],
        }
        if options.include_beatgrids
        else {"locked": False, "markers": []},
        "extra": extra_out,
    }


def _deserialize_track(raw: dict[str, Any]) -> Track:
    bg_raw = raw.get("beatgrid") or {}
    markers = [
        BeatMarker(
            position_ms=float(m.get("position_ms", 0.0)),
            bpm=float(m.get("bpm", 120.0)),
            beat_number=int(m.get("beat_number", 1)),
            meter=str(m.get("meter", "4/4")),
        )
        for m in bg_raw.get("markers", [])
    ]
    color_val = raw.get("color")
    return Track(
        track_id=str(raw["track_id"]),
        file_path=str(raw.get("file_path", "")),
        title=str(raw.get("title", "")),
        artist=str(raw.get("artist", "")),
        album=str(raw.get("album", "")),
        genre=str(raw.get("genre", "")),
        grouping=str(raw.get("grouping", "")),
        remixer=str(raw.get("remixer", "")),
        label=str(raw.get("label", "")),
        composer=str(raw.get("composer", "")),
        comment=str(raw.get("comment", "")),
        bpm=float(raw["bpm"]) if raw.get("bpm") is not None else None,
        musical_key=str(raw.get("musical_key", "")),
        duration_ms=float(raw["duration_ms"]) if raw.get("duration_ms") is not None else None,
        sample_rate=int(raw.get("sample_rate", 44100) or 44100),
        bitrate=int(raw["bitrate"]) if raw.get("bitrate") is not None else None,
        file_size=int(raw["file_size"]) if raw.get("file_size") is not None else None,
        year=int(raw["year"]) if raw.get("year") is not None else None,
        track_number=int(raw["track_number"]) if raw.get("track_number") is not None else None,
        rating=int(raw.get("rating", 0) or 0),
        play_count=int(raw.get("play_count", 0) or 0),
        color=RGBColor.from_hex(color_val) if color_val else None,
        date_added=raw.get("date_added"),
        cues=[_deserialize_cue(c) for c in raw.get("cues", [])],
        beatgrid=BeatGrid(markers=markers, locked=bool(bg_raw.get("locked", False))),
        energy=int(raw["energy"]) if raw.get("energy") is not None else None,
        loudness_lufs=(
            float(raw["loudness_lufs"]) if raw.get("loudness_lufs") is not None else None
        ),
        true_peak_dbtp=(
            float(raw["true_peak_dbtp"]) if raw.get("true_peak_dbtp") is not None else None
        ),
        gain_db=float(raw["gain_db"]) if raw.get("gain_db") is not None else None,
        extra=dict(raw.get("extra") or {}),
    )


def _serialize_playlist(node: PlaylistNode) -> dict[str, Any]:
    return {
        "name": node.name,
        "is_folder": node.is_folder,
        "track_ids": list(node.track_ids),
        "node_id": node.node_id,
        "smart_rules": node.smart_rules,
        "children": [_serialize_playlist(c) for c in node.children],
    }


def _deserialize_playlist(raw: dict[str, Any]) -> PlaylistNode:
    return PlaylistNode(
        name=str(raw.get("name", "ROOT")),
        is_folder=bool(raw.get("is_folder", False)),
        track_ids=[str(t) for t in raw.get("track_ids", [])],
        children=[_deserialize_playlist(c) for c in raw.get("children", [])],
        node_id=str(raw.get("node_id", "")),
        smart_rules=raw.get("smart_rules"),
    )


def _normalize_playlist_node(node: PlaylistNode, is_root: bool = False) -> PlaylistNode:
    """Return a clean copy of the playlist tree, splitting hybrid folder+tracks into '(Tracks)'."""
    norm_children = [_normalize_playlist_node(c, is_root=False) for c in node.children]
    if is_root:
        return PlaylistNode(
            name=node.name,
            is_folder=True,
            track_ids=[],
            children=norm_children,
            node_id=node.node_id,
            smart_rules=copy.deepcopy(node.smart_rules),
        )
    if node.is_folder or norm_children:
        children_out: list[PlaylistNode] = []
        if node.track_ids:
            children_out.append(
                PlaylistNode(
                    name=f"{node.name} (Tracks)",
                    is_folder=False,
                    track_ids=list(node.track_ids),
                )
            )
        children_out.extend(norm_children)
        return PlaylistNode(
            name=node.name,
            is_folder=True,
            track_ids=[],
            children=children_out,
            node_id=node.node_id,
            smart_rules=copy.deepcopy(node.smart_rules),
        )
    return PlaylistNode(
        name=node.name,
        is_folder=False,
        track_ids=list(node.track_ids),
        children=[],
        node_id=node.node_id,
        smart_rules=copy.deepcopy(node.smart_rules),
    )


def _merge_playlist_trees(
    dst_children: list[PlaylistNode],
    src_children: list[PlaylistNode],
    id_remap: dict[str, str],
) -> None:
    """Merge src_children into dst_children, keeping incoming sibling order first and untouched existing nodes after."""
    merged: list[PlaylistNode] = []
    matched_indices: set[int] = set()

    for src_node in src_children:
        match_idx = next(
            (
                idx
                for idx, n in enumerate(dst_children)
                if idx not in matched_indices
                and n.name == src_node.name
                and n.is_folder == src_node.is_folder
            ),
            None,
        )
        if match_idx is not None:
            matched_indices.add(match_idx)
            match = dst_children[match_idx]
        else:
            match = None

        if src_node.is_folder:
            if match is None:
                match = PlaylistNode(name=src_node.name, is_folder=True, node_id=src_node.node_id)
            _merge_playlist_trees(match.children, src_node.children, id_remap)
            merged.append(match)
        else:
            mapped_ids = [id_remap.get(tid, tid) for tid in src_node.track_ids]
            if match is None:
                merged.append(
                    PlaylistNode(
                        name=src_node.name,
                        is_folder=False,
                        track_ids=mapped_ids,
                        node_id=src_node.node_id,
                        smart_rules=copy.deepcopy(src_node.smart_rules),
                    )
                )
            else:
                match.track_ids = mapped_ids
                if src_node.smart_rules is not None:
                    match.smart_rules = copy.deepcopy(src_node.smart_rules)
                merged.append(match)

    for idx, dst_node in enumerate(dst_children):
        if idx not in matched_indices:
            merged.append(dst_node)

    dst_children[:] = merged


class DJCUArchiveAdapter(BaseAdapter):
    """Read/write adapter for open-standard .djcu ZIP archives."""

    format_id = FormatId.DJCU_ARCHIVE
    display_name = "DJCU Archive (.djcu)"
    description = "Open-standard .djcu ZIP archive with manifest.json v1, SHA-256 checksums, and optional audio"
    capabilities = AdapterCapabilities(
        can_read=True,
        can_write=True,
        supports_hot_cues=True,
        supports_memory_cues=True,
        supports_loops=True,
        supports_dynamic_beatgrid=True,
        supports_track_colors=True,
        supports_cue_colors=True,
        supports_nested_playlists=True,
        default_extension=".djcu",
        is_directory_target=False,
    )

    def detect_default_paths(self) -> list[str]:
        """Detect .djcu archive files in the default DJCU2-Exports directory."""
        export_dir = Path.home() / "Music" / "DJCU2-Exports"
        if not export_dir.is_dir():
            return []
        return [str(p) for p in sorted(export_dir.glob("*.djcu")) if p.is_file()]

    def read(self, source_path: str) -> Library:
        """Read a .djcu ZIP archive strictly read-only and verify SHA-256 checksums."""
        src = Path(source_path)
        if not src.is_file():
            raise FileNotFoundError(f"DJCU archive not found: {source_path}")

        warnings: list[str] = []
        checksums_ok = True
        with zipfile.ZipFile(src, "r") as zf:
            if "manifest.json" not in zf.namelist():
                raise ValueError(f"Missing manifest.json in archive: {source_path}")
            manifest = json.loads(zf.read("manifest.json").decode("utf-8"))

            schema_ver = manifest.get("schema_version")
            if schema_ver != 1:
                warnings.append(f"Unexpected manifest schema_version={schema_ver!r} (expected 1)")

            tracks_raw = manifest.get("tracks", [])
            root_raw = manifest.get("root_playlist", {"name": "ROOT", "is_folder": True, "children": []})
            checksums = manifest.get("checksums", {})

            if "tracks_sha256" in checksums and checksums["tracks_sha256"] != _sha256_json(tracks_raw):
                checksums_ok = False
                warnings.append("SHA-256 mismatch on manifest tracks payload")
            if "playlists_sha256" in checksums and checksums["playlists_sha256"] != _sha256_json(root_raw):
                checksums_ok = False
                warnings.append("SHA-256 mismatch on manifest playlists payload")

            audio_checksums = checksums.get("audio_files", {})
            for arc_path, expected_digest in audio_checksums.items():
                if arc_path not in zf.namelist():
                    checksums_ok = False
                    warnings.append(f"Missing bundled audio file in archive: {arc_path}")
                    continue
                actual_digest = _sha256_bytes(zf.read(arc_path))
                if actual_digest != expected_digest:
                    checksums_ok = False
                    warnings.append(f"SHA-256 mismatch for bundled audio {arc_path}")

        lib = Library(
            source_format=FormatId.DJCU_ARCHIVE,
            source_path=str(source_path),
            root_playlist=_deserialize_playlist(root_raw),
            metadata={
                **dict(manifest.get("metadata") or {}),
                "schema_version": schema_ver,
                "checksums": checksums,
                "checksums_verified": checksums_ok,
                "bundled_audio_count": len(checksums.get("audio_files", {})),
            },
            warnings=warnings,
        )
        for tr_raw in tracks_raw:
            lib.add_track(_deserialize_track(tr_raw))
        return lib

    def write(
        self,
        library: Library,
        target_path: str,
        options: ConversionOptions,
    ) -> TargetResult:
        """Write canonical Library into a .djcu ZIP archive."""
        prepared = prepare_library_for_conversion(library, options)
        out_path = Path(target_path)
        result = TargetResult(
            target_format=FormatId.DJCU_ARCHIVE,
            target_path=str(out_path),
            success=True,
            dry_run=options.dry_run,
        )

        existing_lib: Optional[Library] = None
        existing_paths: set[str] = set()
        if options.incremental_merge and out_path.is_file():
            try:
                existing_lib = self.read(str(out_path))
                existing_paths = {t.canonical_path_key() for t in existing_lib.tracks.values()}
            except Exception:
                existing_lib = None

        for track in prepared.tracks.values():
            if track.canonical_path_key() in existing_paths:
                result.tracks_updated += 1
            else:
                result.tracks_added += 1
            result.tracks_written += 1

            for cue in track.cues:
                if cue.cue_type == CueType.HOT_CUE and options.include_hot_cues:
                    result.hot_cues_written += 1
                elif cue.cue_type == CueType.MEMORY_CUE and options.include_memory_cues:
                    result.memory_cues_written += 1
                elif (cue.cue_type == CueType.LOOP or cue.is_loop) and options.include_loops:
                    result.loops_written += 1
            if options.include_beatgrids and (track.beatgrid.markers or track.bpm):
                result.beatgrids_written += 1
                if track.beatgrid.is_dynamic:
                    result.dynamic_beatgrids_written += 1

        if options.include_playlists:
            prepared.root_playlist = _normalize_playlist_node(prepared.root_playlist, is_root=True)
            result.playlists_written = sum(1 for _ in prepared.root_playlist.iter_playlists())

        # Merge tracks/playlists when incremental_merge=True
        merged_tracks: dict[str, Track] = {}
        existing_by_path: dict[str, str] = {}
        merged_root = PlaylistNode(name="ROOT", is_folder=True)
        if existing_lib is not None:
            for t in existing_lib.tracks.values():
                t_copy = copy.deepcopy(t)
                merged_tracks[t_copy.track_id] = t_copy
                ckey = t_copy.canonical_path_key()
                if ckey:
                    existing_by_path[ckey] = t_copy.track_id
            merged_root.children.extend(existing_lib.root_playlist.children)

        incoming_id_remap: dict[str, str] = {}
        next_track_num = len(merged_tracks) + 1
        for t in prepared.tracks.values():
            ckey = t.canonical_path_key()
            matched_id = existing_by_path.get(ckey) if ckey else None
            t_copy = copy.deepcopy(t)
            if matched_id is not None:
                t_copy.track_id = matched_id
                merged_tracks[matched_id] = t_copy
                incoming_id_remap[t.track_id] = matched_id
            else:
                new_tid = t_copy.track_id
                if not new_tid or new_tid in merged_tracks:
                    while f"djcu_{next_track_num}" in merged_tracks:
                        next_track_num += 1
                    new_tid = f"djcu_{next_track_num}"
                    t_copy.track_id = new_tid
                merged_tracks[new_tid] = t_copy
                if ckey:
                    existing_by_path[ckey] = new_tid
                incoming_id_remap[t.track_id] = new_tid

        if options.include_playlists:
            _merge_playlist_trees(
                merged_root.children, prepared.root_playlist.children, incoming_id_remap
            )

        # Collect optional audio files to bundle
        audio_entries: list[tuple[str, Path, str]] = []
        bundled_map: dict[str, str] = {}
        audio_checksums: dict[str, str] = {}
        for track in merged_tracks.values():
            if options.bundle_audio_in_archive and track.file_path:
                audio_file = Path(track.file_path)
                if audio_file.is_file():
                    arc_name = f"audio/{_safe_filename(track.track_id)}_{audio_file.name}"
                    digest = _sha256_bytes(audio_file.read_bytes())
                    audio_entries.append((arc_name, audio_file, digest))
                    bundled_map[track.track_id] = arc_name
                    audio_checksums[arc_name] = digest
                else:
                    result.warnings.append(
                        f"Audio file not found for bundling: {track.file_path}"
                    )

        if options.dry_run:
            return result

        serialized_tracks = [
            _serialize_track(t, options, bundled_map.get(t.track_id))
            for t in merged_tracks.values()
        ]
        serialized_root = _serialize_playlist(merged_root)

        manifest = {
            "schema_version": 1,
            "format": "djcu_archive",
            "created_at": datetime.now(timezone.utc).isoformat(),
            "source_format": prepared.source_format.value,
            "source_path": prepared.source_path,
            "checksums": {
                "tracks_sha256": _sha256_json(serialized_tracks),
                "playlists_sha256": _sha256_json(serialized_root),
                "audio_files": audio_checksums,
            },
            "tracks": serialized_tracks,
            "root_playlist": serialized_root,
            "metadata": dict(prepared.metadata),
        }

        out_path.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(out_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr(
                "manifest.json",
                json.dumps(manifest, indent=2, ensure_ascii=False).encode("utf-8"),
            )
            for arc_name, audio_file, _digest in audio_entries:
                zf.write(audio_file, arcname=arc_name)

        return result
