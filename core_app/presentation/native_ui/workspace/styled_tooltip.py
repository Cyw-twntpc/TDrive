"""Frontend-matched custom floating tooltip overlay replacing native Qt/OS QToolTip."""

import time
from typing import Optional

from PySide6.QtCore import QEvent, QObject, QPoint, QPointF, QRect, QRectF, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QFont, QFontMetrics, QGuiApplication, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QWidget


class _StyledTooltipBubble(QWidget):
    """Translucent rounded tooltip bubble with directional pointer matching web/css/components/_tooltips.css."""

    MAX_TEXT_WIDTH = 260
    PAD_X = 10
    PAD_Y = 6
    RADIUS = 8
    ARROW_SIZE = 5
    SHADOW_PAD = 6

    def __init__(self) -> None:
        super().__init__(
            None,
            Qt.WindowType.ToolTip
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowDoesNotAcceptFocus,
        )
        self.setObjectName("tdriveStyledTooltip")
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

        self._text = ""
        self._placement = "top"
        self._theme = "light"
        self._arrow_offset = 16
        self._bubble_rect = QRectF()
        self._font = QFont()
        self._font.setFamilies(["Segoe UI Variable", "Inter", "Noto Sans TC", "Microsoft JhengHei UI", "sans-serif"])
        self._font.setPixelSize(12)
        self._font.setWeight(QFont.Weight.Medium)

    def set_theme(self, theme: str) -> None:
        self._theme = "dark" if str(theme or "light").lower() == "dark" else "light"
        if self.isVisible():
            self.update()

    def measure_bubble_size(self, text: str) -> QSize:
        """Compute natural bubble content size (excluding outer shadow/arrow padding)."""
        fm = QFontMetrics(self._font)
        flags = Qt.TextFlag.TextWordWrap | Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        bounds = fm.boundingRect(QRect(0, 0, self.MAX_TEXT_WIDTH, 400), flags, text)
        width = max(24, min(self.MAX_TEXT_WIDTH, bounds.width()) + self.PAD_X * 2)
        height = max(22, bounds.height() + self.PAD_Y * 2)
        return QSize(width, height)

    def configure(self, text: str, placement: str, bubble_size: QSize, arrow_offset: int) -> QSize:
        """Configure bubble text, placement, and widget geometry size."""
        self._text = text
        self._placement = placement
        self._arrow_offset = arrow_offset
        pad = self.SHADOW_PAD
        total_w = bubble_size.width() + pad * 2
        total_h = bubble_size.height() + pad * 2
        self._bubble_rect = QRectF(float(pad), float(pad), float(bubble_size.width()), float(bubble_size.height()))
        self.resize(total_w, total_h)
        self.update()
        return QSize(total_w, total_h)

    def _build_bubble_with_arrow_path(self) -> QPainterPath:
        """Build a unified rounded rectangle + triangular pointer path pointing at the anchor."""
        rect = self._bubble_rect
        r = float(self.RADIUS)
        a = float(self.ARROW_SIZE)
        half_base = 5.0

        path = QPainterPath()
        x0, y0, x1, y1 = rect.left(), rect.top(), rect.right(), rect.bottom()

        if self._placement == "right":
            ay = max(y0 + r + half_base, min(y1 - r - half_base, y0 + self._arrow_offset))
            path.moveTo(x0 + r, y0)
            path.lineTo(x1 - r, y0)
            path.quadTo(x1, y0, x1, y0 + r)
            path.lineTo(x1, y1 - r)
            path.quadTo(x1, y1, x1 - r, y1)
            path.lineTo(x0 + r, y1)
            path.quadTo(x0, y1, x0, y1 - r)
            path.lineTo(x0, ay + half_base)
            path.lineTo(x0 - a, ay)
            path.lineTo(x0, ay - half_base)
            path.lineTo(x0, y0 + r)
            path.quadTo(x0, y0, x0 + r, y0)
        elif self._placement == "left":
            ay = max(y0 + r + half_base, min(y1 - r - half_base, y0 + self._arrow_offset))
            path.moveTo(x0 + r, y0)
            path.lineTo(x1 - r, y0)
            path.quadTo(x1, y0, x1, y0 + r)
            path.lineTo(x1, ay - half_base)
            path.lineTo(x1 + a, ay)
            path.lineTo(x1, ay + half_base)
            path.lineTo(x1, y1 - r)
            path.quadTo(x1, y1, x1 - r, y1)
            path.lineTo(x0 + r, y1)
            path.quadTo(x0, y1, x0, y1 - r)
            path.lineTo(x0, y0 + r)
            path.quadTo(x0, y0, x0 + r, y0)
        elif self._placement == "bottom":
            ax = max(x0 + r + half_base, min(x1 - r - half_base, x0 + self._arrow_offset))
            path.moveTo(x0 + r, y0)
            path.lineTo(ax - half_base, y0)
            path.lineTo(ax, y0 - a)
            path.lineTo(ax + half_base, y0)
            path.lineTo(x1 - r, y0)
            path.quadTo(x1, y0, x1, y0 + r)
            path.lineTo(x1, y1 - r)
            path.quadTo(x1, y1, x1 - r, y1)
            path.lineTo(x0 + r, y1)
            path.quadTo(x0, y1, x0, y1 - r)
            path.lineTo(x0, y0 + r)
            path.quadTo(x0, y0, x0 + r, y0)
        else:
            ax = max(x0 + r + half_base, min(x1 - r - half_base, x0 + self._arrow_offset))
            path.moveTo(x0 + r, y0)
            path.lineTo(x1 - r, y0)
            path.quadTo(x1, y0, x1, y0 + r)
            path.lineTo(x1, y1 - r)
            path.quadTo(x1, y1, x1 - r, y1)
            path.lineTo(ax + half_base, y1)
            path.lineTo(ax, y1 + a)
            path.lineTo(ax - half_base, y1)
            path.lineTo(x0 + r, y1)
            path.quadTo(x0, y1, x0, y1 - r)
            path.lineTo(x0, y0 + r)
            path.quadTo(x0, y0, x0 + r, y0)

        path.closeSubpath()
        return path

    def paintEvent(self, _event) -> None:
        if not self._text:
            return
        is_dark = self._theme == "dark"
        if is_dark:
            bg = QColor(31, 36, 48, 247)
            border = QColor(210, 220, 238, 41)
            text_color = QColor("#C6CDD8")
            shadow_color = QColor(0, 0, 0, 52)
        else:
            bg = QColor(15, 23, 42, 240)
            border = QColor(255, 255, 255, 36)
            text_color = QColor("#F8FAFC")
            shadow_color = QColor(15, 23, 42, 32)

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)

        bubble_path = self._build_bubble_with_arrow_path()
        # Layered soft ambient shadow matching CSS box-shadow without QGraphicsDropShadowEffect GPU cost
        for dy, alpha_scale in ((3.0, 0.55), (1.5, 0.9)):
            sc = QColor(shadow_color)
            sc.setAlpha(int(shadow_color.alpha() * alpha_scale))
            painter.save()
            painter.translate(QPointF(0.0, dy))
            painter.fillPath(bubble_path, sc)
            painter.restore()

        painter.fillPath(bubble_path, bg)
        painter.setPen(QPen(border, 1.0))
        painter.drawPath(bubble_path)

        painter.setFont(self._font)
        painter.setPen(text_color)
        text_rect = self._bubble_rect.adjusted(self.PAD_X, self.PAD_Y, -self.PAD_X, -self.PAD_Y)
        flags = Qt.TextFlag.TextWordWrap | Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        painter.drawText(text_rect, flags, self._text)
        painter.end()


