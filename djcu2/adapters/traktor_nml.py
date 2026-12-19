"""Native Instruments Traktor Pro NML (VERSION="19") adapter."""

from __future__ import annotations

import copy
import ntpath
import os
from pathlib import Path
import re
from typing import Optional
import uuid
import xml.etree.ElementTree as ET

from djcu2.adapters.base import (
    AdapterCapabilities,
    BaseAdapter,
    dedup_paths,
    is_linux_platform,
    iter_wine_user_dirs,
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
    key_to_traktor_index,
    normalize_key,
    traktor_index_to_key,
)

NML_VERSION = "19"
NML_COMPANY = "www.native-instruments.com"
NML_PROGRAM = "Traktor"

_RATING_STEPS = (0, 51, 102, 153, 204, 255)
_DRIVE_RE = re.compile(r"^[A-Za-z]:$")
_MACOS_BOOT_VOLUMES = frozenset({"", "/", "macintosh hd", "macintosh ssd", "macos"})
_MACOS_ROOT_SEGMENTS = frozenset(
    {"users", "volumes", "applications", "library", "system", "private", "var", "tmp", "opt", "home"}
)
_MACOS_EXPLICIT_BOOT_TOP_DIRS = frozenset({"users", "applications", "library", "system"})

# Traktor Pro 1..8 track color indices
_TRAKTOR_COLORS: dict[int, RGBColor] = {
    1: RGBColor(255, 0, 0),      # Red
    2: RGBColor(255, 128, 0),    # Orange
    3: RGBColor(255, 255, 0),    # Yellow
    4: RGBColor(0, 255, 0),      # Green
    5: RGBColor(0, 180, 255),    # Cyan / Light Blue
    6: RGBColor(0, 0, 255),      # Blue
    7: RGBColor(160, 32, 240),   # Violet / Purple
    8: RGBColor(255, 0, 128),    # Magenta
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


def _rating_from_nml(value: Optional[str]) -> int:
    raw = _parse_int(value)
    if raw is None or raw <= 0:
        return 0
    if raw <= 5:
        return raw
    return max(0, min(5, round(raw / 51)))


def _rating_to_nml(stars: int) -> int:
    return _RATING_STEPS[max(0, min(5, int(stars or 0)))]


def _color_from_nml(value: Optional[str]) -> Optional[RGBColor]:
    idx = _parse_int(value)
    if idx is None:
        return None
    c = _TRAKTOR_COLORS.get(idx)
    return RGBColor(c.r, c.g, c.b) if c is not None else None


def _color_to_nml(color: RGBColor) -> int:
    best_idx = 1
    best_dist = float("inf")
    for idx, cand in _TRAKTOR_COLORS.items():
        dist = (
            2 * (color.r - cand.r) ** 2
            + 4 * (color.g - cand.g) ** 2
            + 3 * (color.b - cand.b) ** 2
        )
        if dist < best_dist:
            best_dist = dist
            best_idx = idx
    return best_idx


def traktor_location_to_path(volume: str, dir_attr: str, file_name: str) -> str:
    """Convert Traktor NML LOCATION (VOLUME, DIR, FILE) into a local/UNC/POSIX path."""
    vol = (volume or "").strip()
    d = (dir_attr or "").strip()
    fname = (file_name or "").strip()

    if "/:" in d:
        segments = [seg.strip("/") for seg in d.split("/:") if seg.strip("/")]
    else:
        segments = [seg for seg in d.replace("\\", "/").split("/") if seg and seg != ":"]

    if _DRIVE_RE.match(vol):
        parts = [vol.upper()] + segments + ([fname] if fname else [])
        if len(parts) == 1:
            return parts[0] + "\\"
        return parts[0] + "\\" + "\\".join(parts[1:])

    if vol.startswith("//") or vol.startswith("\\\\"):
        unc_base = "\\\\" + vol.lstrip("/\\").replace("/", "\\")
        tail = segments + ([fname] if fname else [])
        return unc_base + ("\\" + "\\".join(tail) if tail else "")

    tail = segments + ([fname] if fname else [])
    if vol and vol.lower() not in _MACOS_BOOT_VOLUMES:
        # Boot volume with custom macOS name (e.g. "MacBook SSD") still has DIR starting with /:Users/:...
        if segments and segments[0].lower() in _MACOS_ROOT_SEGMENTS:
            return "/" + "/".join(tail)
        return "/Volumes/" + vol + ("/" + "/".join(tail) if tail else "")
    return "/" + "/".join(tail) if tail else fname


def path_to_traktor_location(path: str) -> tuple[str, str, str]:
    """Convert a Windows, UNC, or POSIX path to Traktor NML (VOLUME, DIR, FILE)."""
    if not path:
        return ("", "/:", "")

    raw = path.strip()
    is_unc = raw.startswith("\\\\") or raw.startswith("//")
    if is_unc:
        norm = raw.replace("\\", "/")
        parts = [p for p in norm.lstrip("/").split("/") if p]
        if len(parts) >= 2:
            volume = f"//{parts[0]}/{parts[1]}"
            rest_parts = parts[2:]
        else:
            volume = "//" + "/".join(parts)
            rest_parts = []
        if rest_parts:
            file_name = rest_parts[-1]
            dir_segs = rest_parts[:-1]
        else:
            file_name = ""
            dir_segs = []
        dir_attr = ("/:" + "/:".join(dir_segs) + "/:") if dir_segs else "/:"
        return (volume, dir_attr, file_name)

    drive, rest = ntpath.splitdrive(raw.replace("/", "\\"))
    if drive and _DRIVE_RE.match(drive):
        volume = drive.upper()
        dir_part, file_name = ntpath.split(rest)
        dir_segs = [seg for seg in dir_part.replace("\\", "/").split("/") if seg]
        dir_attr = ("/:" + "/:".join(dir_segs) + "/:") if dir_segs else "/:"
        return (volume, dir_attr, file_name)

    # macOS / Linux POSIX path
    norm = raw.replace("\\", "/")
    if norm.startswith("/"):
        parts = [seg for seg in norm.split("/") if seg]
        if len(parts) >= 2 and parts[0] == "Volumes":
            volume = parts[1]
            rest_parts = parts[2:]
            if rest_parts:
                file_name = rest_parts[-1]
                dir_segs = rest_parts[:-1]
            else:
                file_name = ""
                dir_segs = []
            dir_attr = ("/:" + "/:".join(dir_segs) + "/:") if dir_segs else "/:"
            return (volume, dir_attr, file_name)
        dir_part, file_name = norm.rsplit("/", 1)
        dir_segs = [seg for seg in dir_part.split("/") if seg]
        dir_attr = ("/:" + "/:".join(dir_segs) + "/:") if dir_segs else "/:"
        if dir_segs and dir_segs[0].lower() in _MACOS_EXPLICIT_BOOT_TOP_DIRS:
            return ("Macintosh HD", dir_attr, file_name)
        return ("", dir_attr, file_name)

    if "/" in norm:
        dir_part, file_name = norm.rsplit("/", 1)
        dir_segs = [seg for seg in dir_part.split("/") if seg]
        dir_attr = ("/:" + "/:".join(dir_segs) + "/:") if dir_segs else "/:"
        return ("", dir_attr, file_name)
    return ("", "/:", norm)


def traktor_primary_key_for_path(path: str) -> str:
    """Build Traktor PRIMARYKEY KEY string (VOLUME + DIR + FILE) for a path."""
    volume, dir_attr, file_name = path_to_traktor_location(path)
    return f"{volume}{dir_attr}{file_name}"


def _primary_key_to_path(key: str) -> str:
    """Parse a Traktor PRIMARYKEY KEY string (e.g. 'C:/:Music/:Track.mp3') to a path."""
    if not key:
        return ""
    idx = key.find("/:")
    if idx == -1:
        return key
    volume = key[:idx]
    rest = key[idx:]
    last_sep = rest.rfind("/:")
    if last_sep == -1:
        return traktor_location_to_path(volume, "/:", rest)
    dir_attr = rest[: last_sep + 2]
    file_name = rest[last_sep + 2 :]
    return traktor_location_to_path(volume, dir_attr, file_name)


def _parse_year(release_date: Optional[str]) -> Optional[int]:
    if not release_date:
        return None
    m = re.match(r"^\s*(\d{4})", release_date.strip())
    if m:
        y = int(m.group(1))
        return y if y > 0 else None
    return None


def _parse_entry(entry_el: ET.Element, fallback_idx: int) -> tuple[Track, str]:
    loc_el = entry_el.find("LOCATION")
    volume = loc_el.get("VOLUME", "") if loc_el is not None else ""
    dir_attr = loc_el.get("DIR", "/:") if loc_el is not None else "/:"
    file_name = loc_el.get("FILE", "") if loc_el is not None else ""
    volume_id = loc_el.get("VOLUMEID", "") if loc_el is not None else ""

    file_path = traktor_location_to_path(volume, dir_attr, file_name)
    primary_key = f"{volume}{dir_attr}{file_name}"

    album_el = entry_el.find("ALBUM")
    album = (album_el.get("TITLE", "") if album_el is not None else "") or ""
    track_number = _parse_int(album_el.get("TRACK")) if album_el is not None else None
    if track_number is not None and track_number <= 0:
        track_number = None

    info_el = entry_el.find("INFO")
    genre = (info_el.get("GENRE", "") if info_el is not None else "") or ""
    label = (info_el.get("LABEL", "") if info_el is not None else "") or ""
    comment = (info_el.get("COMMENT", "") if info_el is not None else "") or ""
    remixer = (
        (info_el.get("REMIXER") or info_el.get("PRODUCER") or "")
        if info_el is not None
        else ""
    )
    composer = (info_el.get("COMPOSER", "") if info_el is not None else "") or ""
    grouping = (info_el.get("GROUPING", "") if info_el is not None else "") or ""
    rating = _rating_from_nml(
        info_el.get("RATING") or info_el.get("RANKING") if info_el is not None else None
    )
    play_count = max(
        0,
        _parse_int(info_el.get("PLAYCOUNT") if info_el is not None else None) or 0,
    )

    playtime_s = _parse_float(
        (info_el.get("PLAYTIME_FLOAT") or info_el.get("PLAYTIME"))
        if info_el is not None
        else None
    )
    duration_ms = (playtime_s * 1000.0) if (playtime_s is not None and playtime_s > 0) else None

    bitrate_raw = _parse_int(info_el.get("BITRATE") if info_el is not None else None)
    if bitrate_raw is not None and bitrate_raw > 0:
        bitrate = round(bitrate_raw / 1000) if bitrate_raw >= 10000 else bitrate_raw
    else:
        bitrate = None

    file_size = _parse_int(info_el.get("FILESIZE") if info_el is not None else None)
    if file_size is not None and file_size <= 0:
        file_size = None

    color = _color_from_nml(info_el.get("COLOR") if info_el is not None else None)
    date_added = (info_el.get("IMPORT_DATE", "") if info_el is not None else "").strip() or None
    year = _parse_year(info_el.get("RELEASE_DATE") if info_el is not None else None)

    raw_key = (info_el.get("KEY", "") if info_el is not None else "").strip()
    if not raw_key:
        mk_el = entry_el.find("MUSICAL_KEY")
        if mk_el is not None and mk_el.get("VALUE") is not None:
            mk_idx = _parse_int(mk_el.get("VALUE"))
            if mk_idx is not None:
                raw_key = traktor_index_to_key(mk_idx)
    musical_key = normalize_key(raw_key, "camelot") or raw_key if raw_key else ""

    tempo_el = entry_el.find("TEMPO")
    bpm_val = _parse_float(tempo_el.get("BPM") if tempo_el is not None else None)
    bpm = bpm_val if (bpm_val is not None and bpm_val > 0) else None

    loudness_el = entry_el.find("LOUDNESS")
    true_peak_dbtp = (
        _parse_float(loudness_el.get("PEAK_DB")) if loudness_el is not None else None
    )
    loudness_lufs = (
        _parse_float(loudness_el.get("PERCEIVED_DB")) if loudness_el is not None else None
    )
    gain_db = (
        _parse_float(loudness_el.get("ANALYZED_DB")) if loudness_el is not None else None
    )

    grid_markers: list[BeatMarker] = []
    cues: list[CuePoint] = []
    for cue_el in entry_el.findall("CUE_V2"):
        start_ms = _parse_float(cue_el.get("START"))
        if start_ms is None:
            continue
        typ = _parse_int(cue_el.get("TYPE"))
        if typ is None:
            typ = 0
        len_ms = _parse_float(cue_el.get("LEN")) or 0.0
        hotcue = _parse_int(cue_el.get("HOTCUE"))
        slot = hotcue if (hotcue is not None and hotcue >= 0) else None
        name = cue_el.get("NAME", "") or ""

        if typ == 4:
            grid_markers.append(
                BeatMarker(
                    position_ms=start_ms,
                    bpm=bpm or 120.0,
                    beat_number=1,
                    meter="4/4",
                )
            )
            continue

        if typ == 5:
            end_ms = start_ms + max(0.0, len_ms)
            cues.append(
                CuePoint(
                    position_ms=start_ms,
                    cue_type=CueType.LOOP,
                    slot=slot,
                    end_ms=end_ms if end_ms > start_ms else start_ms,
                    name=name,
                )
            )
        elif typ == 1:
            cues.append(CuePoint(position_ms=start_ms, cue_type=CueType.FADE_IN, slot=slot, name=name))
        elif typ == 2:
            cues.append(CuePoint(position_ms=start_ms, cue_type=CueType.FADE_OUT, slot=slot, name=name))
        elif typ == 3:
            cues.append(CuePoint(position_ms=start_ms, cue_type=CueType.LOAD, slot=slot, name=name))
        elif slot is not None:
            cues.append(CuePoint(position_ms=start_ms, cue_type=CueType.HOT_CUE, slot=slot, name=name))
        else:
            cues.append(CuePoint(position_ms=start_ms, cue_type=CueType.MEMORY_CUE, slot=None, name=name))

    grid_markers.sort(key=lambda m: m.position_ms)
    beatgrid = BeatGrid(markers=grid_markers, locked=bool(entry_el.get("LOCK") == "1"))

    extra: dict[str, str] = {}
    if volume_id:
        extra["traktor_volume_id"] = volume_id
    if primary_key:
        extra["traktor_primary_key"] = primary_key

    track_id = (entry_el.get("AUDIO_ID") or "").strip() or f"traktor_{fallback_idx}"
    track = Track(
        track_id=track_id,
        file_path=file_path,
        title=entry_el.get("TITLE", "") or "",
        artist=entry_el.get("ARTIST", "") or "",
        album=album,
        genre=genre,
        grouping=grouping,
        remixer=remixer,
        label=label,
        composer=composer,
        comment=comment,
        bpm=bpm,
        musical_key=musical_key,
        duration_ms=duration_ms,
        bitrate=bitrate,
        file_size=file_size,
        year=year,
        track_number=track_number,
        rating=rating,
        play_count=play_count,
        color=color,
        date_added=date_added,
        cues=cues,
        beatgrid=beatgrid,
        loudness_lufs=loudness_lufs,
        true_peak_dbtp=true_peak_dbtp,
        gain_db=gain_db,
        extra=extra,
    )
    return track, primary_key


def _extract_nml_playlist_tracks(
    node_el: ET.Element,
    pk_to_id: dict[str, str],
    path_to_id: dict[str, str],
) -> tuple[list[str], str]:
    playlist_el = node_el.find("PLAYLIST")
    node_uuid = playlist_el.get("UUID", "") if playlist_el is not None else ""
    track_ids: list[str] = []
    if playlist_el is not None:
        for item_el in playlist_el.findall("ENTRY"):
            pk_el = item_el.find("PRIMARYKEY")
            if pk_el is None:
                continue
            pk = pk_el.get("KEY", "")
            if not pk:
                continue
            tid = pk_to_id.get(pk.lower())
            if tid is None:
                resolved = _primary_key_to_path(pk)
                tid = path_to_id.get(canonicalize_path(resolved))
            if tid is not None:
                track_ids.append(tid)
    return track_ids, node_uuid


def _parse_nml_node(
    node_el: ET.Element,
    pk_to_id: dict[str, str],
    path_to_id: dict[str, str],
) -> PlaylistNode:
    typ = (node_el.get("TYPE") or "").upper()
    name = node_el.get("NAME", "") or ""
    subnodes = node_el.find("SUBNODES")
    subnode_els = subnodes.findall("NODE") if subnodes is not None else []
    track_ids, node_uuid = _extract_nml_playlist_tracks(node_el, pk_to_id, path_to_id)

    if typ == "FOLDER" or subnode_els:
        children: list[PlaylistNode] = []
        if track_ids:
            children.append(
                PlaylistNode(name=f"{name} (Tracks)", is_folder=False, track_ids=track_ids)
            )
        for child in subnode_els:
            children.append(_parse_nml_node(child, pk_to_id, path_to_id))
        return PlaylistNode(name=name, is_folder=True, children=children)

    return PlaylistNode(name=name, is_folder=False, track_ids=track_ids, node_id=node_uuid)


def _build_entry_element(
    track: Track,
    options: ConversionOptions,
    counts: dict[str, int],
) -> tuple[ET.Element, str]:
    entry_el = ET.Element("ENTRY")
    entry_el.set("TITLE", track.title or "")
    entry_el.set("ARTIST", track.artist or "")
    if track.beatgrid.locked:
        entry_el.set("LOCK", "1")

    volume, dir_attr, file_name = path_to_traktor_location(track.file_path)
    primary_key = f"{volume}{dir_attr}{file_name}"

    loc_attrs = {
        "DIR": dir_attr,
        "FILE": file_name,
        "VOLUME": volume,
    }
    if track.extra.get("traktor_volume_id"):
        loc_attrs["VOLUMEID"] = str(track.extra["traktor_volume_id"])
    ET.SubElement(entry_el, "LOCATION", loc_attrs)

    if track.album or track.track_number:
        album_attrs: dict[str, str] = {"TITLE": track.album or ""}
        if track.track_number:
            album_attrs["TRACK"] = str(track.track_number)
        ET.SubElement(entry_el, "ALBUM", album_attrs)

    ET.SubElement(entry_el, "MODIFICATION_INFO", {"AUTHOR_TYPE": "user"})

    info_attrs: dict[str, str] = {}
    if track.bitrate:
        bps = track.bitrate * 1000 if track.bitrate < 10000 else track.bitrate
        info_attrs["BITRATE"] = str(int(bps))
    if track.genre:
        info_attrs["GENRE"] = track.genre
    if track.label:
        info_attrs["LABEL"] = track.label
    if track.comment:
        info_attrs["COMMENT"] = track.comment
    if track.remixer:
        info_attrs["REMIXER"] = track.remixer
    if track.composer:
        info_attrs["COMPOSER"] = track.composer
    if track.grouping:
        info_attrs["GROUPING"] = track.grouping
    if track.duration_ms and track.duration_ms > 0:
        secs = track.duration_ms / 1000.0
        info_attrs["PLAYTIME"] = str(int(round(secs)))
        info_attrs["PLAYTIME_FLOAT"] = f"{secs:.6f}"
    if track.file_size:
        info_attrs["FILESIZE"] = str(int(track.file_size))
    if track.date_added:
        info_attrs["IMPORT_DATE"] = track.date_added.replace("-", "/")
    if track.year:
        info_attrs["RELEASE_DATE"] = f"{int(track.year)}/1/1"

    if options.include_ratings_plays:
        info_attrs["RATING"] = str(_rating_to_nml(track.rating))
        info_attrs["PLAYCOUNT"] = str(max(0, int(track.play_count or 0)))

    if options.include_colors and track.color is not None:
        info_attrs["COLOR"] = str(_color_to_nml(track.color))

    key_str = normalize_key(track.musical_key, options.key_format) if track.musical_key else ""
    if key_str:
        info_attrs["KEY"] = key_str

    ET.SubElement(entry_el, "INFO", info_attrs)

    bpm_val = track.bpm or track.beatgrid.primary_bpm
    if bpm_val and bpm_val > 0:
        ET.SubElement(
            entry_el,
            "TEMPO",
            {"BPM": f"{float(bpm_val):.6f}", "BPM_QUALITY": "100.000000"},
        )

    if track.musical_key:
        mk_idx = key_to_traktor_index(track.musical_key)
        if mk_idx is not None:
            ET.SubElement(entry_el, "MUSICAL_KEY", {"VALUE": str(mk_idx)})

    if (
        track.true_peak_dbtp is not None
        or track.loudness_lufs is not None
        or track.gain_db is not None
    ):
        loud_attrs: dict[str, str] = {}
        if track.true_peak_dbtp is not None:
            loud_attrs["PEAK_DB"] = f"{float(track.true_peak_dbtp):.6f}"
        if track.loudness_lufs is not None:
            loud_attrs["PERCEIVED_DB"] = f"{float(track.loudness_lufs):.6f}"
        if track.gain_db is not None:
            loud_attrs["ANALYZED_DB"] = f"{float(track.gain_db):.6f}"
        ET.SubElement(entry_el, "LOUDNESS", loud_attrs)

    if options.include_beatgrids:
        grid_markers = sorted(track.beatgrid.markers, key=lambda m: m.position_ms)
        if grid_markers:
            for marker in grid_markers:
                ET.SubElement(
                    entry_el,
                    "CUE_V2",
                    {
                        "NAME": "AutoGrid",
                        "DISPL_ORDER": "0",
                        "TYPE": "4",
                        "START": f"{float(marker.position_ms):.6f}",
                        "LEN": "0.000000",
                        "REPEATS": "-1",
                        "HOTCUE": "-1",
                    },
                )
            counts["beatgrids"] += 1
            if track.beatgrid.is_dynamic:
                counts["dynamic_beatgrids"] += 1

    for cue in track.cues:
        if cue.cue_type == CueType.GRID:
            if options.include_beatgrids and not track.beatgrid.markers:
                ET.SubElement(
                    entry_el,
                    "CUE_V2",
                    {
                        "NAME": cue.name or "AutoGrid",
                        "DISPL_ORDER": "0",
                        "TYPE": "4",
                        "START": f"{float(cue.position_ms):.6f}",
                        "LEN": "0.000000",
                        "REPEATS": "-1",
                        "HOTCUE": "-1",
                    },
                )
            continue

        if cue.is_loop or cue.cue_type == CueType.LOOP:
            if not options.include_loops:
                continue
            length_ms = max(0.0, (cue.end_ms or cue.position_ms) - cue.position_ms)
            hotcue_attr = str(cue.slot) if (cue.slot is not None and 0 <= cue.slot <= 7) else "-1"
            ET.SubElement(
                entry_el,
                "CUE_V2",
                {
                    "NAME": cue.name or "Loop",
                    "DISPL_ORDER": "0",
                    "TYPE": "5",
                    "START": f"{float(cue.position_ms):.6f}",
                    "LEN": f"{float(length_ms):.6f}",
                    "REPEATS": "-1",
                    "HOTCUE": hotcue_attr,
                },
            )
            counts["loops"] += 1
        elif cue.cue_type == CueType.HOT_CUE:
            if not options.include_hot_cues:
                continue
            slot = cue.slot if (cue.slot is not None and 0 <= cue.slot <= 7) else 0
            ET.SubElement(
                entry_el,
                "CUE_V2",
                {
                    "NAME": cue.name or f"Cue {slot + 1}",
                    "DISPL_ORDER": "0",
                    "TYPE": "0",
                    "START": f"{float(cue.position_ms):.6f}",
                    "LEN": "0.000000",
                    "REPEATS": "-1",
                    "HOTCUE": str(slot),
                },
            )
            counts["hot_cues"] += 1
        elif cue.cue_type in (CueType.MEMORY_CUE, CueType.FADE_IN, CueType.FADE_OUT, CueType.LOAD):
            if not options.include_memory_cues:
                continue
            type_map = {
                CueType.MEMORY_CUE: "0",
                CueType.FADE_IN: "1",
                CueType.FADE_OUT: "2",
                CueType.LOAD: "3",
            }
            hotcue_attr = str(cue.slot) if (cue.slot is not None and 0 <= cue.slot <= 7) else "-1"
            ET.SubElement(
                entry_el,
                "CUE_V2",
                {
                    "NAME": cue.name or "",
                    "DISPL_ORDER": "0",
                    "TYPE": type_map[cue.cue_type],
                    "START": f"{float(cue.position_ms):.6f}",
                    "LEN": "0.000000",
                    "REPEATS": "-1",
                    "HOTCUE": hotcue_attr,
                },
            )
            counts["memory_cues"] += 1

    return entry_el, primary_key


def _build_nml_node(
    node: PlaylistNode,
    id_to_pk: dict[str, str],
    prefix: str,
    counts: dict[str, int],
) -> ET.Element:
    current_path = f"{prefix}/{node.name}" if prefix else node.name
    if node.is_folder:
        folder_el = ET.Element("NODE", {"TYPE": "FOLDER", "NAME": node.name})
        sub_el = ET.SubElement(folder_el, "SUBNODES", {"COUNT": str(len(node.children))})
        for child in node.children:
            sub_el.append(_build_nml_node(child, id_to_pk, current_path, counts))
        return folder_el

    pkeys = [id_to_pk[tid] for tid in node.track_ids if tid in id_to_pk]
    pl_node_el = ET.Element("NODE", {"TYPE": "PLAYLIST", "NAME": node.name})
    node_uuid = node.node_id or uuid.uuid5(uuid.NAMESPACE_URL, f"djcu2:nml:{current_path}").hex
    pl_el = ET.SubElement(
        pl_node_el,
        "PLAYLIST",
        {"ENTRIES": str(len(pkeys)), "TYPE": "LIST", "UUID": node_uuid},
    )
    for pk in pkeys:
        item_el = ET.SubElement(pl_el, "ENTRY")
        ET.SubElement(item_el, "PRIMARYKEY", {"TYPE": "TRACK", "KEY": pk})
    counts["playlists"] += 1
    return pl_node_el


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
                match = PlaylistNode(name=src_node.name, is_folder=True)
            _merge_playlist_trees(match.children, src_node.children, id_remap)
            merged.append(match)
        else:
            mapped_ids = [id_remap[tid] for tid in src_node.track_ids if tid in id_remap]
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

    if options.include_ratings_plays:
        dst.rating = src.rating
        dst.play_count = src.play_count
    if options.include_colors and src.color is not None:
        dst.color = copy.deepcopy(src.color)
    if options.include_beatgrids and src.beatgrid.markers:
        dst.beatgrid = copy.deepcopy(src.beatgrid)
    if src.loudness_lufs is not None:
        dst.loudness_lufs = src.loudness_lufs
    if src.true_peak_dbtp is not None:
        dst.true_peak_dbtp = src.true_peak_dbtp
    if src.gain_db is not None:
        dst.gain_db = src.gain_db

    kept_cues: list[CuePoint] = []
    for existing_cue in dst.cues:
        if existing_cue.is_loop or existing_cue.cue_type == CueType.LOOP:
            if not options.include_loops:
                kept_cues.append(existing_cue)
        elif existing_cue.cue_type == CueType.HOT_CUE:
            if not options.include_hot_cues:
                kept_cues.append(existing_cue)
        elif existing_cue.cue_type in (
            CueType.MEMORY_CUE,
            CueType.FADE_IN,
            CueType.FADE_OUT,
            CueType.LOAD,
        ):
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
        elif src_cue.cue_type in (
            CueType.MEMORY_CUE,
            CueType.FADE_IN,
            CueType.FADE_OUT,
            CueType.LOAD,
        ):
            if options.include_memory_cues:
                kept_cues.append(copy.deepcopy(src_cue))

    dst.cues = kept_cues
    if src.extra:
        dst.extra.update(src.extra)


class TraktorNMLAdapter(BaseAdapter):
    """Read/write adapter for Native Instruments Traktor Pro NML (VERSION=19)."""

    format_id = FormatId.TRAKTOR_NML
    display_name = "Traktor Pro NML"
    description = "Native Instruments Traktor Pro collection.nml (VERSION=19) import & export"
    capabilities = AdapterCapabilities(
        can_read=True,
        can_write=True,
        supports_hot_cues=True,
        supports_memory_cues=True,
        supports_loops=True,
        supports_dynamic_beatgrid=False,
        supports_track_colors=True,
        supports_cue_colors=False,
        supports_nested_playlists=True,
        default_extension=".nml",
        is_directory_target=False,
    )

    def read(self, source_path: str) -> Library:
        """Read a Traktor NML file without modifying it."""
        try:
            tree = ET.parse(source_path)
        except ET.ParseError as exc:
            raise ValueError(f"Invalid Traktor NML in {source_path}: {exc}") from exc

        root = tree.getroot()
        if root.tag != "NML":
            raise ValueError(f"Not a Traktor NML file (root element <{root.tag}>, expected <NML>)")

        lib = Library(source_format=FormatId.TRAKTOR_NML, source_path=str(source_path))
        lib.metadata["nml_version"] = root.get("VERSION", "")

        head = root.find("HEAD")
        if head is not None:
            lib.metadata["company"] = head.get("COMPANY", "")
            lib.metadata["program"] = head.get("PROGRAM", "")

        pk_to_id: dict[str, str] = {}
        path_to_id: dict[str, str] = {}

        collection = root.find("COLLECTION")
        if collection is not None:
            for idx, entry_el in enumerate(collection.findall("ENTRY"), start=1):
                track, pk = _parse_entry(entry_el, idx)
                while track.track_id in lib.tracks:
                    idx += 1
                    track.track_id = f"traktor_{idx}"
                lib.add_track(track)
                if pk:
                    pk_to_id[pk.lower()] = track.track_id
                ckey = track.canonical_path_key()
                if ckey:
                    path_to_id[ckey] = track.track_id

        playlists_el = root.find("PLAYLISTS")
        if playlists_el is not None:
            top_nodes = playlists_el.findall("NODE")
            if len(top_nodes) == 1 and (top_nodes[0].get("NAME") or "").upper() == "$ROOT":
                subnodes = top_nodes[0].find("SUBNODES")
                if subnodes is not None:
                    for child in subnodes.findall("NODE"):
                        lib.root_playlist.children.append(
                            _parse_nml_node(child, pk_to_id, path_to_id)
                        )
            else:
                for child in top_nodes:
                    lib.root_playlist.children.append(
                        _parse_nml_node(child, pk_to_id, path_to_id)
                    )

        for _, node in lib.root_playlist.iter_playlists():
            node.track_ids = [tid for tid in node.track_ids if tid in lib.tracks]

        return lib

    def write(
        self,
        library: Library,
        target_path: str,
        options: ConversionOptions,
    ) -> TargetResult:
        """Write or incrementally merge a Library to a Traktor NML (VERSION=19) file."""
        if os.path.isdir(target_path):
            return TargetResult(
                target_format=FormatId.TRAKTOR_NML,
                target_path=str(target_path),
                success=False,
                error=f"Target path must be an NML file, not a directory: {target_path}",
                dry_run=options.dry_run,
            )

        incoming = library
        if options.selected_playlists is not None:
            incoming = library.filter_by_playlists(set(options.selected_playlists))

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
                    target_format=FormatId.TRAKTOR_NML,
                    target_path=str(target_path),
                    success=False,
                    error=f"Failed to read existing Traktor NML for merge: {exc}",
                    dry_run=options.dry_run,
                )

            existing_by_path = {
                t.canonical_path_key(): t
                for t in out_lib.tracks.values()
                if t.canonical_path_key()
            }
            id_remap: dict[str, str] = {}
            used_ids = set(out_lib.tracks.keys())
            next_idx = len(used_ids) + 1

            for src_tid, src_track in incoming.tracks.items():
                key = src_track.canonical_path_key()
                existing_track = existing_by_path.get(key) if key else None
                if existing_track is not None:
                    _merge_track_into(existing_track, src_track, options)
                    id_remap[src_tid] = existing_track.track_id
                    tracks_updated += 1
                else:
                    new_track = copy.deepcopy(src_track)
                    if not new_track.track_id or new_track.track_id in used_ids:
                        while f"traktor_{next_idx}" in used_ids:
                            next_idx += 1
                        new_track.track_id = f"traktor_{next_idx}"
                    used_ids.add(new_track.track_id)
                    out_lib.tracks[new_track.track_id] = new_track
                    if key:
                        existing_by_path[key] = new_track
                    id_remap[src_tid] = new_track.track_id
                    tracks_added += 1

            if options.include_playlists:
                normalized_root = _normalize_playlist_node(incoming.root_playlist, is_root=True)
                _merge_playlist_trees(
                    out_lib.root_playlist.children,
                    normalized_root.children,
                    id_remap,
                )
        else:
            out_lib = copy.deepcopy(incoming)
            if not options.include_playlists:
                out_lib.root_playlist = PlaylistNode(name="ROOT", is_folder=True)
            else:
                out_lib.root_playlist = _normalize_playlist_node(out_lib.root_playlist, is_root=True)
            tracks_added = len(out_lib.tracks)

        if any(cue.color is not None for t in incoming.tracks.values() for cue in t.cues):
            warnings.append(
                "Traktor NML does not support per-cue RGB colors; cue colors were omitted."
            )

        counts = {
            "playlists": 0,
            "hot_cues": 0,
            "memory_cues": 0,
            "loops": 0,
            "beatgrids": 0,
            "dynamic_beatgrids": 0,
        }

        root_el = ET.Element("NML", {"VERSION": NML_VERSION})
        ET.SubElement(root_el, "HEAD", {"COMPANY": NML_COMPANY, "PROGRAM": NML_PROGRAM})
        ET.SubElement(root_el, "MUSICFOLDERS")

        coll_el = ET.SubElement(root_el, "COLLECTION", {"ENTRIES": str(len(out_lib.tracks))})
        id_to_pk: dict[str, str] = {}
        for tid, track in out_lib.tracks.items():
            entry_el, pk = _build_entry_element(track, options, counts)
            coll_el.append(entry_el)
            id_to_pk[tid] = pk

        ET.SubElement(root_el, "SETS", {"ENTRIES": "0"})

        pls_el = ET.SubElement(root_el, "PLAYLISTS")
        root_node_el = ET.SubElement(pls_el, "NODE", {"TYPE": "FOLDER", "NAME": "$ROOT"})
        subnodes_el = ET.SubElement(
            root_node_el,
            "SUBNODES",
            {"COUNT": str(len(out_lib.root_playlist.children))},
        )
        for child in out_lib.root_playlist.children:
            subnodes_el.append(_build_nml_node(child, id_to_pk, "", counts))

        ET.SubElement(root_el, "SORTING_ORDER")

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
            target_format=FormatId.TRAKTOR_NML,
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
        """Auto-detect existing Traktor NML files on Windows and Linux (read-only)."""
        candidates: list[Path] = []
        home = Path.home()
        doc_roots = [home / "Documents"]
        userprofile = os.environ.get("USERPROFILE")
        if userprofile:
            up_docs = Path(userprofile) / "Documents"
            if up_docs not in doc_roots:
                doc_roots.append(up_docs)
        onedrive = os.environ.get("OneDrive")
        if onedrive:
            od_docs = Path(onedrive) / "Documents"
            if od_docs not in doc_roots:
                doc_roots.append(od_docs)

        if is_linux_platform():
            xdg_data = (os.environ.get("XDG_DATA_HOME") or "").strip()
            if xdg_data:
                doc_roots.append(Path(xdg_data))
            doc_roots.append(home / ".local" / "share")
            for wine_user in iter_wine_user_dirs(home):
                for sub in ("Documents", "My Documents"):
                    wdocs = wine_user / sub
                    if wdocs not in doc_roots:
                        doc_roots.append(wdocs)

        for docs in doc_roots:
            ni_dir = docs / "Native Instruments"
            if ni_dir.is_dir():
                for traktor_dir in sorted(ni_dir.glob("Traktor*"), reverse=True):
                    if traktor_dir.is_dir():
                        candidates.append(traktor_dir / "collection.nml")
                        for nml_file in sorted(traktor_dir.glob("*.nml")):
                            candidates.append(nml_file)
            candidates.append(docs / "collection.nml")

        return dedup_paths(cand for cand in candidates if cand.is_file())
