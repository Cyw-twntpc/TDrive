"""DWM-shadow-free owned overlay window eliminating Page 1 and WebEngine GPU ghosts."""

import ctypes
import sys
from typing import Optional

from PySide6.QtCore import QPoint, QRectF, Qt
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import QApplication, QWidget

_DWMWA_NCRENDERING_POLICY = 2
_DWMNCRP_DISABLED = 1
_DWMWA_TRANSITIONS_FORCEDISABLED = 3
_DWMWA_WINDOW_CORNER_PREFERENCE = 33
_DWMWCP_DONOTROUND = 1

_dwmapi = None
if sys.platform == "win32":
    try:
        _dwmapi = ctypes.windll.dwmapi
    except Exception:
        _dwmapi = None


class WorkspaceTransitionVeil(QWidget):
    """Non-activating owned Tool overlay guaranteed to sit above Chromium's GPU child surface."""

    def __init__(self, target_widget: QWidget, parent_window: Optional[QWidget] = None):
        owner = parent_window or (target_widget.window() if target_widget is not None else None)
        super().__init__(owner)
        self._target_widget = target_widget
        self._parent_window = owner
        self._theme = "light"
        self._rail_pixmap: Optional[QPixmap] = None
        self._canvas_pixmap: Optional[QPixmap] = None
        self._cover_rail = False
        self._dwm_configured = False

        self.setObjectName("workspaceTransitionVeil")
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.Tool
            | Qt.WindowType.NoDropShadowWindowHint
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.hide()

    def _disable_dwm_effects(self) -> None:
        """Disable Windows 11 DWM drop shadows, rounded shadow masks, and show/hide transitions."""
        if self._dwm_configured or sys.platform != "win32" or _dwmapi is None:
            return
        if QApplication.platformName() != "windows":
            return
        try:
            hwnd = int(self.winId())
            if not hwnd:
                return
            for attr, val in (
                (_DWMWA_NCRENDERING_POLICY, _DWMNCRP_DISABLED),
                (_DWMWA_TRANSITIONS_FORCEDISABLED, 1),
                (_DWMWA_WINDOW_CORNER_PREFERENCE, _DWMWCP_DONOTROUND),
            ):
                c_val = ctypes.c_int(val)
                _dwmapi.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(c_val), ctypes.sizeof(c_val))
            self._dwm_configured = True
        except Exception:
            self._dwm_configured = True

    def current_opacity(self) -> float:
        """Return 1.0 while the opaque veil is visible, else 0.0 (never uses WS_EX_LAYERED)."""
        return 1.0 if self.isVisible() else 0.0

    def set_theme(self, theme: str) -> None:
        self._theme = "dark" if str(theme or "light").lower() == "dark" else "light"
        if self.isVisible():
            self.update()

    def sync_geometry(self) -> None:
        """Align veil geometry with stacked_widget (or canvas area alone when entering browser)."""
        target = self._target_widget
        win = self._parent_window or (target.window() if target is not None else None)
        if target is None or win is None or not win.isVisible() or win.isMinimized():
            if self.isVisible():
                self.cancel()
            return

        top_left = target.mapToGlobal(QPoint(0, 0))
        if self._cover_rail:
            self.setGeometry(top_left.x(), top_left.y(), max(0, target.width()), max(0, target.height()))
        else:
            x = top_left.x() + 56
            y = top_left.y() + 8
            w = max(0, target.width() - 64)
            h = max(0, target.height() - 16)
            self.setGeometry(x, y, w, h)

    def cover(
        self,
        theme: str,
        rail_pixmap: Optional[QPixmap] = None,
        canvas_pixmap: Optional[QPixmap] = None,
        initial_opacity: float = 1.0,
    ) -> bool:
        """Cover target region with a 100%-opaque freeze frame above WebEngine GPU surfaces."""
        _ = initial_opacity
        self.set_theme(theme)
        target = self._target_widget
        win = self._parent_window or (target.window() if target is not None else None)
        if target is None or win is None or not win.isVisible() or win.isMinimized():
            self._rail_pixmap = None
            self._canvas_pixmap = None
            return False

        self._rail_pixmap = rail_pixmap if (rail_pixmap is not None and not rail_pixmap.isNull()) else None
        self._canvas_pixmap = canvas_pixmap if (canvas_pixmap is not None and not canvas_pixmap.isNull()) else None
        self._cover_rail = self._rail_pixmap is not None or self._canvas_pixmap is not None
        self.sync_geometry()
        if self.width() <= 0 or self.height() <= 0:
            self._rail_pixmap = None
            self._canvas_pixmap = None
            return False

        # Never call setWindowOpacity on Windows Tool HWNDs so DWM never activates WS_EX_LAYERED shadows
        self._disable_dwm_effects()
        self.show()
        self.raise_()
        self.repaint()
        return True

    def fade_out(self, duration_ms: int = 0) -> None:
        """Drop the opaque freeze-frame shield immediately in 0ms without layered alpha fading."""
        _ = duration_ms
        self.cancel()

    def cancel(self) -> None:
        """Hide the freeze-frame veil immediately and release snapshot pixmaps."""
        self._rail_pixmap = None
        self._canvas_pixmap = None
        if self.isVisible():
            self.hide()

    def showEvent(self, event) -> None:
        self._disable_dwm_effects()
        super().showEvent(event)

    def paintEvent(self, _event) -> None:
        is_dark = self._theme == "dark"
        shell_bg = QColor("#15181F" if is_dark else "#F3F5F9")
        canvas_bg = QColor("#1C2029" if is_dark else "#FFFFFF")
        border_color = QColor(210, 220, 238, 21) if is_dark else QColor(15, 23, 42, 20)

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.fillRect(self.rect(), shell_bg)

        if self._cover_rail:
            if self._rail_pixmap is not None and not self._rail_pixmap.isNull():
                # Match WebBrowserWorkspace outer top margin (8px) so the left rail stays stationary
                painter.drawPixmap(0, 8, self._rail_pixmap)
            if self._canvas_pixmap is not None and not self._canvas_pixmap.isNull():
                # Draw real outgoing browser canvas pixels instead of a blank white/dark sheet
                painter.drawPixmap(56, 8, self._canvas_pixmap)
            else:
                canvas_w = max(0.0, float(self.width()) - 64.0)
                canvas_h = max(0.0, float(self.height()) - 16.0)
                if canvas_w > 4.0 and canvas_h > 4.0:
                    rect = QRectF(56.5, 8.5, canvas_w - 1.0, canvas_h - 1.0)
                    path = QPainterPath()
                    path.addRoundedRect(rect, 16.0, 16.0)
                    painter.fillPath(path, canvas_bg)
                    painter.setPen(QPen(border_color, 1.0))
                    painter.drawPath(path)
        else:
            # Entering Browser: opaque shell + canvas dissolve while the 56px rail stays untouched
            w = float(self.width())
            h = float(self.height())
            if w > 4.0 and h > 4.0:
                rect = QRectF(0.5, 0.5, w - 1.0, h - 1.0)
                path = QPainterPath()
                path.addRoundedRect(rect, 16.0, 16.0)
                painter.fillPath(path, canvas_bg)
                painter.setPen(QPen(border_color, 1.0))
                painter.drawPath(path)

        painter.end()
