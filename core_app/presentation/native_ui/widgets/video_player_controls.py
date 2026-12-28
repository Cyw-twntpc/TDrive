"""Custom cinema overlays, sliders, control bar builders, and track/speed menus."""

import logging
import sys
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import (
    QEasingCurve,
    QParallelAnimationGroup,
    QPauseAnimation,
    QPoint,
    QPointF,
    QPropertyAnimation,
    QRectF,
    QSequentialAnimationGroup,
    QSize,
    Qt,
    QTimer,
    QVariantAnimation,
)
from PySide6.QtGui import (
    QAction,
    QColor,
    QConicalGradient,
    QLinearGradient,
    QPainter,
    QPen,
)
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QSizePolicy,
    QSlider,
    QToolTip as _QtToolTip,
    QVBoxLayout,
    QWidget,
)

from core_app.core.settings_manager import get_localized_text
from core_app.presentation.native_ui.widgets.video_player_icons import (
    _PlayPauseGlyph,
    _VectorIconButton,
    _render_player_icon,
)
from core_app.presentation.native_ui.widgets.video_player_theme import (
    build_player_button_styles,
    build_player_menu_stylesheet,
    get_video_player_palette,
    normalize_player_theme,
)

logger = logging.getLogger(__name__)

PLAYBACK_SPEED_PRESETS = (0.5, 0.75, 1.0, 1.25, 1.5, 2.0)


def _resolve_tooltip():
    mod = sys.modules.get("core_app.presentation.native_ui.widgets.video_player_widget")
    if mod is not None and hasattr(mod, "QToolTip"):
        return mod.QToolTip
    return _QtToolTip


def _resolve_qmenu():
    """Resolve QMenu through video_player_widget so tests can patch it."""
    mod = sys.modules.get("core_app.presentation.native_ui.widgets.video_player_widget")
    if mod is not None and hasattr(mod, "QMenu"):
        return mod.QMenu
    return QMenu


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
        self._theme = "dark"
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setStyleSheet("QSlider { background: transparent; border: none; }")
        self.setFixedHeight(22)

    def apply_theme(self, theme: str) -> None:
        """Update cached slider theme name and trigger a repaint."""
        self._theme = normalize_player_theme(theme)
        self.update()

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

        pal = get_video_player_palette(getattr(self, "_theme", "dark"))

        # Base translucent pill track
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(pal["slider_track_hover"] if expanded else pal["slider_track"])
        painter.drawRoundedRect(QRectF(left, cy - radius, track_w, th), radius, radius)

        # Ambient glow + gradient progress fill
        fill_w = max(0.0, fill_x - left)
        if fill_w > 0.5:
            if expanded:
                glow_h = th + 5.0
                painter.setBrush(pal["slider_glow"])
                painter.drawRoundedRect(
                    QRectF(left - 1.0, cy - glow_h / 2.0, fill_w + 2.0, glow_h),
                    glow_h / 2.0,
                    glow_h / 2.0,
                )
            grad = QLinearGradient(left, cy, right, cy)
            grad.setColorAt(0.0, pal["slider_fill_0"])
            grad.setColorAt(1.0, pal["slider_fill_1"])
            painter.setBrush(grad)
            painter.drawRoundedRect(QRectF(left, cy - radius, fill_w, th), radius, radius)

        # Soft circular drop shadow behind the thumb
        painter.setBrush(QColor(0, 0, 0, 96 if pal["is_dark"] else 54))
        painter.drawEllipse(QPointF(fill_x, cy + 1.0), tr + 1.4, tr + 1.4)

        # Subtle luminous halo when hovered/dragging
        if expanded:
            painter.setBrush(pal["slider_halo"])
            painter.drawEllipse(QPointF(fill_x, cy), tr + 2.6, tr + 2.6)

        # Pure white circular thumb
        painter.setBrush(pal["slider_thumb"])
        painter.setPen(QPen(pal["slider_thumb_border_hover"] if expanded else pal["slider_thumb_border"], 1.25))
        painter.drawEllipse(QPointF(fill_x, cy), tr, tr)
        painter.end()


