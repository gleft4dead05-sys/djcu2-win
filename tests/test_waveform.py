"""Unit and PySide6 GUI tests for 3-band RGB DJ waveforms."""

from __future__ import annotations

import base64
import math
import os
from pathlib import Path
import struct
import subprocess
import sys
import time
import wave

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from djcu2.adapters.engine_dj import encode_overview_waveform
from djcu2.adapters.rekordbox_usb import _extract_track_waveform_rgb
from djcu2.core.loudness import find_ffmpeg
from djcu2.core.model import BeatGrid, BeatMarker, CuePoint, CueType, FormatId, Library, RGBColor, Track
from djcu2.core.waveform import (
    WaveformData,
    clear_waveform_cache,
    compute_waveform_from_audio,
    extract_waveform_from_track_extra,
    get_cached_waveform,
    get_or_compute_waveform,
    resample_rgb_bytes,
    store_waveform_on_track,
    waveform_cache_size,
)
from djcu2.gui.audio_preview import AudioPreviewBar
from djcu2.gui.main_window import MainWindow
from djcu2.gui.theme import apply_theme
from djcu2.gui.waveform_widget import WaveformWidget


@pytest.fixture(scope="session")
def qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    if not app.styleSheet():
        apply_theme(app)
    return app


def _process_until(predicate, timeout_s: float = 10.0) -> None:
    app = QApplication.instance()
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if app is not None:
            app.processEvents()
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("Timed out waiting for async GUI waveform condition")


def _write_sine_wav(
    path: Path,
    segments: list[tuple[float, float, float]],
    *,
    sample_rate: int = 22050,
) -> Path:
    """Write sequential (freq_hz, duration_sec, amplitude_0_1) sine segments as 16-bit mono WAV."""
    frames = bytearray()
    for freq_hz, dur_sec, amp in segments:
        count = max(1, int(round(dur_sec * sample_rate)))
        peak = max(0.0, min(1.0, amp)) * 28000.0
        for i in range(count):
            val = int(round(peak * math.sin(2.0 * math.pi * freq_hz * (i / float(sample_rate)))))
            frames.extend(struct.pack("<h", max(-32767, min(32767, val))))

    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(frames))
    return path


def test_wav_3band_frequency_separation(tmp_path: Path) -> None:
    clear_waveform_cache()
    wav_path = _write_sine_wav(
        tmp_path / "three_bands.wav",
        [
            (95.0, 1.0, 0.9),    # First third: Bass (<250 Hz)
            (950.0, 1.0, 0.9),   # Middle third: Mid (250..2200 Hz)
            (4800.0, 1.0, 0.9),  # Final third: High (>2200 Hz)
        ],
    )

    wf = compute_waveform_from_audio(wav_path, target_columns=120, use_cache=False)
    assert wf is not None
    assert wf.columns == 120
    assert not wf.is_empty()
    assert wf.source == "audio_pcm"
    assert wf.duration_ms is not None and 2900.0 <= wf.duration_ms <= 3100.0

    # Sample interior of each third (avoiding crossover edges)
    bass_lo = sum(wf.low[10:30]) / 20.0
    bass_hi = sum(wf.high[10:30]) / 20.0
    assert bass_lo > bass_hi * 2.0

    mid_mi = sum(wf.mid[50:70]) / 20.0
    mid_lo = sum(wf.low[50:70]) / 20.0
    assert mid_mi > mid_lo

    hi_hi = sum(wf.high[90:110]) / 20.0
    hi_lo = sum(wf.low[90:110]) / 20.0
    assert hi_hi > hi_lo * 2.0


def test_mp3_waveform_decoding_via_bundled_ffmpeg(tmp_path: Path) -> None:
    ffmpeg = find_ffmpeg()
    if ffmpeg is None:
        pytest.skip("FFmpeg executable not found")

    wav_path = _write_sine_wav(tmp_path / "src.wav", [(120.0, 0.8, 0.8), (3500.0, 0.8, 0.8)])
    mp3_path = tmp_path / "encoded.mp3"
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    proc = subprocess.run(
        [str(ffmpeg), "-y", "-v", "error", "-i", str(wav_path), "-b:a", "128k", str(mp3_path)],
        capture_output=True,
        timeout=20,
        creationflags=flags,
    )
    assert proc.returncode == 0
    assert mp3_path.is_file()

    wf = compute_waveform_from_audio(mp3_path, target_columns=100, use_cache=False)
    assert wf is not None
    assert wf.columns == 100
    assert not wf.is_empty()
    assert sum(wf.low[:35]) > sum(wf.high[:35])
    assert sum(wf.high[65:]) > sum(wf.low[65:])


