"""Adapters for Algoriddim djay Pro and Apple Music / iTunes XML libraries."""

from __future__ import annotations

import copy
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import plistlib
import sqlite3
from typing import Any, Optional
import uuid

from djcu2.adapters.base import (
    AdapterCapabilities,
    BaseAdapter,
    dedup_paths,
    file_uri_to_path,
    is_linux_platform,
    is_windows_platform,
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
from djcu2.core.translate import prepare_library_for_conversion

_DJAY_SQLITE_DDL = """
CREATE TABLE IF NOT EXISTS metadata (
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS media_items (
    item_id TEXT PRIMARY KEY,
    file_path TEXT NOT NULL,
    title TEXT DEFAULT '',
    artist TEXT DEFAULT '',
    album TEXT DEFAULT '',
    genre TEXT DEFAULT '',
    grouping TEXT DEFAULT '',
    remixer TEXT DEFAULT '',
    label TEXT DEFAULT '',
    composer TEXT DEFAULT '',
    comment TEXT DEFAULT '',
    bpm REAL,
    musical_key TEXT DEFAULT '',
    duration_ms REAL,
    sample_rate INTEGER DEFAULT 44100,
    bitrate INTEGER,
    file_size INTEGER,
    year INTEGER,
    track_number INTEGER,
    rating INTEGER DEFAULT 0,
    play_count INTEGER DEFAULT 0,
    color_hex TEXT DEFAULT '',
    date_added TEXT DEFAULT '',
    energy INTEGER,
    beatgrid_locked INTEGER DEFAULT 0,
    loudness_lufs REAL,
    true_peak_dbtp REAL,
    gain_db REAL
);

CREATE TABLE IF NOT EXISTS cue_points (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id TEXT NOT NULL,
    slot INTEGER,
    cue_type TEXT NOT NULL,
    position_ms REAL NOT NULL,
    end_ms REAL,
    name TEXT DEFAULT '',
    color_hex TEXT DEFAULT '',
    active_loop INTEGER DEFAULT 0,
    FOREIGN KEY(item_id) REFERENCES media_items(item_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS beatgrid_anchors (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id TEXT NOT NULL,
    position_ms REAL NOT NULL,
    bpm REAL NOT NULL,
    beat_number INTEGER DEFAULT 1,
    meter TEXT DEFAULT '4/4',
    FOREIGN KEY(item_id) REFERENCES media_items(item_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS playlists (
    playlist_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    parent_id TEXT DEFAULT '',
    is_folder INTEGER DEFAULT 0,
    sort_order INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS playlist_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    playlist_id TEXT NOT NULL,
    item_id TEXT NOT NULL,
    position INTEGER DEFAULT 0,
    FOREIGN KEY(playlist_id) REFERENCES playlists(playlist_id) ON DELETE CASCADE
);
"""


def _resolve_djay_target(target_path: str) -> tuple[Path, str]:
    """Return (resolved_file_path, storage_mode) where mode is 'sqlite' or 'json'."""
    p = Path(target_path)
    if p.suffix.lower() == ".json":
        return (p, "json")
    if p.suffix.lower() == ".djaymedialibrary":
        if p.is_file():
            # Existing single-file JSON or SQLite
            with open(p, "rb") as fh:
                head = fh.read(16).lstrip()
            if head.startswith(b"{") or head.startswith(b"["):
                return (p, "json")
            if head.startswith(b"SQLite format 3"):
                return (p, "sqlite")
        return (p / "MediaLibrary.db", "sqlite")
    if p.is_dir():
        for candidate in ("MediaLibrary.db", "Library.db", "library.json"):
            cand = p / candidate
            if cand.is_file():
                return (cand, "json" if cand.suffix.lower() == ".json" else "sqlite")
        return (p / "MediaLibrary.db", "sqlite")
    return (p, "sqlite")


def _parse_color_opt(hex_val: Optional[str]) -> Optional[RGBColor]:
    if not hex_val:
        return None
    try:
        return RGBColor.from_hex(hex_val)
    except ValueError:
        return None


def _stable_persistent_id(seed: str) -> str:
    """Return an uppercase 16-char hex persistent ID compatible with iTunes XML."""
    return hashlib.sha1(seed.encode("utf-8")).hexdigest()[:16].upper()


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


class DjayProAdapter(BaseAdapter):
    """Read/write adapter for Algoriddim djay Pro MediaLibrary.db / .djayMediaLibrary."""

    format_id = FormatId.DJAY_PRO
    display_name = "Algoriddim djay Pro"
    description = "Algoriddim djay Pro SQLite/JSON library with fluid beatgrids, cues & loops"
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
        default_extension=".db",
        is_directory_target=False,
    )

    def detect_default_paths(self) -> list[str]:
        """Detect Algoriddim djay Pro libraries on Windows and Linux (read-only)."""
        home = Path.home()
        candidates: list[Path] = []

        local_env = (os.environ.get("LOCALAPPDATA") or "").strip()
        if local_env or is_windows_platform():
            local_app = Path(local_env) if local_env else (home / "AppData" / "Local")
            candidates.extend(
                [
                    local_app / "Algoriddim" / "djay Pro" / "MediaLibrary.db",
                    local_app / "Algoriddim" / "MediaLibrary.db",
                ]
            )
            packages_dir = local_app / "Packages"
            try:
                if packages_dir.is_dir():
                    for pkg in packages_dir.glob("59BEBC1A.djayPro*"):
                        candidates.append(
                            pkg / "LocalState" / "Library" / "djay Media Library.djayMediaLibrary"
                        )
            except OSError:
                pass

        candidates.extend(
            [
                home / "Music" / "djay" / "djay Media Library.djayMediaLibrary",
                home / "Music" / "djay" / "djay Media Library.djayMediaLibrary" / "MediaLibrary.db",
                home / "Music" / "djay" / "MediaLibrary.db",
                (
                    home
                    / "Library"
                    / "Group Containers"
                    / "VJXTL73S8G.com.algoriddim.djay-pro-mac"
                    / "Library"
                    / "Application Support"
                    / "Algoriddim"
                    / "djay Media Library.djayMediaLibrary"
                ),
                (
                    home
                    / "Library"
                    / "Containers"
                    / "com.algoriddim.djay-pro-mac"
                    / "Data"
                    / "Library"
                    / "Application Support"
                    / "Algoriddim"
                    / "djay Media Library.djayMediaLibrary"
                ),
            ]
        )

        if is_linux_platform():
            xdg_data = (os.environ.get("XDG_DATA_HOME") or "").strip()
            data_roots = [Path(xdg_data)] if xdg_data else []
            data_roots.append(home / ".local" / "share")
            for data_root in data_roots:
                candidates.extend(
                    [
                        data_root / "Algoriddim" / "djay Pro" / "MediaLibrary.db",
                        data_root / "Algoriddim" / "MediaLibrary.db",
                        data_root / "djay" / "MediaLibrary.db",
                    ]
                )
            for wine_user in iter_wine_user_dirs(home):
                candidates.extend(
                    [
                        wine_user / "AppData" / "Local" / "Algoriddim" / "djay Pro" / "MediaLibrary.db",
                        wine_user / "AppData" / "Local" / "Algoriddim" / "MediaLibrary.db",
                        wine_user / "Music" / "djay" / "djay Media Library.djayMediaLibrary",
                    ]
                )

        existing: list[Path] = []
        for cand in candidates:
            try:
                if cand.exists():
                    existing.append(cand)
            except OSError:
                continue
        return dedup_paths(existing)

    def read(self, source_path: str) -> Library:
        """Read djay Pro SQLite (normalized or YapDatabase) or JSON library read-only."""
        resolved, mode = _resolve_djay_target(source_path)
        if not resolved.is_file():
            raise FileNotFoundError(f"djay Pro library not found: {source_path}")

        if mode == "json":
            with open(resolved, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            return self._read_json_dict(data, source_path)

        # Peek file header in case a .db path actually contains JSON
        with open(resolved, "rb") as fh:
            magic = fh.read(16).lstrip()
        if magic.startswith(b"{"):
            with open(resolved, "r", encoding="utf-8") as fh:
                return self._read_json_dict(json.load(fh), source_path)

        uri = resolved.resolve().as_uri() + "?mode=ro"
        con = sqlite3.connect(uri, uri=True)
        con.row_factory = sqlite3.Row
        try:
            tables = {
                r["name"]
                for r in con.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            if "media_items" in tables:
                return self._read_normalized_sqlite(con, source_path)
            if "database2" in tables:
                return self._read_yap_sqlite(con, source_path)
            raise ValueError(f"Unsupported djay Pro SQLite schema in {resolved}")
        finally:
            con.close()

    def _read_normalized_sqlite(self, con: sqlite3.Connection, source_path: str) -> Library:
        lib = Library(source_format=FormatId.DJAY_PRO, source_path=str(source_path))
        cues_by_item: dict[str, list[CuePoint]] = {}
        for cr in con.execute("SELECT * FROM cue_points ORDER BY id").fetchall():
            ctype = CueType(cr["cue_type"]) if cr["cue_type"] else CueType.HOT_CUE
            cues_by_item.setdefault(str(cr["item_id"]), []).append(
                CuePoint(
                    position_ms=float(cr["position_ms"]),
                    cue_type=ctype,
                    slot=int(cr["slot"]) if cr["slot"] is not None else None,
                    end_ms=float(cr["end_ms"]) if cr["end_ms"] is not None else None,
                    name=str(cr["name"] or ""),
                    color=_parse_color_opt(cr["color_hex"]),
                    active_loop=bool(cr["active_loop"]),
                )
            )

        grids_by_item: dict[str, list[BeatMarker]] = {}
        for br in con.execute(
            "SELECT * FROM beatgrid_anchors ORDER BY item_id, position_ms"
        ).fetchall():
            grids_by_item.setdefault(str(br["item_id"]), []).append(
                BeatMarker(
                    position_ms=float(br["position_ms"]),
                    bpm=float(br["bpm"]),
                    beat_number=int(br["beat_number"] or 1),
                    meter=str(br["meter"] or "4/4"),
                )
            )

        mr_cols = {
            r[1] for r in con.execute("PRAGMA table_info(media_items)").fetchall()
        }
        for mr in con.execute("SELECT * FROM media_items ORDER BY rowid").fetchall():
            iid = str(mr["item_id"])
            markers = grids_by_item.get(iid, [])
            beatgrid = BeatGrid(markers=markers, locked=bool(mr["beatgrid_locked"]))
            loudness_lufs = (
                float(mr["loudness_lufs"])
                if "loudness_lufs" in mr_cols and mr["loudness_lufs"] is not None
                else None
            )
            true_peak_dbtp = (
                float(mr["true_peak_dbtp"])
                if "true_peak_dbtp" in mr_cols and mr["true_peak_dbtp"] is not None
                else None
            )
            gain_db = (
                float(mr["gain_db"])
                if "gain_db" in mr_cols and mr["gain_db"] is not None
                else None
            )
            lib.add_track(
                Track(
                    track_id=iid,
                    file_path=str(mr["file_path"] or ""),
                    title=str(mr["title"] or ""),
                    artist=str(mr["artist"] or ""),
                    album=str(mr["album"] or ""),
                    genre=str(mr["genre"] or ""),
                    grouping=str(mr["grouping"] or ""),
                    remixer=str(mr["remixer"] or ""),
                    label=str(mr["label"] or ""),
                    composer=str(mr["composer"] or ""),
                    comment=str(mr["comment"] or ""),
                    bpm=float(mr["bpm"]) if mr["bpm"] is not None else beatgrid.primary_bpm,
                    musical_key=str(mr["musical_key"] or ""),
                    duration_ms=float(mr["duration_ms"]) if mr["duration_ms"] is not None else None,
                    sample_rate=int(mr["sample_rate"] or 44100),
                    bitrate=int(mr["bitrate"]) if mr["bitrate"] is not None else None,
                    file_size=int(mr["file_size"]) if mr["file_size"] is not None else None,
                    year=int(mr["year"]) if mr["year"] is not None else None,
                    track_number=int(mr["track_number"]) if mr["track_number"] is not None else None,
                    rating=int(mr["rating"] or 0),
                    play_count=int(mr["play_count"] or 0),
                    color=_parse_color_opt(mr["color_hex"]),
                    date_added=str(mr["date_added"]) if mr["date_added"] else None,
                    cues=cues_by_item.get(iid, []),
                    beatgrid=beatgrid,
                    energy=int(mr["energy"]) if mr["energy"] is not None else None,
                    loudness_lufs=loudness_lufs,
                    true_peak_dbtp=true_peak_dbtp,
                    gain_db=gain_db,
                )
            )

        pl_rows = con.execute("SELECT * FROM playlists ORDER BY sort_order, rowid").fetchall()
        items_by_pl: dict[str, list[str]] = {}
        for pir in con.execute(
            "SELECT playlist_id, item_id FROM playlist_items ORDER BY position, id"
        ).fetchall():
            items_by_pl.setdefault(str(pir["playlist_id"]), []).append(str(pir["item_id"]))

        nodes: dict[str, PlaylistNode] = {}
        parent_map: dict[str, str] = {}
        ordered_ids: list[str] = []
        for pr in pl_rows:
            pid = str(pr["playlist_id"])
            ordered_ids.append(pid)
            parent_map[pid] = str(pr["parent_id"] or "")
            nodes[pid] = PlaylistNode(
                name=str(pr["name"]),
                is_folder=bool(pr["is_folder"]),
                track_ids=items_by_pl.get(pid, []),
                node_id=pid,
            )
        def _creates_cycle(child_pid: str, parent_pid: str) -> bool:
            cur = parent_pid
            seen: set[str] = {child_pid}
            while cur and cur in nodes:
                if cur in seen:
                    return True
                seen.add(cur)
                cur = parent_map.get(cur, "")
            return False

        for pid in ordered_ids:
            parent_id = parent_map.get(pid, "")
            if parent_id and parent_id in nodes and not _creates_cycle(pid, parent_id):
                nodes[parent_id].children.append(nodes[pid])
            else:
                lib.root_playlist.children.append(nodes[pid])
        return lib

    def _read_yap_sqlite(self, con: sqlite3.Connection, source_path: str) -> Library:
        """Read YapDatabase `database2` collection/key/data JSON blobs used by native djay Pro."""
        lib = Library(source_format=FormatId.DJAY_PRO, source_path=str(source_path))
        rows = con.execute("SELECT collection, key, data FROM database2 ORDER BY rowid").fetchall()
        playlists_raw: list[tuple[int, str, dict[str, Any]]] = []
        for idx, row in enumerate(rows):
            coll = str(row["collection"] or "")
            raw_data = row["data"]
            if isinstance(raw_data, bytes):
                try:
                    payload = json.loads(raw_data.decode("utf-8"))
                except Exception:
                    continue
            elif isinstance(raw_data, str):
                try:
                    payload = json.loads(raw_data)
                except Exception:
                    continue
            else:
                continue

            if not isinstance(payload, dict):
                continue

            if "mediaitem" in coll.lower() or "track" in coll.lower():
                track = self._track_from_json_dict(str(row["key"]), payload)
                lib.add_track(track)
            elif "playlist" in coll.lower():
                playlists_raw.append((idx, str(row["key"]), payload))

        if any("sortOrder" in pdata for _, _, pdata in playlists_raw):
            playlists_raw.sort(
                key=lambda item: (
                    int(item[2].get("sortOrder", 0)) if item[2].get("sortOrder") is not None else 0,
                    item[0],
                )
            )

        nodes: dict[str, PlaylistNode] = {}
        parent_map: dict[str, str] = {}
        ordered_pids: list[str] = []
        for _, pid, pdata in playlists_raw:
            tids = [str(x) for x in pdata.get("trackIds", pdata.get("items", []))]
            parent_id = str(pdata.get("parentId") or pdata.get("parent") or "")
            nodes[pid] = PlaylistNode(
                name=str(pdata.get("name", pid)),
                is_folder=bool(pdata.get("isFolder", False)),
                track_ids=tids,
                node_id=pid,
            )
            parent_map[pid] = parent_id
            ordered_pids.append(pid)

        for pid in ordered_pids:
            parent_id = parent_map.get(pid, "")
            if parent_id and parent_id in nodes and parent_id != pid:
                nodes[parent_id].children.append(nodes[pid])
            else:
                lib.root_playlist.children.append(nodes[pid])
        return lib

    def _read_json_dict(self, data: dict[str, Any], source_path: str) -> Library:
        lib = Library(source_format=FormatId.DJAY_PRO, source_path=str(source_path))
        for idx, raw_t in enumerate(data.get("tracks", data.get("mediaItems", []))):
            tid = str(raw_t.get("trackId") or raw_t.get("id") or f"djay_{idx + 1}")
            lib.add_track(self._track_from_json_dict(tid, raw_t))

        def _build_pl(pdict: dict[str, Any]) -> PlaylistNode:
            node = PlaylistNode(
                name=str(pdict.get("name", "Playlist")),
                is_folder=bool(pdict.get("isFolder", False)),
                track_ids=[str(t) for t in pdict.get("trackIds", [])],
                node_id=str(pdict.get("id", "")),
            )
            for child in pdict.get("children", []):
                node.children.append(_build_pl(child))
            return node

        for pdict in data.get("playlists", []):
            lib.root_playlist.children.append(_build_pl(pdict))
        return lib

    def _track_from_json_dict(self, tid: str, payload: dict[str, Any]) -> Track:
        raw_path = str(payload.get("filePath") or payload.get("location") or "")
        file_path = file_uri_to_path(raw_path) if raw_path.lower().startswith("file://") else raw_path
        cues: list[CuePoint] = []
        for idx, c in enumerate(payload.get("cuePoints", payload.get("cues", []))):
            ctype_raw = str(c.get("type", "hot_cue"))
            ctype = CueType(ctype_raw) if ctype_raw in {t.value for t in CueType} else CueType.HOT_CUE
            cues.append(
                CuePoint(
                    position_ms=float(c.get("positionMs", c.get("position_ms", 0.0))),
                    cue_type=ctype,
                    slot=c.get("slot", idx),
                    end_ms=float(c["endMs"]) if c.get("endMs") is not None else None,
                    name=str(c.get("name", "")),
                    color=_parse_color_opt(c.get("color")),
                    active_loop=bool(c.get("activeLoop", False)),
                )
            )
        for idx, lp in enumerate(payload.get("loops", [])):
            cues.append(
                CuePoint(
                    position_ms=float(lp.get("startMs", lp.get("positionMs", 0.0))),
                    cue_type=CueType.LOOP,
                    slot=lp.get("slot", idx),
                    end_ms=float(lp["endMs"]) if lp.get("endMs") is not None else None,
                    name=str(lp.get("name", "")),
                    color=_parse_color_opt(lp.get("color")),
                    active_loop=bool(lp.get("activeLoop", False)),
                )
            )

        markers = [
            BeatMarker(
                position_ms=float(m.get("positionMs", m.get("position_ms", 0.0))),
                bpm=float(m.get("bpm", 120.0)),
                beat_number=int(m.get("beatNumber", m.get("beat_number", 1))),
                meter=str(m.get("meter", "4/4")),
            )
            for m in payload.get("beatgrid", payload.get("beatGrid", []))
        ]
        beatgrid = BeatGrid(markers=markers, locked=bool(payload.get("beatgridLocked", False)))
        return Track(
            track_id=tid,
            file_path=file_path,
            title=str(payload.get("title", "")),
            artist=str(payload.get("artist", "")),
            album=str(payload.get("album", "")),
            genre=str(payload.get("genre", "")),
            grouping=str(payload.get("grouping", "")),
            remixer=str(payload.get("remixer", "")),
            label=str(payload.get("label", "")),
            composer=str(payload.get("composer", "")),
            comment=str(payload.get("comment", "")),
            bpm=float(payload["bpm"]) if payload.get("bpm") is not None else beatgrid.primary_bpm,
            musical_key=str(payload.get("musicalKey", payload.get("key", ""))),
            duration_ms=float(payload["durationMs"]) if payload.get("durationMs") is not None else None,
            sample_rate=int(payload.get("sampleRate", 44100)),
            bitrate=int(payload["bitrate"]) if payload.get("bitrate") is not None else None,
            file_size=int(payload["fileSize"]) if payload.get("fileSize") is not None else None,
            year=int(payload["year"]) if payload.get("year") is not None else None,
            track_number=int(payload["trackNumber"]) if payload.get("trackNumber") is not None else None,
            rating=int(payload.get("rating", 0)),
            play_count=int(payload.get("playCount", 0)),
            color=_parse_color_opt(payload.get("color")),
            date_added=payload.get("dateAdded"),
            cues=cues,
            beatgrid=beatgrid,
            energy=int(payload["energy"]) if payload.get("energy") is not None else None,
            loudness_lufs=(
                float(payload["loudnessLufs"])
                if payload.get("loudnessLufs") is not None
                else None
            ),
            true_peak_dbtp=(
                float(payload["truePeakDbtp"])
                if payload.get("truePeakDbtp") is not None
                else None
            ),
            gain_db=(
                float(payload["gainDb"])
                if payload.get("gainDb") is not None
                else None
            ),
        )

    def write(
        self,
        library: Library,
        target_path: str,
        options: ConversionOptions,
    ) -> TargetResult:
        """Write canonical Library into djay Pro SQLite or JSON library."""
        prepared = prepare_library_for_conversion(library, options)
        resolved, mode = _resolve_djay_target(target_path)
        result = TargetResult(
            target_format=FormatId.DJAY_PRO,
            target_path=str(resolved),
            success=True,
            dry_run=options.dry_run,
        )

        existing_keys: set[str] = set()
        if options.incremental_merge and resolved.is_file():
            try:
                existing_lib = self.read(str(resolved))
                existing_keys = {t.canonical_path_key() for t in existing_lib.tracks.values()}
            except Exception:
                existing_keys = set()

        for track in prepared.tracks.values():
            if track.canonical_path_key() in existing_keys:
                result.tracks_updated += 1
            else:
                result.tracks_added += 1
            result.tracks_written += 1

            for cue in track.cues:
                if cue.cue_type == CueType.HOT_CUE and options.include_hot_cues:
                    result.hot_cues_written += 1
                elif (cue.cue_type == CueType.LOOP or cue.is_loop) and options.include_loops:
                    result.loops_written += 1
            if options.include_beatgrids and (track.beatgrid.markers or track.bpm):
                result.beatgrids_written += 1
                if track.beatgrid.is_dynamic:
                    result.dynamic_beatgrids_written += 1

        if options.include_playlists:
            prepared.root_playlist = _normalize_playlist_node(prepared.root_playlist, is_root=True)
            result.playlists_written = sum(1 for _ in prepared.root_playlist.iter_playlists())

        if options.dry_run:
            return result

        resolved.parent.mkdir(parents=True, exist_ok=True)
        if mode == "json":
            self._write_json(prepared, resolved, options)
        else:
            self._write_sqlite(prepared, resolved, options)
        return result

    def _write_json(self, lib: Library, resolved: Path, options: ConversionOptions) -> None:
        merged_tracks: dict[str, dict[str, Any]] = {}
        used_track_ids: set[str] = set()
        existing_root = PlaylistNode(name="ROOT", is_folder=True)

        def _parse_json_pl(pdict: dict[str, Any]) -> PlaylistNode:
            return PlaylistNode(
                name=str(pdict.get("name", "Playlist")),
                is_folder=bool(pdict.get("isFolder", False)),
                track_ids=[str(t) for t in pdict.get("trackIds", [])],
                children=[_parse_json_pl(c) for c in pdict.get("children", [])],
                node_id=str(pdict.get("id", "")),
            )

        if options.incremental_merge and resolved.is_file():
            with open(resolved, "r", encoding="utf-8") as fh:
                old = json.load(fh)
            for idx, item in enumerate(old.get("tracks", [])):
                tid = str(item.get("trackId") or item.get("id") or f"djay_{idx + 1}")
                key = canonicalize_path(str(item.get("filePath", ""))) or tid
                merged_tracks[key] = item
                used_track_ids.add(tid)
            existing_root.children = [
                _parse_json_pl(p) for p in old.get("playlists", []) if isinstance(p, dict)
            ]

        incoming_id_remap: dict[str, str] = {}
        next_tid_num = len(used_track_ids) + 1
        for track in lib.tracks.values():
            key = track.canonical_path_key() or track.track_id
            existing_item = merged_tracks.get(key)
            if existing_item is not None:
                target_tid = str(existing_item.get("trackId") or track.track_id)
            else:
                target_tid = track.track_id
                if not target_tid or target_tid in used_track_ids:
                    while f"djay_{next_tid_num}" in used_track_ids:
                        next_tid_num += 1
                    target_tid = f"djay_{next_tid_num}"
                used_track_ids.add(target_tid)
            incoming_id_remap[track.track_id] = target_tid

            tdict = {
                "trackId": target_tid,
                "filePath": track.file_path,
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
                "musicalKey": track.musical_key,
                "durationMs": track.duration_ms,
                "sampleRate": track.sample_rate,
                "bitrate": track.bitrate,
                "fileSize": track.file_size,
                "year": track.year,
                "trackNumber": track.track_number,
                "rating": track.rating if options.include_ratings_plays else 0,
                "playCount": track.play_count if options.include_ratings_plays else 0,
                "color": track.color.to_hex() if (track.color and options.include_colors) else None,
                "dateAdded": track.date_added,
                "energy": track.energy,
                "loudnessLufs": track.loudness_lufs,
                "truePeakDbtp": track.true_peak_dbtp,
                "gainDb": track.gain_db,
                "beatgridLocked": track.beatgrid.locked,
                "beatgrid": [
                    {
                        "positionMs": m.position_ms,
                        "bpm": m.bpm,
                        "beatNumber": m.beat_number,
                        "meter": m.meter,
                    }
                    for m in track.beatgrid.markers
                ]
                if options.include_beatgrids
                else [],
                "cues": [
                    {
                        "positionMs": c.position_ms,
                        "type": c.cue_type.value,
                        "slot": c.slot,
                        "endMs": c.end_ms,
                        "name": c.name,
                        "color": c.color.to_hex() if (c.color and options.include_colors) else None,
                        "activeLoop": c.active_loop,
                    }
                    for c in track.cues
                ],
            }
            merged_tracks[key] = tdict

        def _serialize_pl(node: PlaylistNode) -> dict[str, Any]:
            return {
                "id": node.node_id or str(uuid.uuid4()),
                "name": node.name,
                "isFolder": node.is_folder,
                "trackIds": list(node.track_ids),
                "children": [_serialize_pl(c) for c in node.children],
            }

        merged_root = existing_root if options.incremental_merge else PlaylistNode(name="ROOT", is_folder=True)
        if options.include_playlists:
            _merge_playlist_trees(
                merged_root.children, lib.root_playlist.children, incoming_id_remap
            )
        playlists_out = [_serialize_pl(c) for c in merged_root.children]

        payload = {
            "format": "djay_pro",
            "version": "5.0",
            "tracks": list(merged_tracks.values()),
            "playlists": playlists_out,
        }
        with open(resolved, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2)

    def _write_sqlite(self, lib: Library, resolved: Path, options: ConversionOptions) -> None:
        if not options.incremental_merge and resolved.exists():
            resolved.unlink()

        con = sqlite3.connect(str(resolved))
        con.row_factory = sqlite3.Row
        try:
            con.execute("PRAGMA foreign_keys = ON;")
            con.executescript(_DJAY_SQLITE_DDL)
            existing_cols = {
                r[1] for r in con.execute("PRAGMA table_info(media_items)").fetchall()
            }
            for col_name, col_type in (
                ("loudness_lufs", "REAL"),
                ("true_peak_dbtp", "REAL"),
                ("gain_db", "REAL"),
            ):
                if col_name not in existing_cols:
                    con.execute(
                        f"ALTER TABLE media_items ADD COLUMN {col_name} {col_type}"
                    )
            con.execute(
                "INSERT OR REPLACE INTO metadata (key, value) VALUES ('format', 'djay_pro'), ('version', '5.0')"
            )

            existing_by_path: dict[str, str] = {}
            used_item_ids: set[str] = set()
            for row in con.execute("SELECT item_id, file_path FROM media_items").fetchall():
                iid = str(row["item_id"])
                existing_by_path[canonicalize_path(row["file_path"])] = iid
                used_item_ids.add(iid)

            canonical_to_item: dict[str, str] = {}
            next_item_num = len(used_item_ids) + 1
            for track in lib.tracks.values():
                ckey = track.canonical_path_key()
                if ckey in existing_by_path:
                    item_id = existing_by_path[ckey]
                else:
                    item_id = track.track_id
                    if not item_id or item_id in used_item_ids:
                        while f"djay_{next_item_num}" in used_item_ids:
                            next_item_num += 1
                        item_id = f"djay_{next_item_num}"
                    used_item_ids.add(item_id)
                canonical_to_item[track.track_id] = item_id
                color_hex = (
                    track.color.to_hex() if (track.color and options.include_colors) else ""
                )
                con.execute(
                    """
                    INSERT OR REPLACE INTO media_items (
                        item_id, file_path, title, artist, album, genre, grouping,
                        remixer, label, composer, comment, bpm, musical_key,
                        duration_ms, sample_rate, bitrate, file_size, year,
                        track_number, rating, play_count, color_hex, date_added,
                        energy, beatgrid_locked, loudness_lufs, true_peak_dbtp, gain_db
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        item_id,
                        track.file_path,
                        track.title,
                        track.artist,
                        track.album,
                        track.genre,
                        track.grouping,
                        track.remixer,
                        track.label,
                        track.composer,
                        track.comment,
                        track.bpm,
                        track.musical_key,
                        track.duration_ms,
                        track.sample_rate,
                        track.bitrate,
                        track.file_size,
                        track.year,
                        track.track_number,
                        track.rating if options.include_ratings_plays else 0,
                        track.play_count if options.include_ratings_plays else 0,
                        color_hex,
                        track.date_added or "",
                        track.energy,
                        1 if track.beatgrid.locked else 0,
                        track.loudness_lufs,
                        track.true_peak_dbtp,
                        track.gain_db,
                    ),
                )

                con.execute("DELETE FROM cue_points WHERE item_id = ?", (item_id,))
                for cue in track.cues:
                    if cue.cue_type == CueType.HOT_CUE and not options.include_hot_cues:
                        continue
                    if (cue.cue_type == CueType.LOOP or cue.is_loop) and not options.include_loops:
                        continue
                    if cue.cue_type == CueType.MEMORY_CUE:
                        continue
                    cue_hex = (
                        cue.color.to_hex() if (cue.color and options.include_colors) else ""
                    )
                    con.execute(
                        """
                        INSERT INTO cue_points (item_id, slot, cue_type, position_ms, end_ms, name, color_hex, active_loop)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            item_id,
                            cue.slot,
                            cue.cue_type.value,
                            cue.position_ms,
                            cue.end_ms,
                            cue.name,
                            cue_hex,
                            1 if cue.active_loop else 0,
                        ),
                    )

                con.execute("DELETE FROM beatgrid_anchors WHERE item_id = ?", (item_id,))
                if options.include_beatgrids:
                    markers = track.beatgrid.markers
                    if not markers and track.bpm:
                        markers = [BeatMarker(position_ms=0.0, bpm=float(track.bpm))]
                    for marker in markers:
                        con.execute(
                            """
                            INSERT INTO beatgrid_anchors (item_id, position_ms, bpm, beat_number, meter)
                            VALUES (?, ?, ?, ?, ?)
                            """,
                            (
                                item_id,
                                marker.position_ms,
                                marker.bpm,
                                marker.beat_number,
                                marker.meter,
                            ),
                        )

            if options.include_playlists:
                existing_pl_rows = con.execute(
                    "SELECT playlist_id, name, parent_id, is_folder FROM playlists ORDER BY sort_order, rowid"
                ).fetchall()
                existing_pls: dict[tuple[str, str, int], str] = {}
                existing_pl_order: list[str] = []
                used_pl_ids: set[str] = set()
                for r in existing_pl_rows:
                    pid = str(r["playlist_id"])
                    existing_pls[(str(r["name"]), str(r["parent_id"] or ""), int(r["is_folder"] or 0))] = pid
                    existing_pl_order.append(pid)
                    used_pl_ids.add(pid)

                sort_counter = [0]
                touched_pl_ids: set[str] = set()

                def _upsert_pl(node: PlaylistNode, parent_id: str) -> None:
                    sort_counter[0] += 1
                    is_f = 1 if node.is_folder else 0
                    pl_id = existing_pls.get((node.name, parent_id, is_f))
                    if pl_id is None:
                        cand = node.node_id or ""
                        if not cand or cand in used_pl_ids:
                            cand = str(uuid.uuid4())
                        pl_id = cand
                        used_pl_ids.add(pl_id)
                    touched_pl_ids.add(pl_id)
                    con.execute(
                        """
                        INSERT OR REPLACE INTO playlists (playlist_id, name, parent_id, is_folder, sort_order)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (pl_id, node.name, parent_id, is_f, sort_counter[0]),
                    )
                    if not node.is_folder:
                        con.execute("DELETE FROM playlist_items WHERE playlist_id = ?", (pl_id,))
                        for pos, tid in enumerate(node.track_ids):
                            item_id = canonical_to_item.get(tid)
                            if item_id:
                                con.execute(
                                    "INSERT INTO playlist_items (playlist_id, item_id, position) VALUES (?, ?, ?)",
                                    (pl_id, item_id, pos),
                                )
                    for child in node.children:
                        _upsert_pl(child, pl_id)

                for top in lib.root_playlist.children:
                    _upsert_pl(top, "")

                # Keep untouched existing playlists after incoming playlists in their original relative order
                for old_pid in existing_pl_order:
                    if old_pid not in touched_pl_ids:
                        sort_counter[0] += 1
                        con.execute(
                            "UPDATE playlists SET sort_order = ? WHERE playlist_id = ?",
                            (sort_counter[0], old_pid),
                        )

            con.commit()
        except Exception:
            con.rollback()
            raise
        finally:
            con.close()


class ITunesXMLAdapter(BaseAdapter):
    """Two-way adapter for Apple Music / iTunes Library XML plist."""

    format_id = FormatId.ITUNES_XML
    display_name = "Apple Music / iTunes XML"
    description = "Apple Music / iTunes Library XML plist with hierarchical folders & playlists"
    capabilities = AdapterCapabilities(
        can_read=True,
        can_write=True,
        supports_hot_cues=False,
        supports_memory_cues=False,
        supports_loops=False,
        supports_dynamic_beatgrid=False,
        supports_track_colors=False,
        supports_cue_colors=False,
        supports_nested_playlists=True,
        default_extension=".xml",
        is_directory_target=False,
    )

    def detect_default_paths(self) -> list[str]:
        """Detect iTunes / Apple Music / Mixxx XML library paths on Windows and Linux (read-only)."""
        home = Path.home()
        music_dir = home / "Music"
        candidates: list[Path] = [
            music_dir / "Music" / "Library.xml",
            music_dir / "Music" / "Music Library.xml",
            music_dir / "iTunes" / "iTunes Music Library.xml",
            music_dir / "iTunes" / "iTunes Library.xml",
            music_dir / "Apple Music" / "Apple Music Library.xml",
        ]
        if is_linux_platform():
            candidates.extend(
                [
                    music_dir / "Mixxx" / "iTunes Music Library.xml",
                    home / ".mixxx" / "iTunes Music Library.xml",
                    music_dir / "Library.xml",
                ]
            )
            for wine_user in iter_wine_user_dirs(home):
                candidates.extend(
                    [
                        wine_user / "Music" / "iTunes" / "iTunes Music Library.xml",
                        wine_user / "Music" / "iTunes" / "iTunes Library.xml",
                    ]
                )
        existing: list[Path] = []
        for p in candidates:
            try:
                if p.is_file():
                    existing.append(p)
            except OSError:
                continue
        return dedup_paths(existing)

    def read(self, source_path: str) -> Library:
        """Read an iTunes / Apple Music XML plist strictly read-only."""
        src = Path(source_path)
        if not src.is_file():
            raise FileNotFoundError(f"iTunes XML file not found: {source_path}")

        with open(src, "rb") as fh:
            plist = plistlib.load(fh)

        lib = Library(
            source_format=FormatId.ITUNES_XML,
            source_path=str(source_path),
            metadata={
                "library_persistent_id": str(plist.get("Library Persistent ID", "")),
                "application_version": str(plist.get("Application Version", "")),
            },
        )

        itunes_id_to_canonical: dict[int, str] = {}
        tracks_dict = plist.get("Tracks", {}) or {}
        for key_str, tdict in tracks_dict.items():
            if not isinstance(tdict, dict):
                continue
            raw_tid = int(tdict.get("Track ID", key_str))
            track_id = f"itunes_{raw_tid}"
            itunes_id_to_canonical[raw_tid] = track_id

            location = str(tdict.get("Location", ""))
            file_path = file_uri_to_path(location) if location else ""

            raw_rating = int(tdict.get("Rating", 0) or 0)
            rating = min(5, max(0, round(raw_rating / 20))) if raw_rating > 5 else raw_rating

            date_added_val = tdict.get("Date Added")
            date_added = (
                date_added_val.isoformat()
                if isinstance(date_added_val, datetime)
                else (str(date_added_val) if date_added_val else None)
            )

            bpm_raw = tdict.get("BPM")
            bpm = float(bpm_raw) if bpm_raw is not None and float(bpm_raw) > 0 else None

            total_time = tdict.get("Total Time")
            duration_ms = float(total_time) if total_time is not None else None

            lib.add_track(
                Track(
                    track_id=track_id,
                    file_path=file_path,
                    title=str(tdict.get("Name", "")),
                    artist=str(tdict.get("Artist", "")),
                    album=str(tdict.get("Album", "")),
                    genre=str(tdict.get("Genre", "")),
                    grouping=str(tdict.get("Grouping", "")),
                    composer=str(tdict.get("Composer", "")),
                    comment=str(tdict.get("Comments", "")),
                    bpm=bpm,
                    duration_ms=duration_ms,
                    sample_rate=int(tdict.get("Sample Rate", 44100) or 44100),
                    bitrate=int(tdict["Bit Rate"]) if tdict.get("Bit Rate") is not None else None,
                    file_size=int(tdict["Size"]) if tdict.get("Size") is not None else None,
                    year=int(tdict["Year"]) if tdict.get("Year") is not None else None,
                    track_number=(
                        int(tdict["Track Number"])
                        if tdict.get("Track Number") is not None
                        else None
                    ),
                    rating=rating,
                    play_count=int(tdict.get("Play Count", 0) or 0),
                    date_added=date_added,
                    beatgrid=BeatGrid(
                        markers=[BeatMarker(position_ms=0.0, bpm=bpm)] if bpm else []
                    ),
                    gain_db=(
                        round((float(tdict["Volume Adjustment"]) / 255.0) * 12.0, 3)
                        if tdict.get("Volume Adjustment") is not None
                        else None
                    ),
                    extra={
                        "itunes_track_id": raw_tid,
                        "persistent_id": str(tdict.get("Persistent ID", "")),
                    },
                )
            )

        # Build hierarchical Playlists from Playlist Persistent ID / Parent Persistent ID
        playlists_raw = plist.get("Playlists", []) or []
        nodes_by_ppid: dict[str, PlaylistNode] = {}
        parent_by_ppid: dict[str, str] = {}
        ordered_ppids: list[str] = []

        for idx, pdict in enumerate(playlists_raw):
            if not isinstance(pdict, dict):
                continue
            # Skip Apple system Master / Distinguished playlists
            if pdict.get("Master") or pdict.get("Distinguished Kind") is not None:
                continue
            ppid = str(
                pdict.get("Playlist Persistent ID")
                or f"ITUNES_PL_{pdict.get('Playlist ID', idx + 1)}"
            )
            parent_ppid = str(pdict.get("Parent Persistent ID") or "")
            is_folder = bool(pdict.get("Folder", False))
            track_ids = [
                itunes_id_to_canonical[int(item["Track ID"])]
                for item in (pdict.get("Playlist Items") or [])
                if isinstance(item, dict)
                and item.get("Track ID") is not None
                and int(item["Track ID"]) in itunes_id_to_canonical
            ]
            node = PlaylistNode(
                name=str(pdict.get("Name", f"Playlist {idx + 1}")),
                is_folder=is_folder,
                track_ids=[] if is_folder else track_ids,
                node_id=ppid,
            )
            nodes_by_ppid[ppid] = node
            parent_by_ppid[ppid] = parent_ppid
            ordered_ppids.append(ppid)

        def _creates_cycle(child_ppid: str, parent_ppid: str) -> bool:
            cur = parent_ppid
            seen: set[str] = {child_ppid}
            while cur and cur in nodes_by_ppid:
                if cur in seen:
                    return True
                seen.add(cur)
                cur = parent_by_ppid.get(cur, "")
            return False

        for ppid in ordered_ppids:
            parent_ppid = parent_by_ppid.get(ppid, "")
            if parent_ppid and parent_ppid in nodes_by_ppid and not _creates_cycle(ppid, parent_ppid):
                nodes_by_ppid[parent_ppid].children.append(nodes_by_ppid[ppid])
            else:
                lib.root_playlist.children.append(nodes_by_ppid[ppid])

        return lib

    def write(
        self,
        library: Library,
        target_path: str,
        options: ConversionOptions,
    ) -> TargetResult:
        """Write canonical Library to an iTunes / Apple Music XML plist."""
        prepared = prepare_library_for_conversion(library, options)
        out_path = Path(target_path)
        result = TargetResult(
            target_format=FormatId.ITUNES_XML,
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

        if options.include_playlists:
            prepared.root_playlist = _normalize_playlist_node(prepared.root_playlist, is_root=True)
            result.playlists_written = sum(1 for _ in prepared.root_playlist.iter_playlists())

        if options.dry_run:
            return result

        # Merge existing tracks/playlists when incremental_merge=True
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
            matched_tid = existing_by_path.get(ckey) if ckey else None
            t_copy = copy.deepcopy(t)
            if matched_tid is not None:
                t_copy.track_id = matched_tid
                merged_tracks[matched_tid] = t_copy
                incoming_id_remap[t.track_id] = matched_tid
            else:
                new_tid = t_copy.track_id
                if not new_tid or new_tid in merged_tracks:
                    while f"itunes_{next_track_num}" in merged_tracks:
                        next_track_num += 1
                    new_tid = f"itunes_{next_track_num}"
                    t_copy.track_id = new_tid
                merged_tracks[new_tid] = t_copy
                if ckey:
                    existing_by_path[ckey] = new_tid
                incoming_id_remap[t.track_id] = new_tid

        if options.include_playlists:
            _merge_playlist_trees(
                merged_root.children, prepared.root_playlist.children, incoming_id_remap
            )

        # Build plist Tracks dict with sequential integer IDs
        plist_tracks: dict[str, dict[str, Any]] = {}
        canonical_to_int_id: dict[str, int] = {}
        path_to_int_id: dict[str, int] = {}
        next_tid = 1
        for track in merged_tracks.values():
            tid_int = next_tid
            next_tid += 1
            canonical_to_int_id[track.track_id] = tid_int
            path_to_int_id[track.canonical_path_key()] = tid_int

            persistent_id = str(
                track.extra.get("persistent_id")
                or _stable_persistent_id(track.file_path or track.track_id)
            )
            entry: dict[str, Any] = {
                "Track ID": tid_int,
                "Name": track.title or Path(track.file_path).stem or f"Track {tid_int}",
                "Artist": track.artist,
                "Album": track.album,
                "Genre": track.genre,
                "Kind": "MPEG audio file",
                "Track Type": "File",
                "Persistent ID": persistent_id,
                "Location": path_to_file_uri(track.file_path) if track.file_path else "",
            }
            if track.grouping:
                entry["Grouping"] = track.grouping
            if track.composer:
                entry["Composer"] = track.composer
            if track.comment:
                entry["Comments"] = track.comment
            if track.bpm:
                entry["BPM"] = int(round(track.bpm))
            if track.duration_ms is not None:
                entry["Total Time"] = int(round(track.duration_ms))
            if track.sample_rate:
                entry["Sample Rate"] = int(track.sample_rate)
            if track.bitrate is not None:
                entry["Bit Rate"] = int(track.bitrate)
            if track.file_size is not None:
                entry["Size"] = int(track.file_size)
            if track.year is not None:
                entry["Year"] = int(track.year)
            if track.track_number is not None:
                entry["Track Number"] = int(track.track_number)
            if options.include_ratings_plays:
                if track.rating:
                    entry["Rating"] = min(100, max(0, int(track.rating) * 20))
                if track.play_count:
                    entry["Play Count"] = int(track.play_count)
            if track.date_added:
                try:
                    entry["Date Added"] = datetime.fromisoformat(track.date_added)
                except ValueError:
                    pass
            if track.gain_db is not None:
                vol_adj = max(-255, min(255, int(round((track.gain_db / 12.0) * 255.0))))
                entry["Volume Adjustment"] = vol_adj
            plist_tracks[str(tid_int)] = entry

        # Build Playlists array with Master Library + hierarchical nodes
        plist_playlists: list[dict[str, Any]] = [
            {
                "Name": "Library",
                "Master": True,
                "Playlist ID": 1,
                "Playlist Persistent ID": _stable_persistent_id("MASTER_LIBRARY"),
                "All Items": True,
                "Visible": False,
                "Playlist Items": [{"Track ID": tid} for tid in sorted(canonical_to_int_id.values())],
            }
        ]
        next_pl_id = [2]
        used_ppids: set[str] = {_stable_persistent_id("MASTER_LIBRARY")}

        def _append_playlist_node(node: PlaylistNode, parent_ppid: Optional[str]) -> None:
            pl_id = next_pl_id[0]
            next_pl_id[0] += 1
            ppid = (
                node.node_id
                if (node.node_id and len(node.node_id) == 16 and node.node_id not in used_ppids)
                else _stable_persistent_id(f"{parent_ppid or ''}/{node.name}/{pl_id}")
            )
            while ppid in used_ppids:
                pl_id = next_pl_id[0]
                next_pl_id[0] += 1
                ppid = _stable_persistent_id(f"{parent_ppid or ''}/{node.name}/{pl_id}")
            used_ppids.add(ppid)
            pdict: dict[str, Any] = {
                "Name": node.name,
                "Playlist ID": pl_id,
                "Playlist Persistent ID": ppid,
                "All Items": True,
            }
            if parent_ppid:
                pdict["Parent Persistent ID"] = parent_ppid
            if node.is_folder:
                pdict["Folder"] = True
            else:
                items: list[dict[str, int]] = []
                for ref_tid in node.track_ids:
                    int_tid = canonical_to_int_id.get(ref_tid)
                    if int_tid is None and existing_lib and ref_tid in existing_lib.tracks:
                        int_tid = path_to_int_id.get(existing_lib.tracks[ref_tid].canonical_path_key())
                    if int_tid is not None:
                        items.append({"Track ID": int_tid})
                pdict["Playlist Items"] = items
            plist_playlists.append(pdict)
            for child in node.children:
                _append_playlist_node(child, ppid)

        if options.include_playlists:
            for top in merged_root.children:
                _append_playlist_node(top, None)

        lib_ppid = str(
            prepared.metadata.get("library_persistent_id")
            or _stable_persistent_id(str(out_path))
        )
        plist_root = {
            "Major Version": 1,
            "Minor Version": 1,
            "Date": datetime.now(timezone.utc).replace(tzinfo=None),
            "Application Version": "12.12.9",
            "Features": 5,
            "Show Content Ratings": True,
            "Library Persistent ID": lib_ppid,
            "Tracks": plist_tracks,
            "Playlists": plist_playlists,
        }

        out_path.parent.mkdir(parents=True, exist_ok=True)
        with open(out_path, "wb") as fh:
            plistlib.dump(plist_root, fh, fmt=plistlib.FMT_XML, sort_keys=False)
        return result
