"""Pioneer / AlphaTheta Rekordbox USB (DeviceSQL export.pdb + exportExt.pdb + USBANLZ PMAI) adapter."""

from __future__ import annotations

import base64
import copy
from datetime import datetime, timezone
import math
import os
from pathlib import Path
import posixpath
import struct
from typing import Any, Optional

from djcu2.adapters.base import (
    AdapterCapabilities,
    BaseAdapter,
    dedup_paths,
    file_uri_to_path,
    is_posix_abs_path,
    is_unc_path,
    is_windows_drive_path,
)
from djcu2.adapters.rekordbox_xml import (
    RekordboxXMLAdapter,
    _merge_playlist_trees,
    _merge_track_into,
    normalize_playlist_tree_for_rekordbox,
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
)
from djcu2.core.translate import (
    nearest_rekordbox_color,
    normalize_key,
    prepare_library_for_conversion,
)

# ---------------------------------------------------------------------------
# DeviceSQL (export.pdb / exportExt.pdb) constants & color palette
# ---------------------------------------------------------------------------

PDB_PAGE_SIZE = 4096
PDB_DATA_HEADER_SIZE = 40
PDB_INDEX_HEADER_SIZE = 60
PDB_INDEX_CAPACITY = 1004
PDB_NO_PAGE = 0x03FFFFFF
PDB_EMPTY_INDEX_ENTRY = 0x1FFFFFF8
PDB_NO_TRANSACTION = 0x1FFF
PDB_MIN_TRACK_ROW_SIZE = 221
PDB_DEFAULT_CONTENT_LINK = 0x000C0700
PDB_DEFAULT_RAW_ANALYSIS = 41
PDB_STANDARD_TABLE_COUNT = 20
PDB_EXTENDED_TABLE_COUNT = 9
PDB_DATA_PAGE_FLAG = 0x24
PDB_INDEX_PAGE_FLAG = 0x64

# Legacy aliases
PDB_PAGE_HEADER_SIZE = PDB_DATA_HEADER_SIZE
PDB_NUM_TABLES = PDB_STANDARD_TABLE_COUNT

TABLE_TRACKS = 0
TABLE_GENRES = 1
TABLE_ARTISTS = 2
TABLE_ALBUMS = 3
TABLE_LABELS = 4
TABLE_KEYS = 5
TABLE_COLORS = 6
TABLE_PLAYLIST_TREE = 7
TABLE_PLAYLIST_ENTRIES = 8
TABLE_ARTWORK = 13
TABLE_BROWSE_COLUMNS = 16
TABLE_BROWSE_CATEGORIES = 17
TABLE_BROWSE_SORTS = 18
TABLE_EXPORT_PROPERTIES = 19

EXT_TABLE_DATABASE_PROPERTY = 7

# Standard 8 Pioneer CDJ/XDJ track highlight colors (id, name, RGB)
_PDB_COLORS: list[tuple[int, str, RGBColor]] = [
    (1, "Pink", RGBColor(255, 50, 180)),
    (2, "Red", RGBColor(230, 40, 40)),
    (3, "Orange", RGBColor(255, 115, 0)),
    (4, "Yellow", RGBColor(255, 200, 0)),
    (5, "Green", RGBColor(40, 226, 20)),
    (6, "Aqua", RGBColor(0, 210, 220)),
    (7, "Blue", RGBColor(48, 90, 255)),
    (8, "Purple", RGBColor(170, 50, 255)),
]

_COLOR_NAME_TO_RGB: dict[str, RGBColor] = {
    name.lower(): color for _, name, color in _PDB_COLORS
}
_COLOR_ID_TO_RGB: dict[int, RGBColor] = {
    cid: color for cid, _, color in _PDB_COLORS
}

# Mandatory BrowseColumns (Table 16)
_COLUMN_IDS: tuple[int, ...] = tuple(range(1, 28))
_COLUMN_CODES: tuple[int, ...] = (
    0x80, 0x81, 0x82, 0x83, 0x85, 0x86, 0x87, 0x88, 0x89, 0x8A, 0x8B, 0x8D, 0x8E,
    0x92, 0x93, 0x94, 0x84, 0x98, 0x95, 0x91, 0x96, 0x8C, 0x97, 0x90, 0xA1, 0xA2, 0xAA,
)
_COLUMN_LABELS: tuple[str, ...] = (
    "GENRE", "ARTIST", "ALBUM", "TRACK", "BPM", "RATING", "YEAR", "REMIXER", "LABEL",
    "ORIGINAL ARTIST", "KEY", "CUE", "COLOR", "TIME", "BITRATE", "FILE NAME", "PLAYLIST",
    "HOT CUE BANK", "HISTORY", "SEARCH", "COMMENTS", "DATE ADDED", "DJ PLAY COUNT",
    "FOLDER", "DEFAULT", "ALPHABET", "MATCHING",
)

# Mandatory BrowseCategorySettings (Table 17): (column_id, selector, unknown_04, state, position)
_DEFAULT_CATEGORIES: tuple[tuple[int, int, int, int, int], ...] = (
    (1,  1,  99, 1, 0),
    (5,  6,  5,  1, 0),
    (6,  7,  99, 1, 0),
    (7,  8,  99, 1, 0),
    (8,  9,  99, 1, 0),
    (9,  10, 99, 1, 0),
    (10, 11, 99, 1, 0),
    (13, 15, 99, 1, 0),
    (14, 19, 4,  1, 0),
    (15, 20, 6,  1, 0),
    (16, 21, 99, 1, 0),
    (18, 23, 99, 1, 0),
    (2,  2,  2,  0, 1),
    (3,  3,  3,  0, 2),
    (4,  4,  1,  0, 3),
    (11, 12, 99, 0, 4),
    (17, 5,  99, 0, 5),
    (19, 22, 99, 0, 6),
    (20, 18, 99, 0, 7),
    (27, 26, 99, 2, 8),
    (24, 17, 99, 0, 9),
    (22, 27, 99, 0, 10),
)

# Mandatory BrowseSortSettings (Table 18): (column_id, selector, raw_tail)
_DEFAULT_SORTS: tuple[tuple[int, int, int], ...] = (
    (1,  6,  1),
    (21, 7,  1),
    (14, 8,  1),
    (8,  9,  1),
    (9,  10, 1),
    (10, 11, 1),
    (15, 13, 1),
    (13, 15, 1),
    (23, 16, 1),
    (22, 17, 1),
    (25, 0,  0x100),
    (26, 1,  0x200),
    (2,  2,  0x300),
    (3,  3,  0x400),
    (5,  4,  0x500),
    (6,  5,  0x600),
    (11, 12, 0x700),
)

# ---------------------------------------------------------------------------
# Clamping & checksum helpers
# ---------------------------------------------------------------------------


def _clamp_u8(val: int) -> int:
    return max(0, min(0xFF, int(val)))


def _clamp_u16(val: int) -> int:
    return max(0, min(0xFFFF, int(val)))


def _clamp_u32(val: int) -> int:
    return max(0, min(0xFFFFFFFF, int(val)))


def _nearest_pdb_color_id(color: RGBColor) -> int:
    best_id = 1
    best_dist = float("inf")
    for cid, _, candidate in _PDB_COLORS:
        dr = color.r - candidate.r
        dg = color.g - candidate.g
        db = color.b - candidate.b
        dist = dr * dr + dg * dg + db * db
        if dist < best_dist:
            best_dist = dist
            best_id = cid
    return best_id


def crc16_xmodem(data: bytes, offset: int = 0, count: Optional[int] = None) -> int:
    """Compute CRC-16/XMODEM (poly 0x1021, init 0x0000) matching Pioneer *SETTING.DAT files."""
    if count is None:
        count = len(data) - offset
    crc = 0x0000
    for i in range(offset, offset + count):
        crc ^= (data[i] << 8) & 0xFFFF
        for _ in range(8):
            if crc & 0x8000:
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF
    return crc


def to_pdb_audio_format(file_path: str, audio_format: str = "") -> int:
    """Map audio file extension/format to Pioneer export.pdb AudioFormat enum."""
    fmt = (audio_format or Path(file_path or "").suffix).strip().lstrip(".").lower()
    mapping = {
        "mp3": 1,
        "mp4": 3,
        "m4a": 4,
        "aac": 4,
        "flac": 5,
        "alac": 6,
        "wav": 11,
        "aiff": 12,
        "aif": 12,
        "avi": 16,
        "m4v": 16,
        "mov": 16,
        "mpg": 16,
    }
    return mapping.get(fmt, 0)


def compute_anlz_subdir(rekordbox_file_path: str) -> str:
    """Exact Pioneer Rekordbox UTF-16 rolling hash modulo 200,003 -> 'Pxxx/yyyyyyyy'."""
    text = rekordbox_file_path or ""
    u16_bytes = text.encode("utf-16-le")
    units = struct.unpack(f"<{len(u16_bytes) // 2}H", u16_bytes) if u16_bytes else ()
    h = 0
    for u in units:
        h = (h * 0x5BC9 + u) & 0xFFFFFFFF
        h = (h * 0x93B5 + u) & 0xFFFFFFFF
    h %= 200003
    p_val = (
        (h & 0x01)
        | ((h >> 1) & 0x02)
        | ((h >> 4) & 0x04)
        | ((h >> 4) & 0x08)
        | ((h >> 5) & 0x10)
        | ((h >> 8) & 0x20)
        | ((h >> 10) & 0x40)
    )
    return f"P{p_val:03X}/{h:08X}"


# ---------------------------------------------------------------------------
# DeviceSQL string encoding / decoding
# ---------------------------------------------------------------------------


