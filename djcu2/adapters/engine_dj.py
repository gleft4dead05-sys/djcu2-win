"""Engine DJ (Denon Prime) Database2/m.db adapter with Qt-zlib performance data codecs."""

from __future__ import annotations

import base64
import os
from pathlib import Path
import posixpath
import sqlite3
import struct
import time
from typing import Any, Optional
import uuid
import zlib

from djcu2.adapters.base import (
    AdapterCapabilities,
    BaseAdapter,
    dedup_paths,
    file_uri_to_path,
    is_linux_platform,
    is_posix_abs_path,
    is_unc_path,
    is_windows_drive_path,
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
    engine_ordinal_to_key,
    is_engine_stem_track,
    key_to_engine_ordinal,
    prepare_library_for_conversion,
)

# Strictly compatible Engine DJ Database2/m.db DDL (plus MetaData/MetaDataInteger compatibility tables)
_ENGINE_DDL = """
PRAGMA foreign_keys = OFF;

CREATE TABLE IF NOT EXISTS Information (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    uuid TEXT,
    schemaVersionMajor INTEGER,
    schemaVersionMinor INTEGER,
    schemaVersionPatch INTEGER,
    currentPlayedIndiciator INTEGER,
    lastRekordBoxLibraryImportReadCounter INTEGER
);

CREATE TABLE IF NOT EXISTS AlbumArt (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    hash TEXT,
    albumArt BLOB
);
CREATE INDEX IF NOT EXISTS index_AlbumArt_hash ON AlbumArt (hash);

CREATE TABLE IF NOT EXISTS Track (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    playOrder INTEGER,
    length INTEGER,
    bpm INTEGER,
    year INTEGER,
    path TEXT,
    filename TEXT,
    bitrate INTEGER,
    bpmAnalyzed REAL,
    albumArtId INTEGER,
    fileBytes INTEGER,
    title TEXT,
    artist TEXT,
    album TEXT,
    genre TEXT,
    comment TEXT,
    label TEXT,
    composer TEXT,
    remixer TEXT,
    key INTEGER,
    rating INTEGER,
    albumArt TEXT,
    timeLastPlayed DATETIME,
    isPlayed BOOLEAN,
    fileType TEXT,
    isAnalyzed BOOLEAN,
    dateCreated DATETIME,
    dateAdded DATETIME,
    isAvailable BOOLEAN,
    isMetadataOfPackedTrackChanged BOOLEAN,
    isPerfomanceDataOfPackedTrackChanged BOOLEAN,
    playedIndicator INTEGER,
    isMetadataImported BOOLEAN,
    pdbImportKey INTEGER,
    streamingSource TEXT,
    uri TEXT,
    isBeatGridLocked BOOLEAN,
    originDatabaseUuid TEXT,
    originTrackId INTEGER,
    originId INTEGER,
    streamingFlags INTEGER,
    explicitLyrics BOOLEAN,
    lastEditTime DATETIME,
    albumArtSourceHash CHAR(40),
    CONSTRAINT C_originDatabaseUuid_originTrackId UNIQUE (originDatabaseUuid, originTrackId),
    CONSTRAINT C_path UNIQUE (path),
    FOREIGN KEY (albumArtId) REFERENCES AlbumArt (id) ON DELETE RESTRICT
);

CREATE INDEX IF NOT EXISTS index_Track_album ON Track(album);
CREATE INDEX IF NOT EXISTS index_Track_albumArtId ON Track (albumArtId);
CREATE INDEX IF NOT EXISTS index_Track_artist ON Track(artist);
CREATE INDEX IF NOT EXISTS index_Track_bpmAnalyzed ON Track(CAST(bpmAnalyzed + 0.5 AS int));
CREATE INDEX IF NOT EXISTS index_Track_dateAdded ON Track(dateAdded);
CREATE INDEX IF NOT EXISTS index_Track_filename ON Track (filename);
CREATE INDEX IF NOT EXISTS index_Track_genre ON Track(genre);
CREATE INDEX IF NOT EXISTS index_Track_key ON Track(key);
CREATE INDEX IF NOT EXISTS index_Track_length ON Track(length);
CREATE INDEX IF NOT EXISTS index_Track_rating ON Track(rating);
CREATE INDEX IF NOT EXISTS index_Track_title ON Track(title);
CREATE INDEX IF NOT EXISTS index_Track_uri ON Track (uri);
CREATE INDEX IF NOT EXISTS index_Track_year ON Track(year);

CREATE TABLE IF NOT EXISTS PerformanceData (
    trackId INTEGER PRIMARY KEY,
    trackData BLOB,
    overviewWaveFormData BLOB,
    beatData BLOB,
    quickCues BLOB,
    loops BLOB,
    thirdPartySourceId INTEGER,
    activeOnLoadLoops INTEGER,
    FOREIGN KEY(trackId) REFERENCES Track(id) ON DELETE CASCADE ON UPDATE CASCADE
);

CREATE TABLE IF NOT EXISTS Playlist (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT,
    parentListId INTEGER,
    isPersisted BOOLEAN,
    nextListId INTEGER,
    lastEditTime DATETIME,
    isExplicitlyExported BOOLEAN,
    CONSTRAINT C_NAME_UNIQUE_FOR_PARENT UNIQUE (title, parentListId),
    CONSTRAINT C_NEXT_LIST_ID_UNIQUE_FOR_PARENT UNIQUE (parentListId, nextListId)
);

CREATE TABLE IF NOT EXISTS PlaylistEntity (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    listId INTEGER,
    trackId INTEGER,
    databaseUuid TEXT,
    nextEntityId INTEGER,
    membershipReference INTEGER,
    CONSTRAINT C_NAME_UNIQUE_FOR_LIST UNIQUE (listId, databaseUuid, trackId),
    FOREIGN KEY (listId) REFERENCES Playlist (id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS index_PlaylistEntity_nextEntityId_listId ON PlaylistEntity(nextEntityId, listId);

CREATE TABLE IF NOT EXISTS MetaData (
    id INTEGER,
    type INTEGER,
    text TEXT,
    PRIMARY KEY (id, type)
);

CREATE TABLE IF NOT EXISTS MetaDataInteger (
    id INTEGER,
    type INTEGER,
    value INTEGER,
    PRIMARY KEY (id, type)
);

CREATE TRIGGER IF NOT EXISTS trigger_after_insert_Track_fix_origin
AFTER INSERT ON Track
    WHEN IFNULL(NEW.originTrackId, 0) = 0
    OR IFNULL(NEW.originDatabaseUuid, '') = ''
BEGIN
    UPDATE Track SET
        originTrackId = NEW.id,
        originId = NEW.id,
        originDatabaseUuid = (SELECT uuid FROM Information LIMIT 1)
    WHERE id = NEW.id;
END;

CREATE TRIGGER IF NOT EXISTS trigger_after_insert_Track_insert_performance_data
AFTER INSERT ON Track
BEGIN
    INSERT OR IGNORE INTO PerformanceData(trackId) VALUES(NEW.id);
END;

CREATE TRIGGER IF NOT EXISTS trigger_before_insert_List
BEFORE INSERT ON Playlist
FOR EACH ROW BEGIN
    UPDATE Playlist SET
        nextListId = -(1 + nextListId)
    WHERE nextListId = NEW.nextListId
    AND parentListId = NEW.parentListId;
END;

CREATE TRIGGER IF NOT EXISTS trigger_after_insert_List
AFTER INSERT ON Playlist
FOR EACH ROW BEGIN
    UPDATE Playlist SET
        nextListId = NEW.id
    WHERE nextListId = -(1 + NEW.nextListId)
    AND parentListId = NEW.parentListId;
END;
"""


def qt_compress(data: bytes) -> bytes:
    """Compress payload with Qt qCompress format (4-byte BE uncompressed length + zlib)."""
    return struct.pack(">I", len(data)) + zlib.compress(data)


def qt_decompress(blob: bytes) -> bytes:
    """Decompress a Qt qCompress blob, verifying the 4-byte BE uncompressed length prefix."""
    if not blob or len(blob) < 4:
        raise ValueError("Invalid Qt-zlib blob: shorter than 4-byte header")
    expected_len = struct.unpack(">I", blob[:4])[0]
    raw = zlib.decompress(blob[4:])
    if len(raw) != expected_len:
        raise ValueError(
            f"Qt-zlib length mismatch: header={expected_len}, actual={len(raw)}"
        )
    return raw


