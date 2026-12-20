"""Stateless 56px native WorkspaceNavRail pixel-matched to web/index.html #nav-rail."""

import base64
from typing import Any, Dict, Optional

from PySide6.QtCore import QEvent, QObject, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QIcon, QPainter, QPainterPath
from PySide6.QtWidgets import (
    QFrame,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from core_app.core.settings_manager import get_localized_text
from core_app.presentation.native_ui.workspace.icons import (
    get_svg_icon,
    make_circular_avatar_pixmap,
)
from core_app.presentation.native_ui.workspace.styled_tooltip import (
    StyledTooltipManager,
    set_styled_tooltip,
)


class _RailHoverFilter(QObject):
    """Tracks button hover transitions to match CSS `.nav-item:hover` icon tint."""

    def __init__(self, rail: "WorkspaceNavRail"):
        super().__init__(rail)
        self._rail = rail

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        etype = event.type()
        if isinstance(watched, QPushButton):
            if etype == QEvent.Type.Enter:
                self._rail._set_hovered_button(watched)
            elif etype in (QEvent.Type.Leave, QEvent.Type.Hide, QEvent.Type.MouseButtonRelease):
                self._rail._clear_hovered_button(watched)
        return False


class WorkspaceNavRail(QFrame):
    """Thin stateless 56px left rail projected from JS NavRailState inside WebBrowserWorkspace."""

    nav_selected = Signal(str)
    utility_clicked = Signal(str)

    _NAV_ITEMS = (
        ("files", "folder", "main.nav_files", "My Files"),
        ("transfer", "transfer", "main.nav_transfer", "Transfers"),
        ("shared", "shared", "main.nav_shared", "Shared"),
        ("trash", "trash", "main.nav_trash", "Trash"),
        ("telegram", "telegram", "main.nav_telegram", "Telegram Resources"),
        ("browser", "browser", "main.nav_browser", "Web Browser"),
    )

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.setObjectName("workspaceNavRail")
        self.setFixedWidth(56)
        self._theme = "light"
        self._avatar_bytes: Optional[bytes] = None
        self._hovered_btn: Optional[QPushButton] = None
        self._hover_filter = _RailHoverFilter(self)
        self._state: Dict[str, Any] = {
            "activePage": "browser",
            "transferBadgeCount": 0,
            "hasUpdateDot": False,
            "theme": "light",
            "avatarDataUrl": "",
        }
        self._nav_buttons: Dict[str, QPushButton] = {}
        self._build_ui()
        self.retranslate_ui()
        self.apply_theme("light")

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 6, 0, 8)
        root.setSpacing(6)

        for page_id, icon_name, _i18n_key, _fallback in self._NAV_ITEMS:
            btn = QPushButton("", self)
            btn.setObjectName("railNavBtn")
            btn.setProperty("iconName", icon_name)
            btn.setProperty("pageId", page_id)
            btn.setProperty("active", page_id == "browser")
            btn.setCheckable(False)
            btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            btn.setFixedSize(40, 40)
            btn.setIconSize(QSize(16, 16))
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.installEventFilter(self._hover_filter)
            btn.clicked.connect(lambda _chk=False, pid=page_id: self._on_nav_btn_clicked(pid))
            self._nav_buttons[page_id] = btn
            root.addWidget(btn, 0, Qt.AlignmentFlag.AlignHCenter)

        self._transfer_badge = QLabel("0", self._nav_buttons["transfer"])
        self._transfer_badge.setObjectName("railTransferBadge")
        self._transfer_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._transfer_badge.setFixedSize(16, 16)
        self._transfer_badge.move(21, 3)
        self._transfer_badge.hide()

        root.addStretch(1)

        self._theme_btn = QPushButton("", self)
        self._theme_btn.setObjectName("railUtilBtn")
        self._theme_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._theme_btn.setFixedSize(40, 40)
        self._theme_btn.setIconSize(QSize(16, 16))
        self._theme_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._theme_btn.installEventFilter(self._hover_filter)
        self._theme_btn.clicked.connect(lambda: self._on_util_btn_clicked("theme"))
        root.addWidget(self._theme_btn, 0, Qt.AlignmentFlag.AlignHCenter)

        # Wrap 1px divider in a 4px top/bottom margin box to match CSS `.rail-divider { margin: 4px 0; }`
        divider_wrap = QWidget(self)
        divider_wrap.setFixedSize(24, 9)
        divider_wrap.setStyleSheet("background: transparent; border: none;")
        div_layout = QVBoxLayout(divider_wrap)
        div_layout.setContentsMargins(0, 4, 0, 4)
        div_layout.setSpacing(0)
        self._divider = QFrame(divider_wrap)
        self._divider.setObjectName("railDivider")
        self._divider.setFixedSize(24, 1)
        div_layout.addWidget(self._divider)
        root.addWidget(divider_wrap, 0, Qt.AlignmentFlag.AlignHCenter)

        self._help_btn = QPushButton("", self)
        self._help_btn.setObjectName("railUtilBtn")
        self._help_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._help_btn.setFixedSize(40, 40)
        self._help_btn.setIconSize(QSize(16, 16))
        self._help_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._help_btn.installEventFilter(self._hover_filter)
        self._help_btn.clicked.connect(lambda: self._on_util_btn_clicked("help"))
        root.addWidget(self._help_btn, 0, Qt.AlignmentFlag.AlignHCenter)

        self._settings_btn = QPushButton("", self)
        self._settings_btn.setObjectName("railUtilBtn")
        self._settings_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._settings_btn.setFixedSize(40, 40)
        self._settings_btn.setIconSize(QSize(16, 16))
        self._settings_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._settings_btn.installEventFilter(self._hover_filter)
        self._settings_btn.clicked.connect(lambda: self._on_util_btn_clicked("settings"))
        root.addWidget(self._settings_btn, 0, Qt.AlignmentFlag.AlignHCenter)

        self._update_dot = QLabel("", self._settings_btn)
        self._update_dot.setObjectName("railUpdateDot")
        self._update_dot.setFixedSize(8, 8)
        self._update_dot.move(27, 4)
        self._update_dot.hide()

        self._user_btn = QPushButton("", self)
        self._user_btn.setObjectName("railUserBtn")
        self._user_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._user_btn.setFixedSize(34, 34)
        self._user_btn.setIconSize(QSize(30, 30))
        self._user_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._user_btn.clicked.connect(lambda: self._on_util_btn_clicked("user"))
        root.addWidget(self._user_btn, 0, Qt.AlignmentFlag.AlignHCenter)

    def _on_nav_btn_clicked(self, page_id: str) -> None:
        self._hovered_btn = None
        StyledTooltipManager.instance().hide_tooltip()
        self._sync_icons(self._theme == "dark")
        self.nav_selected.emit(page_id)

    def _on_util_btn_clicked(self, action: str) -> None:
        self._hovered_btn = None
        StyledTooltipManager.instance().hide_tooltip()
        self._sync_icons(self._theme == "dark")
        self.utility_clicked.emit(action)

    def _set_hovered_button(self, btn: QPushButton) -> None:
        if self._hovered_btn is not btn:
            self._hovered_btn = btn
            self._sync_icons(self._theme == "dark")

    def _clear_hovered_button(self, btn: QPushButton) -> None:
        if self._hovered_btn is btn:
            self._hovered_btn = None
            self._sync_icons(self._theme == "dark")

    def retranslate_ui(self) -> None:
        """Bind custom frontend-matched tooltips matching web/index.html #nav-rail."""
        for page_id, _icon_name, i18n_key, fallback in self._NAV_ITEMS:
            btn = self._nav_buttons.get(page_id)
            if btn is not None:
                set_styled_tooltip(btn, get_localized_text(i18n_key, fallback), placement="right")
        set_styled_tooltip(
            self._theme_btn,
            get_localized_text("main.toggle_theme", "Toggle Light / Dark Theme"),
            placement="right",
        )
        # Self-explanatory utility buttons carry no tooltips in web/index.html
        self._help_btn.setToolTip("")
        self._settings_btn.setToolTip("")
        self._user_btn.setToolTip("")

    @staticmethod
    def _decode_avatar_bytes(raw_value: str) -> Optional[bytes]:
        """Decode raw base64 or (possibly double-prefixed) data URI into valid avatar image bytes."""
        text = str(raw_value or "").strip()
        if not text:
            return None
        b64_part = text.rsplit(",", 1)[1].strip() if "," in text else text
        if not b64_part:
            return None
        try:
            decoded = base64.b64decode(b64_part)
        except Exception:
            return None
        if make_circular_avatar_pixmap(decoded, 30) is None:
            return None
        return decoded

    def update_state(self, state: Dict[str, Any]) -> None:
        """Project NavRailState emitted by main.js onto native buttons, badges, and avatar."""
        if not isinstance(state, dict):
            return
        self._state.update(state)

        badge_count = int(self._state.get("transferBadgeCount") or 0)
        if badge_count > 0:
            self._transfer_badge.setText(str(min(99, badge_count)))
            self._transfer_badge.show()
        else:
            self._transfer_badge.hide()

        self._update_dot.setVisible(bool(self._state.get("hasUpdateDot", False)))

        decoded_avatar = self._decode_avatar_bytes(str(state.get("avatarDataUrl") or ""))
        if decoded_avatar is not None:
            self._avatar_bytes = decoded_avatar

        self.apply_theme(str(self._state.get("theme") or "light").lower())

    def get_state(self) -> Dict[str, Any]:
        """Return current projected NavRailState snapshot."""
        return dict(self._state)

    def _sync_icons(self, is_dark: bool) -> None:
        idle_fg = "#6E7888" if is_dark else "#64748B"
        hover_fg = "#C6CDD8" if is_dark else "#0F172A"
        accent_fg = "#4F86E8" if is_dark else "#2563EB"
        sec_fg = "#909AA8" if is_dark else "#475569"

        for page_id, icon_name, _key, _fb in self._NAV_ITEMS:
            btn = self._nav_buttons[page_id]
            is_active = page_id == "browser"
            if btn.property("active") != is_active:
                btn.setProperty("active", is_active)
            if is_active:
                color = accent_fg
            elif self._hovered_btn is btn:
                color = hover_fg
            else:
                color = idle_fg
            btn.setIcon(get_svg_icon(icon_name, color, 16))

        theme_color = hover_fg if self._hovered_btn is self._theme_btn else idle_fg
        help_color = hover_fg if self._hovered_btn is self._help_btn else idle_fg
        settings_color = hover_fg if self._hovered_btn is self._settings_btn else idle_fg
        self._theme_btn.setIcon(get_svg_icon("sun" if is_dark else "moon", theme_color, 16))
        self._help_btn.setIcon(get_svg_icon("help", help_color, 16))
        self._settings_btn.setIcon(get_svg_icon("settings", settings_color, 16))

        avatar_pix = make_circular_avatar_pixmap(self._avatar_bytes, 30) if self._avatar_bytes else None
        if avatar_pix is not None:
            self._user_btn.setIconSize(QSize(30, 30))
            self._user_btn.setIcon(QIcon(avatar_pix))
        else:
            self._user_btn.setIconSize(QSize(18, 18))
            self._user_btn.setIcon(get_svg_icon("user", sec_fg, 18))

    def apply_theme(self, theme: str) -> None:
        """Align colors pixel-for-pixel with Cool Porcelain (light) and Matte Charcoal (dark)."""
        is_dark = str(theme or "light").lower() == "dark"
        self._theme = "dark" if is_dark else "light"
        StyledTooltipManager.instance().set_theme(self._theme)
        if is_dark:
            shell_bg = "#15181F"
            btn_fg, hover_bg, hover_fg = "#6E7888", "#2B3140", "#C6CDD8"
            act_bg, act_border, act_fg = "rgba(79, 134, 232, 0.16)", "rgba(100, 150, 238, 0.34)", "#4F86E8"
            divider_bg, user_bg, user_border = "rgba(210, 220, 238, 0.08)", "#1C2029", "rgba(210, 220, 238, 0.14)"
            badge_bg, badge_fg = "#4F86E8", "#E6ECF5"
        else:
            shell_bg = "#F3F5F9"
            btn_fg, hover_bg, hover_fg = "#64748B", "#EEF2F7", "#0F172A"
            act_bg, act_border, act_fg = "rgba(37, 99, 235, 0.10)", "rgba(37, 99, 235, 0.28)", "#2563EB"
            divider_bg, user_bg, user_border = "rgba(15, 23, 42, 0.08)", "#FFFFFF", "rgba(15, 23, 42, 0.14)"
            badge_bg, badge_fg = "#2563EB", "#FFFFFF"

        self._sync_icons(is_dark)
        self.setStyleSheet(
            f"""
            QFrame#workspaceNavRail {{
                background: transparent;
                border: none;
            }}
            QPushButton#railNavBtn, QPushButton#railUtilBtn {{
                border: 1px solid transparent;
                border-radius: 11px;
                color: {btn_fg};
                background: transparent;
            }}
            QPushButton#railNavBtn:hover, QPushButton#railUtilBtn:hover {{
                background-color: {hover_bg};
                color: {hover_fg};
            }}
            QPushButton#railNavBtn[active="true"] {{
                background-color: {act_bg};
                border: 1px solid {act_border};
                color: {act_fg};
            }}
            QFrame#railDivider {{
                background-color: {divider_bg};
                border: none;
            }}
            QPushButton#railUserBtn {{
                border-radius: 17px;
                border: 2px solid {user_border};
                background-color: {user_bg};
                padding: 0px;
            }}
            QPushButton#railUserBtn:hover {{
                border-color: {act_fg};
            }}
            QLabel#railTransferBadge {{
                background-color: {badge_bg};
                color: {badge_fg};
                border: 2px solid {shell_bg};
                border-radius: 8px;
                font-size: 10px;
                font-weight: 700;
            }}
            QLabel#railUpdateDot {{
                background-color: #E11D48;
                border: 2px solid {shell_bg};
                border-radius: 4px;
            }}
            """
        )
        self.update()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._hovered_btn = None
        self._sync_icons(self._theme == "dark")

    def hideEvent(self, event) -> None:
        self._hovered_btn = None
        StyledTooltipManager.instance().hide_tooltip()
        super().hideEvent(event)

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        browser_btn = self._nav_buttons.get("browser")
        if browser_btn is None or not browser_btn.isVisible():
            return
        # Match CSS `.nav-item.active::before` 3px vertical left indicator pill
        accent = QColor("#4F86E8" if self._theme == "dark" else "#2563EB")
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        top_y = browser_btn.y() + 10
        bar_h = max(12, browser_btn.height() - 20)
        rect = QRectF(0.0, float(top_y), 3.0, float(bar_h))
        path = QPainterPath()
        path.moveTo(rect.left(), rect.top())
        path.lineTo(rect.right() - 3.0, rect.top())
        path.quadTo(rect.right(), rect.top(), rect.right(), rect.top() + 3.0)
        path.lineTo(rect.right(), rect.bottom() - 3.0)
        path.quadTo(rect.right(), rect.bottom(), rect.right() - 3.0, rect.bottom())
        path.lineTo(rect.left(), rect.bottom())
        path.closeSubpath()
        painter.fillPath(path, accent)
        painter.end()
