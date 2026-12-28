import math
import logging

from PySide6.QtCore import Qt, QTimer, QRectF, QPointF
from PySide6.QtWidgets import QWidget, QGraphicsOpacityEffect
from PySide6.QtGui import (
    QPixmap,
    QPainter,
    QPainterPath,
    QColor,
    QPen,
    QBrush,
    QLinearGradient,
    QFont,
    QRadialGradient,
)

from core_app.core.settings_manager import get_localized_text
from core_app.core.utils import get_resource_path

logger = logging.getLogger(__name__)


class SplashScreen(QWidget):
    """Frameless deeper Cool Porcelain splash window displayed during startup."""

    PALETTE = {
        "card_top": "#EBF0F7",
        "card_mid": "#E1E8F2",
        "card_bottom": "#D5DFEC",
        "accent": "#1D4ED8",
        "accent_light": "#2563EB",
        "comet_head": "#93C5FD",
        "status_text": "#475569",
    }

    def __init__(self):
        super().__init__()
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setFixedSize(420, 280)

        # Animation states
        self.light_position = 0.0
        self.gradient_offset = 0.0

        self.light_timer = QTimer(self)
        self.light_timer.timeout.connect(self.update_light)
        self.light_timer.start(20)

        self.gradient_timer = QTimer(self)
        self.gradient_timer.timeout.connect(self.update_gradient)
        self.gradient_timer.start(50)

        # Prefer the standard light-background wordmark on the Cool Porcelain card
        logo_path = get_resource_path("web/title.png")
        if not logo_path.exists():
            logo_path = get_resource_path("web/title_dark.png")
        self.logo = QPixmap(str(logo_path))
        if not self.logo.isNull():
            self.logo = self.logo.scaled(
                220, 140, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation
            )
        else:
            logger.warning("Splash screen logo not found or invalid.")

        self._status_text = get_localized_text("native.initializing", "Initializing...")
        self.fade_in()

    def fade_in(self):
        """Animate the splash screen fade in effect."""
        self.opacity_effect = QGraphicsOpacityEffect()
        self.setGraphicsEffect(self.opacity_effect)
        self.opacity_effect.setOpacity(0.0)

        self.fade_value = 0.0
        self.fade_timer = QTimer(self)
        self.fade_timer.timeout.connect(self.update_fade)
        self.fade_timer.start(20)

    def update_fade(self):
        """Update fade in animation."""
        self.fade_value += 0.06
        if self.fade_value >= 1.0:
            self.fade_value = 1.0
            self.fade_timer.stop()
        self.opacity_effect.setOpacity(self.fade_value)

    def update_light(self):
        """Update light beam position."""
        self.light_position += 0.015
        if self.light_position > 1.2:
            self.light_position = -0.2
        self.update()

    def update_gradient(self):
        """Update ambient glow drift."""
        self.gradient_offset += 0.006
        if self.gradient_offset > 1.0:
            self.gradient_offset = 0.0
        self.update()

    def _draw_card_surface(self, painter: QPainter, bg_rect: QRectF) -> None:
        """Draw the deeper Cool Porcelain card, dual-layer shadow, ambient glows, and crisp borders."""
        # Dual-layer outer shadow for lift against both light and dark wallpapers
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(15, 23, 42, 36))
        painter.drawRoundedRect(bg_rect.adjusted(-2, 4, 2, 8), 24, 24)
        painter.setBrush(QColor(15, 23, 42, 52))
        painter.drawRoundedRect(bg_rect.adjusted(0, 2, 0, 5), 22, 22)

        # Deeper Cool Porcelain card fill
        card_grad = QLinearGradient(bg_rect.topLeft(), bg_rect.bottomRight())
        card_grad.setColorAt(0.0, QColor(self.PALETTE["card_top"]))
        card_grad.setColorAt(0.55, QColor(self.PALETTE["card_mid"]))
        card_grad.setColorAt(1.0, QColor(self.PALETTE["card_bottom"]))
        painter.setBrush(QBrush(card_grad))
        painter.drawRoundedRect(bg_rect, 22, 22)

        # Subtle drifting ambient glows clipped strictly to rounded card bounds
        card_clip = QPainterPath()
        card_clip.addRoundedRect(bg_rect, 22, 22)
        painter.save()
        painter.setClipPath(card_clip)
        drift_x = math.sin(self.gradient_offset * math.pi * 2) * 18.0
        drift_y = math.cos(self.gradient_offset * math.pi * 2) * 12.0

        glow1_center = QPointF(bg_rect.right() - 55 + drift_x, bg_rect.top() + 35 + drift_y)
        glow1 = QRadialGradient(glow1_center, 175)
        glow1.setColorAt(0.0, QColor(37, 99, 235, 52))
        glow1.setColorAt(0.6, QColor(29, 78, 216, 20))
        glow1.setColorAt(1.0, QColor(235, 240, 247, 0))
        painter.setBrush(QBrush(glow1))
        painter.drawEllipse(glow1_center, 175, 175)

        glow2_center = QPointF(bg_rect.left() + 55 - drift_x, bg_rect.bottom() - 30 - drift_y)
        glow2 = QRadialGradient(glow2_center, 160)
        glow2.setColorAt(0.0, QColor(14, 165, 233, 40))
        glow2.setColorAt(1.0, QColor(213, 223, 236, 0))
        painter.setBrush(QBrush(glow2))
        painter.drawEllipse(glow2_center, 160, 160)
        painter.restore()

        # Crisp hairline border and inner porcelain specular highlight
        border_grad = QLinearGradient(bg_rect.topLeft(), bg_rect.bottomLeft())
        border_grad.setColorAt(0.0, QColor(15, 23, 42, 42))
        border_grad.setColorAt(1.0, QColor(15, 23, 42, 58))
        painter.setPen(QPen(QBrush(border_grad), 1.15))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(bg_rect.adjusted(0.55, 0.55, -0.55, -0.55), 22, 22)

        painter.setPen(QPen(QColor(255, 255, 255, 140), 1.0))
        painter.drawRoundedRect(bg_rect.adjusted(1.5, 1.5, -1.5, -1.5), 21, 21)

    def _draw_logo(self, painter: QPainter) -> None:
        """Draw the centered brand wordmark with a soft porcelain blue halo."""
        if self.logo.isNull():
            return
        logo_x = int((self.width() - self.logo.width()) / 2)
        logo_y = 74

        halo_center = QPointF(self.width() / 2.0, logo_y + self.logo.height() / 2.0)
        halo = QRadialGradient(halo_center, 110)
        halo.setColorAt(0.0, QColor(37, 99, 235, 28))
        halo.setColorAt(1.0, QColor(37, 99, 235, 0))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QBrush(halo))
        painter.drawEllipse(halo_center, 110, 110)

        painter.drawPixmap(logo_x, logo_y, self.logo)

    def _draw_progress_and_status(self, painter: QPainter) -> None:
        """Draw the 4px porcelain progress track, brand-blue comet beam, and status text."""
        progress_width = 190
        progress_height = 4
        progress_x = (self.width() - progress_width) / 2.0
        progress_y = 202.0

        track_rect = QRectF(progress_x, progress_y, progress_width, progress_height)
        painter.setBrush(QColor(15, 23, 42, 38))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawRoundedRect(track_rect, 2.0, 2.0)

        comet_length = 64.0
        light_center = progress_x + progress_width * self.light_position

        track_clip = QPainterPath()
        track_clip.addRoundedRect(track_rect, 2.0, 2.0)
        painter.save()
        painter.setClipPath(track_clip)

        tail_grad = QLinearGradient(light_center - comet_length, 0, light_center, 0)
        tail_grad.setColorAt(0.0, QColor(29, 78, 216, 0))
        tail_grad.setColorAt(0.55, QColor(37, 99, 235, 210))
        tail_grad.setColorAt(1.0, QColor(self.PALETTE["accent"]))
        painter.setBrush(QBrush(tail_grad))
        painter.drawRoundedRect(
            QRectF(light_center - comet_length, progress_y, comet_length, progress_height), 2.0, 2.0
        )

        head_w = 18.0
        head_grad = QLinearGradient(light_center - head_w / 2.0, 0, light_center + head_w / 2.0, 0)
        head_grad.setColorAt(0.0, QColor(29, 78, 216, 190))
        head_grad.setColorAt(0.5, QColor(self.PALETTE["comet_head"]))
        head_grad.setColorAt(1.0, QColor(29, 78, 216, 190))
        painter.setBrush(QBrush(head_grad))
        painter.drawRoundedRect(
            QRectF(light_center - head_w / 2.0, progress_y, head_w, progress_height), 2.0, 2.0
        )
        painter.restore()

        painter.setPen(QColor(self.PALETTE["status_text"]))
        painter.setFont(QFont("Segoe UI Variable", 9, QFont.Weight.Normal))
        text_rect = QRectF(0, 218, self.width(), 24)
        painter.drawText(text_rect, Qt.AlignmentFlag.AlignCenter, self._status_text)

    def paintEvent(self, event):
        """Draw the Cool Porcelain light splash card with soft ambient glows and comet progress."""
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)

        bg_rect = QRectF(self.rect().adjusted(20, 20, -20, -20))
        self._draw_card_surface(painter, bg_rect)
        self._draw_logo(painter)
        self._draw_progress_and_status(painter)

    def closeEvent(self, event):
        """Clean up timers when closing."""
        self.light_timer.stop()
        self.gradient_timer.stop()
        if hasattr(self, 'fade_timer'):
            self.fade_timer.stop()
        super().closeEvent(event)
