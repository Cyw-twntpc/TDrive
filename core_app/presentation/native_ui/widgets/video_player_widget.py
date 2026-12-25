import sys
import logging
import threading

from PySide6.QtWidgets import (QWidget, QVBoxLayout, QHBoxLayout, QGridLayout,
                               QPushButton, QSlider, QFrame, QLabel, QToolTip, QApplication,
                               QStyle, QStyleOptionSlider, QSizePolicy, QMenu)
from PySide6.QtCore import (Qt, QTimer, Signal, QEvent, QRectF, QPointF, QPoint, QSize,
                            QPropertyAnimation, QVariantAnimation, QParallelAnimationGroup,
                            QPauseAnimation, QSequentialAnimationGroup, QEasingCurve)
from PySide6.QtGui import (QAction, QCursor, QPainter, QColor, QPen, QPalette, QIcon, QPixmap,
                           QPainterPath, QPolygonF, QFont, QLinearGradient, QConicalGradient)

from core_app.application.preview import vlc_runtime
from core_app.core.settings_manager import get_localized_text

logger = logging.getLogger(__name__)

PLAYBACK_SPEED_PRESETS = (0.5, 0.75, 1.0, 1.25, 1.5, 2.0)


def _load_vlc_module():
    """Delegate lazy VLC binary extraction and import to the shared runtime loader."""
    return vlc_runtime.load_vlc_module()


def _render_player_icon(kind: str, size: int = 18, color: str = "#E6ECF5") -> QIcon:
    """Render crisp QPainter-drawn player glyphs at 2x DPI without double-scaling."""
    dpr = 2.0
    px = max(2, int(round(size * dpr)))
    pixmap = QPixmap(px, px)
    pixmap.fill(Qt.GlobalColor.transparent)
    # Qt automatically applies devicePixelRatio scaling when painting in logical [0..size] coords.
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
        # Optically centered rounded-feel play triangle.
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
        # Distinct 3-bar audio waveform glyph (avoids duplicating the volume speaker icon).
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

    def set_icon_kind(self, kind: str, color: str = None) -> None:
        """Swap the rendered glyph kind and optional tint color."""
        new_kind = str(kind)
        new_color = self._icon_color if color is None else str(color)
        if new_kind == self._icon_kind and new_color == self._icon_color:
            return
        self._icon_kind = new_kind
        self._icon_color = new_color
        self._refresh_icon()

    def icon_kind(self) -> str:
        """Return the active glyph identifier."""
        return self._icon_kind


class _CinemaSlider(QSlider):
    """Anti-aliased QPainter cinema slider with glowing gradient fill and circular thumb."""

    def __init__(
        self,
        orientation=Qt.Orientation.Horizontal,
        *,
        track_height: float = 4.0,
        track_height_hover: float = 6.0,
        thumb_radius: float = 5.5,
        thumb_radius_hover: float = 7.5,
        horizontal_margin: float = 9.0,
        parent=None,
    ):
        super().__init__(orientation, parent)
        self._track_height = float(track_height)
        self._track_height_hover = float(track_height_hover)
        self._thumb_radius = float(thumb_radius)
        self._thumb_radius_hover = float(thumb_radius_hover)
        self._h_margin = float(horizontal_margin)
        self._hovered = False
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setStyleSheet("QSlider { background: transparent; border: none; }")
        self.setFixedHeight(22)

    def set_hovered(self, hovered: bool) -> None:
        """Update hover/expanded visual state."""
        flag = bool(hovered)
        if flag != self._hovered:
            self._hovered = flag
            self.update()

    def enterEvent(self, event):
        self.set_hovered(True)
        super().enterEvent(event)

    def leaveEvent(self, event):
        self.set_hovered(False)
        super().leaveEvent(event)

    def value_from_x(self, x: float) -> int:
        """Map a local horizontal pixel coordinate onto the slider's [minimum, maximum] range."""
        span = self.maximum() - self.minimum()
        if span <= 0:
            return self.minimum()
        track_w = max(1.0, float(self.width()) - 2.0 * self._h_margin)
        ratio = max(0.0, min(1.0, (float(x) - self._h_margin) / track_w))
        return int(round(self.minimum() + ratio * span))

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        w = float(self.width())
        h = float(self.height())
        cy = h / 2.0
        left = self._h_margin
        right = max(left + 1.0, w - self._h_margin)
        track_w = right - left

        expanded = self._hovered or self.isSliderDown() or bool(self.property("expanded"))
        th = self._track_height_hover if expanded else self._track_height
        tr = self._thumb_radius_hover if expanded else self._thumb_radius
        radius = th / 2.0

        span = max(1, self.maximum() - self.minimum())
        ratio = max(0.0, min(1.0, float(self.value() - self.minimum()) / float(span)))
        fill_x = left + track_w * ratio

        # Base translucent pill track
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(255, 255, 255, 46 if expanded else 36))
        painter.drawRoundedRect(QRectF(left, cy - radius, track_w, th), radius, radius)

        # Ambient cerulean glow + gradient progress fill
        fill_w = max(0.0, fill_x - left)
        if fill_w > 0.5:
            if expanded:
                glow_h = th + 5.0
                painter.setBrush(QColor(92, 150, 248, 52))
                painter.drawRoundedRect(
                    QRectF(left - 1.0, cy - glow_h / 2.0, fill_w + 2.0, glow_h),
                    glow_h / 2.0,
                    glow_h / 2.0,
                )
            grad = QLinearGradient(left, cy, right, cy)
            grad.setColorAt(0.0, QColor("#4A85EE"))
            grad.setColorAt(1.0, QColor("#8BC2FF"))
            painter.setBrush(grad)
            painter.drawRoundedRect(QRectF(left, cy - radius, fill_w, th), radius, radius)

        # Soft circular drop shadow behind the thumb
        painter.setBrush(QColor(0, 0, 0, 96))
        painter.drawEllipse(QPointF(fill_x, cy + 1.0), tr + 1.4, tr + 1.4)

        # Subtle luminous halo when hovered/dragging
        if expanded:
            painter.setBrush(QColor(139, 194, 255, 72))
            painter.drawEllipse(QPointF(fill_x, cy), tr + 2.6, tr + 2.6)

        # Pure white circular thumb
        painter.setBrush(QColor("#F8FAFC"))
        painter.setPen(QPen(QColor(110, 168, 254, 190 if expanded else 110), 1.25))
        painter.drawEllipse(QPointF(fill_x, cy), tr, tr)
        painter.end()


class _CinemaTopBar(QWidget):
    """Full-width gradient scrim header hosted in an owned translucent Tool overlay window."""

    def __init__(self, target_widget: QWidget | None = None):
        parent_win = target_widget.window() if target_widget is not None else None
        super().__init__(parent_win)
        self.target_widget = target_widget
        self.setObjectName("CinemaTopBar")
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.Tool)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)

    def rebind_owner(self, owner_win: QWidget | None) -> None:
        """Reattach the overlay Tool window to the active top-level owner window."""
        if owner_win is None or self.parentWidget() is owner_win:
            return
        was_visible = self.isVisible()
        opacity = self.windowOpacity()
        self.setParent(owner_win, self.windowFlags())
        self.setWindowOpacity(opacity)
        if was_visible:
            self.show()

    def update_position(self) -> None:
        """Align the top gradient overlay with the target video surface's global bounds."""
        if self.target_widget is None:
            return
        win = self.target_widget.window()
        if (
            not self.target_widget.isVisible()
            or win is None
            or not win.isVisible()
            or win.isMinimized()
        ):
            if not self.isHidden():
                self.hide()
            return
        top_left = self.target_widget.mapToGlobal(QPoint(0, 0))
        w = max(1, self.target_widget.width())
        h = max(76, self.sizeHint().height())
        self.setGeometry(top_left.x(), top_left.y(), w, h)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        grad = QLinearGradient(0.0, 0.0, 0.0, float(self.height()))
        grad.setColorAt(0.0, QColor(8, 10, 16, 215))
        grad.setColorAt(0.55, QColor(8, 10, 16, 118))
        grad.setColorAt(1.0, QColor(8, 10, 16, 0))
        painter.fillRect(self.rect(), grad)
        painter.end()


class _CinemaBottomCapsule(QFrame):
    """Compact centered frosted-glass capsule (IINA / macOS HUD style) with layered depth."""

    _SHADOW_PAD = 8

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("CinemaBottomCapsule")
        self.setStyleSheet("#CinemaBottomCapsule { background: transparent; border: none; }")

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        pad = float(self._SHADOW_PAD)
        card = QRectF(pad, pad - 2.0, max(1.0, self.width() - 2.0 * pad), max(1.0, self.height() - 2.0 * pad))
        radius = 18.0

        # Layered soft ambient elevation shadow
        painter.setPen(Qt.PenStyle.NoPen)
        for spread, dy, alpha in ((6.0, 4.0, 26), (3.5, 2.5, 42), (1.5, 1.0, 62)):
            shadow_rect = card.adjusted(-spread, -spread + dy, spread, spread + dy)
            painter.setBrush(QColor(0, 0, 0, alpha))
            painter.drawRoundedRect(shadow_rect, radius + spread * 0.5, radius + spread * 0.5)

        # Frosted obsidian-slate glass fill with subtle vertical luminance shift
        bg_grad = QLinearGradient(card.left(), card.top(), card.left(), card.bottom())
        bg_grad.setColorAt(0.0, QColor(34, 40, 54, 228))
        bg_grad.setColorAt(0.5, QColor(22, 26, 36, 236))
        bg_grad.setColorAt(1.0, QColor(15, 18, 26, 242))
        painter.setBrush(bg_grad)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawRoundedRect(card, radius, radius)

        # Delicate top-lit specular border gradient (macOS vibrancy rim)
        rim_grad = QLinearGradient(card.left(), card.top(), card.left(), card.bottom())
        rim_grad.setColorAt(0.0, QColor(255, 255, 255, 44))
        rim_grad.setColorAt(0.45, QColor(255, 255, 255, 18))
        rim_grad.setColorAt(1.0, QColor(255, 255, 255, 10))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(rim_grad, 1.0))
        painter.drawRoundedRect(card.adjusted(0.5, 0.5, -0.5, -0.5), radius, radius)
        painter.end()


