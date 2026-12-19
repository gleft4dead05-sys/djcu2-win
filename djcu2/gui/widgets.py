"""Custom PySide6 studio widgets and dialogs for DJCU2-Win."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
from typing import Any, Optional

from PySide6.QtCore import QPoint, QPointF, QRect, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QBrush, QColor, QFont, QMouseEvent, QPainter, QPen
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLayout,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from djcu2.adapters.base import BaseAdapter
from djcu2.core.model import (
    ConversionReport,
    CuePoint,
    CueType,
    PathRemapRule,
    RGBColor,
    TargetResult,
    Track,
)
from djcu2.core.waveform import WaveformData
from djcu2.gui.theme import COLORS, apply_dark_title_bar
from djcu2.gui.waveform_widget import WAVEFORM_COLOR_MODES, paint_waveform_bars

_UI_FONT_FAMILY = (
    "SF Pro Text"
    if sys.platform == "darwin"
    else ("Segoe UI" if sys.platform == "win32" else "DejaVu Sans")
)

DEFAULT_HOT_CUE_COLORS = [
    "#EF4444",  # Pad 1 - Red
    "#F97316",  # Pad 2 - Orange
    "#F59E0B",  # Pad 3 - Amber
    "#10B981",  # Pad 4 - Emerald
    "#06B6D4",  # Pad 5 - Cyan
    "#3B82F6",  # Pad 6 - Blue
    "#8B5CF6",  # Pad 7 - Violet
    "#EC4899",  # Pad 8 - Pink
]


def format_ms(ms: Optional[float]) -> str:
    """Format milliseconds into M:SS.mmm."""
    if ms is None or ms < 0:
        return "--:--"
    total_seconds = ms / 1000.0
    minutes = int(total_seconds // 60)
    seconds = total_seconds % 60.0
    return f"{minutes}:{seconds:06.3f}"


def format_ms_short(ms: Optional[float]) -> str:
    """Format milliseconds into M:SS."""
    if ms is None or ms < 0:
        return "--:--"
    total_seconds = int(ms // 1000)
    minutes = total_seconds // 60
    seconds = total_seconds % 60
    return f"{minutes}:{seconds:02d}"


def _cue_qcolor(cue: CuePoint, fallback_hex: str = COLORS["accent"]) -> QColor:
    if cue.color is not None:
        return QColor(cue.color.r, cue.color.g, cue.color.b)
    if cue.cue_type == CueType.HOT_CUE and cue.slot is not None:
        idx = cue.slot % len(DEFAULT_HOT_CUE_COLORS)
        return QColor(DEFAULT_HOT_CUE_COLORS[idx])
    if cue.cue_type == CueType.LOOP or cue.is_loop:
        return QColor("#10B981")
    if cue.cue_type == CueType.MEMORY_CUE:
        return QColor("#F59E0B")
    return QColor(fallback_hex)


def make_badge(text: str, tone: str = "neutral") -> QLabel:
    lbl = QLabel(text)
    lbl.setObjectName("BadgeLabel")
    if tone != "neutral":
        lbl.setProperty("tone", tone)
    return lbl


_make_badge = make_badge


class _FlowLayout(QLayout):
    """Wrapping horizontal flow layout so capability badges never overflow horizontally."""

    def __init__(self, parent: Optional[QWidget] = None, spacing: int = 4) -> None:
        super().__init__(parent)
        self._items: list[Any] = []
        self._spacing = spacing
        self.setContentsMargins(0, 0, 0, 0)

    def addItem(self, item: Any) -> None:
        self._items.append(item)

    def count(self) -> int:
        return len(self._items)

    def itemAt(self, index: int) -> Any:
        if 0 <= index < len(self._items):
            return self._items[index]
        return None

    def takeAt(self, index: int) -> Any:
        if 0 <= index < len(self._items):
            return self._items.pop(index)
        return None

    def hasHeightForWidth(self) -> bool:
        return True

    def heightForWidth(self, width: int) -> int:
        return self._do_layout(QRect(0, 0, width, 0), test_only=True)

    def setGeometry(self, rect: QRect) -> None:
        super().setGeometry(rect)
        self._do_layout(rect, test_only=False)

    def sizeHint(self) -> QSize:
        return self.minimumSize()

    def minimumSize(self) -> QSize:
        size = QSize()
        for item in self._items:
            size = size.expandedTo(item.minimumSize())
        margins = self.contentsMargins()
        size += QSize(margins.left() + margins.right(), margins.top() + margins.bottom())
        return size

    def _do_layout(self, rect: QRect, test_only: bool) -> int:
        x = rect.x()
        y = rect.y()
        line_height = 0
        for item in self._items:
            w = item.sizeHint().width()
            h = item.sizeHint().height()
            next_x = x + w + self._spacing
            if next_x - self._spacing > rect.right() and line_height > 0:
                x = rect.x()
                y += line_height + self._spacing
                next_x = x + w + self._spacing
                line_height = 0
            if not test_only:
                item.setGeometry(QRect(QPoint(x, y), item.sizeHint()))
            x = next_x
            line_height = max(line_height, h)
        return y + line_height - rect.y()


class _CuePadButton(QFrame):
    """Single clickable cue pad tile."""

    clicked = Signal(object)

    def __init__(self, pad_number: int, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.pad_number = pad_number
        self._cue: Optional[CuePoint] = None
        self.setObjectName("CuePad")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setMinimumWidth(60)
        self.setMinimumHeight(52)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 4, 6, 5)
        layout.setSpacing(2)

        self._accent_bar = QFrame()
        self._accent_bar.setFixedHeight(3)
        self._accent_bar.setStyleSheet("background-color: #2E3446; border-radius: 1px;")
        layout.addWidget(self._accent_bar)

        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(4)
        self._num_label = QLabel(f"{pad_number}")
        self._num_label.setStyleSheet("font-weight: 700; font-size: 10px; color: #94A3B8;")
        self._time_label = QLabel("--:--")
        self._time_label.setStyleSheet("font-size: 10px; color: #64748B;")
        self._time_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        top.addWidget(self._num_label)
        top.addStretch()
        top.addWidget(self._time_label)
        layout.addLayout(top)

        self._name_label = QLabel("Empty")
        self._name_label.setStyleSheet("font-size: 11px; font-weight: 600; color: #64748B;")
        layout.addWidget(self._name_label)

    def set_cue(self, cue: Optional[CuePoint]) -> None:
        self._cue = cue
        if cue is None:
            self._accent_bar.setStyleSheet("background-color: #2E3446; border-radius: 1px;")
            self._num_label.setStyleSheet("font-weight: 700; font-size: 10px; color: #64748B;")
            self._time_label.setText("--:--")
            self._time_label.setStyleSheet("font-size: 10px; color: #475569;")
            self._name_label.setText("Empty")
            self._name_label.setStyleSheet("font-size: 11px; color: #475569;")
            self.setStyleSheet("")
            self.setToolTip(f"Hot Cue {self.pad_number}: Empty")
            return

        qcolor = _cue_qcolor(cue)
        hex_col = qcolor.name()
        self._accent_bar.setStyleSheet(f"background-color: {hex_col}; border-radius: 1px;")
        self._num_label.setStyleSheet(f"font-weight: 700; font-size: 10px; color: {hex_col};")
        self._time_label.setText(format_ms(cue.position_ms))
        self._time_label.setStyleSheet("font-size: 10px; color: #CBD5E1;")
        label = cue.name.strip() or ("Loop" if cue.is_loop else f"Cue {self.pad_number}")
        if len(label) > 13:
            label = label[:12] + "…"
        self._name_label.setText(label)
        self._name_label.setStyleSheet("font-size: 11px; font-weight: 600; color: #F1F5F9;")
        self.setStyleSheet(
            f"QFrame#CuePad {{ border: 1px solid {hex_col}; background-color: #1F2533; border-radius: 6px; }}"
        )
        tip = f"Hot Cue {self.pad_number}: {cue.name or 'Unnamed'} @ {format_ms(cue.position_ms)}"
        if cue.is_loop and cue.end_ms is not None:
            tip += f" -> {format_ms(cue.end_ms)}"
        self.setToolTip(tip)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if self._cue is not None and event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit(self._cue)
        super().mousePressEvent(event)


class CuePadStrip(QWidget):
    """Color-coded Hot Cues 1-8, Memory Cues, and Loops strip."""

    cue_clicked = Signal(object)

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._track: Optional[Track] = None
        self._pads: list[_CuePadButton] = []

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(6)

        pads_row = QHBoxLayout()
        pads_row.setContentsMargins(0, 0, 0, 0)
        pads_row.setSpacing(4)
        for i in range(1, 9):
            pad = _CuePadButton(i, self)
            pad.clicked.connect(self.cue_clicked.emit)
            self._pads.append(pad)
            pads_row.addWidget(pad)
        root.addLayout(pads_row)

        secondary_row = QHBoxLayout()
        secondary_row.setContentsMargins(0, 0, 0, 0)
        secondary_row.setSpacing(8)

        self._mem_label = QLabel("Memory Cues: None")
        self._mem_label.setObjectName("MutedLabel")
        self._loop_label = QLabel("Loops: None")
        self._loop_label.setObjectName("MutedLabel")
        secondary_row.addWidget(self._mem_label, 1)
        secondary_row.addWidget(self._loop_label, 1)
        root.addLayout(secondary_row)

    @property
    def pads(self) -> list[_CuePadButton]:
        """Expose the 8 hot cue pad widgets."""
        return self._pads

    def set_track(self, track: Optional[Track]) -> None:
        """Populate pads, memory cues, and loops from the selected track."""
        self._track = track
        for pad in self._pads:
            pad.set_cue(None)

        if track is None:
            self._mem_label.setText("Memory Cues: None")
            self._loop_label.setText("Loops: None")
            return

        hot_cues = [c for c in track.cues if c.cue_type == CueType.HOT_CUE]
        # Detect whether slots are 0-based (0..7) or 1-based (1..8)
        slots = [c.slot for c in hot_cues if c.slot is not None]
        one_based = bool(slots) and min(slots) >= 1 and max(slots) <= 8 and 0 not in slots

        unslotted_idx = 0
        for cue in hot_cues:
            if cue.slot is not None:
                pad_idx = (cue.slot - 1) if one_based else cue.slot
            else:
                pad_idx = unslotted_idx
                unslotted_idx += 1
            if 0 <= pad_idx < 8:
                self._pads[pad_idx].set_cue(cue)

        memory_cues = [c for c in track.cues if c.cue_type == CueType.MEMORY_CUE]
        if memory_cues:
            parts = [
                f"[{format_ms_short(c.position_ms)} {c.name or 'Mem'}]"
                for c in memory_cues[:6]
            ]
            if len(memory_cues) > 6:
                parts.append(f"+{len(memory_cues) - 6} more")
            self._mem_label.setText(f"Memory Cues ({len(memory_cues)}): " + " ".join(parts))
        else:
            self._mem_label.setText("Memory Cues: None")

        loops = [c for c in track.cues if c.cue_type == CueType.LOOP or c.is_loop]
        if loops:
            parts = []
            for lp in loops[:5]:
                tag = "*" if lp.active_loop else ""
                name = lp.name or "Loop"
                parts.append(
                    f"[{tag}{name} {format_ms_short(lp.position_ms)}-{format_ms_short(lp.end_ms)}]"
                )
            if len(loops) > 5:
                parts.append(f"+{len(loops) - 5} more")
            self._loop_label.setText(f"Loops ({len(loops)}): " + " ".join(parts))
        else:
            self._loop_label.setText("Loops: None")


class CueTimelineWidget(QWidget):
    """Visual timeline ruler displaying waveforms, cues, loops, and beatgrid markers."""

    cue_clicked = Signal(object)

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._track: Optional[Track] = None
        self._selected_cue: Optional[CuePoint] = None
        self._waveform: Optional[WaveformData] = None
        self._loading_waveform: bool = False
        self._color_mode: str = "rgb"
        self.setMinimumHeight(108)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setMouseTracking(True)

    @property
    def waveform(self) -> Optional[WaveformData]:
        return self._waveform

    @property
    def color_mode(self) -> str:
        return self._color_mode

    def set_track(self, track: Optional[Track]) -> None:
        self._track = track
        self._selected_cue = None
        self._waveform = None
        self._loading_waveform = False
        self.update()

    def set_waveform(self, waveform: Optional[WaveformData]) -> None:
        self._waveform = waveform
        self._loading_waveform = False
        self.update()

    def set_waveform_loading(self, loading: bool) -> None:
        self._loading_waveform = bool(loading)
        self.update()

    def set_color_mode(self, mode: str) -> None:
        normalized = (mode or "rgb").strip().lower()
        if normalized not in WAVEFORM_COLOR_MODES:
            normalized = "rgb"
        if normalized != self._color_mode:
            self._color_mode = normalized
            self.update()

    def set_selected_cue(self, cue: Optional[CuePoint]) -> None:
        self._selected_cue = cue
        self.update()

    def _effective_duration_ms(self) -> float:
        if self._track is None:
            return 240_000.0
        candidates = [self._track.duration_ms or 0.0]
        for c in self._track.cues:
            candidates.append(c.position_ms)
            if c.end_ms:
                candidates.append(c.end_ms)
        for m in self._track.beatgrid.markers:
            candidates.append(m.position_ms)
        mx = max(candidates) if candidates else 0.0
        return max(mx, 30_000.0)

    def _ms_to_x(self, ms: float, lane: QRectF, duration_ms: float) -> float:
        ratio = max(0.0, min(1.0, ms / max(1.0, duration_ms)))
        return lane.left() + ratio * lane.width()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if self._track is None or not self._track.cues:
            return super().mousePressEvent(event)
        lane = self._lane_rect()
        duration = self._effective_duration_ms()
        click_x = event.position().x()
        nearest: Optional[CuePoint] = None
        best_dist = 14.0
        for cue in self._track.cues:
            cx = self._ms_to_x(cue.position_ms, lane, duration)
            dist = abs(cx - click_x)
            if dist < best_dist:
                best_dist = dist
                nearest = cue
        if nearest is not None:
            self._selected_cue = nearest
            self.cue_clicked.emit(nearest)
            self.update()
        super().mousePressEvent(event)

    def _lane_rect(self) -> QRectF:
        return QRectF(14.0, 22.0, max(40.0, self.width() - 28.0), max(32.0, self.height() - 32.0))

    def paintEvent(self, event: Any) -> None:  # noqa: ARG002
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        outer = QRectF(1.0, 1.0, self.width() - 2.0, self.height() - 2.0)
        painter.setPen(QPen(QColor(COLORS["border"]), 1))
        painter.setBrush(QBrush(QColor("#101319")))
        painter.drawRoundedRect(outer, 6, 6)

        if self._track is None:
            painter.setPen(QColor(COLORS["text_muted"]))
            painter.drawText(outer, Qt.AlignmentFlag.AlignCenter, "Select a track to inspect cues, loops & beatgrid")
            painter.end()
            return

        lane = self._lane_rect()
        duration = self._effective_duration_ms()

        # Draw ruler ticks along top
        painter.setFont(QFont(_UI_FONT_FAMILY, 8))
        step_ms = 30_000.0 if duration <= 300_000 else 60_000.0
        t = 0.0
        while t <= duration:
            x = self._ms_to_x(t, lane, duration)
            painter.setPen(QPen(QColor("#2B3244"), 1))
            painter.drawLine(QPointF(x, lane.top() - 4), QPointF(x, lane.bottom()))
            if x < lane.right() - 195:
                painter.setPen(QColor(COLORS["text_muted"]))
                tx = lane.left() if t == 0.0 else (x - 14)
                painter.drawText(QRectF(tx, 3, 40, 14), Qt.AlignmentFlag.AlignLeft, format_ms_short(t))
            t += step_ms

        # Draw lane baseline
        painter.setPen(QPen(QColor("#262C3D"), 1))
        painter.setBrush(QBrush(QColor("#151923")))
        painter.drawRoundedRect(lane, 4, 4)

        # Draw beatgrid markers & tempo regions
        grid = self._track.beatgrid
        if grid.markers:
            is_dyn = grid.is_dynamic
            for idx, marker in enumerate(grid.markers):
                mx = self._ms_to_x(marker.position_ms, lane, duration)
                grid_col = QColor(COLORS["dynamic_grid"] if is_dyn else COLORS["static_grid"])
                grid_col.setAlpha(185)
                painter.setPen(QPen(grid_col, 1.5 if marker.beat_number == 1 else 1.0))
                painter.drawLine(QPointF(mx, lane.top()), QPointF(mx, lane.bottom()))

                # Extrapolate coarse bar lines from this anchor to the next anchor (or end)
                next_ms = grid.markers[idx + 1].position_ms if idx + 1 < len(grid.markers) else duration
                if marker.bpm > 0:
                    bar_ms = (60_000.0 / marker.bpm) * 4.0
                    if bar_ms > 200:
                        pos = marker.position_ms + bar_ms * 4
                        sub_col = QColor(grid_col)
                        sub_col.setAlpha(45)
                        painter.setPen(QPen(sub_col, 1))
                        while pos < min(next_ms, duration):
                            bx = self._ms_to_x(pos, lane, duration)
                            painter.drawLine(QPointF(bx, lane.top() + 8), QPointF(bx, lane.bottom() - 4))
                            pos += bar_ms * 4

                # Tempo label for anchor
                if is_dyn or idx == 0:
                    painter.setPen(QColor(COLORS["dynamic_grid"] if is_dyn else COLORS["static_grid"]))
                    painter.drawText(
                        QRectF(mx + 3, lane.bottom() - 15, 72, 14),
                        Qt.AlignmentFlag.AlignLeft,
                        f"{marker.bpm:.1f}",
                    )

            # Badge in top-right corner
            badge_text = (
                f"DYNAMIC GRID ({len(grid.markers)} anchors)"
                if is_dyn
                else f"STATIC GRID ({grid.markers[0].bpm:.1f} BPM)"
            )
            badge_color = QColor(COLORS["dynamic_grid"] if is_dyn else COLORS["static_grid"])
            painter.setPen(badge_color)
            painter.drawText(
                QRectF(lane.right() - 190, 3, 188, 15),
                Qt.AlignmentFlag.AlignRight,
                badge_text,
            )

        # Draw 3-band RGB waveform bars inside lane (behind cues & loops)
        if self._waveform is not None and not self._waveform.is_empty():
            paint_waveform_bars(
                painter,
                lane.adjusted(2.0, 14.0, -2.0, -14.0),
                self._waveform,
                color_mode=self._color_mode,
            )
        elif self._loading_waveform:
            painter.setPen(QColor(COLORS["accent"]))
            painter.drawText(
                QRectF(lane.left() + 6, lane.top() + 4, 180, 14),
                Qt.AlignmentFlag.AlignLeft,
                "Analyzing waveform...",
            )

        # Draw loop span regions
        for cue in self._track.cues:
            if (cue.cue_type == CueType.LOOP or cue.is_loop) and cue.end_ms is not None and cue.end_ms > cue.position_ms:
                x1 = self._ms_to_x(cue.position_ms, lane, duration)
                x2 = self._ms_to_x(cue.end_ms, lane, duration)
                w = max(4.0, x2 - x1)
                col = _cue_qcolor(cue, "#10B981")
                fill = QColor(col)
                fill.setAlpha(65)
                painter.setPen(QPen(col, 1.5))
                painter.setBrush(QBrush(fill))
                painter.drawRect(QRectF(x1, lane.top() + 18, w, lane.height() - 28))

        # Draw cue point flags
        for cue in self._track.cues:
            x = self._ms_to_x(cue.position_ms, lane, duration)
            col = _cue_qcolor(cue)
            is_sel = cue is self._selected_cue
            pen_width = 2.5 if is_sel else 1.5
            painter.setPen(QPen(QColor("#FFFFFF") if is_sel else col, pen_width))
            painter.drawLine(QPointF(x, lane.top()), QPointF(x, lane.bottom()))

            y_flag = lane.top() + (3 if cue.cue_type == CueType.HOT_CUE else lane.height() - 16)
            painter.setBrush(QBrush(col))
            painter.setPen(QPen(QColor("#FFFFFF") if is_sel else col, 1))
            painter.drawRoundedRect(QRectF(x - 6, y_flag, 14, 13), 3, 3)

            tag = ""
            if cue.cue_type == CueType.HOT_CUE and cue.slot is not None:
                tag = str(cue.slot + 1) if cue.slot < 8 else str(cue.slot)
            elif cue.cue_type == CueType.MEMORY_CUE:
                tag = "M"
            elif cue.cue_type == CueType.LOOP or cue.is_loop:
                tag = "L"
            elif cue.cue_type == CueType.GRID:
                tag = "G"
            if tag:
                painter.setPen(QColor("#090C10"))
                painter.setFont(QFont(_UI_FONT_FAMILY, 7, QFont.Weight.Bold))
                painter.drawText(QRectF(x - 6, y_flag, 14, 13), Qt.AlignmentFlag.AlignCenter, tag)
                painter.setFont(QFont(_UI_FONT_FAMILY, 8))

        painter.end()


class TargetCardWidget(QFrame):
    """Target DJ ecosystem card with checkbox, capability badges, and editable output path."""

    toggled = Signal(bool)
    path_changed = Signal(str)

    def __init__(
        self,
        adapter: BaseAdapter,
        default_path: str = "",
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.adapter = adapter
        self.format_id = adapter.format_id
        self.setObjectName("TargetCard")
        self.setProperty("selected", "false")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(6)

        # Header row: Checkbox + Status badge (compact so card never overflows horizontally)
        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(6)

        self.checkbox = QCheckBox(adapter.display_name)
        self.checkbox.setStyleSheet("font-weight: 700; font-size: 12px;")
        self.checkbox.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.checkbox.toggled.connect(self._on_toggled)
        header.addWidget(self.checkbox, 1)

        self.status_badge = _make_badge("Ready")
        header.addWidget(self.status_badge)
        layout.addLayout(header)

        # Capabilities row (wrapping flow layout prevents horizontal clipping)
        caps_row = _FlowLayout(spacing=4)
        caps = adapter.capabilities
        caps_row.addWidget(_make_badge(adapter.format_id.value, "accent"))
        if caps.supports_hot_cues:
            caps_row.addWidget(_make_badge("Hot Cues"))
        if caps.supports_memory_cues:
            caps_row.addWidget(_make_badge("Mem"))
        if caps.supports_loops:
            caps_row.addWidget(_make_badge("Loops"))
        if caps.supports_dynamic_beatgrid:
            caps_row.addWidget(_make_badge("Dyn Grid", "dynamic"))
        if caps.supports_track_colors or caps.supports_cue_colors:
            caps_row.addWidget(_make_badge("Colors"))
        if caps.supports_nested_playlists:
            caps_row.addWidget(_make_badge("Nested"))
        if caps.is_directory_target:
            caps_row.addWidget(_make_badge("Folder", "warning"))
        layout.addLayout(caps_row)

        # Path editor + Browse button
        path_row = QHBoxLayout()
        path_row.setContentsMargins(0, 0, 0, 0)
        path_row.setSpacing(6)

        self.path_edit = QLineEdit(default_path or adapter.default_export_path())
        self.path_edit.setPlaceholderText("Output path...")
        self.path_edit.setMinimumWidth(120)
        self.path_edit.textChanged.connect(self.path_changed.emit)
        path_row.addWidget(self.path_edit, 1)

        self.browse_btn = QPushButton("Browse")
        self.browse_btn.setFixedWidth(62)
        self.browse_btn.clicked.connect(self._on_browse)
        path_row.addWidget(self.browse_btn)
        layout.addLayout(path_row)

    def _on_toggled(self, checked: bool) -> None:
        self.setProperty("selected", "true" if checked else "false")
        self.style().unpolish(self)
        self.style().polish(self)
        self.toggled.emit(checked)

    def _on_browse(self) -> None:
        current = self.path_edit.text().strip() or str(Path.home())
        if self.adapter.capabilities.is_directory_target:
            chosen = QFileDialog.getExistingDirectory(
                self, f"Select {self.adapter.display_name} Target Directory", current
            )
        else:
            ext = self.adapter.capabilities.default_extension or ""
            filter_str = f"{self.adapter.display_name} (*{ext});;All Files (*.*)" if ext else "All Files (*.*)"
            chosen, _ = QFileDialog.getSaveFileName(
                self, f"Select {self.adapter.display_name} Export Path", current, filter_str
            )
        if chosen:
            self.path_edit.setText(chosen)

    def is_selected(self) -> bool:
        return self.checkbox.isChecked()

    def set_selected(self, selected: bool) -> None:
        self.checkbox.setChecked(selected)

    def target_path(self) -> str:
        return self.path_edit.text().strip()

    def set_target_path(self, path: str) -> None:
        self.path_edit.setText(path)

    def reset_status(self) -> None:
        self.status_badge.setText("Ready")
        self.status_badge.setProperty("tone", "")
        self.status_badge.style().unpolish(self.status_badge)
        self.status_badge.style().polish(self.status_badge)

    def set_result(self, result: Optional[TargetResult]) -> None:
        if result is None:
            self.reset_status()
            return
        if result.success:
            prefix = "DRY" if result.dry_run else "OK"
            self.status_badge.setText(f"{prefix} ({result.tracks_written})")
            self.status_badge.setToolTip(f"{prefix}: {result.tracks_written} tracks written")
            self.status_badge.setProperty("tone", "warning" if result.dry_run else "success")
        else:
            self.status_badge.setText("ERROR")
            self.status_badge.setProperty("tone", "danger")
            self.status_badge.setToolTip(result.error or "Conversion failed")
        self.status_badge.style().unpolish(self.status_badge)
        self.status_badge.style().polish(self.status_badge)


class PathRemapDialog(QDialog):
    """Dialog for editing cross-platform path prefix remap rules."""

    def __init__(
        self,
        rules: Optional[list[PathRemapRule]] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Path Remap Rules")
        self.resize(620, 360)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        apply_dark_title_bar(self)

        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        info = QLabel(
            "Map source audio path prefixes (e.g. macOS /Users/dj/Music) to target Windows or Linux paths "
            "(e.g. D:\\DJMusic or /home/dj/Music)."
        )
        info.setWordWrap(True)
        info.setObjectName("MutedLabel")
        layout.addWidget(info)

        self.table = QTableWidget(0, 2)
        self.table.setHorizontalHeaderLabels(["Source Prefix", "Target Prefix"])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        layout.addWidget(self.table, 1)

        for rule in rules or []:
            self._append_row(rule.source_prefix, rule.target_prefix)

        btn_row = QHBoxLayout()
        add_btn = QPushButton("Add Rule")
        add_btn.clicked.connect(lambda: self._append_row("/Users/dj/Music", "D:\\DJMusic"))
        remove_btn = QPushButton("Remove Selected")
        remove_btn.clicked.connect(self._remove_selected)
        preset_btn = QPushButton("Preset: macOS -> Windows")
        preset_btn.clicked.connect(lambda: self._append_row("/Volumes/DJDrive/Music", "E:\\Music"))
        btn_row.addWidget(add_btn)
        btn_row.addWidget(remove_btn)
        btn_row.addWidget(preset_btn)
        btn_row.addStretch()
        layout.addLayout(btn_row)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _append_row(self, src: str = "", dst: str = "") -> None:
        row = self.table.rowCount()
        self.table.insertRow(row)
        self.table.setItem(row, 0, QTableWidgetItem(src))
        self.table.setItem(row, 1, QTableWidgetItem(dst))

    def _remove_selected(self) -> None:
        rows = sorted({idx.row() for idx in self.table.selectedIndexes()}, reverse=True)
        for row in rows:
            self.table.removeRow(row)

    def get_rules(self) -> list[PathRemapRule]:
        rules: list[PathRemapRule] = []
        for row in range(self.table.rowCount()):
            src_item = self.table.item(row, 0)
            dst_item = self.table.item(row, 1)
            src = src_item.text().strip() if src_item else ""
            dst = dst_item.text().strip() if dst_item else ""
            if src and dst:
                rules.append(PathRemapRule(source_prefix=src, target_prefix=dst))
        return rules


class BackupManagerDialog(QDialog):
    """Dialog for inspecting and restoring timestamped DJ library backups."""

    def __init__(
        self,
        backup_manager: Any,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.backup_manager = backup_manager
        self._entries: list[Any] = []
        self.setWindowTitle("Backup Manager")
        self.resize(780, 440)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        apply_dark_title_bar(self)

        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        root_dir = getattr(backup_manager, "backup_root", getattr(backup_manager, "backup_dir", ""))
        self.dir_label = QLabel(f"Backup Directory: {root_dir}")
        self.dir_label.setObjectName("MutedLabel")
        layout.addWidget(self.dir_label)

        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["Created", "Format", "Size", "Original Path", "Backup Snapshot"])
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        layout.addWidget(self.table, 1)

        action_row = QHBoxLayout()
        self.refresh_btn = QPushButton("Refresh")
        self.refresh_btn.clicked.connect(self.refresh_backups)
        self.restore_btn = QPushButton("Restore Selected")
        self.restore_btn.setProperty("variant", "primary")
        self.restore_btn.clicked.connect(self._restore_selected)
        self.delete_btn = QPushButton("Delete Selected")
        self.delete_btn.setProperty("variant", "danger")
        self.delete_btn.clicked.connect(self._delete_selected)
        self.close_btn = QPushButton("Close")
        self.close_btn.clicked.connect(self.accept)
        action_row.addWidget(self.refresh_btn)
        action_row.addWidget(self.restore_btn)
        action_row.addWidget(self.delete_btn)
        action_row.addStretch()
        action_row.addWidget(self.close_btn)
        layout.addLayout(action_row)

        self.refresh_backups()

    def refresh_backups(self) -> None:
        self.table.setRowCount(0)
        try:
            entries = list(self.backup_manager.list_backups())
        except Exception:
            entries = []
        self._entries = entries

        for entry in entries:
            row = self.table.rowCount()
            self.table.insertRow(row)
            if isinstance(entry, dict):
                ts = str(entry.get("created_at") or entry.get("timestamp") or "")
                fmt = str(entry.get("format_name") or entry.get("format_id") or "")
                size_b = int(entry.get("size_bytes", 0))
                orig = str(entry.get("original_path") or entry.get("target_path") or "")
                bpath = str(entry.get("backup_path") or entry.get("path") or "")
            else:
                ts = str(getattr(entry, "created_at", ""))
                fmt = str(getattr(entry, "format_name", getattr(entry, "format_id", "")))
                size_b = int(getattr(entry, "size_bytes", 0))
                orig = str(getattr(entry, "original_path", ""))
                bpath = str(getattr(entry, "backup_path", str(entry)))

            size_str = f"{size_b / 1024:.1f} KB" if size_b >= 1024 else f"{size_b} B"
            self.table.setItem(row, 0, QTableWidgetItem(ts[:19].replace("T", " ")))
            self.table.setItem(row, 1, QTableWidgetItem(fmt))
            self.table.setItem(row, 2, QTableWidgetItem(size_str))
            self.table.setItem(row, 3, QTableWidgetItem(orig))
            self.table.setItem(row, 4, QTableWidgetItem(bpath))

    def _selected_backup_path(self) -> Optional[str]:
        row = self.table.currentRow()
        if row < 0 or row >= len(self._entries):
            return None
        entry = self._entries[row]
        if isinstance(entry, dict):
            return str(entry.get("backup_path") or entry.get("path") or "")
        return str(getattr(entry, "backup_path", str(entry)))

    def _restore_selected(self) -> None:
        bpath = self._selected_backup_path()
        if not bpath:
            QMessageBox.information(self, "Backup Manager", "Select a backup entry to restore.")
            return
        try:
            restore_fn = getattr(self.backup_manager, "restore_backup", None) or getattr(
                self.backup_manager, "restore"
            )
            restored_to = restore_fn(bpath)
            QMessageBox.information(self, "Backup Restored", f"Restored backup to:\n{restored_to}")
        except Exception as exc:
            QMessageBox.critical(self, "Restore Failed", str(exc))

    def _delete_selected(self) -> None:
        bpath = self._selected_backup_path()
        if not bpath:
            QMessageBox.information(self, "Backup Manager", "Select a backup entry to delete.")
            return
        try:
            delete_fn = getattr(self.backup_manager, "delete_backup", None)
            if delete_fn and delete_fn(bpath):
                self.refresh_backups()
        except Exception as exc:
            QMessageBox.critical(self, "Delete Failed", str(exc))


class ConversionReportDialog(QDialog):
    """Dialog showing ConversionReport statistics with Export JSON & Export Markdown buttons."""

    def __init__(
        self,
        report: ConversionReport,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.report = report
        self.setWindowTitle("Conversion Report")
        self.resize(1020, 580)
        self.setAutoFillBackground(True)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        apply_dark_title_bar(self)

        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        # Summary Grid
        summary_frame = QFrame()
        summary_frame.setObjectName("InspectorPanel")
        grid = QGridLayout(summary_frame)
        grid.setContentsMargins(12, 10, 12, 10)
        grid.setSpacing(8)

        ok_count = sum(1 for r in report.results if r.success)
        dry_count = sum(1 for r in report.results if r.dry_run)
        title = QLabel("Conversion Run Summary" + (" (Dry-Run Preview)" if dry_count == len(report.results) and report.results else ""))
        title.setObjectName("TitleLabel")
        grid.addWidget(title, 0, 0, 1, 4)

        grid.addWidget(QLabel(f"Source: {report.source_format.value}"), 1, 0)
        grid.addWidget(QLabel(f"Tracks: {report.selected_tracks} / {report.total_source_tracks}"), 1, 1)
        grid.addWidget(QLabel(f"Targets OK: {ok_count} / {len(report.results)}"), 1, 2)
        grid.addWidget(QLabel(f"MIK Enriched: {report.mik_enriched_tracks}"), 1, 3)

        src_lbl = QLabel(f"Path: {report.source_path or '(In-Memory Library)'}")
        src_lbl.setObjectName("MutedLabel")
        grid.addWidget(src_lbl, 2, 0, 1, 4)
        layout.addWidget(summary_frame)

        # Target results table
        self.table = QTableWidget(0, 9)
        self.table.setHorizontalHeaderLabels([
            "Format",
            "Status",
            "Tracks",
            "Lists",
            "Hot",
            "Mem",
            "Loops",
            "Grids",
            "Target Path",
        ])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(8, QHeaderView.ResizeMode.Stretch)
        self.table.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setAlternatingRowColors(True)

        for r in report.results:
            row = self.table.rowCount()
            self.table.insertRow(row)
            status = "DRY-RUN" if (r.success and r.dry_run) else ("OK" if r.success else f"FAILED: {r.error or ''}")
            self.table.setItem(row, 0, QTableWidgetItem(r.target_format.value))
            status_item = QTableWidgetItem(status)
            status_item.setForeground(
                QColor(COLORS["warning"] if r.dry_run else (COLORS["success"] if r.success else COLORS["danger"]))
            )
            self.table.setItem(row, 1, status_item)
            self.table.setItem(row, 2, QTableWidgetItem(f"{r.tracks_written} ({r.tracks_added}/{r.tracks_updated})"))
            self.table.setItem(row, 3, QTableWidgetItem(str(r.playlists_written)))
            self.table.setItem(row, 4, QTableWidgetItem(str(r.hot_cues_written)))
            self.table.setItem(row, 5, QTableWidgetItem(str(r.memory_cues_written)))
            self.table.setItem(row, 6, QTableWidgetItem(str(r.loops_written)))
            self.table.setItem(row, 7, QTableWidgetItem(f"{r.beatgrids_written} ({r.dynamic_beatgrids_written})"))
            self.table.setItem(row, 8, QTableWidgetItem(r.target_path))

        layout.addWidget(self.table, 2)

        # Markdown / Warnings preview
        self.preview_edit = QPlainTextEdit()
        self.preview_edit.setReadOnly(True)
        self.preview_edit.setPlainText(report.to_markdown())
        self.preview_edit.setMaximumHeight(165)
        layout.addWidget(self.preview_edit, 1)

        # Export buttons
        btn_row = QHBoxLayout()
        self.export_json_btn = QPushButton("Export JSON")
        self.export_json_btn.clicked.connect(self._on_export_json)
        self.export_md_btn = QPushButton("Export Markdown")
        self.export_md_btn.clicked.connect(self._on_export_markdown)
        self.close_btn = QPushButton("Close")
        self.close_btn.setProperty("variant", "primary")
        self.close_btn.clicked.connect(self.accept)

        btn_row.addWidget(self.export_json_btn)
        btn_row.addWidget(self.export_md_btn)
        btn_row.addStretch()
        btn_row.addWidget(self.close_btn)
        layout.addLayout(btn_row)

    def export_json(self, file_path: str) -> str:
        """Write report JSON to file_path and return the path."""
        out = Path(file_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(self.report.to_dict(), indent=2), encoding="utf-8")
        return str(out)

    def export_markdown(self, file_path: str) -> str:
        """Write report Markdown to file_path and return the path."""
        out = Path(file_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(self.report.to_markdown(), encoding="utf-8")
        return str(out)

    def _on_export_json(self) -> None:
        chosen, _ = QFileDialog.getSaveFileName(
            self, "Export Conversion Report (JSON)", "conversion_report.json", "JSON Files (*.json)"
        )
        if chosen:
            self.export_json(chosen)

    def _on_export_markdown(self) -> None:
        chosen, _ = QFileDialog.getSaveFileName(
            self, "Export Conversion Report (Markdown)", "conversion_report.md", "Markdown Files (*.md)"
        )
        if chosen:
            self.export_markdown(chosen)
