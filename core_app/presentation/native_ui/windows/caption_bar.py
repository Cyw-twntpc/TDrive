"""Custom frameless window caption bar and window state buttons."""

from PySide6.QtCore import QPointF, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPen
from PySide6.QtWidgets import QHBoxLayout, QLabel, QMainWindow, QPushButton, QWidget

from core_app.core.settings_manager import get_localized_text
from core_app.core.utils import get_resource_path


class _CaptionButton(QPushButton):
    """DPI-sharp custom painted window caption button (minimize, maximize/restore, close)."""

    def __init__(self, kind: str, parent=None):
        super().__init__(parent)
        self.kind = kind
        self._maximized = False
        self._hovered = False
        self._pressed = False
        self._fg_color = QColor("#0F172A")
        self._hover_bg = QColor(15, 23, 42, 18)
        self.setFixedSize(46, 36)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setCursor(Qt.CursorShape.ArrowCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)

    def set_maximized(self, maximized: bool) -> None:
        self._maximized = bool(maximized)
        self.update()

    def set_palette_colors(self, fg_color: QColor, hover_bg: QColor) -> None:
        self._fg_color = fg_color
        self._hover_bg = hover_bg
        self.update()

    def enterEvent(self, event) -> None:
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self._hovered = False
        self._pressed = False
        self.update()
        super().leaveEvent(event)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._pressed = True
            self.update()
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        self._pressed = False
        self.update()
        super().mouseReleaseEvent(event)

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        if self.kind == "close" and (self._hovered or self._pressed):
            bg = QColor("#BE123C") if self._pressed else QColor("#E11D48")
            painter.fillRect(self.rect(), bg)
            icon_color = QColor("#FFFFFF")
        elif self._hovered or self._pressed:
            bg = QColor(self._hover_bg)
            if self._pressed:
                bg.setAlpha(min(255, bg.alpha() + 14))
            painter.fillRect(self.rect(), bg)
            icon_color = self._fg_color
        else:
            icon_color = self._fg_color

        pen = QPen(icon_color, 1.15)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.MiterJoin)
        painter.setPen(pen)

        cx = self.width() / 2.0
        cy = self.height() / 2.0

        if self.kind == "minimize":
            painter.drawLine(QPointF(cx - 5.0, cy), QPointF(cx + 5.0, cy))
        elif self.kind == "maximize":
            if self._maximized:
                back = QRectF(cx - 3.0, cy - 5.0, 7.5, 7.5)
                front = QRectF(cx - 5.0, cy - 3.0, 7.5, 7.5)
                painter.drawLine(QPointF(back.left() + 2.0, back.top()), QPointF(back.right(), back.top()))
                painter.drawLine(QPointF(back.right(), back.top()), QPointF(back.right(), back.bottom() - 2.0))
                painter.drawRect(front)
            else:
                painter.drawRect(QRectF(cx - 4.5, cy - 4.5, 9.0, 9.0))
        elif self.kind == "close":
            painter.drawLine(QPointF(cx - 4.5, cy - 4.5), QPointF(cx + 4.5, cy + 4.5))
            painter.drawLine(QPointF(cx + 4.5, cy - 4.5), QPointF(cx - 4.5, cy + 4.5))


class CustomTitleBar(QWidget):
    """Native-style frameless window title bar with drag move, double-click zoom, and theme sync."""

    def __init__(self, parent_window: QMainWindow):
        super().__init__(parent_window)
        self._window = parent_window
        self.setObjectName("CustomTitleBar")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setFixedHeight(36)
        self._bg_color = QColor("#F3F5F9")
        self._border_color = QColor(15, 23, 42, 16)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 0, 0, 0)
        layout.setSpacing(8)

        self.icon_label = QLabel()
        icon_pixmap = QIcon(str(get_resource_path("web/icon.ico"))).pixmap(QSize(16, 16))
        self.icon_label.setPixmap(icon_pixmap)
        self.icon_label.setFixedSize(16, 16)
        self.icon_label.setStyleSheet("background: transparent; border: none;")
        self.icon_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

        from core_app.core.test_mode import is_test_mode_enabled

        self.title_label = QLabel("TDrive [TEST MODE]" if is_test_mode_enabled() else "TDrive")
        self.title_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

        layout.addWidget(self.icon_label)
        layout.addWidget(self.title_label)
        layout.addStretch(1)

        self.min_btn = _CaptionButton("minimize", self)
        self.min_btn.setToolTip(get_localized_text("window.minimize", "Minimize"))
        self.min_btn.clicked.connect(self._window.showMinimized)

        self.max_btn = _CaptionButton("maximize", self)
        self.max_btn.setToolTip(get_localized_text("window.maximize", "Maximize"))
        self.max_btn.clicked.connect(self._toggle_maximize)

        self.close_btn = _CaptionButton("close", self)
        self.close_btn.setToolTip(get_localized_text("window.close", "Close"))
        self.close_btn.clicked.connect(self._window.close)

        layout.addWidget(self.min_btn)
        layout.addWidget(self.max_btn)
        layout.addWidget(self.close_btn)

        self.apply_theme("light")

    def _toggle_maximize(self) -> None:
        if self._window.isMaximized():
            self._window.showNormal()
        else:
            self._window.showMaximized()

    def set_maximized(self, maximized: bool) -> None:
        self.max_btn.set_maximized(maximized)
        if maximized:
            self.max_btn.setToolTip(get_localized_text("window.restore", "Restore"))
        else:
            self.max_btn.setToolTip(get_localized_text("window.maximize", "Maximize"))

    def apply_theme(self, theme: str) -> None:
        is_dark = theme == "dark"
        bg = "#15181F" if is_dark else "#F3F5F9"
        fg = "#C6CDD8" if is_dark else "#0F172A"
        border = "rgba(210, 220, 238, 0.08)" if is_dark else "rgba(15, 23, 42, 0.06)"
        hover_bg = QColor(210, 220, 238, 20) if is_dark else QColor(15, 23, 42, 18)

        self._bg_color = QColor(bg)
        self._border_color = QColor(210, 220, 238, 22) if is_dark else QColor(15, 23, 42, 16)

        self.setStyleSheet(
            f"#CustomTitleBar {{ background-color: {bg}; border: none; border-bottom: 1px solid {border}; }}"
        )
        self.icon_label.setStyleSheet("background: transparent; border: none;")
        self.title_label.setStyleSheet(
            f"color: {fg}; font-size: 12.5px; font-weight: 600; background: transparent; border: none;"
        )
        fg_color = QColor(fg)
        self.min_btn.set_palette_colors(fg_color, hover_bg)
        self.max_btn.set_palette_colors(fg_color, hover_bg)
        self.close_btn.set_palette_colors(fg_color, hover_bg)
        self.update()

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.fillRect(self.rect(), self._bg_color)
        painter.fillRect(0, self.height() - 1, self.width(), 1, self._border_color)

    def mousePressEvent(self, event) -> None:
        if not getattr(self._window, "_win32_frameless_applied", False) and event.button() == Qt.MouseButton.LeftButton:
            handle = self._window.windowHandle()
            if handle is not None:
                handle.startSystemMove()
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:
        if not getattr(self._window, "_win32_frameless_applied", False) and event.button() == Qt.MouseButton.LeftButton:
            self._toggle_maximize()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)