def test_waveform_cache_and_invalid_paths(tmp_path: Path) -> None:
    clear_waveform_cache()
    assert waveform_cache_size() == 0

    assert compute_waveform_from_audio("") is None
    assert compute_waveform_from_audio("https://example.com/preview.mp3") is None
    assert compute_waveform_from_audio(tmp_path / "does_not_exist.wav") is None

    wav_path = _write_sine_wav(tmp_path / "cached.wav", [(220.0, 0.5, 0.7)])
    wf1 = compute_waveform_from_audio(wav_path, target_columns=80, use_cache=True)
    assert wf1 is not None
    assert waveform_cache_size() == 1

    cached = get_cached_waveform(wav_path, target_columns=80)
    assert cached is wf1

    # Different target_columns shouldn't collide in cache
    wf2 = compute_waveform_from_audio(wav_path, target_columns=160, use_cache=True)
    assert wf2 is not None and wf2.columns == 160
    assert waveform_cache_size() == 2

    clear_waveform_cache()
    assert waveform_cache_size() == 0
    assert get_cached_waveform(wav_path, target_columns=80) is None


def test_track_extra_waveform_extract_resample_and_store_roundtrip() -> None:
    # Raw RGB bytes -> b64 & raw variants
    src_rgb = bytes([200, 120, 40] * 100)
    resampled = resample_rgb_bytes(src_rgb, 50)
    assert len(resampled) == 50 * 3

    tr_b64 = Track(
        track_id="t1",
        file_path="",
        duration_ms=120_000.0,
        extra={"waveform_overview_rgb_b64": base64.b64encode(src_rgb).decode("ascii")},
    )
    wf1 = extract_waveform_from_track_extra(tr_b64, target_columns=200)
    assert wf1 is not None
    assert wf1.columns == 200
    assert wf1.source == "stored_rgb"
    assert wf1.low[0] == 200 and wf1.mid[0] == 120 and wf1.high[0] == 40

    tr_raw = Track(
        track_id="t2",
        file_path="",
        extra={"waveform_overview_rgb": src_rgb},
    )
    wf2 = extract_waveform_from_track_extra(tr_raw, target_columns=100)
    assert wf2 is not None and wf2.columns == 100

    # Engine DJ overview blob decoding
    engine_blob = encode_overview_waveform(src_rgb, sample_rate=44100.0, total_samples=44100 * 120)
    assert engine_blob is not None
    tr_eng = Track(
        track_id="t3",
        file_path="",
        extra={"engine_overview_waveform": engine_blob},
    )
    wf3 = extract_waveform_from_track_extra(tr_eng, target_columns=64)
    assert wf3 is not None and wf3.columns == 64
    assert max(wf3.low) > 0

    # Store round-trip with Rekordbox USB extractor
    tr_dest = Track(track_id="t4", file_path="")
    store_waveform_on_track(tr_dest, wf1)
    rb_bytes = _extract_track_waveform_rgb(tr_dest)
    assert rb_bytes is not None
    assert len(rb_bytes) == 200 * 3


def test_waveform_widget_paint_seek_and_cues(qapp: QApplication) -> None:
    cue1 = CuePoint(
        cue_type=CueType.HOT_CUE,
        position_ms=15_000.0,
        name="Drop",
        slot=0,
        color=RGBColor(239, 68, 68),
    )
    loop1 = CuePoint(
        cue_type=CueType.LOOP,
        position_ms=45_000.0,
        end_ms=53_000.0,
        name="Break Loop",
    )
    tr = Track(
        track_id="w1",
        title="Pulse",
        artist="Artist",
        file_path="C:\\offline\\pulse.wav",
        duration_ms=60_000.0,
        cues=[cue1, loop1],
        beatgrid=BeatGrid(markers=[BeatMarker(position_ms=500.0, bpm=128.0, beat_number=1)]),
    )
    wf = WaveformData(
        columns=120,
        low=bytes([180 if i % 2 == 0 else 80 for i in range(120)]),
        mid=bytes([140 for _ in range(120)]),
        high=bytes([200 if i > 60 else 60 for i in range(120)]),
        duration_ms=60_000.0,
        source="stored_rgb",
    )

    widget = WaveformWidget()
    widget.resize(640, 80)
    widget.show()

    seeks: list[int] = []
    cue_clicks: list[CuePoint] = []
    widget.seek_requested.connect(seeks.append)
    widget.cue_clicked.connect(cue_clicks.append)

    widget.set_track(tr, mix_in_ms=8_000.0, mix_out_ms=52_000.0, waveform=wf)
    widget.set_position_ms(20_000, 60_000)
    qapp.processEvents()

    for mode in ("rgb", "blue", "neon"):
        widget.set_color_mode(mode)
        qapp.processEvents()
        pix = widget.grab()
        assert not pix.isNull()

    assert widget.cycle_color_mode() == "rgb"

    # Click directly on Cue 1 at 15s / 60s = 25% of lane width
    lane = widget._lane_rect()
    cue_x = widget._ms_to_x(15_000.0, lane, widget._effective_duration_ms())
    QTest.mouseClick(widget, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, QPointF(cue_x, lane.center().y()).toPoint())
    qapp.processEvents()
    assert len(cue_clicks) == 1
    assert cue_clicks[0] is cue1
    assert seeks[-1] == 15_000

    # Click midpoint (50% of lane) -> seek around 30_000ms
    mid_pt = QPointF(lane.left() + lane.width() * 0.5, lane.center().y()).toPoint()
    QTest.mouseClick(widget, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, mid_pt)
    qapp.processEvents()
    assert 29_000 <= seeks[-1] <= 31_000

    widget.close()


