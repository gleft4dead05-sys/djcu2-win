"""Pioneer / AlphaTheta Rekordbox XML (DJ_PLAYLISTS) adapter."""

from __future__ import annotations

import copy
import os
from pathlib import Path
import posixpath
from typing import Optional
import xml.etree.ElementTree as ET

from djcu2.adapters.base import (
    AdapterCapabilities,
    BaseAdapter,
    dedup_paths,
    file_uri_to_path,
    is_linux_platform,
    is_macos_platform,
    iter_wine_user_dirs,
    path_to_file_uri,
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
    RGBColor,
    TargetResult,
    Track,
    canonicalize_path,
)
from djcu2.core.translate import (
    apply_path_remaps,
    nearest_rekordbox_color,
    normalize_key,
)

PRODUCT_NAME = "rekordbox"
PRODUCT_VERSION = "6.0.0"
PRODUCT_COMPANY = "AlphaTheta"

_RATING_STEPS = (0, 51, 102, 153, 204, 255)

_KIND_BY_EXT = {
    ".mp3": "MP3 File",
    ".m4a": "M4A File",
    ".mp4": "M4A File",
    ".aac": "AAC File",
    ".wav": "WAV File",
    ".aif": "AIFF File",
    ".aiff": "AIFF File",
    ".flac": "FLAC File",
    ".ogg": "OGG File",
    ".alac": "ALAC File",
}


def _parse_float(value: Optional[str]) -> Optional[float]:
    if value is None or not str(value).strip():
        return None
    try:
        return float(value)
    except ValueError:
        return None


def _parse_int(value: Optional[str]) -> Optional[int]:
    f = _parse_float(value)
    return int(round(f)) if f is not None else None


def _rating_from_xml(value: Optional[str]) -> int:
    raw = _parse_int(value)
    if raw is None or raw <= 0:
        return 0
    if raw <= 5:
        return raw
    return max(0, min(5, round(raw / 51)))


def _rating_to_xml(stars: int) -> int:
    clamped = max(0, min(5, int(stars or 0)))
    return _RATING_STEPS[clamped]


def _parse_rgb_attrs(el: ET.Element) -> Optional[RGBColor]:
    r_str, g_str, b_str = el.get("Red"), el.get("Green"), el.get("Blue")
    if r_str is None or g_str is None or b_str is None:
        return None
    try:
        return RGBColor(int(r_str), int(g_str), int(b_str))
    except ValueError:
        return None


def _kind_for_path(path: str) -> str:
    ext = posixpath.splitext((path or "").replace("\\", "/"))[1].lower()
    if ext in _KIND_BY_EXT:
        return _KIND_BY_EXT[ext]
    return f"{ext[1:].upper()} File" if ext else ""


def _fmt_seconds(ms: float) -> str:
    return f"{float(ms) / 1000.0:.3f}"


def _parse_metro_beats(metro: Optional[str]) -> int:
    if not metro:
        return 4
    try:
        return max(1, int(str(metro).split("/")[0]))
    except (ValueError, IndexError):
        return 4


def _location_to_path(location: str) -> str:
    return file_uri_to_path(location)


def _path_to_location(path: str) -> str:
    return path_to_file_uri(path)


