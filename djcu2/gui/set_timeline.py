"""Custom QPainter timeline widget for DJ set energy, BPM, and transition flow."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any, Optional

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QLinearGradient,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPen,
)
from PySide6.QtWidgets import QSizePolicy, QToolTip, QWidget

from djcu2.core.model import Track
from djcu2.gui.theme import COLORS

if TYPE_CHECKING:
    from djcu2.core.set_designer import SetAnalysis

RATING_COLORS: dict[str, str] = {
    "excellent": "#22C55E",
    "good": "#38BDF8",
    "caution": "#F59E0B",
    "clash": "#EF4444",
}

_CAMELOT_NUM_RE = re.compile(r"^(\d{1,2})([AB])$", re.IGNORECASE)


def _camelot_badge_color(key_str: str) -> QColor:
    """Return a pleasant Camelot-wheel hue for a Camelot key like '8A' or '11B'."""
    cleaned = (key_str or "").strip().upper()
    m = _CAMELOT_NUM_RE.match(cleaned)
    if not m:
        return QColor(COLORS["text_secondary"])
    num = max(1, min(12, int(m.group(1))))
    hue = ((num - 1) * 30) % 360
    sat = 195 if m.group(2) == "A" else 220
    val = 235
    return QColor.fromHsv(hue, sat, val)


class SetTimelineWidget(QWidget):
    """Interactive dark-studio timeline showing Energy curve, Target curve, BPM, and transition flow."""

    track_selected = Signal(int)
    transition_selected = Signal(int)

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._tracks: list[Track] = []
        self._analysis: Optional[SetAnalysis] = None
        self._selected_index: int = -1
        self._hover_track_index: int = -1
        self._hover_transition_index: int = -1

        self._node_hit_rects: list[tuple[int, QRectF, QPointF]] = []
        self._transition_hit_rects: list[tuple[int, QRectF]] = []

        self.setMinimumHeight(196)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        self.setMouseTracking(True)

    def set_data(
        self,
        tracks: list[Track],
        analysis: Optional[SetAnalysis],
        selected_index: int = -1,
    ) -> None:
        """Update displayed setlist tracks, analysis curves, and active selection."""
        self._tracks = list(tracks)
        self._analysis = analysis
        self._selected_index = selected_index if 0 <= selected_index < len(self._tracks) else -1
        self._hover_track_index = -1
        self._hover_transition_index = -1
        self.update()

    def set_selected_index(self, selected_index: int) -> None:
        """Highlight the selected track index without rebuilding curve data."""
        self._selected_index = selected_index if 0 <= selected_index < len(self._tracks) else -1
        self.update()

    def _plot_rect(self) -> QRectF:
        left = 44.0
        right = 52.0
        top = 30.0
        bottom = 52.0
        w = max(80.0, float(self.width()) - left - right)
        h = max(60.0, float(self.height()) - top - bottom)
        return QRectF(left, top, w, h)

    def _x_positions(self, plot: QRectF, count: int) -> list[float]:
        if count <= 0:
            return []
        if count == 1:
            return [plot.center().x()]
        pad = min(28.0, plot.width() * 0.08)
        usable = max(20.0, plot.width() - 2.0 * pad)
        step = usable / float(count - 1)
        return [plot.left() + pad + i * step for i in range(count)]

    def _energy_points(self) -> list[float]:
        n = len(self._tracks)
        if (
            self._analysis is not None
            and getattr(self._analysis, "energy_points", None)
            and len(self._analysis.energy_points) == n
        ):
            return [max(1.0, min(10.0, float(e))) for e in self._analysis.energy_points]
        pts: list[float] = []
        for t in self._tracks:
            val = float(t.energy) if t.energy is not None else 5.0
            pts.append(max(1.0, min(10.0, val)))
        return pts

    def _bpm_points(self) -> list[Optional[float]]:
        n = len(self._tracks)
        if (
            self._analysis is not None
            and getattr(self._analysis, "bpm_points", None)
            and len(self._analysis.bpm_points) == n
        ):
            return list(self._analysis.bpm_points)
        return [t.bpm for t in self._tracks]

    def _key_points(self) -> list[str]:
        n = len(self._tracks)
        if (
            self._analysis is not None
            and getattr(self._analysis, "key_points", None)
            and len(self._analysis.key_points) == n
        ):
            return list(self._analysis.key_points)
        return [t.musical_key or "--" for t in self._tracks]

    @staticmethod
    def _energy_to_y(energy: float, plot: QRectF) -> float:
        norm = max(0.0, min(1.0, (energy - 1.0) / 9.0))
        return plot.bottom() - norm * plot.height()

    @staticmethod
    def _bpm_range(bpms: list[Optional[float]]) -> tuple[float, float]:
        valid = [b for b in bpms if b is not None and b > 0]
        if not valid:
            return (110.0, 140.0)
        lo = min(valid)
        hi = max(valid)
        span = hi - lo
        if span < 10.0:
            mid = (lo + hi) * 0.5
            lo = mid - 5.0
            hi = mid + 5.0
        else:
            pad = span * 0.15
            lo -= pad
            hi += pad
        return (max(40.0, lo), hi)

    @staticmethod
    def _bpm_to_y(bpm: float, lo: float, hi: float, plot: QRectF) -> float:
        norm = max(0.0, min(1.0, (bpm - lo) / max(1.0, hi - lo)))
        return plot.bottom() - norm * plot.height()

    @staticmethod
    def _smooth_curve_path(points: list[QPointF]) -> QPainterPath:
        path = QPainterPath()
        if not points:
            return path
        path.moveTo(points[0])
        if len(points) == 1:
            return path
        for idx in range(len(points) - 1):
            p0 = points[idx]
            p1 = points[idx + 1]
            mid_x = (p0.x() + p1.x()) * 0.5
            path.cubicTo(QPointF(mid_x, p0.y()), QPointF(mid_x, p1.y()), p1)
        return path

    def _hit_test(self, pos: QPointF) -> tuple[int, int]:
        """Return (track_idx, transition_idx), at most one >= 0."""
        # Prefer transition pill hits when cursor is directly on a transition pill/rail segment
        for t_idx, rect in self._transition_hit_rects:
            if rect.contains(pos):
                # Check if cursor is actually closer to one of the track circles
                best_node = -1
                best_d = 15.0
                for n_idx, _nrect, center in self._node_hit_rects:
                    d = ((pos.x() - center.x()) ** 2 + (pos.y() - center.y()) ** 2) ** 0.5
                    if d < best_d:
                        best_d = d
                        best_node = n_idx
                if best_node >= 0:
                    return (best_node, -1)
                return (-1, t_idx)

        for n_idx, rect, _center in self._node_hit_rects:
            if rect.contains(pos):
                return (n_idx, -1)

        return (-1, -1)

    def _track_tooltip(self, idx: int) -> str:
        if not (0 <= idx < len(self._tracks)):
            return ""
        t = self._tracks[idx]
        energies = self._energy_points()
        keys = self._key_points()
        bpm_str = f"{t.bpm:.1f}" if t.bpm else "--"
        key_str = keys[idx] or "--"
        energy_val = int(round(energies[idx]))
        title = t.title or t.file_path
        artist = f" — {t.artist}" if t.artist else ""
        lines = [
            f"#{idx + 1} {title}{artist}",
            f"BPM: {bpm_str}  |  Key: {key_str}  |  Energy: {energy_val}/10",
        ]
        if self._analysis is not None and getattr(self._analysis, "transitions", None):
            trs = self._analysis.transitions
            if idx > 0 and idx - 1 < len(trs):
                tr_in = trs[idx - 1]
                lines.append(
                    f"In from #{idx}: {tr_in.overall_score:.0f}/100 ({tr_in.rating})"
                )
            if idx < len(trs):
                tr_out = trs[idx]
                lines.append(
                    f"Out to #{idx + 2}: {tr_out.overall_score:.0f}/100 ({tr_out.rating})"
                )
        return "\n".join(lines)

    def _transition_tooltip(self, idx: int) -> str:
        if not (0 <= idx < len(self._tracks) - 1):
            return ""
        ta = self._tracks[idx]
        tb = self._tracks[idx + 1]
        name_a = ta.title or f"Track {idx + 1}"
        name_b = tb.title or f"Track {idx + 2}"
        if (
            self._analysis is not None
            and getattr(self._analysis, "transitions", None)
            and idx < len(self._analysis.transitions)
        ):
            tr = self._analysis.transitions[idx]
            return (
                f"Transition #{idx + 1} -> #{idx + 2}: {name_a} -> {name_b}\n"
                f"Score: {tr.overall_score:.0f}/100 ({tr.rating.upper()})\n"
                f"Harmonic: {tr.harmonic_label} ({tr.harmonic_score:.0f})  |  "
                f"BPM: {tr.bpm_relation} ({tr.bpm_score:.0f})"
            )
        return f"Transition #{idx + 1} -> #{idx + 2}: {name_a} -> {name_b}"

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        pos = event.position()
        t_idx, tr_idx = self._hit_test(pos)
        changed = (
            t_idx != self._hover_track_index or tr_idx != self._hover_transition_index
        )
        self._hover_track_index = t_idx
        self._hover_transition_index = tr_idx

        if t_idx >= 0:
            self.setCursor(Qt.CursorShape.PointingHandCursor)
            tip = self._track_tooltip(t_idx)
            QToolTip.showText(event.globalPosition().toPoint(), tip, self)
        elif tr_idx >= 0:
            self.setCursor(Qt.CursorShape.PointingHandCursor)
            tip = self._transition_tooltip(tr_idx)
            QToolTip.showText(event.globalPosition().toPoint(), tip, self)
        else:
            self.setCursor(Qt.CursorShape.ArrowCursor)
            QToolTip.hideText()

        if changed:
            self.update()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event: Any) -> None:  # noqa: ARG002
        if self._hover_track_index != -1 or self._hover_transition_index != -1:
            self._hover_track_index = -1
            self._hover_transition_index = -1
            self.setCursor(Qt.CursorShape.ArrowCursor)
            self.update()
        super().leaveEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            t_idx, tr_idx = self._hit_test(event.position())
            if t_idx >= 0:
                self._selected_index = t_idx
                self.track_selected.emit(t_idx)
                self.update()
            elif tr_idx >= 0:
                self.transition_selected.emit(tr_idx)
                self.update()
        super().mousePressEvent(event)

    def paintEvent(self, event: Any) -> None:  # noqa: ARG002
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        self._node_hit_rects.clear()
        self._transition_hit_rects.clear()

        outer = QRectF(1.0, 1.0, max(10.0, self.width() - 2.0), max(10.0, self.height() - 2.0))
        painter.setPen(QPen(QColor(COLORS["border"]), 1.0))
        painter.setBrush(QBrush(QColor(COLORS["bg_panel"])))
        painter.drawRoundedRect(outer, 8.0, 8.0)

        plot = self._plot_rect()
        self._draw_header(painter, outer)
        self._draw_grid(painter, plot)

        n = len(self._tracks)
        if n == 0:
            painter.setPen(QColor(COLORS["text_muted"]))
            painter.setFont(QFont("Segoe UI", 10))
            painter.drawText(
                plot,
                Qt.AlignmentFlag.AlignCenter,
                "Add tracks or click Auto-Design Set to visualize Energy, BPM & Harmonic Flow",
            )
            return

        xs = self._x_positions(plot, n)
        energies = self._energy_points()
        bpms = self._bpm_points()
        keys = self._key_points()
        bpm_lo, bpm_hi = self._bpm_range(bpms)

        self._draw_axes(painter, plot, bpm_lo, bpm_hi)

        # Selected track vertical guide
        if 0 <= self._selected_index < n:
            sx = xs[self._selected_index]
            band = QRectF(sx - 14.0, plot.top(), 28.0, plot.height())
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(0, 194, 255, 18))
            painter.drawRect(band)
            guide_pen = QPen(QColor(COLORS["accent"]), 1.2, Qt.PenStyle.DashLine)
            painter.setPen(guide_pen)
            painter.drawLine(QPointF(sx, plot.top()), QPointF(sx, plot.bottom()))

        # Faint dashed target energy curve
        if self._analysis is not None and getattr(self._analysis, "target_energy_curve", None):
            target_vals = list(self._analysis.target_energy_curve)
            if target_vals:
                t_pts: list[QPointF] = []
                if len(target_vals) == n:
                    for i, val in enumerate(target_vals):
                        t_pts.append(QPointF(xs[i], self._energy_to_y(float(val), plot)))
                else:
                    left_x = xs[0]
                    span_x = max(1.0, xs[-1] - xs[0])
                    denom = max(1, len(target_vals) - 1)
                    for i, val in enumerate(target_vals):
                        px = left_x + (i / denom) * span_x
                        t_pts.append(QPointF(px, self._energy_to_y(float(val), plot)))
                if len(t_pts) >= 2:
                    t_path = self._smooth_curve_path(t_pts)
                    t_pen = QPen(QColor(148, 163, 184, 115), 1.6, Qt.PenStyle.DashLine)
                    painter.setPen(t_pen)
                    painter.setBrush(Qt.BrushStyle.NoBrush)
                    painter.drawPath(t_path)

        # Smooth filled Energy curve (warm amber -> magenta)
        e_pts = [QPointF(xs[i], self._energy_to_y(energies[i], plot)) for i in range(n)]
        if n >= 2:
            e_path = self._smooth_curve_path(e_pts)
            fill_path = QPainterPath(e_path)
            fill_path.lineTo(QPointF(e_pts[-1].x(), plot.bottom()))
            fill_path.lineTo(QPointF(e_pts[0].x(), plot.bottom()))
            fill_path.closeSubpath()

            fill_grad = QLinearGradient(plot.left(), plot.top(), plot.left(), plot.bottom())
            fill_grad.setColorAt(0.0, QColor(245, 158, 11, 88))
            fill_grad.setColorAt(0.55, QColor(236, 72, 153, 46))
            fill_grad.setColorAt(1.0, QColor(236, 72, 153, 4))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QBrush(fill_grad))
            painter.drawPath(fill_path)

            stroke_grad = QLinearGradient(plot.left(), plot.top(), plot.right(), plot.top())
            stroke_grad.setColorAt(0.0, QColor("#F59E0B"))
            stroke_grad.setColorAt(1.0, QColor("#EC4899"))
            painter.setPen(QPen(QBrush(stroke_grad), 2.4, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawPath(e_path)

        # Energy dots
        for i, pt in enumerate(e_pts):
            is_sel = i == self._selected_index
            is_hov = i == self._hover_track_index
            r = 5.0 if (is_sel or is_hov) else 3.5
            painter.setPen(QPen(QColor("#0F1117"), 1.5))
            painter.setBrush(QColor("#F59E0B") if not is_sel else QColor("#EC4899"))
            painter.drawEllipse(pt, r, r)

        # BPM polyline (cyan accent)
        bpm_pts: list[QPointF] = []
        for i, b in enumerate(bpms):
            if b is not None and b > 0:
                bpm_pts.append(QPointF(xs[i], self._bpm_to_y(float(b), bpm_lo, bpm_hi, plot)))
        if len(bpm_pts) >= 2:
            painter.setPen(QPen(QColor(COLORS["accent"]), 2.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            bpm_path = QPainterPath()
            bpm_path.moveTo(bpm_pts[0])
            for pt in bpm_pts[1:]:
                bpm_path.lineTo(pt)
            painter.drawPath(bpm_path)
        for pt in bpm_pts:
            painter.setPen(QPen(QColor(COLORS["bg_panel"]), 1.2))
            painter.setBrush(QColor(COLORS["accent"]))
            painter.drawEllipse(pt, 3.0, 3.0)

        # Bottom flow rail: transition segments + clickable track nodes & key badges
        rail_y = plot.bottom() + 17.0
        transitions = getattr(self._analysis, "transitions", []) if self._analysis is not None else []

        for i in range(n - 1):
            x0 = xs[i]
            x1 = xs[i + 1]
            seg_start = x0 + 12.0
            seg_end = x1 - 12.0
            tr = transitions[i] if i < len(transitions) else None
            rating = getattr(tr, "rating", "") if tr is not None else ""
            col_hex = RATING_COLORS.get(rating, COLORS["border"])
            seg_col = QColor(col_hex)
            is_hov_tr = i == self._hover_transition_index

            if seg_end > seg_start:
                painter.setPen(
                    QPen(
                        seg_col.lighter(120) if is_hov_tr else seg_col,
                        4.5 if is_hov_tr else 3.2,
                        Qt.PenStyle.SolidLine,
                        Qt.PenCapStyle.RoundCap,
                    )
                )
                painter.drawLine(QPointF(seg_start, rail_y), QPointF(seg_end, rail_y))

                mid_x = (x0 + x1) * 0.5
                seg_w = seg_end - seg_start
                if tr is not None and seg_w >= 26.0:
                    pill = QRectF(mid_x - 13.0, rail_y - 8.5, 26.0, 17.0)
                    painter.setPen(QPen(seg_col, 1.2))
                    painter.setBrush(QColor(COLORS["bg_card"]))
                    painter.drawRoundedRect(pill, 8.0, 8.0)
                    painter.setPen(seg_col)
                    painter.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
                    painter.drawText(pill, Qt.AlignmentFlag.AlignCenter, f"{int(round(tr.overall_score))}")

                hit_rect = QRectF(
                    min(seg_start, mid_x - 14.0),
                    rail_y - 12.0,
                    max(seg_w, 28.0),
                    24.0,
                )
                self._transition_hit_rects.append((i, hit_rect))

        # Track nodes & Camelot key pills
        for i in range(n):
            cx = xs[i]
            is_sel = i == self._selected_index
            is_hov = i == self._hover_track_index
            node_center = QPointF(cx, rail_y)

            if is_sel or is_hov:
                glow = QColor(COLORS["accent"])
                glow.setAlpha(70 if is_sel else 45)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(glow)
                painter.drawEllipse(node_center, 14.0, 14.0)

            painter.setPen(
                QPen(
                    QColor(COLORS["accent"]) if is_sel else QColor("#475569"),
                    2.0 if is_sel else 1.3,
                )
            )
            painter.setBrush(QColor("#0E2B3A") if is_sel else QColor(COLORS["bg_elevated"]))
            painter.drawEllipse(node_center, 10.5, 10.5)

            painter.setPen(QColor(COLORS["text_primary"]))
            painter.setFont(QFont("Segoe UI", 8, QFont.Weight.Bold))
            painter.drawText(
                QRectF(cx - 11.0, rail_y - 10.5, 22.0, 21.0),
                Qt.AlignmentFlag.AlignCenter,
                str(i + 1),
            )

            # Camelot key pill below node
            key_text = (keys[i] or "--").strip()
            if len(key_text) > 5:
                key_text = key_text[:5]
            key_col = _camelot_badge_color(key_text)
            pill_w = max(28.0, min(42.0, 10.0 + len(key_text) * 6.5))
            key_rect = QRectF(cx - pill_w * 0.5, rail_y + 13.5, pill_w, 16.0)
            painter.setPen(QPen(key_col if key_text != "--" else QColor(COLORS["border"]), 1.0))
            painter.setBrush(QColor(COLORS["bg_card"]))
            painter.drawRoundedRect(key_rect, 7.0, 7.0)
            painter.setPen(key_col if key_text != "--" else QColor(COLORS["text_muted"]))
            painter.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
            painter.drawText(key_rect, Qt.AlignmentFlag.AlignCenter, key_text)

            # Generous clickable column rect for the node + plot column + badge
            col_rect = QRectF(cx - 15.0, plot.top(), 30.0, (rail_y + 32.0) - plot.top())
            self._node_hit_rects.append((i, col_rect, node_center))

    def _draw_header(self, painter: QPainter, outer: QRectF) -> None:
        painter.setPen(QColor(COLORS["text_secondary"]))
        painter.setFont(QFont("Segoe UI", 8, QFont.Weight.Bold))
        painter.drawText(
            QRectF(outer.left() + 12.0, outer.top() + 5.0, 220.0, 20.0),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            "SET FLOW TIMELINE",
        )

        # Compact right-aligned legend
        legend_items = [
            ("Energy", QColor("#F59E0B")),
            ("Target", QColor("#94A3B8")),
            ("BPM", QColor(COLORS["accent"])),
            ("80+", QColor(RATING_COLORS["excellent"])),
            ("60+", QColor(RATING_COLORS["good"])),
            ("40+", QColor(RATING_COLORS["caution"])),
            ("<40", QColor(RATING_COLORS["clash"])),
        ]
        x = outer.right() - 12.0
        y = outer.top() + 15.0
        font = QFont("Segoe UI", 7)
        painter.setFont(font)
        fm = painter.fontMetrics()
        for label, col in reversed(legend_items):
            tw = fm.horizontalAdvance(label)
            x -= tw
            painter.setPen(QColor(COLORS["text_secondary"]))
            painter.drawText(QRectF(x, outer.top() + 5.0, tw + 2.0, 20.0), Qt.AlignmentFlag.AlignVCenter, label)
            x -= 11.0
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(col)
            painter.drawEllipse(QPointF(x + 4.0, y), 3.5, 3.5)
            x -= 10.0

    def _draw_grid(self, painter: QPainter, plot: QRectF) -> None:
        painter.setPen(QPen(QColor("#202635"), 1.0))
        for step in range(5):
            y = plot.top() + (step / 4.0) * plot.height()
            painter.drawLine(QPointF(plot.left(), y), QPointF(plot.right(), y))

        # Plot frame baseline
        painter.setPen(QPen(QColor(COLORS["border"]), 1.0))
        painter.drawLine(QPointF(plot.left(), plot.bottom()), QPointF(plot.right(), plot.bottom()))

    def _draw_axes(self, painter: QPainter, plot: QRectF, bpm_lo: float, bpm_hi: float) -> None:
        font = QFont("Segoe UI", 7)
        painter.setFont(font)

        # Left axis: Energy 10 / 5 / 1
        painter.setPen(QColor("#F59E0B"))
        for label, e_val in (("E10", 10.0), ("E5", 5.0), ("E1", 1.0)):
            y = self._energy_to_y(e_val, plot)
            painter.drawText(
                QRectF(6.0, y - 8.0, 32.0, 16.0),
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                label,
            )

        # Right axis: BPM hi / mid / lo
        painter.setPen(QColor(COLORS["accent"]))
        bpm_mid = (bpm_lo + bpm_hi) * 0.5
        for val, y in (
            (bpm_hi, plot.top()),
            (bpm_mid, plot.center().y()),
            (bpm_lo, plot.bottom()),
        ):
            painter.drawText(
                QRectF(plot.right() + 6.0, y - 8.0, 42.0, 16.0),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                f"{val:.0f}",
            )
