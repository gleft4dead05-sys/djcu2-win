"""Generate crisp Windows .ico and Linux/desktop .png icons for DJCU2-Win using PySide6."""

from __future__ import annotations

import os
from pathlib import Path
import struct
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QBuffer, QIODevice, QPointF, Qt
from PySide6.QtGui import (
    QBrush,
    QColor,
    QConicalGradient,
    QGuiApplication,
    QImage,
    QPainter,
    QPen,
    QRadialGradient,
)

SIZES: tuple[int, ...] = (16, 32, 48, 64, 128, 256)


def _render_icon_png(size: int) -> bytes:
    img = QImage(size, size, QImage.Format.Format_ARGB32)
    img.fill(Qt.GlobalColor.transparent)

    p = QPainter(img)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

    s = float(size)
    margin = s * 0.06
    rect_size = s - 2.0 * margin
    radius = s * 0.22

    # Dark rounded studio tile background
    bg_grad = QRadialGradient(QPointF(s * 0.35, s * 0.30), s * 0.85)
    bg_grad.setColorAt(0.0, QColor("#1E293B"))
    bg_grad.setColorAt(0.65, QColor("#111622"))
    bg_grad.setColorAt(1.0, QColor("#090C12"))
    p.setBrush(QBrush(bg_grad))
    p.setPen(QPen(QColor("#2E3A52"), max(1.0, s * 0.025)))
    p.drawRoundedRect(margin, margin, rect_size, rect_size, radius, radius)

    cx = s * 0.50
    cy = s * 0.50

    # Outer platter ring (Pioneer cyan / Engine emerald sweep)
    outer_r = s * 0.33
    ring_grad = QConicalGradient(QPointF(cx, cy), 45.0)
    ring_grad.setColorAt(0.0, QColor("#00C2FF"))
    ring_grad.setColorAt(0.45, QColor("#6366F1"))
    ring_grad.setColorAt(0.75, QColor("#10B981"))
    ring_grad.setColorAt(1.0, QColor("#00C2FF"))
    ring_pen = QPen(QBrush(ring_grad), max(1.5, s * 0.068))
    ring_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    p.setPen(ring_pen)
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.drawEllipse(QPointF(cx, cy), outer_r, outer_r)

    # Inner vinyl groove
    p.setPen(QPen(QColor("#334155"), max(1.0, s * 0.02)))
    p.drawEllipse(QPointF(cx, cy), s * 0.225, s * 0.225)

    # Dual conversion arc highlight
    p.setPen(QPen(QColor("#F59E0B"), max(1.2, s * 0.032), Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
    arc_r = s * 0.17
    p.drawArc(int(round(cx - arc_r)), int(round(cy - arc_r)), int(round(2 * arc_r)), int(round(2 * arc_r)), 30 * 16, 110 * 16)
    p.drawArc(int(round(cx - arc_r)), int(round(cy - arc_r)), int(round(2 * arc_r)), int(round(2 * arc_r)), 210 * 16, 110 * 16)

    # Center spindle hub
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QBrush(QColor("#00C2FF")))
    p.drawEllipse(QPointF(cx, cy), s * 0.085, s * 0.085)
    p.setBrush(QBrush(QColor("#0F1117")))
    p.drawEllipse(QPointF(cx, cy), s * 0.034, s * 0.034)

    p.end()

    buf = QBuffer()
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    if not img.save(buf, "PNG"):
        raise RuntimeError(f"Failed to encode {size}x{size} PNG icon frame")
    return bytes(buf.data())


def build_ico(output_path: Path) -> None:
    app = QGuiApplication.instance() or QGuiApplication([])
    _ = app
    frames = [(sz, _render_icon_png(sz)) for sz in SIZES]

    header = struct.pack("<HHH", 0, 1, len(frames))
    dir_entries: list[bytes] = []
    offset = 6 + 16 * len(frames)
    for sz, png_bytes in frames:
        dim = 0 if sz >= 256 else sz
        dir_entries.append(
            struct.pack(
                "<BBBBHHII",
                dim,
                dim,
                0,
                0,
                1,
                32,
                len(png_bytes),
                offset,
            )
        )
        offset += len(png_bytes)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_bytes(header + b"".join(dir_entries) + b"".join(data for _, data in frames))


def build_png(output_path: Path, size: int = 256) -> None:
    app = QGuiApplication.instance() or QGuiApplication([])
    _ = app
    png_bytes = _render_icon_png(size)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_bytes(png_bytes)


def main() -> int:
    root = Path(__file__).resolve().parent.parent
    out_ico = root / "djcu2" / "assets" / "djcu2.ico"
    out_png = root / "djcu2" / "assets" / "djcu2.png"
    build_ico(out_ico)
    build_png(out_png, size=256)
    print(f"Generated icon: {out_ico} ({out_ico.stat().st_size} bytes)")
    print(f"Generated PNG icon: {out_png} ({out_png.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
