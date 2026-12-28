"""DPI-sharp QPainter vector icon renderer and glyph widgets for VideoPlayerWidget."""

from typing import Optional

from PySide6.QtCore import QPointF, QRectF, QSize, Qt
from PySide6.QtGui import (
    QColor,
    QFont,
    QIcon,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QPolygonF,
)
from PySide6.QtWidgets import QPushButton, QWidget

from core_app.presentation.native_ui.widgets.video_player_theme import (
    get_video_player_palette,
    normalize_player_theme,
)


def _render_player_icon(kind: str, size: int = 18, color: str = "#E6ECF5") -> QIcon:
    """Render crisp QPainter-drawn player glyphs at 2x DPI without double-scaling."""
    dpr = 2.0
    px = max(2, int(round(size * dpr)))
    pixmap = QPixmap(px, px)
    pixmap.fill(Qt.GlobalColor.transparent)
    pixmap.setDevicePixelRatio(dpr)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
    s = float(size)
    qcolor = QColor(color)

    def _reset_pen():
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(qcolor)

    def _stroke(x1: float, y1: float, x2: float, y2: float, width: float = 1.7) -> None:
        pen = QPen(
            qcolor,
            width,
            Qt.PenStyle.SolidLine,
            Qt.PenCapStyle.RoundCap,
            Qt.PenJoinStyle.RoundJoin,
        )
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawLine(QPointF(x1 * s, y1 * s), QPointF(x2 * s, y2 * s))
        _reset_pen()

    _reset_pen()
    if kind == "play":
        path = QPainterPath()
        path.moveTo(0.30 * s, 0.18 * s)
        path.lineTo(0.81 * s, 0.50 * s)
        path.lineTo(0.30 * s, 0.82 * s)
        path.closeSubpath()
        pen = QPen(qcolor, 1.2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(qcolor)
        painter.drawPath(path)
        _reset_pen()
    elif kind == "pause":
        painter.drawRoundedRect(QRectF(0.25 * s, 0.19 * s, 0.18 * s, 0.62 * s), 0.06 * s, 0.06 * s)
        painter.drawRoundedRect(QRectF(0.57 * s, 0.19 * s, 0.18 * s, 0.62 * s), 0.06 * s, 0.06 * s)
    elif kind == "audio":
        bars = (
            (0.22, 0.34, 0.14, 0.32),
            (0.43, 0.18, 0.14, 0.64),
            (0.64, 0.28, 0.14, 0.44),
        )
        for bx, by, bw, bh in bars:
            painter.drawRoundedRect(QRectF(bx * s, by * s, bw * s, bh * s), 0.07 * s, 0.07 * s)
    elif kind in ("volume", "muted"):
        speaker = QPolygonF([
            QPointF(0.12 * s, 0.37 * s),
            QPointF(0.29 * s, 0.37 * s),
            QPointF(0.49 * s, 0.20 * s),
            QPointF(0.49 * s, 0.80 * s),
            QPointF(0.29 * s, 0.63 * s),
            QPointF(0.12 * s, 0.63 * s),
        ])
        pen = QPen(qcolor, 1.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(qcolor)
        painter.drawPolygon(speaker)
        if kind == "muted":
            _stroke(0.60, 0.35, 0.86, 0.65, 1.75)
            _stroke(0.86, 0.35, 0.60, 0.65, 1.75)
        else:
            wave_pen = QPen(qcolor, 1.65, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
            painter.setPen(wave_pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawArc(QRectF(0.43 * s, 0.31 * s, 0.30 * s, 0.38 * s), -52 * 16, 104 * 16)
            painter.drawArc(QRectF(0.42 * s, 0.19 * s, 0.48 * s, 0.62 * s), -50 * 16, 100 * 16)
            _reset_pen()
    elif kind in ("fullscreen", "fullscreen_exit"):
        if kind == "fullscreen":
            corners = (
                ((0.18, 0.36), (0.18, 0.18), (0.36, 0.18)),
                ((0.64, 0.18), (0.82, 0.18), (0.82, 0.36)),
                ((0.82, 0.64), (0.82, 0.82), (0.64, 0.82)),
                ((0.36, 0.82), (0.18, 0.82), (0.18, 0.64)),
            )
        else:
            corners = (
                ((0.18, 0.36), (0.36, 0.36), (0.36, 0.18)),
                ((0.64, 0.18), (0.64, 0.36), (0.82, 0.36)),
                ((0.82, 0.64), (0.64, 0.64), (0.64, 0.82)),
                ((0.36, 0.82), (0.36, 0.64), (0.18, 0.64)),
            )
        pen = QPen(
            qcolor,
            1.75,
            Qt.PenStyle.SolidLine,
            Qt.PenCapStyle.RoundCap,
            Qt.PenJoinStyle.RoundJoin,
        )
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        for (x1, y1), (x2, y2), (x3, y3) in corners:
            path = QPainterPath()
            path.moveTo(x1 * s, y1 * s)
            path.lineTo(x2 * s, y2 * s)
            path.lineTo(x3 * s, y3 * s)
            painter.drawPath(path)
        _reset_pen()
    elif kind == "close":
        _stroke(0.26, 0.26, 0.74, 0.74, 1.85)
        _stroke(0.74, 0.26, 0.26, 0.74, 1.85)
    elif kind == "cc":
        pen = QPen(qcolor, 1.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(QRectF(0.10 * s, 0.22 * s, 0.80 * s, 0.56 * s), 0.13 * s, 0.13 * s)
        font = QFont("Segoe UI", max(6, int(round(s * 0.33))))
        font.setBold(True)
        painter.setFont(font)
        painter.setPen(qcolor)
        painter.drawText(QRectF(0.0, 0.0, s, s), int(Qt.AlignmentFlag.AlignCenter), "CC")
        _reset_pen()
    elif kind == "chevron_down":
        pen = QPen(qcolor, 1.85, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        path = QPainterPath()
        path.moveTo(0.22 * s, 0.36 * s)
        path.lineTo(0.50 * s, 0.64 * s)
        path.lineTo(0.78 * s, 0.36 * s)
        painter.drawPath(path)
        _reset_pen()
    elif kind == "chevron_up":
        pen = QPen(qcolor, 1.85, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        path = QPainterPath()
        path.moveTo(0.22 * s, 0.64 * s)
        path.lineTo(0.50 * s, 0.36 * s)
        path.lineTo(0.78 * s, 0.64 * s)
        painter.drawPath(path)
        _reset_pen()
    else:
        path = QPainterPath()
        path.addEllipse(QRectF(0.22 * s, 0.22 * s, 0.56 * s, 0.56 * s))
        painter.drawPath(path)
    painter.end()
    return QIcon(pixmap)


class _VectorIconButton(QPushButton):
    """Icon-only button backed by a crisp QPainter vector glyph."""

    def __init__(self, icon_kind: str, size: int = 18, color: str = "#C6CDD8", parent=None):
        super().__init__(parent)
        self._icon_kind = str(icon_kind)
        self._icon_size = int(size)
        self._icon_color = str(color)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFlat(True)
        self._refresh_icon()

    def _refresh_icon(self) -> None:
        self.setIcon(_render_player_icon(self._icon_kind, self._icon_size, self._icon_color))
        self.setIconSize(QSize(self._icon_size, self._icon_size))
        self.setProperty("icon_kind", self._icon_kind)
        self.update()

    def icon_kind(self) -> str:
        """Return the current vector glyph identifier."""
        return self._icon_kind

    def set_icon_kind(self, kind: str, color: Optional[str] = None) -> None:
        """Swap the rendered glyph kind and optional tint color."""
        new_kind = str(kind)
        new_color = self._icon_color if color is None else str(color)
        if new_kind == self._icon_kind and new_color == self._icon_color:
            return
        self._icon_kind = new_kind
        self._icon_color = new_color
        self._refresh_icon()


class _PlayPauseGlyph(QWidget):
    """QPainter-drawn play/pause glyph for the glassmorphic state overlay."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._kind = "play"
        self._glyph_size = 48
        self._theme = "dark"
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setFixedSize(82, 82)

    def apply_theme(self, theme: str) -> None:
        """Update glyph tint theme and repaint."""
        self._theme = normalize_player_theme(theme)
        self.update()

    def set_kind(self, kind: str) -> None:
        """Switch between 'play' and 'pause' glyph geometry."""
        if kind != self._kind:
            self._kind = kind
            self.update()

    def set_glyph_size(self, size) -> None:
        """Scale the drawn glyph while keeping the widget geometry fixed."""
        new_size = max(12, int(size))
        if new_size != self._glyph_size:
            self._glyph_size = new_size
            self.update()

    def paintEvent(self, event):
        pal = get_video_player_palette(getattr(self, "_theme", "dark"))
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(pal["overlay_glyph"])
        cx = self.width() / 2.0
        cy = self.height() / 2.0
        half = float(self._glyph_size) / 2.0
        if self._kind == "pause":
            bar_w = half * 0.42
            gap = half * 0.26
            bar_h = half * 1.46
            radius = bar_w * 0.28
            painter.drawRoundedRect(
                QRectF(cx - gap / 2.0 - bar_w, cy - bar_h / 2.0, bar_w, bar_h), radius, radius
            )
            painter.drawRoundedRect(
                QRectF(cx + gap / 2.0, cy - bar_h / 2.0, bar_w, bar_h), radius, radius
            )
        else:
            path = QPainterPath()
            path.moveTo(cx - half * 0.56, cy - half * 0.92)
            path.lineTo(cx + half * 0.92, cy)
            path.lineTo(cx - half * 0.56, cy + half * 0.92)
            path.closeSubpath()
            painter.drawPath(path)
        painter.end()