class _CinemaBottomOverlay(QWidget):
    """Owned translucent Tool overlay hosting the centered floating glass control capsule."""

    def __init__(self, target_widget: QWidget | None = None):
        parent_win = target_widget.window() if target_widget is not None else None
        super().__init__(parent_win)
        self.target_widget = target_widget
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.Tool)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)

    def rebind_owner(self, owner_win: QWidget | None) -> None:
        """Reattach the overlay Tool window to the active top-level owner window."""
        if owner_win is None or self.parentWidget() is owner_win:
            return
        was_visible = self.isVisible()
        opacity = self.windowOpacity()
        self.setParent(owner_win, self.windowFlags())
        self.setWindowOpacity(opacity)
        if was_visible:
            self.show()

    def update_position(self) -> None:
        """Align the bottom HUD overlay with the lower edge of the target video surface."""
        if self.target_widget is None:
            return
        win = self.target_widget.window()
        if (
            not self.target_widget.isVisible()
            or win is None
            or not win.isVisible()
            or win.isMinimized()
        ):
            if not self.isHidden():
                self.hide()
            return
        w = max(1, self.target_widget.width())
        h = max(124, self.sizeHint().height())
        top_left = self.target_widget.mapToGlobal(
            QPoint(0, max(0, self.target_widget.height() - h))
        )
        self.setGeometry(top_left.x(), top_left.y(), w, h)


class _TimePreviewOverlay(QLabel):
    """Owned translucent Tool overlay rendering the seek hover time pill."""

    def __init__(self, target_widget: QWidget | None = None):
        parent_win = target_widget.window() if target_widget is not None else None
        super().__init__(parent_win)
        self.target_widget = target_widget
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.Tool)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setStyleSheet(
            "QLabel { background: transparent; border: none; color: #C6CDD8; "
            "font-family: 'Segoe UI Variable', 'Microsoft JhengHei UI', 'Segoe UI', sans-serif; "
            "font-size: 12px; font-weight: 600; padding: 4px 9px; }"
        )

    def rebind_owner(self, owner_win: QWidget | None) -> None:
        """Reattach the overlay Tool window to the active top-level owner window."""
        if owner_win is None or self.parentWidget() is owner_win:
            return
        was_visible = self.isVisible()
        opacity = self.windowOpacity()
        self.setParent(owner_win, self.windowFlags())
        self.setWindowOpacity(opacity)
        if was_visible:
            self.show()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(0.5, 0.5, max(1.0, self.width() - 1.0), max(1.0, self.height() - 1.0))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(18, 22, 32, 238))
        painter.drawRoundedRect(rect, 6.0, 6.0)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(QColor(255, 255, 255, 34), 1.0))
        painter.drawRoundedRect(rect, 6.0, 6.0)
        painter.end()
        super().paintEvent(event)


