"""Tests for EBU R128 loudness measurement, ReplayGain tags, normalization, and USB sync."""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
import struct
import subprocess
import wave

import pytest

from djcu2.adapters import get_adapter
from djcu2.cli import build_parser, _build_conversion_options
from djcu2.core.engine import ConversionEngine
from djcu2.core.loudness import (
    LoudnessNormalizer,
    compute_gain_db,
    find_ffmpeg,
    gain_db_to_linear,
    linear_to_gain_db,
    measure_loudness,
    normalize_audio_file,
    parse_loudnorm_json,
    read_replaygain_from_audio,
    write_replaygain_tags,
)
from djcu2.core.model import (
    ConversionOptions,
    CuePoint,
    CueType,
    FormatId,
    Library,
    NormalizationMode,
    PlaylistNode,
    Track,
)
from djcu2.core.usb import DualUSBOptions, DualUSBSyncEngine, DualUSBSyncMode


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_sine_wav(path: Path, *, amplitude: float = 0.08, seconds: float = 4.0, freq: float = 440.0) -> Path:
    """Create a 16-bit 44.1 kHz stereo WAV sine tone for deterministic LUFS testing."""
    sr = 44100
    n_frames = int(sr * seconds)
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        frames = bytearray()
        peak = int(32767 * max(0.001, min(0.95, amplitude)))
        for i in range(n_frames):
            val = int(peak * math.sin(2.0 * math.pi * freq * i / sr))
            frames.extend(struct.pack("<hh", val, val))
        wf.writeframes(bytes(frames))
    return path


def _encode_audio_via_ffmpeg(wav_src: Path, dst: Path) -> Path:
    ffmpeg = find_ffmpeg()
    assert ffmpeg is not None
    dst.parent.mkdir(parents=True, exist_ok=True)
    ext = dst.suffix.lower()
    args = [str(ffmpeg), "-y", "-hide_banner", "-nostats", "-i", str(wav_src)]
    if ext == ".mp3":
        args.extend(["-c:a", "libmp3lame", "-b:a", "192k", str(dst)])
    elif ext == ".flac":
        args.extend(["-c:a", "flac", str(dst)])
    elif ext in {".m4a", ".mp4"}:
        args.extend(["-c:a", "aac", "-b:a", "192k", str(dst)])
    else:
        args.append(str(dst))
    subprocess.run(args, check=True, capture_output=True)
    return dst


def test_find_ffmpeg_supports_loudnorm() -> None:
    ffmpeg = find_ffmpeg(refresh=True)
    assert ffmpeg is not None
    assert ffmpeg.is_file()


def test_math_and_parse_loudnorm_json() -> None:
    assert compute_gain_db(-20.0, -9.0) == pytest.approx(11.0, abs=0.01)
    assert compute_gain_db(-5.0, -9.0) == pytest.approx(-4.0, abs=0.01)
    assert compute_gain_db(-50.0, -9.0, clamp_db=24.0) == pytest.approx(24.0, abs=0.01)

    lin = gain_db_to_linear(-6.0206)
    assert lin == pytest.approx(0.5, abs=0.01)
    assert linear_to_gain_db(lin) == pytest.approx(-6.02, abs=0.05)

    sample_stderr = """
    [Parsed_loudnorm_0 @ 000001]
    {
        "input_i" : "-24.12",
        "input_tp" : "-22.00",
        "input_lra" : "0.00",
        "input_thresh" : "-34.12",
        "output_i" : "-9.00",
        "target_offset" : "0.00"
    }
    """
    m = parse_loudnorm_json(sample_stderr)
    assert m is not None
    assert m.input_i == pytest.approx(-24.12, abs=0.01)
    assert m.input_tp == pytest.approx(-22.0, abs=0.01)


def test_measure_and_two_pass_normalize_preserves_original(tmp_path: Path) -> None:
    src = _write_sine_wav(tmp_path / "quiet.wav", amplitude=0.06, seconds=4.0)
    src_hash = _sha256(src)

    with pytest.raises(ValueError):
        normalize_audio_file(src, src)

    meas_before = measure_loudness(src, target_lufs=-9.0, true_peak_dbtp=-1.0)
    assert meas_before is not None
    assert meas_before.input_i < -15.0

    dst = tmp_path / "normalized" / "quiet.wav"
    normalize_audio_file(src, dst, target_lufs=-9.0, true_peak_dbtp=-1.0, measurement=meas_before)

    assert _sha256(src) == src_hash
    assert dst.is_file()

    meas_after = measure_loudness(dst, target_lufs=-9.0, true_peak_dbtp=-1.0)
    assert meas_after is not None
    assert abs(meas_after.input_i - (-9.0)) <= 1.5
    assert meas_after.input_tp <= -0.5


