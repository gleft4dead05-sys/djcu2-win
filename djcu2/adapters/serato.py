"""Serato DJ Pro / Lite library adapter (_Serato_ database V2, Subcrates, and audio tags)."""

from __future__ import annotations

import base64
import copy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import struct
from typing import Any, Iterator, Optional

from mutagen.flac import FLAC
from mutagen.id3 import GEOB, ID3, ID3NoHeaderError
from mutagen.mp4 import AtomDataType, MP4, MP4FreeForm

from djcu2.adapters import base as _adapter_base
from djcu2.adapters.base import (
    AdapterCapabilities,
    BaseAdapter,
    dedup_paths,
    is_linux_platform,
    iter_wine_user_dirs,
)
from djcu2.core.loudness import read_replaygain_from_audio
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

_DB_VERSION = "2.0/Serato ScratchLIVE Database"
_CRATE_VERSION = "1.0/Serato ScratchLive Crate"
_FALLBACK_FILENAME = "djcu2_markers.json"
_PLAYLIST_ORDER_FILENAME = "djcu2_playlist_order.json"
_INVALID_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_SERATO_BOOT_TOP_DIRS = frozenset(
    {"users", "volumes", "applications", "library", "system", "private", "var", "tmp", "opt", "home"}
)


def _serato_volume_root(serato_dir: Optional[Path]) -> Optional[str]:
    """Return '/Volumes/<Name>' if serato_dir resides under a macOS /Volumes/<Name> mount."""
    if serato_dir is None:
        return None
    norm = str(serato_dir).replace("\\", "/")
    if not norm.startswith("/Volumes/"):
        return None
    parts = [p for p in norm.split("/") if p]
    if len(parts) >= 2 and parts[0] == "Volumes":
        return f"/Volumes/{parts[1]}"
    return None


def encode_serato_path(file_path: str, serato_dir: Optional[Path] = None) -> str:
    """Encode a canonical track path for Serato database V2 (pfil) and Subcrates (ptrk).

    POSIX boot-drive paths (e.g. ``/Users/dj/Music/...`` or ``/home/dj/Music/...``) are stored
    relative to ``/``. External volume paths under ``/Volumes/<Name>/_Serato_`` are stored
    volume-relative. Windows drive and UNC paths are preserved intact.
    """
    if not file_path:
        return ""
    raw = file_path.strip()
    if raw.startswith("\\\\") or raw.startswith("//") or (len(raw) >= 2 and raw[1] == ":"):
        return raw
    norm = raw.replace("\\", "/")
    if norm.startswith("/"):
        vol_root = _serato_volume_root(serato_dir)
        if vol_root and norm.lower().startswith(vol_root.lower() + "/"):
            return norm[len(vol_root) + 1 :]
        return norm.lstrip("/")
    return norm


def decode_serato_path(stored_path: str, serato_dir: Optional[Path] = None) -> str:
    """Decode a Serato database V2 (pfil) or Subcrate (ptrk) path back to a canonical path."""
    if not stored_path:
        return ""
    raw = stored_path.strip()
    if raw.startswith("\\\\") or raw.startswith("//") or (len(raw) >= 2 and raw[1] == ":"):
        return raw
    norm = raw.replace("\\", "/")
    if norm.startswith("/"):
        return norm
    vol_root = _serato_volume_root(serato_dir)
    if vol_root:
        first_seg = norm.split("/", 1)[0].lower()
        if first_seg not in _SERATO_BOOT_TOP_DIRS:
            return f"{vol_root}/{norm.lstrip('/')}"
    return "/" + norm.lstrip("/")


# ---------------------------------------------------------------------------
# TLV binary helpers (database V2 & .crate)
# ---------------------------------------------------------------------------


def _pack_tlv(tag: bytes, value: bytes) -> bytes:
    if len(tag) != 4:
        raise ValueError(f"Serato TLV tag must be 4 bytes, got {tag!r}")
    return tag + struct.pack(">I", len(value)) + value


def _iter_tlv(data: bytes) -> Iterator[tuple[bytes, bytes]]:
    offset = 0
    total = len(data)
    while offset + 8 <= total:
        tag = data[offset : offset + 4]
        length = struct.unpack(">I", data[offset + 4 : offset + 8])[0]
        offset += 8
        if offset + length > total:
            break
        yield tag, data[offset : offset + length]
        offset += length


def _encode_utf16be(text: str) -> bytes:
    return text.encode("utf-16-be")


def _decode_utf16be(data: bytes) -> str:
    return data.decode("utf-16-be", errors="replace").rstrip("\x00")


