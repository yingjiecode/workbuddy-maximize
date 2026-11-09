# -*- coding: utf-8 -*-
"""生成程序图标 icon.ico（多尺寸，PNG 压缩）。作者：魏丽丝

用法：python make_icon.py
"""

import struct
from pathlib import Path

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, Qt
from PySide6.QtGui import (
    QBrush,
    QColor,
    QGuiApplication,
    QImage,
    QLinearGradient,
    QPainter,
    QPen,
)

ACCENT = "#6C5CE7"
ACCENT2 = "#4A9EFF"
SIZES = [16, 24, 32, 48, 64, 128, 256]


def render(size: int) -> QImage:
    img = QImage(size, size, QImage.Format_ARGB32)
    img.fill(Qt.transparent)
    p = QPainter(img)
    p.setRenderHint(QPainter.Antialiasing)
    p.setRenderHint(QPainter.SmoothPixmapTransform)

    g = QLinearGradient(0, 0, size, size)
    g.setColorAt(0, QColor(ACCENT))
    g.setColorAt(1, QColor(ACCENT2))
    p.setBrush(QBrush(g))
    p.setPen(Qt.NoPen)
    r = size * 0.27
    p.drawRoundedRect(0, 0, size, size, r, r)

    pen = QPen(QColor("#FFFFFF"))
    pen.setWidthF(max(size * 0.085, 1.6))
    pen.setCapStyle(Qt.RoundCap)
    pen.setJoinStyle(Qt.RoundJoin)
    p.setPen(pen)
    cx = size / 2
    p.drawLine(round(cx), round(size * 0.72), round(cx), round(size * 0.29))
    p.drawLine(round(cx), round(size * 0.29), round(size * 0.33), round(size * 0.50))
    p.drawLine(round(cx), round(size * 0.29), round(size * 0.67), round(size * 0.50))
    p.end()
    return img


def png_bytes(img: QImage) -> bytes:
    ba = QByteArray()
    buf = QBuffer(ba)
    buf.open(QIODevice.WriteOnly)
    img.save(buf, "PNG")
    buf.close()
    return bytes(ba)


def build_ico(path: Path) -> None:
    payloads = [(s, png_bytes(render(s))) for s in SIZES]
    count = len(payloads)
    header = struct.pack("<HHH", 0, 1, count)
    offset = 6 + 16 * count
    entries = b""
    for size, data in payloads:
        w = 0 if size >= 256 else size
        entries += struct.pack(
            "<BBBBHHII", w, w, 0, 0, 1, 32, len(data), offset
        )
        offset += len(data)
    path.write_bytes(header + entries + b"".join(d for _, d in payloads))
    print(f"已生成 {path} · {count} 个尺寸 · {path.stat().st_size / 1024:.1f} KB")


def main() -> None:
    app = QGuiApplication([])  # noqa: F841
    here = Path(__file__).resolve().parent
    build_ico(here / "icon.ico")
    render(256).save(str(here / "icon.png"), "PNG")
    print("已生成 icon.png")


if __name__ == "__main__":
    main()