def _parse_track_element(el: ET.Element) -> Track:
    tid = (el.get("TrackID") or "").strip()
    location = el.get("Location", "")
    file_path = _location_to_path(location) if location else ""

    year = _parse_int(el.get("Year"))
    track_number = _parse_int(el.get("TrackNumber"))
    total_time_s = _parse_float(el.get("TotalTime"))
    duration_ms = (total_time_s * 1000.0) if (total_time_s is not None and total_time_s > 0) else None
    bpm_val = _parse_float(el.get("AverageBpm"))
    bpm = bpm_val if (bpm_val is not None and bpm_val > 0) else None

    sample_rate = _parse_int(el.get("SampleRate")) or 44100
    bitrate = _parse_int(el.get("BitRate"))
    if bitrate is not None and bitrate <= 0:
        bitrate = None
    file_size = _parse_int(el.get("Size"))
    if file_size is not None and file_size <= 0:
        file_size = None

    color: Optional[RGBColor] = None
    colour_str = el.get("Colour")
    if colour_str:
        try:
            color = RGBColor.from_hex(colour_str)
        except ValueError:
            color = None

    raw_key = (el.get("Tonality") or "").strip()
    musical_key = normalize_key(raw_key, "camelot") or raw_key if raw_key else ""

    markers: list[BeatMarker] = []
    for tempo_el in el.findall("TEMPO"):
        inizio_s = _parse_float(tempo_el.get("Inizio"))
        tempo_bpm = _parse_float(tempo_el.get("Bpm"))
        if inizio_s is None or tempo_bpm is None or tempo_bpm <= 0:
            continue
        metro = (tempo_el.get("Metro") or "4/4").strip() or "4/4"
        beats_in_bar = _parse_metro_beats(metro)
        battito = _parse_int(tempo_el.get("Battito")) or 1
        beat_number = max(1, min(beats_in_bar, battito))
        markers.append(
            BeatMarker(
                position_ms=inizio_s * 1000.0,
                bpm=tempo_bpm,
                beat_number=beat_number,
                meter=metro,
            )
        )
    markers.sort(key=lambda m: m.position_ms)
    beatgrid = BeatGrid(markers=markers, locked=False)
    if bpm is None and beatgrid.primary_bpm is not None:
        bpm = beatgrid.primary_bpm

    cues: list[CuePoint] = []
    for pm in el.findall("POSITION_MARK"):
        start_s = _parse_float(pm.get("Start"))
        if start_s is None:
            continue
        pos_ms = start_s * 1000.0
        typ = _parse_int(pm.get("Type")) or 0
        num = _parse_int(pm.get("Num"))
        slot = num if (num is not None and num >= 0) else None
        name = pm.get("Name", "") or ""
        cue_color = _parse_rgb_attrs(pm)
        end_s = _parse_float(pm.get("End"))
        end_ms = (end_s * 1000.0) if end_s is not None else None

        if typ == 4 and end_ms is not None and end_ms > pos_ms:
            cue_type = CueType.LOOP
        elif typ == 1:
            cue_type = CueType.FADE_IN
        elif typ == 2:
            cue_type = CueType.FADE_OUT
        elif typ == 3:
            cue_type = CueType.LOAD
        elif slot is not None:
            cue_type = CueType.HOT_CUE
        else:
            cue_type = CueType.MEMORY_CUE

        cues.append(
            CuePoint(
                position_ms=pos_ms,
                cue_type=cue_type,
                slot=slot,
                end_ms=end_ms if cue_type == CueType.LOOP else None,
                name=name,
                color=cue_color,
                active_loop=False,
            )
        )

    extra: dict[str, str] = {}
    mix_val = (el.get("Mix") or "").strip()
    if mix_val:
        extra["mix"] = mix_val
    disc_num = _parse_int(el.get("DiscNumber"))
    if disc_num:
        extra["disc_number"] = str(disc_num)

    return Track(
        track_id=tid,
        file_path=file_path,
        title=el.get("Name", "") or "",
        artist=el.get("Artist", "") or "",
        album=el.get("Album", "") or "",
        genre=el.get("Genre", "") or "",
        grouping=el.get("Grouping", "") or "",
        remixer=el.get("Remixer", "") or "",
        label=el.get("Label", "") or "",
        composer=el.get("Composer", "") or "",
        comment=el.get("Comments", "") or "",
        bpm=bpm,
        musical_key=musical_key,
        duration_ms=duration_ms,
        sample_rate=sample_rate,
        bitrate=bitrate,
        file_size=file_size,
        year=year if (year and year > 0) else None,
        track_number=track_number if (track_number and track_number > 0) else None,
        rating=_rating_from_xml(el.get("Rating")),
        play_count=max(0, _parse_int(el.get("PlayCount")) or 0),
        color=color,
        date_added=(el.get("DateAdded") or "").strip() or None,
        cues=cues,
        beatgrid=beatgrid,
        extra=extra,
    )