class _CinemaTopBar(QWidget):
    """Full-width gradient scrim header hosted in an owned translucent Tool overlay window."""

    def __init__(self, target_widget: QWidget | None = None):
        parent_win = target_widget.window() if target_widget is not None else None
        super().__init__(parent_win)
        self.target_widget = target_widget
        self._theme = "dark"
        self.setObjectName("CinemaTopBar")
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.Tool)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)

    def apply_theme(self, theme: str) -> None:
        """Update top bar scrim theme and repaint."""
        self._theme = normalize_player_theme(theme)
        self.update()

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
        pal = get_video_player_palette(getattr(self, "_theme", "dark"))
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        grad = QLinearGradient(0.0, 0.0, 0.0, float(self.height()))
        grad.setColorAt(0.0, pal["top_scrim_0"])
        grad.setColorAt(0.55, pal["top_scrim_1"])
        grad.setColorAt(1.0, pal["top_scrim_2"])
        painter.fillRect(self.rect(), grad)
        painter.end()


class _CinemaBottomCapsule(QFrame):
    """Compact centered frosted-glass capsule (IINA / macOS HUD style) with layered depth."""

    _SHADOW_PAD = 8

    def __init__(self, parent=None):
        super().__init__(parent)
        self._theme = "dark"
        self.setObjectName("CinemaBottomCapsule")
        self.setStyleSheet("#CinemaBottomCapsule { background: transparent; border: none; }")

    def apply_theme(self, theme: str) -> None:
        """Update frosted capsule theme and repaint."""
        self._theme = normalize_player_theme(theme)
        self.update()

    def paintEvent(self, event):
        pal = get_video_player_palette(getattr(self, "_theme", "dark"))
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        pad = float(self._SHADOW_PAD)
        card = QRectF(pad, pad - 2.0, max(1.0, self.width() - 2.0 * pad), max(1.0, self.height() - 2.0 * pad))
        radius = 18.0

        sr, sg, sb = pal["capsule_shadow_rgb"]
        # Layered soft ambient elevation shadow
        painter.setPen(Qt.PenStyle.NoPen)
        for spread, dy, alpha in ((6.0, 4.0, 26), (3.5, 2.5, 42), (1.5, 1.0, 62)):
            shadow_rect = card.adjusted(-spread, -spread + dy, spread, spread + dy)
            painter.setBrush(QColor(sr, sg, sb, alpha if pal["is_dark"] else max(12, alpha // 2)))
            painter.drawRoundedRect(shadow_rect, radius + spread * 0.5, radius + spread * 0.5)

        # Frosted glass fill with subtle vertical luminance shift
        bg_grad = QLinearGradient(card.left(), card.top(), card.left(), card.bottom())
        bg_grad.setColorAt(0.0, pal["capsule_bg_0"])
        bg_grad.setColorAt(0.5, pal["capsule_bg_1"])
        bg_grad.setColorAt(1.0, pal["capsule_bg_2"])
        painter.setBrush(bg_grad)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawRoundedRect(card, radius, radius)

        # Delicate top-lit specular border gradient
        rim_grad = QLinearGradient(card.left(), card.top(), card.left(), card.bottom())
        rim_grad.setColorAt(0.0, pal["capsule_rim_0"])
        rim_grad.setColorAt(0.45, pal["capsule_rim_1"])
        rim_grad.setColorAt(1.0, pal["capsule_rim_2"])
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
        self._theme = "dark"
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.Tool)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.apply_theme("dark")

    def apply_theme(self, theme: str) -> None:
        """Update seek preview pill colors for the active theme."""
        pal = get_video_player_palette(theme)
        self._theme = pal["name"]
        self.setStyleSheet(
            f"QLabel {{ background: transparent; border: none; color: {pal['time_pill_fg']}; "
            "font-family: 'Segoe UI Variable', 'Microsoft JhengHei UI', 'Segoe UI', sans-serif; "
            "font-size: 12px; font-weight: 600; padding: 4px 9px; }"
        )
        self.update()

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
        pal = get_video_player_palette(getattr(self, "_theme", "dark"))
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(0.5, 0.5, max(1.0, self.width() - 1.0), max(1.0, self.height() - 1.0))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(pal["time_pill_bg"])
        painter.drawRoundedRect(rect, 6.0, 6.0)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(pal["time_pill_border"], 1.0))
        painter.drawRoundedRect(rect, 6.0, 6.0)
        painter.end()
        super().paintEvent(event)


class LoadingSpinner(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.angle = 0
        self._theme = "dark"
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.rotate)
        self.timer.setInterval(16)
        self.setFixedSize(52, 52)

    def apply_theme(self, theme: str) -> None:
        """Update spinner palette theme and repaint."""
        self._theme = normalize_player_theme(theme)
        self.update()

    def rotate(self):
        self.angle = (self.angle + 6) % 360
        self.update()

    def paintEvent(self, event):
        pal = get_video_player_palette(getattr(self, "_theme", "dark"))
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        rect = QRectF(5.5, 5.5, 41.0, 41.0)
        pen_bg = QPen(pal["spinner_track"], 3.4)
        painter.setPen(pen_bg)
        painter.drawEllipse(rect)

        grad = QConicalGradient(rect.center(), float(-self.angle))
        grad.setColorAt(0.0, pal["spinner_head"])
        grad.setColorAt(0.32, pal["spinner_mid"])
        grad.setColorAt(1.0, pal["spinner_tail"])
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
        self._theme = "dark"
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
        layout.addWidget(self.label, 0, Qt.AlignmentFlag.AlignHCenter)
        self.apply_theme("dark")

    def apply_theme(self, theme: str) -> None:
        """Apply theme palette to the loading overlay and spinner."""
        pal = get_video_player_palette(theme)
        self._theme = pal["name"]
        self.spinner.apply_theme(self._theme)
        self.label.setStyleSheet(
            f"color: {pal['loading_fg']}; font-family: 'Segoe UI Variable', 'Microsoft JhengHei UI', 'Segoe UI', sans-serif; "
            "font-weight: 600; font-size: 12.5px; letter-spacing: 0.3px; background: transparent; border: none;"
        )
        self.update()

    def paintEvent(self, event):
        pal = get_video_player_palette(getattr(self, "_theme", "dark"))
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(4.0, 4.0, self.width() - 8.0, self.height() - 8.0)
        bg_grad = QLinearGradient(rect.left(), rect.top(), rect.left(), rect.bottom())
        bg_grad.setColorAt(0.0, pal["overlay_bg_0"])
        bg_grad.setColorAt(1.0, pal["overlay_bg_1"])
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(bg_grad)
        painter.drawRoundedRect(rect, 18.0, 18.0)

        rim = QLinearGradient(rect.left(), rect.top(), rect.left(), rect.bottom())
        rim.setColorAt(0.0, pal["overlay_rim_0"])
        rim.setColorAt(1.0, pal["overlay_rim_1"])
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
        self._theme = "dark"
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

    def apply_theme(self, theme: str) -> None:
        """Apply active theme palette to the state pulse overlay."""
        self._theme = normalize_player_theme(theme)
        self.glyph.apply_theme(self._theme)
        self.update()

    def paintEvent(self, event):
        pal = get_video_player_palette(getattr(self, "_theme", "dark"))
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(4.0, 4.0, self.width() - 8.0, self.height() - 8.0)
        bg_grad = QLinearGradient(rect.left(), rect.top(), rect.left(), rect.bottom())
        bg_grad.setColorAt(0.0, pal["overlay_bg_0"])
        bg_grad.setColorAt(1.0, pal["overlay_bg_1"])
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(bg_grad)
        painter.drawEllipse(rect)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(pal["overlay_rim_0"], 1.0))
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