def test_replaygain_tag_roundtrip_mp3_flac_m4a(tmp_path: Path) -> None:
    wav = _write_sine_wav(tmp_path / "base.wav", amplitude=0.1, seconds=3.5)
    for ext in (".mp3", ".flac", ".m4a"):
        audio = _encode_audio_via_ffmpeg(wav, tmp_path / f"track{ext}")
        ok = write_replaygain_tags(
            audio,
            gain_db=3.5,
            true_peak_dbtp=-1.2,
            loudness_lufs=-12.5,
        )
        assert ok is True
        lufs, tp, gain = read_replaygain_from_audio(audio, target_lufs=-9.0)
        assert lufs == pytest.approx(-12.5, abs=0.05)
        assert tp == pytest.approx(-1.2, abs=0.1)
        assert gain == pytest.approx(3.5, abs=0.05)


def test_adapter_loudness_metadata_roundtrips(tmp_path: Path) -> None:
    src = Library(source_format=FormatId.TRAKTOR_NML, source_path="in.nml")
    src.add_track(
        Track(
            track_id="t1",
            file_path=str(tmp_path / "song.mp3"),
            title="Test Loudness Track",
            artist="DJ Tester",
            bpm=128.0,
            musical_key="8A",
            loudness_lufs=-12.4,
            true_peak_dbtp=-0.8,
            gain_db=3.4,
            cues=[CuePoint(position_ms=1000.0, cue_type=CueType.HOT_CUE, slot=0)],
        )
    )
    src.root_playlist.children.append(
        PlaylistNode(name="Set 1", track_ids=["t1"])
    )
    opts = ConversionOptions()

    # 1. Traktor NML
    nml_path = tmp_path / "collection.nml"
    get_adapter(FormatId.TRAKTOR_NML).write(src, str(nml_path), opts)
    nml_back = get_adapter(FormatId.TRAKTOR_NML).read(str(nml_path))
    t_nml = next(iter(nml_back.tracks.values()))
    assert t_nml.loudness_lufs == pytest.approx(-12.4, abs=0.01)
    assert t_nml.true_peak_dbtp == pytest.approx(-0.8, abs=0.01)
    assert t_nml.gain_db == pytest.approx(3.4, abs=0.01)

    # 2. VirtualDJ XML (linear Volume <-> dB)
    vdj_path = tmp_path / "database.xml"
    get_adapter(FormatId.VIRTUALDJ).write(src, str(vdj_path), opts)
    vdj_back = get_adapter(FormatId.VIRTUALDJ).read(str(vdj_path))
    t_vdj = next(iter(vdj_back.tracks.values()))
    assert t_vdj.gain_db == pytest.approx(3.4, abs=0.02)

    # 3. djay Pro SQLite & JSON
    djay_db = tmp_path / "MediaLibrary.db"
    get_adapter(FormatId.DJAY_PRO).write(src, str(djay_db), opts)
    djay_db_back = get_adapter(FormatId.DJAY_PRO).read(str(djay_db))
    t_djay_db = next(iter(djay_db_back.tracks.values()))
    assert t_djay_db.loudness_lufs == pytest.approx(-12.4, abs=0.01)
    assert t_djay_db.gain_db == pytest.approx(3.4, abs=0.01)

    djay_json = tmp_path / "library.json"
    get_adapter(FormatId.DJAY_PRO).write(src, str(djay_json), opts)
    djay_json_back = get_adapter(FormatId.DJAY_PRO).read(str(djay_json))
    t_djay_js = next(iter(djay_json_back.tracks.values()))
    assert t_djay_js.loudness_lufs == pytest.approx(-12.4, abs=0.01)
    assert t_djay_js.gain_db == pytest.approx(3.4, abs=0.01)

    # 4. iTunes XML (Volume Adjustment)
    it_xml = tmp_path / "iTunes.xml"
    get_adapter(FormatId.ITUNES_XML).write(src, str(it_xml), opts)
    it_back = get_adapter(FormatId.ITUNES_XML).read(str(it_xml))
    t_it = next(iter(it_back.tracks.values()))
    assert t_it.gain_db == pytest.approx(3.4, abs=0.1)

    # 5. Serato fallback markers
    serato_dir = tmp_path / "_Serato_"
    get_adapter(FormatId.SERATO).write(src, str(serato_dir), opts)
    serato_back = get_adapter(FormatId.SERATO).read(str(serato_dir))
    t_ser = next(iter(serato_back.tracks.values()))
    assert t_ser.loudness_lufs == pytest.approx(-12.4, abs=0.01)
    assert t_ser.gain_db == pytest.approx(3.4, abs=0.01)

    # 6. DJCU2 Archive
    arc = tmp_path / "backup.djcu2"
    get_adapter(FormatId.DJCU_ARCHIVE).write(src, str(arc), opts)
    arc_back = get_adapter(FormatId.DJCU_ARCHIVE).read(str(arc))
    t_arc = next(iter(arc_back.tracks.values()))
    assert t_arc.loudness_lufs == pytest.approx(-12.4, abs=0.01)
    assert t_arc.gain_db == pytest.approx(3.4, abs=0.01)


