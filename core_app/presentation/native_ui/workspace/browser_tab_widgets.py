"""Custom tab chip pill and isolated QWebEnginePage widgets for WebBrowserWorkspace."""

import json
import logging

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QFontMetrics
from PySide6.QtWebEngineCore import QWebEnginePage
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton

from core_app.core.settings_manager import get_localized_text
from core_app.presentation.native_ui.workspace.icons import get_svg_icon
from core_app.presentation.native_ui.workspace.isolated_profile import IsolatedBrowserContext
from core_app.presentation.native_ui.workspace.styled_tooltip import set_styled_tooltip

logger = logging.getLogger(__name__)


class _IsolatedWebPage(QWebEnginePage):
    """QWebEnginePage capturing target=_blank createWindow(), Content-Type sniff logs, and EME DRM logs."""

    new_window_requested = Signal(str)
    drm_detected = Signal(str)
    sniffed_media_detected = Signal(dict)

    def __init__(self, context: IsolatedBrowserContext, workspace, parent=None):
        super().__init__(context.profile, parent)
        self._context = context
        self._workspace = workspace
        self.settings().setAttribute(self.settings().WebAttribute.LocalContentCanAccessFileUrls, False)
        self.settings().setAttribute(self.settings().WebAttribute.LocalContentCanAccessRemoteUrls, False)
        self.settings().setAttribute(self.settings().WebAttribute.FullScreenSupportEnabled, True)

    def createWindow(self, _win_type):
        return self._workspace._create_tab_for_new_window()

    def javaScriptConsoleMessage(self, level, message: str, line_number: int, source_id: str) -> None:
        msg = str(message or "")
        if "[TDRIVE_DRM]" in msg:
            self.drm_detected.emit(msg)
        elif msg.startswith("[TDRIVE_SNIFF]"):
            raw_json = msg[len("[TDRIVE_SNIFF]"):].strip()
            try:
                payload = json.loads(raw_json)
                if isinstance(payload, dict) and payload.get("url"):
                    self.sniffed_media_detected.emit(payload)
            except (ValueError, TypeError):
                pass
            return
        # Skip super() to avoid printing noisy third-party page `js:` warnings directly to stderr
        logger.debug("Browser page console [%s] %s:%s: %s", level, source_id, line_number, msg)


class _BrowserTabChip(QFrame):
    """Frontend-styled browser tab pill replacing Qt's native Windows orange-close QTabBar."""

    clicked = Signal()
    close_clicked = Signal()

    def __init__(self, title: str, parent=None):
        super().__init__(parent)
        self.setObjectName("browserTabChip")
        self.setProperty("active", False)
        self.setFixedHeight(32)
        self.setMinimumWidth(110)
        self.setMaximumWidth(210)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(10, 0, 6, 0)
        layout.setSpacing(6)

        self._full_title = str(title or "")
        self._icon_lbl = QLabel(self)
        self._title_lbl = QLabel(self._full_title, self)
        self._title_lbl.setObjectName("browserTabChipLabel")
        self._title_lbl.setMinimumWidth(0)
        self._close_btn = QPushButton("", self)
        self._close_btn.setObjectName("browserTabChipClose")
        self._close_btn.setFixedSize(18, 18)
        self._close_btn.setIconSize(QSize(11, 11))
        self._close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._close_btn.clicked.connect(self.close_clicked.emit)

        layout.addWidget(self._icon_lbl, 0)
        layout.addWidget(self._title_lbl, 1)
        layout.addWidget(self._close_btn, 0)
        self._update_elided_title()

    def _update_elided_title(self) -> None:
        metrics = QFontMetrics(self._title_lbl.font())
        target_chip_w = min(
            self.maximumWidth(), max(self.minimumWidth(), metrics.horizontalAdvance(self._full_title) + 52)
        )
        if self.width() != target_chip_w:
            self.setFixedWidth(target_chip_w)
        avail_w = max(48, target_chip_w - 50)
        self._title_lbl.setText(metrics.elidedText(self._full_title, Qt.TextElideMode.ElideRight, avail_w))

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._update_elided_title()

    def set_title(self, title: str) -> None:
        self._full_title = str(title or "")
        self._update_elided_title()
        set_styled_tooltip(self, self._full_title, placement="bottom")

    def set_active(self, active: bool) -> None:
        self.setProperty("active", bool(active))
        self.style().unpolish(self)
        self.style().polish(self)

    def apply_icons(self, is_dark: bool, active: bool) -> None:
        fg = ("#4F86E8" if is_dark else "#2563EB") if active else ("#6E7888" if is_dark else "#64748B")
        close_fg = "#909AA8" if is_dark else "#64748B"
        self._icon_lbl.setPixmap(get_svg_icon("browser", fg, 14).pixmap(QSize(14, 14)))
        self._close_btn.setIcon(get_svg_icon("close", close_fg, 11))
        set_styled_tooltip(
            self._close_btn,
            get_localized_text("browser.btn_close_tab", "Close Tab"),
            placement="bottom",
        )

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
        super().mousePressEvent(event)