def encode_device_sql_string(text: str, max_bytes: int = 3800) -> bytes:
    """Encode a Python str into DeviceSQL short-ASCII, long-ASCII, or UTF-16LE (+NUL) format."""
    if not text:
        return b"\x03"
    cleaned = text.replace("\x00", "")
    if not cleaned:
        return b"\x03"

    budget = max(1, min(0xFFFF, int(max_bytes)))
    if budget <= 1:
        return b"\x03"

    is_ascii = all(ord(ch) < 128 for ch in cleaned)
    if is_ascii:
        raw = cleaned.encode("ascii")
        if len(raw) <= 126 and len(raw) + 1 <= budget:
            total_len = len(raw) + 1
            kind = (total_len << 1) | 1
            return bytes([kind]) + raw
        if budget <= 127 and len(raw) + 1 > budget:
            raw = raw[: budget - 1]
            if not raw:
                return b"\x03"
            total_len = len(raw) + 1
            return bytes([(total_len << 1) | 1]) + raw
        if budget <= 4:
            return b"\x03"
        raw = raw[: budget - 4]
        if not raw:
            return b"\x03"
        total_len = len(raw) + 4
        return struct.pack("<BHB", 0x40, total_len, 0) + raw

    # Non-ASCII: UTF-16LE with mandatory 2-byte trailing 0x0000 NUL terminator
    if budget < 8:
        return b"\x03"
    utf16 = cleaned.encode("utf-16-le")
    max_raw = ((budget - 6) // 2) * 2
    if len(utf16) > max_raw:
        utf16 = utf16[:max_raw]
    if not utf16:
        return b"\x03"
    total_len = 4 + len(utf16) + 2
    return struct.pack("<BHB", 0x90, total_len, 0) + utf16 + b"\x00\x00"


def encode_utf16le_forced(text: str, include_trailing_nul: bool = True) -> bytes:
    """Encode string explicitly as 0x90 UTF-16LE (used by BrowseColumns Table 16)."""
    cleaned = (text or "").replace("\x00", "")
    utf16 = cleaned.encode("utf-16-le")
    nul = b"\x00\x00" if include_trailing_nul else b""
    total = 4 + len(utf16) + len(nul)
    return struct.pack("<BHB", 0x90, total, 0) + utf16 + nul


def encode_isrc(isrc: str) -> bytes:
    """Encode a 12-char alphanumeric ISRC in Pioneer's special 18-byte 0x90 format."""
    if not isrc:
        return b"\x03"
    trimmed = isrc.strip()
    if len(trimmed) == 12 and trimmed.isascii() and trimmed.isalnum():
        return struct.pack("<BHBB", 0x90, 18, 0, 0x03) + trimmed.encode("ascii") + b"\x00"
    return encode_device_sql_string(trimmed, max_bytes=100)


def decode_device_sql_string(data: bytes, offset: int) -> str:
    """Decode a DeviceSQL string starting at offset inside data."""
    if offset < 0 or offset >= len(data):
        return ""
    kind = data[offset]
    if kind == 0:
        return ""
    if (kind & 0x01) != 0:
        total_len = kind >> 1
        if total_len <= 1:
            return ""
        end = min(len(data), offset + total_len)
        raw = data[offset + 1 : end]
        try:
            return raw.decode("utf-8").rstrip("\x00")
        except UnicodeDecodeError:
            return raw.decode("latin-1", errors="replace").rstrip("\x00")
    if offset + 4 > len(data):
        return ""
    total_len = struct.unpack_from("<H", data, offset + 1)[0]
    if total_len <= 4:
        return ""
    end = min(len(data), offset + total_len)
    raw = data[offset + 4 : end]
    if kind == 0x90:
        if len(raw) % 2 == 1:
            raw = raw[:-1]
        return raw.decode("utf-16-le", errors="replace").rstrip("\x00")
    return raw.decode("utf-8", errors="replace").rstrip("\x00")


def decode_isrc(data: bytes, offset: int, limit_end: Optional[int] = None) -> str:
    """Decode a Pioneer Track.isrc field."""
    end = limit_end if limit_end is not None else len(data)
    if offset < 0 or offset >= end:
        return ""
    if data[offset] == 0x03:
        return ""
    if data[offset] == 0x90 and offset + 18 <= end:
        frame_len = struct.unpack_from("<H", data, offset + 1)[0]
        if frame_len == 18 and data[offset + 4] == 0x03 and data[offset + 17] == 0x00:
            cand = data[offset + 5 : offset + 17]
            try:
                s = cand.decode("ascii")
                if s.isalnum():
                    return s
            except UnicodeDecodeError:
                pass
    return decode_device_sql_string(data[:end], offset).strip("\x00")


# ---------------------------------------------------------------------------
# DeviceSQL export.pdb / exportExt.pdb row packers & page serializer
# ---------------------------------------------------------------------------


def _pack_named_row(row_id: int, name: str) -> bytes:
    return struct.pack("<I", _clamp_u32(row_id)) + encode_device_sql_string(name, max_bytes=1000)


def _pack_genre_row(genre_id: int, name: str) -> bytes:
    return _pack_named_row(genre_id, name)


def _pack_artist_row(artist_id: int, name: str, index_shift: int = 0) -> bytes:
    # subtype 0x0060: 1-byte ofs_name at 0x09 (= 0x0A)
    header = struct.pack(
        "<HHIBB",
        0x0060,
        index_shift & 0xFFFF,
        _clamp_u32(artist_id),
        0x03,
        0x0A,
    )
    return header + encode_device_sql_string(name, max_bytes=1000)


def _pack_album_row(
    album_id: int,
    artist_id: int,
    name: str,
    index_shift: int = 0,
) -> bytes:
    # subtype 0x0080: 1-byte ofs_name at 0x15 (= 0x16)
    header = struct.pack(
        "<HHIIIIBB",
        0x0080,
        index_shift & 0xFFFF,
        0,
        _clamp_u32(artist_id),
        _clamp_u32(album_id),
        0,
        0x03,
        0x16,
    )
    return header + encode_device_sql_string(name, max_bytes=1000)


def _pack_label_row(label_id: int, name: str) -> bytes:
    return _pack_named_row(label_id, name)


def _pack_key_row(key_id: int, name: str) -> bytes:
    kid = _clamp_u32(key_id)
    return struct.pack("<II", kid, kid) + encode_device_sql_string(name, max_bytes=1000)


def _pack_color_row(color_id: int, name: str) -> bytes:
    # Offsets: 0x00..0x03=0, 0x04=byte(id), 0x05..0x06=uint16(id), 0x07=0
    return struct.pack("<IBHB", 0, _clamp_u8(color_id), _clamp_u16(color_id), 0) + encode_device_sql_string(
        name, max_bytes=200
    )


def _pack_playlist_tree_row(
    pl_id: int,
    parent_id: int,
    sort_order: int,
    is_folder: bool,
    name: str,
) -> bytes:
    return struct.pack(
        "<5I",
        _clamp_u32(parent_id),
        0,
        _clamp_u32(sort_order),
        _clamp_u32(pl_id),
        1 if is_folder else 0,
    ) + encode_device_sql_string(name, max_bytes=1000)


def _pack_playlist_entry_row(
    entry_index: int,
    track_id: int,
    playlist_id: int,
) -> bytes:
    return struct.pack(
        "<3I",
        _clamp_u32(entry_index),
        _clamp_u32(track_id),
        _clamp_u32(playlist_id),
    )


def _pack_browse_column_row(col_id: int, code: int, label: str) -> bytes:
    wrapped = f"\uFFFA{label}\uFFFB"
    return struct.pack("<HH", col_id, code) + encode_utf16le_forced(wrapped, include_trailing_nul=True)


def _pack_browse_category_row(
    col_id: int, selector: int, unknown_04: int, state: int, position: int
) -> bytes:
    return struct.pack("<HHBBH", col_id, selector, unknown_04, state, position)


def _pack_browse_sort_row(col_id: int, selector: int, raw_tail: int) -> bytes:
    return struct.pack("<HHI", col_id, selector, raw_tail)


def _pack_export_property_row(
    track_count: int,
    date_str: str,
    version: str = "1000",
    name: str = "DJCU2-Win",
    bg_color: int = 0,
) -> bytes:
    date_bytes = encode_device_sql_string(date_str or datetime.now(timezone.utc).strftime("%Y-%m-%d"))
    ver_bytes = encode_device_sql_string(version or "1000")
    name_bytes = encode_device_sql_string(name or "DJCU2-Win", max_bytes=200)

    pre_name_len = 12 + len(date_bytes) + 2 + len(ver_bytes)
    pad = ((4 - (pre_name_len % 4)) % 4) if (name_bytes and name_bytes[0] == 0x90) else 0

    buf = bytearray(pre_name_len + pad + len(name_bytes))
    struct.pack_into("<HHIBBH", buf, 0, 0x0280, 0, _clamp_u32(track_count), 0, _clamp_u8(bg_color), 0)
    pos = 0x0C
    buf[pos : pos + len(date_bytes)] = date_bytes
    pos += len(date_bytes)
    struct.pack_into("<H", buf, pos, 0x1E19)
    pos += 2
    buf[pos : pos + len(ver_bytes)] = ver_bytes
    pos += len(ver_bytes) + pad
    buf[pos : pos + len(name_bytes)] = name_bytes
    return bytes(buf)


def _pack_database_property_row(mytag_master_db_id: int = 1) -> bytes:
    """Extended PDB Table 7 row (28B prefix + 6B StringOffsets<5> + 5 empty short strings = 39B)."""
    buf = bytearray(39)
    struct.pack_into("<HH", buf, 0, 0x0700, 0)
    struct.pack_into("<I", buf, 0x18, _clamp_u32(mytag_master_db_id))
    buf[28] = 0x03
    for i in range(5):
        buf[29 + i] = 34 + i
        buf[34 + i] = 0x03
    return bytes(buf)


def _pack_track_row(
    pdb_track_id: int,
    track: Track,
    pdb_file_path: str,
    analyze_path: str,
    artist_id: int,
    remixer_id: int,
    composer_id: int,
    album_id: int,
    genre_id: int,
    label_id: int,
    key_id: int,
    color_id: int,
    options: ConversionOptions,
    index_shift: int = 0,
    today_str: str = "",
) -> bytes:
    bpm_val = track.bpm or track.beatgrid.primary_bpm or 0.0
    centi_bpm = max(0, int(round(bpm_val * 100.0)))
    duration_sec = (
        max(0, min(0xFFFF, int(round(track.duration_ms / 1000.0))))
        if track.duration_ms and track.duration_ms > 0
        else 0
    )
    sample_rate = max(0, int(track.sample_rate or 44100))
    bitrate = max(0, int(track.bitrate or 0))
    file_size = max(0, int(track.file_size or 0))
    track_number = max(0, int(track.track_number or 0))
    year = max(0, min(0xFFFF, int(track.year or 0)))
    disc_num = max(0, min(0xFFFF, int(track.extra.get("disc_number") or 0)))
    if options.include_ratings_plays:
        rating = max(0, min(5, int(track.rating or 0)))
        play_count = max(0, min(0xFFFF, int(track.play_count or 0)))
    else:
        rating = 0
        play_count = 0

    filename = (
        posixpath.basename((pdb_file_path or "").replace("\\", "/"))
        or posixpath.basename((track.file_path or "").replace("\\", "/"))
    )
    mix_name = str(track.extra.get("mix") or "")
    today = today_str or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    date_added = str(track.date_added or "") or today
    isrc = str(track.extra.get("isrc") or "")
    lyricist = str(track.extra.get("lyricist") or "")
    release_date = str(track.extra.get("release_date") or "")
    audio_format = to_pdb_audio_format(pdb_file_path or track.file_path, str(track.extra.get("audio_format") or ""))

    has_hot_cues = any(
        c.cue_type == CueType.HOT_CUE or (c.is_loop and c.slot is not None and 0 <= c.slot <= 7)
        for c in track.cues
    )

    comment = track.comment or ""
    heap_start = 0x88  # 92 + 2 + 21 * 2 = 136 bytes

    while True:
        strings: list[str] = [
            isrc,                                  # 0: isrc
            lyricist,                              # 1: texter / lyricist
            "1",                                   # 2: unknown_2
            "1",                                   # 3: unknown_3
            "",                                    # 4: unknown_4
            track.grouping or "",                  # 5: message / grouping
            "ON",                                  # 6: kuvo_public
            "ON" if has_hot_cues else "",          # 7: autoload_hotcues
            "",                                    # 8: unknown_5
            "",                                    # 9: unknown_6
            date_added,                            # 10: date_added
            release_date,                          # 11: release_date
            mix_name,                              # 12: mix_name
            "",                                    # 13: unknown_7
            analyze_path,                          # 14: analyze_path
            today,                                 # 15: analyze_date
            comment,                               # 16: comment
            track.title or "",                     # 17: title
            "",                                    # 18: unknown_8
            filename,                              # 19: filename
            pdb_file_path,                         # 20: file_path
        ]

        # Pre-reserve space for critical tail strings (#14 analyze_path, #17 title, #19 filename, #20 file_path)
        # so an oversized comment (#16) or grouping (#5) never starves file_path/analyze_path.
        critical_caps = {14: 240, 17: 400, 19: 300, 20: 500}
        reserved_sizes = [0] * len(strings)
        for j, sj in enumerate(strings):
            if j in critical_caps:
                reserved_sizes[j] = len(encode_device_sql_string(sj, max_bytes=critical_caps[j]))
            elif j == 0:
                reserved_sizes[j] = len(encode_isrc(sj))
            else:
                reserved_sizes[j] = 1

        offsets: list[int] = []
        heap_chunks: list[bytes] = []
        cursor = heap_start
        for i, s in enumerate(strings):
            reserve_after = sum(reserved_sizes[i + 1 :])
            budget = 3960 - cursor - reserve_after
            if i in critical_caps:
                encoded = encode_device_sql_string(s, max_bytes=max(1, min(critical_caps[i], budget)))
            elif i == 0:
                encoded = encode_isrc(s)
                if len(encoded) > budget:
                    encoded = encode_device_sql_string(s, max_bytes=max(1, budget))
            else:
                encoded = encode_device_sql_string(s, max_bytes=max(1, min(1000, budget)))
            if len(encoded) > max(1, budget):
                encoded = b"\x03"
            offsets.append(_clamp_u16(cursor))
            heap_chunks.append(encoded)
            cursor += len(encoded)

        aligned_len = (cursor + 3) & ~3
        if aligned_len < PDB_MIN_TRACK_ROW_SIZE:
            deficit = PDB_MIN_TRACK_ROW_SIZE - cursor
            comment = comment + (" " * max(1, deficit - 1))
            continue
        break

    fixed_header = struct.pack(
        "<2H5I2H12I6H2B2H",
        0x0024,                           # 0x00: subtype
        index_shift & 0xFFFF,             # 0x02: index_shift
        PDB_DEFAULT_CONTENT_LINK,         # 0x04: content_link / bitmask
        _clamp_u32(sample_rate),          # 0x08: sample_rate
        _clamp_u32(composer_id),          # 0x0C: composer_id
        _clamp_u32(file_size),            # 0x10: file_size
        _clamp_u32(pdb_track_id),         # 0x14: master_content_id
        1,                                # 0x18: master_db_id (H)
        0,                                # 0x1A: master_db_id hi (H)
        0,                                # 0x1C: artwork_id
        _clamp_u32(key_id),               # 0x20: key_id
        0,                                # 0x24: orig_artist_id
        _clamp_u32(label_id),             # 0x28: label_id
        _clamp_u32(remixer_id),           # 0x2C: remixer_id
        _clamp_u32(bitrate),              # 0x30: bitrate
        _clamp_u32(track_number),         # 0x34: track_number
        _clamp_u32(centi_bpm),            # 0x38: tempo (centi-BPM)
        _clamp_u32(genre_id),             # 0x3C: genre_id
        _clamp_u32(album_id),             # 0x40: album_id
        _clamp_u32(artist_id),            # 0x44: artist_id
        _clamp_u32(pdb_track_id),         # 0x48: id
        _clamp_u16(disc_num),             # 0x4C: disc_number
        _clamp_u16(play_count),           # 0x4E: play_count
        _clamp_u16(year),                 # 0x50: year
        16,                               # 0x52: sample_depth
        _clamp_u16(duration_sec),         # 0x54: duration (seconds)
        PDB_DEFAULT_RAW_ANALYSIS,         # 0x56: raw_analysis (41)
        _clamp_u8(color_id),              # 0x58: color_id
        _clamp_u8(rating),                # 0x59: rating
        _clamp_u16(audio_format),         # 0x5A: audio_format
        0x0003,                           # 0x5C: unknown_0x5C
    )
    ofs_block = struct.pack("<21H", *offsets)
    return fixed_header + ofs_block + b"".join(heap_chunks)


class _DataPageBuilder:
    """Exact port of Pioneer DeviceSQL DataPageBuilder (variable-size backwards RowGroup footer)."""

    def __init__(
        self,
        page_index: int,
        table_type: int,
        sequence: int,
        page_size: int = PDB_PAGE_SIZE,
        has_page_local_slot_shift: bool = False,
    ) -> None:
        self.page_index = page_index
        self.table_type = table_type
        self.sequence = sequence
        self.has_page_local_slot_shift = has_page_local_slot_shift
        self.buffer = bytearray(page_size)
        self.used_size = 0
        self.row_heap_offsets: list[int] = []

    @staticmethod
    def calc_footer_size(allocated: int) -> int:
        if allocated == 0:
            return 0
        num_groups = (allocated + 15) // 16
        return (allocated + 2 * num_groups) * 2

    def try_add_row(self, raw_row_bytes: bytes) -> bool:
        aligned_len = (len(raw_row_bytes) + 3) & ~3
        next_used = self.used_size + aligned_len
        next_alloc = len(self.row_heap_offsets) + 1
        if next_alloc > 0x07FF:
            return False
        next_footer = self.calc_footer_size(next_alloc)
        if PDB_DATA_HEADER_SIZE + next_used + next_footer > len(self.buffer):
            return False

        heap_ofs = self.used_size
        abs_row_start = PDB_DATA_HEADER_SIZE + heap_ofs
        self.buffer[abs_row_start : abs_row_start + len(raw_row_bytes)] = raw_row_bytes
        if self.has_page_local_slot_shift and len(raw_row_bytes) >= 4:
            page_slot = len(self.row_heap_offsets) & 0x07FF
            low_bits = struct.unpack_from("<H", self.buffer, abs_row_start + 2)[0] & 0x1F
            struct.pack_into("<H", self.buffer, abs_row_start + 2, ((page_slot << 5) | low_bits) & 0xFFFF)

        self.row_heap_offsets.append(heap_ofs)
        self.used_size = next_used
        return True

    def finalize_page(self, next_page: int) -> bytes:
        page_size = len(self.buffer)
        allocated = len(self.row_heap_offsets)
        footer_size = self.calc_footer_size(allocated)
        free_size = max(0, page_size - PDB_DATA_HEADER_SIZE - self.used_size - footer_size)

        packed = (allocated & 0x1FFF) | ((allocated & 0x07FF) << 13)
        struct.pack_into(
            "<6I4B4H",
            self.buffer,
            0,
            0,
            self.page_index,
            self.table_type,
            next_page,
            self.sequence,
            0,
            packed & 0xFF,
            (packed >> 8) & 0xFF,
            (packed >> 16) & 0xFF,
            PDB_DATA_PAGE_FLAG,
            free_size,
            self.used_size,
            PDB_NO_TRANSACTION,
            PDB_NO_TRANSACTION,
        )
        struct.pack_into("<HH", self.buffer, 0x24, 0, 0)

        if allocated > 0:
            num_groups = (allocated + 15) // 16
            cursor = page_size - footer_size
            for group_idx in range(num_groups - 1, -1, -1):
                group_base_slot = group_idx * 16
                slot_count = min(16, allocated - group_base_slot)
                for k in range(slot_count):
                    logical_slot = group_base_slot + (slot_count - 1 - k)
                    struct.pack_into("<H", self.buffer, cursor + k * 2, self.row_heap_offsets[logical_slot])
                presence_flags = 0xFFFF if slot_count == 16 else ((1 << slot_count) - 1)
                struct.pack_into("<HH", self.buffer, cursor + slot_count * 2, presence_flags, 0)
                cursor += (slot_count + 2) * 2

        return bytes(self.buffer)


def _build_index_page(
    page_size: int,
    page_index: int,
    table_type: int,
    common_next_page: int,
    header_data_page: int,
    sequence: int = 1,
) -> bytes:
    page = bytearray(page_size)
    struct.pack_into(
        "<6I4B2H",
        page,
        0,
        0,
        page_index,
        table_type,
        common_next_page,
        sequence,
        0,
        0,
        0,
        0,
        PDB_INDEX_PAGE_FLAG,
        0,
        0,
    )
    # IndexPageHeader (28 bytes at 0x20..0x3B)
    struct.pack_into(
        "<4H4I2H",
        page,
        0x20,
        PDB_NO_TRANSACTION,
        PDB_NO_TRANSACTION,
        PDB_INDEX_CAPACITY,
        0,
        page_index,
        header_data_page,
        PDB_NO_PAGE,
        0,
        0,
        PDB_NO_TRANSACTION,
    )
    empty_block = struct.pack("<I", PDB_EMPTY_INDEX_ENTRY) * PDB_INDEX_CAPACITY
    page[PDB_INDEX_HEADER_SIZE : PDB_INDEX_HEADER_SIZE + len(empty_block)] = empty_block
    return bytes(page)


def _pack_pdb_database(
    tables_rows: dict[int, list[bytes]],
    table_count: int = PDB_STANDARD_TABLE_COUNT,
    is_extended: bool = False,
) -> bytes:
    """Serialize all tables into a complete Little-Endian 4096-byte DeviceSQL PDB with IndexPages."""
    page_size = PDB_PAGE_SIZE
    all_pages: list[Optional[bytes]] = []
    next_page_alloc = 1
    max_page_sequence = 1

    # Track per-table allocation state
    index_pages: list[int] = [0] * table_count
    empty_candidates: list[int] = [0] * table_count
    data_pages_by_table: list[list[_DataPageBuilder]] = [[] for _ in range(table_count)]

    slot_shift_tables = (
        {3} if is_extended else {TABLE_TRACKS, TABLE_ARTISTS, TABLE_ALBUMS}
    )

    for t in range(table_count):
        idx_page_num = next_page_alloc
        next_page_alloc += 1
        index_pages[t] = idx_page_num
        all_pages.append(None)

        rows = tables_rows.get(t, [])
        if rows:
            seq = 1
            first_data_idx = next_page_alloc
            next_page_alloc += 1
            all_pages.append(None)

            uses_shift = t in slot_shift_tables
            current = _DataPageBuilder(first_data_idx, t, seq, page_size, uses_shift)
            data_pages_by_table[t].append(current)

            for row_bytes in rows:
                if not current.try_add_row(row_bytes):
                    next_data_idx = next_page_alloc
                    next_page_alloc += 1
                    all_pages[current.page_index - 1] = current.finalize_page(next_data_idx)
                    all_pages.append(None)

                    seq += 1
                    if seq > max_page_sequence:
                        max_page_sequence = seq
                    current = _DataPageBuilder(next_data_idx, t, seq, page_size, uses_shift)
                    data_pages_by_table[t].append(current)
                    if not current.try_add_row(row_bytes):
                        raise ValueError(
                            f"PDB row size ({len(row_bytes)} B) exceeds single page capacity in table {t}."
                        )

    # Distinct empty_candidate per table strictly beyond EOF (< NoPage)
    for t in range(table_count):
        empty_candidates[t] = next_page_alloc
        next_page_alloc += 1
    header_next_unused_page = next_page_alloc

    for t in range(table_count):
        dpages = data_pages_by_table[t]
        idx_page_num = index_pages[t]
        empty_cand = empty_candidates[t]
        if dpages:
            last_data = dpages[-1]
            all_pages[last_data.page_index - 1] = last_data.finalize_page(empty_cand)
            first_data_ref = dpages[0].page_index
            all_pages[idx_page_num - 1] = _build_index_page(
                page_size, idx_page_num, t, first_data_ref, first_data_ref, 1
            )
        else:
            all_pages[idx_page_num - 1] = _build_index_page(
                page_size, idx_page_num, t, empty_cand, PDB_NO_PAGE, 1
            )

    header_page = bytearray(page_size)
    struct.pack_into(
        "<7I",
        header_page,
        0,
        0,
        page_size,
        table_count,
        header_next_unused_page,
        1,
        max_page_sequence + 1,
        0,
    )
    for t in range(table_count):
        dpages = data_pages_by_table[t]
        last_page = dpages[-1].page_index if dpages else index_pages[t]
        struct.pack_into(
            "<4I",
            header_page,
            0x1C + t * 16,
            t,
            empty_candidates[t],
            index_pages[t],
            last_page,
        )

    out = bytearray((1 + len(all_pages)) * page_size)
    out[0:page_size] = header_page
    for i, page_bytes in enumerate(all_pages):
        if page_bytes is None:
            raise RuntimeError(f"Unpopulated PDB page slot {i + 1}")
        start = (i + 1) * page_size
        out[start : start + page_size] = page_bytes
    return bytes(out)


def build_export_ext_pdb(master_db_id: int = 1) -> bytes:
    """Build a valid 9-table Pioneer DeviceSQL exportExt.pdb."""
    tables_rows: dict[int, list[bytes]] = {
        EXT_TABLE_DATABASE_PROPERTY: [_pack_database_property_row(master_db_id)]
    }
    return _pack_pdb_database(
        tables_rows,
        table_count=PDB_EXTENDED_TABLE_COUNT,
        is_extended=True,
    )


# ---------------------------------------------------------------------------
# DeviceSQL export.pdb / exportExt.pdb Binary Reader
# ---------------------------------------------------------------------------


def parse_export_pdb(data: bytes) -> dict[str, Any]:
    """Parse a Pioneer DeviceSQL export.pdb binary buffer into structured tables."""
    if len(data) < PDB_PAGE_SIZE:
        raise ValueError(f"Invalid export.pdb: shorter than {PDB_PAGE_SIZE} bytes")

    _, len_page, num_tables, next_unused_page, _, _, _ = struct.unpack_from("<7I", data, 0)
    if len_page < 512 or len_page > 65536 or (len_page & (len_page - 1)) != 0:
        raise ValueError(f"Invalid export.pdb page size: {len_page}")
    if len(data) < len_page or 28 + num_tables * 16 > len_page:
        raise ValueError("Invalid export.pdb header / table directory")
    total_pages = len(data) // len_page

    table_ptrs: list[tuple[int, int, int, int]] = [
        struct.unpack_from("<4I", data, 0x1C + i * 16) for i in range(num_tables)
    ]

    genres: dict[int, str] = {}
    artists: dict[int, str] = {}
    albums: dict[int, str] = {}
    labels: dict[int, str] = {}
    keys: dict[int, str] = {}
    colors: dict[int, RGBColor] = {}
    tracks: list[dict[str, Any]] = []
    playlist_tree: list[dict[str, Any]] = []
    playlist_entries: list[dict[str, int]] = []
    export_properties: list[dict[str, Any]] = []

    for table_type, _, first_page, last_page in table_ptrs:
        if first_page == 0 or first_page == PDB_NO_PAGE or first_page >= total_pages:
            continue

        visited: set[int] = set()
        page_idx = first_page
        while True:
            if page_idx == 0 or page_idx == PDB_NO_PAGE or page_idx >= total_pages:
                break
            if page_idx in visited:
                break
            visited.add(page_idx)

            p_ofs = page_idx * len_page
            _, _, page_tbl_type, next_page, _, _ = struct.unpack_from("<6I", data, p_ofs)
            b0, b1, b2, page_flags, _, used_size, _, _ = struct.unpack_from(
                "<4B4H", data, p_ofs + 0x18
            )

            is_index = (page_flags & 0x40) != 0
            if not is_index and page_tbl_type == table_type:
                allocated = b0 | ((b1 & 0x1F) << 8)
                live = (b1 >> 5) | (b2 << 3)
                if allocated > 0:
                    num_groups = (allocated + 15) // 16
                    footer_size = (allocated + 2 * num_groups) * 2
                    heap_start = p_ofs + PDB_DATA_HEADER_SIZE
                    heap_end = heap_start + used_size
                    footer_start = p_ofs + len_page - footer_size

                    if heap_end <= footer_start and footer_start >= heap_start and heap_end <= p_ofs + len_page:
                        live_offsets: list[int] = []
                        all_live_sorted: list[int] = []
                        group_end = p_ofs + len_page
                        for group_idx in range(num_groups):
                            slot_count = min(16, allocated - group_idx * 16)
                            group_start = group_end - (slot_count + 2) * 2
                            if group_start < footer_start:
                                break
                            group_offsets = struct.unpack_from(f"<{slot_count}H", data, group_start)
                            presence_flags = struct.unpack_from("<H", data, group_start + slot_count * 2)[0]
                            group_end = group_start
                            for i in range(slot_count):
                                if presence_flags & (1 << i):
                                    h_ofs = group_offsets[slot_count - 1 - i]
                                    if h_ofs < used_size:
                                        live_offsets.append(h_ofs)
                                        all_live_sorted.append(h_ofs)

                        unique_sorted = sorted(set(all_live_sorted))
                        # Build fast next-offset lookup for exact row end boundary
                        next_boundary: dict[int, int] = {}
                        for pos_i, h_val in enumerate(unique_sorted):
                            next_boundary[h_val] = (
                                unique_sorted[pos_i + 1]
                                if pos_i + 1 < len(unique_sorted)
                                else used_size
                            )

                        for rel_start in live_offsets:
                            rel_end = next_boundary.get(rel_start, used_size)
                            if rel_end <= rel_start:
                                rel_end = used_size
                            row_start = heap_start + rel_start
                            row_end = heap_start + rel_end

                            if table_type == TABLE_GENRES and row_start + 5 <= row_end:
                                gid = struct.unpack_from("<I", data, row_start)[0]
                                genres[gid] = decode_device_sql_string(data[:row_end], row_start + 4)

                            elif table_type == TABLE_ARTISTS and row_start + 10 <= row_end:
                                subtype, _, aid = struct.unpack_from("<HHI", data, row_start)
                                if (subtype & 0x0004) and row_start + 12 <= row_end:
                                    ofs_name = struct.unpack_from("<H", data, row_start + 0x0A)[0]
                                else:
                                    ofs_name = data[row_start + 0x09]
                                if ofs_name > 0 and row_start + ofs_name < row_end:
                                    artists[aid] = decode_device_sql_string(data[:row_end], row_start + ofs_name)

                            elif table_type == TABLE_ALBUMS and row_start + 22 <= row_end:
                                subtype = struct.unpack_from("<H", data, row_start)[0]
                                alid = struct.unpack_from("<I", data, row_start + 0x0C)[0]
                                if (subtype & 0x0004) and row_start + 24 <= row_end:
                                    ofs_name = struct.unpack_from("<H", data, row_start + 0x16)[0]
                                else:
                                    ofs_name = data[row_start + 0x15]
                                if ofs_name > 0 and row_start + ofs_name < row_end:
                                    albums[alid] = decode_device_sql_string(data[:row_end], row_start + ofs_name)

                            elif table_type == TABLE_LABELS and row_start + 5 <= row_end:
                                lid = struct.unpack_from("<I", data, row_start)[0]
                                labels[lid] = decode_device_sql_string(data[:row_end], row_start + 4)

                            elif table_type == TABLE_KEYS and row_start + 9 <= row_end:
                                kid = struct.unpack_from("<I", data, row_start)[0]
                                keys[kid] = decode_device_sql_string(data[:row_end], row_start + 8)

                            elif table_type == TABLE_COLORS and row_start + 9 <= row_end:
                                color_idx = data[row_start + 0x04]
                                cid = struct.unpack_from("<H", data, row_start + 0x05)[0] & 0x00FF
                                cname = decode_device_sql_string(data[:row_end], row_start + 8).strip().lower()
                                rgb = (
                                    _COLOR_NAME_TO_RGB.get(cname)
                                    or _COLOR_ID_TO_RGB.get(cid)
                                    or _COLOR_ID_TO_RGB.get(color_idx)
                                )
                                if rgb is not None:
                                    if cid:
                                        colors[cid] = rgb
                                    if color_idx:
                                        colors.setdefault(color_idx, rgb)

                            elif table_type == TABLE_PLAYLIST_TREE and row_start + 21 <= row_end:
                                parent_id, _, sort_order, pl_id, raw_folder = struct.unpack_from(
                                    "<5I", data, row_start
                                )
                                name = decode_device_sql_string(data[:row_end], row_start + 0x14)
                                playlist_tree.append(
                                    {
                                        "id": pl_id,
                                        "parent_id": parent_id,
                                        "sort_order": sort_order,
                                        "is_folder": raw_folder != 0,
                                        "name": name,
                                    }
                                )

                            elif table_type == TABLE_PLAYLIST_ENTRIES and row_start + 12 <= row_end:
                                entry_index, tid, pl_id = struct.unpack_from("<3I", data, row_start)
                                playlist_entries.append(
                                    {
                                        "entry_index": entry_index,
                                        "track_id": tid,
                                        "playlist_id": pl_id,
                                    }
                                )

                            elif table_type == TABLE_EXPORT_PROPERTIES and row_start + 14 <= row_end:
                                subtype = struct.unpack_from("<H", data, row_start)[0]
                                if subtype == 0x0280:
                                    tc = struct.unpack_from("<I", data, row_start + 4)[0]
                                    export_properties.append({"track_count": tc})

                            elif table_type == TABLE_TRACKS and row_start + 0x88 <= row_end:
                                fields = struct.unpack_from("<2H5I2H12I6H2B2H", data, row_start)
                                if fields[0] != 0x0024:
                                    continue
                                ofs_strings = struct.unpack_from("<21H", data, row_start + 0x5E)

                                def _str_at(idx: int) -> str:
                                    ofs = ofs_strings[idx]
                                    if ofs < 0x88 or row_start + ofs >= row_end:
                                        return ""
                                    if idx == 0:
                                        return decode_isrc(data, row_start + ofs, row_end)
                                    return decode_device_sql_string(data[:row_end], row_start + ofs)

                                tracks.append(
                                    {
                                        "id": fields[20],
                                        "sample_rate": fields[3],
                                        "composer_id": fields[4],
                                        "file_size": fields[5],
                                        "key_id": fields[10],
                                        "label_id": fields[12],
                                        "remixer_id": fields[13],
                                        "bitrate": fields[14],
                                        "track_number": fields[15],
                                        "tempo_centi": fields[16],
                                        "genre_id": fields[17],
                                        "album_id": fields[18],
                                        "artist_id": fields[19],
                                        "disc_number": fields[21],
                                        "play_count": fields[22],
                                        "year": fields[23],
                                        "duration_sec": fields[25],
                                        "color_id": fields[27],
                                        "rating": fields[28],
                                        "audio_format": fields[29],
                                        "isrc": _str_at(0),
                                        "lyricist": _str_at(1),
                                        "grouping": _str_at(5),
                                        "date_added": _str_at(10),
                                        "release_date": _str_at(11),
                                        "mix_name": _str_at(12),
                                        "analyze_path": _str_at(14),
                                        "comment": _str_at(16).rstrip(" "),
                                        "title": _str_at(17),
                                        "filename": _str_at(19),
                                        "file_path": _str_at(20),
                                    }
                                )

            if page_idx == last_page:
                break
            page_idx = next_page

    return {
        "next_unused_page": next_unused_page,
        "tracks": tracks,
        "genres": genres,
        "artists": artists,
        "albums": albums,
        "labels": labels,
        "keys": keys,
        "colors": colors,
        "playlist_tree": playlist_tree,
        "playlist_entries": playlist_entries,
        "export_properties": export_properties,
    }


# ---------------------------------------------------------------------------
# USBANLZ PMAI Binary Writer & Reader (ANLZxxxx.DAT, .EXT, .2EX)
# ---------------------------------------------------------------------------


def _extract_track_waveform_rgb(track: Track) -> Optional[bytes]:
    """Return interleaved [low, mid, high] (0..255) waveform bytes from track.extra if present."""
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


def _resample_rgb_columns(rgb_bytes: bytes, target_cols: int) -> bytes:
    """Resample interleaved [low, mid, high] RGB bytes to target_cols columns using peak-hold downsampling."""
    src_cols = len(rgb_bytes) // 3
    if src_cols <= 0 or target_cols <= 0:
        return b"\x00" * (max(0, target_cols) * 3)
    if src_cols == target_cols:
        return rgb_bytes[: src_cols * 3]

    out = bytearray(target_cols * 3)
    if src_cols > target_cols:
        for i in range(target_cols):
            start = (i * src_cols) // target_cols
            end = ((i + 1) * src_cols) // target_cols
            if end <= start:
                end = start + 1
            if end > src_cols:
                end = src_cols
            lo = 0
            mi = 0
            hi = 0
            for k in range(start, end):
                so = k * 3
                b0 = rgb_bytes[so]
                b1 = rgb_bytes[so + 1]
                b2 = rgb_bytes[so + 2]
                if b0 > lo:
                    lo = b0
                if b1 > mi:
                    mi = b1
                if b2 > hi:
                    hi = b2
            do = i * 3
            out[do] = lo
            out[do + 1] = mi
            out[do + 2] = hi
    else:
        for i in range(target_cols):
            src_idx = min(src_cols - 1, (i * src_cols) // target_cols)
            so = src_idx * 3
            do = i * 3
            out[do] = rgb_bytes[so]
            out[do + 1] = rgb_bytes[so + 1]
            out[do + 2] = rgb_bytes[so + 2]
    return bytes(out)


def _expand_entries_to_detail(src_entries: bytes, entry_width: int, detail_cols: int) -> bytes:
    """Fast O(src_cols) run-length expansion of pre-encoded waveform columns to detail_cols."""
    if detail_cols <= 0 or entry_width <= 0:
        return b""
    src_cols = len(src_entries) // entry_width
    if src_cols <= 0:
        return b"\x00" * (detail_cols * entry_width)
    parts: list[bytes] = []
    prev = 0
    for k in range(src_cols):
        nxt = ((k + 1) * detail_cols) // src_cols
        rep = nxt - prev
        if rep > 0:
            ofs = k * entry_width
            parts.append(src_entries[ofs : ofs + entry_width] * rep)
            prev = nxt
    return b"".join(parts)


def _encode_pwav_400(rgb_bytes: bytes) -> bytes:
    """Encode 400-byte Pioneer mono preview: ((whiteness3 & 0x07) << 5) | (height5 & 0x1F)."""
    cols = _resample_rgb_columns(rgb_bytes, 400)
    out = bytearray(400)
    for i in range(400):
        ofs = i * 3
        lo = cols[ofs]
        mi = cols[ofs + 1]
        hi = cols[ofs + 2]
        amp = lo if lo >= mi else mi
        if hi > amp:
            amp = hi
        h5 = min(28, (amp * 28) // 255)
        whiteness = min(5, (hi * 7) // amp) if amp > 0 else 0
        out[i] = ((whiteness & 0x07) << 5) | (h5 & 0x1F)
    return bytes(out)


def _encode_pwv2_100(preview_400: bytes) -> bytes:
    """Encode 100-byte Pioneer CDJ-900 mono preview (4-bit height 0..15 from low 5 bits of PWAV)."""
    out = bytearray(100)
    src_len = len(preview_400)
    if src_len == 0:
        return bytes(out)
    for i in range(100):
        start = (i * src_len) // 100
        end = max(start + 1, ((i + 1) * src_len) // 100)
        if end > src_len:
            end = src_len
        h5 = 0
        for k in range(start, end):
            v = preview_400[k] & 0x1F
            if v > h5:
                h5 = v
        out[i] = (h5 >> 1) & 0x0F
    return bytes(out)


def _encode_pwv3_body(rgb_bytes: bytes, detail_cols: int) -> bytes:
    """Encode PWV3 mono detail waveform (1B/col): ((whiteness3 & 0x07) << 5) | (height5 & 0x1F)."""
    src_cols = len(rgb_bytes) // 3
    effective_rgb = _resample_rgb_columns(rgb_bytes, detail_cols) if src_cols > detail_cols else rgb_bytes
    eff_cols = len(effective_rgb) // 3
    src = bytearray(eff_cols)
    for i in range(eff_cols):
        ofs = i * 3
        lo = effective_rgb[ofs]
        mi = effective_rgb[ofs + 1]
        hi = effective_rgb[ofs + 2]
        amp = lo if lo >= mi else mi
        if hi > amp:
            amp = hi
        h5 = min(31, (amp * 31) // 255)
        whiteness = min(7, (hi * 7) // amp) if amp > 0 else 0
        src[i] = ((whiteness & 0x07) << 5) | (h5 & 0x1F)
    return _expand_entries_to_detail(bytes(src), 1, detail_cols)


def _encode_pwv4_body(rgb_bytes: bytes) -> bytes:
    """Encode PWV4 1200x6B color preview with all unsigned heights strictly in 0..127."""
    cols = _resample_rgb_columns(rgb_bytes, 1200)
    out = bytearray(1200 * 6)
    for i in range(1200):
        so = i * 3
        lo = cols[so]
        mi = cols[so + 1]
        hi = cols[so + 2]
        d3 = (lo * 127) // 255
        d4 = (mi * 127) // 255
        d5 = (hi * 127) // 255
        d2 = d3 if d3 >= d4 else d4
        d0 = d2 if d2 >= d5 else d5
        d1 = ((-d0) & 0xFF) if d0 > 0 else 0
        do = i * 6
        out[do] = d0
        out[do + 1] = d1
        out[do + 2] = d2
        out[do + 3] = d3
        out[do + 4] = d4
        out[do + 5] = d5
    return bytes(out)


def _encode_pwv5_body(rgb_bytes: bytes, detail_cols: int) -> bytes:
    """Encode PWV5 color detail waveform (2B BE/col: red3=low, green3=mid, blue3=high, h5<<2)."""
    src_cols = len(rgb_bytes) // 3
    effective_rgb = _resample_rgb_columns(rgb_bytes, detail_cols) if src_cols > detail_cols else rgb_bytes
    eff_cols = len(effective_rgb) // 3
    src = bytearray(eff_cols * 2)
    for i in range(eff_cols):
        ofs = i * 3
        lo = effective_rgb[ofs]
        mi = effective_rgb[ofs + 1]
        hi = effective_rgb[ofs + 2]
        red3 = (lo * 7) // 255
        green3 = (mi * 7) // 255
        blue3 = (hi * 7) // 255
        amp = lo if lo >= mi else mi
        if hi > amp:
            amp = hi
        h5 = min(31, (amp * 31) // 255)
        packed = (red3 << 13) | (green3 << 10) | (blue3 << 7) | (h5 << 2)
        struct.pack_into(">H", src, i * 2, packed)
    return _expand_entries_to_detail(bytes(src), 2, detail_cols)


def _encode_pwv6_body(rgb_bytes: bytes) -> bytes:
    """Encode PWV6 1200x3B 3-band preview ([low, mid, high] strictly in 0..72 signed int8)."""
    cols = _resample_rgb_columns(rgb_bytes, 1200)
    out = bytearray(1200 * 3)
    for i in range(1200):
        so = i * 3
        lo = cols[so]
        mi = cols[so + 1]
        hi = cols[so + 2]
        b0 = min(72, (lo * 70) // 255)
        b1 = min(68, (mi * 80) // 255)
        b2 = min(68, (hi * 140) // 255)
        out[so] = b0
        out[so + 1] = b1
        out[so + 2] = b2
    return bytes(out)


def _encode_pwv7_body(rgb_bytes: bytes, detail_cols: int) -> bytes:
    """Encode PWV7 3-band detail waveform (3B/col, [low, mid, high] strictly in 0..127)."""
    src_cols = len(rgb_bytes) // 3
    effective_rgb = _resample_rgb_columns(rgb_bytes, detail_cols) if src_cols > detail_cols else rgb_bytes
    eff_cols = len(effective_rgb) // 3
    src = bytearray(eff_cols * 3)
    for i in range(eff_cols):
        ofs = i * 3
        lo = effective_rgb[ofs]
        mi = effective_rgb[ofs + 1]
        hi = effective_rgb[ofs + 2]
        b0 = min(127, (lo * 115) // 255)
        b1 = min(127, (mi * 127) // 255)
        b2 = min(127, (hi * 180) // 255)
        src[ofs] = b0
        src[ofs + 1] = b1
        src[ofs + 2] = b2
    return _expand_entries_to_detail(bytes(src), 3, detail_cols)


def _build_default_synth_rgb_1200() -> bytes:
    out = bytearray(1200 * 3)
    for i in range(1200):
        env = 0.3 + 0.6 * math.sin((i / 1200.0) * math.pi)
        lo = min(255, int(round(env * 200.0)))
        mi = (lo * 3) // 4
        hi = lo // 2
        ofs = i * 3
        out[ofs] = lo
        out[ofs + 1] = mi
        out[ofs + 2] = hi
    return bytes(out)


def _build_pwv3_pattern_75() -> bytes:
    out = bytearray(75)
    for i in range(75):
        h5 = 22 if (i % 75) < 30 else 12
        out[i] = (5 << 5) | (h5 & 0x1F)
    return bytes(out)


def _build_pwv5_pattern_75() -> bytes:
    out = bytearray(75 * 2)
    for i in range(75):
        amp = 190 if (i % 75) < 12 else 100
        lo = amp
        mi = (amp * 2) // 3
        hi = amp // 2
        red3 = (lo * 7) // 255
        green3 = (mi * 7) // 255
        blue3 = (hi * 7) // 255
        h5 = min(31, (amp * 31) // 255)
        packed = (red3 << 13) | (green3 << 10) | (blue3 << 7) | (h5 << 2)
        struct.pack_into(">H", out, i * 2, packed)
    return bytes(out)


def _build_pwv7_pattern_75() -> bytes:
    out = bytearray(75 * 3)
    for i in range(75):
        amp = 190 if (i % 75) < 12 else 100
        lo = amp
        mi = (amp * 2) // 3
        hi = amp // 2
        cur = i * 3
        out[cur] = min(127, (lo * 115) // 255)
        out[cur + 1] = min(127, (mi * 127) // 255)
        out[cur + 2] = min(127, (hi * 180) // 255)
    return bytes(out)


_DEFAULT_SYNTH_RGB_1200 = _build_default_synth_rgb_1200()
_DEFAULT_MONO_PREVIEW_400 = _encode_pwav_400(_DEFAULT_SYNTH_RGB_1200)
_DEFAULT_MONO_TINY_100 = _encode_pwv2_100(_DEFAULT_MONO_PREVIEW_400)
_DEFAULT_PWV4_BODY = _encode_pwv4_body(_DEFAULT_SYNTH_RGB_1200)
_DEFAULT_PWV6_BODY = _encode_pwv6_body(_DEFAULT_SYNTH_RGB_1200)
_PWV3_PATTERN_75 = _build_pwv3_pattern_75()
_PWV5_PATTERN_75 = _build_pwv5_pattern_75()
_PWV7_PATTERN_75 = _build_pwv7_pattern_75()


def _repeat_bytes(pattern: bytes, count_units: int, unit_bytes: int) -> bytes:
    total_bytes = count_units * unit_bytes
    repeats = (total_bytes // len(pattern)) + 1
    return (pattern * repeats)[:total_bytes]


def _parse_meter_beats(meter: str) -> int:
    try:
        return max(1, int(str(meter or "4/4").split("/")[0]))
    except (ValueError, IndexError):
        return 4


def _expand_beatgrid_for_pqtz(
    beatgrid: BeatGrid,
    fallback_bpm: Optional[float],
    duration_ms: Optional[float],
) -> list[tuple[int, int, int]]:
    """Expand BeatGrid markers into PQTZ (beat_number, tempo_centi, time_ms) ticks."""
    markers = sorted(
        [m for m in beatgrid.markers if m.bpm > 0],
        key=lambda m: m.position_ms,
    )
    if not markers:
        if fallback_bpm and fallback_bpm > 0:
            markers = [BeatMarker(position_ms=0.0, bpm=float(fallback_bpm), beat_number=1)]
        else:
            return []

    max_ms = float(duration_ms) if (duration_ms and duration_ms > 0) else 0.0
    max_ms = max(max_ms, float(markers[-1].position_ms) + 60000.0)
    max_ms = max(max_ms, 180000.0)

    entries: list[tuple[int, int, int]] = []
    max_entries = 12000

    for idx, marker in enumerate(markers):
        bpm = float(marker.bpm)
        if bpm <= 0:
            continue
        tempo_centi = max(1, min(0xFFFF, int(round(bpm * 100.0))))
        beat_ms = 60000.0 / bpm
        beats_per_bar = _parse_meter_beats(marker.meter)
        beat_num = max(1, min(beats_per_bar, int(marker.beat_number or 1)))
        limit_ms = (
            float(markers[idx + 1].position_ms) - 5.0
            if idx + 1 < len(markers)
            else max_ms
        )

        t = max(0.0, float(marker.position_ms))
        entries.append((beat_num, tempo_centi, int(round(t))))
        t += beat_ms
        beat_num = (beat_num % beats_per_bar) + 1

        while t < limit_ms and len(entries) < max_entries:
            entries.append((beat_num, tempo_centi, int(round(t))))
            t += beat_ms
            beat_num = (beat_num % beats_per_bar) + 1

        if len(entries) >= max_entries:
            break

    return entries


def _collapse_pqtz_entries(entries: list[tuple[int, int, int]]) -> BeatGrid:
    """Collapse PQTZ beat ticks back into static or dynamic BeatGrid anchor markers."""
    if not entries:
        return BeatGrid()

    anchors: list[BeatMarker] = []
    first_beat, first_tempo, first_ms = entries[0]
    if first_tempo > 0:
        anchors.append(
            BeatMarker(
                position_ms=float(first_ms),
                bpm=round(first_tempo / 100.0, 2),
                beat_number=max(1, int(first_beat)),
                meter="4/4",
            )
        )

    for i in range(1, len(entries)):
        prev_beat, prev_tempo, prev_ms = entries[i - 1]
        beat, tempo, ms = entries[i]
        if tempo <= 0:
            continue
        prev_bpm = prev_tempo / 100.0 if prev_tempo > 0 else 0.0
        expected_dt = (60000.0 / prev_bpm) if prev_bpm > 0 else 0.0
        actual_dt = float(ms - prev_ms)
        expected_beat = (prev_beat % 4) + 1 if prev_beat <= 4 else 1
        if (
            tempo != prev_tempo
            or abs(actual_dt - expected_dt) > 5.0
            or beat != expected_beat
        ):
            anchors.append(
                BeatMarker(
                    position_ms=float(ms),
                    bpm=round(tempo / 100.0, 2),
                    beat_number=max(1, int(beat)),
                    meter="4/4",
                )
            )

    return BeatGrid(markers=anchors, locked=False)


def _pack_ppth(pdb_file_path: str) -> bytes:
    encoded = (pdb_file_path or "").encode("utf-16-be") + b"\x00\x00"
    header = struct.pack(">4s3I", b"PPTH", 16, 16 + len(encoded), len(encoded))
    return header + encoded


def _pack_pvbr(file_size_bytes: int) -> bytes:
    max_bytes = file_size_bytes if 0 < file_size_bytes < 0xFFFFFFFF else 0
    header = struct.pack(">4s3I", b"PVBR", 16, 1620, 0)
    if max_bytes == 0:
        return header + (b"\x00" * 1604)
    seeks = b"".join(struct.pack(">I", (max_bytes * i) // 400) for i in range(400))
    return header + seeks + b"\x00\x00\x00\x00"


def _pack_pqtz(entries: list[tuple[int, int, int]]) -> bytes:
    header_len = 24
    total_len = header_len + len(entries) * 8
    header = struct.pack(
        ">4s5I",
        b"PQTZ",
        header_len,
        total_len,
        0,
        0x00080000,
        len(entries),
    )
    body = b"".join(
        struct.pack(
            ">HHI",
            max(1, min(4, int(b))) if 1 <= b <= 4 else 1,
            max(100, min(0xFFFF, int(t))),
            _clamp_u32(ms),
        )
        for b, t, ms in entries
    )
    return header + body


def _pack_pqt2(entries: list[tuple[int, int, int]]) -> bytes:
    """Build Pioneer PQT2 high-precision beatgrid section matching AnlzCodec.cs."""
    header_len = 56
    count = len(entries)
    total_len = header_len + count * 2
    buf = bytearray(total_len)
    struct.pack_into(">4s5IhH", buf, 0, b"PQT2", header_len, total_len, 0, 0x01000002, 0, 0, 0)

    checksum = 0
    for i, (b, t, ms) in enumerate(entries):
        bn = max(1, min(4, int(b)))
        tempo = max(100, min(0xFFFF, int(t)))
        t_ms = _clamp_u32(ms)
        checksum = (checksum + bn + tempo + t_ms) & 0xFFFFFFFF
        if i == 0:
            struct.pack_into(">HHI", buf, 24, bn, tempo, t_ms)
        if i == count - 1:
            struct.pack_into(">HHI", buf, 32, bn, tempo, t_ms)
        # sub-ms at 56 + i*2 already zeroed

    struct.pack_into(">4I", buf, 40, count, checksum, 0, 0)
    return bytes(buf)


def _pack_pwav(preview_400: bytes = _DEFAULT_MONO_PREVIEW_400) -> bytes:
    total = 20 + len(preview_400)
    return struct.pack(">4s4I", b"PWAV", 20, total, len(preview_400), 0x00010000) + preview_400


def _pack_pwv2(tiny_100: bytes = _DEFAULT_MONO_TINY_100) -> bytes:
    total = 20 + len(tiny_100)
    return struct.pack(">4s4I", b"PWV2", 20, total, len(tiny_100), 0x00010000) + tiny_100


def _pack_pwv3(detail_cols: int, body: Optional[bytes] = None) -> bytes:
    payload = body if body is not None else _repeat_bytes(_PWV3_PATTERN_75, detail_cols, 1)
    total = 24 + len(payload)
    return struct.pack(">4s5I", b"PWV3", 24, total, 1, len(payload), 0x00960000) + payload


def _pack_pwv4(overview_body: bytes = _DEFAULT_PWV4_BODY) -> bytes:
    count = len(overview_body) // 6
    total = 24 + len(overview_body)
    return struct.pack(">4s5I", b"PWV4", 24, total, 6, count, 0) + overview_body


def _pack_pwv5(detail_cols: int, body: Optional[bytes] = None) -> bytes:
    payload = body if body is not None else _repeat_bytes(_PWV5_PATTERN_75, detail_cols, 2)
    count = len(payload) // 2
    total = 24 + len(payload)
    return struct.pack(">4s5I", b"PWV5", 24, total, 2, count, 0x00960305) + payload


def _pack_pwv6(overview_body: bytes = _DEFAULT_PWV6_BODY) -> bytes:
    count = len(overview_body) // 3
    total = 20 + len(overview_body)
    return struct.pack(">4s4I", b"PWV6", 20, total, 3, count) + overview_body


def _pack_pwv7(detail_cols: int, body: Optional[bytes] = None) -> bytes:
    payload = body if body is not None else _repeat_bytes(_PWV7_PATTERN_75, detail_cols, 3)
    count = len(payload) // 3
    total = 24 + len(payload)
    return struct.pack(">4s5I", b"PWV7", 24, total, 3, count, 0x00960000) + payload


def _pack_pwvc() -> bytes:
    return struct.pack(">4s2I4H", b"PWVC", 14, 20, 0, 80, 100, 100)


def _split_cues_for_anlz(cues: list[CuePoint]) -> tuple[list[CuePoint], list[CuePoint]]:
    """Return (hot_cue_entries, memory_cue_entries) preserving loops with slots vs without."""
    hot_cues: list[CuePoint] = []
    mem_cues: list[CuePoint] = []
    for cue in cues:
        if cue.cue_type == CueType.GRID:
            continue
        if cue.is_loop or cue.cue_type == CueType.LOOP:
            if cue.slot is not None and 0 <= cue.slot <= 7:
                hot_cues.append(cue)
            else:
                mem_cues.append(cue)
        elif cue.cue_type == CueType.HOT_CUE:
            hot_cues.append(cue)
        elif cue.cue_type == CueType.MEMORY_CUE:
            mem_cues.append(cue)
    return hot_cues, mem_cues


def _pack_pcob(cues: list[CuePoint], is_hot: bool) -> bytes:
    entries: list[bytes] = []
    list_cues = cues[:0xFFFF]
    for idx, cue in enumerate(list_cues):
        is_loop = bool(cue.is_loop and cue.end_ms is not None and cue.end_ms > cue.position_ms)
        hot_cue_num = (
            ((cue.slot if cue.slot is not None and 0 <= cue.slot <= 7 else 0) + 1)
            if is_hot
            else 0
        )
        status = 4 if cue.active_loop else 1
        order_first = 0xFFFF if (is_hot or idx == 0) else min(0xFFFE, idx - 1)
        order_last = 0xFFFF if (is_hot or idx + 1 >= len(list_cues)) else min(0xFFFE, idx + 1)
        cue_type_code = 2 if is_loop else 1
        time_ms = _clamp_u32(round(cue.position_ms))
        loop_time_ms = (
            _clamp_u32(round(cue.end_ms))
            if is_loop and cue.end_ms is not None
            else 0xFFFFFFFF
        )
        entry = struct.pack(
            ">4s5I2H2BH2I16s",
            b"PCPT",
            28,  # header_len
            56,  # entry_len
            _clamp_u32(hot_cue_num),
            status,
            0x00010000,
            order_first,
            order_last,
            cue_type_code,
            0,
            0x03E8,
            time_ms,
            loop_time_ms,
            b"\x00" * 16,
        )
        entries.append(entry)

    header_len = 24
    body = b"".join(entries)
    total_len = header_len + len(body)
    mem_count = -1 if is_hot else len(entries)
    header = struct.pack(
        ">4s3IHHi",
        b"PCOB",
        header_len,
        total_len,
        1 if is_hot else 0,
        0,
        _clamp_u16(len(entries)),
        mem_count,
    )
    return header + body


def _pack_pco2(cues: list[CuePoint], is_hot: bool, include_colors: bool) -> bytes:
    """Build Pioneer PCO2 extended cues matching AnlzCodec.cs byte-for-byte."""
    entries: list[bytes] = []
    for idx, cue in enumerate(cues[:0xFFFF]):
        is_loop = bool(cue.is_loop and cue.end_ms is not None and cue.end_ms > cue.position_ms)
        hot_cue_num = (
            ((cue.slot if cue.slot is not None and 0 <= cue.slot <= 7 else 0) + 1)
            if is_hot
            else 0
        )
        cue_type_code = 2 if is_loop else 1
        time_ms = _clamp_u32(round(cue.position_ms))
        loop_time_ms = (
            _clamp_u32(round(cue.end_ms))
            if is_loop and cue.end_ms is not None
            else 0xFFFFFFFF
        )
        comment_bytes = (cue.name.encode("utf-16-be") + b"\x00\x00") if cue.name else b""

        if not is_hot and include_colors and cue.color is not None:
            mem_color_id = _clamp_u8(_nearest_pdb_color_id(cue.color))
        else:
            mem_color_id = 0

        # PCP2 fixed header is 44 bytes (0x2C), followed by comment_bytes, followed by 4-byte RGB trailer
        entry_len = 48 + len(comment_bytes)
        entry = bytearray(entry_len)
        struct.pack_into(
            ">4s3IBBHIIB7sHHI",
            entry,
            0,
            b"PCP2",
            16,
            entry_len,
            _clamp_u32(hot_cue_num),
            cue_type_code,
            0,
            0x03E8,
            time_ms,
            loop_time_ms,
            mem_color_id,
            b"\x00" * 7,
            0,  # loop_numerator
            0,  # loop_denominator
            len(comment_bytes),
        )
        if comment_bytes:
            entry[44 : 44 + len(comment_bytes)] = comment_bytes

        rgb_ofs = 44 + len(comment_bytes)
        if is_hot and include_colors:
            if cue.color is not None:
                cid = _clamp_u8(_nearest_pdb_color_id(cue.color))
                r, g, b = _clamp_u8(cue.color.r), _clamp_u8(cue.color.g), _clamp_u8(cue.color.b)
            else:
                cid = (idx % 8) + 1
                col = _COLOR_ID_TO_RGB[cid]
                r, g, b = col.r, col.g, col.b
            entry[rgb_ofs] = cid
            entry[rgb_ofs + 1] = r
            entry[rgb_ofs + 2] = g
            entry[rgb_ofs + 3] = b

        entries.append(bytes(entry))

    header_len = 20
    body = b"".join(entries)
    total_len = header_len + len(body)
    header = struct.pack(
        ">4s3IHH",
        b"PCO2",
        header_len,
        total_len,
        1 if is_hot else 0,
        _clamp_u16(len(entries)),
        0,
    )
    return header + body


def _pack_pmai_container(sections: list[bytes]) -> bytes:
    header_len = 28
    body = b"".join(sections)
    file_len = header_len + len(body)
    header = struct.pack(
        ">4s3I12s",
        b"PMAI",
        header_len,
        file_len,
        0,
        b"\x00" * 12,
    )
    return header + body


def build_usbanlz_files(
    pdb_file_path: str,
    track: Track,
    options: ConversionOptions,
) -> tuple[bytes, bytes, bytes]:
    """Build valid Big-Endian PMAI ANLZxxxx.DAT, ANLZxxxx.EXT, and ANLZxxxx.2EX byte payloads."""
    ppth = _pack_ppth(pdb_file_path)

    dur_sec = (track.duration_ms / 1000.0) if (track.duration_ms and track.duration_ms > 0) else 180.0
    detail_cols = max(150, min(540000, int(round(max(1.0, dur_sec) * 150.0))))

    pqtz_entries: list[tuple[int, int, int]] = []
    if options.include_beatgrids:
        pqtz_entries = _expand_beatgrid_for_pqtz(
            track.beatgrid,
            track.bpm,
            track.duration_ms,
        )

    hot_cues, mem_cues = _split_cues_for_anlz(track.cues)
    pcob_hot = _pack_pcob(hot_cues, is_hot=True)
    pcob_mem = _pack_pcob(mem_cues, is_hot=False)
    pco2_hot = _pack_pco2(hot_cues, is_hot=True, include_colors=options.include_colors)
    pco2_mem = _pack_pco2(mem_cues, is_hot=False, include_colors=options.include_colors)

    wf_rgb = _extract_track_waveform_rgb(track)
    if wf_rgb is not None:
        pwav_400 = _encode_pwav_400(wf_rgb)
        pwv2_100 = _encode_pwv2_100(pwav_400)
        pwv3_body: Optional[bytes] = _encode_pwv3_body(wf_rgb, detail_cols)
        pwv4_body = _encode_pwv4_body(wf_rgb)
        pwv5_body: Optional[bytes] = _encode_pwv5_body(wf_rgb, detail_cols)
        pwv6_body = _encode_pwv6_body(wf_rgb)
        pwv7_body: Optional[bytes] = _encode_pwv7_body(wf_rgb, detail_cols)
    else:
        pwav_400 = _DEFAULT_MONO_PREVIEW_400
        pwv2_100 = _DEFAULT_MONO_TINY_100
        pwv3_body = None
        pwv4_body = _DEFAULT_PWV4_BODY
        pwv5_body = None
        pwv6_body = _DEFAULT_PWV6_BODY
        pwv7_body = None

    # .DAT: PPTH, PVBR, PQTZ, PWAV, PWV2, PCOB(hot), PCOB(mem)
    dat_sections: list[bytes] = [
        ppth,
        _pack_pvbr(int(track.file_size or 0)),
    ]
    if pqtz_entries:
        dat_sections.append(_pack_pqtz(pqtz_entries))
    dat_sections.extend([_pack_pwav(pwav_400), _pack_pwv2(pwv2_100), pcob_hot, pcob_mem])

    # .EXT: PPTH, PWV3, PCOB(hot), PCOB(mem), PCO2(hot), PCO2(mem), [PQT2], PWV5, PWV4
    ext_sections: list[bytes] = [
        ppth,
        _pack_pwv3(detail_cols, pwv3_body),
        pcob_hot,
        pcob_mem,
        pco2_hot,
        pco2_mem,
    ]
    if pqtz_entries:
        ext_sections.append(_pack_pqt2(pqtz_entries))
    ext_sections.extend([_pack_pwv5(detail_cols, pwv5_body), _pack_pwv4(pwv4_body)])

    # .2EX: PPTH, PWV7, PWV6, PWVC
    two_ex_sections: list[bytes] = [
        ppth,
        _pack_pwv7(detail_cols, pwv7_body),
        _pack_pwv6(pwv6_body),
        _pack_pwvc(),
    ]

    return (
        _pack_pmai_container(dat_sections),
        _pack_pmai_container(ext_sections),
        _pack_pmai_container(two_ex_sections),
    )


def parse_usbanlz_file(data: bytes) -> dict[str, Any]:
    """Parse a Big-Endian PMAI ANLZxxxx.DAT, .EXT, or .2EX file."""
    if len(data) < 28 or data[:4] != b"PMAI":
        raise ValueError("Invalid USBANLZ file: missing PMAI header")
    header_len, file_len = struct.unpack_from(">II", data, 4)
    limit = min(len(data), file_len) if file_len >= header_len else len(data)

    ppth_path = ""
    pqtz_entries: list[tuple[int, int, int]] = []
    pcob_map: dict[tuple[int, int], CuePoint] = {}
    pco2_map: dict[tuple[int, int], CuePoint] = {}
    waveform_pwav_rgb: Optional[bytes] = None
    waveform_pwv4_rgb: Optional[bytes] = None
    waveform_pwv6_rgb: Optional[bytes] = None

    offset = header_len
    while offset + 12 <= limit:
        tag = data[offset : offset + 4]
        sec_hdr_len, sec_total_len = struct.unpack_from(">II", data, offset + 4)
        if sec_total_len < 12 or offset + sec_total_len > limit:
            break
        sec_end = offset + sec_total_len

        if tag == b"PPTH" and sec_hdr_len >= 16 and offset + 16 <= sec_end:
            path_len = struct.unpack_from(">I", data, offset + 12)[0]
            raw_path = data[offset + sec_hdr_len : min(sec_end, offset + sec_hdr_len + path_len)]
            if len(raw_path) % 2 == 1:
                raw_path = raw_path[:-1]
            ppth_path = raw_path.decode("utf-16-be", errors="replace").rstrip("\x00")

        elif tag == b"PQTZ" and offset + 24 <= sec_end:
            num_entries = struct.unpack_from(">I", data, offset + 20)[0]
            pos = offset + sec_hdr_len
            for _ in range(num_entries):
                if pos + 8 > sec_end:
                    break
                b_num, tempo_c, t_ms = struct.unpack_from(">HHI", data, pos)
                pqtz_entries.append((b_num, tempo_c, t_ms))
                pos += 8

        elif tag == b"PCOB" and offset + 24 <= sec_end:
            cue_list_type, _, num_cues = struct.unpack_from(">IHH", data, offset + 12)
            pos = offset + sec_hdr_len
            for _ in range(num_cues):
                if pos + 12 > sec_end or data[pos : pos + 4] != b"PCPT":
                    break
                _, entry_len = struct.unpack_from(">II", data, pos + 4)
                if entry_len < 40 or pos + entry_len > sec_end:
                    break
                hot_cue, status = struct.unpack_from(">II", data, pos + 12)
                cue_type_code = data[pos + 28]
                time_ms, loop_time_ms = struct.unpack_from(">II", data, pos + 32)
                if status != 0:
                    slot = (hot_cue - 1) if hot_cue > 0 else None
                    is_loop = (
                        cue_type_code == 2
                        and loop_time_ms != 0xFFFFFFFF
                        and loop_time_ms > time_ms
                    )
                    if is_loop:
                        cue = CuePoint(
                            position_ms=float(time_ms),
                            cue_type=CueType.LOOP,
                            slot=slot,
                            end_ms=float(loop_time_ms),
                            active_loop=(status == 4),
                        )
                    elif hot_cue > 0 or cue_list_type == 1:
                        cue = CuePoint(
                            position_ms=float(time_ms),
                            cue_type=CueType.HOT_CUE,
                            slot=slot if slot is not None else 0,
                            active_loop=(status == 4),
                        )
                    else:
                        cue = CuePoint(
                            position_ms=float(time_ms),
                            cue_type=CueType.MEMORY_CUE,
                            slot=None,
                            active_loop=(status == 4),
                        )
                    pcob_map[(hot_cue, time_ms)] = cue
                pos += entry_len

        elif tag == b"PCO2" and offset + 20 <= sec_end:
            cue_list_type, num_cues = struct.unpack_from(">IH", data, offset + 12)
            pos = offset + sec_hdr_len
            for _ in range(num_cues):
                if pos + 40 > sec_end or data[pos : pos + 4] != b"PCP2":
                    break
                _, entry_len = struct.unpack_from(">II", data, pos + 4)
                if entry_len < 40 or pos + entry_len > sec_end:
                    break
                entry_end = pos + entry_len
                hot_cue = struct.unpack_from(">I", data, pos + 12)[0]
                cue_type_code = data[pos + 16]
                time_ms, loop_time_ms = struct.unpack_from(">II", data, pos + 20)
                color_id = data[pos + 28]

                cue_name = ""
                cue_color: Optional[RGBColor] = None
                if entry_len > 43 and pos + 44 <= entry_end:
                    len_comment = struct.unpack_from(">I", data, pos + 40)[0]
                    comment_start = pos + 44
                    comment_end = min(entry_end, comment_start + len_comment)
                    if len_comment > 0 and comment_start < comment_end:
                        raw_comment = data[comment_start:comment_end]
                        if len(raw_comment) % 2 == 1:
                            raw_comment = raw_comment[:-1]
                        cue_name = raw_comment.decode("utf-16-be", errors="replace").rstrip("\x00")
                    if comment_end + 4 <= entry_end and hot_cue > 0:
                        color_code, r, g, b = struct.unpack_from(">4B", data, comment_end)
                        if r != 0 or g != 0 or b != 0:
                            cue_color = RGBColor(r, g, b)
                        elif color_code in _COLOR_ID_TO_RGB:
                            cue_color = copy.deepcopy(_COLOR_ID_TO_RGB[color_code])

                if cue_color is None and color_id in _COLOR_ID_TO_RGB:
                    cue_color = copy.deepcopy(_COLOR_ID_TO_RGB[color_id])

                slot = (hot_cue - 1) if hot_cue > 0 else None
                is_loop = (
                    cue_type_code == 2
                    and loop_time_ms != 0xFFFFFFFF
                    and loop_time_ms > time_ms
                )
                if is_loop:
                    cue = CuePoint(
                        position_ms=float(time_ms),
                        cue_type=CueType.LOOP,
                        slot=slot,
                        end_ms=float(loop_time_ms),
                        name=cue_name,
                        color=cue_color,
                    )
                elif hot_cue > 0 or cue_list_type == 1:
                    cue = CuePoint(
                        position_ms=float(time_ms),
                        cue_type=CueType.HOT_CUE,
                        slot=slot if slot is not None else 0,
                        name=cue_name,
                        color=cue_color,
                    )
                else:
                    cue = CuePoint(
                        position_ms=float(time_ms),
                        cue_type=CueType.MEMORY_CUE,
                        slot=None,
                        name=cue_name,
                        color=cue_color,
                    )
                pco2_map[(hot_cue, time_ms)] = cue
                pos = entry_end

        elif tag == b"PWAV" and offset + 20 <= sec_end:
            len_data = struct.unpack_from(">I", data, offset + 12)[0]
            body = data[offset + sec_hdr_len : min(sec_end, offset + sec_hdr_len + len_data)]
            if body:
                out_rgb = bytearray(len(body) * 3)
                for i, byte_val in enumerate(body):
                    h5 = byte_val & 0x1F
                    amp = min(255, (h5 * 255) // 31)
                    white = (byte_val >> 5) & 0x07
                    ofs = i * 3
                    out_rgb[ofs] = amp
                    out_rgb[ofs + 1] = (amp * 3) // 4
                    out_rgb[ofs + 2] = min(255, (amp * white) // 7)
                waveform_pwav_rgb = bytes(out_rgb)

        elif tag == b"PWV4" and offset + 24 <= sec_end:
            eb, cnt = struct.unpack_from(">II", data, offset + 12)
            if eb == 6 and cnt > 0:
                pos = offset + sec_hdr_len
                max_cnt = min(cnt, (sec_end - pos) // 6)
                out_rgb = bytearray(max_cnt * 3)
                for i in range(max_cnt):
                    so = pos + i * 6
                    do = i * 3
                    out_rgb[do] = min(255, (data[so + 3] * 255) // 127)
                    out_rgb[do + 1] = min(255, (data[so + 4] * 255) // 127)
                    out_rgb[do + 2] = min(255, (data[so + 5] * 255) // 127)
                waveform_pwv4_rgb = bytes(out_rgb)

        elif tag == b"PWV6" and offset + 20 <= sec_end:
            eb, cnt = struct.unpack_from(">II", data, offset + 12)
            if eb == 3 and cnt > 0:
                pos = offset + sec_hdr_len
                max_cnt = min(cnt, (sec_end - pos) // 3)
                out_rgb = bytearray(max_cnt * 3)
                for i in range(max_cnt):
                    so = pos + i * 3
                    do = i * 3
                    out_rgb[do] = min(255, (data[so] * 255) // 72)
                    out_rgb[do + 1] = min(255, (data[so + 1] * 255) // 72)
                    out_rgb[do + 2] = min(255, (data[so + 2] * 255) // 72)
                waveform_pwv6_rgb = bytes(out_rgb)

        offset = sec_end

    # Merge PCO2 (names/colors) with PCOB (active_loop / fallback)
    merged_cues: list[CuePoint] = []
    for key, cue in pco2_map.items():
        if key in pcob_map and pcob_map[key].active_loop:
            cue.active_loop = True
        merged_cues.append(cue)
    for key, cue in pcob_map.items():
        if key not in pco2_map:
            merged_cues.append(cue)

    return {
        "ppth": ppth_path,
        "beatgrid": _collapse_pqtz_entries(pqtz_entries),
        "cues": merged_cues,
        "waveform_pwav_rgb": waveform_pwav_rgb,
        "waveform_pwv4_rgb": waveform_pwv4_rgb,
        "waveform_pwv6_rgb": waveform_pwv6_rgb,
    }


# ---------------------------------------------------------------------------
# Pioneer *SETTING.DAT Writer & CRC-16/XMODEM Validator
# ---------------------------------------------------------------------------

SETTING_FILENAMES: tuple[str, ...] = (
    "DEVSETTING.DAT",
    "DJMMYSETTING.DAT",
    "MYSETTING.DAT",
    "MYSETTING2.DAT",
)

_SETTING_SPECS: dict[str, tuple[int, bool]] = {
    "DEVSETTING.DAT": (32, False),
    "DJMMYSETTING.DAT": (52, True),
    "MYSETTING.DAT": (40, False),
    "MYSETTING2.DAT": (40, False),
}


def validate_settings_dat_bytes(file_name: str, data: bytes) -> bool:
    """Validate Pioneer *SETTING.DAT length, header signature (0x60), and CRC-16/XMODEM."""
    spec = _SETTING_SPECS.get(file_name)
    if spec is None or not data or len(data) < 108:
        return False
    expected_len, crc_from_zero = spec
    if len(data) != 104 + expected_len + 4:
        return False
    if struct.unpack_from("<I", data, 0)[0] != 0x60:
        return False
    if struct.unpack_from("<I", data, 100)[0] != expected_len:
        return False
    crc_start = 0 if crc_from_zero else 104
    crc_len = (len(data) - 4) - crc_start
    expected_crc = crc16_xmodem(data, crc_start, crc_len)
    actual_crc, trailing_zero = struct.unpack_from("<HH", data, len(data) - 4)
    return expected_crc == actual_crc and trailing_zero == 0


def _wrap_setting_file(brand: str, payload: bytes, crc_from_zero: bool) -> bytes:
    buf = bytearray(104 + len(payload) + 4)
    struct.pack_into("<I", buf, 0, 0x60)
    for ofs, text in ((4, brand), (36, "rekordbox"), (68, "6.6.1")):
        raw = text.encode("ascii")[:31]
        buf[ofs : ofs + len(raw)] = raw
    struct.pack_into("<I", buf, 100, len(payload))
    buf[104 : 104 + len(payload)] = payload
    crc_start = 0 if crc_from_zero else 104
    crc_len = (len(buf) - 4) - crc_start
    crc = crc16_xmodem(bytes(buf), crc_start, crc_len)
    struct.pack_into("<HH", buf, len(buf) - 4, crc, 0)
    return bytes(buf)


def build_setting_dat_file(file_name: str) -> bytes:
    """Build a valid Pioneer *SETTING.DAT file with CRC-16/XMODEM checksum."""
    if file_name == "DEVSETTING.DAT":
        p = bytearray(32)
        p[0:9] = bytes((0x78, 0x56, 0x34, 0x12, 0x01, 0x00, 0x00, 0x00, 0x01))
        p[9:14] = bytes((0x01, 0x01, 0x01, 0x01, 0x01))
        return _wrap_setting_file("PIONEER DJ", bytes(p), crc_from_zero=False)

    if file_name == "DJMMYSETTING.DAT":
        p = bytearray(52)
        p[0:12] = bytes((0x78, 0x56, 0x34, 0x12, 0x01, 0x00, 0x00, 0x00, 0x20, 0x00, 0x00, 0x00))
        p[12:25] = bytes((0x81, 0x82, 0x80, 0x80, 0x81, 0x81, 0x80, 0x81, 0x80, 0x80, 0x85, 0x82, 0x80))
        return _wrap_setting_file("PioneerDJ", bytes(p), crc_from_zero=True)

    if file_name == "MYSETTING.DAT":
        p = bytearray(40)
        p[0:8] = bytes((0x78, 0x56, 0x34, 0x12, 0x02, 0x00, 0x00, 0x00))
        p[8] = 0x81
        p[9] = 0x83
        p[10] = 0x81
        p[11] = 0x88
        p[12] = 0x81
        p[13] = 0x01
        p[14] = 0x82
        p[15] = 0x81
        p[16] = 0x81
        p[17:20] = bytes((0x01, 0x01, 0x01))
        p[20] = 0x82
        p[21] = 0x80
        p[22] = 0x80
        p[23] = 0x81
        p[24] = 0x80
        p[25] = 0x81
        p[26] = 0x80
        p[29] = 0x81
        p[32] = 0x81
        p[33] = 0x81
        p[34] = 0x81
        p[35] = 0x80
        p[36] = 0x81
        p[37] = 0x80
        return _wrap_setting_file("PIONEER", bytes(p), crc_from_zero=False)

    if file_name == "MYSETTING2.DAT":
        p = bytearray(40)
        p[0] = 0x81
        p[1] = 0x80
        p[2] = 0x83
        p[3] = 0x83
        p[4] = 0x81
        p[10] = 0x80
        p[11] = 0x81
        p[12] = 0x85
        return _wrap_setting_file("PIONEER", bytes(p), crc_from_zero=False)

    raise ValueError(f"Unknown setting file: {file_name}")


def build_devsetting_dat() -> bytes:
    """Build a valid Pioneer DEVSETTING.DAT payload."""
    return build_setting_dat_file("DEVSETTING.DAT")


def write_settings_dat_files(pioneer_dir: Path, preserve_existing: bool = True) -> None:
    """Write all 4 Pioneer *SETTING.DAT files, preserving valid existing ones."""
    pioneer_dir.mkdir(parents=True, exist_ok=True)
    for name in SETTING_FILENAMES:
        dst = pioneer_dir / name
        if preserve_existing and dst.is_file():
            try:
                existing = dst.read_bytes()
                if validate_settings_dat_bytes(name, existing):
                    continue
            except OSError:
                pass
        dst.write_bytes(build_setting_dat_file(name))


# ---------------------------------------------------------------------------
# Built-in Rekordbox USB Structural Validator (ported from RekordboxAdapter.cs)
# ---------------------------------------------------------------------------


def _validate_pdb_structure(pdb_bytes: bytes, is_extended: bool, errors: list[str]) -> None:
    db_name = "exportExt.pdb" if is_extended else "export.pdb"
    expected_tables = PDB_EXTENDED_TABLE_COUNT if is_extended else PDB_STANDARD_TABLE_COUNT
    if len(pdb_bytes) < PDB_PAGE_SIZE:
        errors.append(f"{db_name} is shorter than {PDB_PAGE_SIZE} bytes.")
        return

    _, page_size, num_tables, next_unused_page, _, _, _ = struct.unpack_from("<7I", pdb_bytes, 0)
    if page_size < 512 or (page_size & (page_size - 1)) != 0:
        errors.append(f"{db_name} has invalid page size {page_size}.")
        return
    if num_tables != expected_tables:
        errors.append(f"{db_name} has {num_tables} tables; expected {expected_tables}.")
        return

    all_owned_pages: set[int] = set()
    used_candidates: set[int] = set()
    table_ptrs = [struct.unpack_from("<4I", pdb_bytes, 0x1C + t * 16) for t in range(num_tables)]

    for slot_idx, (tbl_type, empty_cand, first_page, last_page) in enumerate(table_ptrs):
        if tbl_type != slot_idx:
            errors.append(f"{db_name} table directory slot {slot_idx} has code {tbl_type}.")
        if empty_cand == 0 or empty_cand >= PDB_NO_PAGE:
            errors.append(f"{db_name} table {tbl_type} has invalid empty_candidate {empty_cand}.")
        else:
            if empty_cand in used_candidates:
                errors.append(f"{db_name} table {tbl_type} shares empty_candidate page {empty_cand}.")
            used_candidates.add(empty_cand)
            if next_unused_page <= empty_cand:
                errors.append(
                    f"{db_name} next_unused_page ({next_unused_page}) must exceed empty_candidate ({empty_cand}) of table {tbl_type}."
                )

        visited: set[int] = set()
        cur = first_page
        while cur != 0 and cur != PDB_NO_PAGE:
            if cur in visited:
                errors.append(f"{db_name} table {tbl_type} page cycle at {cur}.")
                break
            visited.add(cur)
            if cur in all_owned_pages:
                errors.append(f"{db_name} table {tbl_type} references shared page {cur}.")
            all_owned_pages.add(cur)

            p_ofs = cur * page_size
            if p_ofs < 0 or p_ofs + page_size > len(pdb_bytes):
                errors.append(f"{db_name} table {tbl_type} page {cur} out of file bounds.")
                break
            next_p = struct.unpack_from("<I", pdb_bytes, p_ofs + 0x0C)[0]
            flags = pdb_bytes[p_ofs + 0x1B]
            if (flags & 0x40) == 0:
                b0, b1 = pdb_bytes[p_ofs + 0x18], pdb_bytes[p_ofs + 0x19]
                allocated = b0 | ((b1 & 0x1F) << 8)
                used_size = struct.unpack_from("<H", pdb_bytes, p_ofs + 0x1E)[0]
                footer_size = 0 if allocated == 0 else (allocated + 2 * ((allocated + 15) // 16)) * 2
                if PDB_DATA_HEADER_SIZE + used_size + footer_size > page_size:
                    errors.append(f"{db_name} table {tbl_type} page {cur} heap overlaps footer.")
                if not is_extended and tbl_type == TABLE_TRACKS and allocated > 0:
                    sorted_offsets: list[int] = []
                    num_groups = (allocated + 15) // 16
                    cursor = p_ofs + page_size - footer_size
                    for g in range(num_groups - 1, -1, -1):
                        sc = min(16, allocated - g * 16)
                        presence = struct.unpack_from("<H", pdb_bytes, cursor + sc * 2)[0]
                        for s in range(sc):
                            h = struct.unpack_from("<H", pdb_bytes, cursor + (sc - 1 - s) * 2)[0]
                            if (h & 3) != 0:
                                errors.append(f"PDB track row heap offset 0x{h:X} on page {cur} is not 4-byte aligned.")
                            if presence & (1 << s):
                                sorted_offsets.append(h)
                        cursor += (sc + 2) * 2
                    sorted_offsets.sort()
                    for s_idx, h_val in enumerate(sorted_offsets):
                        next_end = sorted_offsets[s_idx + 1] if s_idx + 1 < len(sorted_offsets) else used_size
                        slot_bytes = next_end - h_val
                        if slot_bytes < PDB_MIN_TRACK_ROW_SIZE:
                            errors.append(
                                f"PDB track row on page {cur} has allocated size {slot_bytes} < {PDB_MIN_TRACK_ROW_SIZE}."
                            )
            else:
                idx_data_page = struct.unpack_from("<I", pdb_bytes, p_ofs + 0x2C)[0]
                if cur == last_page and idx_data_page != PDB_NO_PAGE:
                    errors.append(f"{db_name} empty table {tbl_type} IndexPage data_page must be NoPage.")
                elif cur != last_page and next_p != idx_data_page:
                    errors.append(f"{db_name} table {tbl_type} IndexPage next_page ({next_p}) mismatches data_page ({idx_data_page}).")

            if cur == last_page:
                if next_p != empty_cand:
                    errors.append(
                        f"{db_name} table {tbl_type} last_page {cur} next_page ({next_p}) != empty_candidate ({empty_cand})."
                    )
                break
            cur = next_p

    for tbl_type, empty_cand, _, _ in table_ptrs:
        if empty_cand in all_owned_pages:
            errors.append(f"{db_name} table {tbl_type} empty_candidate ({empty_cand}) collides with an occupied page.")


def validate_rekordbox_usb(usb_root_or_path: str) -> list[str]:
    """Validate a Rekordbox USB directory against Pioneer DeviceSQL, USBANLZ, and Settings rules."""
    usb_root, pioneer_dir, pdb_path, _, anlz_root = _resolve_usb_paths(usb_root_or_path)
    ext_pdb_path = pioneer_dir / "rekordbox" / "exportExt.pdb"
    errors: list[str] = []

    if not pdb_path.is_file():
        errors.append(f"Missing export.pdb at {pdb_path}")
        return errors

    pdb_bytes = pdb_path.read_bytes()
    _validate_pdb_structure(pdb_bytes, is_extended=False, errors=errors)
    parsed = parse_export_pdb(pdb_bytes)

    track_ids = {t["id"] for t in parsed["tracks"]}
    seen_anlz: set[str] = set()
    for tr in parsed["tracks"]:
        fp = tr["file_path"]
        ap = tr["analyze_path"]
        if not fp or not fp.startswith("/"):
            errors.append(f"Track ID {tr['id']} has invalid FilePath {fp!r}")
        if ap:
            if ap in seen_anlz:
                errors.append(f"Track ID {tr['id']} duplicates analyze_path {ap!r}")
            seen_anlz.add(ap)
            expected_prefix = "/PIONEER/USBANLZ/" + compute_anlz_subdir(fp) + "/"
            if not ap.startswith(expected_prefix):
                errors.append(f"Track ID {tr['id']} analyze_path {ap!r} mismatches rolling hash prefix {expected_prefix!r}")
            dat_file = Path(_from_pdb_file_path(ap, usb_root))
            for ext in (".DAT", ".EXT", ".2EX"):
                cand = dat_file.with_suffix(ext)
                if not cand.is_file():
                    errors.append(f"Missing {cand.name} for track {fp!r} at {cand.parent}")

    for pe in parsed["playlist_entries"]:
        if pe["entry_index"] < 1:
            errors.append(f"PlaylistEntry in playlist {pe['playlist_id']} has non-1-based entry_index {pe['entry_index']}.")
        if pe["track_id"] not in track_ids:
            errors.append(f"PlaylistEntry in playlist {pe['playlist_id']} references missing TrackId {pe['track_id']}.")

    if not ext_pdb_path.is_file():
        errors.append(f"Missing exportExt.pdb at {ext_pdb_path}")
    else:
        _validate_pdb_structure(ext_pdb_path.read_bytes(), is_extended=True, errors=errors)

    for name in SETTING_FILENAMES:
        sp = pioneer_dir / name
        if not sp.is_file():
            errors.append(f"Missing settings file: {name}")
        elif not validate_settings_dat_bytes(name, sp.read_bytes()):
            errors.append(f"Invalid *SETTING.DAT CRC/format: {name}")

    return errors


# ---------------------------------------------------------------------------
# USB path resolution helpers
# ---------------------------------------------------------------------------


def _resolve_usb_paths(path_str: str) -> tuple[Path, Path, Path, Path, Path]:
    """Return (usb_root, pioneer_dir, pdb_path, xml_path, anlz_root)."""
    p = Path(path_str)
    low_name = p.name.lower()
    if low_name in ("export.pdb", "exportext.pdb", "rekordbox.xml"):
        if p.parent.name.lower() == "rekordbox" and p.parent.parent.name.upper() == "PIONEER":
            usb_root = p.parent.parent.parent
            pioneer_dir = p.parent.parent
        else:
            usb_root = p.parent
            pioneer_dir = p.parent / "PIONEER"
        pdb_path = p if low_name == "export.pdb" else (pioneer_dir / "rekordbox" / "export.pdb")
        xml_path = p if low_name == "rekordbox.xml" else (pioneer_dir / "rekordbox" / "rekordbox.xml")
        anlz_root = pioneer_dir / "USBANLZ"
        return (usb_root, pioneer_dir, pdb_path, xml_path, anlz_root)

    if low_name == "rekordbox" and p.parent.name.upper() == "PIONEER":
        usb_root = p.parent.parent
    elif p.name.upper() == "PIONEER":
        usb_root = p.parent
    else:
        usb_root = p

    pioneer_dir = usb_root / "PIONEER"
    pdb_path = pioneer_dir / "rekordbox" / "export.pdb"
    xml_path = pioneer_dir / "rekordbox" / "rekordbox.xml"
    anlz_root = pioneer_dir / "USBANLZ"
    return (usb_root, pioneer_dir, pdb_path, xml_path, anlz_root)


_HOST_POSIX_PREFIXES: tuple[str, ...] = (
    "/home/",
    "/users/",
    "/root/",
    "/tmp/",
    "/var/",
    "/private/",
    "/applications/",
    "/library/",
    "/system/",
    "/opt/",
    "/srv/",
    "/media/",
    "/run/media/",
    "/mnt/",
    "/volumes/",
)


def _to_pdb_file_path(file_path: str, usb_root: Path) -> str:
    """Convert track.file_path to a USB-relative /Contents/... path when inside usb_root."""
    if not file_path:
        return ""
    raw = file_uri_to_path(file_path) if file_path.lower().startswith("file://") else file_path
    norm_slash = raw.replace("\\", "/")
    root_str = str(usb_root)
    root_is_posix = is_posix_abs_path(root_str)
    file_is_posix = is_posix_abs_path(raw)

    if file_is_posix and root_is_posix:
        posix_file = posixpath.normpath(raw)
        posix_root = posixpath.normpath(root_str)
        if posix_file == posix_root:
            return "/"
        prefix = posix_root.rstrip("/") + "/"
        if posix_file.startswith(prefix):
            return "/" + posix_file[len(prefix) :].lstrip("/")
        return posix_file

    if file_is_posix and not root_is_posix:
        return posixpath.normpath(raw)

    if root_is_posix and not file_is_posix:
        return norm_slash

    abs_file = os.path.abspath(raw)
    abs_root = os.path.abspath(root_str)
    try:
        common = os.path.commonpath([os.path.normcase(abs_file), os.path.normcase(abs_root)])
    except ValueError:
        return norm_slash

    rel = os.path.relpath(abs_file, start=abs_root).replace("\\", "/")
    if common == os.path.normcase(abs_root) and not rel.startswith(".."):
        return "/" + rel.lstrip("/")
    return rel


def _from_pdb_file_path(stored_path: str, usb_root: Path) -> str:
    """Resolve a stored export.pdb file_path against usb_root (Windows or POSIX)."""
    if not stored_path:
        return ""
    norm = stored_path.replace("\\", "/")
    root_str = str(usb_root)
    root_is_posix = is_posix_abs_path(root_str)

    if norm.startswith("/") and not norm.startswith("//"):
        low = norm.lower()
        parts = [seg for seg in norm.lstrip("/").split("/") if seg]
        if root_is_posix:
            joined = (
                posixpath.normpath(posixpath.join(root_str, *parts))
                if parts
                else posixpath.normpath(root_str)
            )
        else:
            joined = os.path.normpath(str(usb_root.joinpath(*parts))) if parts else os.path.normpath(root_str)

        if low.startswith(("/contents/", "/pioneer/")):
            return joined
        try:
            if os.path.exists(joined):
                return joined
        except OSError:
            pass
        if low.startswith(_HOST_POSIX_PREFIXES):
            return posixpath.normpath(norm)
        return joined

    if is_unc_path(norm) or is_windows_drive_path(norm):
        if norm.startswith("//"):
            return "\\\\" + norm.lstrip("/").replace("/", "\\")
        if is_windows_drive_path(norm):
            return norm.replace("/", "\\")
        return os.path.normpath(norm)

    if root_is_posix:
        return posixpath.normpath(posixpath.join(root_str, norm))
    return os.path.normpath(os.path.join(root_str, norm))


def _anlz_rel_path_for(pdb_file_path: str, slot_index: int = 0) -> tuple[str, str, str]:
    """Return (anlz_pdb_path, subdir_posix, stem) using Pioneer's exact UTF-16 rolling hash."""
    subdir = compute_anlz_subdir(pdb_file_path)
    stem = f"ANLZ{slot_index:04d}"
    return (f"/PIONEER/USBANLZ/{subdir}/{stem}.DAT", subdir, stem)


# ---------------------------------------------------------------------------
# RekordboxUSBAdapter
# ---------------------------------------------------------------------------


class RekordboxUSBAdapter(BaseAdapter):
    """Read/write adapter for Pioneer/AlphaTheta Rekordbox CDJ/XDJ USB drives."""

    format_id = FormatId.REKORDBOX_USB
    display_name = "Rekordbox USB (CDJ/XDJ)"
    description = "Pioneer / AlphaTheta Rekordbox CDJ/XDJ USB (DeviceSQL export.pdb + USBANLZ)"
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
        default_extension="",
        is_directory_target=True,
    )

    def detect_default_paths(self) -> list[str]:
        """Scan mounted volumes (Windows drives, Linux mounts, macOS /Volumes) for Rekordbox USB roots."""
        from djcu2.adapters import base as _adapter_base
        from djcu2.core import platform_paths

        volumes: list[Path] = list(platform_paths.iter_mounted_volumes())
        if _adapter_base.is_macos_platform() or _adapter_base.DEFAULT_VOLUMES_ROOT != Path("/Volumes"):
            volumes.extend(_adapter_base.iter_macos_volumes())

        found: list[Path] = []
        for vol_root in volumes:
            pdb_cand = vol_root / "PIONEER" / "rekordbox" / "export.pdb"
            xml_cand = vol_root / "PIONEER" / "rekordbox" / "rekordbox.xml"
            try:
                if pdb_cand.is_file() or xml_cand.is_file():
                    found.append(vol_root)
            except OSError:
                continue
        return dedup_paths(found)

    def read(self, source_path: str) -> Library:
        """Strictly read-only load of Rekordbox USB (export.pdb + USBANLZ, or XML fallback)."""
        usb_root, _, pdb_path, xml_path, _ = _resolve_usb_paths(source_path)

        if not pdb_path.is_file():
            if xml_path.is_file():
                xml_lib = RekordboxXMLAdapter().read(str(xml_path))
                xml_lib.source_format = FormatId.REKORDBOX_USB
                xml_lib.source_path = str(source_path)
                for tr in xml_lib.tracks.values():
                    if tr.file_path and tr.file_path.replace("\\", "/").startswith("/Contents/"):
                        tr.file_path = _from_pdb_file_path(
                            tr.file_path.replace("\\", "/"), usb_root
                        )
                return xml_lib
            raise FileNotFoundError(
                f"Rekordbox USB database not found: {pdb_path} (and no fallback {xml_path})"
            )

        parsed = parse_export_pdb(pdb_path.read_bytes())
        genres = parsed["genres"]
        artists = parsed["artists"]
        albums = parsed["albums"]
        labels = parsed["labels"]
        keys = parsed["keys"]
        colors = parsed["colors"]

        lib = Library(
            source_format=FormatId.REKORDBOX_USB,
            source_path=str(source_path),
            metadata={"pdb_path": str(pdb_path), "usb_root": str(usb_root)},
        )

        pdb_id_to_tid: dict[int, str] = {}
        for row in parsed["tracks"]:
            pdb_id = int(row["id"])
            tid = str(pdb_id)
            while tid in lib.tracks:
                tid = f"{tid}_dup"
            pdb_id_to_tid[pdb_id] = tid

            stored_file_path = row["file_path"] or ""
            resolved_path = _from_pdb_file_path(stored_file_path, usb_root)
            if not resolved_path and row["filename"]:
                resolved_path = os.path.normpath(str(usb_root / row["filename"]))

            bpm_val = round(row["tempo_centi"] / 100.0, 2) if row["tempo_centi"] else None
            duration_ms = float(row["duration_sec"]) * 1000.0 if row["duration_sec"] else None
            raw_key = keys.get(row["key_id"], "")
            musical_key = normalize_key(raw_key, "camelot") or raw_key if raw_key else ""
            track_color = copy.deepcopy(colors.get(row["color_id"])) if row["color_id"] in colors else None

            cues: list[CuePoint] = []
            beatgrid = BeatGrid()
            wf_overview_rgb: Optional[bytes] = None
            analyze_rel = row["analyze_path"] or ""
            if analyze_rel:
                dat_path = Path(_from_pdb_file_path(analyze_rel, usb_root))
                ext_path = dat_path.with_suffix(".EXT")
                two_ex_path = dat_path.with_suffix(".2EX")
                dat_info: Optional[dict[str, Any]] = None
                ext_info: Optional[dict[str, Any]] = None
                two_ex_info: Optional[dict[str, Any]] = None

                if dat_path.is_file():
                    try:
                        dat_info = parse_usbanlz_file(dat_path.read_bytes())
                    except Exception as exc:
                        lib.warnings.append(f"Failed to parse {dat_path}: {exc}")
                if ext_path.is_file():
                    try:
                        ext_info = parse_usbanlz_file(ext_path.read_bytes())
                    except Exception as exc:
                        lib.warnings.append(f"Failed to parse {ext_path}: {exc}")
                if two_ex_path.is_file():
                    try:
                        two_ex_info = parse_usbanlz_file(two_ex_path.read_bytes())
                    except Exception as exc:
                        lib.warnings.append(f"Failed to parse {two_ex_path}: {exc}")

                if not dat_path.is_file() and not ext_path.is_file():
                    lib.warnings.append(f"Missing USBANLZ file for track {tid}: {dat_path}")

                if ext_info and ext_info["cues"]:
                    cues = ext_info["cues"]
                elif dat_info and dat_info["cues"]:
                    cues = dat_info["cues"]

                if ext_info and ext_info["beatgrid"].markers:
                    beatgrid = ext_info["beatgrid"]
                elif dat_info and dat_info["beatgrid"].markers:
                    beatgrid = dat_info["beatgrid"]

                if ext_info and ext_info.get("waveform_pwv4_rgb"):
                    wf_overview_rgb = ext_info["waveform_pwv4_rgb"]
                elif two_ex_info and two_ex_info.get("waveform_pwv6_rgb"):
                    wf_overview_rgb = two_ex_info["waveform_pwv6_rgb"]
                elif dat_info and dat_info.get("waveform_pwav_rgb"):
                    wf_overview_rgb = dat_info["waveform_pwav_rgb"]

            if bpm_val is None and beatgrid.primary_bpm is not None:
                bpm_val = beatgrid.primary_bpm

            extra: dict[str, Any] = {}
            if row["mix_name"]:
                extra["mix"] = row["mix_name"]
            if row["disc_number"]:
                extra["disc_number"] = str(row["disc_number"])
            if row.get("isrc"):
                extra["isrc"] = row["isrc"]
            if row.get("lyricist"):
                extra["lyricist"] = row["lyricist"]
            if row.get("release_date"):
                extra["release_date"] = row["release_date"]
            if analyze_rel:
                extra["usbanlz_path"] = analyze_rel
            if wf_overview_rgb:
                extra["waveform_overview_rgb_b64"] = base64.b64encode(wf_overview_rgb).decode("ascii")

            lib.add_track(
                Track(
                    track_id=tid,
                    file_path=resolved_path,
                    title=row["title"],
                    artist=artists.get(row["artist_id"], ""),
                    album=albums.get(row["album_id"], ""),
                    genre=genres.get(row["genre_id"], ""),
                    grouping=row["grouping"],
                    remixer=artists.get(row["remixer_id"], ""),
                    label=labels.get(row["label_id"], ""),
                    composer=artists.get(row["composer_id"], ""),
                    comment=row["comment"],
                    bpm=bpm_val,
                    musical_key=musical_key,
                    duration_ms=duration_ms,
                    sample_rate=row["sample_rate"] or 44100,
                    bitrate=row["bitrate"] or None,
                    file_size=row["file_size"] or None,
                    year=row["year"] or None,
                    track_number=row["track_number"] or None,
                    rating=max(0, min(5, int(row["rating"]))),
                    play_count=max(0, int(row["play_count"])),
                    color=track_color,
                    date_added=row["date_added"] or None,
                    cues=cues,
                    beatgrid=beatgrid,
                    extra=extra,
                )
            )

        self._build_playlist_tree(
            lib,
            parsed["playlist_tree"],
            parsed["playlist_entries"],
            pdb_id_to_tid,
        )
        return lib

    def _build_playlist_tree(
        self,
        lib: Library,
        tree_rows: list[dict[str, Any]],
        entry_rows: list[dict[str, int]],
        pdb_id_to_tid: dict[int, str],
    ) -> None:
        row_by_id: dict[int, dict[str, Any]] = {}
        unique_rows: list[dict[str, Any]] = []
        for row in tree_rows:
            pl_id = int(row["id"])
            if pl_id in row_by_id:
                lib.warnings.append(f"Duplicate playlist ID {pl_id} in export.pdb; ignoring duplicate.")
                continue
            row_by_id[pl_id] = row
            unique_rows.append(row)

        children_by_parent: dict[int, list[dict[str, Any]]] = {}
        for row in unique_rows:
            pl_id = int(row["id"])
            parent_id = int(row["parent_id"])
            if parent_id != 0 and (parent_id == pl_id or parent_id not in row_by_id):
                lib.warnings.append(
                    f"Playlist '{row['name'] or pl_id}' (id={pl_id}) referenced invalid/missing "
                    f"parent {parent_id}; promoted to root."
                )
                parent_id = 0
            children_by_parent.setdefault(parent_id, []).append(row)

        entries_by_pl: dict[int, list[dict[str, int]]] = {}
        for er in entry_rows:
            entries_by_pl.setdefault(int(er["playlist_id"]), []).append(er)

        def _resolved_track_ids(pl_id: int) -> list[str]:
            pl_entries = sorted(
                entries_by_pl.get(pl_id, []),
                key=lambda r: int(r["entry_index"]),
            )
            return [
                pdb_id_to_tid[int(e["track_id"])]
                for e in pl_entries
                if int(e["track_id"]) in pdb_id_to_tid
            ]

        visited_ids: set[int] = set()

        def _build_node(row: dict[str, Any]) -> Optional[PlaylistNode]:
            pl_id = int(row["id"])
            if pl_id in visited_ids:
                return None
            visited_ids.add(pl_id)

            raw_kids = children_by_parent.get(pl_id, [])
            has_kids = len(raw_kids) > 0
            is_folder = bool(row["is_folder"]) or has_kids
            if not bool(row["is_folder"]) and has_kids:
                lib.warnings.append(
                    f"Playlist node '{row['name'] or pl_id}' has child playlists; promoted to folder."
                )

            if is_folder:
                base_name = str(row["name"] or f"Folder {pl_id}")
                kids = sorted(
                    raw_kids,
                    key=lambda r: (int(r["sort_order"]), int(r["id"])),
                )
                child_nodes: list[PlaylistNode] = []
                direct_tids = _resolved_track_ids(pl_id)
                if direct_tids:
                    split_name = f"{base_name} (Tracks)"
                    child_nodes.append(
                        PlaylistNode(
                            name=split_name,
                            is_folder=False,
                            track_ids=direct_tids,
                        )
                    )
                    lib.warnings.append(
                        f"Folder '{base_name}' contained {len(direct_tids)} direct track(s); "
                        f"moved into child playlist '{split_name}'."
                    )
                for k in kids:
                    built = _build_node(k)
                    if built is not None:
                        child_nodes.append(built)
                return PlaylistNode(
                    name=base_name,
                    is_folder=True,
                    children=child_nodes,
                    node_id=str(pl_id),
                )

            return PlaylistNode(
                name=str(row["name"] or f"Playlist {pl_id}"),
                is_folder=False,
                track_ids=_resolved_track_ids(pl_id),
                node_id=str(pl_id),
            )

        top_rows = sorted(
            children_by_parent.get(0, []),
            key=lambda r: (int(r["sort_order"]), int(r["id"])),
        )
        for tr in top_rows:
            built = _build_node(tr)
            if built is not None:
                lib.root_playlist.children.append(built)

        # Recover any disconnected hierarchy cycle nodes safely at root
        for row in unique_rows:
            pl_id = int(row["id"])
            if pl_id not in visited_ids:
                lib.warnings.append(
                    f"Playlist hierarchy cycle detected at '{row['name'] or pl_id}' (id={pl_id}); "
                    "promoted to root."
                )
                built = _build_node(row)
                if built is not None:
                    lib.root_playlist.children.append(built)

    def write(
        self,
        library: Library,
        target_path: str,
        options: ConversionOptions,
    ) -> TargetResult:
        """Write or incrementally merge a Library into Pioneer-compatible Rekordbox USB format."""
        usb_root, pioneer_dir, pdb_path, xml_path, anlz_root = _resolve_usb_paths(target_path)
        prepared = prepare_library_for_conversion(library, options)

        tracks_added = 0
        tracks_updated = 0
        warnings: list[str] = []

        if options.incremental_merge and (pdb_path.is_file() or xml_path.is_file()):
            out_lib: Optional[Library] = None
            try:
                out_lib = self.read(str(usb_root))
            except Exception as exc:
                warnings.append(
                    f"Existing Rekordbox USB could not be read for merge ({exc}); rebuilding cleanly."
                )

            if out_lib is not None:
                existing_by_path = {
                    t.canonical_path_key(): t
                    for t in out_lib.tracks.values()
                    if t.canonical_path_key()
                }
                used_ids = set(out_lib.tracks.keys())
                next_int_id = max([int(i) for i in used_ids if i.isdigit()] + [0]) + 1
                id_remap: dict[str, str] = {}

                for src_tid, src_track in prepared.tracks.items():
                    key = src_track.canonical_path_key()
                    existing_track = existing_by_path.get(key) if key else None
                    if existing_track is not None:
                        _merge_track_into(existing_track, src_track, options)
                        id_remap[src_tid] = existing_track.track_id
                        tracks_updated += 1
                    else:
                        new_track = copy.deepcopy(src_track)
                        if (
                            not new_track.track_id.isdigit()
                            or int(new_track.track_id) <= 0
                            or new_track.track_id in used_ids
                        ):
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
                        prepared.root_playlist.children,
                        id_remap,
                    )
            else:
                out_lib = copy.deepcopy(prepared)
                if not options.include_playlists:
                    out_lib.root_playlist = PlaylistNode(name="ROOT", is_folder=True)
                tracks_added = len(out_lib.tracks)
        else:
            out_lib = copy.deepcopy(prepared)
            if not options.include_playlists:
                out_lib.root_playlist = PlaylistNode(name="ROOT", is_folder=True)
            tracks_added = len(out_lib.tracks)

        if options.include_playlists:
            normalize_playlist_tree_for_rekordbox(
                out_lib.root_playlist,
                valid_tids=set(out_lib.tracks.keys()),
                warnings=warnings,
                deduplicate_tracks=True,
            )

        result = TargetResult(
            target_format=FormatId.REKORDBOX_USB,
            target_path=str(pdb_path),
            success=True,
            tracks_written=len(out_lib.tracks),
            tracks_updated=tracks_updated,
            tracks_added=tracks_added,
            playlists_written=sum(1 for _ in out_lib.root_playlist.iter_playlists())
            if options.include_playlists
            else 0,
            warnings=warnings,
            dry_run=options.dry_run,
        )

        # Build DeviceSQL tables + USBANLZ payloads upfront (also verifies counts for dry_run)
        genre_ids: dict[str, int] = {}
        artist_ids: dict[str, int] = {}
        album_ids: dict[tuple[str, int], int] = {}
        label_ids: dict[str, int] = {}
        key_ids: dict[str, int] = {}
        anlz_subdir_slots: dict[str, int] = {}

        def _get_genre(name: str) -> int:
            if not name:
                return 0
            if name not in genre_ids:
                genre_ids[name] = len(genre_ids) + 1
            return genre_ids[name]

        def _get_artist(name: str) -> int:
            if not name:
                return 0
            if name not in artist_ids:
                artist_ids[name] = len(artist_ids) + 1
            return artist_ids[name]

        def _get_album(name: str, art_id: int) -> int:
            if not name:
                return 0
            key = (name, art_id)
            if key not in album_ids:
                album_ids[key] = len(album_ids) + 1
            return album_ids[key]

        def _get_label(name: str) -> int:
            if not name:
                return 0
            if name not in label_ids:
                label_ids[name] = len(label_ids) + 1
            return label_ids[name]

        def _get_key(name: str) -> int:
            if not name:
                return 0
            if name not in key_ids:
                key_ids[name] = len(key_ids) + 1
            return key_ids[name]

        today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        track_rows: list[bytes] = []
        anlz_writes: list[tuple[Path, Path, Path, bytes, bytes, bytes]] = []
        tid_to_pdb_id: dict[str, int] = {}

        for idx, (tid, track) in enumerate(out_lib.tracks.items(), start=1):
            tid_to_pdb_id[tid] = idx
            pdb_file_path = _to_pdb_file_path(track.file_path, usb_root)
            subdir = compute_anlz_subdir(pdb_file_path or f"/track_{idx}")
            slot_idx = anlz_subdir_slots.get(subdir, 0)
            anlz_subdir_slots[subdir] = slot_idx + 1
            anlz_rel, _, stem = _anlz_rel_path_for(pdb_file_path or f"/track_{idx}", slot_idx)

            art_id = _get_artist(track.artist)
            rem_id = _get_artist(track.remixer)
            comp_id = _get_artist(track.composer)
            alb_id = _get_album(track.album, art_id)
            gen_id = _get_genre(track.genre)
            lbl_id = _get_label(track.label)
            key_str = normalize_key(track.musical_key, options.key_format) if track.musical_key else ""
            key_id = _get_key(key_str or track.musical_key)
            col_id = (
                _nearest_pdb_color_id(nearest_rekordbox_color(track.color))
                if (options.include_colors and track.color is not None)
                else 0
            )

            track_rows.append(
                _pack_track_row(
                    pdb_track_id=idx,
                    track=track,
                    pdb_file_path=pdb_file_path,
                    analyze_path=anlz_rel,
                    artist_id=art_id,
                    remixer_id=rem_id,
                    composer_id=comp_id,
                    album_id=alb_id,
                    genre_id=gen_id,
                    label_id=lbl_id,
                    key_id=key_id,
                    color_id=col_id,
                    options=options,
                    index_shift=((idx - 1) & 0x07FF) << 5,
                    today_str=today_str,
                )
            )

            dat_bytes, ext_bytes, two_ex_bytes = build_usbanlz_files(pdb_file_path, track, options)
            subdir_dir = anlz_root.joinpath(*subdir.split("/"))
            dat_path = subdir_dir / f"{stem}.DAT"
            ext_path = subdir_dir / f"{stem}.EXT"
            two_ex_path = subdir_dir / f"{stem}.2EX"
            anlz_writes.append((dat_path, ext_path, two_ex_path, dat_bytes, ext_bytes, two_ex_bytes))

            hot_cues, mem_cues = _split_cues_for_anlz(track.cues)
            for c in hot_cues:
                if c.is_loop:
                    result.loops_written += 1
                else:
                    result.hot_cues_written += 1
            for c in mem_cues:
                if c.is_loop:
                    result.loops_written += 1
                else:
                    result.memory_cues_written += 1

            if options.include_beatgrids and (track.beatgrid.markers or (track.bpm and track.bpm > 0)):
                result.beatgrids_written += 1
                if track.beatgrid.is_dynamic:
                    result.dynamic_beatgrids_written += 1

        if options.dry_run:
            return result

        # Flatten playlist tree into playlist_tree + playlist_entries rows
        playlist_tree_rows: list[bytes] = []
        playlist_entry_rows: list[bytes] = []
        next_pl_id = 1
        sibling_sort_counter: dict[int, int] = {}

        def _walk_pl(node: PlaylistNode, parent_id: int) -> None:
            nonlocal next_pl_id
            pl_id = next_pl_id
            next_pl_id += 1
            sort_order = sibling_sort_counter.get(parent_id, 0)
            sibling_sort_counter[parent_id] = sort_order + 1

            playlist_tree_rows.append(
                _pack_playlist_tree_row(
                    pl_id, parent_id, sort_order, node.is_folder, node.name or "Untitled"
                )
            )
            if node.is_folder:
                for child in node.children:
                    _walk_pl(child, pl_id)
            else:
                entry_idx = 1
                seen_tids: set[int] = set()
                for tid in node.track_ids:
                    pdb_tid = tid_to_pdb_id.get(tid)
                    if pdb_tid is not None and pdb_tid not in seen_tids:
                        seen_tids.add(pdb_tid)
                        playlist_entry_rows.append(
                            _pack_playlist_entry_row(entry_idx, pdb_tid, pl_id)
                        )
                        entry_idx += 1

        if options.include_playlists:
            for child in out_lib.root_playlist.children:
                _walk_pl(child, 0)

        tables_rows: dict[int, list[bytes]] = {
            TABLE_TRACKS: track_rows,
            TABLE_GENRES: [_pack_genre_row(gid, name) for name, gid in genre_ids.items()],
            TABLE_ARTISTS: [
                _pack_artist_row(aid, name, (idx & 0x07FF) << 5)
                for idx, (name, aid) in enumerate(artist_ids.items())
            ],
            TABLE_ALBUMS: [
                _pack_album_row(alid, art_id, name, (idx & 0x07FF) << 5)
                for idx, ((name, art_id), alid) in enumerate(album_ids.items())
            ],
            TABLE_LABELS: [_pack_label_row(lid, name) for name, lid in label_ids.items()],
            TABLE_KEYS: [_pack_key_row(kid, name) for name, kid in key_ids.items()],
            TABLE_COLORS: [_pack_color_row(cid, name) for cid, name, _ in _PDB_COLORS],
            TABLE_PLAYLIST_TREE: playlist_tree_rows,
            TABLE_PLAYLIST_ENTRIES: playlist_entry_rows,
            TABLE_BROWSE_COLUMNS: [
                _pack_browse_column_row(cid, code, label)
                for cid, code, label in zip(_COLUMN_IDS, _COLUMN_CODES, _COLUMN_LABELS)
            ],
            TABLE_BROWSE_CATEGORIES: [
                _pack_browse_category_row(*row) for row in _DEFAULT_CATEGORIES
            ],
            TABLE_BROWSE_SORTS: [
                _pack_browse_sort_row(*row) for row in _DEFAULT_SORTS
            ],
            TABLE_EXPORT_PROPERTIES: [
                _pack_export_property_row(
                    track_count=len(track_rows),
                    date_str=today_str,
                    version="1000",
                    name="DJCU2-Win",
                )
            ],
        }

        pdb_bytes = _pack_pdb_database(
            tables_rows,
            table_count=PDB_STANDARD_TABLE_COUNT,
            is_extended=False,
        )
        ext_pdb_bytes = build_export_ext_pdb(master_db_id=1)

        # Write all artifacts atomically to disk
        pdb_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_pdb = pdb_path.with_suffix(".pdb.tmp")
        tmp_pdb.write_bytes(pdb_bytes)
        os.replace(tmp_pdb, pdb_path)

        ext_pdb_path = pdb_path.parent / "exportExt.pdb"
        tmp_ext_pdb = ext_pdb_path.with_suffix(".pdb.tmp")
        tmp_ext_pdb.write_bytes(ext_pdb_bytes)
        os.replace(tmp_ext_pdb, ext_pdb_path)

        for dat_path, ext_path, two_ex_path, dat_bytes, ext_bytes, two_ex_bytes in anlz_writes:
            dat_path.parent.mkdir(parents=True, exist_ok=True)
            dat_path.write_bytes(dat_bytes)
            ext_path.write_bytes(ext_bytes)
            two_ex_path.write_bytes(two_ex_bytes)

        write_settings_dat_files(pioneer_dir, preserve_existing=True)

        # Write companion PIONEER/rekordbox/rekordbox.xml alongside export.pdb
        xml_opts = copy.copy(options)
        xml_opts.incremental_merge = False
        xml_opts.create_backup = False
        xml_opts.dry_run = False
        xml_opts.selected_playlists = None
        xml_opts.path_remaps = []
        xml_opts.cue_offset_ms = 0.0
        xml_res = RekordboxXMLAdapter().write(out_lib, str(xml_path), xml_opts)
        if not xml_res.success and xml_res.error:
            result.warnings.append(f"Companion rekordbox.xml write warning: {xml_res.error}")

        return result


__all__ = [
    "PDB_PAGE_SIZE",
    "RekordboxUSBAdapter",
    "SETTING_FILENAMES",
    "build_devsetting_dat",
    "build_export_ext_pdb",
    "build_setting_dat_file",
    "build_usbanlz_files",
    "compute_anlz_subdir",
    "crc16_xmodem",
    "decode_device_sql_string",
    "encode_device_sql_string",
    "parse_export_pdb",
    "parse_usbanlz_file",
    "to_pdb_audio_format",
    "validate_rekordbox_usb",
    "validate_settings_dat_bytes",
    "write_settings_dat_files",
]
