"""3-band RGB DJ waveform extraction, decoding, resampling, and caching."""

from __future__ import annotations

from array import array
import base64
from collections import OrderedDict
from dataclasses import dataclass
import math
import os
from pathlib import Path
import subprocess
import sys
import threading
from typing import Optional
import wave

from djcu2.core.loudness import find_ffmpeg
from djcu2.core.model import Track

DEFAULT_WAVEFORM_COLUMNS = 400
_WAVEFORM_SAMPLE_RATE = 11025
_MAX_CACHE_ENTRIES = 256


def _subprocess_kwargs() -> dict[str, int]:
    """Return Windows-only subprocess kwargs (omitting creationflags on macOS/Linux)."""
    if sys.platform == "win32":
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if flags:
            return {"creationflags": int(flags)}
    return {}

_WAVEFORM_CACHE: OrderedDict[tuple[str, int, int, int], "WaveformData"] = OrderedDict()
_CACHE_LOCK = threading.Lock()


@dataclass(frozen=True)
class WaveformData:
    """Normalized 3-band (Low/Mid/High) overview waveform suitable for DJ rendering."""

    columns: int
    low: bytes
    mid: bytes
    high: bytes
    duration_ms: Optional[float] = None
    source: str = "audio_pcm"

    def to_rgb_bytes(self) -> bytes:
        """Encode as interleaved [low, mid, high] bytes (0..255 per column)."""
        n = min(self.columns, len(self.low), len(self.mid), len(self.high))
        if n <= 0:
            return b""
        out = bytearray(n * 3)
        lo = self.low
        mi = self.mid
        hi = self.high
        for i in range(n):
            ofs = i * 3
            out[ofs] = lo[i]
            out[ofs + 1] = mi[i]
            out[ofs + 2] = hi[i]
        return bytes(out)

    def is_empty(self) -> bool:
        """Return True if waveform has zero columns or all-zero energy."""
        if self.columns <= 0 or not self.low or not self.mid or not self.high:
            return True
        return not (any(self.low) or any(self.mid) or any(self.high))

    @classmethod
    def from_rgb_bytes(
        cls,
        rgb_bytes: bytes,
        *,
        target_columns: Optional[int] = None,
        duration_ms: Optional[float] = None,
        source: str = "stored_rgb",
    ) -> Optional["WaveformData"]:
        """Build WaveformData from interleaved [low, mid, high] bytes."""
        if not rgb_bytes or len(rgb_bytes) < 3:
            return None
        usable = (len(rgb_bytes) // 3) * 3
        trimmed = bytes(rgb_bytes[:usable])
        if target_columns is not None and target_columns > 0 and (usable // 3) != target_columns:
            trimmed = resample_rgb_bytes(trimmed, target_columns)
        cols = len(trimmed) // 3
        if cols <= 0:
            return None
        low = bytes(trimmed[0 : cols * 3 : 3])
        mid = bytes(trimmed[1 : cols * 3 : 3])
        high = bytes(trimmed[2 : cols * 3 : 3])
        return cls(
            columns=cols,
            low=low,
            mid=mid,
            high=high,
            duration_ms=duration_ms,
            source=source,
        )


def resample_rgb_bytes(rgb_bytes: bytes, target_columns: int) -> bytes:
    """Resample interleaved [low, mid, high] RGB bytes using peak-hold downsampling."""
    src_cols = len(rgb_bytes) // 3
    if src_cols <= 0 or target_columns <= 0:
        return b"\x00" * (max(0, target_columns) * 3)
    if src_cols == target_columns:
        return bytes(rgb_bytes[: src_cols * 3])

    out = bytearray(target_columns * 3)
    if src_cols > target_columns:
        for i in range(target_columns):
            start = (i * src_cols) // target_columns
            end = ((i + 1) * src_cols) // target_columns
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
        for i in range(target_columns):
            src_idx = min(src_cols - 1, (i * src_cols) // target_columns)
            so = src_idx * 3
            do = i * 3
            out[do] = rgb_bytes[so]
            out[do + 1] = rgb_bytes[so + 1]
            out[do + 2] = rgb_bytes[so + 2]
    return bytes(out)


def extract_waveform_from_track_extra(
    track: Track,
    *,
    target_columns: int = DEFAULT_WAVEFORM_COLUMNS,
) -> Optional[WaveformData]:
    """Extract an existing overview RGB waveform from ``track.extra`` if present."""
    if not track.extra:
        return None

    b64_val = track.extra.get("waveform_overview_rgb_b64")
    if isinstance(b64_val, str) and b64_val:
        try:
            decoded = base64.b64decode(b64_val, validate=False)
            wf = WaveformData.from_rgb_bytes(
                decoded,
                target_columns=target_columns,
                duration_ms=track.duration_ms,
                source="stored_rgb",
            )
            if wf is not None and not wf.is_empty():
                return wf
        except Exception:
            pass

    raw_val = track.extra.get("waveform_overview_rgb")
    if isinstance(raw_val, (bytes, bytearray)):
        wf = WaveformData.from_rgb_bytes(
            bytes(raw_val),
            target_columns=target_columns,
            duration_ms=track.duration_ms,
            source="stored_rgb",
        )
        if wf is not None and not wf.is_empty():
            return wf

    engine_blob = track.extra.get("engine_overview_waveform")
    if isinstance(engine_blob, (bytes, bytearray)) and len(engine_blob) >= 10:
        try:
            from djcu2.adapters.engine_dj import decode_overview_waveform

            rgb_bytes, _spe = decode_overview_waveform(bytes(engine_blob))
            wf = WaveformData.from_rgb_bytes(
                rgb_bytes,
                target_columns=target_columns,
                duration_ms=track.duration_ms,
                source="stored_rgb",
            )
            if wf is not None and not wf.is_empty():
                return wf
        except Exception:
            pass

    return None


def store_waveform_on_track(track: Track, waveform: WaveformData) -> None:
    """Persist interleaved RGB waveform bytes on ``track.extra`` for downstream exports."""
    rgb = waveform.to_rgb_bytes()
    if rgb:
        track.extra["waveform_overview_rgb_b64"] = base64.b64encode(rgb).decode("ascii")


def _file_cache_key(
    file_path: str | Path,
    target_columns: int,
) -> Optional[tuple[str, int, int, int]]:
    raw = str(file_path or "").strip()
    if not raw or raw.lower().startswith(("http://", "https://")):
        return None
    try:
        p = Path(raw).resolve()
        st = p.stat()
    except OSError:
        return None
    if not p.is_file() or st.st_size <= 0:
        return None
    return (str(p).lower(), int(st.st_mtime_ns), int(st.st_size), int(target_columns))


def get_cached_waveform(
    file_path: str | Path,
    *,
    target_columns: int = DEFAULT_WAVEFORM_COLUMNS,
) -> Optional[WaveformData]:
    """Return cached WaveformData for ``file_path`` if mtime & size still match."""
    key = _file_cache_key(file_path, target_columns)
    if key is None:
        return None
    with _CACHE_LOCK:
        hit = _WAVEFORM_CACHE.get(key)
        if hit is not None:
            _WAVEFORM_CACHE.move_to_end(key)
        return hit


def clear_waveform_cache() -> None:
    """Clear the in-memory waveform LRU cache."""
    with _CACHE_LOCK:
        _WAVEFORM_CACHE.clear()


def waveform_cache_size() -> int:
    """Return the current number of entries in the waveform cache."""
    with _CACHE_LOCK:
        return len(_WAVEFORM_CACHE)


def _store_cached_waveform(key: tuple[str, int, int, int], wf: WaveformData) -> None:
    with _CACHE_LOCK:
        _WAVEFORM_CACHE[key] = wf
        _WAVEFORM_CACHE.move_to_end(key)
        while len(_WAVEFORM_CACHE) > _MAX_CACHE_ENTRIES:
            _WAVEFORM_CACHE.popitem(last=False)


def _read_wav_pcm_mono_s16(file_path: Path) -> Optional[tuple[array, int]]:
    """Fast pure-stdlib PCM decoder for standard 16-bit mono/stereo WAV files."""
    if file_path.suffix.lower() != ".wav":
        return None
    try:
        with wave.open(str(file_path), "rb") as wf:
            comptype = wf.getcomptype()
            sampwidth = wf.getsampwidth()
            nchannels = wf.getnchannels()
            sr = wf.getframerate()
            nframes = wf.getnframes()
            if comptype != "NONE" or sampwidth != 2 or nchannels not in (1, 2):
                return None
            if nframes <= 0 or sr < 8000 or sr > 96000:
                return None
            # Avoid pulling huge (>50 MB) uncompressed PCM WAVs into RAM; fall back to downsampled FFmpeg decode.
            if nframes * nchannels * sampwidth > 50_000_000:
                return None
            raw = wf.readframes(nframes)
    except Exception:
        return None

    samples = array("h")
    samples.frombytes(raw)
    if sys.byteorder != "little":
        samples.byteswap()

    if nchannels == 2:
        total_pairs = len(samples) // 2
        mono = array("h", [0]) * total_pairs
        for i in range(total_pairs):
            mono[i] = (samples[2 * i] + samples[2 * i + 1]) >> 1
        samples = mono

    return samples, sr


def _decode_pcm_mono_s16(
    file_path: Path,
    *,
    sample_rate: int = _WAVEFORM_SAMPLE_RATE,
    ffmpeg_path: Optional[Path] = None,
    timeout: int = 30,
) -> Optional[tuple[array, int]]:
    """Decode local audio into signed 16-bit mono PCM samples + sample rate."""
    wav_decoded = _read_wav_pcm_mono_s16(file_path)
    if wav_decoded is not None:
        return wav_decoded

    exe = Path(ffmpeg_path) if ffmpeg_path is not None else find_ffmpeg()
    if exe is None or not exe.is_file():
        return None

    cmd = [
        str(exe),
        "-v",
        "error",
        "-i",
        str(file_path),
        "-vn",
        "-ac",
        "1",
        "-ar",
        str(sample_rate),
        "-f",
        "s16le",
        "-",
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            timeout=timeout,
            **_subprocess_kwargs(),
        )
    except Exception:
        return None

    if proc.returncode != 0 or len(proc.stdout) < 2:
        return None

    usable = (len(proc.stdout) // 2) * 2
    samples = array("h")
    samples.frombytes(proc.stdout[:usable])
    if sys.byteorder != "little":
        samples.byteswap()
    return samples, sample_rate


def _analyze_pcm_3band(
    samples: array,
    sample_rate: int,
    target_columns: int = DEFAULT_WAVEFORM_COLUMNS,
) -> Optional[WaveformData]:
    """Compute normalized 3-band (Low <250Hz, Mid 250-2200Hz, High >2200Hz) peaks."""
    n_samples = len(samples)
    if n_samples <= 0 or sample_rate <= 0 or target_columns <= 0:
        return None

    duration_ms = (float(n_samples) / float(sample_rate)) * 1000.0
    dt_low = 2.0 * math.pi * 250.0
    alpha_low = dt_low / (float(sample_rate) + dt_low)
    dt_hi = 2.0 * math.pi * 2200.0
    alpha_hi = dt_hi / (float(sample_rate) + dt_hi)

    low_vals = [0.0] * target_columns
    mid_vals = [0.0] * target_columns
    high_vals = [0.0] * target_columns

    max_window = 512
    global_max = 0.0

    for col in range(target_columns):
        start = (col * n_samples) // target_columns
        end = ((col + 1) * n_samples) // target_columns
        if end <= start:
            end = min(n_samples, start + 1)

        seg_len = end - start
        if seg_len > max_window:
            mid_idx = (start + end) // 2
            w_start = max(0, mid_idx - (max_window // 2))
            w_end = min(n_samples, w_start + max_window)
        else:
            w_start = start
            w_end = end

        w_len = w_end - w_start
        if w_len <= 0:
            continue

        warmup = 8 if w_len > 32 else 0
        x0 = float(samples[w_start])
        lp = x0
        lp_hi = x0

        pk_lo = 0.0
        pk_mi = 0.0
        pk_hi = 0.0
        sq_lo = 0.0
        sq_mi = 0.0
        sq_hi = 0.0
        counted = 0

        for idx in range(w_start, w_end):
            x = float(samples[idx])
            lp += alpha_low * (x - lp)
            lp_hi += alpha_hi * (x - lp_hi)
            mi = lp_hi - lp
            hi = x - lp_hi

            if idx - w_start < warmup:
                continue

            alo = abs(lp)
            ami = abs(mi)
            ahi = abs(hi)
            if alo > pk_lo:
                pk_lo = alo
            if ami > pk_mi:
                pk_mi = ami
            if ahi > pk_hi:
                pk_hi = ahi
            sq_lo += lp * lp
            sq_mi += mi * mi
            sq_hi += hi * hi
            counted += 1

        if counted <= 0:
            continue

        inv = 1.0 / float(counted)
        val_lo = 0.65 * pk_lo + 0.35 * math.sqrt(sq_lo * inv)
        val_mi = 0.65 * pk_mi + 0.35 * math.sqrt(sq_mi * inv)
        val_hi = 0.65 * pk_hi + 0.35 * math.sqrt(sq_hi * inv)

        low_vals[col] = val_lo
        mid_vals[col] = val_mi
        high_vals[col] = val_hi

        col_peak = max(val_lo, val_mi, val_hi)
        if col_peak > global_max:
            global_max = col_peak

    if global_max <= 1e-6:
        zeros = b"\x00" * target_columns
        return WaveformData(
            columns=target_columns,
            low=zeros,
            mid=zeros,
            high=zeros,
            duration_ms=duration_ms,
            source="audio_pcm",
        )

    low_bytes = bytearray(target_columns)
    mid_bytes = bytearray(target_columns)
    high_bytes = bytearray(target_columns)
    inv_max = 1.0 / global_max
    gamma = 0.82

    for col in range(target_columns):
        low_bytes[col] = min(255, int(round(((low_vals[col] * inv_max) ** gamma) * 255.0)))
        mid_bytes[col] = min(255, int(round(((mid_vals[col] * inv_max) ** gamma) * 255.0)))
        high_bytes[col] = min(255, int(round(((high_vals[col] * inv_max) ** gamma) * 255.0)))

    return WaveformData(
        columns=target_columns,
        low=bytes(low_bytes),
        mid=bytes(mid_bytes),
        high=bytes(high_bytes),
        duration_ms=duration_ms,
        source="audio_pcm",
    )


def compute_waveform_from_audio(
    file_path: str | Path,
    *,
    target_columns: int = DEFAULT_WAVEFORM_COLUMNS,
    ffmpeg_path: Optional[Path] = None,
    timeout: int = 30,
    use_cache: bool = True,
) -> Optional[WaveformData]:
    """Decode local audio file and compute its 3-band RGB WaveformData."""
    key = _file_cache_key(file_path, target_columns)
    if key is None:
        return None

    if use_cache:
        with _CACHE_LOCK:
            cached = _WAVEFORM_CACHE.get(key)
            if cached is not None:
                _WAVEFORM_CACHE.move_to_end(key)
                return cached

    decoded = _decode_pcm_mono_s16(
        Path(file_path),
        sample_rate=_WAVEFORM_SAMPLE_RATE,
        ffmpeg_path=ffmpeg_path,
        timeout=timeout,
    )
    if decoded is None:
        return None

    samples, sr = decoded
    wf = _analyze_pcm_3band(samples, sr, target_columns=target_columns)
    if wf is None:
        return None

    if use_cache:
        _store_cached_waveform(key, wf)
    return wf


def get_or_compute_waveform(
    track: Track,
    *,
    target_columns: int = DEFAULT_WAVEFORM_COLUMNS,
    store_on_track: bool = False,
    use_cache: bool = True,
) -> Optional[WaveformData]:
    """Return stored overview waveform from ``track.extra`` or compute from local audio."""
    stored = extract_waveform_from_track_extra(track, target_columns=target_columns)
    if stored is not None:
        return stored

    wf = compute_waveform_from_audio(
        track.file_path,
        target_columns=target_columns,
        use_cache=use_cache,
    )
    if wf is not None and store_on_track:
        store_waveform_on_track(track, wf)
    return wf