def encode_track_data(
    sample_rate: float,
    track_length_samples: int,
    key_ordinal: Optional[int],
) -> bytes:
    """Encode Engine DJ PerformanceData.trackData Qt-zlib blob."""
    key_val = int(key_ordinal) if key_ordinal is not None else 0xFFFFFFFF
    payload = struct.pack(">dQI", float(sample_rate), max(0, int(track_length_samples)), key_val)
    # Real Engine DJ pads trackData to 68 bytes
    payload += b"\x00" * 48
    return qt_compress(payload)


def decode_track_data(blob: bytes) -> tuple[float, int, Optional[int]]:
    """Decode Engine DJ PerformanceData.trackData into (sample_rate, total_samples, key_ordinal)."""
    raw = qt_decompress(blob)
    if len(raw) < 20:
        raise ValueError(f"trackData too short: {len(raw)} bytes")
    sr, samples, key_val = struct.unpack(">dQI", raw[:20])
    key_ord = None if key_val == 0xFFFFFFFF else int(key_val)
    return (float(sr), int(samples), key_ord)


def encode_quick_cues(cues: list[CuePoint], sample_rate: float) -> bytes:
    """Encode up to 8 hot cues into Engine DJ PerformanceData.quickCues Qt-zlib blob."""
    slots: dict[int, CuePoint] = {}
    unassigned: list[CuePoint] = []
    for cue in cues:
        if cue.cue_type != CueType.HOT_CUE:
            continue
        if cue.slot is not None and 0 <= cue.slot < 8 and cue.slot not in slots:
            slots[cue.slot] = cue
        else:
            unassigned.append(cue)
    for cue in unassigned:
        for idx in range(8):
            if idx not in slots:
                slots[idx] = cue
                break

    sr = float(sample_rate or 44100.0)
    parts = [struct.pack(">Q", 8)]
    for idx in range(8):
        cue = slots.get(idx)
        if cue is not None:
            label_bytes = (cue.name or "").encode("utf-8")[:255]
            pos_samples = float(cue.position_ms) * sr / 1000.0
            c = cue.color or RGBColor(255, 100, 0)
            argb = (0xFF << 24) | (c.r << 16) | (c.g << 8) | c.b
            parts.append(
                struct.pack(">B", len(label_bytes))
                + label_bytes
                + struct.pack(">dI", pos_samples, argb)
            )
        else:
            parts.append(struct.pack(">BdI", 0, -1.0, 0))
    # 17 trailing bytes (default main cue / active cue footer in Engine DJ)
    parts.append(b"\x00" * 17)
    return qt_compress(b"".join(parts))


def decode_quick_cues(blob: bytes, sample_rate: float) -> list[CuePoint]:
    """Decode Engine DJ PerformanceData.quickCues Qt-zlib blob into hot CuePoints."""
    raw = qt_decompress(blob)
    if len(raw) < 8:
        return []
    num_cues = struct.unpack(">Q", raw[:8])[0]
    offset = 8
    sr = float(sample_rate or 44100.0)
    result: list[CuePoint] = []
    for slot in range(min(num_cues, 16)):
        if offset >= len(raw):
            break
        label_len = raw[offset]
        offset += 1
        label = raw[offset : offset + label_len].decode("utf-8", errors="replace")
        offset += label_len
        if offset + 12 > len(raw):
            break
        pos_samples, argb = struct.unpack(">dI", raw[offset : offset + 12])
        offset += 12
        if pos_samples >= 0.0:
            pos_ms = pos_samples * 1000.0 / sr
            color = (
                RGBColor((argb >> 16) & 0xFF, (argb >> 8) & 0xFF, argb & 0xFF)
                if argb != 0
                else None
            )
            result.append(
                CuePoint(
                    position_ms=pos_ms,
                    cue_type=CueType.HOT_CUE,
                    slot=slot,
                    name=label,
                    color=color,
                )
            )
    return result


def encode_loops(cues: list[CuePoint], sample_rate: float) -> tuple[bytes, int]:
    """Encode up to 8 loops into uncompressed Engine DJ loops blob and activeOnLoadLoops bitmask."""
    slots: dict[int, CuePoint] = {}
    unassigned: list[CuePoint] = []
    for cue in cues:
        if not (cue.cue_type == CueType.LOOP or (cue.is_loop and cue.cue_type != CueType.HOT_CUE)):
            continue
        if cue.slot is not None and 0 <= cue.slot < 8 and cue.slot not in slots:
            slots[cue.slot] = cue
        else:
            unassigned.append(cue)
    for cue in unassigned:
        for idx in range(8):
            if idx not in slots:
                slots[idx] = cue
                break

    sr = float(sample_rate or 44100.0)
    active_mask = 0
    parts = [struct.pack("<Q", 8)]
    for idx in range(8):
        cue = slots.get(idx)
        if cue is not None:
            label_bytes = (cue.name or "").encode("utf-8")[:255]
            start_samples = float(cue.position_ms) * sr / 1000.0
            end_ms = cue.end_ms if cue.end_ms is not None else cue.position_ms
            end_samples = float(end_ms) * sr / 1000.0
            c = cue.color or RGBColor(0, 200, 120)
            color_bytes = struct.pack(">BBBB", 0xFF, c.r, c.g, c.b)
            parts.append(
                struct.pack("<B", len(label_bytes))
                + label_bytes
                + struct.pack("<ddBB", start_samples, end_samples, 1, 1)
                + color_bytes
            )
            if cue.active_loop:
                active_mask |= 1 << idx
        else:
            parts.append(struct.pack("<BddBB4s", 0, -1.0, -1.0, 0, 0, b"\x00\x00\x00\x00"))
    return (b"".join(parts), active_mask)


def decode_loops(
    blob: bytes, sample_rate: float, active_mask: int = 0
) -> list[CuePoint]:
    """Decode uncompressed Engine DJ PerformanceData.loops blob into CuePoints."""
    if not blob or len(blob) < 8:
        return []
    num_loops = struct.unpack("<Q", blob[:8])[0]
    offset = 8
    sr = float(sample_rate or 44100.0)
    result: list[CuePoint] = []
    for slot in range(min(num_loops, 16)):
        if offset >= len(blob):
            break
        label_len = blob[offset]
        offset += 1
        label = blob[offset : offset + label_len].decode("utf-8", errors="replace")
        offset += label_len
        if offset + 22 > len(blob):
            break
        start_samples, end_samples, is_start_set, is_end_set = struct.unpack(
            "<ddBB", blob[offset : offset + 18]
        )
        color_bytes = blob[offset + 18 : offset + 22]
        offset += 22
        if is_start_set and start_samples >= 0.0:
            pos_ms = start_samples * 1000.0 / sr
            end_ms = (
                (end_samples * 1000.0 / sr)
                if (is_end_set and end_samples > start_samples)
                else None
            )
            color: Optional[RGBColor] = None
            if color_bytes != b"\x00\x00\x00\x00":
                if color_bytes[0] == 0xFF:
                    color = RGBColor(color_bytes[1], color_bytes[2], color_bytes[3])
                else:
                    color = RGBColor(color_bytes[2], color_bytes[1], color_bytes[0])
            result.append(
                CuePoint(
                    position_ms=pos_ms,
                    cue_type=CueType.LOOP,
                    slot=slot,
                    end_ms=end_ms,
                    name=label,
                    color=color,
                    active_loop=bool(active_mask & (1 << slot)),
                )
            )
    return result