def test_conversion_engine_metadata_and_audio_modes(tmp_path: Path) -> None:
    wav_src = _write_sine_wav(tmp_path / "source" / "quiet_track.wav", amplitude=0.06, seconds=3.5)
    mp3_src = _encode_audio_via_ffmpeg(wav_src, tmp_path / "source" / "quiet_track.mp3")
    mp3_hash = _sha256(mp3_src)

    lib = Library(source_format=FormatId.REKORDBOX_XML, source_path="in.xml")
    lib.add_track(
        Track(
            track_id="1",
            file_path=str(mp3_src),
            title="Quiet Track",
            artist="Producer",
            bpm=126.0,
            musical_key="8A",
        )
    )
    lib.root_playlist.children.append(PlaylistNode(name="Club", track_ids=["1"]))

    engine = ConversionEngine()

    # Mode: METADATA only (do not touch audio file unless ReplayGain requested)
    nml_meta = tmp_path / "out_meta" / "collection.nml"
    rep_meta = engine.convert_library(
        lib,
        [(FormatId.TRAKTOR_NML, str(nml_meta))],
        ConversionOptions(
            normalization_mode=NormalizationMode.METADATA,
            target_lufs=-9.0,
            true_peak_dbtp=-1.0,
            create_backup=False,
        ),
    )
    assert rep_meta.tracks_normalized_metadata == 1
    assert rep_meta.tracks_normalized_audio == 0
    assert _sha256(mp3_src) == mp3_hash
    read_meta = get_adapter(FormatId.TRAKTOR_NML).read(str(nml_meta))
    tr_meta = next(iter(read_meta.tracks.values()))
    assert tr_meta.loudness_lufs is not None and tr_meta.loudness_lufs < -14.0
    assert tr_meta.gain_db is not None and tr_meta.gain_db > 4.0

    # Mode: BOTH -> writes normalized audio copies into normalized_audio_dir without touching source
    norm_dir = tmp_path / "norm_audio"
    nml_both = tmp_path / "out_both" / "collection.nml"
    rep_both = engine.convert_library(
        lib,
        [(FormatId.TRAKTOR_NML, str(nml_both))],
        ConversionOptions(
            normalization_mode=NormalizationMode.BOTH,
            target_lufs=-9.0,
            true_peak_dbtp=-1.0,
            write_replaygain_tags=True,
            normalized_audio_dir=str(norm_dir),
            create_backup=False,
        ),
    )
    assert rep_both.tracks_normalized_metadata == 1
    assert rep_both.tracks_normalized_audio == 1
    assert _sha256(mp3_src) == mp3_hash

    copied_mp3 = norm_dir / "quiet_track.mp3"
    assert copied_mp3.is_file()
    m_norm = measure_loudness(copied_mp3, target_lufs=-9.0, true_peak_dbtp=-1.0)
    assert m_norm is not None
    assert abs(m_norm.input_i - (-9.0)) <= 1.5

    read_both = get_adapter(FormatId.TRAKTOR_NML).read(str(nml_both))
    tr_both = next(iter(read_both.tracks.values()))
    assert tr_both.gain_db == pytest.approx(0.0, abs=0.01)