class _CollapseHandleOverlay(QWidget):
    """Floating bottom-center pill shown on hover while controls are manually lock-hidden."""

    def __init__(self, target_widget: QWidget | None = None, on_expand=None):
        parent_win = target_widget.window() if target_widget is not None else None
        super().__init__(parent_win)
        self.target_widget = target_widget
        self._theme = "dark"
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.Tool)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(10, 4, 10, 4)
        layout.setSpacing(4)

        self.expand_button = QPushButton(
            get_localized_text("native.video_expand_controls", "Expand Controls")
        )
        self.expand_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.expand_button.setIconSize(QSize(13, 13))
        if callable(on_expand):
            self.expand_button.clicked.connect(lambda _checked=False: on_expand())
        layout.addWidget(self.expand_button)
        self.apply_theme("dark")

    def rebind_owner(self, owner_win: QWidget | None) -> None:
        """Reattach the overlay Tool window to the active top-level owner window."""
        if owner_win is None or self.parentWidget() is owner_win:
            return
        was_visible = self.isVisible()
        self.setParent(owner_win, self.windowFlags())
        if was_visible:
            self.show()

    def apply_theme(self, theme: str) -> None:
        """Style the expand handle pill to match the active theme."""
        pal = get_video_player_palette(theme)
        self._theme = pal["name"]
        styles = build_player_button_styles(self._theme)
        self.expand_button.setStyleSheet(styles["collapse_handle_btn"])
        self.expand_button.setIcon(_render_player_icon("chevron_up", 13, pal["icon_color"]))
        self.adjustSize()
        self.update()

    def retranslate_ui(self) -> None:
        """Refresh localized expand handle text."""
        self.expand_button.setText(
            get_localized_text("native.video_expand_controls", "Expand Controls")
        )
        self.expand_button.setToolTip(
            get_localized_text("native.video_expand_controls_tip", "Expand Controls (H)")
        )
        self.adjustSize()
        self.update_position()

    def update_position(self) -> None:
        """Anchor the pill centered near the bottom edge of target_widget."""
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
        self.adjustSize()
        origin = self.target_widget.mapToGlobal(QPoint(0, 0))
        x = origin.x() + max(0, (self.target_widget.width() - self.width()) // 2)
        y = origin.y() + max(0, self.target_widget.height() - self.height() - 16)
        self.move(x, y)

    def paintEvent(self, event):
        pal = get_video_player_palette(getattr(self, "_theme", "dark"))
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(0.5, 0.5, max(1.0, self.width() - 1.0), max(1.0, self.height() - 1.0))
        radius = rect.height() / 2.0
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(pal["handle_bg"])
        painter.drawRoundedRect(rect, radius, radius)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(pal["handle_border"], 1.0))
        painter.drawRoundedRect(rect, radius, radius)
        painter.end()