def encode_beat_data(
    beatgrid: BeatGrid,
    bpm: Optional[float],
    duration_ms: Optional[float],
    sample_rate: float,
) -> Optional[bytes]:
    """Encode static or dynamic BeatGrid into Engine DJ PerformanceData.beatData Qt-zlib blob."""
    sr = float(sample_rate or 44100.0)
    markers = sorted(beatgrid.markers, key=lambda m: m.position_ms)
    if not markers and bpm and bpm > 0:
        markers = [BeatMarker(position_ms=0.0, bpm=float(bpm))]
    if not markers:
        return None

    total_ms = float(duration_ms) if duration_ms and duration_ms > 0 else max(
        180000.0, markers[-1].position_ms + 30000.0
    )
    total_samples = total_ms * sr / 1000.0

    # Build Engine DJ beat markers: each interval i..i+1 has integer num_beats
    engine_markers: list[tuple[float, int, int]] = []
    cum_beats = 0
    for idx, marker in enumerate(markers):
        pos_samples = float(marker.position_ms) * sr / 1000.0
        seg_bpm = float(marker.bpm) if marker.bpm and marker.bpm > 0 else float(bpm or 120.0)
        if idx < len(markers) - 1:
            next_pos_ms = float(markers[idx + 1].position_ms)
            dt_sec = max(0.001, (next_pos_ms - float(marker.position_ms)) / 1000.0)
            n_beats = max(1, round(dt_sec * seg_bpm / 60.0))
        else:
            remaining_sec = max(1.0, (total_ms - float(marker.position_ms)) / 1000.0)
            n_beats = max(4, round(remaining_sec * seg_bpm / 60.0))
        engine_markers.append((pos_samples, cum_beats, n_beats))
        cum_beats += n_beats

    last_pos_samples = engine_markers[-1][0]
    last_n_beats = engine_markers[-1][2]
    last_bpm = float(markers[-1].bpm) if markers[-1].bpm > 0 else float(bpm or 120.0)
    end_samples = last_pos_samples + last_n_beats * (60.0 * sr / last_bpm)
    engine_markers.append((end_samples, cum_beats, 0))

    marker_bytes = b"".join(
        struct.pack("<dqII", pos_s, beat_idx, num_b, 0)
        for pos_s, beat_idx, num_b in engine_markers
    )
    count_be = struct.pack(">Q", len(engine_markers))
    header = struct.pack(">ddBQ", sr, max(total_samples, end_samples), 1, len(engine_markers))
    payload = header + marker_bytes + count_be + marker_bytes + (b"\x00" * 9)
    return qt_compress(payload)


def decode_beat_data(blob: bytes, fallback_sr: float = 44100.0) -> BeatGrid:
    """Decode Engine DJ PerformanceData.beatData Qt-zlib blob into BeatGrid."""
    raw = qt_decompress(blob)
    if len(raw) < 25:
        return BeatGrid()
    sr, _total_samples, is_set, num_default = struct.unpack(">ddBQ", raw[:25])
    sr = sr if sr > 0 else fallback_sr
    offset = 25

    def _read_markers(count: int, pos: int) -> tuple[list[tuple[float, int, int]], int]:
        items: list[tuple[float, int, int]] = []
        for _ in range(count):
            if pos + 24 > len(raw):
                break
            sample_pos, beat_idx, num_beats, _uk = struct.unpack("<dqII", raw[pos : pos + 24])
            items.append((sample_pos, beat_idx, num_beats))
            pos += 24
        return items, pos

    default_markers, offset = _read_markers(num_default, offset)
    adjusted_markers: list[tuple[float, int, int]] = []
    if offset + 8 <= len(raw):
        num_adj = struct.unpack(">Q", raw[offset : offset + 8])[0]
        offset += 8
        adjusted_markers, offset = _read_markers(num_adj, offset)

    chosen = adjusted_markers if adjusted_markers else default_markers
    if not is_set or len(chosen) < 2:
        return BeatGrid()

    beat_markers: list[BeatMarker] = []
    for i in range(len(chosen) - 1):
        pos_s, beat_idx, num_beats = chosen[i]
        next_pos_s, next_beat_idx, _ = chosen[i + 1]
        beats = num_beats if num_beats > 0 else (next_beat_idx - beat_idx)
        delta_samples = next_pos_s - pos_s
        if beats <= 0 or delta_samples <= 0:
            continue
        seg_bpm = round(60.0 * sr * beats / delta_samples, 4)
        # Shift negative pre-downbeat anchor onto beat 0 when beat_idx < 0 and only 1 segment
        if len(chosen) == 2 and beat_idx < 0:
            spb = delta_samples / beats
            pos_s = pos_s + (-beat_idx) * spb
            beat_num = 1
        else:
            beat_num = (beat_idx % 4) + 1 if beat_idx >= 0 else 1
        pos_ms = max(0.0, pos_s * 1000.0 / sr)
        beat_markers.append(BeatMarker(position_ms=pos_ms, bpm=seg_bpm, beat_number=beat_num))

    return BeatGrid(markers=beat_markers)


_ENGINE_OVERVIEW_ENTRIES = 1024


def decode_overview_waveform(blob: bytes) -> tuple[bytes, float]:
    """Decode Engine DJ overviewWaveFormData (Qt-zlib or raw) into (rgb_bytes, samples_per_entry)."""
    if not blob or len(blob) < 10:
        raise ValueError("Invalid overviewWaveFormData blob: too short")

    raw: bytes
    try:
        raw = qt_decompress(blob)
    except Exception:
        if len(blob) >= 27:
            raw_count = struct.unpack_from(">Q", blob, 0)[0]
            if 1 <= raw_count <= 65536 and len(blob) >= 24 + raw_count * 3:
                raw = blob
            else:
                raise
        else:
            raise

    if len(raw) < 27:
        raise ValueError(f"Decoded overviewWaveFormData too short: {len(raw)} bytes")

    entry_count, _entry_count2, samples_per_entry = struct.unpack_from(">QQd", raw, 0)
    if entry_count < 1 or entry_count > 65536:
        raise ValueError(f"Invalid overviewWaveFormData entryCount: {entry_count}")
    needed = 24 + int(entry_count) * 3
    if len(raw) < needed:
        raise ValueError(
            f"Truncated overviewWaveFormData: need {needed} bytes, got {len(raw)}"
        )
    return (bytes(raw[24:needed]), float(samples_per_entry))


