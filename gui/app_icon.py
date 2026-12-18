"""Shared vector-drawn LyrikFlow application icon."""
from __future__ import annotations

import os
import struct

from PyQt6.QtCore import QPointF, QRectF, QBuffer, QByteArray, QIODevice
from PyQt6.QtGui import (
    QBrush,
    QColor,
    QIcon,
    QImage,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QRadialGradient,
)
from PyQt6.QtCore import Qt

ICO_SIZES = (16, 24, 32, 48, 64, 128, 256)


def _color(hex_color: str, alpha: int = 255) -> QColor:
    c = QColor(hex_color)
    c.setAlpha(alpha)
    return c


def _polygon(points: tuple[tuple[float, float], ...]) -> QPainterPath:
    path = QPainterPath()
    path.moveTo(*points[0])
    for point in points[1:]:
        path.lineTo(*point)
    path.closeSubpath()
    return path


def _linear(start: tuple[float, float], end: tuple[float, float], stops) -> QLinearGradient:
    gradient = QLinearGradient(QPointF(*start), QPointF(*end))
    for position, color in stops:
        gradient.setColorAt(position, color)
    return gradient


def render_icon_pixmap(size: int, dpr: float = 1.0) -> QPixmap:
    pixel_size = max(1, int(round(size * dpr)))
    px = QPixmap(pixel_size, pixel_size)
    px.fill(QColor(0, 0, 0, 0))
    px.setDevicePixelRatio(dpr)

    painter = QPainter(px)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
    painter.scale(size / 256.0, size / 256.0)

    clip = QPainterPath()
    clip.addRoundedRect(QRectF(12, 12, 232, 232), 54, 54)
    painter.setClipPath(clip)
    bg = _linear((0, 0), (256, 256), [
        (0.0, _color("#091024")), (0.55, _color("#0F1736")), (1.0, _color("#171235")),
    ])
    painter.fillRect(QRectF(0, 0, 256, 256), bg)

    auroras = [
        ("#10B981", (76, 196), 112), ("#22D3EE", (145, 128), 118),
        ("#8B5CF6", (188, 68), 108), ("#EC4899", (204, 192), 88),
    ]
    for color, center, radius in auroras:
        glow = QRadialGradient(QPointF(*center), radius)
        glow.setColorAt(0.0, _color(color, 140))
        glow.setColorAt(0.45, _color(color, 62))
        glow.setColorAt(1.0, _color(color, 0))
        painter.fillRect(QRectF(12, 12, 232, 232), glow)

    facets = [
        (((12,12),(128,12),(86,96),(12,118)), [(0,"#FFFFFF",.28),(1,"#FFFFFF",.02)]),
        (((128,12),(244,12),(244,82),(162,102),(86,96)), [(0,"#A78BFA",.34),(1,"#6366F1",.06)]),
        (((12,118),(86,96),(118,162),(48,202),(12,188)), [(0,"#67E8F9",.34),(1,"#0EA5E9",.06)]),
        (((86,96),(162,102),(184,158),(118,162)), [(0,"#FFFFFF",.28),(1,"#FFFFFF",.02)]),
        (((162,102),(244,82),(244,166),(184,158)), [(0,"#F472B6",.30),(1,"#A855F7",.05)]),
        (((12,188),(48,202),(114,244),(12,244)), [(0,"#34D399",.36),(1,"#2DD4BF",.05)]),
        (((48,202),(118,162),(166,244),(114,244)), [(0,"#34D399",.36),(1,"#2DD4BF",.05)]),
        (((118,162),(184,158),(244,224),(244,244),(166,244)), [(0,"#050816",.45),(1,"#0F172A",.10)]),
        (((184,158),(244,166),(244,224)), [(0,"#A78BFA",.34),(1,"#6366F1",.06)]),
    ]
    for points, stops in facets:
        gradient = _linear((min(p[0] for p in points), min(p[1] for p in points)),
                           (max(p[0] for p in points), max(p[1] for p in points)),
                           [(at, _color(hex_color, round(alpha * 255))) for at, hex_color, alpha in stops])
        painter.fillPath(_polygon(points), gradient)

    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.setPen(QPen(QColor(255,255,255,87), 1.5))
    edges = [((12,12),(128,12)),((128,12),(86,96)),((86,96),(12,118)),((128,12),(244,12)),((244,12),(244,82)),((244,82),(162,102)),((162,102),(86,96)),((12,118),(86,96)),((86,96),(118,162)),((118,162),(48,202)),((48,202),(12,188)),((162,102),(184,158)),((184,158),(118,162)),((244,82),(244,166)),((244,166),(184,158)),((12,188),(48,202)),((48,202),(114,244)),((114,244),(12,244)),((48,202),(118,162)),((118,162),(166,244)),((166,244),(244,244)),((118,162),(184,158)),((184,158),(244,224)),((244,224),(244,244)),((184,158),(244,166)),((244,166),(244,224))]
    for a, b in edges:
        painter.drawLine(QPointF(*a), QPointF(*b))
    for (x, y, radius, color) in [(86,96,2.6,"#FFFFFF"),(162,102,2.2,"#A5F3FC"),(118,162,2.2,"#6EE7B7")]:
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(_color(color, 217))
        painter.drawEllipse(QPointF(x, y), radius, radius)

    # Lyrics bars: soft offset shadows first, then the translucent glass bodies.
    bars = [
        (QRectF(64,68,96,24), 12, [(0,"#E0F2FE",.72),(1,"#A5B4FC",.48)], .45, 1.5),
        (QRectF(46,114,164,30), 15, [(0,"#FFFFFF",.98),(.52,"#D7FFF6",.96),(1,"#7DF9E2",.92)], .95, 2.0),
        (QRectF(76,164,114,24), 12, [(0,"#E0F2FE",.72),(1,"#A5B4FC",.48)], .42, 1.5),
    ]
    for rect, radius, stops, border_alpha, width in bars:
        shadow = rect.translated(0, 4)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(_color("#030817", 110))
        painter.drawRoundedRect(shadow, radius, radius)
    glow = QRadialGradient(QPointF(128, 129), 102)
    glow.setColorAt(0, _color("#2DD4BF", 95)); glow.setColorAt(1, _color("#2DD4BF", 0))
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(glow)
    painter.drawEllipse(QPointF(128, 129), 102, 102)
    for rect, radius, stops, border_alpha, width in bars:
        grad = _linear((rect.left(), rect.top()), (rect.right(), rect.bottom()),
                       [(pos, _color(col, round(alpha * 255))) for pos, col, alpha in stops])
        painter.setBrush(grad)
        painter.setPen(QPen(QColor(255,255,255,round(border_alpha*255)), width))
        painter.drawRoundedRect(rect, radius, radius)

    painter.setClipping(False)
    frame = _linear((13.5,13.5),(242.5,242.5),[
        (0,_color("#A5F3FC",217)),(.35,_color("#6EE7B7",128)),(.68,_color("#C4B5FD",128)),(1,_color("#F472B6",191))])
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.setPen(QPen(frame, 3.0))
    painter.drawRoundedRect(QRectF(13.5,13.5,229,229),52.5,52.5)
    painter.end()
    return px


