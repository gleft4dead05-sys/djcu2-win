"""Interactive 3-band RGB DJ waveform canvas and shared bar renderer."""

from __future__ import annotations

from typing import Any, Optional

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QBrush, QColor, QFont, QMouseEvent, QPainter, QPen, QPolygonF
from PySide6.QtWidgets import QMenu, QSizePolicy, QWidget

from djcu2.core.model import CuePoint, CueType, Track
from djcu2.core.waveform import WaveformData
from djcu2.gui.theme import COLORS

WAVEFORM_COLOR_MODES = ("rgb", "blue", "neon")

_DEFAULT_HOT_CUE_COLORS = (
    "#EF4444",
    "#F97316",
    "#F59E0B",
    "#10B981",
    "#06B6D4",
    "#3B82F6",
    "#8B5CF6",
    "#EC4899",
)


def _format_ms_short(ms: Optional[float]) -> str:
    if ms is None or ms < 0:
        return "--:--"
    total_seconds = int(ms // 1000)
    minutes = total_seconds // 60
    seconds = total_seconds % 60
    return f"{minutes}:{seconds:02d}"


def _cue_color(cue: CuePoint, fallback_hex: str = COLORS["accent"]) -> QColor:
    if cue.color is not None:
        return QColor(cue.color.r, cue.color.g, cue.color.b)
    if cue.cue_type == CueType.HOT_CUE and cue.slot is not None:
        return QColor(_DEFAULT_HOT_CUE_COLORS[cue.slot % len(_DEFAULT_HOT_CUE_COLORS)])
    if cue.cue_type == CueType.LOOP or cue.is_loop:
        return QColor("#10B981")
    if cue.cue_type == CueType.MEMORY_CUE:
        return QColor("#F59E0B")
    return QColor(fallback_hex)


def _band_color(lo: int, mi: int, hi: int, color_mode: str, is_played: bool) -> QColor:
    total = lo + mi + hi
    if total <= 0:
        r, g, b = 45, 70, 105
    elif color_mode == "blue":
        hf = hi / float(max(1, total))
        mf = mi / float(max(1, total))
        r = int(20 + 90 * hf + 30 * mf)
        g = int(115 + 115 * hf + 55 * mf)
        b = 255
    elif color_mode == "neon":
        w_lo = lo / float(total)
        w_mi = mi / float(total)
        w_hi = hi / float(total)
        r = int(236 * w_lo + 148 * w_mi + 45 * w_hi)
        g = int(60 * w_lo + 85 * w_mi + 235 * w_hi)
        b = int(185 * w_lo + 250 * w_mi + 255 * w_hi)
    else:
        # 3-Band RGB DJ mode: Low = warm orange/red, Mid = emerald/amber, High = cyan/ice-blue
        w_lo = lo / float(total)
        w_mi = mi / float(total)
        w_hi = hi / float(total)
        r = int(249 * w_lo + 82 * w_mi + 70 * w_hi)
        g = int(95 * w_lo + 215 * w_mi + 205 * w_hi)
        b = int(38 * w_lo + 95 * w_mi + 255 * w_hi)

    r = max(0, min(255, r))
    g = max(0, min(255, g))
    b = max(0, min(255, b))
    if is_played:
        r = min(255, int(r * 1.12) + 12)
        g = min(255, int(g * 1.12) + 12)
        b = min(255, int(b * 1.12) + 12)
    return QColor(r, g, b)


def paint_waveform_bars(
    painter: QPainter,
    rect: QRectF,
    waveform: WaveformData,
    *,
    color_mode: str = "rgb",
    played_ratio: Optional[float] = None,
) -> None:
    """Paint mirrored 3-band DJ waveform bars centered inside ``rect``."""
    if waveform is None or waveform.columns <= 0 or rect.width() < 4.0 or rect.height() < 6.0:
        return

    cols = waveform.columns
    lo_buf = waveform.low
    mi_buf = waveform.mid
    hi_buf = waveform.high
    mid_y = rect.center().y()
    max_half_h = max(2.0, (rect.height() * 0.5) - 1.5)
    width = rect.width()
    step = 2.0 if width > 240.0 else 1.5
    bar_w = max(1.0, step - 0.35)

    clamped_played: Optional[float] = None
    if played_ratio is not None:
        clamped_played = max(0.0, min(1.0, float(played_ratio)))

    painter.save()
    painter.setPen(Qt.PenStyle.NoPen)

    x_ofs = 0.0
    while x_ofs < width:
        ratio = x_ofs / max(1.0, width)
        c0 = int(ratio * cols)
        c1 = int(((x_ofs + step) / max(1.0, width)) * cols)
        c0 = max(0, min(cols - 1, c0))
        c1 = max(c0 + 1, min(cols, c1))

        lo = 0
        mi = 0
        hi = 0
        for idx in range(c0, c1):
            lv = lo_buf[idx]
            mv = mi_buf[idx]
            hv = hi_buf[idx]
            if lv > lo:
                lo = lv
            if mv > mi:
                mi = mv
            if hv > hi:
                hi = hv

        peak = max(lo, mi, hi)
        if peak > 1:
            energy = (peak * 0.72 + ((lo + mi + hi) / 3.0) * 0.28) / 255.0
            half_h = max(1.5, min(max_half_h, energy * max_half_h))
            is_played = clamped_played is not None and ratio <= clamped_played
            base_col = _band_color(lo, mi, hi, color_mode, is_played)

            outer_col = QColor(base_col)
            outer_col.setAlpha(230 if is_played or clamped_played is None else 170)
            painter.setBrush(QBrush(outer_col))
            painter.drawRect(QRectF(rect.left() + x_ofs, mid_y - half_h, bar_w, half_h * 2.0))

            core_h = max(1.0, half_h * 0.36)
            core_col = QColor(base_col).lighter(135)
            core_col.setAlpha(220 if is_played or clamped_played is None else 140)
            painter.setBrush(QBrush(core_col))
            painter.drawRect(QRectF(rect.left() + x_ofs, mid_y - core_h, bar_w, core_h * 2.0))

        x_ofs += step

    # Subtle center axis hairline
    painter.setPen(QPen(QColor(255, 255, 255, 26), 1))
    painter.drawLine(QPointF(rect.left(), mid_y), QPointF(rect.right(), mid_y))
    painter.restore()


class WaveformWidget(QWidget):
    """Interactive 3-band RGB DJ waveform display with cue, grid, mix markers, and scrubbing."""

    seek_requested = Signal(int)
    cue_clicked = Signal(object)
    color_mode_changed = Signal(str)

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._track: Optional[Track] = None
        self._waveform: Optional[WaveformData] = None
        self._loading: bool = False
        self._mix_in_ms: Optional[float] = None
        self._mix_out_ms: Optional[float] = None
        self._position_ms: int = 0
        self._duration_ms: int = 0
        self._selected_cue: Optional[CuePoint] = None
        self._color_mode: str = "rgb"
        self._scrubbing: bool = False
        self._hover_x: Optional[float] = None

        self.setMinimumHeight(70)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    @property
    def waveform(self) -> Optional[WaveformData]:
        return self._waveform

    @property
    def color_mode(self) -> str:
        return self._color_mode

    @property
    def position_ms(self) -> int:
        return self._position_ms

    @property
    def duration_ms(self) -> int:
        return self._duration_ms

    @property
    def is_loading(self) -> bool:
        return self._loading

    def set_track(
        self,
        track: Optional[Track],
        *,
        mix_in_ms: Optional[float] = None,
        mix_out_ms: Optional[float] = None,
        waveform: Optional[WaveformData] = None,
    ) -> None:
        self._track = track
        self._mix_in_ms = mix_in_ms
        self._mix_out_ms = mix_out_ms
        self._waveform = waveform
        self._loading = False
        self._selected_cue = None
        if track is None:
            self._position_ms = 0
            self._duration_ms = 0
        else:
            self._duration_ms = int(track.duration_ms or 0)
            self._position_ms = min(self._position_ms, max(0, self._duration_ms)) if self._duration_ms > 0 else 0
        self.update()

    def set_waveform(self, waveform: Optional[WaveformData]) -> None:
        self._waveform = waveform
        self._loading = False
        if waveform is not None and waveform.duration_ms and waveform.duration_ms > 0 and self._duration_ms <= 0:
            self._duration_ms = int(waveform.duration_ms)
        self.update()

    def set_loading(self, loading: bool) -> None:
        self._loading = bool(loading)
        self.update()

    def set_mix_points(
        self,
        mix_in_ms: Optional[float],
        mix_out_ms: Optional[float],
    ) -> None:
        self._mix_in_ms = mix_in_ms
        self._mix_out_ms = mix_out_ms
        self.update()

    def set_position_ms(self, position_ms: int, duration_ms: Optional[int] = None) -> None:
        if duration_ms is not None and duration_ms > 0:
            self._duration_ms = int(duration_ms)
        self._position_ms = max(0, int(position_ms))
        self.update()

    def set_selected_cue(self, cue: Optional[CuePoint]) -> None:
        self._selected_cue = cue
        self.update()

    def set_color_mode(self, mode: str) -> None:
        normalized = (mode or "rgb").strip().lower()
        if normalized not in WAVEFORM_COLOR_MODES:
            normalized = "rgb"
        if normalized != self._color_mode:
            self._color_mode = normalized
            self.color_mode_changed.emit(self._color_mode)
            self.update()

    def cycle_color_mode(self) -> str:
        idx = WAVEFORM_COLOR_MODES.index(self._color_mode)
        nxt = WAVEFORM_COLOR_MODES[(idx + 1) % len(WAVEFORM_COLOR_MODES)]
        self.set_color_mode(nxt)
        return nxt

    def _effective_duration_ms(self) -> float:
        candidates: list[float] = [float(self._duration_ms or 0)]
        if self._waveform is not None and self._waveform.duration_ms:
            candidates.append(float(self._waveform.duration_ms))
        if self._track is not None:
            if self._track.duration_ms:
                candidates.append(float(self._track.duration_ms))
            for cue in self._track.cues:
                candidates.append(cue.position_ms)
                if cue.end_ms:
                    candidates.append(cue.end_ms)
            for marker in self._track.beatgrid.markers:
                candidates.append(marker.position_ms)
        if self._mix_in_ms is not None:
            candidates.append(self._mix_in_ms)
        if self._mix_out_ms is not None:
            candidates.append(self._mix_out_ms)
        mx = max(candidates) if candidates else 0.0
        return max(mx, 10_000.0)

    def _lane_rect(self) -> QRectF:
        return QRectF(8.0, 16.0, max(32.0, self.width() - 16.0), max(28.0, self.height() - 22.0))

    @staticmethod
    def _ms_to_x(ms: float, lane: QRectF, duration_ms: float) -> float:
        ratio = max(0.0, min(1.0, ms / max(1.0, duration_ms)))
        return lane.left() + ratio * lane.width()

    @staticmethod
    def _x_to_ms(x: float, lane: QRectF, duration_ms: float) -> int:
        ratio = max(0.0, min(1.0, (x - lane.left()) / max(1.0, lane.width())))
        return int(round(ratio * duration_ms))

    def _nearest_cue_at(self, click_x: float, lane: QRectF, duration_ms: float) -> Optional[CuePoint]:
        if self._track is None or not self._track.cues:
            return None
        nearest: Optional[CuePoint] = None
        best_dist = 10.0
        for cue in self._track.cues:
            cx = self._ms_to_x(cue.position_ms, lane, duration_ms)
            dist = abs(cx - click_x)
            if dist < best_dist:
                best_dist = dist
                nearest = cue
        return nearest

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.RightButton:
            self._show_context_menu(event)
            return
        if event.button() != Qt.MouseButton.LeftButton:
            super().mousePressEvent(event)
            return

        lane = self._lane_rect()
        duration = self._effective_duration_ms()
        click_x = event.position().x()

        cue = self._nearest_cue_at(click_x, lane, duration)
        if cue is not None:
            self._selected_cue = cue
            target_ms = int(max(0.0, cue.position_ms))
            self._position_ms = target_ms
            self.cue_clicked.emit(cue)
            self.seek_requested.emit(target_ms)
            self.update()
            return

        if self._track is not None or self._waveform is not None or self._duration_ms > 0:
            self._scrubbing = True
            target_ms = self._x_to_ms(click_x, lane, duration)
            self._position_ms = target_ms
            self.seek_requested.emit(target_ms)
            self.update()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        lane = self._lane_rect()
        duration = self._effective_duration_ms()
        mx = event.position().x()
        self._hover_x = mx if lane.left() <= mx <= lane.right() else None

        if self._scrubbing:
            target_ms = self._x_to_ms(mx, lane, duration)
            self._position_ms = target_ms
            self.seek_requested.emit(target_ms)

        if self._hover_x is not None:
            hover_ms = self._x_to_ms(mx, lane, duration)
            near_cue = self._nearest_cue_at(mx, lane, duration)
            if near_cue is not None:
                cname = near_cue.name or near_cue.cue_type.value.replace("_", " ").title()
                self.setToolTip(f"{cname} @ {_format_ms_short(near_cue.position_ms)}")
            else:
                self.setToolTip(f"Seek to {_format_ms_short(hover_ms)}")
        self.update()
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if self._scrubbing and event.button() == Qt.MouseButton.LeftButton:
            self._scrubbing = False
            self.update()
        super().mouseReleaseEvent(event)

    def leaveEvent(self, event: Any) -> None:
        self._hover_x = None
        self.update()
        super().leaveEvent(event)

    def _show_context_menu(self, event: QMouseEvent) -> None:
        menu = QMenu(self)
        menu.setStyleSheet(
            f"QMenu {{ background-color: {COLORS['bg_card']}; border: 1px solid {COLORS['border']}; }}"
            f"QMenu::item {{ padding: 6px 16px; color: {COLORS['text_primary']}; }}"
            f"QMenu::item:selected {{ background-color: {COLORS['bg_hover']}; color: {COLORS['accent']}; }}"
        )
        labels = {
            "rgb": "3-Band RGB",
            "blue": "Classic Blue",
            "neon": "Neon Spectrum",
        }
        for mode_key in WAVEFORM_COLOR_MODES:
            act = menu.addAction(labels[mode_key])
            act.setCheckable(True)
            act.setChecked(self._color_mode == mode_key)
            act.triggered.connect(lambda _c=False, m=mode_key: self.set_color_mode(m))
        menu.exec(event.globalPosition().toPoint())

    def paintEvent(self, event: Any) -> None:  # noqa: ARG002
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        outer = QRectF(0.5, 0.5, max(10.0, self.width() - 1.0), max(10.0, self.height() - 1.0))
        painter.setPen(QPen(QColor(COLORS["border"]), 1))
        painter.setBrush(QBrush(QColor("#0B0F17")))
        painter.drawRoundedRect(outer, 6, 6)

        lane = self._lane_rect()
        duration = self._effective_duration_ms()

        # Top ruler ticks & color badge
        painter.setFont(QFont("Segoe UI", 7))
        step_ms = 30_000.0 if duration <= 300_000.0 else 60_000.0
        t = 0.0
        while t <= duration:
            tx = self._ms_to_x(t, lane, duration)
            painter.setPen(QPen(QColor("#222A3A"), 1))
            painter.drawLine(QPointF(tx, lane.top() - 3), QPointF(tx, lane.bottom()))
            if tx < lane.right() - 110:
                painter.setPen(QColor(COLORS["text_muted"]))
                label_x = lane.left() if t == 0.0 else (tx - 12)
                painter.drawText(QRectF(label_x, 1, 36, 13), Qt.AlignmentFlag.AlignLeft, _format_ms_short(t))
            t += step_ms

        mode_label = self._color_mode.upper()
        if self._loading:
            status_txt = f"{mode_label} • Analyzing..."
            status_col = QColor(COLORS["accent"])
        elif self._waveform is not None and not self._waveform.is_empty():
            status_txt = mode_label
            status_col = QColor(COLORS["text_muted"])
        elif self._track is not None and self._track.file_path.lower().startswith(("http://", "https://")):
            status_txt = f"{mode_label} • Stream"
            status_col = QColor(COLORS["text_muted"])
        elif self._track is not None:
            status_txt = f"{mode_label} • Offline"
            status_col = QColor(COLORS["text_muted"])
        else:
            status_txt = mode_label
            status_col = QColor(COLORS["text_muted"])

        painter.setPen(status_col)
        painter.drawText(QRectF(lane.right() - 130, 1, 128, 13), Qt.AlignmentFlag.AlignRight, status_txt)

        # Waveform lane background
        painter.setPen(QPen(QColor("#1E2636"), 1))
        painter.setBrush(QBrush(QColor("#0F1522")))
        painter.drawRoundedRect(lane, 4, 4)

        # Subtle beatgrid downbeat lines behind waveform
        if self._track is not None and self._track.beatgrid.markers:
            is_dyn = self._track.beatgrid.is_dynamic
            grid_col = QColor(COLORS["dynamic_grid"] if is_dyn else COLORS["static_grid"])
            grid_col.setAlpha(75)
            painter.setPen(QPen(grid_col, 1))
            for marker in self._track.beatgrid.markers[:24]:
                mx = self._ms_to_x(marker.position_ms, lane, duration)
                painter.drawLine(QPointF(mx, lane.top() + 1), QPointF(mx, lane.bottom() - 1))

        # Waveform bars (or empty/offline message)
        played_ratio = (
            max(0.0, min(1.0, float(self._position_ms) / max(1.0, duration)))
            if self._duration_ms > 0 or self._position_ms > 0
            else None
        )
        wave_rect = lane.adjusted(2.0, 4.0, -2.0, -4.0)
        if self._waveform is not None and not self._waveform.is_empty():
            paint_waveform_bars(
                painter,
                wave_rect,
                self._waveform,
                color_mode=self._color_mode,
                played_ratio=played_ratio,
            )
        else:
            mid_y = lane.center().y()
            painter.setPen(QPen(QColor("#243044"), 1))
            painter.drawLine(QPointF(lane.left() + 4, mid_y), QPointF(lane.right() - 4, mid_y))
            painter.setFont(QFont("Segoe UI", 8))
            painter.setPen(QColor(COLORS["text_muted"]))
            if self._loading:
                msg = "Analyzing 3-band waveform..."
            elif self._track is None:
                msg = "Select a track to view waveform & scrub"
            elif self._track.file_path.lower().startswith(("http://", "https://")):
                msg = "Streaming preview — click or drag anywhere to seek"
            else:
                msg = "Audio file offline — cues & seek bar active"
            painter.drawText(lane, Qt.AlignmentFlag.AlignCenter, msg)

        # Loop spans & cues
        if self._track is not None:
            for cue in self._track.cues:
                if (cue.cue_type == CueType.LOOP or cue.is_loop) and cue.end_ms and cue.end_ms > cue.position_ms:
                    x1 = self._ms_to_x(cue.position_ms, lane, duration)
                    x2 = self._ms_to_x(cue.end_ms, lane, duration)
                    col = _cue_color(cue, "#10B981")
                    fill = QColor(col)
                    fill.setAlpha(48)
                    painter.setPen(QPen(col, 1))
                    painter.setBrush(QBrush(fill))
                    painter.drawRect(QRectF(x1, lane.top() + 2, max(4.0, x2 - x1), lane.height() - 4))

            for cue in self._track.cues:
                cx = self._ms_to_x(cue.position_ms, lane, duration)
                col = _cue_color(cue)
                is_sel = cue is self._selected_cue
                painter.setPen(QPen(QColor("#FFFFFF") if is_sel else col, 2.0 if is_sel else 1.2))
                painter.drawLine(QPointF(cx, lane.top()), QPointF(cx, lane.bottom()))

                tag = ""
                if cue.cue_type == CueType.HOT_CUE and cue.slot is not None:
                    tag = str(cue.slot + 1) if cue.slot < 8 else str(cue.slot)
                elif cue.cue_type == CueType.MEMORY_CUE:
                    tag = "M"
                elif cue.cue_type == CueType.LOOP or cue.is_loop:
                    tag = "L"
                if tag:
                    fy = lane.top() + 2 if cue.cue_type == CueType.HOT_CUE else lane.bottom() - 13
                    painter.setBrush(QBrush(col))
                    painter.setPen(QPen(QColor("#FFFFFF") if is_sel else col, 1))
                    painter.drawRoundedRect(QRectF(cx - 5.5, fy, 11, 11), 2, 2)
                    painter.setPen(QColor("#090C10"))
                    painter.setFont(QFont("Segoe UI", 6, QFont.Weight.Bold))
                    painter.drawText(QRectF(cx - 5.5, fy, 11, 11), Qt.AlignmentFlag.AlignCenter, tag)

        # Mix-In & Mix-Out markers
        for ms_val, label, hex_col in (
            (self._mix_in_ms, "IN", "#10B981"),
            (self._mix_out_ms, "OUT", "#F59E0B"),
        ):
            if ms_val is None or ms_val < 0:
                continue
            mx = self._ms_to_x(ms_val, lane, duration)
            col = QColor(hex_col)
            pen = QPen(col, 1.5, Qt.PenStyle.DashLine)
            painter.setPen(pen)
            painter.drawLine(QPointF(mx, lane.top()), QPointF(mx, lane.bottom()))

            badge_w = 18.0 if label == "IN" else 24.0
            bx = min(max(lane.left(), mx - badge_w * 0.5), lane.right() - badge_w)
            by = lane.bottom() - 13.0
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QBrush(col))
            painter.drawRoundedRect(QRectF(bx, by, badge_w, 12.0), 3, 3)
            painter.setPen(QColor("#081016"))
            painter.setFont(QFont("Segoe UI", 6, QFont.Weight.Bold))
            painter.drawText(QRectF(bx, by, badge_w, 12.0), Qt.AlignmentFlag.AlignCenter, label)

        # Hover hairline
        if self._hover_x is not None and lane.left() <= self._hover_x <= lane.right():
            painter.setPen(QPen(QColor(255, 255, 255, 70), 1))
            painter.drawLine(QPointF(self._hover_x, lane.top()), QPointF(self._hover_x, lane.bottom()))

        # Playhead cursor
        if self._duration_ms > 0 or self._position_ms > 0:
            px = self._ms_to_x(float(self._position_ms), lane, duration)
            painter.setPen(QPen(QColor("#FFFFFF"), 2.0))
            painter.drawLine(QPointF(px, lane.top() - 2), QPointF(px, lane.bottom() + 1))

            tri = QPolygonF(
                [
                    QPointF(px - 4.5, lane.top() - 4.0),
                    QPointF(px + 4.5, lane.top() - 4.0),
                    QPointF(px, lane.top() + 2.0),
                ]
            )
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QBrush(QColor("#FFFFFF")))
            painter.drawPolygon(tri)

        painter.end()