def test_dual_usb_sync_normalizes_usb_copy_and_respects_manifest(tmp_path: Path) -> None:
    src_mp3 = _encode_audio_via_ffmpeg(
        _write_sine_wav(tmp_path / "src" / "quiet.wav", amplitude=0.06, seconds=3.5),
        tmp_path / "src" / "quiet.mp3",
    )
    src_hash = _sha256(src_mp3)

    lib = Library(source_format=FormatId.TRAKTOR_NML, source_path="in.nml")
    lib.add_track(
        Track(
            track_id="u1",
            file_path=str(src_mp3),
            title="USB Normalize Track",
            artist="DJ USB",
            album="Crate",
            bpm=128.0,
            musical_key="8A",
            duration_ms=3500.0,
        )
    )
    lib.root_playlist.children.append(PlaylistNode(name="USB Set", track_ids=["u1"]))

    usb_root = tmp_path / "USB_STICK"
    usb_root.mkdir()

    sync_engine = DualUSBSyncEngine()
    rep1 = sync_engine.sync(
        str(usb_root),
        DualUSBOptions(
            mode=DualUSBSyncMode.DUAL_FROM_SOURCE,
            audio_subdir="Contents",
            copy_audio_files=True,
            conversion_options=ConversionOptions(
                normalization_mode=NormalizationMode.BOTH,
                target_lufs=-9.0,
                true_peak_dbtp=-1.0,
                write_replaygain_tags=True,
                create_backup=False,
            ),
        ),
        source_library=lib,
    )
    assert rep1.success is True
    assert rep1.audio_files_normalized == 1
    assert rep1.audio_files_copied == 1
    assert _sha256(src_mp3) == src_hash

    usb_mp3 = usb_root / "Contents" / "DJ USB" / "Crate" / "quiet.mp3"
    assert usb_mp3.is_file()
    meas_usb = measure_loudness(usb_mp3, target_lufs=-9.0, true_peak_dbtp=-1.0)
    assert meas_usb is not None
    assert abs(meas_usb.input_i - (-9.0)) <= 1.5

    manifest = json.loads((usb_root / "DJCU2_USB_MANIFEST.json").read_text(encoding="utf-8"))
    rel_key = "Contents/DJ USB/Crate/quiet.mp3"
    assert manifest["audio_files"][rel_key]["normalized"] is True
    assert manifest["audio_files"][rel_key]["target_lufs"] == -9.0

    # Second run with identical target_lufs skips re-encoding
    rep2 = sync_engine.sync(
        str(usb_root),
        DualUSBOptions(
            mode=DualUSBSyncMode.DUAL_FROM_SOURCE,
            audio_subdir="Contents",
            copy_audio_files=True,
            conversion_options=ConversionOptions(
                normalization_mode=NormalizationMode.BOTH,
                target_lufs=-9.0,
                true_peak_dbtp=-1.0,
                create_backup=False,
            ),
        ),
        source_library=lib,
    )
    assert rep2.success is True
    assert rep2.audio_files_skipped_existing == 1
    assert rep2.audio_files_normalized == 0

    # Changing target_lufs triggers re-normalization
    rep3 = sync_engine.sync(
        str(usb_root),
        DualUSBOptions(
            mode=DualUSBSyncMode.DUAL_FROM_SOURCE,
            audio_subdir="Contents",
            copy_audio_files=True,
            conversion_options=ConversionOptions(
                normalization_mode=NormalizationMode.AUDIO,
                target_lufs=-12.0,
                true_peak_dbtp=-1.0,
                create_backup=False,
            ),
        ),
        source_library=lib,
    )
    assert rep3.success is True
    assert rep3.audio_files_normalized == 1
    meas_usb2 = measure_loudness(usb_mp3, target_lufs=-12.0, true_peak_dbtp=-1.0)
    assert meas_usb2 is not None
    assert abs(meas_usb2.input_i - (-12.0)) <= 1.5


def test_cli_and_gui_normalization_options(tmp_path: Path) -> None:
    parser = build_parser()
    args = parser.parse_args(
        [
            "convert",
            "--demo",
            "--to",
            f"rekordbox_xml={tmp_path / 'out.xml'}",
            "--normalize",
            "both",
            "--target-lufs",
            "-10.5",
            "--true-peak",
            "-1.5",
            "--write-replaygain-tags",
            "--normalize-audio-dir",
            str(tmp_path / "audio"),
        ]
    )
    opts = _build_conversion_options(args)
    assert opts.normalization_mode == NormalizationMode.BOTH
    assert opts.target_lufs == -10.5
    assert opts.true_peak_dbtp == -1.5
    assert opts.write_replaygain_tags is True
    assert opts.normalized_audio_dir == str(tmp_path / "audio")

    # GUI smoke check with QT_QPA_PLATFORM=offscreen
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    from djcu2.gui.main_window import MainWindow

    app = QApplication.instance() or QApplication([])
    win = MainWindow()
    assert win.target_lufs_spin.value() == pytest.approx(-9.0, abs=0.01)
    assert win.true_peak_spin.value() == pytest.approx(-1.0, abs=0.01)
    assert win.dual_usb_panel.target_lufs_spin.value() == pytest.approx(-9.0, abs=0.01)
    assert win.dual_usb_panel.true_peak_spin.value() == pytest.approx(-1.0, abs=0.01)

    win.norm_mode_combo.setCurrentIndex(3)  # BOTH
    win.target_lufs_spin.setValue(-11.0)
    win.write_replaygain_chk.setChecked(True)
    gui_opts = win.build_conversion_options()
    assert gui_opts.normalization_mode == NormalizationMode.BOTH
    assert gui_opts.target_lufs == pytest.approx(-11.0, abs=0.01)
    assert gui_opts.write_replaygain_tags is True

    win.dual_usb_panel.norm_mode_combo.setCurrentIndex(2)  # AUDIO
    usb_opts = win.dual_usb_panel.build_options()
    assert usb_opts.conversion_options.normalization_mode == NormalizationMode.AUDIO
    assert usb_opts.conversion_options.target_lufs == pytest.approx(-9.0, abs=0.01)
    win.close()
