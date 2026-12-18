"""Dual-deck QtMultimedia audio preview controller and compact studio transport bar."""

from __future__ import annotations

import math
import time
from pathlib import Path
from typing import Optional

from PySide6.QtCore import QObject, Qt, QTimer, QUrl, Signal
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSlider,
    QVBoxLayout,
    QWidget,
)

from djcu2.core.model import CuePoint, CueType, Track
from djcu2.core.waveform import extract_waveform_from_track_extra, get_cached_waveform
from djcu2.gui.theme import COLORS
from djcu2.gui.waveform_widget import WaveformWidget
from djcu2.gui.widgets import _FlowLayout, format_ms_short, make_badge
from djcu2.gui.worker import WaveformWorker

try:
    from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer

    _HAS_MULTIMEDIA = True
except Exception:  # pragma: no cover - defensive fallback if QtMultimedia binary missing
    QAudioOutput = None  # type: ignore[assignment,misc]
    QMediaPlayer = None  # type: ignore[assignment,misc]
    _HAS_MULTIMEDIA = False


_STATE_LABELS = {
    "stopped": ("Stopped", "neutral"),
    "playing": ("Playing", "accent"),
    "paused": ("Paused", "warning"),
    "transition": ("Transition", "dynamic"),
    "mashup": ("Mashup", "dynamic"),
}