class _PlayerOsdOverlay(QLabel):
    """Non-interactive floating top-center OSD pill for brief player status feedback."""

    def __init__(self, target_widget: QWidget | None = None):
        parent_win = target_widget.window() if target_widget is not None else None
        super().__init__(parent_win)
        self.target_widget = target_widget
        self._theme = "dark"
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.Tool)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self._hide_timer = QTimer(self)
        self._hide_timer.setSingleShot(True)
        self._hide_timer.timeout.connect(self._start_fade_out)

        self._fade_anim = QPropertyAnimation(self, b"windowOpacity", self)
        self._fade_anim.setDuration(240)
        self._fade_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._fade_anim.finished.connect(self._on_fade_finished)
        self._fading_out = False
        self.apply_theme("dark")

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

    def apply_theme(self, theme: str) -> None:
        """Apply theme colors to the OSD pill."""
        pal = get_video_player_palette(theme)
        self._theme = pal["name"]
        self.setStyleSheet(
            f"QLabel {{ background: transparent; border: none; color: {pal['osd_fg']}; "
            "font-family: 'Segoe UI Variable', 'Microsoft JhengHei UI', 'Segoe UI', sans-serif; "
            "font-size: 12.5px; font-weight: 600; padding: 7px 15px; }"
        )
        self.update()

    def update_position(self) -> None:
        """Position the OSD pill near the top center of target_widget."""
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
        self.adjustSize()
        origin = self.target_widget.mapToGlobal(QPoint(0, 0))
        x = origin.x() + max(0, (self.target_widget.width() - self.width()) // 2)
        y = origin.y() + 62
        self.move(x, y)

    def show_message(self, text: str, duration_ms: int = 2200) -> None:
        """Display a brief OSD message if the target surface is visible and active."""
        if not text or self.target_widget is None:
            return
        win = self.target_widget.window()
        if (
            not self.target_widget.isVisible()
            or win is None
            or not win.isVisible()
            or win.isMinimized()
        ):
            return
        self._fading_out = False
        self._fade_anim.stop()
        self.setText(str(text))
        self.adjustSize()
        self.update_position()
        self.setWindowOpacity(1.0)
        self.show()
        self.raise_()
        self._hide_timer.start(max(400, int(duration_ms)))

    def _start_fade_out(self) -> None:
        if not self.isVisible():
            return
        self._fading_out = True
        self._fade_anim.stop()
        self._fade_anim.setStartValue(float(self.windowOpacity()))
        self._fade_anim.setEndValue(0.0)
        self._fade_anim.start()

    def _on_fade_finished(self) -> None:
        if self._fading_out:
            self._fading_out = False
            self.hide()

    def paintEvent(self, event):
        pal = get_video_player_palette(getattr(self, "_theme", "dark"))
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(0.5, 0.5, max(1.0, self.width() - 1.0), max(1.0, self.height() - 1.0))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(pal["osd_bg"])
        painter.drawRoundedRect(rect, 14.0, 14.0)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(pal["osd_border"], 1.0))
        painter.drawRoundedRect(rect, 14.0, 14.0)
        painter.end()
        super().paintEvent(event)



