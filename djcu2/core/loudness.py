"""EBU R128 volume loudness measurement, ReplayGain tagging, and two-pass normalization."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Callable, Optional

from mutagen import File as MutagenFile
from mutagen.flac import FLAC
from mutagen.id3 import ID3, TXXX, ID3NoHeaderError
from mutagen.mp4 import MP4, MP4FreeForm
from mutagen.oggvorbis import OggVorbis

from djcu2.core.model import Library, Track


AUDIO_EXTENSIONS = {
    ".mp3",
    ".wav",
    ".aif",
    ".aiff",
    ".flac",
    ".m4a",
    ".mp4",
    ".aac",
    ".ogg",
}

REPLAYGAIN_REFERENCE_LUFS = -18.0
_SUBPROCESS_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
_FFMPEG_CHECKED: Optional[Path] = None
_FFMPEG_CHECKED_INIT = False


def _subprocess_kwargs() -> dict[str, int]:
    """Return platform-safe subprocess kwargs (CREATE_NO_WINDOW only on Windows)."""
    if sys.platform == "win32":
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if flags:
            return {"creationflags": int(flags)}
    return {}


@dataclass(frozen=True)
class LoudnessMeasurement:
    """Measured EBU R128 loudness statistics from FFmpeg loudnorm pass 1."""

    input_i: float
    input_tp: float
    input_lra: float
    input_thresh: float
    target_offset: float


def compute_gain_db(
    measured_lufs: float,
    target_lufs: float = -9.0,
    clamp_db: float = 24.0,
) -> float:
    """Compute bounded gain delta in dB needed to bring measured_lufs to target_lufs."""
    if not math.isfinite(measured_lufs) or not math.isfinite(target_lufs):
        return 0.0
    delta = target_lufs - measured_lufs
    bounded = max(-abs(clamp_db), min(abs(clamp_db), delta))
    return round(bounded, 3)


def gain_db_to_linear(gain_db: float) -> float:
    """Convert dB gain adjustment into linear multiplier (1.0 == unity)."""
    if not math.isfinite(gain_db):
        return 1.0
    return round(10.0 ** (gain_db / 20.0), 6)


def linear_to_gain_db(linear: float) -> Optional[float]:
    """Convert linear gain multiplier (> 0) into dB."""
    if not math.isfinite(linear) or linear <= 0.0:
        return None
    return round(20.0 * math.log10(linear), 3)


def _ffmpeg_supports_loudnorm(candidate: Path) -> bool:
    """Verify an FFmpeg binary exists and includes the loudnorm filter."""
    if not candidate.is_file():
        return False
    try:
        proc = subprocess.run(
            [str(candidate), "-hide_banner", "-filters"],
            capture_output=True,
            text=True,
            timeout=10,
            **_subprocess_kwargs(),
        )
        return proc.returncode == 0 and "loudnorm" in (proc.stdout + proc.stderr)
    except Exception:
        return False


def _is_windowsapps_stub(candidate: Path) -> bool:
    """Return True for Microsoft Store WindowsApps zero-byte app execution aliases."""
    if sys.platform != "win32":
        return False
    norm = str(candidate).replace("/", "\\").lower()
    if "\\windowsapps\\" not in norm:
        return False
    try:
        return candidate.stat().st_size == 0
    except OSError:
        return True


def find_ffmpeg(*, refresh: bool = False) -> Optional[Path]:
    """Locate a working FFmpeg executable supporting EBU R128 loudnorm.

    Checks ``DJCU2_FFMPEG_PATH``, bundled ``imageio_ffmpeg``, frozen ``_MEIPASS``
    binaries, and finally ``PATH`` (rejecting stripped stubs without ``loudnorm``).
    """
    global _FFMPEG_CHECKED, _FFMPEG_CHECKED_INIT
    if _FFMPEG_CHECKED_INIT and not refresh:
        return _FFMPEG_CHECKED

    is_win = sys.platform == "win32"
    candidates: list[Path] = []
    env_override = os.environ.get("DJCU2_FFMPEG_PATH")
    if env_override:
        candidates.append(Path(env_override))

    try:
        import imageio_ffmpeg  # type: ignore

        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe:
            candidates.append(Path(exe))
    except Exception:
        pass

    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        mp = Path(meipass)
        patterns = (
            (
                "imageio_ffmpeg/binaries/ffmpeg*.exe",
                "imageio_ffmpeg/binaries/ffmpeg*",
                "ffmpeg.exe",
                "ffmpeg",
            )
            if is_win
            else (
                "imageio_ffmpeg/binaries/ffmpeg*",
                "ffmpeg",
            )
        )
        for pattern in patterns:
            for found in sorted(mp.glob(pattern)):
                if not is_win and found.suffix.lower() == ".exe":
                    continue
                candidates.append(found)

    if not is_win:
        for mac_path in (
            Path("/opt/homebrew/bin/ffmpeg"),
            Path("/usr/local/bin/ffmpeg"),
            Path("/opt/local/bin/ffmpeg"),
        ):
            candidates.append(mac_path)

    which_ffmpeg = shutil.which("ffmpeg")
    if which_ffmpeg:
        candidates.append(Path(which_ffmpeg))

    seen: set[str] = set()
    resolved: Optional[Path] = None
    for cand in candidates:
        key = str(cand).lower() if is_win else str(cand)
        if key in seen:
            continue
        seen.add(key)
        if _is_windowsapps_stub(cand):
            continue
        if _ffmpeg_supports_loudnorm(cand):
            resolved = cand
            break

    _FFMPEG_CHECKED = resolved
    _FFMPEG_CHECKED_INIT = True
    return resolved


def parse_loudnorm_json(stderr: str) -> Optional[LoudnessMeasurement]:
    """Extract FFmpeg loudnorm JSON output block from stderr."""
    # Match the last JSON object in stderr emitted by loudnorm=...:print_format=json
    matches = re.findall(r"\{[^{}]*\"input_i\"[^{}]*\}", stderr, flags=re.DOTALL)
    if not matches:
        return None
    try:
        payload = json.loads(matches[-1])
        input_i = float(payload["input_i"])
        input_tp = float(payload["input_tp"])
        input_lra = float(payload["input_lra"])
        input_thresh = float(payload["input_thresh"])
        target_offset = float(payload["target_offset"])
    except (KeyError, TypeError, ValueError, json.JSONDecodeError):
        return None

    vals = (input_i, input_tp, input_lra, input_thresh, target_offset)
    if not all(math.isfinite(v) for v in vals):
        return None
    if input_i <= -70.0:
        return None

    return LoudnessMeasurement(
        input_i=input_i,
        input_tp=input_tp,
        input_lra=input_lra,
        input_thresh=input_thresh,
        target_offset=target_offset,
    )


def measure_loudness(
    file_path: Path,
    target_lufs: float = -9.0,
    true_peak_dbtp: float = -1.0,
    *,
    ffmpeg_path: Optional[Path] = None,
    timeout: int = 120,
) -> Optional[LoudnessMeasurement]:
    """Measure integrated LUFS, true peak dBTP, LRA, and threshold via FFmpeg loudnorm."""
    src = Path(file_path)
    if not src.is_file():
        return None

    ffmpeg = ffmpeg_path or find_ffmpeg()
    if ffmpeg is None:
        return None

    flt = f"loudnorm=I={target_lufs:.2f}:TP={true_peak_dbtp:.2f}:LRA=11:print_format=json"
    cmd = [
        str(ffmpeg),
        "-hide_banner",
        "-nostats",
        "-i",
        str(src),
        "-vn",
        "-af",
        flt,
        "-f",
        "null",
        "-",
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            **_subprocess_kwargs(),
        )
    except Exception:
        return None

    if proc.returncode != 0:
        return None
    return parse_loudnorm_json(proc.stderr)


def _probe_audio_stream_args(src: Path, dst_ext: str) -> list[str]:
    """Determine sample-rate and codec flags preserving source fidelity for dst_ext."""
    sample_rate = 44100
    bitrate = 320000
    bits_per_sample = 16
    try:
        mfile = MutagenFile(str(src))
        info = getattr(mfile, "info", None)
        if info is not None:
            sr = int(getattr(info, "sample_rate", 0) or 0)
            if sr in (44100, 48000, 88200, 96000):
                sample_rate = sr
            br = int(getattr(info, "bitrate", 0) or 0)
            if br > 0:
                bitrate = br
            bps = int(getattr(info, "bits_per_sample", 0) or 0)
            if bps > 0:
                bits_per_sample = bps
    except Exception:
        pass

    ext = dst_ext.lower()
    if ext == ".mp3":
        sr = 48000 if sample_rate > 48000 else sample_rate
        kbps = max(192, min(320, bitrate // 1000 if bitrate else 320))
        return ["-ar", str(sr), "-c:a", "libmp3lame", "-b:a", f"{kbps}k"]
    if ext in {".m4a", ".mp4"}:
        sr = 48000 if sample_rate > 48000 else sample_rate
        kbps = max(192, min(320, bitrate // 1000 if bitrate else 256))
        return ["-ar", str(sr), "-c:a", "aac", "-b:a", f"{kbps}k", "-movflags", "+faststart", "-f", "mp4"]
    if ext == ".aac":
        sr = 48000 if sample_rate > 48000 else sample_rate
        kbps = max(192, min(320, bitrate // 1000 if bitrate else 256))
        return ["-ar", str(sr), "-c:a", "aac", "-b:a", f"{kbps}k", "-f", "adts"]
    if ext == ".flac":
        return ["-ar", str(sample_rate), "-c:a", "flac"]
    if ext in {".aif", ".aiff"}:
        return ["-ar", str(sample_rate), "-c:a", "pcm_s16be", "-f", "aiff"]
    if ext == ".ogg":
        return ["-ar", str(sample_rate), "-c:a", "libvorbis", "-q:a", "8"]
    # .wav and fallback
    pcm_codec = "pcm_s24le" if bits_per_sample > 16 else "pcm_s16le"
    return ["-ar", str(sample_rate), "-c:a", pcm_codec]


def normalize_audio_file(
    src: Path,
    dst: Path,
    target_lufs: float = -9.0,
    true_peak_dbtp: float = -1.0,
    *,
    measurement: Optional[LoudnessMeasurement] = None,
    ffmpeg_path: Optional[Path] = None,
    timeout: int = 240,
) -> Optional[LoudnessMeasurement]:
    """Write a two-pass EBU R128 loudness-normalized copy of ``src`` to ``dst``.

    Strictly refuses in-place overwrites where ``src`` and ``dst`` resolve to
    the same path. Returns the pass-1 measurement used (if available).
    """
    src_path = Path(src)
    dst_path = Path(dst)
    if not src_path.is_file():
        raise FileNotFoundError(f"Source audio file not found: {src_path}")
    if src_path.resolve() == dst_path.resolve():
        raise ValueError("Refusing in-place audio overwrite; source and destination must differ")

    ffmpeg = ffmpeg_path or find_ffmpeg()
    if ffmpeg is None:
        raise RuntimeError("FFmpeg with loudnorm filter is unavailable")

    meas = measurement or measure_loudness(
        src_path,
        target_lufs=target_lufs,
        true_peak_dbtp=true_peak_dbtp,
        ffmpeg_path=ffmpeg,
        timeout=timeout,
    )

    if meas is not None:
        flt = (
            f"loudnorm=I={target_lufs:.2f}:TP={true_peak_dbtp:.2f}:LRA=11:"
            f"measured_I={meas.input_i:.4f}:measured_TP={meas.input_tp:.4f}:"
            f"measured_LRA={meas.input_lra:.4f}:measured_thresh={meas.input_thresh:.4f}:"
            f"offset={meas.target_offset:.4f}:linear=true"
        )
    else:
        flt = f"loudnorm=I={target_lufs:.2f}:TP={true_peak_dbtp:.2f}:LRA=11"

    dst_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dst_path.with_name(f".{dst_path.stem}.djcu2norm.{os.getpid()}{dst_path.suffix}")
    codec_args = _probe_audio_stream_args(src_path, dst_path.suffix)

    cmd = [
        str(ffmpeg),
        "-y",
        "-hide_banner",
        "-nostats",
        "-i",
        str(src_path),
        "-map",
        "0:a:0",
        "-vn",
        "-map_metadata",
        "0",
        "-af",
        flt,
        *codec_args,
        str(tmp_path),
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            **_subprocess_kwargs(),
        )
        if proc.returncode != 0 or not tmp_path.is_file() or tmp_path.stat().st_size == 0:
            raise RuntimeError(
                f"FFmpeg normalization failed for {src_path.name}: {proc.stderr[-500:]}"
            )
        os.replace(tmp_path, dst_path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass

    return meas


def _parse_db_value(raw: object) -> Optional[float]:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    m = re.search(r"[-+]?\d+(?:\.\d+)?", text)
    if not m:
        return None
    try:
        val = float(m.group(0))
        return val if math.isfinite(val) else None
    except ValueError:
        return None


def _parse_peak_to_dbtp(raw: object) -> Optional[float]:
    val = _parse_db_value(raw)
    if val is None or val <= 0.0:
        return None
    return round(20.0 * math.log10(val), 3)


def read_replaygain_from_audio(
    file_path: Path,
    target_lufs: float = -9.0,
) -> tuple[Optional[float], Optional[float], Optional[float]]:
    """Read loudness metadata ``(loudness_lufs, true_peak_dbtp, gain_db)`` from audio tags.

    Supports ID3 ``TXXX``, Vorbis/FLAC comments, and MP4 freeform iTunes atoms.
    """
    src = Path(file_path)
    if not src.is_file():
        return None, None, None

    tags_map: dict[str, str] = {}
    try:
        audio = MutagenFile(str(src))
    except Exception:
        return None, None, None
    if audio is None or getattr(audio, "tags", None) is None:
        return None, None, None

    tags = audio.tags
    if isinstance(tags, ID3) or hasattr(tags, "getall"):
        for key in list(tags.keys()):
            val = tags[key]
            if isinstance(val, TXXX):
                tags_map[val.desc.upper()] = str(val.text[0]) if val.text else ""
            else:
                tags_map[str(key).upper()] = str(val)
    elif isinstance(audio, MP4):
        for key, values in tags.items():
            if not values:
                continue
            v0 = values[0]
            if isinstance(v0, (bytes, MP4FreeForm)):
                text = bytes(v0).decode("utf-8", errors="ignore")
            else:
                text = str(v0)
            norm_key = key.split(":")[-1].upper()
            tags_map[norm_key] = text
    else:
        for key in list(tags.keys()):
            values = tags.get(key)
            if values:
                tags_map[str(key).upper()] = str(values[0])

    djcu2_lufs = _parse_db_value(tags_map.get("DJCU2_LOUDNESS_LUFS"))
    djcu2_tp = _parse_db_value(tags_map.get("DJCU2_TRUE_PEAK_DBTP"))
    rg_gain = _parse_db_value(tags_map.get("REPLAYGAIN_TRACK_GAIN"))
    rg_peak = _parse_peak_to_dbtp(tags_map.get("REPLAYGAIN_TRACK_PEAK"))

    loudness_lufs = djcu2_lufs
    if loudness_lufs is None and rg_gain is not None:
        loudness_lufs = round(REPLAYGAIN_REFERENCE_LUFS - rg_gain, 3)

    true_peak = djcu2_tp if djcu2_tp is not None else rg_peak
    gain_db = (
        compute_gain_db(loudness_lufs, target_lufs=target_lufs)
        if loudness_lufs is not None
        else None
    )
    return loudness_lufs, true_peak, gain_db


def write_replaygain_tags(
    file_path: Path,
    gain_db: float,
    true_peak_dbtp: Optional[float] = None,
    loudness_lufs: Optional[float] = None,
) -> bool:
    """Write standard ReplayGain 2.0 and DJCU2 loudness tags into MP3/FLAC/OGG/M4A."""
    src = Path(file_path)
    if not src.is_file():
        return False

    ext = src.suffix.lower()
    rg_gain = (
        round(REPLAYGAIN_REFERENCE_LUFS - loudness_lufs, 2)
        if loudness_lufs is not None
        else round(gain_db, 2)
    )
    rg_gain_str = f"{rg_gain:+.2f} dB"
    peak_linear = (
        round(10.0 ** (true_peak_dbtp / 20.0), 6)
        if true_peak_dbtp is not None and math.isfinite(true_peak_dbtp)
        else 1.0
    )
    peak_str = f"{peak_linear:.6f}"

    try:
        if ext == ".mp3":
            try:
                id3 = ID3(str(src))
            except ID3NoHeaderError:
                id3 = ID3()
            _set_id3_txxx(id3, "REPLAYGAIN_TRACK_GAIN", rg_gain_str)
            _set_id3_txxx(id3, "REPLAYGAIN_TRACK_PEAK", peak_str)
            _set_id3_txxx(id3, "DJCU2_GAIN_DB", f"{gain_db:+.3f}")
            if loudness_lufs is not None:
                _set_id3_txxx(id3, "DJCU2_LOUDNESS_LUFS", f"{loudness_lufs:.3f}")
            if true_peak_dbtp is not None:
                _set_id3_txxx(id3, "DJCU2_TRUE_PEAK_DBTP", f"{true_peak_dbtp:.3f}")
            id3.save(str(src))
            return True

        if ext == ".flac":
            flac = FLAC(str(src))
            flac["REPLAYGAIN_TRACK_GAIN"] = [rg_gain_str]
            flac["REPLAYGAIN_TRACK_PEAK"] = [peak_str]
            flac["DJCU2_GAIN_DB"] = [f"{gain_db:+.3f}"]
            if loudness_lufs is not None:
                flac["DJCU2_LOUDNESS_LUFS"] = [f"{loudness_lufs:.3f}"]
            if true_peak_dbtp is not None:
                flac["DJCU2_TRUE_PEAK_DBTP"] = [f"{true_peak_dbtp:.3f}"]
            flac.save()
            return True

        if ext == ".ogg":
            ogg = OggVorbis(str(src))
            ogg["REPLAYGAIN_TRACK_GAIN"] = [rg_gain_str]
            ogg["REPLAYGAIN_TRACK_PEAK"] = [peak_str]
            ogg["DJCU2_GAIN_DB"] = [f"{gain_db:+.3f}"]
            if loudness_lufs is not None:
                ogg["DJCU2_LOUDNESS_LUFS"] = [f"{loudness_lufs:.3f}"]
            if true_peak_dbtp is not None:
                ogg["DJCU2_TRUE_PEAK_DBTP"] = [f"{true_peak_dbtp:.3f}"]
            ogg.save()
            return True

        if ext in {".m4a", ".mp4"}:
            mp4 = MP4(str(src))
            mp4["----:com.apple.iTunes:replaygain_track_gain"] = [
                MP4FreeForm(rg_gain_str.encode("utf-8"))
            ]
            mp4["----:com.apple.iTunes:replaygain_track_peak"] = [
                MP4FreeForm(peak_str.encode("utf-8"))
            ]
            mp4["----:com.apple.iTunes:DJCU2_GAIN_DB"] = [
                MP4FreeForm(f"{gain_db:+.3f}".encode("utf-8"))
            ]
            if loudness_lufs is not None:
                mp4["----:com.apple.iTunes:DJCU2_LOUDNESS_LUFS"] = [
                    MP4FreeForm(f"{loudness_lufs:.3f}".encode("utf-8"))
                ]
            if true_peak_dbtp is not None:
                mp4["----:com.apple.iTunes:DJCU2_TRUE_PEAK_DBTP"] = [
                    MP4FreeForm(f"{true_peak_dbtp:.3f}".encode("utf-8"))
                ]
            mp4.save()
            return True
    except Exception:
        return False

    return False


def _set_id3_txxx(id3: ID3, desc: str, text: str) -> None:
    id3.delall(f"TXXX:{desc}")
    id3.add(TXXX(encoding=3, desc=desc, text=[text]))


class LoudnessNormalizer:
    """Measures and normalizes track loudness across a DJ library."""

    def __init__(self, ffmpeg_path: Optional[Path] = None) -> None:
        self.ffmpeg_path = ffmpeg_path or find_ffmpeg()

    def analyze_library(
        self,
        library: Library,
        *,
        target_lufs: float = -9.0,
        true_peak_dbtp: float = -1.0,
        write_replaygain_tags_to_files: bool = False,
        dry_run: bool = False,
        progress_cb: Optional[Callable[[int, int, Track], None]] = None,
    ) -> tuple[int, dict[str, LoudnessMeasurement]]:
        """Populate loudness/gain metadata on ``library.tracks`` without modifying audio."""
        measurements: dict[str, LoudnessMeasurement] = {}
        tag_cache: dict[str, tuple[Optional[float], Optional[float], Optional[float]]] = {}
        analyzed_count = 0
        total = len(library.tracks)

        for idx, track in enumerate(library.tracks.values(), start=1):
            src = Path(track.file_path) if track.file_path else None
            src_key = str(src.resolve()) if src and src.is_file() else None

            if track.loudness_lufs is not None:
                track.gain_db = compute_gain_db(track.loudness_lufs, target_lufs=target_lufs)
                analyzed_count += 1
            elif src_key is not None and src is not None:
                meas = measurements.get(src_key)
                if meas is None and self.ffmpeg_path is not None:
                    meas = measure_loudness(
                        src,
                        target_lufs=target_lufs,
                        true_peak_dbtp=true_peak_dbtp,
                        ffmpeg_path=self.ffmpeg_path,
                    )
                    if meas is not None:
                        measurements[src_key] = meas

                if meas is not None:
                    track.loudness_lufs = round(meas.input_i, 3)
                    track.true_peak_dbtp = round(meas.input_tp, 3)
                    track.gain_db = compute_gain_db(meas.input_i, target_lufs=target_lufs)
                    analyzed_count += 1
                else:
                    if src_key not in tag_cache:
                        tag_cache[src_key] = read_replaygain_from_audio(
                            src, target_lufs=target_lufs
                        )
                    rg_lufs, rg_tp, rg_gain = tag_cache[src_key]
                    if rg_lufs is not None:
                        track.loudness_lufs = rg_lufs
                        track.true_peak_dbtp = rg_tp
                        track.gain_db = rg_gain
                        analyzed_count += 1
                    elif track.gain_db is not None:
                        analyzed_count += 1
            elif track.gain_db is not None:
                analyzed_count += 1

            if (
                write_replaygain_tags_to_files
                and not dry_run
                and src is not None
                and src.is_file()
                and track.gain_db is not None
            ):
                write_replaygain_tags(
                    src,
                    gain_db=track.gain_db,
                    true_peak_dbtp=track.true_peak_dbtp,
                    loudness_lufs=track.loudness_lufs,
                )

            if progress_cb is not None:
                progress_cb(idx, total, track)

        return analyzed_count, measurements

    def normalize_library_audio(
        self,
        library: Library,
        output_dir: Path,
        *,
        target_lufs: float = -9.0,
        true_peak_dbtp: float = -1.0,
        dry_run: bool = False,
        measurements: Optional[dict[str, LoudnessMeasurement]] = None,
        progress_cb: Optional[Callable[[int, int, Track], None]] = None,
    ) -> int:
        """Write normalized copies of library tracks into ``output_dir`` and update file_path.

        Original audio files are strictly untouched.
        """
        out_root = Path(output_dir)
        meas_cache = dict(measurements or {})
        processed_files: dict[str, Path] = {}
        used_names: set[str] = set()
        normalized_count = 0
        total = len(library.tracks)

        if not dry_run:
            out_root.mkdir(parents=True, exist_ok=True)

        for idx, track in enumerate(library.tracks.values(), start=1):
            src = Path(track.file_path) if track.file_path else None
            if src is None or not src.is_file() or src.suffix.lower() not in AUDIO_EXTENSIONS:
                if progress_cb is not None:
                    progress_cb(idx, total, track)
                continue

            src_key = str(src.resolve())
            dst = processed_files.get(src_key)
            if dst is None:
                candidate = out_root / src.name
                if candidate.name.lower() in used_names:
                    short_hash = hashlib.sha1(src_key.encode("utf-8")).hexdigest()[:8]
                    candidate = out_root / f"{src.stem}_{short_hash}{src.suffix}"
                used_names.add(candidate.name.lower())

                if not dry_run:
                    used_meas = normalize_audio_file(
                        src,
                        candidate,
                        target_lufs=target_lufs,
                        true_peak_dbtp=true_peak_dbtp,
                        measurement=meas_cache.get(src_key),
                        ffmpeg_path=self.ffmpeg_path,
                    )
                    if used_meas is not None:
                        meas_cache[src_key] = used_meas

                processed_files[src_key] = candidate
                dst = candidate

            track.file_path = str(dst)
            track.loudness_lufs = round(target_lufs, 3)
            track.true_peak_dbtp = round(true_peak_dbtp, 3)
            track.gain_db = 0.0
            normalized_count += 1

            if progress_cb is not None:
                progress_cb(idx, total, track)

        return normalized_count
