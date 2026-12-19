"""VirtualDJ library adapter (database.xml, Folders/*.vdjfolder, Playlists/*.m3u)."""

from __future__ import annotations

import copy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
from typing import Any, Optional
import xml.etree.ElementTree as ET

from djcu2.adapters.base import (
    AdapterCapabilities,
    BaseAdapter,
    dedup_paths,
    is_linux_platform,
    is_macos_platform,
    iter_wine_user_dirs,
)
from djcu2.core.loudness import gain_db_to_linear, linear_to_gain_db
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
from djcu2.core.translate import apply_path_remaps

_INVALID_PATH_CHARS_RE = re.compile(r'[<>:"|?*\x00-\x1f]')
_PLAYLIST_ORDER_FILENAME = "djcu2_playlist_order.json"


def _parse_vdj_color(raw: Optional[str]) -> Optional[RGBColor]:
    if not raw:
        return None
    s = raw.strip()
    if not s:
        return None
    if s.startswith("#") or s.lower().startswith("0x"):
        try:
            return RGBColor.from_hex(s)
        except ValueError:
            return None
    try:
        val = int(s)
        return RGBColor.from_int(val)
    except ValueError:
        return None


def _parse_vdj_bpm(raw: Optional[str]) -> Optional[float]:
    if not raw:
        return None
    try:
        val = float(raw.strip())
    except ValueError:
        return None
    if val <= 0:
        return None
    # VirtualDJ <Scan Bpm="..."> and <Poi Type="beatgrid" Bpm="..."> store beat period in seconds
    if val < 10.0:
        return round(60.0 / val, 4)
    return round(val, 4)


def _format_vdj_beat_period(bpm: float) -> str:
    safe_bpm = bpm if bpm > 0 else 120.0
    return f"{60.0 / safe_bpm:.6f}"


def _parse_float(raw: Optional[str]) -> Optional[float]:
    if not raw:
        return None
    try:
        return float(raw.strip())
    except ValueError:
        return None


def _parse_int(raw: Optional[str]) -> Optional[int]:
    if not raw:
        return None
    try:
        return int(float(raw.strip()))
    except ValueError:
        return None


def _parse_vdj_timestamp(raw: Optional[str]) -> Optional[str]:
    if not raw:
        return None
    s = raw.strip()
    if not s:
        return None
    try:
        ts = int(s)
        return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")
    except (ValueError, OSError, OverflowError):
        return s


def _format_vdj_timestamp(date_str: Optional[str]) -> Optional[str]:
    if not date_str:
        return None
    cleaned = date_str.strip()
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%SZ"):
        try:
            dt = datetime.strptime(cleaned, fmt).replace(tzinfo=timezone.utc)
            return str(int(dt.timestamp()))
        except ValueError:
            continue
    try:
        dt = datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return str(int(dt.timestamp()))
    except ValueError:
        return None


def _sanitize_segment(name: str) -> str:
    return _INVALID_PATH_CHARS_RE.sub("_", name).strip() or "Playlist"