class SetAudioPreviewController(QObject):
    """Dual-deck QMediaPlayer controller with transition crossfading."""

    playback_state_changed = Signal(str)
    position_changed = Signal(int, int)
    track_loaded = Signal(str)
    error_occurred = Signal(str)

    def __init__(self, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self.deck_a: Optional[QMediaPlayer] = None
        self.deck_b: Optional[QMediaPlayer] = None
        self.audio_a: Optional[QAudioOutput] = None
        self.audio_b: Optional[QAudioOutput] = None
        self._available: bool = False

        self._master_volume: float = 0.8
        self._state: str = "stopped"
        self._active_deck: str = "a"
        self._current_title: str = ""
        self._current_path: str = ""
        self._path_b: str = ""

        self._pending_seek_a: Optional[int] = None
        self._pending_seek_b: Optional[int] = None
        self._pending_tail_offset_a: Optional[int] = None

        self._is_transitioning: bool = False
        self._is_mashup: bool = False
        self._mashup_balance: float = 0.5
        self._switching_source: bool = False
        self._fade_duration_ms: int = 10_000
        self._fade_elapsed_ms: int = 0
        self._fade_started_mono: Optional[float] = None
        self._fade_timer = QTimer(self)
        self._fade_timer.setInterval(50)
        self._fade_timer.timeout.connect(self._on_fade_tick)

        self._init_decks()

    def _init_decks(self) -> None:
        if not _HAS_MULTIMEDIA or QMediaPlayer is None or QAudioOutput is None:
            self._available = False
            return
        try:
            self.audio_a = QAudioOutput(self)
            self.audio_b = QAudioOutput(self)
            self.audio_a.setVolume(self._master_volume)
            self.audio_b.setVolume(0.0)

            self.deck_a = QMediaPlayer(self)
            self.deck_b = QMediaPlayer(self)
            self.deck_a.setAudioOutput(self.audio_a)
            self.deck_b.setAudioOutput(self.audio_b)

            self.deck_a.positionChanged.connect(lambda pos: self._on_deck_position("a", pos))
            self.deck_b.positionChanged.connect(lambda pos: self._on_deck_position("b", pos))
            self.deck_a.durationChanged.connect(lambda dur: self._on_deck_duration("a", dur))
            self.deck_b.durationChanged.connect(lambda dur: self._on_deck_duration("b", dur))
            self.deck_a.mediaStatusChanged.connect(lambda st: self._on_media_status("a", st))
            self.deck_b.mediaStatusChanged.connect(lambda st: self._on_media_status("b", st))
            self.deck_a.playbackStateChanged.connect(lambda st: self._on_playback_state("a", st))
            self.deck_b.playbackStateChanged.connect(lambda st: self._on_playback_state("b", st))
            self.deck_a.errorOccurred.connect(self._on_media_error)
            self.deck_b.errorOccurred.connect(self._on_media_error)

            self._available = True
        except Exception as exc:  # pragma: no cover - headless audio backend failure
            self.deck_a = None
            self.deck_b = None
            self.audio_a = None
            self.audio_b = None
            self._available = False
            self.error_occurred.emit(f"Audio preview unavailable: {exc}")

    @property
    def is_available(self) -> bool:
        return self._available

    @property
    def state(self) -> str:
        return self._state

    @property
    def volume_percent(self) -> int:
        return int(round(self._master_volume * 100))

    @property
    def current_path(self) -> str:
        return self._current_path

    @property
    def mashup_balance(self) -> float:
        return self._mashup_balance

    def _apply_mashup_volumes(self) -> None:
        bal = max(0.0, min(1.0, float(self._mashup_balance)))
        vol_a = self._master_volume * math.cos(bal * math.pi / 2.0)
        vol_b = self._master_volume * math.sin(bal * math.pi / 2.0)
        if self.audio_a is not None:
            self.audio_a.setVolume(max(0.0, min(1.0, vol_a)))
        if self.audio_b is not None:
            self.audio_b.setVolume(max(0.0, min(1.0, vol_b)))

    def set_mashup_balance(self, balance: float) -> None:
        """Set dual-deck mashup crossfader balance (0.0 = Deck A solo, 0.5 = 50/50, 1.0 = Deck B solo)."""
        self._mashup_balance = max(0.0, min(1.0, float(balance)))
        if self._is_mashup:
            self._apply_mashup_volumes()

    def _set_state(self, new_state: str) -> None:
        if new_state != self._state:
            self._state = new_state
            self.playback_state_changed.emit(new_state)

    def _active_player(self) -> Optional[QMediaPlayer]:
        return self.deck_b if self._active_deck == "b" else self.deck_a

    def _on_media_error(self, _error: object, error_string: str) -> None:
        msg = error_string.strip() or "Audio playback error."
        self.error_occurred.emit(msg)

    def _apply_pending_seek(self, deck_name: str) -> None:
        player = self.deck_a if deck_name == "a" else self.deck_b
        if player is None:
            return
        if deck_name == "a":
            if self._pending_tail_offset_a is not None:
                dur = player.duration()
                if dur > 0:
                    target = max(0, int(dur - self._pending_tail_offset_a))
                    self._pending_tail_offset_a = None
                    if target > 0:
                        player.setPosition(target)
                    return
            if self._pending_seek_a is not None:
                target = self._pending_seek_a
                self._pending_seek_a = None
                player.setPosition(max(0, target))
        else:
            if self._pending_seek_b is not None:
                target = self._pending_seek_b
                self._pending_seek_b = None
                player.setPosition(max(0, target))

    def _on_media_status(self, deck_name: str, status: object) -> None:
        if QMediaPlayer is None:
            return
        if status in (
            QMediaPlayer.MediaStatus.LoadedMedia,
            QMediaPlayer.MediaStatus.BufferedMedia,
        ):
            self._apply_pending_seek(deck_name)
        elif status == QMediaPlayer.MediaStatus.EndOfMedia:
            if self._is_mashup:
                other = self.deck_b if deck_name == "a" else self.deck_a
                if (
                    other is None
                    or other.playbackState() != QMediaPlayer.PlaybackState.PlayingState
                ):
                    self._is_mashup = False
                    self._set_state("stopped")
            elif not self._is_transitioning and deck_name == self._active_deck:
                self._set_state("stopped")

    def _on_deck_duration(self, deck_name: str, duration: int) -> None:
        if duration > 0:
            self._apply_pending_seek(deck_name)
        if deck_name == self._active_deck:
            player = self._active_player()
            pos = player.position() if player is not None else 0
            self.position_changed.emit(int(pos), int(max(0, duration)))

    def _on_deck_position(self, deck_name: str, pos: int) -> None:
        if deck_name == self._active_deck:
            player = self._active_player()
            dur = player.duration() if player is not None else 0
            self.position_changed.emit(int(max(0, pos)), int(max(0, dur)))

    def _on_playback_state(self, deck_name: str, playback_state: object) -> None:
        if QMediaPlayer is None:
            return
        if self._is_transitioning or self._switching_source:
            return
        if self._is_mashup:
            if playback_state == QMediaPlayer.PlaybackState.PlayingState:
                self._set_state("mashup")
            elif playback_state == QMediaPlayer.PlaybackState.StoppedState:
                a_stopped = (
                    self.deck_a is None
                    or self.deck_a.playbackState() == QMediaPlayer.PlaybackState.StoppedState
                )
                b_stopped = (
                    self.deck_b is None
                    or self.deck_b.playbackState() == QMediaPlayer.PlaybackState.StoppedState
                )
                if a_stopped and b_stopped:
                    self._is_mashup = False
                    self._set_state("stopped")
            return
        if deck_name != self._active_deck:
            return
        if playback_state == QMediaPlayer.PlaybackState.PlayingState:
            self._set_state("playing")
        elif playback_state == QMediaPlayer.PlaybackState.PausedState:
            self._set_state("paused")
        elif playback_state == QMediaPlayer.PlaybackState.StoppedState:
            self._set_state("stopped")

    def play_track(self, file_path: str, *, title: str = "", start_ms: int = 0) -> None:
        """Load and play a local file or remote stream URL on Deck A starting at start_ms."""
        path_str = (file_path or "").strip()
        is_remote = path_str.lower().startswith(("http://", "https://"))
        if not path_str or (not is_remote and not Path(path_str).is_file()):
            self.error_occurred.emit(f"Audio file not found: {path_str or '(empty)'}")
            return
        if not self._available or self.deck_a is None or self.audio_a is None:
            self.error_occurred.emit("QtMultimedia audio playback is unavailable in this environment.")
            return

        self._fade_timer.stop()
        self._is_transitioning = False
        self._is_mashup = False
        if self.deck_b is not None:
            self.deck_b.stop()
            self.deck_b.setSource(QUrl())
        if self.audio_b is not None:
            self.audio_b.setVolume(0.0)

        display_title = title.strip() or (path_str if is_remote else Path(path_str).name)
        self._current_title = display_title
        self._current_path = path_str
        self._path_b = ""
        self._active_deck = "a"

        start_clamped = max(0, int(start_ms))
        self._pending_tail_offset_a = None
        self._pending_seek_a = start_clamped if start_clamped > 0 else None

        self.audio_a.setVolume(self._master_volume)
        self._switching_source = True
        try:
            qurl = QUrl(path_str) if is_remote else QUrl.fromLocalFile(str(Path(path_str).resolve()))
            self.deck_a.setSource(qurl)
            if start_clamped > 0:
                self.deck_a.setPosition(start_clamped)
            self.deck_a.play()
        finally:
            self._switching_source = False

        self._set_state("playing")
        self.track_loaded.emit(display_title)

    def toggle_play_pause(self) -> None:
        """Toggle between playing and paused (or replay current track if stopped)."""
        if not self._available:
            self.error_occurred.emit("QtMultimedia audio playback is unavailable.")
            return

        if self._state in ("playing", "transition", "mashup"):
            if self._is_transitioning:
                self._fade_elapsed_ms = self._current_fade_elapsed_ms()
                self._fade_started_mono = None
                self._fade_timer.stop()
                if self.deck_a is not None:
                    self.deck_a.pause()
                if self.deck_b is not None:
                    self.deck_b.pause()
            elif self._is_mashup:
                if self.deck_a is not None:
                    self.deck_a.pause()
                if self.deck_b is not None:
                    self.deck_b.pause()
            else:
                player = self._active_player()
                if player is not None:
                    player.pause()
            self._set_state("paused")
            return

        if self._state == "paused":
            if self._is_transitioning:
                if self.deck_a is not None:
                    self.deck_a.play()
                if self.deck_b is not None:
                    self.deck_b.play()
                self._fade_started_mono = time.monotonic()
                self._fade_timer.start()
                self._set_state("transition")
            elif self._is_mashup:
                self._apply_mashup_volumes()
                if self.deck_a is not None:
                    self.deck_a.play()
                if self.deck_b is not None:
                    self.deck_b.play()
                self._set_state("mashup")
            else:
                player = self._active_player()
                if player is not None:
                    player.play()
                self._set_state("playing")
            return

        # Stopped: restart loaded track if we have one
        if self._current_path and Path(self._current_path).is_file():
            self.play_track(self._current_path, title=self._current_title, start_ms=0)

    def stop(self) -> None:
        """Stop playback and transition timers cleanly."""
        self._fade_timer.stop()
        self._fade_started_mono = None
        self._fade_elapsed_ms = 0
        self._is_transitioning = False
        self._is_mashup = False
        self._pending_seek_a = None
        self._pending_seek_b = None
        self._pending_tail_offset_a = None

        if self.deck_a is not None:
            self.deck_a.stop()
        if self.deck_b is not None:
            self.deck_b.stop()

        player = self._active_player()
        dur = player.duration() if player is not None else 0
        self._set_state("stopped")
        self.position_changed.emit(0, int(max(0, dur)))

    def seek_ms(self, ms: int) -> None:
        """Seek the active deck to ms."""
        player = self._active_player()
        if player is None:
            return
        dur = player.duration()
        target = max(0, int(ms))
        if dur > 0:
            target = min(target, dur)
        player.setPosition(target)
        self.position_changed.emit(target, int(max(0, dur)))

    def skip_ms(self, delta_ms: int) -> None:
        """Seek the active deck relative to its current position."""
        player = self._active_player()
        if player is None:
            return
        self.seek_ms(player.position() + int(delta_ms))

    def _current_fade_elapsed_ms(self) -> int:
        if self._fade_started_mono is None:
            return self._fade_elapsed_ms
        delta = int(round((time.monotonic() - self._fade_started_mono) * 1000.0))
        return self._fade_elapsed_ms + max(0, delta)

    def set_volume(self, percent: int) -> None:
        """Set master output volume from 0..100."""
        clamped = max(0, min(100, int(percent)))
        self._master_volume = clamped / 100.0
        if not self._available:
            return
        if self._is_transitioning:
            t = min(1.0, self._current_fade_elapsed_ms() / max(1, self._fade_duration_ms))
            if self.audio_a is not None:
                self.audio_a.setVolume(self._master_volume * (1.0 - t))
            if self.audio_b is not None:
                self.audio_b.setVolume(self._master_volume * t)
        elif self._is_mashup:
            self._apply_mashup_volumes()
        else:
            if self._active_deck == "b" and self.audio_b is not None:
                self.audio_b.setVolume(self._master_volume)
            elif self.audio_a is not None:
                self.audio_a.setVolume(self._master_volume)

    def preview_mashup(
        self,
        path_a: str,
        path_b: str,
        *,
        start_a_ms: float = 0.0,
        start_b_ms: float = 0.0,
        balance: float = 0.5,
        label_a: str = "",
        label_b: str = "",
    ) -> None:
        """Play Deck A and Deck B simultaneously with live equal-power crossfader balance."""
        if not path_a or not Path(path_a).is_file():
            self.error_occurred.emit(f"Mashup Track A not found: {path_a or '(empty)'}")
            return
        if not path_b or not Path(path_b).is_file():
            self.error_occurred.emit(f"Mashup Track B not found: {path_b or '(empty)'}")
            return
        if (
            not self._available
            or self.deck_a is None
            or self.deck_b is None
            or self.audio_a is None
            or self.audio_b is None
        ):
            self.error_occurred.emit("QtMultimedia audio playback is unavailable in this environment.")
            return

        self._fade_timer.stop()
        self._fade_started_mono = None
        self._fade_elapsed_ms = 0
        self._is_transitioning = False
        self._is_mashup = True
        self._mashup_balance = max(0.0, min(1.0, float(balance)))

        disp_a = label_a.strip() or Path(path_a).name
        disp_b = label_b.strip() or Path(path_b).name
        self._current_title = f"Mashup: {disp_a} + {disp_b}"
        self._current_path = path_a
        self._path_b = path_b
        self._active_deck = "a"

        start_a = max(0, int(start_a_ms))
        start_b = max(0, int(start_b_ms))
        self._pending_tail_offset_a = None
        self._pending_seek_a = start_a if start_a > 0 else None
        self._pending_seek_b = start_b if start_b > 0 else None

        self._switching_source = True
        try:
            self.deck_a.stop()
            self.deck_b.stop()

            self._apply_mashup_volumes()

            self.deck_a.setSource(QUrl.fromLocalFile(str(Path(path_a).resolve())))
            if self._pending_seek_a:
                self.deck_a.setPosition(self._pending_seek_a)

            self.deck_b.setSource(QUrl.fromLocalFile(str(Path(path_b).resolve())))
            if self._pending_seek_b:
                self.deck_b.setPosition(self._pending_seek_b)

            self.deck_a.play()
            self.deck_b.play()
        finally:
            self._switching_source = False

        self._set_state("mashup")
        self.track_loaded.emit(self._current_title)

    def preview_transition(
        self,
        path_a: str,
        path_b: str,
        *,
        mix_out_ms: Optional[float] = None,
        mix_in_ms: Optional[float] = None,
        overlap_sec: float = 16.0,
        label_a: str = "",
        label_b: str = "",
    ) -> None:
        """Crossfade Deck A near mix_out_ms into Deck B starting at mix_in_ms."""
        if not path_a or not Path(path_a).is_file():
            self.error_occurred.emit(f"Transition Track A not found: {path_a or '(empty)'}")
            return
        if not path_b or not Path(path_b).is_file():
            self.error_occurred.emit(f"Transition Track B not found: {path_b or '(empty)'}")
            return
        if (
            not self._available
            or self.deck_a is None
            or self.deck_b is None
            or self.audio_a is None
            or self.audio_b is None
        ):
            self.error_occurred.emit("QtMultimedia audio playback is unavailable in this environment.")
            return

        self._fade_timer.stop()
        self._is_mashup = False
        self._is_transitioning = True
        self.deck_a.stop()
        self.deck_b.stop()

        disp_a = label_a.strip() or Path(path_a).name
        disp_b = label_b.strip() or Path(path_b).name
        self._current_title = f"Mix: {disp_a} -> {disp_b}"
        self._current_path = path_a
        self._path_b = path_b
        self._active_deck = "a"

        if mix_out_ms is not None and mix_out_ms > 0:
            start_a = max(0, int(mix_out_ms - 4000))
            self._pending_seek_a = start_a if start_a > 0 else None
            self._pending_tail_offset_a = None
        else:
            start_a = 0
            self._pending_seek_a = None
            self._pending_tail_offset_a = 12_000

        start_b = max(0, int(mix_in_ms)) if (mix_in_ms is not None and mix_in_ms > 0) else 0
        self._pending_seek_b = start_b if start_b > 0 else None

        self.audio_a.setVolume(self._master_volume)
        self.audio_b.setVolume(0.0)

        self.deck_a.setSource(QUrl.fromLocalFile(str(Path(path_a).resolve())))
        if self._pending_seek_a:
            self.deck_a.setPosition(self._pending_seek_a)

        self.deck_b.setSource(QUrl.fromLocalFile(str(Path(path_b).resolve())))
        if self._pending_seek_b:
            self.deck_b.setPosition(self._pending_seek_b)

        fade_sec = max(0.5, min(float(overlap_sec), 10.0)) if overlap_sec > 0 else 1.0
        self._fade_duration_ms = int(round(fade_sec * 1000.0))
        self._fade_elapsed_ms = 0
        self._fade_started_mono = time.monotonic()

        self.deck_a.play()
        self.deck_b.play()
        self._fade_timer.start()

        self._set_state("transition")
        self.track_loaded.emit(self._current_title)

    def _on_fade_tick(self) -> None:
        if not self._is_transitioning:
            self._fade_timer.stop()
            return
        elapsed = self._current_fade_elapsed_ms()
        t = min(1.0, elapsed / max(1, self._fade_duration_ms))

        if self.audio_a is not None:
            self.audio_a.setVolume(self._master_volume * (1.0 - t))
        if self.audio_b is not None:
            self.audio_b.setVolume(self._master_volume * t)

        if t >= 1.0:
            self._fade_timer.stop()
            self._fade_started_mono = None
            self._fade_elapsed_ms = 0
            self._is_transitioning = False
            self._active_deck = "b"
            if self._path_b:
                self._current_path = self._path_b
            if self.deck_a is not None:
                self.deck_a.stop()
                self.deck_a.setSource(QUrl())
            if (
                self.deck_b is not None
                and QMediaPlayer is not None
                and self.deck_b.playbackState() == QMediaPlayer.PlaybackState.PlayingState
            ):
                self._set_state("playing")
            else:
                self._set_state("stopped")

    def shutdown(self) -> None:
        """Stop timers, halt both decks, and release open media handles."""
        self._fade_timer.stop()
        self._fade_started_mono = None
        self._fade_elapsed_ms = 0
        self._is_transitioning = False
        self._is_mashup = False
        self._pending_seek_a = None
        self._pending_seek_b = None
        self._pending_tail_offset_a = None
        for deck in (self.deck_a, self.deck_b):
            if deck is not None:
                try:
                    deck.stop()
                    deck.setSource(QUrl())
                except Exception:
                    pass
        self._state = "stopped"


class AudioPreviewBar(QFrame):
    """Dark-studio transport bar with seek/volume sliders and dynamic cue jump buttons."""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("FooterBar")
        self.setStyleSheet(
            f"""
            QFrame#FooterBar {{
                background-color: {COLORS["bg_panel"]};
                border: 1px solid {COLORS["border"]};
                border-radius: 8px;
            }}
            QSlider::groove:horizontal {{
                background: {COLORS["bg_input"]};
                border: 1px solid {COLORS["border"]};
                height: 6px;
                border-radius: 3px;
            }}
            QSlider::sub-page:horizontal {{
                background: {COLORS["accent"]};
                border-radius: 3px;
            }}
            QSlider::handle:horizontal {{
                background: {COLORS["text_primary"]};
                border: 1px solid {COLORS["accent"]};
                width: 12px;
                height: 12px;
                margin: -4px 0;
                border-radius: 6px;
            }}
            """
        )

        self._controller = SetAudioPreviewController(self)
        self._track: Optional[Track] = None
        self._mix_in_ms: Optional[float] = None
        self._mix_out_ms: Optional[float] = None
        self._duration_ms: int = 0
        self._seeking: bool = False
        self._cue_buttons: list[QPushButton] = []
        self._waveform_worker: Optional[WaveformWorker] = None
        self._retired_waveform_workers: list[WaveformWorker] = []
        self._waveform_req_key: str = ""

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 8, 10, 8)
        root.setSpacing(6)

        # Row 1: Now playing + status badge + transport + seek + volume
        top_row = QHBoxLayout()
        top_row.setContentsMargins(0, 0, 0, 0)
        top_row.setSpacing(8)

        self.status_badge = make_badge("Stopped", "neutral")
        top_row.addWidget(self.status_badge)

        self.title_label = QLabel("No track loaded")
        self.title_label.setStyleSheet(
            f"font-weight: 600; color: {COLORS['text_primary']}; min-width: 140px;"
        )
        top_row.addWidget(self.title_label, 1)

        self.play_pause_btn = QPushButton("Play")
        self.play_pause_btn.setProperty("variant", "primary")
        self.play_pause_btn.setMinimumWidth(68)
        top_row.addWidget(self.play_pause_btn)

        self.stop_btn = QPushButton("Stop")
        top_row.addWidget(self.stop_btn)

        self.skip_back_btn = QPushButton("-10s")
        top_row.addWidget(self.skip_back_btn)

        self.skip_fwd_btn = QPushButton("+10s")
        top_row.addWidget(self.skip_fwd_btn)

        self.jump_mix_in_btn = QPushButton("Jump Mix-In")
        self.jump_mix_in_btn.setEnabled(False)
        top_row.addWidget(self.jump_mix_in_btn)

        self.jump_mix_out_btn = QPushButton("Jump Mix-Out")
        self.jump_mix_out_btn.setEnabled(False)
        top_row.addWidget(self.jump_mix_out_btn)

        self.seek_slider = QSlider(Qt.Orientation.Horizontal)
        self.seek_slider.setRange(0, 0)
        self.seek_slider.setMinimumWidth(140)
        top_row.addWidget(self.seek_slider, 2)

        self.time_label = QLabel("0:00 / 0:00")
        self.time_label.setObjectName("MutedLabel")
        self.time_label.setMinimumWidth(78)
        self.time_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        top_row.addWidget(self.time_label)

        vol_lbl = QLabel("Vol")
        vol_lbl.setObjectName("MutedLabel")
        top_row.addWidget(vol_lbl)

        self.volume_slider = QSlider(Qt.Orientation.Horizontal)
        self.volume_slider.setRange(0, 100)
        self.volume_slider.setValue(self._controller.volume_percent)
        self.volume_slider.setFixedWidth(84)
        top_row.addWidget(self.volume_slider)

        self.waveform_mode_btn = QPushButton("RGB")
        self.waveform_mode_btn.setProperty("variant", "chip")
        self.waveform_mode_btn.setToolTip("Cycle waveform color mode (RGB / Blue / Neon)")
        self.waveform_mode_btn.setFixedWidth(48)
        top_row.addWidget(self.waveform_mode_btn)

        root.addLayout(top_row)

        # Row 2: Interactive 3-band RGB DJ waveform & scrub canvas
        self.waveform_widget = WaveformWidget(self)
        self.waveform_widget.setMinimumHeight(70)
        self.waveform_widget.setMaximumHeight(82)
        root.addWidget(self.waveform_widget)

        # Row 3: Dynamic cue jump buttons
        cue_row = QHBoxLayout()
        cue_row.setContentsMargins(0, 0, 0, 0)
        cue_row.setSpacing(6)

        cue_caption = QLabel("Cues:")
        cue_caption.setObjectName("MutedLabel")
        cue_row.addWidget(cue_caption)

        self._cue_container = QWidget(self)
        self._cue_flow = _FlowLayout(self._cue_container, spacing=6)
        self._empty_cues_label = QLabel("Select a track to jump to cues")
        self._empty_cues_label.setObjectName("MutedLabel")
        self._cue_flow.addWidget(self._empty_cues_label)
        cue_row.addWidget(self._cue_container, 1)

        root.addLayout(cue_row)

        # Wire signals
        self.play_pause_btn.clicked.connect(self._on_play_pause_clicked)
        self.stop_btn.clicked.connect(self._controller.stop)
        self.skip_back_btn.clicked.connect(lambda: self._controller.skip_ms(-10_000))
        self.skip_fwd_btn.clicked.connect(lambda: self._controller.skip_ms(10_000))
        self.jump_mix_in_btn.clicked.connect(lambda: self._jump_to_ms(self._mix_in_ms))
        self.jump_mix_out_btn.clicked.connect(lambda: self._jump_to_ms(self._mix_out_ms))

        self.seek_slider.sliderPressed.connect(self._on_slider_pressed)
        self.seek_slider.sliderReleased.connect(self._on_slider_released)
        self.seek_slider.sliderMoved.connect(self._on_slider_moved)
        self.volume_slider.valueChanged.connect(self._controller.set_volume)
        self.waveform_mode_btn.clicked.connect(self._on_waveform_mode_clicked)
        self.waveform_widget.seek_requested.connect(self._on_waveform_seek)
        self.waveform_widget.cue_clicked.connect(lambda cue: self._jump_to_ms(cue.position_ms))
        self.waveform_widget.color_mode_changed.connect(
            lambda mode: self.waveform_mode_btn.setText(mode.upper())
        )

        self._controller.playback_state_changed.connect(self._on_state_changed)
        self._controller.position_changed.connect(self._on_position_changed)
        self._controller.track_loaded.connect(self._on_track_loaded)
        self._controller.error_occurred.connect(self._on_error)

    @property
    def controller(self) -> SetAudioPreviewController:
        """Expose the underlying dual-deck audio controller."""
        return self._controller

    @property
    def cue_buttons(self) -> list[QPushButton]:
        """Expose currently rendered dynamic cue jump buttons."""
        return list(self._cue_buttons)

    def _on_play_pause_clicked(self) -> None:
        if (
            self._controller.state == "stopped"
            and self._track is not None
            and self._track.file_path
            and self._controller.current_path != self._track.file_path
        ):
            self._controller.play_track(self._track.file_path, title=self._track_display(self._track))
        else:
            self._controller.toggle_play_pause()

    def _track_display(self, track: Track) -> str:
        if track.artist and track.title:
            return f"{track.artist} - {track.title}"
        return track.title or Path(track.file_path).name

    def _jump_to_ms(self, ms: Optional[float]) -> None:
        if ms is None:
            return
        target = max(0, int(ms))
        if self._track is not None and self._track.file_path:
            if (
                self._controller.state == "stopped"
                or self._controller.current_path != self._track.file_path
            ):
                self._controller.play_track(
                    self._track.file_path,
                    title=self._track_display(self._track),
                    start_ms=target,
                )
                return
        self._controller.seek_ms(target)

    def _on_slider_pressed(self) -> None:
        self._seeking = True

    def _on_slider_moved(self, value: int) -> None:
        self.time_label.setText(f"{format_ms_short(value)} / {format_ms_short(self._duration_ms)}")
        self.waveform_widget.set_position_ms(value, self._duration_ms)

    def _on_slider_released(self) -> None:
        self._seeking = False
        self._controller.seek_ms(self.seek_slider.value())

    def _on_waveform_mode_clicked(self) -> None:
        mode = self.waveform_widget.cycle_color_mode()
        self.waveform_mode_btn.setText(mode.upper())

    def _on_waveform_seek(self, target_ms: int) -> None:
        dur = max(self._duration_ms, self.waveform_widget.duration_ms)
        self.time_label.setText(f"{format_ms_short(target_ms)} / {format_ms_short(dur)}")
        self.seek_slider.blockSignals(True)
        if dur > 0:
            self.seek_slider.setRange(0, dur)
            self.seek_slider.setValue(max(0, min(target_ms, dur)))
        self.seek_slider.blockSignals(False)
        self._jump_to_ms(target_ms)

    def _on_state_changed(self, state: str) -> None:
        label, tone = _STATE_LABELS.get(state, ("Stopped", "neutral"))
        self.status_badge.setText(label)
        self.status_badge.setProperty("tone", tone)
        self.status_badge.style().unpolish(self.status_badge)
        self.status_badge.style().polish(self.status_badge)

        if state in ("playing", "transition", "mashup"):
            self.play_pause_btn.setText("Pause")
        else:
            self.play_pause_btn.setText("Play")

    def _on_position_changed(self, pos_ms: int, dur_ms: int) -> None:
        self._duration_ms = max(0, dur_ms)
        if not self._seeking:
            self.seek_slider.blockSignals(True)
            self.seek_slider.setRange(0, self._duration_ms)
            self.seek_slider.setValue(min(pos_ms, self._duration_ms) if self._duration_ms > 0 else 0)
            self.seek_slider.blockSignals(False)
            self.time_label.setText(
                f"{format_ms_short(pos_ms)} / {format_ms_short(self._duration_ms)}"
            )
            self.waveform_widget.set_position_ms(pos_ms, self._duration_ms)

    def _on_track_loaded(self, title: str) -> None:
        self.title_label.setText(title or "Untitled")
        self.title_label.setToolTip(title)

    def _on_error(self, message: str) -> None:
        self.status_badge.setText("Error")
        self.status_badge.setProperty("tone", "danger")
        self.status_badge.style().unpolish(self.status_badge)
        self.status_badge.style().polish(self.status_badge)
        self.title_label.setText(message)
        self.title_label.setToolTip(message)

    def _clear_cue_buttons(self) -> None:
        self._cue_buttons.clear()
        while self._cue_flow.count():
            item = self._cue_flow.takeAt(0)
            if item is not None:
                w = item.widget()
                if w is not None:
                    w.hide()
                    w.setParent(None)
                    w.deleteLater()
        self._cue_flow.invalidate()

    def _retire_waveform_worker(self) -> None:
        if self._waveform_worker is None:
            return
        w = self._waveform_worker
        self._waveform_worker = None
        if w.isRunning():
            w.requestInterruption()
            self._retired_waveform_workers.append(w)
            w.finished.connect(lambda wk=w: self._cleanup_retired_waveform_worker(wk))
        else:
            w.deleteLater()

    def _cleanup_retired_waveform_worker(self, worker: WaveformWorker) -> None:
        if worker in self._retired_waveform_workers:
            self._retired_waveform_workers.remove(worker)
        worker.deleteLater()

    def _request_waveform_for_track(self, track: Optional[Track]) -> None:
        self._retire_waveform_worker()
        if track is None:
            self._waveform_req_key = ""
            return

        req_key = f"{track.track_id}|{track.file_path}"
        self._waveform_req_key = req_key

        stored = extract_waveform_from_track_extra(track)
        if stored is not None:
            self.waveform_widget.set_waveform(stored)
            return

        raw_path = (track.file_path or "").strip()
        if not raw_path or raw_path.lower().startswith(("http://", "https://")):
            return

        cached = get_cached_waveform(raw_path)
        if cached is not None:
            self.waveform_widget.set_waveform(cached)
            return

        try:
            exists = Path(raw_path).is_file()
        except OSError:
            exists = False
        if not exists:
            return

        self.waveform_widget.set_loading(True)
        worker = WaveformWorker(track, req_key, parent=self)
        worker.waveform_ready.connect(self._on_waveform_ready)
        worker.failed.connect(self._on_waveform_failed)
        self._waveform_worker = worker
        worker.start()

    def _on_waveform_ready(self, req_key: str, wf: object) -> None:
        if req_key != self._waveform_req_key:
            return
        self.waveform_widget.set_waveform(wf)  # type: ignore[arg-type]

    def _on_waveform_failed(self, req_key: str, _err: str) -> None:
        if req_key != self._waveform_req_key:
            return
        self.waveform_widget.set_loading(False)

    def update_mix_points(
        self,
        mix_in_ms: Optional[float],
        mix_out_ms: Optional[float],
    ) -> None:
        """Update Mix-In/Mix-Out jump buttons and waveform markers without reloading audio."""
        self._mix_in_ms = mix_in_ms
        self._mix_out_ms = mix_out_ms
        self.jump_mix_in_btn.setEnabled(mix_in_ms is not None)
        self.jump_mix_out_btn.setEnabled(mix_out_ms is not None)
        if mix_in_ms is not None:
            self.jump_mix_in_btn.setToolTip(f"Jump to Mix-In ({format_ms_short(mix_in_ms)})")
        else:
            self.jump_mix_in_btn.setToolTip("No Mix-In point set")
        if mix_out_ms is not None:
            self.jump_mix_out_btn.setToolTip(f"Jump to Mix-Out ({format_ms_short(mix_out_ms)})")
        else:
            self.jump_mix_out_btn.setToolTip("No Mix-Out point set")
        self.waveform_widget.set_mix_points(mix_in_ms, mix_out_ms)

    def set_track_context(
        self,
        track: Optional[Track],
        mix_in_ms: Optional[float] = None,
        mix_out_ms: Optional[float] = None,
    ) -> None:
        """Update Mix-In/Mix-Out jump availability, waveform display, and cue jump buttons."""
        self._track = track
        self.update_mix_points(mix_in_ms, mix_out_ms)
        self.waveform_widget.set_track(track, mix_in_ms=mix_in_ms, mix_out_ms=mix_out_ms)
        self._request_waveform_for_track(track)

        self._clear_cue_buttons()

        if track is None:
            lbl = QLabel("Select a track to jump to cues")
            lbl.setObjectName("MutedLabel")
            self._cue_flow.addWidget(lbl)
            return

        if self._controller.state == "stopped":
            self.title_label.setText(self._track_display(track))

        if not track.cues:
            lbl = QLabel("No cues on selected track")
            lbl.setObjectName("MutedLabel")
            self._cue_flow.addWidget(lbl)
            return

        sorted_cues = sorted(track.cues, key=lambda c: c.position_ms)
        for idx, cue in enumerate(sorted_cues[:12]):
            btn = self._make_cue_button(cue, idx)
            self._cue_buttons.append(btn)
            self._cue_flow.addWidget(btn)

    def _make_cue_button(self, cue: CuePoint, idx: int) -> QPushButton:
        prefix = ""
        if cue.cue_type == CueType.HOT_CUE:
            pad_num = (cue.slot + 1) if cue.slot is not None else (idx + 1)
            prefix = f"HC{pad_num}"
        elif cue.cue_type == CueType.LOOP or cue.is_loop:
            prefix = "Loop"
        elif cue.cue_type == CueType.MEMORY_CUE:
            prefix = "Mem"
        else:
            prefix = cue.cue_type.value.replace("_", " ").title()

        name = cue.name.strip() or prefix
        if len(name) > 14:
            name = name[:13] + "…"
        btn = QPushButton(f"{name} ({format_ms_short(cue.position_ms)})")
        btn.setProperty("variant", "chip")
        btn.setToolTip(f"{prefix}: {cue.name or 'Cue'} @ {format_ms_short(cue.position_ms)}")
        if cue.color is not None:
            hex_col = cue.color.to_hex()
            btn.setStyleSheet(
                f"QPushButton {{ border: 1px solid {hex_col}; background-color: {COLORS['bg_elevated']}; "
                f"border-radius: 10px; padding: 2px 10px; font-size: 11px; font-weight: 600; }}"
                f"QPushButton:hover {{ background-color: {COLORS['bg_hover']}; }}"
            )
        btn.ensurePolished()
        btn.setMinimumWidth(btn.sizeHint().width() + 2)
        pos = cue.position_ms
        btn.clicked.connect(lambda _checked=False, target=pos: self._jump_to_ms(target))
        return btn

    def shutdown(self) -> None:
        """Cleanly shut down waveform workers and the underlying dual-deck audio controller."""
        if self._waveform_worker is not None and self._waveform_worker.isRunning():
            self._waveform_worker.requestInterruption()
            self._waveform_worker.wait(3000)
        for worker in list(self._retired_waveform_workers):
            if worker.isRunning():
                worker.requestInterruption()
                worker.wait(3000)
        self._retired_waveform_workers.clear()
        self._controller.shutdown()