def test_audio_preview_bar_async_wav_and_mix_points(qapp: QApplication, tmp_path: Path) -> None:
    clear_waveform_cache()
    wav_path = _write_sine_wav(tmp_path / "preview.wav", [(110.0, 0.8, 0.85), (3000.0, 0.8, 0.85)])
    tr = Track(
        track_id="pv1",
        title="Preview Track",
        artist="Tester",
        file_path=str(wav_path),
        duration_ms=1600.0,
        cues=[CuePoint(cue_type=CueType.HOT_CUE, position_ms=400.0, name="Start", slot=0)],
    )

    bar = AudioPreviewBar()
    bar.resize(900, 160)
    bar.show()
    try:
        bar.set_track_context(tr, mix_in_ms=200.0, mix_out_ms=1200.0)
        _process_until(
            lambda: bar.waveform_widget.waveform is not None and not bar.waveform_widget.is_loading,
            timeout_s=5.0,
        )
        assert bar.waveform_widget.waveform is not None
        assert not bar.waveform_widget.waveform.is_empty()

        bar.update_mix_points(350.0, 1400.0)
        assert bar.waveform_widget._mix_in_ms == 350.0
        assert bar.waveform_widget._mix_out_ms == 1400.0

        bar.waveform_mode_btn.click()
        assert bar.waveform_widget.color_mode == "blue"
        assert bar.waveform_mode_btn.text() == "BLUE"
    finally:
        bar.shutdown()
        bar.close()


def test_mainwindow_inspector_loads_stored_and_wav_waveforms(qapp: QApplication, tmp_path: Path) -> None:
    clear_waveform_cache()
    wav_path = _write_sine_wav(tmp_path / "insp.wav", [(140.0, 0.6, 0.9), (4200.0, 0.6, 0.9)])
    stored_rgb = bytes([180, 90, 40] * 120)

    lib = Library(source_format=FormatId.REKORDBOX_XML, source_path=str(tmp_path / "lib.xml"))
    t_stored = Track(
        track_id="s1",
        title="Stored Wave",
        artist="DJ Stored",
        file_path="",
        duration_ms=180_000.0,
        extra={"waveform_overview_rgb_b64": base64.b64encode(stored_rgb).decode("ascii")},
    )
    t_local = Track(
        track_id="l1",
        title="Local WAV",
        artist="DJ Local",
        file_path=str(wav_path),
        duration_ms=1200.0,
    )
    lib.add_track(t_stored)
    lib.add_track(t_local)

    win = MainWindow(backup_dir=str(tmp_path / "backups"), auto_detect=False)
    win.show()
    try:
        win.set_library(lib)
        qapp.processEvents()

        # Select track with stored RGB waveform -> renders immediately
        for r in range(win.track_table.rowCount()):
            if "Stored Wave" in win.track_table.item(r, 0).text():
                win.track_table.selectRow(r)
                break
        qapp.processEvents()
        assert win.cue_timeline.waveform is not None
        assert win.cue_timeline.waveform.source == "stored_rgb"

        # Select local WAV track -> loads asynchronously via WaveformWorker
        for r in range(win.track_table.rowCount()):
            if "Local WAV" in win.track_table.item(r, 0).text():
                win.track_table.selectRow(r)
                break
        _process_until(
            lambda: (
                win.cue_timeline.waveform is not None
                and win.cue_timeline.waveform.source == "audio_pcm"
            ),
            timeout_s=5.0,
        )
        assert not win.cue_timeline.waveform.is_empty()

        # Switch color mode from inspector combo
        idx = win.inspector_waveform_mode_combo.findData("neon")
        win.inspector_waveform_mode_combo.setCurrentIndex(idx)
        assert win.cue_timeline.color_mode == "neon"
    finally:
        win.close()
