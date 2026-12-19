"""Generate crisp macOS Apple Silicon app icons (djcu2.png + djcu2.icns) using PySide6.

No macOS ``iconutil`` tool is required: this script renders anti-aliased RGBA PNG
frames at 128, 256, 512, and 1024 px and packs them directly into a standard Apple
ICNS container (``ic07``, ``ic08``, ``ic09``, ``ic10`` chunks).
"""

from __future__ import annotations

import math
import os
from pathlib import Path
import struct

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QBuffer, QIODevice, QPointF, QRectF, Qt
from PySide6.QtGui import (
    QBrush,
    QColor,
    QConicalGradient,
    QGuiApplication,
    QImage,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QRadialGradient,
)

# Standard Apple ICNS PNG chunk types (big-endian container).
ICNS_SIZES: tuple[tuple[bytes, int], ...] = (
    (b"ic07", 128),
    (b"ic08", 256),
    (b"ic09", 512),
    (b"ic10", 1024),
)


def _squircle_path(rect: QRectF, radius: float) -> QPainterPath:
    """Create a smooth macOS continuous-curvature squircle path."""
    path = QPainterPath()
    x, y, w, h = rect.x(), rect.y(), rect.width(), rect.height()
    r = min(radius, w * 0.5, h * 0.5)
    # Continuous corner smoothing factor (~1.28 approximates Apple's superellipse)
    c = r * 0.45

    path.moveTo(x + r, y)
    path.lineTo(x + w - r, y)
    path.cubicTo(x + w - c, y, x + w, y + c, x + w, y + r)
    path.lineTo(x + w, y + h - r)
    path.cubicTo(x + w, y + h - c, x + w - c, y + h, x + w - r, y + h)
    path.lineTo(x + r, y + h)
    path.cubicTo(x + c, y + h, x, y + h - c, x, y + h - r)
    path.lineTo(x, y + r)
    path.cubicTo(x, y + c, x + c, y, x + r, y)
    path.closeSubpath()
    return path


