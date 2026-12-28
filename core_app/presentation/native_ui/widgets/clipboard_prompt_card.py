"""Non-focus-stealing in-window floating card for detected clipboard media URLs."""

from typing import Optional
from urllib.parse import urlparse

from PySide6.QtCore import QEvent, QSize, QTimer, Qt, Signal
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from core_app.core.settings_manager import get_localized_text
from core_app.presentation.native_ui.workspace.icons import get_svg_icon
from core_app.presentation.native_ui.workspace.styled_tooltip import (
    StyledTooltipManager,
    set_styled_tooltip,
)


class ClipboardPromptCard(QFrame):
    """Lower-right floating prompt inside MainWindow matching TDrive tokens & i18n."""

    ingest_requested = Signal(str)
    ignore_requested = Signal(str)

    _CARD_WIDTH = 360
    _MARGIN = 16

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.setObjectName("clipboardPromptCard")
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setFixedWidth(self._CARD_WIDTH)

        self._current_url: str = ""
        self._theme: str = "light"
        self._dismiss_timer = QTimer(self)
        self._dismiss_timer.setSingleShot(True)
        self._dismiss_timer.timeout.connect(self._on_auto_dismiss)

        self._build_ui()
        self.retranslate_ui()
        self.apply_theme(self._theme)
        self.hide()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(8)

        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(8)

        self._title_label = QLabel("", self)
        self._title_label.setObjectName("clipboardPromptTitle")
        self._close_btn = QPushButton("", self)
        self._close_btn.setObjectName("clipboardPromptClose")
        self._close_btn.setFixedSize(22, 22)
        self._close_btn.setIconSize(QSize(12, 12))
        self._close_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._close_btn.clicked.connect(self._on_close_clicked)

        header.addWidget(self._title_label, 1)
        header.addWidget(self._close_btn, 0)
        root.addLayout(header)

        self._domain_label = QLabel("", self)
        self._domain_label.setObjectName("clipboardPromptDomain")
        self._url_label = QLabel("", self)
        self._url_label.setObjectName("clipboardPromptUrl")
        self._url_label.setWordWrap(False)
        root.addWidget(self._domain_label)
        root.addWidget(self._url_label)

        actions = QHBoxLayout()
        actions.setContentsMargins(0, 4, 0, 0)
        actions.setSpacing(8)
        actions.addStretch(1)

        self._ignore_btn = QPushButton("", self)
        self._ignore_btn.setObjectName("clipboardPromptIgnore")
        self._ignore_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._ignore_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._ignore_btn.clicked.connect(self._on_ignore_clicked)

        self._ingest_btn = QPushButton("", self)
        self._ingest_btn.setObjectName("clipboardPromptIngest")
        self._ingest_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._ingest_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._ingest_btn.clicked.connect(self._on_ingest_clicked)

        actions.addWidget(self._ignore_btn)
        actions.addWidget(self._ingest_btn)
        root.addLayout(actions)

    def retranslate_ui(self) -> None:
        """Refresh card text labels from active locale."""
        self._title_label.setText(get_localized_text("clipboard_card.title", "Media URL detected in clipboard"))
        self._ignore_btn.setText(get_localized_text("clipboard_card.btn_ignore", "Ignore"))
        self._ingest_btn.setText(get_localized_text("clipboard_card.btn_ingest", "Ingest"))

    def current_url(self) -> str:
        """Return the URL currently displayed by the floating card."""
        return self._current_url

    def show_for_url(self, url: str, timeout_ms: int = 12000) -> None:
        """Populate URL summary, anchor to bottom-right of parent window, and show without stealing focus."""
        clean = str(url or "").strip()
        if not clean:
            return
        self._current_url = clean
        parsed = urlparse(clean)
        self._domain_label.setText(parsed.netloc or get_localized_text("clipboard_card.domain_fallback", "Web Media"))
        elided = clean if len(clean) <= 58 else f"{clean[:42]}...{clean[-12:]}"
        self._url_label.setText(elided)
        set_styled_tooltip(self._url_label, clean, placement="top")

        self.adjustSize()
        self.reposition()
        self.show()
        self.raise_()
        if timeout_ms > 0:
            self._dismiss_timer.start(int(timeout_ms))
        else:
            self._dismiss_timer.stop()

    def reposition(self) -> None:
        """Pin card to the bottom-right corner of its parent widget with 16px insets."""
        parent = self.parentWidget()
        if parent is None:
            return
        self.adjustSize()
        x = max(self._MARGIN, parent.width() - self.width() - self._MARGIN)
        y = max(self._MARGIN, parent.height() - self.height() - self._MARGIN)
        self.move(x, y)

    def apply_theme(self, theme: str) -> None:
        """Synchronize card colors with active light/dark Cool Porcelain & Matte Charcoal tokens."""
        is_dark = str(theme or "light").strip().lower() == "dark"
        self._theme = "dark" if is_dark else "light"
        StyledTooltipManager.instance().set_theme(self._theme)
        if is_dark:
            bg, border, title_fg, body_fg = "#1F2430", "rgba(210, 220, 238, 0.14)", "#C6CDD8", "#909AA8"
            accent, accent_fg, sec_bg, sec_fg = "#4F86E8", "#E6ECF5", "#232834", "#C6CDD8"
        else:
            bg, border, title_fg, body_fg = "#FFFFFF", "rgba(15, 23, 42, 0.12)", "#0F172A", "#475569"
            accent, accent_fg, sec_bg, sec_fg = "#2563EB", "#FFFFFF", "#F7F9FC", "#0F172A"

        self._close_btn.setIcon(get_svg_icon("close", body_fg, 12))

        self.setStyleSheet(
            f"""
            QFrame#clipboardPromptCard {{
                background-color: {bg};
                border: 1px solid {border};
                border-radius: 12px;
                font-family: 'Segoe UI Variable', 'Inter', 'Noto Sans TC', 'Microsoft JhengHei UI', sans-serif;
            }}
            QLabel#clipboardPromptTitle {{
                color: {title_fg};
                font-weight: 600;
                font-size: 13px;
            }}
            QLabel#clipboardPromptDomain {{
                color: {accent};
                font-size: 11px;
                font-weight: 600;
            }}
            QLabel#clipboardPromptUrl {{
                color: {body_fg};
                font-size: 12px;
            }}
            QPushButton#clipboardPromptClose {{
                border: none;
                border-radius: 11px;
                background: transparent;
            }}
            QPushButton#clipboardPromptClose:hover {{
                background: {sec_bg};
            }}
            QPushButton#clipboardPromptIgnore {{
                background: {sec_bg};
                color: {sec_fg};
                border: 1px solid {border};
                border-radius: 7px;
                padding: 5px 12px;
                font-size: 12px;
            }}
            QPushButton#clipboardPromptIngest {{
                background: {accent};
                color: {accent_fg};
                border: none;
                border-radius: 7px;
                padding: 5px 14px;
                font-size: 12px;
                font-weight: 600;
            }}
            """
        )

    def _on_ingest_clicked(self) -> None:
        self._dismiss_timer.stop()
        url = self._current_url
        self.hide()
        if url:
            self.ingest_requested.emit(url)

    def _on_ignore_clicked(self) -> None:
        self._dismiss_timer.stop()
        url = self._current_url
        self.hide()
        if url:
            self.ignore_requested.emit(url)

    def _on_close_clicked(self) -> None:
        self._dismiss_timer.stop()
        self.hide()

    def _on_auto_dismiss(self) -> None:
        self.hide()

    def enterEvent(self, event: QEvent) -> None:
        if self._dismiss_timer.isActive():
            self._dismiss_timer.stop()
        super().enterEvent(event)  # type: ignore[arg-type]

    def hideEvent(self, event: QEvent) -> None:
        StyledTooltipManager.instance().hide_tooltip()
        super().hideEvent(event)  # type: ignore[arg-type]

    def leaveEvent(self, event: QEvent) -> None:
        if self.isVisible():
            self._dismiss_timer.start(6000)
        super().leaveEvent(event)