class VirtualDJAdapter(BaseAdapter):
    """Adapter for VirtualDJ database.xml, Folders/*.vdjfolder, and Playlists/*.m3u."""

    format_id = FormatId.VIRTUALDJ
    display_name = "VirtualDJ"
    description = (
        "Reads and writes VirtualDJ database.xml alongside "
        "Folders/*.vdjfolder and Playlists/*.m3u playlists."
    )
    capabilities = AdapterCapabilities(
        can_read=True,
        can_write=True,
        supports_hot_cues=True,
        supports_memory_cues=False,
        supports_loops=True,
        supports_dynamic_beatgrid=True,
        supports_track_colors=True,
        supports_cue_colors=True,
        supports_nested_playlists=True,
        default_extension=".xml",
        is_directory_target=True,
    )

    def detect_default_paths(self) -> list[str]:
        """Auto-detect existing VirtualDJ directories on Windows and Linux (read-only)."""
        home = Path.home()
        candidates: list[Path] = [
            home / "Library" / "Application Support" / "VirtualDJ",
            home / "Documents" / "VirtualDJ",
        ]

        userprofile = os.environ.get("USERPROFILE")
        if userprofile:
            candidates.append(Path(userprofile) / "Documents" / "VirtualDJ")
            candidates.append(Path(userprofile) / "OneDrive" / "Documents" / "VirtualDJ")
        onedrive = os.environ.get("OneDrive")
        if onedrive:
            candidates.append(Path(onedrive) / "Documents" / "VirtualDJ")

        if is_linux_platform():
            xdg_data = (os.environ.get("XDG_DATA_HOME") or "").strip()
            if xdg_data:
                candidates.append(Path(xdg_data) / "VirtualDJ")
            candidates.append(home / ".local" / "share" / "VirtualDJ")
            for wine_user in iter_wine_user_dirs(home):
                candidates.append(wine_user / "Documents" / "VirtualDJ")
                candidates.append(wine_user / "My Documents" / "VirtualDJ")

        existing: list[Path] = []
        for p in candidates:
            try:
                if (p / "database.xml").is_file():
                    existing.append(p)
            except OSError:
                continue
        return dedup_paths(existing)

    def default_export_path(self, base_dir: Optional[str] = None) -> str:
        if base_dir:
            return str(Path(base_dir) / "VirtualDJ")
        if is_macos_platform():
            return str(Path.home() / "Library" / "Application Support" / "VirtualDJ")
        return str(Path.home() / "Documents" / "VirtualDJ")

    def _resolve_paths(self, path_str: str) -> tuple[Path, Path]:
        p = Path(path_str)
        if p.suffix.lower() == ".xml":
            return p.parent, p
        return p, p / "database.xml"

    def read(self, source_path: str) -> Library:
        vdj_dir, db_xml = self._resolve_paths(source_path)
        if not db_xml.is_file():
            raise FileNotFoundError(f"VirtualDJ database.xml not found at: {db_xml}")

        tree = ET.parse(str(db_xml))
        root = tree.getroot()

        lib = Library(source_format=FormatId.VIRTUALDJ, source_path=str(vdj_dir))
        if root.attrib.get("Version"):
            lib.metadata["vdj_version"] = root.attrib["Version"]

        tracks_by_path: dict[str, Track] = {}
        next_idx = 1

        for song_el in root.findall("Song"):
            file_path = (song_el.attrib.get("FilePath") or "").strip()
            if not file_path:
                continue

            tags_el = song_el.find("Tags")
            infos_el = song_el.find("Infos")
            scan_el = song_el.find("Scan")

            t_attr = tags_el.attrib if tags_el is not None else {}
            i_attr = infos_el.attrib if infos_el is not None else {}
            s_attr = scan_el.attrib if scan_el is not None else {}

            bpm = _parse_float(t_attr.get("Bpm"))
            if bpm is None:
                bpm = _parse_vdj_bpm(s_attr.get("Bpm"))

            vol_linear = _parse_float(s_attr.get("Volume"))
            gain_db = linear_to_gain_db(vol_linear) if vol_linear is not None else None

            song_len_sec = _parse_float(i_attr.get("SongLength"))
            duration_ms = round(song_len_sec * 1000.0, 3) if song_len_sec is not None else None

            rating_raw = _parse_int(t_attr.get("Rating")) or 0
            # VDJ Ratings can be 0..5
            rating = max(0, min(5, rating_raw))

            cues: list[CuePoint] = []
            beat_markers: list[BeatMarker] = []

            for poi_el in song_el.findall("Poi"):
                p_attr = poi_el.attrib
                poi_type = (p_attr.get("Type") or "").strip().lower()
                pos_sec = _parse_float(p_attr.get("Pos"))
                if pos_sec is None:
                    continue
                pos_ms = round(pos_sec * 1000.0, 3)

                if poi_type == "beatgrid":
                    grid_bpm = _parse_vdj_bpm(p_attr.get("Bpm")) or bpm or 120.0
                    beat_num = _parse_int(p_attr.get("Point")) or 1
                    beat_markers.append(BeatMarker(position_ms=pos_ms, bpm=grid_bpm, beat_number=beat_num))
                elif poi_type in ("cue", "loop"):
                    num = _parse_int(p_attr.get("Num"))
                    slot = (num - 1) if (num is not None and num >= 1) else None
                    size_sec = _parse_float(p_attr.get("Size"))
                    color = _parse_vdj_color(p_attr.get("Color"))
                    name = p_attr.get("Name", "")
                    if poi_type == "loop" or (size_sec is not None and size_sec > 0):
                        end_ms = round((pos_sec + (size_sec or 0.0)) * 1000.0, 3)
                        cues.append(
                            CuePoint(
                                position_ms=pos_ms,
                                end_ms=end_ms,
                                cue_type=CueType.LOOP,
                                slot=slot,
                                name=name,
                                color=color,
                            )
                        )
                    else:
                        cues.append(
                            CuePoint(
                                position_ms=pos_ms,
                                cue_type=CueType.HOT_CUE,
                                slot=slot,
                                name=name,
                                color=color,
                            )
                        )
                elif poi_type == "automix":
                    point_kind = (p_attr.get("Point") or p_attr.get("Name") or "").strip().lower()
                    ctype = CueType.FADE_OUT if "out" in point_kind else CueType.FADE_IN
                    cues.append(
                        CuePoint(
                            position_ms=pos_ms,
                            cue_type=ctype,
                            name=p_attr.get("Name", ""),
                            color=_parse_vdj_color(p_attr.get("Color")),
                        )
                    )
                elif poi_type == "remix":
                    num = _parse_int(p_attr.get("Num"))
                    slot = (num - 1) if (num is not None and num >= 1) else None
                    cues.append(
                        CuePoint(
                            position_ms=pos_ms,
                            cue_type=CueType.HOT_CUE,
                            slot=slot,
                            name=p_attr.get("Name", "Remix"),
                            color=_parse_vdj_color(p_attr.get("Color")),
                        )
                    )

            beat_markers.sort(key=lambda m: m.position_ms)
            if not beat_markers and bpm is not None:
                beat_markers = [BeatMarker(position_ms=0.0, bpm=bpm)]

            track = Track(
                track_id=f"vdj_{next_idx}",
                file_path=file_path,
                title=t_attr.get("Title", ""),
                artist=t_attr.get("Author", ""),
                album=t_attr.get("Album", ""),
                genre=t_attr.get("Genre", ""),
                grouping=t_attr.get("Grouping", ""),
                remixer=t_attr.get("Remix", ""),
                label=t_attr.get("Label", ""),
                composer=t_attr.get("Composer", ""),
                comment=t_attr.get("Comment", ""),
                bpm=bpm,
                musical_key=t_attr.get("Key", "") or s_attr.get("Key", ""),
                duration_ms=duration_ms,
                bitrate=_parse_int(i_attr.get("Bitrate")),
                file_size=_parse_int(song_el.attrib.get("FileSize")),
                year=_parse_int(t_attr.get("Year")),
                track_number=_parse_int(t_attr.get("TrackNumber")),
                rating=rating,
                play_count=_parse_int(i_attr.get("PlayCount")) or 0,
                color=_parse_vdj_color(t_attr.get("Color")),
                date_added=_parse_vdj_timestamp(i_attr.get("FirstSeen")),
                cues=cues,
                beatgrid=BeatGrid(markers=beat_markers),
                gain_db=gain_db,
            )
            next_idx += 1
            lib.add_track(track)
            tracks_by_path[track.canonical_path_key()] = track

        # Read Folders/**/*.vdjfolder and Playlists/**/*.m3u
        playlist_entries: dict[tuple[str, ...], list[str]] = {}
        folders_dir = vdj_dir / "Folders"
        if folders_dir.is_dir():
            for vdjf in sorted(folders_dir.rglob("*.vdjfolder")):
                rel = vdjf.relative_to(folders_dir)
                pl_parts = tuple(list(rel.parts[:-1]) + [rel.stem])
                if pl_parts:
                    playlist_entries[pl_parts] = self._read_vdjfolder(vdjf)

        playlists_dir = vdj_dir / "Playlists"
        if playlists_dir.is_dir():
            for m3u in sorted(playlists_dir.rglob("*.m3u")):
                rel = m3u.relative_to(playlists_dir)
                pl_parts = tuple(list(rel.parts[:-1]) + [rel.stem])
                if pl_parts and pl_parts not in playlist_entries:
                    playlist_entries[pl_parts] = self._read_m3u(m3u)

        def _resolve_song_ids(song_paths: list[str]) -> list[str]:
            nonlocal next_idx
            tids: list[str] = []
            for sp in song_paths:
                key = canonicalize_path(sp)
                trk = tracks_by_path.get(key)
                if trk is None:
                    trk = Track(track_id=f"vdj_{next_idx}", file_path=sp)
                    next_idx += 1
                    lib.add_track(trk)
                    tracks_by_path[key] = trk
                if trk.track_id not in tids:
                    tids.append(trk.track_id)
            return tids

        entries_by_parts: dict[tuple[str, ...], list[str]] = {
            parts: _resolve_song_ids(song_paths)
            for parts, song_paths in playlist_entries.items()
        }

        consumed_entries: set[tuple[str, ...]] = set()
        order_path = vdj_dir / _PLAYLIST_ORDER_FILENAME
        if order_path.is_file():
            try:
                order_doc = json.loads(order_path.read_text(encoding="utf-8"))
                tree_items = order_doc.get("tree", []) if isinstance(order_doc, dict) else []
                if isinstance(tree_items, list):
                    lib.root_playlist.children.extend(
                        self._restore_ordered_playlists(tree_items, entries_by_parts, consumed_entries)
                    )
            except Exception:
                consumed_entries.clear()
                lib.root_playlist.children.clear()

        for parts in sorted(entries_by_parts.keys(), key=lambda p: tuple(s.lower() for s in p)):
            if parts in consumed_entries:
                continue
            self._attach_playlist_parts(lib.root_playlist, parts, entries_by_parts[parts])

        return lib

    def _restore_ordered_playlists(
        self,
        items: list[dict[str, Any]],
        entries_by_parts: dict[tuple[str, ...], list[str]],
        consumed_entries: set[tuple[str, ...]],
    ) -> list[PlaylistNode]:
        nodes: list[PlaylistNode] = []
        for entry in items:
            if not isinstance(entry, dict):
                continue
            name = str(entry.get("name") or "")
            is_folder = bool(entry.get("is_folder", False))
            if is_folder:
                children = self._restore_ordered_playlists(
                    entry.get("children") or [], entries_by_parts, consumed_entries
                )
                nodes.append(PlaylistNode(name=name, is_folder=True, children=children))
            else:
                raw_parts = entry.get("parts") or []
                parts_key = tuple(str(p) for p in raw_parts if str(p))
                if parts_key in entries_by_parts:
                    consumed_entries.add(parts_key)
                    nodes.append(
                        PlaylistNode(
                            name=name,
                            is_folder=False,
                            track_ids=list(entries_by_parts[parts_key]),
                        )
                    )
        return nodes

    def _attach_playlist_parts(
        self,
        root: PlaylistNode,
        parts: tuple[str, ...],
        track_ids: list[str],
    ) -> None:
        parent = root
        for idx_part in range(len(parts) - 1):
            seg = parts[idx_part]
            folder_node = next(
                (ch for ch in parent.children if ch.name == seg and ch.is_folder),
                None,
            )
            if folder_node is None:
                existing_pl = next(
                    (ch for ch in parent.children if ch.name == seg and not ch.is_folder),
                    None,
                )
                if existing_pl is not None:
                    existing_pl.is_folder = True
                    if existing_pl.track_ids:
                        existing_pl.children.append(
                            PlaylistNode(
                                name=f"{seg} (Tracks)",
                                is_folder=False,
                                track_ids=list(existing_pl.track_ids),
                            )
                        )
                        existing_pl.track_ids = []
                    folder_node = existing_pl
                else:
                    folder_node = PlaylistNode(name=seg, is_folder=True)
                    parent.children.append(folder_node)
            parent = folder_node

        leaf_name = parts[-1]
        existing_leaf = next(
            (ch for ch in parent.children if ch.name == leaf_name and not ch.is_folder),
            None,
        )
        if existing_leaf is None:
            existing_folder = next(
                (ch for ch in parent.children if ch.name == leaf_name and ch.is_folder),
                None,
            )
            if existing_folder is not None:
                if track_ids:
                    existing_folder.children.insert(
                        0,
                        PlaylistNode(
                            name=f"{leaf_name} (Tracks)",
                            is_folder=False,
                            track_ids=list(track_ids),
                        ),
                    )
                return
            parent.children.append(
                PlaylistNode(name=leaf_name, is_folder=False, track_ids=list(track_ids))
            )
        else:
            for tid in track_ids:
                if tid not in existing_leaf.track_ids:
                    existing_leaf.track_ids.append(tid)

    def _read_vdjfolder(self, path: Path) -> list[str]:
        results: list[str] = []
        try:
            tree = ET.parse(str(path))
            root = tree.getroot()
            for el in root.iter():
                if el.tag.lower() == "song":
                    fp = el.attrib.get("path") or el.attrib.get("Path") or el.attrib.get("FilePath")
                    if fp:
                        results.append(fp.strip())
        except Exception:
            pass
        return results

    def _read_m3u(self, path: Path) -> list[str]:
        results: list[str] = []
        try:
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                stripped = line.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                results.append(stripped)
        except Exception:
            pass
        return results

    def _build_database_xml(
        self,
        tracks: list[Track],
        options: ConversionOptions,
    ) -> ET.ElementTree:
        root = ET.Element("VirtualDJ_Database", {"Version": "8.5"})
        for trk in tracks:
            song_attrib: dict[str, str] = {"FilePath": trk.file_path}
            if trk.file_size is not None:
                song_attrib["FileSize"] = str(trk.file_size)
            song_el = ET.SubElement(root, "Song", song_attrib)

            tags_attrib: dict[str, str] = {}
            if trk.artist:
                tags_attrib["Author"] = trk.artist
            if trk.title:
                tags_attrib["Title"] = trk.title
            if trk.album:
                tags_attrib["Album"] = trk.album
            if trk.genre:
                tags_attrib["Genre"] = trk.genre
            if trk.grouping:
                tags_attrib["Grouping"] = trk.grouping
            if trk.remixer:
                tags_attrib["Remix"] = trk.remixer
            if trk.label:
                tags_attrib["Label"] = trk.label
            if trk.composer:
                tags_attrib["Composer"] = trk.composer
            if trk.comment:
                tags_attrib["Comment"] = trk.comment
            if trk.year is not None:
                tags_attrib["Year"] = str(trk.year)
            if trk.track_number is not None:
                tags_attrib["TrackNumber"] = str(trk.track_number)
            if trk.musical_key:
                tags_attrib["Key"] = trk.musical_key
            if trk.bpm is not None:
                tags_attrib["Bpm"] = f"{trk.bpm:.2f}"
            if options.include_ratings_plays and trk.rating > 0:
                tags_attrib["Rating"] = str(max(0, min(5, trk.rating)))
            if options.include_colors and trk.color is not None:
                tags_attrib["Color"] = trk.color.to_hex()
            if tags_attrib:
                ET.SubElement(song_el, "Tags", tags_attrib)

            infos_attrib: dict[str, str] = {}
            if trk.duration_ms is not None:
                infos_attrib["SongLength"] = f"{trk.duration_ms / 1000.0:.3f}"
            if trk.bitrate is not None:
                infos_attrib["Bitrate"] = str(trk.bitrate)
            if options.include_ratings_plays and trk.play_count > 0:
                infos_attrib["PlayCount"] = str(trk.play_count)
            ts = _format_vdj_timestamp(trk.date_added)
            if ts:
                infos_attrib["FirstSeen"] = ts
            if infos_attrib:
                ET.SubElement(song_el, "Infos", infos_attrib)

            scan_attrib: dict[str, str] = {"Version": "801"}
            if trk.bpm is not None:
                scan_attrib["Bpm"] = _format_vdj_beat_period(trk.bpm)
            if trk.musical_key:
                scan_attrib["Key"] = trk.musical_key
            if trk.gain_db is not None:
                scan_attrib["Volume"] = f"{gain_db_to_linear(trk.gain_db):.6f}"
            if len(scan_attrib) > 1:
                ET.SubElement(song_el, "Scan", scan_attrib)

            # Cues and Loops
            for cue in trk.cues:
                if cue.is_loop:
                    if not options.include_loops:
                        continue
                    poi_attrib: dict[str, str] = {
                        "Type": "cue",
                        "Pos": f"{cue.position_ms / 1000.0:.6f}",
                        "Size": f"{max(0.0, (cue.end_ms or cue.position_ms) - cue.position_ms) / 1000.0:.6f}",
                    }
                    if cue.slot is not None:
                        poi_attrib["Num"] = str(cue.slot + 1)
                    if cue.name:
                        poi_attrib["Name"] = cue.name
                    if options.include_colors and cue.color is not None:
                        poi_attrib["Color"] = cue.color.to_hex()
                    ET.SubElement(song_el, "Poi", poi_attrib)
                elif cue.cue_type == CueType.HOT_CUE:
                    if not options.include_hot_cues:
                        continue
                    poi_attrib = {
                        "Type": "cue",
                        "Pos": f"{cue.position_ms / 1000.0:.6f}",
                    }
                    if cue.slot is not None:
                        poi_attrib["Num"] = str(cue.slot + 1)
                    if cue.name:
                        poi_attrib["Name"] = cue.name
                    if options.include_colors and cue.color is not None:
                        poi_attrib["Color"] = cue.color.to_hex()
                    ET.SubElement(song_el, "Poi", poi_attrib)
                elif cue.cue_type in (CueType.FADE_IN, CueType.FADE_OUT):
                    if not options.include_hot_cues:
                        continue
                    poi_attrib = {
                        "Type": "automix",
                        "Pos": f"{cue.position_ms / 1000.0:.6f}",
                        "Point": "fadeOut" if cue.cue_type == CueType.FADE_OUT else "fadeIn",
                    }
                    if cue.name:
                        poi_attrib["Name"] = cue.name
                    ET.SubElement(song_el, "Poi", poi_attrib)

            # Beatgrid anchors
            if options.include_beatgrids and trk.beatgrid.markers:
                for marker in trk.beatgrid.markers:
                    ET.SubElement(
                        song_el,
                        "Poi",
                        {
                            "Type": "beatgrid",
                            "Pos": f"{marker.position_ms / 1000.0:.6f}",
                            "Bpm": _format_vdj_beat_period(marker.bpm),
                            "Point": str(marker.beat_number),
                        },
                    )

        tree = ET.ElementTree(root)
        ET.indent(tree, space="  ")
        return tree

    def _build_vdjfolder_tree(self, tracks: list[Track]) -> ET.ElementTree:
        root = ET.Element("VirtualFolder")
        for trk in tracks:
            attrib: dict[str, str] = {"path": trk.file_path}
            if trk.title:
                attrib["title"] = trk.title
            if trk.artist:
                attrib["artist"] = trk.artist
            if trk.duration_ms is not None:
                attrib["songlength"] = f"{trk.duration_ms / 1000.0:.3f}"
            ET.SubElement(root, "song", attrib)
        tree = ET.ElementTree(root)
        ET.indent(tree, space="  ")
        return tree

    def _build_m3u_text(self, tracks: list[Track]) -> str:
        lines = ["#EXTM3U"]
        for trk in tracks:
            dur = int(round(trk.duration_ms / 1000.0)) if trk.duration_ms is not None else -1
            label = f"{trk.artist} - {trk.title}".strip(" -") or Path(trk.file_path).stem
            lines.append(f"#EXTINF:{dur},{label}")
            lines.append(trk.file_path)
        return "\n".join(lines) + "\n"

    def _normalize_playlist_paths(
        self,
        node: PlaylistNode,
        track_map: dict[str, Track],
        is_root: bool = False,
    ) -> PlaylistNode:
        """Return a normalized tree with hybrid folders split into '(Tracks)' and leaf track_ids storing deduplicated file paths."""
        norm_children = [
            self._normalize_playlist_paths(c, track_map, is_root=False)
            for c in node.children
        ]

        def _resolve_fps(tids: list[str]) -> list[str]:
            fps: list[str] = []
            seen: set[str] = set()
            for tid in tids:
                trk = track_map.get(tid)
                if trk is None or not trk.file_path:
                    continue
                k = canonicalize_path(trk.file_path)
                if k not in seen:
                    seen.add(k)
                    fps.append(trk.file_path)
            return fps

        if is_root:
            return PlaylistNode(name="ROOT", is_folder=True, children=norm_children)

        if node.is_folder or norm_children:
            children_out: list[PlaylistNode] = []
            if node.track_ids:
                fps = _resolve_fps(node.track_ids)
                if fps:
                    children_out.append(
                        PlaylistNode(name=f"{node.name} (Tracks)", is_folder=False, track_ids=fps)
                    )
            children_out.extend(norm_children)
            return PlaylistNode(name=node.name, is_folder=True, children=children_out)

        return PlaylistNode(
            name=node.name,
            is_folder=False,
            track_ids=_resolve_fps(node.track_ids),
        )

    def _merge_playlist_trees(
        self,
        dst_children: list[PlaylistNode],
        src_children: list[PlaylistNode],
    ) -> None:
        """Merge src_children into dst_children with incoming sibling order first and untouched existing nodes after."""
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
                self._merge_playlist_trees(match.children, src_node.children)
                merged.append(match)
            else:
                if match is None:
                    merged.append(
                        PlaylistNode(
                            name=src_node.name,
                            is_folder=False,
                            track_ids=list(src_node.track_ids),
                        )
                    )
                else:
                    match.track_ids = list(src_node.track_ids)
                    merged.append(match)

        for idx, dst_node in enumerate(dst_children):
            if idx not in matched_indices:
                merged.append(dst_node)

        dst_children[:] = merged

    def write(
        self,
        library: Library,
        target_path: str,
        options: ConversionOptions,
    ) -> TargetResult:
        vdj_dir, db_xml = self._resolve_paths(target_path)
        result = TargetResult(
            target_format=FormatId.VIRTUALDJ,
            target_path=str(vdj_dir if Path(target_path).suffix.lower() != ".xml" else db_xml),
            success=True,
            dry_run=options.dry_run,
        )

        incoming_lib = library
        if options.selected_playlists is not None:
            incoming_lib = library.filter_by_playlists(set(options.selected_playlists))
        if options.path_remaps:
            incoming_lib = copy.deepcopy(incoming_lib)
            for trk in incoming_lib.tracks.values():
                trk.file_path = apply_path_remaps(trk.file_path, options.path_remaps)

        merged_tracks: dict[str, Track] = {}
        existing_root = PlaylistNode(name="ROOT", is_folder=True)

        if options.incremental_merge and db_xml.is_file():
            try:
                existing_lib = self.read(str(db_xml))
                for trk in existing_lib.tracks.values():
                    merged_tracks[trk.canonical_path_key()] = copy.deepcopy(trk)
                existing_root = self._normalize_playlist_paths(
                    existing_lib.root_playlist, existing_lib.tracks, is_root=True
                )
            except Exception as exc:
                result.warnings.append(f"Could not read existing VirtualDJ database for merge: {exc}")

        incoming_keys: set[str] = set()
        for incoming in incoming_lib.tracks.values():
            key = incoming.canonical_path_key()
            incoming_keys.add(key)
            trk_copy = copy.deepcopy(incoming)
            if not options.include_colors:
                trk_copy.color = None
                for c in trk_copy.cues:
                    c.color = None
            if not options.include_beatgrids:
                trk_copy.beatgrid = BeatGrid()
            if not options.include_ratings_plays:
                trk_copy.rating = 0
                trk_copy.play_count = 0

            if key in merged_tracks:
                result.tracks_updated += 1
            else:
                result.tracks_added += 1
            merged_tracks[key] = trk_copy

        all_tracks = list(merged_tracks.values())
        result.tracks_written = result.tracks_added + result.tracks_updated

        for trk in all_tracks:
            if trk.canonical_path_key() not in incoming_keys:
                continue
            for c in trk.cues:
                if c.is_loop and options.include_loops:
                    result.loops_written += 1
                elif c.cue_type == CueType.HOT_CUE and options.include_hot_cues:
                    result.hot_cues_written += 1
            if options.include_beatgrids and trk.beatgrid.markers:
                result.beatgrids_written += 1
                if trk.beatgrid.is_dynamic:
                    result.dynamic_beatgrids_written += 1

        merged_root = existing_root if options.incremental_merge else PlaylistNode(name="ROOT", is_folder=True)
        if options.include_playlists:
            incoming_root = self._normalize_playlist_paths(
                incoming_lib.root_playlist, incoming_lib.tracks, is_root=True
            )
            self._merge_playlist_trees(merged_root.children, incoming_root.children)
            result.playlists_written = sum(1 for _ in incoming_root.iter_playlists())

        if options.dry_run:
            return result

        vdj_dir.mkdir(parents=True, exist_ok=True)
        db_tree = self._build_database_xml(all_tracks, options)
        db_tree.write(str(db_xml), encoding="utf-8", xml_declaration=True)

        folders_dir = vdj_dir / "Folders"
        playlists_dir = vdj_dir / "Playlists"
        folders_dir.mkdir(parents=True, exist_ok=True)
        playlists_dir.mkdir(parents=True, exist_ok=True)

        if not options.incremental_merge:
            for base_dir, pattern in ((folders_dir, "*.vdjfolder"), (playlists_dir, "*.m3u")):
                for old_file in base_dir.rglob(pattern):
                    old_file.unlink(missing_ok=True)
                for sub_dir in sorted((p for p in base_dir.rglob("*") if p.is_dir()), reverse=True):
                    try:
                        sub_dir.rmdir()
                    except OSError:
                        pass

        def _write_and_record_tree(
            nodes: list[PlaylistNode],
            parent_parts: list[str],
        ) -> list[dict[str, Any]]:
            recorded: list[dict[str, Any]] = []
            for node in nodes:
                seg = _sanitize_segment(node.name)
                parts = parent_parts + [seg]
                if node.is_folder:
                    recorded.append(
                        {
                            "name": node.name,
                            "is_folder": True,
                            "children": _write_and_record_tree(node.children, parts),
                        }
                    )
                else:
                    pl_tracks: list[Track] = []
                    for fp in node.track_ids:
                        trk = merged_tracks.get(canonicalize_path(fp))
                        if trk is None:
                            trk = Track(track_id="tmp", file_path=fp)
                        pl_tracks.append(trk)

                    vdjf_path = folders_dir.joinpath(*parts[:-1], f"{parts[-1]}.vdjfolder")
                    vdjf_path.parent.mkdir(parents=True, exist_ok=True)
                    self._build_vdjfolder_tree(pl_tracks).write(
                        str(vdjf_path), encoding="utf-8", xml_declaration=True
                    )

                    m3u_path = playlists_dir.joinpath(*parts[:-1], f"{parts[-1]}.m3u")
                    m3u_path.parent.mkdir(parents=True, exist_ok=True)
                    m3u_path.write_text(self._build_m3u_text(pl_tracks), encoding="utf-8")

                    recorded.append(
                        {
                            "name": node.name,
                            "is_folder": False,
                            "parts": parts,
                        }
                    )
            return recorded

        order_file = vdj_dir / _PLAYLIST_ORDER_FILENAME
        if options.include_playlists or (options.incremental_merge and merged_root.children):
            order_tree = _write_and_record_tree(merged_root.children, [])
            order_file.write_text(
                json.dumps({"version": 1, "tree": order_tree}, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
        else:
            order_file.unlink(missing_ok=True)

        return result