def _draw_vector_dj_monogram(p: QPainter, cx: float, cy: float, scale: float) -> None:
    """Draw a crisp geometric 'DJ' monogram independent of installed system fonts."""
    stroke = max(1.6, scale * 0.16)
    pen = QPen(QColor("#F8FAFC"), stroke, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
    p.setPen(pen)
    p.setBrush(Qt.BrushStyle.NoBrush)

    h = scale * 0.72
    top = cy - h * 0.5
    bot = cy + h * 0.5

    # Letter 'D' on left
    d_left = cx - scale * 0.56
    d_w = scale * 0.46
    d_path = QPainterPath()
    d_path.moveTo(d_left, top)
    d_path.lineTo(d_left + d_w * 0.42, top)
    d_path.cubicTo(
        d_left + d_w * 1.15,
        top,
        d_left + d_w * 1.15,
        bot,
        d_left + d_w * 0.42,
        bot,
    )
    d_path.lineTo(d_left, bot)
    d_path.closeSubpath()
    p.drawPath(d_path)

    # Letter 'J' on right
    j_right = cx + scale * 0.52
    j_left = cx + scale * 0.10
    j_path = QPainterPath()
    j_path.moveTo(j_right, top)
    j_path.lineTo(j_right, bot - h * 0.28)
    j_path.cubicTo(
        j_right,
        bot + h * 0.08,
        j_left,
        bot + h * 0.08,
        j_left,
        bot - h * 0.24,
    )
    p.drawPath(j_path)


def _render_icon_png(size: int) -> bytes:
    """Render a single RGBA PNG icon frame at ``size`` x ``size``."""
    img = QImage(size, size, QImage.Format.Format_ARGB32)
    img.fill(Qt.GlobalColor.transparent)

    p = QPainter(img)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

    s = float(size)
    # macOS HIG icon canvas margin (~8.5% outer inset for crisp Dock balance)
    margin = s * 0.085
    tile_rect = QRectF(margin, margin, s - 2.0 * margin, s - 2.0 * margin)
    corner_r = tile_rect.width() * 0.225
    squircle = _squircle_path(tile_rect, corner_r)

    # Subtle ambient shadow behind the squircle
    shadow_rect = tile_rect.translated(0.0, s * 0.016)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QBrush(QColor(0, 0, 0, 95)))
    p.drawPath(_squircle_path(shadow_rect, corner_r))

    # Dark-studio squircle tile body
    bg_grad = QRadialGradient(QPointF(s * 0.34, s * 0.24), s * 0.90)
    bg_grad.setColorAt(0.0, QColor("#1F2A44"))
    bg_grad.setColorAt(0.55, QColor("#101626"))
    bg_grad.setColorAt(1.0, QColor("#070A12"))
    p.setBrush(QBrush(bg_grad))
    p.setPen(Qt.PenStyle.NoPen)
    p.drawPath(squircle)

    # Subtle cyan/violet studio rim highlight
    rim_grad = QLinearGradient(tile_rect.topLeft(), tile_rect.bottomRight())
    rim_grad.setColorAt(0.0, QColor(56, 189, 248, 175))
    rim_grad.setColorAt(0.5, QColor(139, 92, 246, 130))
    rim_grad.setColorAt(1.0, QColor(16, 185, 129, 135))
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.setPen(QPen(QBrush(rim_grad), max(1.5, s * 0.014)))
    p.drawPath(squircle)

    # Clip inner graphics to the squircle
    p.save()
    p.setClipPath(squircle)

    # Center of the turntable platter (shifted slightly upward to leave room for 4 cue pads)
    cx = s * 0.50
    cy = s * 0.455

    # Platter recessed dark base disc
    platter_r = s * 0.305
    platter_grad = QRadialGradient(QPointF(cx - platter_r * 0.25, cy - platter_r * 0.25), platter_r * 1.4)
    platter_grad.setColorAt(0.0, QColor("#1E293B"))
    platter_grad.setColorAt(0.7, QColor("#0D1321"))
    platter_grad.setColorAt(1.0, QColor("#050811"))
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QBrush(platter_grad))
    p.drawEllipse(QPointF(cx, cy), platter_r, platter_r)

    # Subtle vinyl micro-grooves
    for frac in (0.255, 0.215, 0.175):
        p.setPen(QPen(QColor(148, 163, 184, 38), max(1.0, s * 0.006)))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawEllipse(QPointF(cx, cy), s * frac, s * frac)

    # Outer platter ring (cyan -> violet -> indigo -> cyan sweep)
    ring_grad = QConicalGradient(QPointF(cx, cy), 40.0)
    ring_grad.setColorAt(0.0, QColor("#00D4FF"))
    ring_grad.setColorAt(0.35, QColor("#6366F1"))
    ring_grad.setColorAt(0.68, QColor("#A855F7"))
    ring_grad.setColorAt(0.88, QColor("#10B981"))
    ring_grad.setColorAt(1.0, QColor("#00D4FF"))
    ring_pen = QPen(QBrush(ring_grad), max(2.0, s * 0.044))
    ring_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    p.setPen(ring_pen)
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.drawEllipse(QPointF(cx, cy), s * 0.290, s * 0.290)

    # Dual waveform arcs (cyan upper-left arc + violet lower-right arc with radial bar pulses)
    wave_r = s * 0.212
    arc_rect = QRectF(cx - wave_r, cy - wave_r, 2.0 * wave_r, 2.0 * wave_r)

    cyan_arc_pen = QPen(QColor("#22D3EE"), max(1.5, s * 0.022), Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
    p.setPen(cyan_arc_pen)
    p.drawArc(arc_rect, 35 * 16, 115 * 16)

    violet_arc_pen = QPen(QColor("#A78BFA"), max(1.5, s * 0.022), Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
    p.setPen(violet_arc_pen)
    p.drawArc(arc_rect, 215 * 16, 115 * 16)

    # Radial waveform ticks along both arcs for crisp DJ spectrum aesthetic
    bar_amps = (0.35, 0.72, 1.0, 0.62, 0.90, 0.50, 0.80, 0.42)
    tick_pen_w = max(1.2, s * 0.010)
    for base_deg, color in ((48.0, "#38BDF8"), (228.0, "#C084FC")):
        p.setPen(QPen(QColor(color), tick_pen_w, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        for idx, amp in enumerate(bar_amps):
            angle_rad = math.radians(base_deg + idx * 12.5)
            inner = wave_r - s * (0.012 + 0.018 * amp)
            outer = wave_r + s * (0.012 + 0.022 * amp)
            x1 = cx + math.cos(angle_rad) * inner
            y1 = cy - math.sin(angle_rad) * inner
            x2 = cx + math.cos(angle_rad) * outer
            y2 = cy - math.sin(angle_rad) * outer
            p.drawLine(QPointF(x1, y1), QPointF(x2, y2))

    # Center platter hub with glowing cyan/violet ring + geometric "DJ" monogram
    hub_r = s * 0.125
    hub_grad = QRadialGradient(QPointF(cx - hub_r * 0.2, cy - hub_r * 0.25), hub_r * 1.3)
    hub_grad.setColorAt(0.0, QColor("#1E293B"))
    hub_grad.setColorAt(1.0, QColor("#090E1A"))
    p.setBrush(QBrush(hub_grad))
    p.setPen(QPen(QColor("#38BDF8"), max(1.4, s * 0.014)))
    p.drawEllipse(QPointF(cx, cy), hub_r, hub_r)
    _draw_vector_dj_monogram(p, cx, cy, s * 0.120)

    # Four RGB performance cue pads along the bottom of the studio tile
    pad_colors = ("#00D4FF", "#8B5CF6", "#10B981", "#F59E0B")
    pad_w = s * 0.128
    pad_h = s * 0.056
    pad_gap = s * 0.028
    total_w = len(pad_colors) * pad_w + (len(pad_colors) - 1) * pad_gap
    start_x = cx - total_w * 0.5
    pad_y = s * 0.802
    pad_r = pad_h * 0.32

    for idx, hex_col in enumerate(pad_colors):
        px = start_x + idx * (pad_w + pad_gap)
        pad_rect = QRectF(px, pad_y, pad_w, pad_h)
        col = QColor(hex_col)
        fill = QColor(col.red(), col.green(), col.blue(), 68)
        p.setBrush(QBrush(fill))
        p.setPen(QPen(col, max(1.2, s * 0.011)))
        p.drawRoundedRect(pad_rect, pad_r, pad_r)

    p.restore()
    p.end()

    buf = QBuffer()
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    if not img.save(buf, "PNG"):
        raise RuntimeError(f"Failed to encode {size}x{size} PNG icon frame")
    return bytes(buf.data())


def build_mac_icons(png_output: Path, icns_output: Path) -> None:
    """Render and write ``djcu2.png`` (1024x1024) and ``djcu2.icns`` (ic07..ic10)."""
    app = QGuiApplication.instance() or QGuiApplication([])
    _ = app

    chunks: list[bytes] = []
    png_1024: bytes | None = None

    for chunk_type, size in ICNS_SIZES:
        png_bytes = _render_icon_png(size)
        if not png_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
            raise RuntimeError(f"Invalid PNG header generated for {size}x{size}")
        if size == 1024:
            png_1024 = png_bytes
        chunk_len = 8 + len(png_bytes)
        chunks.append(chunk_type + struct.pack(">I", chunk_len) + png_bytes)

    if png_1024 is None:
        raise RuntimeError("1024x1024 PNG frame was not generated")

    body = b"".join(chunks)
    icns_bytes = b"icns" + struct.pack(">I", 8 + len(body)) + body

    png_output.parent.mkdir(parents=True, exist_ok=True)
    icns_output.parent.mkdir(parents=True, exist_ok=True)
    png_output.write_bytes(png_1024)
    icns_output.write_bytes(icns_bytes)


def main() -> int:
    root = Path(__file__).resolve().parent.parent
    out_png = root / "djcu2" / "assets" / "djcu2.png"
    out_icns = root / "djcu2" / "assets" / "djcu2.icns"
    build_mac_icons(out_png, out_icns)
    print(f"Generated PNG : {out_png} ({out_png.stat().st_size} bytes)")
    print(f"Generated ICNS: {out_icns} ({out_icns.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