def encode_overview_waveform(
    rgb_bytes: bytes,
    sample_rate: float,
    total_samples: int,
) -> Optional[bytes]:
    """Encode interleaved [low, mid, high] RGB waveform bytes into Qt-zlib 3099B Engine DJ blob."""
    if not rgb_bytes or len(rgb_bytes) < 3:
        return None

    src_cols = len(rgb_bytes) // 3
    target_cols = _ENGINE_OVERVIEW_ENTRIES
    buf = bytearray(24 + target_cols * 3 + 3)

    sr = float(sample_rate or 44100.0)
    samples_per_entry = (
        float(total_samples) / float(target_cols)
        if total_samples and total_samples > 0
        else (sr * 180.0 / float(target_cols))
    )
    struct.pack_into(">QQd", buf, 0, target_cols, target_cols, samples_per_entry)

    max0 = 0
    max1 = 0
    max2 = 0
    if src_cols == target_cols:
        for i in range(target_cols):
            src_ofs = i * 3
            dst_ofs = 24 + src_ofs
            b0 = rgb_bytes[src_ofs]
            b1 = rgb_bytes[src_ofs + 1]
            b2 = rgb_bytes[src_ofs + 2]
            buf[dst_ofs] = b0
            buf[dst_ofs + 1] = b1
            buf[dst_ofs + 2] = b2
            if b0 > max0:
                max0 = b0
            if b1 > max1:
                max1 = b1
            if b2 > max2:
                max2 = b2
    elif src_cols > target_cols:
        for i in range(target_cols):
            start = (i * src_cols) // target_cols
            end = ((i + 1) * src_cols) // target_cols
            if end <= start:
                end = start + 1
            if end > src_cols:
                end = src_cols
            b0 = 0
            b1 = 0
            b2 = 0
            for k in range(start, end):
                so = k * 3
                v0 = rgb_bytes[so]
                v1 = rgb_bytes[so + 1]
                v2 = rgb_bytes[so + 2]
                if v0 > b0:
                    b0 = v0
                if v1 > b1:
                    b1 = v1
                if v2 > b2:
                    b2 = v2
            dst_ofs = 24 + i * 3
            buf[dst_ofs] = b0
            buf[dst_ofs + 1] = b1
            buf[dst_ofs + 2] = b2
            if b0 > max0:
                max0 = b0
            if b1 > max1:
                max1 = b1
            if b2 > max2:
                max2 = b2
    else:
        for i in range(target_cols):
            src_idx = min(src_cols - 1, (i * src_cols) // target_cols)
            so = src_idx * 3
            b0 = rgb_bytes[so]
            b1 = rgb_bytes[so + 1]
            b2 = rgb_bytes[so + 2]
            dst_ofs = 24 + i * 3
            buf[dst_ofs] = b0
            buf[dst_ofs + 1] = b1
            buf[dst_ofs + 2] = b2
            if b0 > max0:
                max0 = b0
            if b1 > max1:
                max1 = b1
            if b2 > max2:
                max2 = b2

    tail_ofs = 24 + target_cols * 3
    buf[tail_ofs] = max0
    buf[tail_ofs + 1] = max1
    buf[tail_ofs + 2] = max2
    return qt_compress(bytes(buf))


def _extract_track_waveform_bytes(track: Track) -> Optional[bytes]:
    """Return raw interleaved [low, mid, high] bytes from track.extra if present."""
    if not track.extra:
        return None
    b64_val = track.extra.get("waveform_overview_rgb_b64")
    if isinstance(b64_val, str) and b64_val:
        try:
            decoded = base64.b64decode(b64_val, validate=False)
            usable = (len(decoded) // 3) * 3
            return decoded[:usable] if usable >= 3 else None
        except Exception:
            return None
    raw_val = track.extra.get("waveform_overview_rgb")
    if isinstance(raw_val, (bytes, bytearray)):
        usable = (len(raw_val) // 3) * 3
        return bytes(raw_val[:usable]) if usable >= 3 else None
    return None


def _resolve_engine_paths(path_str: str) -> tuple[Path, Path]:
    """Return (m_db_path, engine_library_root) for either a directory or .db path."""
    p = Path(path_str)
    if p.suffix.lower() == ".db":
        db_path = p
        lib_root = p.parent.parent if p.parent.name.lower() == "database2" else p.parent
        return (db_path, lib_root)
    if p.name.lower() == "database2":
        return (p / "m.db", p.parent)
    return (p / "Database2" / "m.db", p)


def _to_engine_relpath(file_path: str, lib_root: Path) -> str:
    """Convert a track file_path to an Engine DJ relative path under lib_root when possible."""
    if not file_path:
        return ""
    local = file_uri_to_path(file_path) if file_path.lower().startswith("file://") else file_path
    root_str = str(lib_root)
    local_is_posix = is_posix_abs_path(local)
    root_is_posix = is_posix_abs_path(root_str)

    if local_is_posix and root_is_posix:
        return posixpath.relpath(posixpath.normpath(local), start=posixpath.normpath(root_str))
    if local_is_posix and not root_is_posix:
        return posixpath.normpath(local)
    if root_is_posix and not local_is_posix:
        return local.replace("\\", "/")

    # Avoid POSIX os.path.relpath treating a Windows drive/UNC path as relative to cwd
    if os.name != "nt" and (is_unc_path(local) or is_windows_drive_path(local)):
        return local.replace("\\", "/")

    try:
        rel = os.path.relpath(os.path.normpath(local), start=os.path.normpath(root_str))
        return rel.replace("\\", "/")
    except ValueError:
        return local.replace("\\", "/")


def _from_engine_relpath(stored_path: str, lib_root: Path) -> str:
    """Resolve an Engine DJ relative path against lib_root or Database2/ (Windows or POSIX)."""
    if not stored_path:
        return ""
    if stored_path.lower().startswith("file://"):
        return file_uri_to_path(stored_path)
    if is_posix_abs_path(stored_path):
        return posixpath.normpath(stored_path)
    if is_unc_path(stored_path) or is_windows_drive_path(stored_path):
        if stored_path.startswith("//"):
            return "\\\\" + stored_path.lstrip("/").replace("/", "\\")
        if is_windows_drive_path(stored_path):
            return stored_path.replace("/", "\\")
        return os.path.normpath(stored_path)

    root_str = str(lib_root)
    if is_posix_abs_path(root_str):
        rel_posix = stored_path.replace("\\", "/")
        candidate_lib = posixpath.normpath(posixpath.join(root_str, rel_posix))
        try:
            if os.path.exists(candidate_lib):
                return candidate_lib
        except OSError:
            pass
        candidate_db = posixpath.normpath(posixpath.join(root_str, "Database2", rel_posix))
        try:
            if os.path.exists(candidate_db):
                return candidate_db
        except OSError:
            pass
        slash_norm = rel_posix
        while slash_norm.startswith("./"):
            slash_norm = slash_norm[2:]
        if slash_norm.lower().startswith("../../contents/"):
            return candidate_db
        return candidate_lib

    norm = stored_path.replace("/", os.sep)
    candidate_lib = os.path.normpath(os.path.join(root_str, norm))
    if os.path.exists(candidate_lib):
        return candidate_lib
    candidate_db = os.path.normpath(os.path.join(root_str, "Database2", norm))
    if os.path.exists(candidate_db):
        return candidate_db
    slash_norm = stored_path.replace("\\", "/")
    while slash_norm.startswith("./"):
        slash_norm = slash_norm[2:]
    if slash_norm.lower().startswith("../../contents/"):
        return candidate_db
    return candidate_lib


def _order_linked_rows(
    rows: list[sqlite3.Row],
    next_col: str,
    label: str = "",
    warnings: Optional[list[str]] = None,
) -> list[sqlite3.Row]:
    """Order Engine DJ linked-list rows (Playlist or PlaylistEntity) by next-pointer chain."""
    if not rows:
        return []
    by_id = {int(r["id"]): r for r in rows}
    has_next_col = next_col in rows[0].keys()
    pointed = {
        int(r[next_col])
        for r in rows
        if has_next_col and r[next_col] is not None and int(r[next_col]) > 0
    }
    heads = [r for r in rows if int(r["id"]) not in pointed]
    if not heads:
        heads = [rows[0]]
        if warnings is not None and label:
            warnings.append(f"{label} cycle detected.")

    ordered: list[sqlite3.Row] = []
    seen: set[int] = set()
    for head in heads:
        curr: Optional[sqlite3.Row] = head
        while curr is not None and int(curr["id"]) not in seen:
            cid = int(curr["id"])
            seen.add(cid)
            ordered.append(curr)
            nxt = int(curr[next_col] or 0) if has_next_col else 0
            curr = by_id.get(nxt) if nxt > 0 else None

    for r in rows:
        rid = int(r["id"])
        if rid not in seen:
            seen.add(rid)
            ordered.append(r)
            if warnings is not None and label:
                warnings.append(f"Orphaned link fixed in {label} (id={rid}).")
    return ordered


def _count_engine_stems_files(lib_root: Path) -> int:
    """Count pre-rendered stem files inside Engine Library/Stems/ (read-only)."""
    stems_dir = lib_root / "Stems"
    if not stems_dir.is_dir():
        return 0
    count = 0
    try:
        for entry in stems_dir.rglob("*"):
            if entry.is_file():
                low = entry.name.lower()
                if low.endswith((".stems", ".stem.m4a", ".stem.mp4")):
                    count += 1
    except OSError:
        return count
    return count


class EngineDJAdapter(BaseAdapter):
    """Read/write adapter for Denon Prime / Engine DJ Database2/m.db."""

    format_id = FormatId.ENGINE_DJ
    display_name = "Engine DJ (Denon Prime)"
    description = "Denon Prime / Engine DJ Database2/m.db SQLite library with Qt-zlib blobs"
    capabilities = AdapterCapabilities(
        can_read=True,
        can_write=True,
        supports_hot_cues=True,
        supports_memory_cues=False,
        supports_loops=True,
        supports_dynamic_beatgrid=True,
        supports_track_colors=False,
        supports_cue_colors=True,
        supports_nested_playlists=True,
        default_extension=".db",
        is_directory_target=True,
    )

    def detect_default_paths(self) -> list[str]:
        """Detect existing Engine Library directories on Windows, Linux, macOS, and mounted USB volumes."""
        from djcu2.adapters import base as _adapter_base
        from djcu2.core import platform_paths

        home = Path.home()
        candidates: list[Path] = [home / "Music" / "Engine Library"]
        for vol in platform_paths.iter_mounted_volumes():
            candidates.append(vol / "Engine Library")
        if _adapter_base.is_macos_platform() or _adapter_base.DEFAULT_VOLUMES_ROOT != Path("/Volumes"):
            for vol in _adapter_base.iter_macos_volumes():
                candidates.append(vol / "Engine Library")
        if is_linux_platform():
            for wine_user in iter_wine_user_dirs(home):
                candidates.append(wine_user / "Music" / "Engine Library")

        found: list[Path] = []
        for cand in candidates:
            try:
                if (cand / "Database2" / "m.db").is_file():
                    found.append(cand)
            except OSError:
                continue
        return dedup_paths(found)

    def read(self, source_path: str) -> Library:
        """Read Engine DJ m.db strictly read-only into canonical Library."""
        db_path, lib_root = _resolve_engine_paths(source_path)
        if not db_path.is_file():
            raise FileNotFoundError(f"Engine DJ database not found: {db_path}")

        uri = db_path.resolve().as_uri() + "?mode=ro"
        con = sqlite3.connect(uri, uri=True)
        con.row_factory = sqlite3.Row
        try:
            return self._read_connection(con, db_path, lib_root, source_path)
        finally:
            con.close()

    def _read_connection(
        self,
        con: sqlite3.Connection,
        db_path: Path,
        lib_root: Path,
        source_path: str,
    ) -> Library:
        warnings: list[str] = []
        info_row = con.execute("SELECT uuid FROM Information LIMIT 1").fetchone()
        db_uuid = str(info_row["uuid"]) if info_row and info_row["uuid"] else ""

        track_cols = {
            row["name"] for row in con.execute("PRAGMA table_info(Track)").fetchall()
        }
        origin_col = "originTrackId" if "originTrackId" in track_cols else (
            "originId" if "originId" in track_cols else "id"
        )

        # Optional MetaData / MetaDataInteger fallback tables
        tables = {
            r["name"]
            for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        perf_by_tid: dict[int, sqlite3.Row] = {}
        if "PerformanceData" in tables:
            for prow in con.execute("SELECT * FROM PerformanceData").fetchall():
                perf_by_tid[int(prow["trackId"])] = prow

        library = Library(
            source_format=FormatId.ENGINE_DJ,
            source_path=str(source_path),
            metadata={"engine_db_uuid": db_uuid, "db_path": str(db_path)},
        )

        overview_uuid_dir = (db_path.parent / "OverviewData" / db_uuid) if db_uuid else None

        db_id_to_canonical: dict[int, str] = {}
        origin_key_to_canonical: dict[tuple[str, int], str] = {}
        skipped_track_ids: set[int] = set()
        skipped_origin_keys: set[tuple[str, int]] = set()
        skipped_stem_count = 0
        for trow in con.execute("SELECT * FROM Track ORDER BY id").fetchall():
            db_id = int(trow["id"])
            raw_path = str(trow["path"] or "")
            raw_filename = str(trow["filename"] or "") if "filename" in track_cols else ""
            raw_file_type = str(trow["fileType"] or "") if "fileType" in track_cols else ""
            resolved_path = _from_engine_relpath(raw_path, lib_root)
            if not resolved_path and raw_filename:
                resolved_path = str(lib_root / raw_filename)

            raw_origin_uuid = (
                str(trow["originDatabaseUuid"] or "").strip()
                if "originDatabaseUuid" in track_cols
                else ""
            )
            origin_id_raw = trow[origin_col] if origin_col in track_cols else db_id
            eff_origin_id = (
                int(origin_id_raw)
                if origin_id_raw is not None and int(origin_id_raw) > 0
                else db_id
            )
            eff_origin_uuid = raw_origin_uuid if raw_origin_uuid else db_uuid.strip()

            if is_engine_stem_track(raw_path, raw_file_type, raw_filename) or is_engine_stem_track(
                resolved_path, raw_file_type, raw_filename
            ):
                skipped_stem_count += 1
                skipped_track_ids.add(db_id)
                if eff_origin_uuid and eff_origin_id > 0:
                    skipped_origin_keys.add((eff_origin_uuid.lower(), eff_origin_id))
                continue

            sample_rate = 44100
            duration_ms = float(trow["length"]) * 1000.0 if trow["length"] else None
            key_ord = trow["key"] if "key" in track_cols else None

            prow = perf_by_tid.get(db_id)
            cues: list[CuePoint] = []
            beatgrid = BeatGrid()
            wf_rgb_b64: Optional[str] = None
            wf_spe: Optional[float] = None
            if prow is not None:
                if prow["trackData"]:
                    try:
                        td_sr, td_samples, td_key = decode_track_data(prow["trackData"])
                        if td_sr > 0:
                            sample_rate = int(round(td_sr))
                        if td_samples > 0 and sample_rate > 0:
                            duration_ms = td_samples * 1000.0 / sample_rate
                        if key_ord is None and td_key is not None:
                            key_ord = td_key
                    except Exception as exc:
                        warnings.append(f"Track {db_id} trackData decode failed: {exc}")

                if prow["quickCues"]:
                    try:
                        cues.extend(decode_quick_cues(prow["quickCues"], sample_rate))
                    except Exception as exc:
                        warnings.append(f"Track {db_id} quickCues decode failed: {exc}")

                if prow["loops"]:
                    try:
                        active_mask = int(prow["activeOnLoadLoops"] or 0)
                        cues.extend(decode_loops(prow["loops"], sample_rate, active_mask))
                    except Exception as exc:
                        warnings.append(f"Track {db_id} loops decode failed: {exc}")

                if prow["beatData"]:
                    try:
                        beatgrid = decode_beat_data(prow["beatData"], sample_rate)
                        if "isBeatGridLocked" in track_cols:
                            beatgrid.locked = bool(trow["isBeatGridLocked"])
                    except Exception as exc:
                        warnings.append(f"Track {db_id} beatData decode failed: {exc}")

            ow_blob = (
                prow["overviewWaveFormData"]
                if (prow is not None and "overviewWaveFormData" in prow.keys() and prow["overviewWaveFormData"])
                else None
            )
            if (not ow_blob or len(ow_blob) < 10) and overview_uuid_dir is not None:
                ext_rgb_path = overview_uuid_dir / f"{db_id}.rgb"
                if ext_rgb_path.is_file():
                    try:
                        ow_blob = ext_rgb_path.read_bytes()
                    except OSError as exc:
                        warnings.append(f"Track {db_id} external overview read failed: {exc}")

            if ow_blob and len(ow_blob) >= 10:
                try:
                    wf_rgb, spe = decode_overview_waveform(ow_blob)
                    wf_rgb_b64 = base64.b64encode(wf_rgb).decode("ascii")
                    if spe > 0:
                        wf_spe = spe
                        if duration_ms is None and sample_rate > 0:
                            duration_ms = (len(wf_rgb) // 3) * spe * 1000.0 / sample_rate
                except Exception as exc:
                    warnings.append(f"Track {db_id} overviewWaveFormData decode failed: {exc}")

            bpm_val = trow["bpmAnalyzed"] if "bpmAnalyzed" in track_cols else None
            if not bpm_val and "bpm" in track_cols and trow["bpm"]:
                bpm_val = float(trow["bpm"])
            if not bpm_val and beatgrid.primary_bpm:
                bpm_val = beatgrid.primary_bpm

            musical_key = engine_ordinal_to_key(int(key_ord)) if key_ord is not None else ""
            raw_rating = int(trow["rating"] or 0) if "rating" in track_cols else 0
            rating = round(raw_rating / 20) if raw_rating > 5 else raw_rating

            track_extra: dict[str, Any] = {
                "engine_db_id": db_id,
                "engine_origin_id": eff_origin_id,
                "engine_origin_uuid": eff_origin_uuid,
                "engine_rel_path": raw_path,
            }
            if wf_rgb_b64 is not None:
                track_extra["waveform_overview_rgb_b64"] = wf_rgb_b64
            if wf_spe is not None:
                track_extra["waveform_samples_per_entry"] = wf_spe

            track_id = f"engine_{db_id}"
            db_id_to_canonical[db_id] = track_id
            if eff_origin_uuid and eff_origin_id > 0:
                origin_key_to_canonical[(eff_origin_uuid.lower(), eff_origin_id)] = track_id
            library.add_track(
                Track(
                    track_id=track_id,
                    file_path=resolved_path,
                    title=str(trow["title"] or ""),
                    artist=str(trow["artist"] or ""),
                    album=str(trow["album"] or ""),
                    genre=str(trow["genre"] or ""),
                    remixer=str(trow["remixer"] or "") if "remixer" in track_cols else "",
                    label=str(trow["label"] or "") if "label" in track_cols else "",
                    composer=str(trow["composer"] or "") if "composer" in track_cols else "",
                    comment=str(trow["comment"] or "") if "comment" in track_cols else "",
                    bpm=float(bpm_val) if bpm_val else None,
                    musical_key=musical_key,
                    duration_ms=duration_ms,
                    sample_rate=sample_rate,
                    bitrate=int(trow["bitrate"]) if trow["bitrate"] else None,
                    file_size=int(trow["fileBytes"]) if "fileBytes" in track_cols and trow["fileBytes"] else None,
                    year=int(trow["year"]) if trow["year"] else None,
                    rating=rating,
                    play_count=1 if ("isPlayed" in track_cols and trow["isPlayed"]) else 0,
                    date_added=str(trow["dateAdded"]) if "dateAdded" in track_cols and trow["dateAdded"] else None,
                    cues=cues,
                    beatgrid=beatgrid,
                    extra=track_extra,
                )
            )

        if "Playlist" in tables and "PlaylistEntity" in tables:
            self._read_playlists(
                con,
                db_uuid,
                db_id_to_canonical,
                origin_key_to_canonical,
                skipped_track_ids,
                skipped_origin_keys,
                warnings,
                library,
            )

        if skipped_stem_count > 0:
            warnings.append(
                f"Ignored {skipped_stem_count} Engine DJ stem track(s) "
                "(stems are skipped during conversion; base audio tracks remain synced)."
            )
            library.metadata["ignored_stem_tracks"] = skipped_stem_count

        stem_file_count = _count_engine_stems_files(lib_root)
        if stem_file_count > 0:
            warnings.append(
                f"Detected {stem_file_count} Engine DJ stem file(s) in Engine Library/Stems/ "
                "(ignored during conversion; base audio tracks remain synced)."
            )
            library.metadata["engine_stems_files_detected"] = stem_file_count

        library.warnings.extend(warnings)
        return library

    def _read_playlists(
        self,
        con: sqlite3.Connection,
        db_uuid: str,
        db_id_to_canonical: dict[int, str],
        origin_key_to_canonical: dict[tuple[str, int], str],
        skipped_track_ids: set[int],
        skipped_origin_keys: set[tuple[str, int]],
        warnings: list[str],
        library: Library,
    ) -> None:
        pl_cols = {
            row["name"] for row in con.execute("PRAGMA table_info(Playlist)").fetchall()
        }
        pe_cols = {
            row["name"] for row in con.execute("PRAGMA table_info(PlaylistEntity)").fetchall()
        }
        has_persisted_col = "isPersisted" in pl_cols
        has_pe_uuid = "databaseUuid" in pe_cols
        has_pe_membership = "membershipReference" in pe_cols

        pl_rows = con.execute("SELECT * FROM Playlist").fetchall()
        pe_rows = con.execute("SELECT * FROM PlaylistEntity").fetchall()

        entities_by_list: dict[int, list[sqlite3.Row]] = {}
        for er in pe_rows:
            entities_by_list.setdefault(int(er["listId"]), []).append(er)

        list_by_id: dict[int, sqlite3.Row] = {}
        children_by_parent: dict[int, list[sqlite3.Row]] = {}
        for pr in pl_rows:
            pid = int(pr["id"])
            list_by_id[pid] = pr
            parent_id = int(pr["parentListId"] or 0)
            children_by_parent.setdefault(parent_id, []).append(pr)

        def _row_is_persisted(row: sqlite3.Row) -> bool:
            if not has_persisted_col:
                return True
            val = row["isPersisted"]
            return True if val is None else (int(val) != 0)

        has_persisted_subtree: dict[int, bool] = {}
        visiting: set[int] = set()

        def _compute_persisted_subtree(pid: int) -> bool:
            if pid in has_persisted_subtree:
                return has_persisted_subtree[pid]
            if pid in visiting or pid not in list_by_id:
                return False
            visiting.add(pid)
            res = _row_is_persisted(list_by_id[pid])
            if not res:
                for child_row in children_by_parent.get(pid, []):
                    if _compute_persisted_subtree(int(child_row["id"])):
                        res = True
                        break
            visiting.remove(pid)
            has_persisted_subtree[pid] = res
            return res

        for pr in pl_rows:
            _compute_persisted_subtree(int(pr["id"]))

        persisted_parent_ids: set[int] = set()
        skipped_unpersisted = 0
        for pr in pl_rows:
            pid = int(pr["id"])
            if has_persisted_subtree.get(pid, False):
                parent_id = int(pr["parentListId"] or 0)
                if parent_id > 0:
                    persisted_parent_ids.add(parent_id)
            else:
                skipped_unpersisted += 1

        if skipped_unpersisted > 0:
            warnings.append(
                f"Skipped {skipped_unpersisted} unpersisted Engine DJ playlist(s) "
                "(isPersisted=0, not exported to this USB library)."
            )

        local_uuid = db_uuid.strip()

        def _resolve_entity_track_id(er: sqlite3.Row, pl_title: str, pl_id: int) -> Optional[str]:
            pe_track_id = int(er["trackId"])
            pe_uuid = str(er["databaseUuid"] or "").strip() if has_pe_uuid else ""

            if pe_uuid:
                ok = (pe_uuid.lower(), pe_track_id)
                if ok in origin_key_to_canonical:
                    return origin_key_to_canonical[ok]
                if ok in skipped_origin_keys:
                    return None

            if not pe_uuid or (local_uuid and pe_uuid.lower() == local_uuid.lower()):
                if pe_track_id in db_id_to_canonical:
                    return db_id_to_canonical[pe_track_id]
                if pe_track_id in skipped_track_ids:
                    return None

            warnings.append(
                f"Playlist '{pl_title}' (id={pl_id}) references missing trackId={pe_track_id}."
            )
            return None

        visited_lists: set[int] = set()

        def _build_children(parent_id: int) -> list[PlaylistNode]:
            ordered_rows = _order_linked_rows(
                children_by_parent.get(parent_id, []),
                "nextListId",
                label=f"Playlist parentListId={parent_id}",
                warnings=warnings,
            )
            nodes: list[PlaylistNode] = []
            for row in ordered_rows:
                pid = int(row["id"])
                if pid in visited_lists:
                    warnings.append(f"Playlist hierarchy cycle detected at id={pid}.")
                    continue
                visited_lists.add(pid)
                if not has_persisted_subtree.get(pid, False):
                    continue

                pl_title = str(row["title"] or f"Playlist {pid}")
                ordered_entities = _order_linked_rows(
                    entities_by_list.get(pid, []),
                    "nextEntityId",
                    label=f"PlaylistEntity listId={pid}",
                    warnings=warnings,
                )
                track_ids: list[str] = []
                for er in ordered_entities:
                    if has_pe_membership and int(er["membershipReference"] or 0) != 0:
                        continue
                    resolved = _resolve_entity_track_id(er, pl_title, pid)
                    if resolved is not None:
                        track_ids.append(resolved)

                is_folder = pid in persisted_parent_ids
                node = PlaylistNode(
                    name=pl_title,
                    is_folder=is_folder,
                    track_ids=track_ids,
                    children=_build_children(pid),
                    node_id=f"engine_pl_{pid}",
                )
                nodes.append(node)
            return nodes

        library.root_playlist.children.extend(_build_children(0))

    def write(
        self,
        library: Library,
        target_path: str,
        options: ConversionOptions,
    ) -> TargetResult:
        """Write canonical Library into Engine DJ Database2/m.db."""
        prepared = prepare_library_for_conversion(library, options)
        db_path, lib_root = _resolve_engine_paths(target_path)
        result = TargetResult(
            target_format=FormatId.ENGINE_DJ,
            target_path=str(db_path),
            success=True,
            dry_run=options.dry_run,
        )

        # Prepare per-track payloads and statistics upfront (supports dry_run cleanly)
        encoded_tracks: list[
            tuple[Track, str, Optional[int], bytes, Optional[bytes], Optional[bytes], bytes, bytes, int]
        ] = []
        for track in prepared.tracks.values():
            rel_path = _to_engine_relpath(track.file_path, lib_root)
            sr = int(track.sample_rate or 44100)
            dur_ms = float(track.duration_ms) if track.duration_ms and track.duration_ms > 0 else 180000.0
            total_samples = int(round(dur_ms * sr / 1000.0))
            key_ord = key_to_engine_ordinal(track.musical_key) if track.musical_key else None

            td_blob = encode_track_data(sr, total_samples, key_ord)
            wf_bytes = _extract_track_waveform_bytes(track)
            ow_blob = encode_overview_waveform(wf_bytes, sr, total_samples) if wf_bytes else None
            hot_cues = [c for c in track.cues if c.cue_type == CueType.HOT_CUE] if options.include_hot_cues else []
            qc_blob = encode_quick_cues(hot_cues, sr)
            loops = (
                [c for c in track.cues if c.cue_type == CueType.LOOP or (c.is_loop and c.cue_type != CueType.HOT_CUE)]
                if options.include_loops
                else []
            )
            lp_blob, active_mask = encode_loops(loops, sr)
            bd_blob = (
                encode_beat_data(track.beatgrid, track.bpm, track.duration_ms, sr)
                if options.include_beatgrids
                else None
            )

            result.hot_cues_written += min(len(hot_cues), 8)
            result.loops_written += min(len(loops), 8)
            if bd_blob is not None:
                result.beatgrids_written += 1
                if track.beatgrid.is_dynamic:
                    result.dynamic_beatgrids_written += 1

            encoded_tracks.append(
                (track, rel_path, key_ord, td_blob, ow_blob, bd_blob, qc_blob, lp_blob, active_mask)
            )

        existing_paths: set[str] = set()
        existing_origins: set[tuple[str, int]] = set()
        if options.incremental_merge and db_path.is_file():
            uri = db_path.resolve().as_uri() + "?mode=ro"
            ro_con = sqlite3.connect(uri, uri=True)
            try:
                cols = {r[1] for r in ro_con.execute("PRAGMA table_info(Track)").fetchall()}
                origin_col = "originTrackId" if "originTrackId" in cols else "originId"
                for row in ro_con.execute(f"SELECT path, originDatabaseUuid, {origin_col} FROM Track"):
                    if row[0]:
                        existing_paths.add(canonicalize_path(_from_engine_relpath(row[0], lib_root)))
                        existing_paths.add(str(row[0]).lower())
                    if row[1] and row[2] is not None:
                        existing_origins.add((str(row[1]).strip().lower(), int(row[2])))
            finally:
                ro_con.close()

        for track, rel_path, *_ in encoded_tracks:
            origin_uuid = str(track.extra.get("engine_origin_uuid") or "").strip().lower()
            origin_id = track.extra.get("engine_origin_id")
            matched = (
                rel_path.lower() in existing_paths
                or track.canonical_path_key() in existing_paths
                or (bool(origin_uuid) and origin_id is not None and (origin_uuid, int(origin_id)) in existing_origins)
            )
            if matched:
                result.tracks_updated += 1
            else:
                result.tracks_added += 1
            result.tracks_written += 1

        if options.include_playlists:
            result.playlists_written = sum(1 for _ in prepared.root_playlist.iter_playlists())

        if options.dry_run:
            return result

        db_path.parent.mkdir(parents=True, exist_ok=True)
        if not options.incremental_merge and db_path.exists():
            db_path.unlink()

        con = sqlite3.connect(str(db_path))
        con.row_factory = sqlite3.Row
        try:
            con.executescript(_ENGINE_DDL)
            info = con.execute("SELECT uuid FROM Information LIMIT 1").fetchone()
            if info is None:
                db_uuid = str(uuid.uuid4())
                con.execute(
                    "INSERT INTO Information (uuid, schemaVersionMajor, schemaVersionMinor, schemaVersionPatch, currentPlayedIndiciator, lastRekordBoxLibraryImportReadCounter) VALUES (?, 3, 0, 3, 0, 0)",
                    (db_uuid,),
                )
            else:
                db_uuid = str(info["uuid"])

            canonical_to_track_ref: dict[str, tuple[int, str, int]] = {}
            now_ts = int(time.time())
            for track, rel_path, key_ord, td_blob, ow_blob, bd_blob, qc_blob, lp_blob, active_mask in encoded_tracks:
                track_ref = self._upsert_track(
                    con,
                    track,
                    rel_path,
                    key_ord,
                    td_blob,
                    ow_blob,
                    bd_blob,
                    qc_blob,
                    lp_blob,
                    active_mask,
                    db_uuid,
                    lib_root,
                    now_ts,
                    options,
                )
                canonical_to_track_ref[track.track_id] = track_ref

            if options.include_playlists:
                self._write_playlists(con, prepared.root_playlist, canonical_to_track_ref, db_uuid, now_ts)

            con.commit()
        except Exception as exc:
            con.rollback()
            result.success = False
            result.error = str(exc)
        finally:
            con.close()
        return result

    def _upsert_track(
        self,
        con: sqlite3.Connection,
        track: Track,
        rel_path: str,
        key_ord: Optional[int],
        td_blob: bytes,
        ow_blob: Optional[bytes],
        bd_blob: Optional[bytes],
        qc_blob: bytes,
        lp_blob: bytes,
        active_mask: int,
        db_uuid: str,
        lib_root: Path,
        now_ts: int,
        options: ConversionOptions,
    ) -> tuple[int, str, int]:
        existing_id: Optional[int] = None
        origin_uuid = str(track.extra.get("engine_origin_uuid") or "").strip()
        origin_id_raw = track.extra.get("engine_origin_id")
        origin_id = int(origin_id_raw) if origin_id_raw is not None and int(origin_id_raw) > 0 else None
        if origin_uuid and origin_id is not None:
            row = con.execute(
                "SELECT id FROM Track WHERE lower(originDatabaseUuid) = lower(?) AND originTrackId = ?",
                (origin_uuid, origin_id),
            ).fetchone()
            if row:
                existing_id = int(row["id"])

        if existing_id is None:
            row = con.execute("SELECT id FROM Track WHERE path = ?", (rel_path,)).fetchone()
            if row:
                existing_id = int(row["id"])

        if existing_id is None:
            target_canon = track.canonical_path_key()
            for r in con.execute("SELECT id, path FROM Track").fetchall():
                if canonicalize_path(_from_engine_relpath(r["path"] or "", lib_root)) == target_canon:
                    existing_id = int(r["id"])
                    break

        bpm_val = float(track.bpm) if track.bpm else (track.beatgrid.primary_bpm or 0.0)
        length_sec = int(round((track.duration_ms or 180000.0) / 1000.0))
        filename = (
            posixpath.basename((track.file_path or "").replace("\\", "/"))
            or posixpath.basename((rel_path or "").replace("\\", "/"))
        )
        file_ext = posixpath.splitext(filename)[1].lstrip(".").lower() or "mp3"
        rating_100 = int(track.rating) * 20 if options.include_ratings_plays else 0
        is_played = 1 if (options.include_ratings_plays and track.play_count > 0) else 0
        is_locked = 1 if track.beatgrid.locked else 0

        if existing_id is not None:
            con.execute(
                """
                UPDATE Track SET
                    length = ?, bpm = ?, year = ?, path = ?, filename = ?, bitrate = ?,
                    bpmAnalyzed = ?, fileBytes = ?, title = ?, artist = ?, album = ?,
                    genre = ?, comment = ?, label = ?, composer = ?, remixer = ?,
                    key = ?, rating = ?, isPlayed = ?, fileType = ?, isAnalyzed = 1,
                    isAvailable = 1, isBeatGridLocked = ?, lastEditTime = ?
                WHERE id = ?
                """,
                (
                    length_sec,
                    int(round(bpm_val)),
                    track.year,
                    rel_path,
                    filename,
                    track.bitrate,
                    bpm_val,
                    track.file_size,
                    track.title,
                    track.artist,
                    track.album,
                    track.genre,
                    track.comment,
                    track.label,
                    track.composer,
                    track.remixer,
                    key_ord,
                    rating_100,
                    is_played,
                    file_ext,
                    is_locked,
                    now_ts,
                    existing_id,
                ),
            )
            track_db_id = existing_id
            origin_row = con.execute(
                "SELECT originDatabaseUuid, originTrackId FROM Track WHERE id = ?",
                (track_db_id,),
            ).fetchone()
            eff_origin_uuid = (
                str(origin_row["originDatabaseUuid"] or "").strip()
                if origin_row is not None
                else ""
            ) or db_uuid
            eff_origin_id = (
                int(origin_row["originTrackId"])
                if origin_row is not None and origin_row["originTrackId"] and int(origin_row["originTrackId"]) > 0
                else track_db_id
            )
        else:
            preserve_origin = False
            if origin_uuid and origin_id is not None:
                collision = con.execute(
                    "SELECT id FROM Track WHERE originDatabaseUuid = ? AND originTrackId = ?",
                    (origin_uuid, origin_id),
                ).fetchone()
                preserve_origin = collision is None

            if preserve_origin:
                cur = con.execute(
                    """
                    INSERT INTO Track (
                        playOrder, length, bpm, year, path, filename, bitrate, bpmAnalyzed,
                        fileBytes, title, artist, album, genre, comment, label, composer,
                        remixer, key, rating, isPlayed, fileType, isAnalyzed, dateCreated,
                        dateAdded, isAvailable, isBeatGridLocked, originDatabaseUuid,
                        originTrackId, originId, explicitLyrics, lastEditTime
                    ) VALUES (
                        0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1,
                        ?, ?, 1, ?, ?, ?, ?, 0, ?
                    )
                    """,
                    (
                        length_sec,
                        int(round(bpm_val)),
                        track.year,
                        rel_path,
                        filename,
                        track.bitrate,
                        bpm_val,
                        track.file_size,
                        track.title,
                        track.artist,
                        track.album,
                        track.genre,
                        track.comment,
                        track.label,
                        track.composer,
                        track.remixer,
                        key_ord,
                        rating_100,
                        is_played,
                        file_ext,
                        now_ts,
                        now_ts,
                        is_locked,
                        origin_uuid,
                        origin_id,
                        origin_id,
                        now_ts,
                    ),
                )
                track_db_id = int(cur.lastrowid)
                eff_origin_uuid = origin_uuid
                eff_origin_id = int(origin_id)
            else:
                cur = con.execute(
                    """
                    INSERT INTO Track (
                        playOrder, length, bpm, year, path, filename, bitrate, bpmAnalyzed,
                        fileBytes, title, artist, album, genre, comment, label, composer,
                        remixer, key, rating, isPlayed, fileType, isAnalyzed, dateCreated,
                        dateAdded, isAvailable, isBeatGridLocked, originDatabaseUuid,
                        explicitLyrics, lastEditTime
                    ) VALUES (
                        0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1,
                        ?, ?, 1, ?, ?, 0, ?
                    )
                    """,
                    (
                        length_sec,
                        int(round(bpm_val)),
                        track.year,
                        rel_path,
                        filename,
                        track.bitrate,
                        bpm_val,
                        track.file_size,
                        track.title,
                        track.artist,
                        track.album,
                        track.genre,
                        track.comment,
                        track.label,
                        track.composer,
                        track.remixer,
                        key_ord,
                        rating_100,
                        is_played,
                        file_ext,
                        now_ts,
                        now_ts,
                        is_locked,
                        db_uuid,
                        now_ts,
                    ),
                )
                track_db_id = int(cur.lastrowid)
                eff_origin_uuid = db_uuid
                eff_origin_id = track_db_id

        con.execute(
            """
            INSERT INTO PerformanceData (
                trackId, trackData, overviewWaveFormData, beatData, quickCues, loops, activeOnLoadLoops
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(trackId) DO UPDATE SET
                trackData = excluded.trackData,
                overviewWaveFormData = COALESCE(excluded.overviewWaveFormData, PerformanceData.overviewWaveFormData),
                beatData = excluded.beatData,
                quickCues = excluded.quickCues,
                loops = excluded.loops,
                activeOnLoadLoops = excluded.activeOnLoadLoops
            """,
            (track_db_id, td_blob, ow_blob, bd_blob, qc_blob, lp_blob, active_mask),
        )
        return (track_db_id, eff_origin_uuid, eff_origin_id)

    def _write_playlists(
        self,
        con: sqlite3.Connection,
        root_playlist: PlaylistNode,
        canonical_to_track_ref: dict[str, tuple[int, str, int]],
        db_uuid: str,
        now_ts: int,
    ) -> None:
        local_uuid_lower = db_uuid.strip().lower()

        def _sync_entities(pl_id: int, track_ids: list[str]) -> None:
            raw_entities = con.execute(
                "SELECT id, trackId, databaseUuid, nextEntityId, membershipReference "
                "FROM PlaylistEntity WHERE listId = ?",
                (pl_id,),
            ).fetchall()
            ordered_existing = _order_linked_rows(raw_entities, "nextEntityId")

            by_origin_key: dict[tuple[str, int], int] = {}
            by_local_tid: dict[int, int] = {}
            for er in ordered_existing:
                if int(er["membershipReference"] or 0) != 0:
                    continue
                eid = int(er["id"])
                er_uuid = str(er["databaseUuid"] or "").strip().lower()
                er_tid = int(er["trackId"])
                by_origin_key[(er_uuid, er_tid)] = eid
                if not er_uuid or (local_uuid_lower and er_uuid == local_uuid_lower):
                    by_local_tid[er_tid] = eid

            incoming_entity_ids: list[int] = []
            matched_existing_ids: set[int] = set()
            seen_entity_keys: set[tuple[str, int]] = set()

            for tid_str in track_ids:
                track_ref = canonical_to_track_ref.get(tid_str)
                if track_ref is None:
                    continue
                db_tid, origin_uuid, origin_id = track_ref
                ent_uuid = (origin_uuid or db_uuid).strip()
                ent_tid = origin_id if origin_id > 0 else db_tid
                ent_key = (ent_uuid.lower(), ent_tid)
                if ent_key in seen_entity_keys:
                    continue
                seen_entity_keys.add(ent_key)

                existing_eid = by_origin_key.get(ent_key)
                if existing_eid is None and ent_uuid.lower() == local_uuid_lower:
                    existing_eid = by_local_tid.get(db_tid)

                if existing_eid is not None:
                    incoming_entity_ids.append(existing_eid)
                    matched_existing_ids.add(existing_eid)
                else:
                    cur = con.execute(
                        """
                        INSERT INTO PlaylistEntity (listId, trackId, databaseUuid, nextEntityId, membershipReference)
                        VALUES (?, ?, ?, 0, 0)
                        """,
                        (pl_id, ent_tid, ent_uuid),
                    )
                    new_eid = int(cur.lastrowid)
                    incoming_entity_ids.append(new_eid)
                    by_origin_key[ent_key] = new_eid

            untouched_entity_ids = [
                int(er["id"])
                for er in ordered_existing
                if int(er["id"]) not in matched_existing_ids
            ]
            final_entity_ids = incoming_entity_ids + untouched_entity_ids
            for idx, eid in enumerate(final_entity_ids):
                nxt = final_entity_ids[idx + 1] if idx + 1 < len(final_entity_ids) else 0
                con.execute(
                    "UPDATE PlaylistEntity SET nextEntityId = ? WHERE id = ?",
                    (nxt, eid),
                )

        def _sync_siblings(parent_id: int, children: list[PlaylistNode]) -> None:
            if not children:
                return

            existing_rows = con.execute(
                "SELECT id, title, nextListId FROM Playlist WHERE parentListId = ?",
                (parent_id,),
            ).fetchall()
            ordered_existing = _order_linked_rows(existing_rows, "nextListId")
            existing_by_title = {str(r["title"]): int(r["id"]) for r in ordered_existing}

            used_titles: set[str] = set()
            incoming_pl_ids: list[int] = []
            matched_pl_ids: set[int] = set()

            for child in children:
                base_title = (child.name or "").strip() or "Untitled Playlist"
                unique_title = base_title
                suffix = 2
                while unique_title in used_titles:
                    unique_title = f"{base_title} ({suffix})"
                    suffix += 1
                used_titles.add(unique_title)

                pl_id = existing_by_title.get(unique_title)
                if pl_id is not None:
                    con.execute(
                        "UPDATE Playlist SET isPersisted = 1, lastEditTime = ?, isExplicitlyExported = 1 WHERE id = ?",
                        (now_ts, pl_id),
                    )
                else:
                    cur = con.execute(
                        """
                        INSERT INTO Playlist (title, parentListId, isPersisted, nextListId, lastEditTime, isExplicitlyExported)
                        VALUES (?, ?, 1, 0, ?, 1)
                        """,
                        (unique_title, parent_id, now_ts),
                    )
                    pl_id = int(cur.lastrowid)

                incoming_pl_ids.append(pl_id)
                matched_pl_ids.add(pl_id)

                if child.track_ids:
                    _sync_entities(pl_id, child.track_ids)
                if child.children:
                    _sync_siblings(pl_id, child.children)

            untouched_pl_ids = [
                int(r["id"])
                for r in ordered_existing
                if int(r["id"]) not in matched_pl_ids
            ]
            final_pl_ids = incoming_pl_ids + untouched_pl_ids
            if not final_pl_ids:
                return

            # Check if current DB chain already matches final_pl_ids
            current_rows = con.execute(
                "SELECT id, nextListId FROM Playlist WHERE parentListId = ?",
                (parent_id,),
            ).fetchall()
            current_ordered = _order_linked_rows(current_rows, "nextListId")
            if [int(r["id"]) for r in current_ordered] != final_pl_ids:
                # 2-pass relinking respects CONSTRAINT C_NEXT_LIST_ID_UNIQUE_FOR_PARENT
                for pid in final_pl_ids:
                    con.execute(
                        "UPDATE Playlist SET nextListId = ? WHERE id = ?",
                        (-(1000000 + pid), pid),
                    )
                for idx, pid in enumerate(final_pl_ids):
                    nxt = final_pl_ids[idx + 1] if idx + 1 < len(final_pl_ids) else 0
                    con.execute(
                        "UPDATE Playlist SET nextListId = ? WHERE id = ?",
                        (nxt, pid),
                    )

        _sync_siblings(0, root_playlist.children)