def _format_duration_str(duration_ms: Optional[float]) -> str:
    if duration_ms is None or duration_ms < 0:
        return ""
    total_sec = duration_ms / 1000.0
    mins = int(total_sec // 60)
    secs = total_sec - mins * 60
    return f"{mins:02d}:{secs:06.3f}"


def _parse_duration_str(raw: str) -> Optional[float]:
    if not raw:
        return None
    s = raw.strip()
    if not s:
        return None
    if ":" in s:
        parts = s.split(":")
        try:
            if len(parts) == 2:
                return (int(parts[0]) * 60.0 + float(parts[1])) * 1000.0
            if len(parts) == 3:
                return (int(parts[0]) * 3600.0 + int(parts[1]) * 60.0 + float(parts[2])) * 1000.0
        except ValueError:
            return None
    try:
        val = float(s)
        return val * 1000.0
    except ValueError:
        return None


def _parse_float_prefix(raw: str) -> Optional[float]:
    if not raw:
        return None
    m = re.search(r"[-+]?\d+(?:\.\d+)?", raw.strip())
    if not m:
        return None
    try:
        return float(m.group(0))
    except ValueError:
        return None


def _parse_int_prefix(raw: str) -> Optional[int]:
    val = _parse_float_prefix(raw)
    if val is None:
        return None
    return int(round(val))


def _parse_date_to_timestamp(date_str: Optional[str]) -> Optional[int]:
    if not date_str:
        return None
    cleaned = date_str.strip()
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%SZ"):
        try:
            dt = datetime.strptime(cleaned, fmt).replace(tzinfo=timezone.utc)
            return int(dt.timestamp())
        except ValueError:
            continue
    try:
        dt = datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# Serato Base64 & Binary Marker / BeatGrid Codecs
# ---------------------------------------------------------------------------


def encode_serato_b64(data: bytes, wrap_width: int = 72) -> bytes:
    """Encode bytes as 72-char line-wrapped Serato Base64 (unpadded)."""
    raw = base64.b64encode(data).decode("ascii").rstrip("=")
    if wrap_width > 0:
        lines = [raw[i : i + wrap_width] for i in range(0, len(raw), wrap_width)]
        return "\n".join(lines).encode("ascii")
    return raw.encode("ascii")


def decode_serato_b64(raw_b64: bytes | str) -> bytes:
    """Decode Serato Base64 handling line breaks and 4n+1 / missing '=' padding."""
    if isinstance(raw_b64, bytes):
        text = raw_b64.decode("ascii", errors="ignore")
    else:
        text = raw_b64
    cleaned = re.sub(r"\s+", "", text).rstrip("=")
    if not cleaned:
        return b""
    rem = len(cleaned) % 4
    if rem == 1:
        # Serato occasionally appends a single extra padding character (4n+1)
        cleaned = cleaned[:-1]
    elif rem in (2, 3):
        cleaned = cleaned + ("=" * (4 - rem))
    return base64.b64decode(cleaned)


def _encode_serato32(value: int) -> bytes:
    v = int(value) & 0x0FFFFFFF
    return bytes(
        [
            (v >> 21) & 0x7F,
            (v >> 14) & 0x7F,
            (v >> 7) & 0x7F,
            v & 0x7F,
        ]
    )


def _decode_serato32(data: bytes) -> int:
    if len(data) < 4:
        return 0
    return (
        ((data[0] & 0x7F) << 21)
        | ((data[1] & 0x7F) << 14)
        | ((data[2] & 0x7F) << 7)
        | (data[3] & 0x7F)
    )


def encode_markers2(
    cues: list[CuePoint],
    track_color: Optional[RGBColor] = None,
    bpm_locked: bool = False,
) -> bytes:
    """Encode cues, loops, track color, and BPMLOCK into Serato Markers2 binary."""
    inner = bytearray(b"\x01\x01")

    # BPMLOCK entry
    inner.extend(b"BPMLOCK\x00")
    inner.extend(struct.pack(">I", 1))
    inner.append(0x01 if bpm_locked else 0x00)

    # Track COLOR entry
    if track_color is not None:
        inner.extend(b"COLOR\x00")
        inner.extend(struct.pack(">I", 4))
        inner.extend(bytes([0x00, track_color.r, track_color.g, track_color.b]))

    # CUE entries (up to 8 slots 0..7)
    used_cue_slots: set[int] = set()
    hot_cues = [
        c
        for c in cues
        if not c.is_loop and c.cue_type in (CueType.HOT_CUE, CueType.LOAD, CueType.FADE_IN, CueType.FADE_OUT)
    ]
    for cue in hot_cues:
        if cue.slot is not None and 0 <= cue.slot <= 7 and cue.slot not in used_cue_slots:
            idx = cue.slot
        else:
            idx = next((s for s in range(8) if s not in used_cue_slots), -1)
        if idx < 0:
            continue
        used_cue_slots.add(idx)
        pos_ms = max(0, int(round(cue.position_ms)))
        rgb = cue.color or RGBColor(204, 0, 0)
        name_bytes = (cue.name or "").encode("utf-8") + b"\x00"
        payload = (
            bytes([0x00, idx])
            + struct.pack(">I", pos_ms)
            + bytes([0x00, rgb.r, rgb.g, rgb.b, 0x00, 0x00])
            + name_bytes
        )
        inner.extend(b"CUE\x00")
        inner.extend(struct.pack(">I", len(payload)))
        inner.extend(payload)

    # LOOP entries (up to 8 slots 0..7)
    used_loop_slots: set[int] = set()
    loops = [c for c in cues if c.is_loop]
    for loop in loops:
        if loop.slot is not None and 0 <= loop.slot <= 7 and loop.slot not in used_loop_slots:
            idx = loop.slot
        else:
            idx = next((s for s in range(8) if s not in used_loop_slots), -1)
        if idx < 0:
            continue
        used_loop_slots.add(idx)
        start_ms = max(0, int(round(loop.position_ms)))
        end_ms = max(start_ms, int(round(loop.end_ms if loop.end_ms is not None else loop.position_ms)))
        rgb = loop.color or RGBColor(39, 170, 226)
        locked_byte = 0x01 if loop.active_loop else 0x00
        name_bytes = (loop.name or "").encode("utf-8") + b"\x00"
        payload = (
            bytes([0x00, idx])
            + struct.pack(">II", start_ms, end_ms)
            + b"\xff\xff\xff\xff"
            + bytes([0x00, rgb.r, rgb.g, rgb.b, locked_byte])
            + name_bytes
        )
        inner.extend(b"LOOP\x00")
        inner.extend(struct.pack(">I", len(payload)))
        inner.extend(payload)

    # Trailer: 0x07 + 470-byte null padding
    inner.append(0x07)
    inner.extend(b"\x00" * 470)

    return b"\x01\x01" + encode_serato_b64(bytes(inner), wrap_width=72)


def decode_markers2(data: bytes) -> tuple[list[CuePoint], Optional[RGBColor], bool]:
    """Decode Serato Markers2 binary (either outer 01 01 + b64 or raw inner TLV)."""
    if not data or len(data) < 2:
        return [], None, False

    if data[:2] == b"\x01\x01":
        tail = data[2:]
        # Detect whether tail is already raw inner TLV or Base64 text
        if any(tail.startswith(prefix) for prefix in (b"BPMLOCK\x00", b"COLOR\x00", b"CUE\x00", b"LOOP\x00", b"\x07")):
            inner = data
        else:
            inner = decode_serato_b64(tail)
    else:
        inner = decode_serato_b64(data)

    if len(inner) < 2 or inner[:2] != b"\x01\x01":
        return [], None, False

    cues: list[CuePoint] = []
    track_color: Optional[RGBColor] = None
    bpm_locked = False

    pos = 2
    total = len(inner)
    while pos < total:
        byte_val = inner[pos]
        if byte_val in (0x07, 0x00):
            break
        nul = inner.find(b"\x00", pos)
        if nul < 0 or nul + 5 > total:
            break
        entry_type = inner[pos:nul].decode("ascii", errors="replace")
        pos = nul + 1
        length = struct.unpack(">I", inner[pos : pos + 4])[0]
        pos += 4
        if pos + length > total:
            break
        payload = inner[pos : pos + length]
        pos += length

        if entry_type == "BPMLOCK" and len(payload) >= 1:
            bpm_locked = bool(payload[0])
        elif entry_type == "COLOR":
            if len(payload) >= 4:
                track_color = RGBColor(payload[1], payload[2], payload[3])
            elif len(payload) == 3:
                track_color = RGBColor(payload[0], payload[1], payload[2])
        elif entry_type == "CUE" and len(payload) >= 12:
            idx = payload[1]
            pos_ms = float(struct.unpack(">I", payload[2:6])[0])
            color = RGBColor(payload[7], payload[8], payload[9])
            name = payload[12:].split(b"\x00", 1)[0].decode("utf-8", errors="replace")
            cues.append(
                CuePoint(
                    position_ms=pos_ms,
                    cue_type=CueType.HOT_CUE,
                    slot=idx,
                    name=name,
                    color=color,
                )
            )
        elif entry_type == "LOOP" and len(payload) >= 19:
            idx = payload[1]
            start_ms, end_ms = struct.unpack(">II", payload[2:10])
            color = RGBColor(payload[15], payload[16], payload[17])
            active = bool(payload[18])
            name_slice = payload[19:]
            # Some Serato variants include an extra 0x00 byte before name
            if len(name_slice) > 1 and name_slice[0] == 0x00 and not name_slice.startswith(b"\x00\x00"):
                if payload[18] == 0x00 and len(payload) >= 21:
                    name_slice = payload[20:]
            name = name_slice.split(b"\x00", 1)[0].decode("utf-8", errors="replace")
            cues.append(
                CuePoint(
                    position_ms=float(start_ms),
                    end_ms=float(end_ms),
                    cue_type=CueType.LOOP,
                    slot=idx,
                    name=name,
                    color=color,
                    active_loop=active,
                )
            )

    return cues, track_color, bpm_locked


def encode_markers_legacy(
    cues: list[CuePoint],
    track_color: Optional[RGBColor] = None,
) -> bytes:
    """Encode up to 5 hot cues and 9 loops in legacy Serato Markers_ format."""
    buf = bytearray(b"\x02\x05")
    buf.extend(struct.pack(">I", 14))

    hot_cues_by_slot: dict[int, CuePoint] = {}
    loops_by_slot: dict[int, CuePoint] = {}

    for c in cues:
        if c.is_loop:
            slot = c.slot if (c.slot is not None and 0 <= c.slot < 9 and c.slot not in loops_by_slot) else None
            if slot is None:
                slot = next((s for s in range(9) if s not in loops_by_slot), None)
            if slot is not None:
                loops_by_slot[slot] = c
        elif c.cue_type == CueType.HOT_CUE:
            slot = c.slot if (c.slot is not None and 0 <= c.slot < 5 and c.slot not in hot_cues_by_slot) else None
            if slot is None:
                slot = next((s for s in range(5) if s not in hot_cues_by_slot), None)
            if slot is not None:
                hot_cues_by_slot[slot] = c

    # 5 cue slots
    for slot in range(5):
        cue = hot_cues_by_slot.get(slot)
        if cue is None:
            buf.extend(b"\x7f\x7f\x7f\x7f\x7f\x7f\x7f\x7f\x7f\x7f\x00\x7f\x7f\x7f\x7f\x7f\x00\x00\x00\x00\x01\x00")
        else:
            pos_ms = max(0, int(round(cue.position_ms)))
            rgb_int = (cue.color.to_int() if cue.color else 0xCC0000)
            buf.append(0x00)
            buf.extend(_encode_serato32(pos_ms))
            buf.append(0x7F)
            buf.extend(b"\x7f\x7f\x7f\x7f")
            buf.extend(b"\x00\x7f\x7f\x7f\x7f\x7f")
            buf.extend(_encode_serato32(rgb_int))
            buf.append(0x01)
            buf.append(0x00)

    # 9 loop slots
    for slot in range(9):
        loop = loops_by_slot.get(slot)
        if loop is None:
            buf.extend(b"\x7f\x7f\x7f\x7f\x7f\x7f\x7f\x7f\x7f\x7f\x00\x7f\x7f\x7f\x7f\x7f\x00\x00\x00\x00\x03\x00")
        else:
            start_ms = max(0, int(round(loop.position_ms)))
            end_ms = max(start_ms, int(round(loop.end_ms if loop.end_ms is not None else loop.position_ms)))
            rgb_int = (loop.color.to_int() if loop.color else 0x27AAE2)
            buf.append(0x00)
            buf.extend(_encode_serato32(start_ms))
            buf.append(0x00)
            buf.extend(_encode_serato32(end_ms))
            buf.extend(b"\x00\x7f\x7f\x7f\x7f\x7f")
            buf.extend(_encode_serato32(rgb_int))
            buf.append(0x03)
            buf.append(0x01 if loop.active_loop else 0x00)

    color_int = track_color.to_int() if track_color else 0xFFFFFF
    buf.extend(_encode_serato32(color_int))
    return bytes(buf)


def decode_markers_legacy(data: bytes) -> tuple[list[CuePoint], Optional[RGBColor]]:
    """Decode legacy Serato Markers_ binary payload."""
    if len(data) < 6 or data[:2] != b"\x02\x05":
        return [], None
    num_entries = struct.unpack(">I", data[2:6])[0]
    cues: list[CuePoint] = []
    offset = 6
    cue_idx = 0
    loop_idx = 0
    for idx in range(num_entries):
        if offset + 22 > len(data):
            break
        entry = data[offset : offset + 22]
        offset += 22
        entry_type = entry[20]
        if entry[0] == 0x00:
            start_ms = float(_decode_serato32(entry[1:5]))
            end_set = entry[5] == 0x00
            end_ms = float(_decode_serato32(entry[6:10])) if end_set else None
            color = RGBColor.from_int(_decode_serato32(entry[16:20]))
            locked = bool(entry[21])
            if entry_type == 3 or (end_ms is not None and end_ms > start_ms):
                cues.append(
                    CuePoint(
                        position_ms=start_ms,
                        end_ms=end_ms if end_ms is not None else start_ms,
                        cue_type=CueType.LOOP,
                        slot=loop_idx if idx >= 5 else idx,
                        color=color,
                        active_loop=locked,
                    )
                )
                loop_idx += 1
            else:
                cues.append(
                    CuePoint(
                        position_ms=start_ms,
                        cue_type=CueType.HOT_CUE,
                        slot=cue_idx if idx < 5 else idx,
                        color=color,
                    )
                )
                cue_idx += 1
        else:
            if entry_type == 3 or idx >= 5:
                loop_idx += 1
            else:
                cue_idx += 1

    track_color: Optional[RGBColor] = None
    if offset + 4 <= len(data):
        raw_color = _decode_serato32(data[offset : offset + 4])
        if raw_color != 0xFFFFFF:
            track_color = RGBColor.from_int(raw_color)
    return cues, track_color


def encode_beatgrid(beatgrid: BeatGrid) -> bytes:
    """Encode BeatGrid markers into Serato BeatGrid binary format."""
    if not beatgrid.markers:
        return b""
    markers = sorted(beatgrid.markers, key=lambda m: m.position_ms)
    buf = bytearray(b"\x01\x00")
    buf.extend(struct.pack(">I", len(markers)))

    for i in range(len(markers) - 1):
        cur = markers[i]
        nxt = markers[i + 1]
        pos_sec = max(0.0, cur.position_ms / 1000.0)
        delta_sec = max(0.001, (nxt.position_ms - cur.position_ms) / 1000.0)
        bpm = cur.bpm if cur.bpm and cur.bpm > 0 else 120.0
        beats_till_next = max(1, int(round(bpm * delta_sec / 60.0)))
        buf.extend(struct.pack(">fI", pos_sec, beats_till_next))

    last = markers[-1]
    last_pos_sec = max(0.0, last.position_ms / 1000.0)
    last_bpm = last.bpm if last.bpm and last.bpm > 0 else 120.0
    buf.extend(struct.pack(">ff", last_pos_sec, last_bpm))
    buf.append(0x00)
    return bytes(buf)


def decode_beatgrid(data: bytes) -> BeatGrid:
    """Decode Serato BeatGrid binary payload into BeatGrid."""
    if len(data) < 14 or data[:2] != b"\x01\x00":
        return BeatGrid()
    num_markers = struct.unpack(">I", data[2:6])[0]
    if num_markers <= 0 or 6 + num_markers * 8 > len(data):
        return BeatGrid()

    raw_non_terminal: list[tuple[float, int]] = []
    offset = 6
    for _ in range(num_markers - 1):
        pos_sec, beats = struct.unpack(">fI", data[offset : offset + 8])
        raw_non_terminal.append((pos_sec, beats))
        offset += 8

    term_pos_sec, term_bpm = struct.unpack(">ff", data[offset : offset + 8])
    markers: list[BeatMarker] = []
    for i, (pos_sec, beats) in enumerate(raw_non_terminal):
        next_pos_sec = raw_non_terminal[i + 1][0] if i + 1 < len(raw_non_terminal) else term_pos_sec
        delta_sec = next_pos_sec - pos_sec
        bpm = round(beats * 60.0 / delta_sec, 4) if delta_sec > 0 else round(term_bpm, 4)
        markers.append(BeatMarker(position_ms=round(pos_sec * 1000.0, 3), bpm=bpm))

    markers.append(BeatMarker(position_ms=round(term_pos_sec * 1000.0, 3), bpm=round(term_bpm, 4)))
    return BeatGrid(markers=markers)


# ---------------------------------------------------------------------------
# Audio file tag readers/writers (MP3 ID3v2 GEOB, FLAC, MP4)
# ---------------------------------------------------------------------------


def _wrap_geob_payload(mime: str, desc: str, payload: bytes) -> bytes:
    return mime.encode("ascii") + b"\x00\x00" + desc.encode("ascii") + b"\x00" + payload


def _unwrap_geob_payload(blob: bytes, desc: str) -> bytes:
    marker = desc.encode("ascii") + b"\x00"
    idx = blob.find(marker)
    if idx >= 0:
        return blob[idx + len(marker) :]
    return blob


def _read_serato_tags_from_audio(
    file_path: Path,
) -> tuple[list[CuePoint], Optional[RGBColor], BeatGrid, dict[str, Any]]:
    """Read Serato Markers2, Markers_, BeatGrid, and fallback ID3 metadata from an audio file."""
    ext = file_path.suffix.lower()
    raw_markers2: Optional[bytes] = None
    raw_markers_legacy: Optional[bytes] = None
    raw_beatgrid: Optional[bytes] = None
    meta: dict[str, Any] = {}

    if ext == ".mp3":
        try:
            tags = ID3(str(file_path))
        except ID3NoHeaderError:
            return [], None, BeatGrid(), meta
        for frame in tags.getall("GEOB"):
            if frame.desc == "Serato Markers2":
                raw_markers2 = bytes(frame.data)
            elif frame.desc == "Serato Markers_":
                raw_markers_legacy = bytes(frame.data)
            elif frame.desc == "Serato BeatGrid":
                raw_beatgrid = bytes(frame.data)
        if "TIT2" in tags and tags["TIT2"].text:
            meta["title"] = str(tags["TIT2"].text[0])
        if "TPE1" in tags and tags["TPE1"].text:
            meta["artist"] = str(tags["TPE1"].text[0])
        if "TALB" in tags and tags["TALB"].text:
            meta["album"] = str(tags["TALB"].text[0])
        if "TCON" in tags and tags["TCON"].text:
            meta["genre"] = str(tags["TCON"].text[0])
        if "TBPM" in tags and tags["TBPM"].text:
            meta["bpm"] = _parse_float_prefix(str(tags["TBPM"].text[0]))
        if "TKEY" in tags and tags["TKEY"].text:
            meta["musical_key"] = str(tags["TKEY"].text[0])

    elif ext == ".flac":
        audio = FLAC(str(file_path))
        if "SERATO_MARKERS_V2" in audio:
            raw_markers2 = _unwrap_geob_payload(
                decode_serato_b64(audio["SERATO_MARKERS_V2"][0]), "Serato Markers2"
            )
        if "SERATO_MARKERS" in audio:
            raw_markers_legacy = _unwrap_geob_payload(
                decode_serato_b64(audio["SERATO_MARKERS"][0]), "Serato Markers_"
            )
        if "SERATO_BEATGRID" in audio:
            raw_beatgrid = _unwrap_geob_payload(
                decode_serato_b64(audio["SERATO_BEATGRID"][0]), "Serato BeatGrid"
            )

    elif ext in (".m4a", ".mp4", ".aac"):
        audio = MP4(str(file_path))
        if audio.tags:
            if "----:com.serato.dj:markersv2" in audio.tags:
                val = bytes(audio.tags["----:com.serato.dj:markersv2"][0])
                raw_markers2 = _unwrap_geob_payload(decode_serato_b64(val), "Serato Markers2")
            if "----:com.serato.dj:markers" in audio.tags:
                val = bytes(audio.tags["----:com.serato.dj:markers"][0])
                raw_markers_legacy = _unwrap_geob_payload(decode_serato_b64(val), "Serato Markers_")
            if "----:com.serato.dj:beatgrid" in audio.tags:
                val = bytes(audio.tags["----:com.serato.dj:beatgrid"][0])
                raw_beatgrid = _unwrap_geob_payload(decode_serato_b64(val), "Serato BeatGrid")

    cues: list[CuePoint] = []
    track_color: Optional[RGBColor] = None
    bpm_locked = False

    if raw_markers2:
        cues, track_color, bpm_locked = decode_markers2(raw_markers2)
    elif raw_markers_legacy:
        cues, track_color = decode_markers_legacy(raw_markers_legacy)

    beatgrid = decode_beatgrid(raw_beatgrid) if raw_beatgrid else BeatGrid()
    if bpm_locked:
        beatgrid.locked = True

    return cues, track_color, beatgrid, meta


def _write_serato_tags_to_audio(
    file_path: Path,
    cues: list[CuePoint],
    track_color: Optional[RGBColor],
    beatgrid: BeatGrid,
) -> bool:
    """Embed Serato Markers2, Markers_, and BeatGrid into an existing MP3/FLAC/M4A file."""
    ext = file_path.suffix.lower()
    m2_bytes = encode_markers2(cues, track_color=track_color, bpm_locked=beatgrid.locked)
    legacy_bytes = encode_markers_legacy(cues, track_color=track_color)
    bg_bytes = encode_beatgrid(beatgrid)

    if ext == ".mp3":
        try:
            tags = ID3(str(file_path))
        except ID3NoHeaderError:
            tags = ID3()
        # Remove existing Serato GEOB frames before writing updated ones
        for desc in ("Serato Markers2", "Serato Markers_", "Serato BeatGrid"):
            key = f"GEOB:{desc}"
            if key in tags:
                del tags[key]
        tags.add(GEOB(encoding=0, mime="application/octet-stream", desc="Serato Markers2", data=m2_bytes))
        tags.add(GEOB(encoding=0, mime="application/octet-stream", desc="Serato Markers_", data=legacy_bytes))
        if bg_bytes:
            tags.add(GEOB(encoding=0, mime="application/octet-stream", desc="Serato BeatGrid", data=bg_bytes))
        tags.save(str(file_path))
        return True

    if ext == ".flac":
        audio = FLAC(str(file_path))
        audio["SERATO_MARKERS_V2"] = [
            encode_serato_b64(_wrap_geob_payload("application/octet-stream", "Serato Markers2", m2_bytes)).decode(
                "ascii"
            )
        ]
        audio["SERATO_MARKERS"] = [
            encode_serato_b64(_wrap_geob_payload("application/octet-stream", "Serato Markers_", legacy_bytes)).decode(
                "ascii"
            )
        ]
        if bg_bytes:
            audio["SERATO_BEATGRID"] = [
                encode_serato_b64(_wrap_geob_payload("application/octet-stream", "Serato BeatGrid", bg_bytes)).decode(
                    "ascii"
                )
            ]
        elif "SERATO_BEATGRID" in audio:
            del audio["SERATO_BEATGRID"]
        audio.save()
        return True

    if ext in (".m4a", ".mp4", ".aac"):
        audio = MP4(str(file_path))
        if audio.tags is None:
            audio.add_tags()
        assert audio.tags is not None
        audio.tags["----:com.serato.dj:markersv2"] = [
            MP4FreeForm(
                encode_serato_b64(_wrap_geob_payload("application/octet-stream", "Serato Markers2", m2_bytes)),
                dataformat=AtomDataType.UTF8,
            )
        ]
        audio.tags["----:com.serato.dj:markers"] = [
            MP4FreeForm(
                encode_serato_b64(_wrap_geob_payload("application/octet-stream", "Serato Markers_", legacy_bytes)),
                dataformat=AtomDataType.UTF8,
            )
        ]
        if bg_bytes:
            audio.tags["----:com.serato.dj:beatgrid"] = [
                MP4FreeForm(
                    encode_serato_b64(_wrap_geob_payload("application/octet-stream", "Serato BeatGrid", bg_bytes)),
                    dataformat=AtomDataType.UTF8,
                )
            ]
        elif "----:com.serato.dj:beatgrid" in audio.tags:
            del audio.tags["----:com.serato.dj:beatgrid"]
        audio.save()
        return True

    return False


# ---------------------------------------------------------------------------
# SeratoAdapter
# ---------------------------------------------------------------------------


class SeratoAdapter(BaseAdapter):
    """Adapter for Serato DJ `_Serato_` binary database, Subcrates, and audio tags."""

    format_id = FormatId.SERATO
    display_name = "Serato DJ"
    description = (
        "Reads and writes Serato DJ _Serato_/database V2, Subcrates/*.crate, "
        "and embedded Serato Markers2 / Markers_ / BeatGrid tags."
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
        default_extension="",
        is_directory_target=True,
    )

    def detect_default_paths(self) -> list[str]:
        """Auto-detect existing Serato _Serato_ directories on Windows, Linux, and mounted volumes."""
        from djcu2.core import platform_paths

        home = Path.home()
        candidates: list[Path] = [home / "Music" / "_Serato_"]
        userprofile = os.environ.get("USERPROFILE")
        if userprofile:
            candidates.append(Path(userprofile) / "Music" / "_Serato_")

        for vol in platform_paths.iter_mounted_volumes():
            candidates.append(vol / "_Serato_")

        if _adapter_base.is_macos_platform() or _adapter_base.DEFAULT_VOLUMES_ROOT != Path("/Volumes"):
            for vol in _adapter_base.iter_macos_volumes():
                candidates.append(vol / "_Serato_")

        if is_linux_platform():
            for wine_user in iter_wine_user_dirs(home):
                candidates.append(wine_user / "Music" / "_Serato_")

        existing: list[Path] = []
        for p in candidates:
            try:
                if p.is_dir():
                    existing.append(p)
            except OSError:
                continue
        return dedup_paths(existing)

    def default_export_path(self, base_dir: Optional[str] = None) -> str:
        if base_dir:
            return str(Path(base_dir) / "_Serato_")
        return str(Path.home() / "Music" / "_Serato_")

    def _resolve_serato_dir(self, path_str: str) -> Path:
        p = Path(path_str)
        if p.is_file() and p.name.lower() == "database v2":
            return p.parent
        return p

    def _load_fallback_markers(self, serato_dir: Path) -> dict[str, dict[str, Any]]:
        fb_path = serato_dir / _FALLBACK_FILENAME
        if not fb_path.is_file():
            return {}
        try:
            data = json.loads(fb_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
        return {}

    def _apply_fallback_entry(self, track: Track, entry: dict[str, Any]) -> None:
        if not track.cues and entry.get("cues"):
            restored_cues: list[CuePoint] = []
            for item in entry["cues"]:
                col_val = item.get("color")
                color = RGBColor.from_hex(col_val) if isinstance(col_val, str) and col_val else None
                restored_cues.append(
                    CuePoint(
                        position_ms=float(item.get("position_ms", 0.0)),
                        cue_type=CueType(item.get("cue_type", CueType.HOT_CUE.value)),
                        slot=item.get("slot"),
                        end_ms=float(item["end_ms"]) if item.get("end_ms") is not None else None,
                        name=str(item.get("name", "")),
                        color=color,
                        active_loop=bool(item.get("active_loop", False)),
                    )
                )
            track.cues = restored_cues

        if not track.beatgrid.markers and entry.get("beatgrid"):
            bg_data = entry["beatgrid"]
            markers = [
                BeatMarker(
                    position_ms=float(m["position_ms"]),
                    bpm=float(m["bpm"]),
                    beat_number=int(m.get("beat_number", 1)),
                    meter=str(m.get("meter", "4/4")),
                )
                for m in bg_data.get("markers", [])
            ]
            track.beatgrid = BeatGrid(markers=markers, locked=bool(bg_data.get("locked", False)))

        if track.color is None and entry.get("color"):
            try:
                track.color = RGBColor.from_hex(entry["color"])
            except ValueError:
                pass
        if track.bpm is None and entry.get("bpm") is not None:
            track.bpm = float(entry["bpm"])
        if not track.musical_key and entry.get("musical_key"):
            track.musical_key = str(entry["musical_key"])
        if track.duration_ms is None and entry.get("duration_ms") is not None:
            track.duration_ms = float(entry["duration_ms"])
        if track.loudness_lufs is None and entry.get("loudness_lufs") is not None:
            track.loudness_lufs = float(entry["loudness_lufs"])
        if track.true_peak_dbtp is None and entry.get("true_peak_dbtp") is not None:
            track.true_peak_dbtp = float(entry["true_peak_dbtp"])
        if track.gain_db is None and entry.get("gain_db") is not None:
            track.gain_db = float(entry["gain_db"])

    def read(self, source_path: str) -> Library:
        serato_dir = self._resolve_serato_dir(source_path)
        db_path = serato_dir / "database V2"
        if not serato_dir.exists() or not db_path.is_file():
            raise FileNotFoundError(f"Serato database V2 not found at: {db_path}")

        lib = Library(source_format=FormatId.SERATO, source_path=str(serato_dir))
        fallback_data = self._load_fallback_markers(serato_dir)

        raw_db = db_path.read_bytes()
        tracks_by_path: dict[str, Track] = {}
        next_idx = 1

        for tag, val in _iter_tlv(raw_db):
            if tag == b"vrsn":
                lib.metadata["serato_db_version"] = _decode_utf16be(val)
                continue
            if tag != b"otrk":
                continue

            fields: dict[str, Any] = {}
            for ctag, cval in _iter_tlv(val):
                name = ctag.decode("ascii", errors="replace")
                if name.startswith(("t", "p")):
                    fields[name] = _decode_utf16be(cval)
                elif name.startswith("u") and len(cval) == 4:
                    fields[name] = struct.unpack(">I", cval)[0]
                elif name.startswith("b") and len(cval) >= 1:
                    fields[name] = bool(cval[0])

            raw_pfil = fields.get("pfil", "").strip()
            file_path = decode_serato_path(raw_pfil, serato_dir)
            if not file_path:
                continue

            color: Optional[RGBColor] = None
            if "ulbl" in fields:
                raw_col = int(fields["ulbl"]) & 0xFFFFFF
                if raw_col != 0xFFFFFF or fields.get("ulbl_set"):
                    color = RGBColor.from_int(raw_col)

            date_added = fields.get("tadd")
            if not date_added and "uadd" in fields:
                try:
                    date_added = datetime.fromtimestamp(int(fields["uadd"]), tz=timezone.utc).strftime("%Y-%m-%d")
                except (OSError, ValueError, OverflowError):
                    date_added = None

            track = Track(
                track_id=f"serato_{next_idx}",
                file_path=file_path,
                title=fields.get("tsng", ""),
                artist=fields.get("tart", ""),
                album=fields.get("talb", ""),
                genre=fields.get("tgen", ""),
                grouping=fields.get("tgrp", ""),
                remixer=fields.get("trmx", ""),
                label=fields.get("tlbl", ""),
                composer=fields.get("tcmp", ""),
                comment=fields.get("tcom", ""),
                bpm=_parse_float_prefix(fields.get("tbpm", "")),
                musical_key=fields.get("tkey", ""),
                duration_ms=_parse_duration_str(fields.get("tlen", "")),
                sample_rate=_parse_int_prefix(fields.get("tsmp", "")) or 44100,
                bitrate=_parse_int_prefix(fields.get("tbit", "")),
                file_size=fields.get("ufsz"),
                year=_parse_int_prefix(fields.get("ttyr", "")),
                track_number=fields.get("utkn"),
                color=color,
                date_added=date_added,
            )
            next_idx += 1

            audio_path = Path(file_path)
            if audio_path.is_file():
                try:
                    cues, tag_color, beatgrid, tag_meta = _read_serato_tags_from_audio(audio_path)
                    if cues:
                        track.cues = cues
                    if tag_color is not None:
                        track.color = tag_color
                    if beatgrid.markers or beatgrid.locked:
                        track.beatgrid = beatgrid
                    if not track.title and tag_meta.get("title"):
                        track.title = tag_meta["title"]
                    if not track.artist and tag_meta.get("artist"):
                        track.artist = tag_meta["artist"]
                    if track.bpm is None and tag_meta.get("bpm") is not None:
                        track.bpm = tag_meta["bpm"]
                    if not track.musical_key and tag_meta.get("musical_key"):
                        track.musical_key = tag_meta["musical_key"]
                    if track.loudness_lufs is None and track.gain_db is None:
                        rg_lufs, rg_tp, rg_gain = read_replaygain_from_audio(audio_path)
                        if rg_lufs is not None:
                            track.loudness_lufs = rg_lufs
                        if rg_tp is not None:
                            track.true_peak_dbtp = rg_tp
                        if rg_gain is not None:
                            track.gain_db = rg_gain
                except Exception as exc:
                    lib.warnings.append(f"Failed reading Serato audio tags from {file_path}: {exc}")

            # Apply fallback markers when audio file is absent or had no embedded tags
            fb_entry = fallback_data.get(track.canonical_path_key())
            if fb_entry:
                self._apply_fallback_entry(track, fb_entry)

            if track.bpm is None and track.beatgrid.primary_bpm is not None:
                track.bpm = track.beatgrid.primary_bpm

            lib.add_track(track)
            tracks_by_path[track.canonical_path_key()] = track

        # Read Subcrates/*.crate
        subcrates_dir = serato_dir / "Subcrates"
        if subcrates_dir.is_dir():
            crates_by_parts: dict[tuple[str, ...], list[str]] = {}
            crate_files = sorted(subcrates_dir.glob("*.crate"), key=lambda p: p.stem.lower())
            for crate_file in crate_files:
                parts = tuple(p.strip() for p in crate_file.stem.split("%%") if p.strip())
                if not parts:
                    continue
                crate_track_ids: list[str] = []
                raw_crate = crate_file.read_bytes()
                for ctag, cval in _iter_tlv(raw_crate):
                    if ctag != b"otrk":
                        continue
                    for subtag, subval in _iter_tlv(cval):
                        if subtag == b"ptrk":
                            raw_ptrk = _decode_utf16be(subval).strip()
                            ptrk_path = decode_serato_path(raw_ptrk, serato_dir)
                            if not ptrk_path:
                                continue
                            key = canonicalize_path(ptrk_path)
                            trk = tracks_by_path.get(key)
                            if trk is None:
                                trk = Track(track_id=f"serato_{next_idx}", file_path=ptrk_path)
                                next_idx += 1
                                fb_entry = fallback_data.get(trk.canonical_path_key())
                                if fb_entry:
                                    self._apply_fallback_entry(trk, fb_entry)
                                lib.add_track(trk)
                                tracks_by_path[key] = trk
                            if trk.track_id not in crate_track_ids:
                                crate_track_ids.append(trk.track_id)
                crates_by_parts[parts] = crate_track_ids

            consumed_crates: set[tuple[str, ...]] = set()
            order_path = serato_dir / _PLAYLIST_ORDER_FILENAME
            if order_path.is_file():
                try:
                    order_doc = json.loads(order_path.read_text(encoding="utf-8"))
                    tree_items = order_doc.get("tree", []) if isinstance(order_doc, dict) else []
                    if isinstance(tree_items, list):
                        lib.root_playlist.children.extend(
                            self._restore_ordered_crates(tree_items, crates_by_parts, consumed_crates)
                        )
                except Exception:
                    consumed_crates.clear()
                    lib.root_playlist.children.clear()

            # Attach any remaining .crate files (e.g. from external Serato or without order sidecar)
            for parts in sorted(crates_by_parts.keys(), key=lambda p: "%%".join(p).lower()):
                if parts in consumed_crates:
                    continue
                self._attach_crate_parts(lib.root_playlist, parts, crates_by_parts[parts])

        return lib

    def _restore_ordered_crates(
        self,
        items: list[dict[str, Any]],
        crates_by_parts: dict[tuple[str, ...], list[str]],
        consumed_crates: set[tuple[str, ...]],
    ) -> list[PlaylistNode]:
        nodes: list[PlaylistNode] = []
        for entry in items:
            if not isinstance(entry, dict):
                continue
            name = str(entry.get("name") or "")
            is_folder = bool(entry.get("is_folder", False))
            if is_folder:
                children = self._restore_ordered_crates(
                    entry.get("children") or [], crates_by_parts, consumed_crates
                )
                nodes.append(PlaylistNode(name=name, is_folder=True, children=children))
            else:
                raw_parts = entry.get("crate_parts") or []
                parts_key = tuple(str(p) for p in raw_parts if str(p))
                if parts_key in crates_by_parts:
                    consumed_crates.add(parts_key)
                    nodes.append(
                        PlaylistNode(
                            name=name,
                            is_folder=False,
                            track_ids=list(crates_by_parts[parts_key]),
                        )
                    )
        return nodes

    def _attach_crate_parts(
        self,
        root: PlaylistNode,
        parts: tuple[str, ...],
        crate_track_ids: list[str],
    ) -> None:
        parent = root
        for idx_part in range(len(parts) - 1):
            seg = parts[idx_part]
            folder_node = next(
                (ch for ch in parent.children if ch.name == seg and ch.is_folder),
                None,
            )
            if folder_node is None:
                # Promote an existing playlist of same name (hybrid Folder.crate + Folder%%Child.crate)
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
                if crate_track_ids:
                    existing_folder.children.insert(
                        0,
                        PlaylistNode(
                            name=f"{leaf_name} (Tracks)",
                            is_folder=False,
                            track_ids=list(crate_track_ids),
                        ),
                    )
                return
            parent.children.append(
                PlaylistNode(name=leaf_name, is_folder=False, track_ids=list(crate_track_ids))
            )
        else:
            for tid in crate_track_ids:
                if tid not in existing_leaf.track_ids:
                    existing_leaf.track_ids.append(tid)

    def _serialize_database(
        self,
        tracks: list[Track],
        include_colors: bool,
        serato_dir: Optional[Path] = None,
    ) -> bytes:
        chunks = [_pack_tlv(b"vrsn", _encode_utf16be(_DB_VERSION))]
        for trk in tracks:
            sub = bytearray()
            ext = Path(trk.file_path).suffix.lstrip(".").lower()
            if ext:
                sub.extend(_pack_tlv(b"ttyp", _encode_utf16be(ext)))
            stored_pfil = encode_serato_path(trk.file_path, serato_dir)
            sub.extend(_pack_tlv(b"pfil", _encode_utf16be(stored_pfil)))
            if trk.title:
                sub.extend(_pack_tlv(b"tsng", _encode_utf16be(trk.title)))
            if trk.artist:
                sub.extend(_pack_tlv(b"tart", _encode_utf16be(trk.artist)))
            if trk.album:
                sub.extend(_pack_tlv(b"talb", _encode_utf16be(trk.album)))
            if trk.genre:
                sub.extend(_pack_tlv(b"tgen", _encode_utf16be(trk.genre)))
            if trk.grouping:
                sub.extend(_pack_tlv(b"tgrp", _encode_utf16be(trk.grouping)))
            if trk.remixer:
                sub.extend(_pack_tlv(b"trmx", _encode_utf16be(trk.remixer)))
            if trk.label:
                sub.extend(_pack_tlv(b"tlbl", _encode_utf16be(trk.label)))
            if trk.composer:
                sub.extend(_pack_tlv(b"tcmp", _encode_utf16be(trk.composer)))
            if trk.comment:
                sub.extend(_pack_tlv(b"tcom", _encode_utf16be(trk.comment)))
            if trk.musical_key:
                sub.extend(_pack_tlv(b"tkey", _encode_utf16be(trk.musical_key)))
            if trk.bpm is not None:
                sub.extend(_pack_tlv(b"tbpm", _encode_utf16be(f"{trk.bpm:.2f}")))
            if trk.duration_ms is not None:
                sub.extend(_pack_tlv(b"tlen", _encode_utf16be(_format_duration_str(trk.duration_ms))))
            if trk.bitrate is not None:
                sub.extend(_pack_tlv(b"tbit", _encode_utf16be(str(trk.bitrate))))
            if trk.sample_rate:
                sub.extend(_pack_tlv(b"tsmp", _encode_utf16be(str(trk.sample_rate))))
            if trk.year is not None:
                sub.extend(_pack_tlv(b"ttyr", _encode_utf16be(str(trk.year))))
            if trk.date_added:
                sub.extend(_pack_tlv(b"tadd", _encode_utf16be(trk.date_added)))
                ts = _parse_date_to_timestamp(trk.date_added)
                if ts is not None and ts >= 0:
                    sub.extend(_pack_tlv(b"uadd", struct.pack(">I", ts)))
            if trk.track_number is not None:
                sub.extend(_pack_tlv(b"utkn", struct.pack(">I", max(0, int(trk.track_number)))))
            if trk.file_size is not None:
                sub.extend(_pack_tlv(b"ufsz", struct.pack(">I", max(0, int(trk.file_size)))))
            if include_colors and trk.color is not None:
                sub.extend(_pack_tlv(b"ulbl", struct.pack(">I", trk.color.to_int())))
            sub.extend(_pack_tlv(b"bmis", b"\x00" if Path(trk.file_path).is_file() else b"\x01"))
            chunks.append(_pack_tlv(b"otrk", bytes(sub)))
        return b"".join(chunks)

    def _serialize_crate(
        self,
        file_paths: list[str],
        serato_dir: Optional[Path] = None,
    ) -> bytes:
        chunks = [
            _pack_tlv(b"vrsn", _encode_utf16be(_CRATE_VERSION)),
            _pack_tlv(b"osrt", _pack_tlv(b"tvcn", _encode_utf16be("song")) + _pack_tlv(b"brev", b"\x00")),
        ]
        for fp in file_paths:
            stored_ptrk = encode_serato_path(fp, serato_dir)
            chunks.append(_pack_tlv(b"otrk", _pack_tlv(b"ptrk", _encode_utf16be(stored_ptrk))))
        return b"".join(chunks)

    def _sanitize_crate_segment(self, name: str) -> str:
        cleaned = _INVALID_FILENAME_RE.sub("_", name)
        while "%%" in cleaned:
            cleaned = cleaned.replace("%%", "_")
        return cleaned.strip() or "Playlist"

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

    def _build_fallback_entry(self, track: Track, cues: list[CuePoint], beatgrid: BeatGrid, color: Optional[RGBColor]) -> dict[str, Any]:
        return {
            "file_path": track.file_path,
            "bpm": track.bpm,
            "musical_key": track.musical_key,
            "duration_ms": track.duration_ms,
            "loudness_lufs": track.loudness_lufs,
            "true_peak_dbtp": track.true_peak_dbtp,
            "gain_db": track.gain_db,
            "color": color.to_hex() if color else None,
            "cues": [
                {
                    "position_ms": c.position_ms,
                    "end_ms": c.end_ms,
                    "cue_type": c.cue_type.value,
                    "slot": c.slot,
                    "name": c.name,
                    "color": c.color.to_hex() if c.color else None,
                    "active_loop": c.active_loop,
                }
                for c in cues
            ],
            "beatgrid": {
                "locked": beatgrid.locked,
                "markers": [
                    {
                        "position_ms": m.position_ms,
                        "bpm": m.bpm,
                        "beat_number": m.beat_number,
                        "meter": m.meter,
                    }
                    for m in beatgrid.markers
                ],
            },
        }

    def write(
        self,
        library: Library,
        target_path: str,
        options: ConversionOptions,
    ) -> TargetResult:
        serato_dir = self._resolve_serato_dir(target_path)
        result = TargetResult(
            target_format=FormatId.SERATO,
            target_path=str(serato_dir),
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

        # Merge with existing library if incremental_merge is enabled
        merged_tracks: dict[str, Track] = {}
        existing_root = PlaylistNode(name="ROOT", is_folder=True)
        fallback_data: dict[str, dict[str, Any]] = {}

        if options.incremental_merge and (serato_dir / "database V2").is_file():
            try:
                existing_lib = self.read(str(serato_dir))
                for trk in existing_lib.tracks.values():
                    merged_tracks[trk.canonical_path_key()] = copy.deepcopy(trk)
                existing_root = self._normalize_playlist_paths(
                    existing_lib.root_playlist, existing_lib.tracks, is_root=True
                )
                fallback_data = self._load_fallback_markers(serato_dir)
            except Exception as exc:
                result.warnings.append(f"Could not read existing Serato library for merge: {exc}")

        # Apply incoming tracks
        for incoming in incoming_lib.tracks.values():
            key = incoming.canonical_path_key()
            trk_copy = copy.deepcopy(incoming)
            if not options.include_colors:
                trk_copy.color = None
                for c in trk_copy.cues:
                    c.color = None
            if not options.include_beatgrids:
                trk_copy.beatgrid = BeatGrid()

            if key in merged_tracks:
                result.tracks_updated += 1
            else:
                result.tracks_added += 1
            merged_tracks[key] = trk_copy

        all_tracks = list(merged_tracks.values())
        result.tracks_written = result.tracks_added + result.tracks_updated

        # Filter cues & count written artifacts for incoming tracks
        incoming_keys = {t.canonical_path_key() for t in incoming_lib.tracks.values()}
        for trk in all_tracks:
            if trk.canonical_path_key() not in incoming_keys:
                continue

            filtered_cues: list[CuePoint] = []
            for c in trk.cues:
                if c.is_loop:
                    if options.include_loops:
                        filtered_cues.append(c)
                elif c.cue_type == CueType.HOT_CUE:
                    if options.include_hot_cues:
                        filtered_cues.append(c)
                elif c.cue_type in (CueType.LOAD, CueType.FADE_IN, CueType.FADE_OUT):
                    if options.include_hot_cues:
                        filtered_cues.append(c)
            trk.cues = filtered_cues

            hot_count = min(8, sum(1 for c in filtered_cues if not c.is_loop))
            loop_count = min(8, sum(1 for c in filtered_cues if c.is_loop))
            result.hot_cues_written += hot_count
            result.loops_written += loop_count
            if options.include_beatgrids and trk.beatgrid.markers:
                result.beatgrids_written += 1
                if trk.beatgrid.is_dynamic:
                    result.dynamic_beatgrids_written += 1

        # Prepare playlists -> crates tree
        merged_root = existing_root if options.incremental_merge else PlaylistNode(name="ROOT", is_folder=True)
        if options.include_playlists:
            incoming_root = self._normalize_playlist_paths(
                incoming_lib.root_playlist, incoming_lib.tracks, is_root=True
            )
            self._merge_playlist_trees(merged_root.children, incoming_root.children)
            result.playlists_written = sum(1 for _ in incoming_root.iter_playlists())

        # Handle audio tag embedding vs missing-file fallback (check warnings even on dry_run)
        for trk in all_tracks:
            if trk.canonical_path_key() not in incoming_keys:
                continue
            bg = trk.beatgrid if options.include_beatgrids else BeatGrid()
            t_color = trk.color if options.include_colors else None
            has_marker_data = bool(trk.cues or bg.markers or bg.locked or t_color is not None)
            audio_path = Path(trk.file_path)

            if audio_path.is_file() and audio_path.suffix.lower() in (".mp3", ".flac", ".m4a", ".mp4", ".aac"):
                if not options.dry_run and has_marker_data:
                    try:
                        wrote = _write_serato_tags_to_audio(audio_path, trk.cues, t_color, bg)
                        if not wrote:
                            fallback_data[trk.canonical_path_key()] = self._build_fallback_entry(
                                trk, trk.cues, bg, t_color
                            )
                    except Exception as exc:
                        result.warnings.append(
                            f"Failed writing Serato audio tags to {trk.file_path}; using JSON fallback: {exc}"
                        )
                        fallback_data[trk.canonical_path_key()] = self._build_fallback_entry(
                            trk, trk.cues, bg, t_color
                        )
            else:
                if has_marker_data or not audio_path.is_file():
                    if not audio_path.is_file():
                        result.warnings.append(
                            f"Audio file missing on disk; stored markers in {_FALLBACK_FILENAME} fallback for {trk.file_path}"
                        )
                    fallback_data[trk.canonical_path_key()] = self._build_fallback_entry(
                        trk, trk.cues, bg, t_color
                    )

        if options.dry_run:
            return result

        # Write files to _Serato_ directory
        serato_dir.mkdir(parents=True, exist_ok=True)
        db_bytes = self._serialize_database(
            all_tracks, include_colors=options.include_colors, serato_dir=serato_dir
        )
        (serato_dir / "database V2").write_bytes(db_bytes)

        subcrates_dir = serato_dir / "Subcrates"
        subcrates_dir.mkdir(parents=True, exist_ok=True)
        if not options.incremental_merge:
            for old_crate in subcrates_dir.glob("*.crate"):
                old_crate.unlink(missing_ok=True)

        def _write_and_record_tree(
            nodes: list[PlaylistNode],
            parent_parts: list[str],
        ) -> list[dict[str, Any]]:
            recorded: list[dict[str, Any]] = []
            for node in nodes:
                seg = self._sanitize_crate_segment(node.name)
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
                    crate_name = "%%".join(parts) + ".crate"
                    (subcrates_dir / crate_name).write_bytes(
                        self._serialize_crate(node.track_ids, serato_dir=serato_dir)
                    )
                    recorded.append(
                        {
                            "name": node.name,
                            "is_folder": False,
                            "crate_parts": parts,
                        }
                    )
            return recorded

        order_file = serato_dir / _PLAYLIST_ORDER_FILENAME
        if options.include_playlists or (options.incremental_merge and merged_root.children):
            order_tree = _write_and_record_tree(merged_root.children, [])
            order_file.write_text(
                json.dumps({"version": 1, "tree": order_tree}, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
        else:
            order_file.unlink(missing_ok=True)

        if fallback_data:
            (serato_dir / _FALLBACK_FILENAME).write_text(
                json.dumps(fallback_data, indent=2),
                encoding="utf-8",
            )

        return result