class VideoPlayerControlsMixin:
    """Control bar construction, track/speed/context menus, and OSD helpers."""

    if TYPE_CHECKING:
        _commit_pending_seek: Any
        _handle_user_close: Any
        _target_volume: int
        handle_time_drag: Any
        handle_volume_drag: Any
        import_cloud_subtitle: Any
        import_local_subtitle: Any
        is_muted: bool
        select_audio_track: Any
        select_subtitle_track: Any
        toggle_controls_collapsed: Any
        toggle_fullscreen: Any
        toggle_mute: Any
        toggle_play: Any
        video_frame: Any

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
        self._transport_divider = divider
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
        self.subtitle_track_button.setToolTip(get_localized_text("native.video_subtitle_track", "Subtitles"))
        self.subtitle_track_button.setFixedSize(30, 30)
        self.subtitle_track_button.setStyleSheet(icon_btn_style)
        self.subtitle_track_button.clicked.connect(self._show_subtitle_track_menu)
        transport_row.addWidget(self.subtitle_track_button)

        self.collapse_button = _VectorIconButton("chevron_down", size=16, color="#DCE4F0")
        self.collapse_button.setToolTip(get_localized_text("native.video_collapse_controls", "Hide Controls (H)"))
        self.collapse_button.setFixedSize(30, 30)
        self.collapse_button.setStyleSheet(icon_btn_style)
        self.collapse_button.clicked.connect(self.toggle_controls_collapsed)
        transport_row.addWidget(self.collapse_button)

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
        """Update Audio track button visibility; keep Subtitle button always visible for external imports."""
        player = getattr(self, "player", None)
        if hasattr(self, "subtitle_track_button") and self.subtitle_track_button is not None:
            self.subtitle_track_button.setVisible(True)
        if not player:
            return
        try:
            audio_tracks = self._decode_track_descriptions(player.audio_get_track_description())
            active_audio = [t for t in audio_tracks if t[0] >= 0]
            self.audio_track_button.setVisible(len(active_audio) > 1)
        except Exception:
            self.audio_track_button.hide()

    def _build_track_menu(self, tracks: list[tuple[int, str]], current_id: int, on_select) -> QMenu:
        parent_host = getattr(self, "bottom_bar", None) or self
        menu = _resolve_qmenu()(parent_host)
        menu.setStyleSheet(build_player_menu_stylesheet(getattr(self, "_theme", "dark")))
        for tid, label in tracks:
            act = QAction(label, menu)
            act.setCheckable(True)
            act.setChecked(tid == current_id)
            act.triggered.connect(lambda _checked=False, selected_id=tid: on_select(selected_id))
            menu.addAction(act)
        return menu

    def _show_osd(self, text: str, duration_ms: int = 2200) -> None:
        """Display a brief non-interactive OSD notification pill over the video frame."""
        osd = getattr(self, "osd_overlay", None)
        if osd is not None and hasattr(osd, "show_message"):
            try:
                osd.show_message(text, duration_ms=duration_ms)
            except RuntimeError:
                pass

    def _populate_subtitle_menu(self, menu: QMenu) -> None:
        """Populate a QMenu with local/cloud subtitle import actions and active VLC SPU tracks."""
        local_act = QAction(
            get_localized_text("native.video_import_local_sub", "Import Local Subtitle..."),
            menu,
        )
        local_act.triggered.connect(lambda _checked=False: self.import_local_subtitle())
        menu.addAction(local_act)

        if callable(getattr(self, "_cloud_subtitle_list_cb", None)):
            cloud_act = QAction(
                get_localized_text("native.video_import_cloud_sub", "Import Cloud Subtitle..."),
                menu,
            )
            cloud_act.triggered.connect(lambda _checked=False: self.import_cloud_subtitle())
            menu.addAction(cloud_act)

        menu.addSeparator()
        player = getattr(self, "player", None)
        tracks: list[tuple[int, str]] = []
        current = -1
        if player is not None:
            try:
                tracks = self._decode_track_descriptions(player.video_get_spu_description())
                current = int(player.video_get_spu()) if hasattr(player, "video_get_spu") else -1
            except Exception:
                tracks = []
        if not tracks:
            empty_act = QAction(
                get_localized_text("native.video_no_subtitles", "No embedded subtitles"),
                menu,
            )
            empty_act.setEnabled(False)
            menu.addAction(empty_act)
            return
        for tid, label in tracks:
            act = QAction(label, menu)
            act.setCheckable(True)
            act.setChecked(tid == current)
            act.triggered.connect(
                lambda _checked=False, selected_id=tid: self.select_subtitle_track(selected_id)
            )
            menu.addAction(act)

    def _build_context_menu(self) -> QMenu:
        """Construct the right-click context menu for the video surface."""
        menu = _resolve_qmenu()(self)
        menu.setStyleSheet(build_player_menu_stylesheet(getattr(self, "_theme", "dark")))

        is_playing = bool(getattr(self, "is_playing", False))
        play_act = QAction(
            get_localized_text("native.video_pause", "Pause")
            if is_playing
            else get_localized_text("native.video_play", "Play"),
            menu,
        )
        play_act.triggered.connect(lambda _checked=False: self.toggle_play())
        menu.addAction(play_act)

        is_muted = bool(getattr(self, "is_muted", False))
        mute_act = QAction(
            get_localized_text("native.video_unmute", "Unmute")
            if is_muted
            else get_localized_text("native.video_mute", "Mute"),
            menu,
        )
        mute_act.triggered.connect(lambda _checked=False: self.toggle_mute())
        menu.addAction(mute_act)
        menu.addSeparator()

        speed_menu = menu.addMenu(get_localized_text("native.video_speed", "Playback Speed"))
        speed_menu.setStyleSheet(menu.styleSheet())
        current_rate = float(getattr(self, "_playback_rate", 1.0))
        for preset in PLAYBACK_SPEED_PRESETS:
            act = QAction(self._format_speed_label(preset), speed_menu)
            act.setCheckable(True)
            act.setChecked(abs(preset - current_rate) < 1e-6)
            act.triggered.connect(lambda _checked=False, value=preset: self.set_playback_rate(value))
            speed_menu.addAction(act)

        audio_menu = menu.addMenu(get_localized_text("native.video_audio_track", "Audio Track"))
        audio_menu.setStyleSheet(menu.styleSheet())
        player = getattr(self, "player", None)
        audio_tracks: list[tuple[int, str]] = []
        current_audio = -1
        if player is not None:
            try:
                audio_tracks = self._decode_track_descriptions(player.audio_get_track_description())
                current_audio = int(player.audio_get_track()) if hasattr(player, "audio_get_track") else -1
            except Exception:
                audio_tracks = []
        if not audio_tracks:
            no_audio = QAction(get_localized_text("native.video_no_audio_tracks", "No audio tracks"), audio_menu)
            no_audio.setEnabled(False)
            audio_menu.addAction(no_audio)
        else:
            for tid, label in audio_tracks:
                act = QAction(label, audio_menu)
                act.setCheckable(True)
                act.setChecked(tid == current_audio)
                act.triggered.connect(
                    lambda _checked=False, selected_id=tid: self.select_audio_track(selected_id)
                )
                audio_menu.addAction(act)

        sub_menu = menu.addMenu(get_localized_text("native.video_subtitle_track", "Subtitles"))
        sub_menu.setStyleSheet(menu.styleSheet())
        self._populate_subtitle_menu(sub_menu)

        menu.addSeparator()
        collapsed = bool(getattr(self, "_controls_collapsed", False))
        collapse_act = QAction(
            get_localized_text("native.video_expand_controls_tip", "Expand Controls (H)")
            if collapsed
            else get_localized_text("native.video_collapse_controls", "Hide Controls (H)"),
            menu,
        )
        collapse_act.triggered.connect(lambda _checked=False: self.toggle_controls_collapsed())
        menu.addAction(collapse_act)

        is_fs = bool(getattr(self, "_is_fullscreen", False))
        fs_act = QAction(
            get_localized_text("native.video_exit_fullscreen", "Exit Fullscreen")
            if is_fs
            else get_localized_text("native.video_fullscreen", "Fullscreen"),
            menu,
        )
        fs_act.triggered.connect(lambda _checked=False: self.toggle_fullscreen())
        menu.addAction(fs_act)

        menu.addSeparator()
        close_act = QAction(get_localized_text("native.video_back", "Back"), menu)
        close_act.triggered.connect(lambda _checked=False: self._handle_user_close())
        menu.addAction(close_act)
        return menu

    def _show_context_menu(self, global_pos: QPoint) -> None:
        """Open the right-click context menu while pinning overlays open."""
        if getattr(self, "_is_closed", False):
            return
        menu = self._build_context_menu()
        self._track_menu_open = True
        try:
            menu.exec(global_pos)
        finally:
            self._track_menu_open = False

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
        parent_host = getattr(self, "bottom_bar", None) or self
        menu = _resolve_qmenu()(parent_host)
        menu.setStyleSheet(build_player_menu_stylesheet(getattr(self, "_theme", "dark")))
        self._populate_subtitle_menu(menu)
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
        menu = _resolve_qmenu()(menu_parent)
        menu.setStyleSheet(build_player_menu_stylesheet(getattr(self, "_theme", "dark")))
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