def create_app_icon() -> QIcon:
    from PyQt6.QtGui import QGuiApplication
    if QGuiApplication.instance() is None:
        raise RuntimeError("A QGuiApplication must exist before creating the application icon")
    icon = QIcon()
    for size in ICO_SIZES:
        icon.addPixmap(render_icon_pixmap(size))
    return icon


def _pixmap_to_ico_dib(pixmap: QPixmap) -> bytes:
    """Encode a QPixmap as a 32-bit bottom-up BGRA BMP DIB with 1-bit AND mask for ICO."""
    image = pixmap.toImage().convertToFormat(QImage.Format.Format_ARGB32)
    w, h = image.width(), image.height()
    bpl = image.bytesPerLine()
    ptr = image.constBits()
    ptr.setsize(image.sizeInBytes())
    raw = bytes(ptr)

    xor_rows = bytearray()
    and_stride = ((w + 31) // 32) * 4
    and_rows = bytearray()
    row_bytes = w * 4

    for y in range(h - 1, -1, -1):
        row = raw[y * bpl : y * bpl + row_bytes]
        xor_rows.extend(row)
        and_row = bytearray(and_stride)
        for x in range(w):
            if row[x * 4 + 3] == 0:
                and_row[x >> 3] |= 0x80 >> (x & 7)
        and_rows.extend(and_row)

    header = struct.pack(
        "<IiiHHIIiiII",
        40,
        w,
        h * 2,
        1,
        32,
        0,
        len(xor_rows) + len(and_rows),
        0,
        0,
        0,
        0,
    )
    return header + bytes(xor_rows) + bytes(and_rows)


def save_multi_size_ico(icon_path: str, sizes: tuple[int, ...] = ICO_SIZES) -> str:
    from PyQt6.QtGui import QGuiApplication
    if QGuiApplication.instance() is None:
        raise RuntimeError("A QGuiApplication must exist before rendering the application icon")
    parent = os.path.dirname(os.path.abspath(icon_path))
    os.makedirs(parent, exist_ok=True)
    frames = []
    for size in sizes:
        px = render_icon_pixmap(size)
        if size < 256:
            frames.append((size, _pixmap_to_ico_dib(px)))
        else:
            buffer = QBuffer()
            data = QByteArray()
            buffer.setBuffer(data)
            buffer.open(QIODevice.OpenModeFlag.WriteOnly)
            px.save(buffer, "PNG")
            buffer.close()
            frames.append((size, bytes(data)))
    directory_size = 6 + 16 * len(frames)
    offset = directory_size
    entries = []
    payload = bytearray()
    for size, frame_bytes in frames:
        wh = 0 if size >= 256 else size
        entries.append(struct.pack("<BBBBHHII", wh, wh, 0, 0, 1, 32, len(frame_bytes), offset))
        payload.extend(frame_bytes)
        offset += len(frame_bytes)
    with open(icon_path, "wb") as stream:
        stream.write(struct.pack("<HHH", 0, 1, len(frames)))
        stream.write(b"".join(entries))
        stream.write(payload)
    return icon_path