class _PlayPauseGlyph(QWidget):
    """QPainter-drawn play/pause glyph for the glassmorphic state overlay."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._kind = "play"
        self._glyph_size = 48
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setFixedSize(82, 82)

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
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(230, 236, 245))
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

class LoadingSpinner(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.angle = 0
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.rotate)
        self.timer.setInterval(16)
        self.setFixedSize(52, 52)
        
    def rotate(self):
        self.angle = (self.angle + 6) % 360
        self.update()
        
    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        rect = QRectF(5.5, 5.5, 41.0, 41.0)
        pen_bg = QPen(QColor(255, 255, 255, 28), 3.4)
        painter.setPen(pen_bg)
        painter.drawEllipse(rect)

        grad = QConicalGradient(rect.center(), float(-self.angle))
        grad.setColorAt(0.0, QColor("#8BC2FF"))
        grad.setColorAt(0.32, QColor("#4A85EE"))
        grad.setColorAt(1.0, QColor(74, 133, 238, 0))
        pen_fg = QPen(grad, 3.4)
        pen_fg.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(pen_fg)
        painter.drawArc(rect, -self.angle * 16, 125 * 16)
        painter.end()

class LoadingOverlay(QWidget):
    def __init__(self, target_widget):
        parent_win = target_widget.window() if target_widget is not None else None
        super().__init__(parent_win)
        self.target_widget = target_widget
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.Tool)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setFixedSize(164, 128)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 18, 16, 16)
        layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.setSpacing(10)

        self.spinner = LoadingSpinner()
        self.spinner.setStyleSheet("background: transparent; border: none;")
        layout.addWidget(self.spinner, 0, Qt.AlignmentFlag.AlignHCenter)

        self.label = QLabel(get_localized_text("main.loading", "Loading..."))
        self.label.setStyleSheet(
            "color: #DCE4F0; font-family: 'Segoe UI Variable', 'Microsoft JhengHei UI', 'Segoe UI', sans-serif; "
            "font-weight: 600; font-size: 12.5px; letter-spacing: 0.3px; background: transparent; border: none;"
        )
        layout.addWidget(self.label, 0, Qt.AlignmentFlag.AlignHCenter)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(4.0, 4.0, self.width() - 8.0, self.height() - 8.0)
        bg_grad = QLinearGradient(rect.left(), rect.top(), rect.left(), rect.bottom())
        bg_grad.setColorAt(0.0, QColor(30, 36, 48, 232))
        bg_grad.setColorAt(1.0, QColor(16, 19, 27, 240))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(bg_grad)
        painter.drawRoundedRect(rect, 18.0, 18.0)

        rim = QLinearGradient(rect.left(), rect.top(), rect.left(), rect.bottom())
        rim.setColorAt(0.0, QColor(255, 255, 255, 42))
        rim.setColorAt(1.0, QColor(255, 255, 255, 14))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(rim, 1.0))
        painter.drawRoundedRect(rect.adjusted(0.5, 0.5, -0.5, -0.5), 18.0, 18.0)
        painter.end()

    def update_position(self):
        if not self.target_widget:
            return
        win = self.target_widget.window()
        if not self.target_widget.isVisible() or win is None or not win.isVisible() or win.isMinimized():
            if not self.isHidden():
                self.hide()
            return
        center = self.target_widget.mapToGlobal(self.target_widget.rect().center())
        self.move(center.x() - self.width() // 2, center.y() - self.height() // 2)
        
    def showEvent(self, event):
        self.spinner.timer.start()
        self.update_position()
        super().showEvent(event)
        
    def hideEvent(self, event):
        self.spinner.timer.stop()
        super().hideEvent(event)

class StateOverlay(QWidget):
    def __init__(self, target_widget):
        parent_win = target_widget.window() if target_widget is not None else None
        super().__init__(parent_win)
        self.target_widget = target_widget
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.Tool)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setFixedSize(124, 124)

        layout = QVBoxLayout(self)
        layout.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.glyph = _PlayPauseGlyph()
        self.glyph.setStyleSheet("background: transparent; border: none;")
        self.icon_label = self.glyph
        self._update_style(42)
        layout.addWidget(self.glyph, 0, Qt.AlignmentFlag.AlignHCenter)

        self.opacity_group = QSequentialAnimationGroup(self)
        self.pause_anim = QPauseAnimation(360)
        self.fade_anim = QPropertyAnimation(self, b"windowOpacity")
        self.fade_anim.setDuration(260)
        self.fade_anim.setStartValue(1.0)
        self.fade_anim.setEndValue(0.0)
        self.opacity_group.addAnimation(self.pause_anim)
        self.opacity_group.addAnimation(self.fade_anim)

        self.font_anim = QVariantAnimation(self)
        self.font_anim.setDuration(140)
        self.font_anim.setStartValue(36)
        self.font_anim.setEndValue(46)
        self.font_anim.valueChanged.connect(self._update_style)

        self.animation_group = QParallelAnimationGroup(self)
        self.animation_group.addAnimation(self.opacity_group)
        self.animation_group.addAnimation(self.font_anim)
        self.animation_group.finished.connect(self.hide)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(4.0, 4.0, self.width() - 8.0, self.height() - 8.0)
        bg_grad = QLinearGradient(rect.left(), rect.top(), rect.left(), rect.bottom())
        bg_grad.setColorAt(0.0, QColor(30, 36, 48, 218))
        bg_grad.setColorAt(1.0, QColor(15, 18, 26, 228))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(bg_grad)
        painter.drawEllipse(rect)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(QColor(255, 255, 255, 38), 1.0))
        painter.drawEllipse(rect.adjusted(0.5, 0.5, -0.5, -0.5))
        painter.end()

    def _update_style(self, size):
        """Update the QPainter glyph scale during the quick pulse animation."""
        self.glyph.set_glyph_size(size)

    def update_position(self):
        if not self.target_widget:
            return
        win = self.target_widget.window()
        if not self.target_widget.isVisible() or win is None or not win.isVisible() or win.isMinimized():
            if not self.isHidden():
                self.hide()
            return
        center = self.target_widget.mapToGlobal(self.target_widget.rect().center())
        self.move(center.x() - self.width() // 2, center.y() - self.height() // 2)

    def show_state(self, is_playing):
        if not self.target_widget:
            return
        win = self.target_widget.window()
        if not self.target_widget.isVisible() or win is None or not win.isVisible() or win.isMinimized():
            return
        self.glyph.set_kind("play" if is_playing else "pause")

        self.update_position()
        self.setWindowOpacity(1.0)
        self.show()
        
        self.animation_group.stop()
        self.animation_group.start()

class VideoPlayerWidget(QWidget):
    closed = Signal()
    fullscreen_toggled = Signal(bool)
    _saved_volume: int = 100
    _saved_muted: bool = False

    def __init__(self, stream_url: str = "", file_name: str = "Video", auto_start: bool = True):
        super().__init__()
        self._is_closed = False
        self._is_standby = False
        self._reusable_mode = False
        self._app_filter_installed = False
        self._player_lock = threading.Lock()
        self._stop_thread: threading.Thread | None = None
        self._has_ended = False
        self._has_error = False
        self._volume_dirty = True
        self._target_volume = int(self._saved_volume)
        self.is_muted = bool(self._saved_muted)
        self.previous_volume = max(1, self._target_volume) if self._target_volume > 0 else 100
        self._pending_seek_pos = None
        self._playback_rate = 1.0
        self._is_fullscreen = False
        self._track_menu_open = False
        self._bar_animations = {}
        self._bar_fade_direction = {}
        self._controls_visible = True
        self._seek_debounce_timer = QTimer(self)
        self._seek_debounce_timer.setSingleShot(True)
        self._seek_debounce_timer.setInterval(150)
        self._seek_debounce_timer.timeout.connect(self._commit_pending_seek)

        self._apply_base_styles()
        self._init_video_surface()
        self._build_top_bar(file_name)
        self._build_bottom_bar()
        self._setup_bar_fade_animations()
        self._install_interaction_filters()
        self._init_vlc_player(stream_url, auto_start=auto_start)
        VideoPlayerWidget._update_play_button_icon(self)
        VideoPlayerWidget._update_volume_button_icon(self)
        VideoPlayerWidget._update_fullscreen_button(self)

    def _apply_base_styles(self) -> None:
        """Apply root Obsidian Slate cinema surface and glass tooltip stylesheets."""
        self.setStyleSheet("""
            VideoPlayerWidget { background-color: #0B0E14; }
            QToolTip {
                color: #E6ECF5;
                background-color: rgba(18, 22, 30, 242);
                border: 1px solid rgba(226, 232, 240, 40);
                padding: 5px 9px;
                border-radius: 6px;
                font-family: 'Segoe UI Variable', 'Microsoft JhengHei UI', 'Segoe UI', sans-serif;
            }
        """)

    def _init_video_surface(self) -> None:
        """Create the native video frame, loading/state overlays, and time preview."""
        self.layout = QGridLayout(self)
        self.layout.setContentsMargins(0, 0, 0, 0)
        self.layout.setSpacing(0)

        self.video_frame = QFrame()
        # Force a pure black palette so it doesn't flash white before VLC renders
        palette = self.video_frame.palette()
        palette.setColor(QPalette.ColorRole.Window, Qt.GlobalColor.black)
        self.video_frame.setAutoFillBackground(True)
        self.video_frame.setPalette(palette)

        if sys.platform == "win32":
            self.video_frame.setAttribute(Qt.WidgetAttribute.WA_DontCreateNativeAncestors)
            self.video_frame.setAttribute(Qt.WidgetAttribute.WA_NativeWindow)
        else:
            self.video_frame.setStyleSheet("background-color: black;")

        self.layout.addWidget(self.video_frame, 0, 0)

        self.loading_overlay = LoadingOverlay(self.video_frame)
        self.state_overlay = StateOverlay(self.video_frame)
        self.is_seeking = False
        self.stuck_ticks = 0
        self.last_time = -1

        self.time_preview_label = _TimePreviewOverlay(self.video_frame)
        self.time_preview_label.hide()

    def _build_top_bar(self, file_name: str) -> None:
        """Build the smooth gradient top bar with filename and glass close pill."""
        self.top_bar = _CinemaTopBar(self.video_frame)
        self.top_layout = QHBoxLayout(self.top_bar)
        self.top_layout.setContentsMargins(24, 14, 22, 28)
        self.top_layout.setSpacing(12)

        self.title_label = QLabel(file_name)
        self.title_label.setToolTip(file_name)
        self.title_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.title_label.setStyleSheet(
            "color: rgba(240, 244, 250, 0.94); font-family: 'Segoe UI Variable', 'Microsoft JhengHei UI', 'Segoe UI', sans-serif; "
            "font-weight: 600; font-size: 13.5px; letter-spacing: 0.2px; background: transparent; border: none;"
        )

        self.error_label = QLabel()
        self.error_label.setStyleSheet(
            "color: #FECACA; background: rgba(190, 18, 60, 0.34); "
            "border: 1px solid rgba(251, 113, 133, 0.45); border-radius: 9px; "
            "padding: 4px 12px; font-family: 'Segoe UI Variable', 'Segoe UI', sans-serif; "
            "font-size: 12px; font-weight: 600;"
        )
        self.error_label.hide()

        self.close_button = _VectorIconButton("close", size=14, color="#DCE4F0")
        self.close_button.setToolTip(get_localized_text("native.video_back", "Back"))
        self.close_button.setFixedSize(34, 34)
        self.close_button.setStyleSheet("""
            QPushButton {
                background: rgba(255, 255, 255, 0.08);
                border: 1px solid rgba(255, 255, 255, 0.14);
                border-radius: 17px;
                padding: 0;
            }
            QPushButton:hover {
                background: rgba(225, 29, 72, 0.86);
                border-color: rgba(251, 113, 133, 0.55);
            }
        """)
        self.close_button.clicked.connect(lambda _checked=False: self._handle_user_close())
        self.top_layout.addWidget(self.title_label, 1)
        self.top_layout.addWidget(self.error_label)
        self.top_layout.addWidget(self.close_button)

    def _build_bottom_bar(self) -> None:
        """Build a compact centered IINA-style floating glass HUD capsule."""
        self.bottom_bar = _CinemaBottomOverlay(self.video_frame)
        self.bottom_bar.setObjectName("CinemaBottomHost")
        self.bottom_bar.setStyleSheet("#CinemaBottomHost { background: transparent; border: none; }")

        outer_layout = QHBoxLayout(self.bottom_bar)
        outer_layout.setContentsMargins(24, 4, 24, 20)
        outer_layout.setSpacing(0)

        self.bottom_capsule = _CinemaBottomCapsule(self.bottom_bar)
        self.bottom_capsule.setMinimumWidth(440)
        self.bottom_capsule.setMaximumWidth(760)
        self.bottom_capsule.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

        outer_layout.addStretch(1)
        outer_layout.addWidget(self.bottom_capsule, 10)
        outer_layout.addStretch(1)

        pad = _CinemaBottomCapsule._SHADOW_PAD
        self.bottom_layout = QVBoxLayout(self.bottom_capsule)
        self.bottom_layout.setContentsMargins(pad + 16, pad + 10, pad + 16, pad + 11)
        self.bottom_layout.setSpacing(6)

        self.position_slider = _CinemaSlider(
            Qt.Orientation.Horizontal,
            track_height=4.0,
            track_height_hover=6.5,
            thumb_radius=5.5,
            thumb_radius_hover=7.5,
            horizontal_margin=8.0,
        )
        self.position_slider.setMouseTracking(True)
        self.position_slider.setMaximum(1000)
        self.position_slider.setProperty("expanded", False)
        self.position_slider.sliderMoved.connect(self.handle_time_drag)
        self.position_slider.sliderReleased.connect(self._commit_pending_seek)
        self.bottom_layout.addWidget(self.position_slider)

        transport_row = QHBoxLayout()
        transport_row.setContentsMargins(4, 2, 4, 0)
        transport_row.setSpacing(8)
        self._transport_layout = transport_row
        self.bottom_layout.addLayout(transport_row)

        self.play_icon = "play"
        self.pause_icon = "pause"

        self.play_button = _VectorIconButton(self.pause_icon, size=16, color="#FFFFFF")
        self.play_button.setFixedSize(36, 36)
        self.play_button.setStyleSheet("""
            QPushButton {
                background: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 #5B95F7, stop:1 #3F76DF);
                border: 1px solid rgba(174, 210, 255, 0.35);
                border-radius: 18px;
                padding: 0;
            }
            QPushButton:hover {
                background: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 #6EA3FA, stop:1 #4D84EA);
                border-color: rgba(210, 232, 255, 0.55);
            }
            QPushButton:pressed {
                background: #386BD0;
            }
        """)
        self.play_button.clicked.connect(self.toggle_play)
        transport_row.addWidget(self.play_button)

        self.time_label = QLabel("00:00 / 00:00")
        self.time_label.setMinimumWidth(104)
        self.time_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.time_label.setStyleSheet(
            "color: rgba(216, 224, 236, 0.88); font-family: 'Segoe UI Variable', 'Consolas', monospace; "
            "font-size: 12px; font-weight: 500; padding-left: 6px; background: transparent; border: none;"
        )
        transport_row.addWidget(self.time_label)
        transport_row.addStretch(1)

        icon_btn_style = """
            QPushButton {
                background: transparent;
                border: none;
                border-radius: 15px;
                padding: 0;
            }
            QPushButton:hover {
                background: rgba(255, 255, 255, 0.11);
            }
            QPushButton:pressed {
                background: rgba(255, 255, 255, 0.17);
            }
        """

        self.volume_button = _VectorIconButton("muted" if self.is_muted else "volume", size=17, color="#DCE4F0")
        self.volume_button.setFixedSize(30, 30)
        self.volume_button.setStyleSheet(icon_btn_style)
        self.volume_button.clicked.connect(self.toggle_mute)
        transport_row.addWidget(self.volume_button)

        self.volume_slider = _CinemaSlider(
            Qt.Orientation.Horizontal,
            track_height=3.5,
            track_height_hover=5.0,
            thumb_radius=4.8,
            thumb_radius_hover=6.0,
            horizontal_margin=7.0,
        )
        self.volume_slider.setFixedWidth(82)
        self.volume_slider.setRange(0, 100)
        self.volume_slider.setValue(0 if self.is_muted else self._target_volume)
        self.volume_slider.sliderMoved.connect(self.handle_volume_drag)
        transport_row.addWidget(self.volume_slider)

        divider = QFrame()
        divider.setFixedSize(1, 16)
        divider.setStyleSheet("background: rgba(255, 255, 255, 0.12); border: none;")
        transport_row.addSpacing(4)
        transport_row.addWidget(divider)
        transport_row.addSpacing(4)

        pill_btn_style = """
            QPushButton {
                background: rgba(255, 255, 255, 0.06);
                color: #DCE4F0;
                font-family: 'Segoe UI Variable', 'Segoe UI', sans-serif;
                font-size: 11.5px;
                font-weight: 600;
                border: 1px solid rgba(255, 255, 255, 0.10);
                border-radius: 13px;
                padding: 2px 10px;
            }
            QPushButton:hover {
                background: rgba(91, 149, 247, 0.24);
                border-color: rgba(139, 194, 255, 0.45);
                color: #FFFFFF;
            }
        """
        self.speed_button = QPushButton(self._format_speed_label(self._playback_rate))
        self.speed_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.speed_button.setFixedHeight(27)
        self.speed_button.setMinimumWidth(46)
        self.speed_button.setToolTip(get_localized_text("native.video_speed", "Playback Speed"))
        self.speed_button.setStyleSheet(pill_btn_style)
        self.speed_button.clicked.connect(self._show_speed_menu)
        transport_row.addWidget(self.speed_button)

        self.audio_track_button = _VectorIconButton("audio", size=16, color="#DCE4F0")
        self.audio_track_button.setToolTip(get_localized_text("native.video_audio_track", "Audio"))
        self.audio_track_button.setFixedSize(30, 30)
        self.audio_track_button.setStyleSheet(icon_btn_style)
        self.audio_track_button.clicked.connect(self._show_audio_track_menu)
        self.audio_track_button.hide()
        transport_row.addWidget(self.audio_track_button)

        self.subtitle_track_button = _VectorIconButton("cc", size=17, color="#DCE4F0")
        self.subtitle_track_button.setToolTip(get_localized_text("native.video_subtitle_track", "CC"))
        self.subtitle_track_button.setFixedSize(30, 30)
        self.subtitle_track_button.setStyleSheet(icon_btn_style)
        self.subtitle_track_button.clicked.connect(self._show_subtitle_track_menu)
        self.subtitle_track_button.hide()
        transport_row.addWidget(self.subtitle_track_button)

        self.fullscreen_button = _VectorIconButton("fullscreen", size=16, color="#DCE4F0")
        self.fullscreen_button.setToolTip(get_localized_text("native.video_fullscreen", "Fullscreen"))
        self.fullscreen_button.setFixedSize(30, 30)
        self.fullscreen_button.setStyleSheet(icon_btn_style)
        self.fullscreen_button.clicked.connect(self.toggle_fullscreen)
        transport_row.addWidget(self.fullscreen_button)

    @staticmethod
    def _decode_track_descriptions(raw_tracks) -> list[tuple[int, str]]:
        """Normalize libVLC (track_id, name_bytes) tuples into [(id, str_label)]."""
        tracks: list[tuple[int, str]] = []
        for entry in raw_tracks or []:
            if not isinstance(entry, (list, tuple)) or len(entry) < 2:
                continue
            tid = int(entry[0])
            raw_label = entry[1]
            label = raw_label.decode("utf-8", errors="replace") if isinstance(raw_label, (bytes, bytearray)) else str(raw_label or "")
            tracks.append((tid, label or f"Track {tid}"))
        return tracks

    def refresh_track_menus(self) -> None:
        """Update Audio and Subtitle selector button visibility based on active VLC track lists."""
        player = getattr(self, "player", None)
        if not player:
            return
        try:
            audio_tracks = self._decode_track_descriptions(player.audio_get_track_description())
            active_audio = [t for t in audio_tracks if t[0] >= 0]
            self.audio_track_button.setVisible(len(active_audio) > 1)
        except Exception:
            self.audio_track_button.hide()

        try:
            spu_tracks = self._decode_track_descriptions(player.video_get_spu_description())
            active_spu = [t for t in spu_tracks if t[0] >= 0]
            self.subtitle_track_button.setVisible(len(active_spu) > 0)
        except Exception:
            self.subtitle_track_button.hide()

    def _build_track_menu(self, tracks: list[tuple[int, str]], current_id: int, on_select) -> QMenu:
        parent_host = getattr(self, "bottom_bar", None) or self
        menu = QMenu(parent_host)
        menu.setStyleSheet("""
            QMenu {
                background-color: #1C2029;
                color: #C6CDD8;
                border: 1px solid rgba(210, 220, 238, 0.18);
                border-radius: 8px;
                padding: 4px;
            }
            QMenu::item {
                padding: 6px 14px;
                border-radius: 5px;
            }
            QMenu::item:selected {
                background-color: rgba(79, 134, 232, 0.28);
                color: #E6ECF5;
            }
        """)
        for tid, label in tracks:
            act = QAction(label, menu)
            act.setCheckable(True)
            act.setChecked(tid == current_id)
            act.triggered.connect(lambda _checked=False, selected_id=tid: on_select(selected_id))
            menu.addAction(act)
        return menu

    def _show_audio_track_menu(self) -> None:
        player = getattr(self, "player", None)
        if not player:
            return
        tracks = self._decode_track_descriptions(player.audio_get_track_description())
        if not tracks:
            return
        current = int(player.audio_get_track()) if hasattr(player, "audio_get_track") else -1
        menu = self._build_track_menu(tracks, current, self.select_audio_track)
        self._track_menu_open = True
        try:
            menu.exec(self.audio_track_button.mapToGlobal(self.audio_track_button.rect().topLeft()))
        finally:
            self._track_menu_open = False

    def _show_subtitle_track_menu(self) -> None:
        player = getattr(self, "player", None)
        if not player:
            return
        tracks = self._decode_track_descriptions(player.video_get_spu_description())
        if not tracks:
            return
        current = int(player.video_get_spu()) if hasattr(player, "video_get_spu") else -1
        menu = self._build_track_menu(tracks, current, self.select_subtitle_track)
        self._track_menu_open = True
        try:
            menu.exec(self.subtitle_track_button.mapToGlobal(self.subtitle_track_button.rect().topLeft()))
        finally:
            self._track_menu_open = False

    @staticmethod
    def _format_speed_label(rate: float) -> str:
        """Format playback speed as a compact label such as 1.0x or 0.75x."""
        value = float(rate)
        if abs(value - round(value)) < 1e-6:
            return f"{value:.1f}x"
        return f"{value:g}x"

    def set_playback_rate(self, rate: float) -> None:
        """Apply playback speed to libVLC and refresh the speed button label."""
        try:
            value = float(rate)
        except (TypeError, ValueError):
            return
        if value <= 0:
            return
        self._playback_rate = value
        player = getattr(self, "player", None)
        if player is not None and hasattr(player, "set_rate"):
            try:
                player.set_rate(value)
            except Exception as exc:
                logger.debug("set_rate skipped: %s", exc)
        speed_btn = getattr(self, "speed_button", None)
        if speed_btn is not None:
            speed_btn.setText(self._format_speed_label(value))

    def _show_speed_menu(self) -> None:
        """Open playback speed presets while keeping the floating controls pinned."""
        if getattr(self, "_is_closed", False):
            return
        menu_parent = getattr(self, "bottom_bar", None) or self
        menu = QMenu(menu_parent)
        menu.setStyleSheet("""
            QMenu {
                background-color: #161B24;
                color: #E6ECF5;
                border: 1px solid rgba(226, 232, 240, 0.18);
                border-radius: 10px;
                padding: 4px;
            }
            QMenu::item {
                padding: 6px 16px;
                border-radius: 6px;
            }
            QMenu::item:selected {
                background-color: rgba(79, 134, 232, 0.30);
                color: #FFFFFF;
            }
        """)
        current = float(getattr(self, "_playback_rate", 1.0))
        for preset in PLAYBACK_SPEED_PRESETS:
            action = QAction(self._format_speed_label(preset), menu)
            action.setCheckable(True)
            action.setChecked(abs(preset - current) < 1e-6)
            action.triggered.connect(lambda _checked=False, value=preset: self.set_playback_rate(value))
            menu.addAction(action)
        self._track_menu_open = True
        try:
            anchor = self.speed_button.mapToGlobal(self.speed_button.rect().topLeft())
            menu.exec(anchor)
        finally:
            self._track_menu_open = False

    def _update_fullscreen_button(self) -> None:
        """Refresh fullscreen glyph and tooltip from current window fullscreen state."""
        button = getattr(self, "fullscreen_button", None)
        if button is None:
            return
        is_fs = bool(getattr(self, "_is_fullscreen", False))
        button.set_icon_kind("fullscreen_exit" if is_fs else "fullscreen")
        button.setToolTip(
            get_localized_text("native.video_exit_fullscreen", "Exit Fullscreen")
            if is_fs
            else get_localized_text("native.video_fullscreen", "Fullscreen")
        )

    def set_fullscreen_state(self, is_fullscreen: bool) -> None:
        """Sync internal fullscreen flag and icon without re-emitting fullscreen_toggled."""
        self._is_fullscreen = bool(is_fullscreen)
        VideoPlayerWidget._update_fullscreen_button(self)
        if hasattr(self, "show_controls"):
            self.show_controls()

    def toggle_fullscreen(self) -> None:
        """Toggle fullscreen state and notify the host window via fullscreen_toggled."""
        if getattr(self, "_is_closed", False):
            return
        new_state = not bool(getattr(self, "_is_fullscreen", False))
        self._is_fullscreen = new_state
        VideoPlayerWidget._update_fullscreen_button(self)
        self.fullscreen_toggled.emit(new_state)
        if hasattr(self, "show_controls"):
            self.show_controls()

    def _setup_bar_fade_animations(self) -> None:
        """Attach native windowOpacity fade animations to the floating control bars."""
        self._bar_animations = {}
        self._bar_fade_direction = {}
        for attr in ("top_bar", "bottom_bar"):
            bar = getattr(self, attr, None)
            if bar is None:
                continue
            try:
                anim = QPropertyAnimation(bar, b"windowOpacity", bar)
                anim.setEasingCurve(QEasingCurve.Type.OutCubic)
                anim.finished.connect(lambda attr=attr: self._on_bar_fade_finished(attr))
                self._bar_animations[attr] = (None, anim)
            except Exception as exc:
                logger.debug("Video overlay opacity animation unavailable for %s: %s", attr, exc)

    def _on_bar_fade_finished(self, attr: str) -> None:
        """Hide a floating bar only when the latest fade-out completed."""
        if self._bar_fade_direction.get(attr, True):
            return
        bar = getattr(self, attr, None)
        if bar is not None:
            try:
                bar.hide()
            except RuntimeError:
                pass

    def _fade_bar(self, attr: str, show: bool) -> None:
        """Fade a floating bar in (180ms ease-out) or out (260ms ease-in) via windowOpacity."""
        bar = getattr(self, attr, None)
        if bar is None:
            return
        if show:
            self._controls_visible = True
            win = self.window()
            host_ready = (
                self.isVisible()
                and win is not None
                and win.isVisible()
                and not win.isMinimized()
            )
            if not host_ready:
                try:
                    if not bar.isHidden():
                        bar.hide()
                except RuntimeError:
                    pass
                return
            try:
                if hasattr(bar, "update_position"):
                    bar.update_position()
            except RuntimeError:
                pass
        else:
            self._controls_visible = False
        entry = self._bar_animations.get(attr)
        if entry is None:
            try:
                if show:
                    bar.setWindowOpacity(1.0)
                    bar.show()
                else:
                    bar.hide()
            except RuntimeError:
                pass
            return
        _effect, anim = entry
        self._bar_fade_direction[attr] = bool(show)
        try:
            anim.stop()
            if show:
                bar.show()
                start = float(bar.windowOpacity())
                if start >= 0.999:
                    bar.setWindowOpacity(1.0)
                    return
                anim.setDuration(180)
                anim.setEasingCurve(QEasingCurve.Type.OutCubic)
                anim.setStartValue(start)
                anim.setEndValue(1.0)
                anim.start()
            else:
                if not bar.isVisible():
                    return
                start = float(bar.windowOpacity())
                if start <= 0.001:
                    bar.hide()
                    return
                anim.setDuration(260)
                anim.setEasingCurve(QEasingCurve.Type.InCubic)
                anim.setStartValue(start)
                anim.setEndValue(0.0)
                anim.start()
        except RuntimeError:
            try:
                if show:
                    bar.setWindowOpacity(1.0)
                    bar.show()
                else:
                    bar.hide()
            except RuntimeError:
                pass

    def _set_seekbar_expanded(self, expanded: bool) -> None:
        """Expand or collapse the seek slider groove on hover."""
        slider = getattr(self, "position_slider", None)
        if slider is None:
            return
        if bool(slider.property("expanded")) == bool(expanded):
            return
        slider.setProperty("expanded", bool(expanded))
        if hasattr(slider, "set_hovered"):
            slider.set_hovered(bool(expanded))
        else:
            style = slider.style()
            if style is not None:
                style.unpolish(slider)
                style.polish(slider)
        slider.update()

    def _update_play_button_icon(self) -> None:
        """Synchronize the play/pause button glyph and accessible tooltip."""
        button = getattr(self, "play_button", None)
        if button is None:
            return
        playing = bool(getattr(self, "is_playing", False))
        button.set_icon_kind(self.pause_icon if playing else self.play_icon)
        button.setToolTip(
            get_localized_text("native.video_pause", "Pause")
            if playing
            else get_localized_text("native.video_play", "Play")
        )

    def _update_volume_button_icon(self) -> None:
        """Synchronize the volume/mute button glyph and accessible tooltip."""
        button = getattr(self, "volume_button", None)
        if button is None:
            return
        muted = bool(getattr(self, "is_muted", False))
        button.set_icon_kind("muted" if muted else "volume")
        button.setToolTip(
            get_localized_text("native.video_unmute", "Unmute")
            if muted
            else get_localized_text("native.video_mute", "Mute")
        )

    def select_audio_track(self, track_id: int) -> None:
        """Switch active VLC audio track ID."""
        player = getattr(self, "player", None)
        if player and hasattr(player, "audio_set_track"):
            player.audio_set_track(int(track_id))

    def select_subtitle_track(self, spu_id: int) -> None:
        """Switch active VLC subtitle SPU track ID."""
        player = getattr(self, "player", None)
        if player and hasattr(player, "video_set_spu"):
            player.video_set_spu(int(spu_id))

    def _install_interaction_filters(self) -> None:
        """Enable mouse tracking, Qt event filters, and control auto-hide timer."""
        self.setMouseTracking(True)
        self.video_frame.setMouseTracking(True)
        self.top_bar.setMouseTracking(True)
        self.bottom_bar.setMouseTracking(True)
        self.loading_overlay.setMouseTracking(True)

        self.installEventFilter(self)
        self.video_frame.installEventFilter(self)
        self.position_slider.installEventFilter(self)
        self.volume_slider.installEventFilter(self)
        if QApplication.instance():
            QApplication.instance().installEventFilter(self)
            self._app_filter_installed = True

        self.hide_timer = QTimer(self)
        self.hide_timer.setInterval(3000)
        self.hide_timer.timeout.connect(self.hide_controls)
        self.hide_timer.start()

    def _init_vlc_player(self, stream_url: str, auto_start: bool = True) -> None:
        """Bind libVLC instance to the native window surface and optionally start playback."""
        vlc = _load_vlc_module()
        if not hasattr(self, 'instance') or self.instance is None:
            self.instance = vlc_runtime.get_shared_video_instance(vlc)
            self.player = self.instance.media_player_new()

        self.player.video_set_mouse_input(False)
        self.player.video_set_key_input(False)

        self.ui_timer = QTimer(self)
        self.ui_timer.setInterval(200)
        self.ui_timer.timeout.connect(self.update_ui)

        self.is_playing = False
        self.media = None
        if stream_url:
            self.media = self._create_media(stream_url)
            self.player.set_media(self.media)
        if auto_start and stream_url:
            self.start_playback()

    def _create_media(self, stream_url: str):
        """Create a VLC media item with lightweight per-media network probe options."""
        media = self.instance.media_new(stream_url)
        add_option = getattr(media, "add_option", None)
        if callable(add_option):
            for option in (":no-sub-autodetect-file", ":network-caching=250"):
                try:
                    add_option(option)
                except Exception as exc:
                    logger.debug("VLC media option %s skipped: %s", option, exc)
        return media

    def _attach_app_event_filter(self) -> None:
        """Ensure the global application event filter is installed while the player is active."""
        app = QApplication.instance()
        if app and not getattr(self, "_app_filter_installed", False):
            app.installEventFilter(self)
            self._app_filter_installed = True

    def _detach_app_event_filter(self) -> None:
        """Remove the global application event filter while the player is hidden in standby."""
        app = QApplication.instance()
        if app and getattr(self, "_app_filter_installed", True):
            try:
                app.removeEventFilter(self)
            except RuntimeError:
                pass
        self._app_filter_installed = False

    def _handle_user_close(self) -> None:
        """Close triggered by close button or Escape; reset reusable hosts instead of destroying."""
        if getattr(self, "_reusable_mode", False):
            self.reset_for_reuse()
        else:
            self.close_player(destroy=True)

    def _spawn_player_stop(self, player, media=None) -> None:
        """Stop VLC asynchronously without releasing the reusable player or shared instance."""
        if player is None and media is None:
            return

        def _run_stop() -> None:
            try:
                if player is not None:
                    player.stop()
            except Exception as exc:
                logger.debug("Reusable VLC player stop skipped: %s", exc)
            finally:
                if media is not None and hasattr(media, "release"):
                    try:
                        media.release()
                    except Exception as exc:
                        logger.debug("Reusable VLC media release skipped: %s", exc)

        stop_thread = threading.Thread(target=_run_stop, daemon=True)
        self._stop_thread = stop_thread
        stop_thread.start()
        vlc_runtime.register_video_cleanup_thread(stop_thread)

    def _wait_or_recreate_player(self) -> None:
        """Wait briefly for a pending stop thread, replacing the player if VLC is still blocked."""
        thread = getattr(self, "_stop_thread", None)
        if thread is None:
            return
        if thread.is_alive():
            thread.join(timeout=0.2)
        if not thread.is_alive():
            self._stop_thread = None
            return
        old_player = self.player
        instance = getattr(self, "instance", None)
        if instance is None:
            return
        try:
            new_player = instance.media_player_new()
            new_player.video_set_mouse_input(False)
            new_player.video_set_key_input(False)
            with self._player_lock:
                self.player = new_player
        except Exception as exc:
            logger.debug("Failed replacing busy VLC player: %s", exc)
            return

        def _retire_stuck_player() -> None:
            try:
                thread.join(timeout=2.0)
                if old_player is not None:
                    if sys.platform == "win32":
                        old_player.set_hwnd(0)
                    elif sys.platform.startswith("linux"):
                        old_player.set_xwindow(0)
                    elif sys.platform == "darwin":
                        old_player.set_nsobject(0)
                    if hasattr(old_player, "release"):
                        old_player.release()
            except Exception as exc:
                logger.debug("Busy VLC player retirement skipped: %s", exc)

        retire_thread = threading.Thread(target=_retire_stuck_player, daemon=True)
        retire_thread.start()
        vlc_runtime.register_video_cleanup_thread(retire_thread)

    def load_media(self, stream_url: str, file_name: str, auto_start: bool = True) -> None:
        """Load a new media URL into the existing VLC player for warm widget reuse."""
        if getattr(self, "_is_closed", False) or not getattr(self, "player", None):
            return
        self._is_standby = False
        self._wait_or_recreate_player()
        self._has_ended = False
        self._has_error = False
        self.is_seeking = False
        self.stuck_ticks = 0
        self.seek_wait_ticks = 0
        self.last_time = -1
        self._pending_seek_pos = None
        self._playback_rate = 1.0
        self._volume_dirty = True
        self._controls_visible = True
        self._track_menu_open = False

        title_label = getattr(self, "title_label", None)
        if title_label is not None:
            title_label.setText(file_name)
            title_label.setToolTip(file_name)
        error_label = getattr(self, "error_label", None)
        if error_label is not None:
            error_label.hide()
        state_overlay = getattr(self, "state_overlay", None)
        if state_overlay is not None:
            state_overlay.hide()
        slider = getattr(self, "position_slider", None)
        if slider is not None:
            slider.blockSignals(True)
            slider.setValue(0)
            slider.blockSignals(False)
        time_label = getattr(self, "time_label", None)
        if time_label is not None:
            time_label.setText("00:00 / 00:00")
        speed_button = getattr(self, "speed_button", None)
        if speed_button is not None:
            speed_button.setText(self._format_speed_label(1.0))
        self._is_fullscreen = False
        if hasattr(self, "fullscreen_button"):
            VideoPlayerWidget._update_fullscreen_button(self)

        old_media = getattr(self, "media", None)
        if old_media is not None:
            try:
                if hasattr(old_media, "release"):
                    old_media.release()
            except Exception as exc:
                logger.debug("Previous VLC media release skipped: %s", exc)
            self.media = None
        try:
            new_media = self._create_media(stream_url)
            with self._player_lock:
                self.player.set_media(new_media)
            self.media = new_media
        except Exception as exc:
            logger.error("Failed loading VLC media: %s", exc, exc_info=True)
            return

        self._attach_app_event_filter()
        self._rebind_overlay_owners()
        VideoPlayerWidget._update_play_button_icon(self)
        loading_overlay = getattr(self, "loading_overlay", None)
        if loading_overlay is not None:
            try:
                loading_overlay.update_position()
                loading_overlay.show()
            except RuntimeError:
                pass
        if auto_start:
            self.start_playback()

    def reset_for_reuse(self) -> None:
        """Return the reusable widget to warm standby without releasing its VLC player."""
        if getattr(self, "_is_closed", False) or getattr(self, "_is_standby", False):
            return
        self._is_standby = True
        for timer_attr in ("ui_timer", "hide_timer", "_seek_debounce_timer"):
            timer = getattr(self, timer_attr, None)
            if timer is not None:
                timer.stop()
        for attr, entry in list(getattr(self, "_bar_animations", {}).items()):
            try:
                anim = entry[1] if isinstance(entry, tuple) else entry
                anim.stop()
            except Exception as exc:
                logger.debug("Failed stopping bar animation %s during reset: %s", attr, exc)
        self.hide_overlays()
        self._detach_app_event_filter()
        player = getattr(self, "player", None)
        media = getattr(self, "media", None)
        self.media = None
        self.is_playing = False
        self.is_seeking = False
        self.stuck_ticks = 0
        VideoPlayerWidget._update_play_button_icon(self)
        if player is not None:
            self._spawn_player_stop(player, media)
        elif media is not None and hasattr(media, "release"):
            try:
                media.release()
            except Exception as exc:
                logger.debug("Standby VLC media release skipped: %s", exc)
        self.closed.emit()

    def start_playback(self) -> None:
        """Attach native window handle and start playback once parented inside MainWindow."""
        if getattr(self, "_is_closed", False) or not getattr(self, "player", None):
            return
        self._wait_or_recreate_player()
        self._attach_app_event_filter()
        self._rebind_overlay_owners()
        if sys.platform.startswith('linux'):
            self.player.set_xwindow(self.video_frame.winId())
        elif sys.platform == "win32":
            self.player.set_hwnd(int(self.video_frame.winId()))
        elif sys.platform == "darwin":
            self.player.set_nsobject(int(self.video_frame.winId()))
        self._apply_audio_settings()
        self.play()

    def _is_player_window_active(self) -> bool:
        """Return True when the host window or a visible control overlay is active."""
        win = self.window()
        if win is not None and win.isActiveWindow():
            return True
        for bar_attr in ("top_bar", "bottom_bar"):
            overlay = getattr(self, bar_attr, None)
            if overlay is None:
                continue
            try:
                if overlay.isVisible() and overlay.isActiveWindow():
                    return True
            except RuntimeError:
                pass
        return False

    def _rebind_overlay_owners(self) -> None:
        """Ensure owned Tool overlays follow the widget into its active top-level window."""
        owner_win = self.window()
        if owner_win is None or owner_win is self:
            return
        for overlay_attr in (
            "top_bar",
            "bottom_bar",
            "loading_overlay",
            "state_overlay",
            "time_preview_label",
        ):
            overlay = getattr(self, overlay_attr, None)
            if overlay is None:
                continue
            if hasattr(overlay, "rebind_owner"):
                try:
                    overlay.rebind_owner(owner_win)
                except RuntimeError:
                    pass
                continue
            if overlay.parentWidget() is owner_win:
                continue
            try:
                was_visible = overlay.isVisible()
                opacity = overlay.windowOpacity()
                overlay.setParent(owner_win, overlay.windowFlags())
                overlay.setWindowOpacity(opacity)
                if was_visible:
                    overlay.show()
            except RuntimeError:
                pass

    def sync_overlay_positions(self) -> None:
        """Re-align floating overlays and control bars to the current video frame geometry."""
        for overlay_attr in ("loading_overlay", "state_overlay", "top_bar", "bottom_bar"):
            overlay = getattr(self, overlay_attr, None)
            if overlay is not None and hasattr(overlay, "update_position"):
                try:
                    overlay.update_position()
                except RuntimeError:
                    pass
        if not getattr(self, "_controls_visible", False):
            return
        win = self.window()
        if (
            not self.isVisible()
            or win is None
            or not win.isVisible()
            or win.isMinimized()
            or not self._is_player_window_active()
        ):
            return
        for bar_attr in ("top_bar", "bottom_bar"):
            bar = getattr(self, bar_attr, None)
            if bar is None:
                continue
            try:
                bar.update_position()
                if not bar.isVisible():
                    bar.setWindowOpacity(1.0)
                    bar.show()
            except RuntimeError:
                pass

    def hide_overlays(self) -> None:
        """Stop bar fades and hide every floating control and status overlay."""
        for attr, entry in list(getattr(self, "_bar_animations", {}).items()):
            try:
                anim = entry[1] if isinstance(entry, tuple) else entry
                anim.stop()
            except Exception as exc:
                logger.debug("Failed stopping bar animation %s: %s", attr, exc)
        for overlay_attr in (
            "loading_overlay",
            "state_overlay",
            "top_bar",
            "bottom_bar",
            "time_preview_label",
        ):
            overlay = getattr(self, overlay_attr, None)
            if overlay is not None:
                try:
                    overlay.hide()
                except Exception as exc:
                    logger.debug("Failed hiding video %s: %s", overlay_attr, exc)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.sync_overlay_positions()

    def moveEvent(self, event):
        super().moveEvent(event)
        self.sync_overlay_positions()

    def showEvent(self, event):
        super().showEvent(event)
        self._rebind_overlay_owners()
        self.sync_overlay_positions()
        if getattr(self, "_controls_visible", True) and self._is_player_window_active():
            self.show_controls()
        if (
            getattr(self, "is_playing", False)
            and getattr(self, "last_time", -1) <= 0
            and self.window().isActiveWindow()
            and self.loading_overlay.isHidden()
        ):
            self.loading_overlay.show()

    def hideEvent(self, event):
        self.hide_overlays()
        super().hideEvent(event)

    def _apply_audio_settings(self) -> None:
        """Apply target mute and volume levels to the libVLC player safely."""
        player = getattr(self, "player", None)
        if not player:
            return
        muted = bool(getattr(self, "is_muted", False))
        vol = 0 if muted else int(getattr(self, "_target_volume", 100))
        if hasattr(player, "audio_set_mute"):
            try:
                player.audio_set_mute(muted)
            except Exception as exc:
                logger.debug("audio_set_mute skipped: %s", exc)
        if hasattr(player, "audio_set_volume"):
            try:
                player.audio_set_volume(vol)
            except Exception as exc:
                logger.debug("audio_set_volume skipped: %s", exc)
        self._volume_dirty = False

    def adjust_volume(self, delta: int) -> None:
        """Adjust playback volume by delta steps within [0, 100]."""
        current = 0 if getattr(self, "is_muted", False) else int(getattr(self, "_target_volume", self.volume_slider.value()))
        new_val = max(0, min(100, current + int(delta)))
        self.volume_slider.blockSignals(True)
        self.volume_slider.setValue(new_val)
        self.volume_slider.blockSignals(False)
        self.handle_volume_drag(new_val)

    def toggle_mute(self):
        if self.is_muted:
            self.is_muted = False
            restore_vol = max(1, int(getattr(self, "previous_volume", 100) or 100))
            self._target_volume = restore_vol
            VideoPlayerWidget._saved_muted = False
            VideoPlayerWidget._saved_volume = restore_vol
            self._apply_audio_settings()
            self.volume_slider.blockSignals(True)
            self.volume_slider.setValue(restore_vol)
            self.volume_slider.blockSignals(False)
        else:
            self.is_muted = True
            curr_vol = self.volume_slider.value()
            if curr_vol > 0:
                self.previous_volume = curr_vol
                self._target_volume = curr_vol
                VideoPlayerWidget._saved_volume = curr_vol
            VideoPlayerWidget._saved_muted = True
            self._apply_audio_settings()
            self.volume_slider.blockSignals(True)
            self.volume_slider.setValue(0)
            self.volume_slider.blockSignals(False)
        VideoPlayerWidget._update_volume_button_icon(self)

    def handle_volume_drag(self, value):
        clamped = max(0, min(100, int(value)))
        self._target_volume = clamped
        VideoPlayerWidget._saved_volume = clamped
        if clamped > 0:
            self.previous_volume = clamped
            if self.is_muted:
                self.is_muted = False
                VideoPlayerWidget._saved_muted = False
        elif not self.is_muted:
            self.is_muted = True
            VideoPlayerWidget._saved_muted = True
        VideoPlayerWidget._update_volume_button_icon(self)
        self._apply_audio_settings()
        QToolTip.showText(
            QCursor.pos(),
            get_localized_text("native.video_volume", "Volume: {value}%").format(value=clamped),
            self.volume_slider,
        )
        self.show_controls()

    def _commit_pending_seek(self):
        """Commit the latest debounced slider drag seek to libVLC."""
        pos = getattr(self, "_pending_seek_pos", None)
        if pos is None:
            return
        self._pending_seek_pos = None
        timer = getattr(self, "_seek_debounce_timer", None)
        if timer is not None:
            timer.stop()
        if getattr(self, "player", None) and not getattr(self, "_is_closed", False):
            self.set_position(pos)

    def handle_time_drag(self, position):
        self._pending_seek_pos = position
        length_ms = self.player.get_length() if self.player else -1
        if length_ms > 0:
            target_time_ms = int(length_ms * (position / 1000.0))
            time_str = self.format_time(target_time_ms)
            if hasattr(self, "time_label"):
                self.time_label.setText(f"{time_str} / {self.format_time(length_ms)}")
            QToolTip.showText(QCursor.pos(), time_str, self.position_slider)
        self.show_controls()
        timer = getattr(self, "_seek_debounce_timer", None)
        if timer is not None:
            timer.start()

    def get_slider_value_from_pos(self, x):
        if hasattr(self.position_slider, "value_from_x"):
            return self.position_slider.value_from_x(x)
        opt = QStyleOptionSlider()
        self.position_slider.initStyleOption(opt)
        style = self.position_slider.style()
        grc = style.subControlRect(QStyle.ComplexControl.CC_Slider, opt, QStyle.SubControl.SC_SliderGroove, self.position_slider)
        hrc = style.subControlRect(QStyle.ComplexControl.CC_Slider, opt, QStyle.SubControl.SC_SliderHandle, self.position_slider)
        
        length = grc.width() - hrc.width()
        pos = x - grc.x() - hrc.width() // 2
        
        if length > 0:
            val = (pos / length) * self.position_slider.maximum()
            return max(0, min(self.position_slider.maximum(), int(val)))
        return 0

    def eventFilter(self, obj, event):
        if not hasattr(self, 'position_slider') or not hasattr(self, 'volume_slider'):
            return super().eventFilter(obj, event)
            
        if obj == self.position_slider:
            if event.type() == QEvent.Type.Enter:
                self._set_seekbar_expanded(True)
            elif event.type() == QEvent.Type.MouseButtonPress:
                if event.button() == Qt.MouseButton.LeftButton:
                    val = self.get_slider_value_from_pos(event.position().x())
                    self.position_slider.setValue(val)
                    self._pending_seek_pos = None
                    if getattr(self, "_seek_debounce_timer", None) is not None:
                        self._seek_debounce_timer.stop()
                    self.set_position(val)
                    length_ms = self.player.get_length() if self.player else -1
                    if length_ms > 0:
                        target_time_ms = int(length_ms * (val / 1000.0))
                        self.time_label.setText(f"{self.format_time(target_time_ms)} / {self.format_time(length_ms)}")
            elif event.type() == QEvent.Type.MouseMove:
                if self.player and self.player.get_length() > 0:
                    val = self.get_slider_value_from_pos(event.position().x())
                    hover_time = int((val / self.position_slider.maximum()) * self.player.get_length())
                    self.time_preview_label.setText(self.format_time(hover_time))
                    self.time_preview_label.adjustSize()
                    global_pos = self.position_slider.mapToGlobal(event.position().toPoint())
                    frame_origin = self.video_frame.mapToGlobal(QPoint(0, 0))
                    label_w = self.time_preview_label.width()
                    min_x = frame_origin.x()
                    max_x = max(min_x, frame_origin.x() + self.video_frame.width() - label_w)
                    clamped_x = max(min_x, min(global_pos.x() - label_w // 2, max_x))
                    self.time_preview_label.move(
                        clamped_x, global_pos.y() - self.time_preview_label.height() - 14
                    )
                    self.time_preview_label.raise_()
                    self.time_preview_label.show()
            elif event.type() == QEvent.Type.Leave:
                self._set_seekbar_expanded(False)
                self.time_preview_label.hide()

        if obj == self.volume_slider and event.type() == QEvent.Type.MouseButtonPress:
            if event.button() == Qt.MouseButton.LeftButton:
                if hasattr(self.volume_slider, "value_from_x"):
                    val = self.volume_slider.value_from_x(event.position().x())
                else:
                    w = self.volume_slider.width()
                    val = max(0, min(self.volume_slider.maximum(), int((event.position().x() / w) * self.volume_slider.maximum()))) if w > 0 else 0
                self.volume_slider.setValue(val)
                self.handle_volume_drag(val)

        if obj == self.video_frame and event.type() == QEvent.Type.MouseButtonPress:
            if event.button() == Qt.MouseButton.LeftButton:
                self.toggle_play()
                return True

        if obj == self.video_frame and event.type() == QEvent.Type.MouseButtonDblClick:
            if event.button() == Qt.MouseButton.LeftButton:
                self.toggle_fullscreen()
                return True

        if event.type() == QEvent.Type.MouseMove:
            player_controls = (
                self,
                getattr(self, "video_frame", None),
                getattr(self, "top_bar", None),
                getattr(self, "bottom_bar", None),
                getattr(self, "bottom_capsule", None),
                getattr(self, "position_slider", None),
                getattr(self, "volume_slider", None),
            )
            belongs_to_player = False
            current = obj
            while current is not None:
                if current in player_controls:
                    belongs_to_player = True
                    break
                if current is self:
                    break
                current = current.parentWidget() if hasattr(current, "parentWidget") else None
            if (
                belongs_to_player
                and self.isVisible()
                and self._is_player_window_active()
            ):
                self.show_controls()

        if event.type() == QEvent.Type.ApplicationDeactivate:
            self.hide_overlays()

        if event.type() == QEvent.Type.ApplicationActivate:
            if self.isVisible() and not getattr(self, "_is_closed", False):
                self.sync_overlay_positions()
                self.show_controls()

        if event.type() == QEvent.Type.KeyPress and self._is_player_window_active() and self.isVisible():
            if event.key() == Qt.Key.Key_Space:
                self.toggle_play()
                return True
            elif event.key() == Qt.Key.Key_Right:
                self.seek_relative(5000)
                return True
            elif event.key() == Qt.Key.Key_Left:
                self.seek_relative(-5000)
                return True
            elif event.key() == Qt.Key.Key_Escape:
                if getattr(self, "_is_fullscreen", False):
                    self.toggle_fullscreen()
                else:
                    self._handle_user_close()
                return True
            elif event.key() == Qt.Key.Key_F:
                self.toggle_fullscreen()
                return True
            elif event.key() == Qt.Key.Key_M:
                self.toggle_mute()
                return True
            elif event.key() == Qt.Key.Key_Up:
                self.adjust_volume(5)
                return True
            elif event.key() == Qt.Key.Key_Down:
                self.adjust_volume(-5)
                return True
            
        return super().eventFilter(obj, event)

    def seek_relative(self, ms_offset):
        """Seek relative to current playback time by ms_offset milliseconds."""
        if not self.player:
            return
        current_time = self.player.get_time()
        length = self.player.get_length()
        if current_time >= 0 and length > 0:
            new_time = int(max(0, min(current_time + ms_offset, length)))
            self.player.set_time(new_time)
            self.show_controls()
            self.is_seeking = True
            self.stuck_ticks = 0
            self.seek_wait_ticks = 0
            self.position_slider.blockSignals(True)
            self.position_slider.setValue(int((new_time / length) * self.position_slider.maximum()))
            self.position_slider.blockSignals(False)
            self.time_label.setText(f"{self.format_time(new_time)} / {self.format_time(length)}")

    def show_controls(self):
        self._fade_bar("top_bar", True)
        self._fade_bar("bottom_bar", True)
        if getattr(self, "hide_timer", None) is not None:
            self.hide_timer.start()
        self.setCursor(Qt.CursorShape.ArrowCursor)

    def _is_cursor_over_controls(self) -> bool:
        """Return True if the pointer hovers over the top bar, floating capsule, or an active slider."""
        pos = QCursor.pos()
        bottom_target = getattr(self, "bottom_capsule", None) or getattr(self, "bottom_bar", None)
        for bar in (getattr(self, "top_bar", None), bottom_target):
            if bar is not None and bar.isVisible():
                if bar.rect().contains(bar.mapFromGlobal(pos)):
                    return True
        for slider_attr in ("position_slider", "volume_slider"):
            slider = getattr(self, slider_attr, None)
            if slider is not None and slider.isSliderDown():
                return True
        return False

    def hide_controls(self):
        if getattr(self, "_track_menu_open", False):
            return
        if getattr(self, "is_playing", False):
            if self._is_cursor_over_controls():
                if getattr(self, "hide_timer", None) is not None:
                    self.hide_timer.start()
                return
            self._fade_bar("top_bar", False)
            self._fade_bar("bottom_bar", False)
            self.setCursor(Qt.CursorShape.BlankCursor)

    def play(self):
        if not getattr(self, "player", None) or getattr(self, "_is_closed", False):
            return
        if getattr(self, "_has_ended", False) or getattr(self, "_has_error", False):
            try:
                self.player.stop()
            except Exception as exc:
                logger.debug("Player stop before replay skipped: %s", exc)
            self._has_ended = False
            self._has_error = False
            self.stuck_ticks = 0
            self.last_time = -1
            self._volume_dirty = True
            err_lbl = getattr(self, "error_label", None)
            if err_lbl is not None:
                err_lbl.hide()
        self.player.play()
        if hasattr(self.player, "set_rate") and abs(float(getattr(self, "_playback_rate", 1.0)) - 1.0) > 1e-6:
            try:
                self.player.set_rate(float(self._playback_rate))
            except Exception as exc:
                logger.debug("Re-applying playback rate skipped: %s", exc)
        self.ui_timer.start()
        self.is_playing = True
        VideoPlayerWidget._update_play_button_icon(self)
        self.hide_timer.start()

    def pause(self):
        if hasattr(self.player, "set_pause"):
            self.player.set_pause(1)
        else:
            self.player.pause()
        self.is_playing = False
        VideoPlayerWidget._update_play_button_icon(self)
        self.show_controls()

    def pause_for_background(self) -> bool:
        """Pause active video playback and hide floating overlays when minimizing window to tray."""
        was_playing = bool(getattr(self, "is_playing", False))
        if was_playing:
            self.pause()
        self.hide_overlays()
        return was_playing

    def toggle_play(self):
        if self.is_playing:
            self.pause()
        else:
            self.play()
        self.state_overlay.show_state(self.is_playing)

    def set_position(self, position):
        self.player.set_position(position / 1000.0)
        self.show_controls()
        
        self.is_seeking = True
        self.stuck_ticks = 0
        self.seek_wait_ticks = 0

    def update_ui(self):
        if not getattr(self, "player", None) or getattr(self, "_is_closed", False):
            return
        state = self.player.get_state()
        vlc = _load_vlc_module()

        if state == vlc.State.Ended:
            self.is_playing = False
            self._has_ended = True
            self.is_seeking = False
            self.stuck_ticks = 0
            if getattr(self, "loading_overlay", None) is not None and not self.loading_overlay.isHidden():
                self.loading_overlay.hide()
            self.show_controls()
            if getattr(self, "hide_timer", None) is not None:
                self.hide_timer.stop()
            VideoPlayerWidget._update_play_button_icon(self)
            length_ms = self.player.get_length()
            if length_ms > 0:
                self.position_slider.blockSignals(True)
                self.position_slider.setValue(self.position_slider.maximum())
                self.position_slider.blockSignals(False)
                total_str = self.format_time(length_ms)
                self.time_label.setText(f"{total_str} / {total_str}")
            return

        if state == vlc.State.Error:
            self.is_playing = False
            self._has_error = True
            self.is_seeking = False
            self.stuck_ticks = 0
            if getattr(self, "loading_overlay", None) is not None and not self.loading_overlay.isHidden():
                self.loading_overlay.hide()
            self.show_controls()
            if getattr(self, "hide_timer", None) is not None:
                self.hide_timer.stop()
            VideoPlayerWidget._update_play_button_icon(self)
            err_lbl = getattr(self, "error_label", None)
            if err_lbl is not None:
                err_lbl.setText(
                    get_localized_text("native.video_error", "Video playback failed. Please try again.")
                )
                err_lbl.show()
            return

        if state == vlc.State.Stopped and getattr(self, "is_playing", False) and not getattr(self, "is_seeking", False):
            self.is_playing = False
            self.stuck_ticks = 0
            if getattr(self, "loading_overlay", None) is not None and not self.loading_overlay.isHidden():
                self.loading_overlay.hide()
            self.show_controls()
            if getattr(self, "hide_timer", None) is not None:
                self.hide_timer.stop()
            VideoPlayerWidget._update_play_button_icon(self)
            return

        if state == vlc.State.Playing and getattr(self, "_volume_dirty", False):
            self._apply_audio_settings()

        if state == vlc.State.Playing:
            self.refresh_track_menus()

        current_time = self.player.get_time()
        
        time_changed = (current_time != getattr(self, 'last_time', -1))
        
        # Check if video is stuck (time is not changing while it should be playing)
        if self.is_playing and not time_changed:
            self.stuck_ticks = getattr(self, 'stuck_ticks', 0) + 1
        else:
            self.stuck_ticks = 0
            
        self.last_time = current_time

        # If stuck for > 2 ticks (400ms) and playing, it's buffering!
        is_stuck = self.is_playing and self.stuck_ticks > 2
        
        if getattr(self, 'is_seeking', False):
            self.seek_wait_ticks = getattr(self, 'seek_wait_ticks', 0) + 1
            # Must wait at least 400ms (2 ticks), must not be stuck, must be Playing, and time must actually advance
            if self.seek_wait_ticks > 2 and not is_stuck and state == vlc.State.Playing and time_changed:
                self.is_seeking = False

        is_active = self._is_player_window_active()
        
        if not is_active and not self.state_overlay.isHidden():
            self.state_overlay.hide()

        if state in [vlc.State.Opening, vlc.State.Buffering] or getattr(self, 'is_seeking', False) or is_stuck:
            if self.loading_overlay.isHidden() and self.isVisible() and is_active:
                self.loading_overlay.update_position()
                self.loading_overlay.show()
            elif not is_active and not self.loading_overlay.isHidden():
                self.loading_overlay.hide()
                
            self.show_controls()
            self.hide_timer.stop()
        else:
            if not self.loading_overlay.isHidden():
                self.loading_overlay.hide()
                self.hide_timer.start()
        
        if not self.is_playing:
            return
            
        pos = self.player.get_position()
        if pos >= 0 and not self.position_slider.isSliderDown():
            self.position_slider.blockSignals(True)
            self.position_slider.setValue(int(pos * 1000))
            self.position_slider.blockSignals(False)
        
        time_ms = self.player.get_time()
        length_ms = self.player.get_length()
        if time_ms >= 0 and length_ms > 0 and not self.position_slider.isSliderDown():
            self.time_label.setText(f"{self.format_time(time_ms)} / {self.format_time(length_ms)}")

    def format_time(self, ms):
        s = round(ms / 1000)
        m, s = divmod(s, 60)
        h, m = divmod(m, 60)
        if h > 0:
            return f"{h:02d}:{m:02d}:{s:02d}"
        return f"{m:02d}:{s:02d}"

    def close_player(self, *, destroy: bool = True):
        """Destroy the video player, or reset to warm standby when destroy=False."""
        if not destroy:
            self.reset_for_reuse()
            return
        if getattr(self, "_is_closed", False):
            return
        self._is_closed = True

        self._detach_app_event_filter()
            
        for timer_attr in ("ui_timer", "hide_timer", "_seek_debounce_timer"):
            timer = getattr(self, timer_attr, None)
            if timer is not None:
                timer.stop()

        for attr, entry in list(getattr(self, "_bar_animations", {}).items()):
            try:
                anim = entry[1] if isinstance(entry, tuple) else entry
                anim.stop()
                # Break the C++ signal -> lambda -> self cycle so the widget can be collected.
                anim.finished.disconnect()
            except Exception as exc:
                logger.debug("Failed stopping bar animation %s during close: %s", attr, exc)
        self._bar_animations = {}
        self._bar_fade_direction = {}

        for overlay_attr in (
            "top_bar",
            "bottom_bar",
            "time_preview_label",
            "loading_overlay",
            "state_overlay",
        ):
            overlay = getattr(self, overlay_attr, None)
            if overlay is not None:
                setattr(self, overlay_attr, None)
                try:
                    overlay.close()
                    overlay.deleteLater()
                except RuntimeError:
                    pass
        
        player = self.player
        instance = self.instance
        media = self.media
        
        self.player = None
        self.instance = None
        self.media = None
        
        owns_instance = not vlc_runtime.is_shared_video_instance(instance)

        def _cleanup_vlc(p, i, m, owns_inst):
            try:
                if p is not None:
                    if sys.platform.startswith('linux'):
                        p.set_xwindow(0)
                    elif sys.platform == "win32":
                        p.set_hwnd(0)
                    elif sys.platform == "darwin":
                        p.set_nsobject(0)

                    p.stop()
                    if hasattr(p, "release"):
                        p.release()
                if m is not None and hasattr(m, "release"):
                    m.release()
                if owns_inst and i is not None and hasattr(i, "release"):
                    i.release()
            except Exception as e:
                logger.error(f"Error releasing VLC resources: {e}")

        cleanup_thread = threading.Thread(target=_cleanup_vlc, args=(player, instance, media, owns_instance))
        cleanup_thread.daemon = True
        cleanup_thread.start()
        vlc_runtime.register_video_cleanup_thread(cleanup_thread)

        self.closed.emit()