def _dedup_ids_preserve_order(track_ids: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for tid in track_ids:
        if tid not in seen:
            seen.add(tid)
            out.append(tid)
    return out


def normalize_playlist_tree_for_rekordbox(
    root: PlaylistNode,
    valid_tids: Optional[set[str]] = None,
    warnings: Optional[list[str]] = None,
    deduplicate_tracks: bool = False,
) -> None:
    """Normalize a PlaylistNode tree in-place for Rekordbox PDB/XML parity.

    - Promotes non-folder nodes with child playlists to folders.
    - Splits direct tracks on folder nodes (or ROOT) into a first child playlist
      named '<FolderName> (Tracks)' per RekordboxPlaylistTreeHelper.cs.
    """

    def _clean_tids(tids: list[str]) -> list[str]:
        filtered = [tid for tid in tids if valid_tids is None or tid in valid_tids]
        return _dedup_ids_preserve_order(filtered) if deduplicate_tracks else filtered

    def _normalize_node(node: PlaylistNode) -> None:
        is_folder = bool(node.is_folder or node.children)
        if not node.is_folder and node.children:
            node.is_folder = True
            if warnings is not None:
                warnings.append(
                    f"Playlist node '{node.name or 'Untitled'}' has child playlists; promoted to folder."
                )

        if is_folder:
            for child in node.children:
                _normalize_node(child)
            if node.track_ids:
                direct_tids = _clean_tids(node.track_ids)
                node.track_ids = []
                if direct_tids:
                    base_name = (node.name or "").strip() or "Untitled"
                    split_name = f"{base_name} (Tracks)"
                    node.children.insert(
                        0,
                        PlaylistNode(
                            name=split_name,
                            is_folder=False,
                            track_ids=direct_tids,
                        ),
                    )
                    if warnings is not None:
                        warnings.append(
                            f"Folder '{base_name}' contained {len(direct_tids)} direct track(s); "
                            f"moved into child playlist '{split_name}'."
                        )
        else:
            node.track_ids = _clean_tids(node.track_ids)

    for child in root.children:
        _normalize_node(child)

    if root.track_ids:
        root_tids = _clean_tids(root.track_ids)
        root.track_ids = []
        if root_tids:
            root.children.insert(
                0,
                PlaylistNode(
                    name="ROOT (Tracks)",
                    is_folder=False,
                    track_ids=root_tids,
                ),
            )
            if warnings is not None:
                warnings.append(
                    f"ROOT folder contained {len(root_tids)} direct track(s); "
                    "moved into top-level playlist 'ROOT (Tracks)'."
                )


def _resolve_xml_track_key(
    key: str,
    by_location: bool,
    valid_ids: set[str],
    raw_loc_to_id: dict[str, str],
    path_to_id: dict[str, str],
) -> Optional[str]:
    if not key:
        return None
    if by_location:
        if key in raw_loc_to_id:
            return raw_loc_to_id[key]
        resolved_path = _location_to_path(key)
        tid = path_to_id.get(canonicalize_path(resolved_path))
        if tid:
            return tid
        return key if key in valid_ids else None

    if key in valid_ids:
        return key
    if key in raw_loc_to_id:
        return raw_loc_to_id[key]
    resolved_path = _location_to_path(key)
    return path_to_id.get(canonicalize_path(resolved_path))


def _resolve_node_tracks(
    el: ET.Element,
    valid_ids: set[str],
    raw_loc_to_id: dict[str, str],
    path_to_id: dict[str, str],
) -> list[str]:
    by_location = (el.get("KeyType", "0") or "0").strip() == "1"
    track_ids: list[str] = []
    for tr_el in el.findall("TRACK"):
        key = tr_el.get("Key")
        if key is None:
            continue
        tid = _resolve_xml_track_key(key, by_location, valid_ids, raw_loc_to_id, path_to_id)
        if tid:
            track_ids.append(tid)
    return track_ids


def _parse_playlist_node(
    el: ET.Element,
    valid_ids: set[str],
    raw_loc_to_id: dict[str, str],
    path_to_id: dict[str, str],
    warnings: Optional[list[str]] = None,
) -> PlaylistNode:
    typ = el.get("Type", "1")
    name = el.get("Name", "") or ""
    child_els = el.findall("NODE")
    is_folder = (typ == "0") or bool(child_els)
    if typ != "0" and child_els and warnings is not None:
        warnings.append(
            f"XML playlist node '{name or 'Untitled'}' had child <NODE> elements; treated as folder."
        )

    direct_tracks = _resolve_node_tracks(el, valid_ids, raw_loc_to_id, path_to_id)
    if is_folder:
        children: list[PlaylistNode] = []
        if direct_tracks:
            base_name = name.strip() or "Untitled"
            split_name = f"{base_name} (Tracks)"
            children.append(PlaylistNode(name=split_name, is_folder=False, track_ids=direct_tracks))
            if warnings is not None:
                warnings.append(
                    f"XML folder '{base_name}' contained {len(direct_tracks)} direct track(s); "
                    f"moved into child playlist '{split_name}'."
                )
        for child in child_els:
            children.append(_parse_playlist_node(child, valid_ids, raw_loc_to_id, path_to_id, warnings))
        return PlaylistNode(name=name, is_folder=True, children=children)

    return PlaylistNode(name=name, is_folder=False, track_ids=direct_tracks)


def _assign_xml_ids(tracks: dict[str, Track]) -> dict[str, str]:
    """Map internal track IDs to unique positive integer TrackID strings."""
    id_map: dict[str, str] = {}
    used: set[int] = set()
    pending: list[str] = []
    for tid in tracks:
        if tid.isdigit() and int(tid) > 0 and int(tid) not in used:
            val = int(tid)
            used.add(val)
            id_map[tid] = str(val)
        else:
            pending.append(tid)

    next_id = 1
    for tid in pending:
        while next_id in used:
            next_id += 1
        used.add(next_id)
        id_map[tid] = str(next_id)
        next_id += 1
    return id_map


def _build_track_element(
    track: Track,
    xml_id: str,
    options: ConversionOptions,
    counts: dict[str, int],
) -> ET.Element:
    el = ET.Element("TRACK")
    el.set("TrackID", xml_id)
    el.set("Name", track.title or "")
    el.set("Artist", track.artist or "")
    el.set("Composer", track.composer or "")
    el.set("Album", track.album or "")
    el.set("Grouping", track.grouping or "")
    el.set("Genre", track.genre or "")
    el.set("Kind", _kind_for_path(track.file_path))
    el.set("Size", str(track.file_size or 0))
    total_s = int(round((track.duration_ms or 0.0) / 1000.0)) if track.duration_ms else 0
    el.set("TotalTime", str(total_s))
    el.set("DiscNumber", str(track.extra.get("disc_number", 0)))
    el.set("TrackNumber", str(track.track_number or 0))
    el.set("Year", str(track.year or 0))
    bpm_val = track.bpm or track.beatgrid.primary_bpm
    el.set("AverageBpm", f"{bpm_val:.2f}" if bpm_val else "0.00")
    if track.date_added:
        el.set("DateAdded", track.date_added)
    el.set("BitRate", str(track.bitrate or 0))
    el.set("SampleRate", str(track.sample_rate or 44100))
    el.set("Comments", track.comment or "")

    if options.include_ratings_plays:
        el.set("PlayCount", str(max(0, int(track.play_count or 0))))
        el.set("Rating", str(_rating_to_xml(track.rating)))
    else:
        el.set("PlayCount", "0")
        el.set("Rating", "0")

    el.set("Location", _path_to_location(track.file_path))
    el.set("Remixer", track.remixer or "")
    key_str = normalize_key(track.musical_key, options.key_format) if track.musical_key else ""
    el.set("Tonality", key_str or track.musical_key or "")
    el.set("Label", track.label or "")
    el.set("Mix", str(track.extra.get("mix", "")))

    if options.include_colors and track.color is not None:
        snapped = nearest_rekordbox_color(track.color)
        el.set("Colour", f"0x{snapped.r:02X}{snapped.g:02X}{snapped.b:02X}")

    if options.include_beatgrids and track.beatgrid.markers:
        sorted_markers = sorted(track.beatgrid.markers, key=lambda m: m.position_ms)
        for marker in sorted_markers:
            te = ET.SubElement(el, "TEMPO")
            te.set("Inizio", _fmt_seconds(marker.position_ms))
            te.set("Bpm", f"{marker.bpm:.2f}")
            meter = marker.meter or "4/4"
            te.set("Metro", meter)
            beats_per_bar = _parse_metro_beats(meter)
            te.set("Battito", str(max(1, min(beats_per_bar, int(marker.beat_number or 1)))))
        counts["beatgrids"] += 1
        if track.beatgrid.is_dynamic:
            counts["dynamic_beatgrids"] += 1

    # Collect POSITION_MARK elements ordered like rekordbox (memory cues first, then hot cues).
    mark_entries: list[tuple[tuple[int, float, int], ET.Element]] = []
    for cue in track.cues:
        if cue.cue_type == CueType.GRID:
            continue
        if cue.is_loop or cue.cue_type == CueType.LOOP:
            if not options.include_loops:
                continue
            pm = ET.Element("POSITION_MARK")
            pm.set("Name", cue.name or "")
            pm.set("Type", "4")
            pm.set("Start", _fmt_seconds(cue.position_ms))
            end_ms = cue.end_ms if (cue.end_ms is not None and cue.end_ms > cue.position_ms) else cue.position_ms
            pm.set("End", _fmt_seconds(end_ms))
            num = cue.slot if (cue.slot is not None and 0 <= cue.slot <= 7) else -1
            pm.set("Num", str(num))
            counts["loops"] += 1
        elif cue.cue_type == CueType.HOT_CUE:
            if not options.include_hot_cues:
                continue
            pm = ET.Element("POSITION_MARK")
            pm.set("Name", cue.name or "")
            pm.set("Type", "0")
            pm.set("Start", _fmt_seconds(cue.position_ms))
            num = cue.slot if (cue.slot is not None and 0 <= cue.slot <= 7) else 0
            pm.set("Num", str(num))
            counts["hot_cues"] += 1
        elif cue.cue_type == CueType.MEMORY_CUE:
            if not options.include_memory_cues:
                continue
            pm = ET.Element("POSITION_MARK")
            pm.set("Name", cue.name or "")
            pm.set("Type", "0")
            pm.set("Start", _fmt_seconds(cue.position_ms))
            pm.set("Num", "-1")
            counts["memory_cues"] += 1
        elif cue.cue_type in (CueType.FADE_IN, CueType.FADE_OUT, CueType.LOAD):
            if not options.include_memory_cues:
                continue
            type_code = {
                CueType.FADE_IN: "1",
                CueType.FADE_OUT: "2",
                CueType.LOAD: "3",
            }[cue.cue_type]
            pm = ET.Element("POSITION_MARK")
            pm.set("Name", cue.name or "")
            pm.set("Type", type_code)
            pm.set("Start", _fmt_seconds(cue.position_ms))
            num = cue.slot if (cue.slot is not None and 0 <= cue.slot <= 7) else -1
            pm.set("Num", str(num))
            counts["memory_cues"] += 1
        else:
            continue

        if options.include_colors and cue.color is not None:
            pm.set("Red", str(cue.color.r))
            pm.set("Green", str(cue.color.g))
            pm.set("Blue", str(cue.color.b))

        num_val = int(pm.get("Num", "-1"))
        sort_key = (0, cue.position_ms, 1 if cue.is_loop else 0) if num_val < 0 else (1, float(num_val), cue.position_ms)
        mark_entries.append((sort_key, pm))

    for _, pm in sorted(mark_entries, key=lambda item: item[0]):
        el.append(pm)

    return el


def _build_playlist_element(
    node: PlaylistNode,
    id_map: dict[str, str],
    counts: dict[str, int],
) -> ET.Element:
    el = ET.Element("NODE")
    if node.is_folder:
        el.set("Type", "0")
        el.set("Name", node.name)
        el.set("Count", str(len(node.children)))
        for child in node.children:
            el.append(_build_playlist_element(child, id_map, counts))
    else:
        mapped_ids = [id_map[tid] for tid in node.track_ids if tid in id_map]
        el.set("Name", node.name)
        el.set("Type", "1")
        el.set("KeyType", "0")
        el.set("Entries", str(len(mapped_ids)))
        for xid in mapped_ids:
            ET.SubElement(el, "TRACK", {"Key": xid})
        counts["playlists"] += 1
    return el


def _merge_playlist_trees(
    dst_children: list[PlaylistNode],
    src_children: list[PlaylistNode],
    id_remap: dict[str, str],
) -> None:
    """Merge src_children into dst_children, preserving incoming sibling order first,
    followed by untouched existing nodes in their original order.
    """
    used_dst_indices: set[int] = set()
    merged_children: list[PlaylistNode] = []

    for src_node in src_children:
        src_is_folder = bool(src_node.is_folder or src_node.children)
        match_idx: Optional[int] = None
        for idx, dst_node in enumerate(dst_children):
            if (
                idx not in used_dst_indices
                and dst_node.name == src_node.name
                and bool(dst_node.is_folder or dst_node.children) == src_is_folder
            ):
                match_idx = idx
                break

        if src_is_folder:
            if match_idx is not None:
                used_dst_indices.add(match_idx)
                target_folder = dst_children[match_idx]
                target_folder.is_folder = True
            else:
                target_folder = PlaylistNode(
                    name=src_node.name,
                    is_folder=True,
                    node_id=src_node.node_id,
                    smart_rules=copy.deepcopy(src_node.smart_rules),
                )
            if src_node.track_ids:
                mapped_folder_tids = [id_remap[tid] for tid in src_node.track_ids if tid in id_remap]
                if mapped_folder_tids:
                    target_folder.track_ids = mapped_folder_tids
            _merge_playlist_trees(target_folder.children, src_node.children, id_remap)
            merged_children.append(target_folder)
        else:
            mapped_ids = [id_remap[tid] for tid in src_node.track_ids if tid in id_remap]
            if match_idx is not None:
                used_dst_indices.add(match_idx)
                target_pl = dst_children[match_idx]
                target_pl.track_ids = mapped_ids
                if src_node.smart_rules is not None:
                    target_pl.smart_rules = copy.deepcopy(src_node.smart_rules)
                merged_children.append(target_pl)
            else:
                merged_children.append(
                    PlaylistNode(
                        name=src_node.name,
                        is_folder=False,
                        track_ids=mapped_ids,
                        node_id=src_node.node_id,
                        smart_rules=copy.deepcopy(src_node.smart_rules),
                    )
                )

    for idx, dst_node in enumerate(dst_children):
        if idx not in used_dst_indices:
            merged_children.append(dst_node)

    dst_children[:] = merged_children


def _merge_track_into(dst: Track, src: Track, options: ConversionOptions) -> None:
    for attr in (
        "title",
        "artist",
        "album",
        "genre",
        "grouping",
        "remixer",
        "label",
        "composer",
        "comment",
        "bpm",
        "musical_key",
        "duration_ms",
        "bitrate",
        "file_size",
        "year",
        "track_number",
        "date_added",
    ):
        val = getattr(src, attr)
        if val not in (None, "", 0):
            setattr(dst, attr, val)

    if src.sample_rate:
        dst.sample_rate = src.sample_rate
    if options.include_ratings_plays:
        dst.rating = src.rating
        dst.play_count = src.play_count
    if options.include_colors and src.color is not None:
        dst.color = copy.deepcopy(src.color)
    if options.include_beatgrids and src.beatgrid.markers:
        dst.beatgrid = copy.deepcopy(src.beatgrid)

    # Replace cue categories enabled in options while preserving disabled categories if already present.
    kept_cues: list[CuePoint] = []
    for existing_cue in dst.cues:
        if existing_cue.is_loop or existing_cue.cue_type == CueType.LOOP:
            if not options.include_loops:
                kept_cues.append(existing_cue)
        elif existing_cue.cue_type == CueType.HOT_CUE:
            if not options.include_hot_cues:
                kept_cues.append(existing_cue)
        elif existing_cue.cue_type in (CueType.MEMORY_CUE, CueType.FADE_IN, CueType.FADE_OUT, CueType.LOAD):
            if not options.include_memory_cues:
                kept_cues.append(existing_cue)
        else:
            kept_cues.append(existing_cue)

    for src_cue in src.cues:
        if src_cue.is_loop or src_cue.cue_type == CueType.LOOP:
            if options.include_loops:
                kept_cues.append(copy.deepcopy(src_cue))
        elif src_cue.cue_type == CueType.HOT_CUE:
            if options.include_hot_cues:
                kept_cues.append(copy.deepcopy(src_cue))
        elif src_cue.cue_type in (CueType.MEMORY_CUE, CueType.FADE_IN, CueType.FADE_OUT, CueType.LOAD):
            if options.include_memory_cues:
                kept_cues.append(copy.deepcopy(src_cue))

    dst.cues = kept_cues
    if src.extra:
        dst.extra.update(src.extra)


class RekordboxXMLAdapter(BaseAdapter):
    """Read/write adapter for Pioneer/AlphaTheta Rekordbox DJ_PLAYLISTS XML."""

    format_id = FormatId.REKORDBOX_XML
    display_name = "Rekordbox XML"
    description = "Pioneer / AlphaTheta Rekordbox DJ_PLAYLISTS XML import & export"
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
        default_extension=".xml",
        is_directory_target=False,
    )

    def read(self, source_path: str) -> Library:
        """Read a Rekordbox DJ_PLAYLISTS XML file without modifying it."""
        try:
            tree = ET.parse(source_path)
        except ET.ParseError as exc:
            raise ValueError(f"Invalid Rekordbox XML in {source_path}: {exc}") from exc

        root = tree.getroot()
        if root.tag != "DJ_PLAYLISTS":
            raise ValueError(
                f"Not a Rekordbox XML file (root element <{root.tag}>, expected <DJ_PLAYLISTS>)"
            )

        lib = Library(source_format=FormatId.REKORDBOX_XML, source_path=str(source_path))
        product = root.find("PRODUCT")
        if product is not None:
            lib.metadata["product_name"] = product.get("Name", "")
            lib.metadata["product_version"] = product.get("Version", "")
            lib.metadata["product_company"] = product.get("Company", "")

        collection = root.find("COLLECTION")
        next_fallback_id = 1
        raw_loc_to_id: dict[str, str] = {}
        if collection is not None:
            for tr_el in collection.findall("TRACK"):
                track = _parse_track_element(tr_el)
                if not track.track_id or track.track_id in lib.tracks:
                    while str(next_fallback_id) in lib.tracks:
                        next_fallback_id += 1
                    track.track_id = str(next_fallback_id)
                lib.add_track(track)
                raw_loc = tr_el.get("Location", "")
                if raw_loc and raw_loc not in raw_loc_to_id:
                    raw_loc_to_id[raw_loc] = track.track_id

        valid_ids = set(lib.tracks.keys())
        path_to_id = {
            t.canonical_path_key(): tid
            for tid, t in lib.tracks.items()
            if t.canonical_path_key()
        }

        playlists_el = root.find("PLAYLISTS")
        if playlists_el is not None:
            top_nodes = playlists_el.findall("NODE")
            if len(top_nodes) == 1 and top_nodes[0].get("Type", "0") == "0" and top_nodes[0].get("Name", "").upper() == "ROOT":
                root_el = top_nodes[0]
                root_direct = _resolve_node_tracks(root_el, valid_ids, raw_loc_to_id, path_to_id)
                if root_direct:
                    lib.root_playlist.children.append(
                        PlaylistNode(name="ROOT (Tracks)", is_folder=False, track_ids=root_direct)
                    )
                    lib.warnings.append(
                        f"ROOT folder in XML contained {len(root_direct)} direct track(s); "
                        "moved into top-level playlist 'ROOT (Tracks)'."
                    )
                for child in root_el.findall("NODE"):
                    lib.root_playlist.children.append(
                        _parse_playlist_node(child, valid_ids, raw_loc_to_id, path_to_id, lib.warnings)
                    )
            else:
                for child in top_nodes:
                    lib.root_playlist.children.append(
                        _parse_playlist_node(child, valid_ids, raw_loc_to_id, path_to_id, lib.warnings)
                    )

        # Prune playlist entries referencing missing tracks
        for _, node in lib.root_playlist.iter_playlists():
            node.track_ids = [tid for tid in node.track_ids if tid in lib.tracks]

        return lib

    def write(
        self,
        library: Library,
        target_path: str,
        options: ConversionOptions,
    ) -> TargetResult:
        """Write or incrementally merge a Library to a Rekordbox DJ_PLAYLISTS XML file."""
        if os.path.isdir(target_path):
            return TargetResult(
                target_format=FormatId.REKORDBOX_XML,
                target_path=str(target_path),
                success=False,
                error=f"Target path must be an XML file, not a directory: {target_path}",
                dry_run=options.dry_run,
            )

        incoming = library
        if options.selected_playlists is not None:
            incoming = library.filter_by_playlists(set(options.selected_playlists))

        # Apply path remaps if provided and not already remapped (safe to run per rules)
        if options.path_remaps:
            incoming = copy.deepcopy(incoming)
            for t in incoming.tracks.values():
                t.file_path = apply_path_remaps(t.file_path, options.path_remaps)

        tracks_added = 0
        tracks_updated = 0
        warnings: list[str] = []

        exists = os.path.isfile(target_path)
        if options.incremental_merge and exists:
            try:
                out_lib = self.read(target_path)
            except Exception as exc:
                return TargetResult(
                    target_format=FormatId.REKORDBOX_XML,
                    target_path=str(target_path),
                    success=False,
                    error=f"Failed to read existing Rekordbox XML for merge: {exc}",
                    dry_run=options.dry_run,
                )

            existing_by_path = {
                t.canonical_path_key(): t
                for t in out_lib.tracks.values()
                if t.canonical_path_key()
            }
            used_ids = set(out_lib.tracks.keys())
            next_int_id = max([int(i) for i in used_ids if i.isdigit()] + [0]) + 1
            id_remap: dict[str, str] = {}

            for src_tid, src_track in incoming.tracks.items():
                key = src_track.canonical_path_key()
                existing_track = existing_by_path.get(key) if key else None
                if existing_track is not None:
                    _merge_track_into(existing_track, src_track, options)
                    id_remap[src_tid] = existing_track.track_id
                    tracks_updated += 1
                else:
                    new_track = copy.deepcopy(src_track)
                    if not new_track.track_id.isdigit() or int(new_track.track_id) <= 0 or new_track.track_id in used_ids:
                        while str(next_int_id) in used_ids:
                            next_int_id += 1
                        new_track.track_id = str(next_int_id)
                        next_int_id += 1
                    used_ids.add(new_track.track_id)
                    out_lib.tracks[new_track.track_id] = new_track
                    if key:
                        existing_by_path[key] = new_track
                    id_remap[src_tid] = new_track.track_id
                    tracks_added += 1

            if options.include_playlists:
                _merge_playlist_trees(
                    out_lib.root_playlist.children,
                    incoming.root_playlist.children,
                    id_remap,
                )
        else:
            out_lib = copy.deepcopy(incoming)
            if not options.include_playlists:
                out_lib.root_playlist = PlaylistNode(name="ROOT", is_folder=True)
            tracks_added = len(out_lib.tracks)

        if options.include_playlists:
            normalize_playlist_tree_for_rekordbox(
                out_lib.root_playlist,
                valid_tids=set(out_lib.tracks.keys()),
                warnings=warnings,
                deduplicate_tracks=False,
            )

        if any(
            cue.active_loop
            for t in incoming.tracks.values()
            for cue in t.cues
            if cue.is_loop
        ):
            warnings.append(
                "Active-loop flags are not supported in Rekordbox XML and were omitted."
            )

        counts = {
            "playlists": 0,
            "hot_cues": 0,
            "memory_cues": 0,
            "loops": 0,
            "beatgrids": 0,
            "dynamic_beatgrids": 0,
        }

        root_el = ET.Element("DJ_PLAYLISTS", {"Version": "1.0.0"})
        ET.SubElement(
            root_el,
            "PRODUCT",
            {
                "Name": PRODUCT_NAME,
                "Version": PRODUCT_VERSION,
                "Company": PRODUCT_COMPANY,
            },
        )

        id_map = _assign_xml_ids(out_lib.tracks)
        coll_el = ET.SubElement(root_el, "COLLECTION", {"Entries": str(len(out_lib.tracks))})
        for tid, track in out_lib.tracks.items():
            coll_el.append(_build_track_element(track, id_map[tid], options, counts))

        pls_el = ET.SubElement(root_el, "PLAYLISTS")
        root_node_el = ET.SubElement(
            pls_el,
            "NODE",
            {
                "Type": "0",
                "Name": "ROOT",
                "Count": str(len(out_lib.root_playlist.children)),
            },
        )
        for child in out_lib.root_playlist.children:
            root_node_el.append(_build_playlist_element(child, id_map, counts))

        if not options.dry_run:
            target_dir = os.path.dirname(os.path.abspath(target_path))
            if target_dir:
                os.makedirs(target_dir, exist_ok=True)
            tree = ET.ElementTree(root_el)
            ET.indent(tree, space="  ")
            tmp_path = f"{target_path}.tmp"
            tree.write(tmp_path, encoding="UTF-8", xml_declaration=True)
            os.replace(tmp_path, target_path)

        return TargetResult(
            target_format=FormatId.REKORDBOX_XML,
            target_path=str(target_path),
            success=True,
            tracks_written=len(out_lib.tracks),
            tracks_updated=tracks_updated,
            tracks_added=tracks_added,
            playlists_written=counts["playlists"],
            hot_cues_written=counts["hot_cues"],
            memory_cues_written=counts["memory_cues"],
            loops_written=counts["loops"],
            beatgrids_written=counts["beatgrids"],
            dynamic_beatgrids_written=counts["dynamic_beatgrids"],
            warnings=warnings,
            dry_run=options.dry_run,
        )

    def detect_default_paths(self) -> list[str]:
        """Auto-detect existing Rekordbox XML paths on Windows and Linux (strictly read-only)."""
        candidates: list[Path] = []

        def _collect_rb_dir(rb_dir: Path) -> None:
            if not rb_dir.is_dir():
                return
            candidates.append(rb_dir / "rekordbox.xml")
            try:
                for xml_file in sorted(rb_dir.glob("*.xml")):
                    if xml_file.name.lower() != "rekordbox.settings":
                        candidates.append(xml_file)
                for sub in ("rekordbox 6", "rekordbox 7", "share"):
                    sub_dir = rb_dir / sub
                    if sub_dir.is_dir():
                        for xml_file in sorted(sub_dir.glob("*.xml")):
                            candidates.append(xml_file)
            except OSError:
                return

        appdata = os.environ.get("APPDATA")
        if appdata:
            _collect_rb_dir(Path(appdata) / "Pioneer" / "rekordbox")

        home = Path.home()
        for rel in (
            Path("Documents") / "rekordbox.xml",
            Path("Music") / "rekordbox.xml",
            Path("Documents") / "djcu-rekordbox.xml",
        ):
            candidates.append(home / rel)

        if is_macos_platform() or (home / "Library" / "Pioneer").is_dir():
            pioneer_dir = home / "Library" / "Pioneer"
            for sub in ("rekordbox", "rekordbox6", "rekordbox7", "rekordbox 6", "rekordbox 7", "share"):
                sub_dir = pioneer_dir / sub
                if sub_dir.is_dir():
                    candidates.append(sub_dir / "rekordbox.xml")
                    try:
                        for xml_file in sorted(sub_dir.glob("*.xml")):
                            if xml_file.name.lower() != "rekordbox.settings":
                                candidates.append(xml_file)
                    except OSError:
                        continue
            candidates.append(home / "Desktop" / "rekordbox.xml")

        if is_linux_platform():
            xdg_data = (os.environ.get("XDG_DATA_HOME") or "").strip()
            if xdg_data:
                _collect_rb_dir(Path(xdg_data) / "Pioneer" / "rekordbox")
            _collect_rb_dir(home / ".local" / "share" / "Pioneer" / "rekordbox")
            for wine_user in iter_wine_user_dirs(home):
                _collect_rb_dir(wine_user / "AppData" / "Roaming" / "Pioneer" / "rekordbox")
                candidates.append(wine_user / "Documents" / "rekordbox.xml")
                candidates.append(wine_user / "Music" / "rekordbox.xml")

        existing = [cand for cand in candidates if cand.is_file()]
        return dedup_paths(existing)