class StyledTooltipManager(QObject):
    """Singleton hover tooltip controller mirroring web/js/components/tooltip_manager.js."""

    SHOW_DELAY_MS = 260
    WARM_WINDOW_MS = 160
    GAP_PX = 9
    VIEWPORT_PAD_PX = 8

    _instance: Optional["StyledTooltipManager"] = None

    def __init__(self) -> None:
        super().__init__(None)
        self._bubble: Optional[_StyledTooltipBubble] = None
        self._active_target: Optional[QWidget] = None
        self._pending_target: Optional[QWidget] = None
        self._last_hidden_monotonic = 0.0
        self._theme = "light"

        self._show_timer = QTimer(self)
        self._show_timer.setSingleShot(True)
        self._show_timer.timeout.connect(self._on_show_timeout)

    @classmethod
    def instance(cls) -> "StyledTooltipManager":
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    def _ensure_bubble(self) -> _StyledTooltipBubble:
        if self._bubble is None:
            self._bubble = _StyledTooltipBubble()
            self._bubble.set_theme(self._theme)
        return self._bubble

    def set_theme(self, theme: str) -> None:
        self._theme = "dark" if str(theme or "light").lower() == "dark" else "light"
        if self._bubble is not None:
            self._bubble.set_theme(self._theme)

    def is_visible(self) -> bool:
        return self._bubble is not None and self._bubble.isVisible()

    def current_text(self) -> str:
        return self._bubble._text if self._bubble is not None else ""

    def current_placement(self) -> str:
        return self._bubble._placement if self._bubble is not None else ""

    def set(self, widget: QWidget, text: str, placement: str = "top") -> None:
        """Bind a styled tooltip to widget while stripping any native QWidget.toolTip text."""
        if widget is None:
            return
        widget.setToolTip("")
        cleaned = str(text or "").strip()
        widget.setProperty("_tdrive_tooltip_text", cleaned)
        widget.setProperty("_tdrive_tooltip_pos", placement or "top")
        if not bool(widget.property("_tdrive_tooltip_installed")):
            widget.setProperty("_tdrive_tooltip_installed", True)
            widget.installEventFilter(self)

        if self._active_target is widget:
            if not cleaned or not widget.isVisible():
                self.hide_tooltip()
            else:
                self._reveal(widget, cleaned)

    def show_for(self, widget: Optional[QWidget], immediate: bool = False) -> None:
        """Schedule or immediately reveal the tooltip for widget."""
        if widget is None or not widget.isVisible():
            self.hide_tooltip()
            return
        if widget.toolTip():
            widget.setToolTip("")
        text = str(widget.property("_tdrive_tooltip_text") or "").strip()
        if not text:
            self.hide_tooltip()
            return

        self._show_timer.stop()
        warm = (time.monotonic() - self._last_hidden_monotonic) * 1000.0 <= self.WARM_WINDOW_MS
        if immediate or warm:
            self._reveal(widget, text)
            return

        self._pending_target = widget
        self._show_timer.start(self.SHOW_DELAY_MS)

    def hide_tooltip(self) -> None:
        """Cancel any pending hover timer and hide the bubble cleanly."""
        self._show_timer.stop()
        had_active = self._active_target is not None or self.is_visible()
        self._pending_target = None
        self._active_target = None
        if self._bubble is not None:
            self._bubble.hide()
        if had_active:
            self._last_hidden_monotonic = time.monotonic()

    def _on_show_timeout(self) -> None:
        target = self._pending_target
        self._pending_target = None
        if target is None or not target.isVisible():
            return
        text = str(target.property("_tdrive_tooltip_text") or "").strip()
        if text:
            self._reveal(target, text)

    def _get_bounds_rect(self, target: QWidget) -> QRect:
        """Return viewport bounds (top-level window rect if visible, else screen availableGeometry)."""
        win = target.window()
        if win is not None and win.isVisible():
            top_left = win.mapToGlobal(QPoint(0, 0))
            return QRect(top_left, win.size())
        center = target.mapToGlobal(target.rect().center())
        screen = QGuiApplication.screenAt(center) or QGuiApplication.primaryScreen()
        if screen is not None:
            return screen.availableGeometry()
        return QRect(0, 0, 1280, 720)

    def _reveal(self, target: QWidget, text: str) -> None:
        bubble = self._ensure_bubble()
        bubble.set_theme(self._theme)
        self._pending_target = None
        self._active_target = target

        placement = str(target.property("_tdrive_tooltip_pos") or "top").lower()
        if placement not in ("top", "bottom", "left", "right"):
            placement = "top"

        bubble_size = bubble.measure_bubble_size(text)
        tip_w, tip_h = bubble_size.width(), bubble_size.height()
        gap = self.GAP_PX
        pad = self.VIEWPORT_PAD_PX

        bounds = self._get_bounds_rect(target)
        t_tl = target.mapToGlobal(QPoint(0, 0))
        t_rect = QRect(t_tl, target.size())

        space_top = t_rect.top() - bounds.top() - pad
        space_bottom = bounds.bottom() - t_rect.bottom() - pad
        space_left = t_rect.left() - bounds.left() - pad
        space_right = bounds.right() - t_rect.right() - pad

        if placement == "top" and space_top < tip_h + gap and space_bottom >= space_top:
            placement = "bottom"
        elif placement == "bottom" and space_bottom < tip_h + gap and space_top >= space_bottom:
            placement = "top"
        elif placement == "left" and space_left < tip_w + gap and space_right >= space_left:
            placement = "right"
        elif placement == "right" and space_right < tip_w + gap and space_left >= space_right:
            placement = "left"

        cx = t_rect.center().x()
        cy = t_rect.center().y()
        if placement == "bottom":
            bx = cx - tip_w // 2
            by = t_rect.bottom() + 1 + gap
        elif placement == "left":
            bx = t_rect.left() - tip_w - gap
            by = cy - tip_h // 2
        elif placement == "right":
            bx = t_rect.right() + 1 + gap
            by = cy - tip_h // 2
        else:
            bx = cx - tip_w // 2
            by = t_rect.top() - tip_h - gap

        min_x = bounds.left() + pad
        max_x = max(min_x, bounds.right() - tip_w - pad + 1)
        min_y = bounds.top() + pad
        max_y = max(min_y, bounds.bottom() - tip_h - pad + 1)
        bx = max(min_x, min(max_x, bx))
        by = max(min_y, min(max_y, by))

        if placement in ("left", "right"):
            arrow_offset = max(12, min(max(12, tip_h - 12), cy - by))
        else:
            arrow_offset = max(12, min(max(12, tip_w - 12), cx - bx))

        bubble.configure(text, placement, bubble_size, arrow_offset)
        bubble.move(bx - bubble.SHADOW_PAD, by - bubble.SHADOW_PAD)
        bubble.show()
        bubble.raise_()

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if not isinstance(watched, QWidget):
            return False
        etype = event.type()
        if etype == QEvent.Type.ToolTip:
            event.accept()
            return True
        if etype == QEvent.Type.Enter:
            self.show_for(watched, immediate=False)
        elif etype in (
            QEvent.Type.Leave,
            QEvent.Type.MouseButtonPress,
            QEvent.Type.Hide,
            QEvent.Type.WindowDeactivate,
            QEvent.Type.Destroy,
        ):
            if watched is self._active_target or watched is self._pending_target or etype in (
                QEvent.Type.MouseButtonPress,
                QEvent.Type.WindowDeactivate,
            ):
                self.hide_tooltip()
        return False


def set_styled_tooltip(widget: QWidget, text: str, placement: str = "top") -> None:
    """Assign a custom frontend-styled floating tooltip and strip Qt's native toolTip."""
    StyledTooltipManager.instance().set(widget, text, placement=placement)
