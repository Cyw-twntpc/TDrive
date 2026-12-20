"""Full-viewport native WebBrowserWorkspace matching TDrive's 56px rail + rounded canvas shell."""

import asyncio
import base64
import inspect
import json
import logging
import secrets
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote_plus, urlparse

from PySide6.QtCore import QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QFontMetrics, QKeySequence, QShortcut
from PySide6.QtWebEngineCore import QWebEnginePage
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSplitter,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from core_app.application.ingest.mse_capture import MseCaptureSession
from core_app.application.ingest.sniff_worker import SniffWorker
from core_app.application.ingest.url_router import IngestUrlRouter
from core_app.core import utils
from core_app.core.settings_manager import get_localized_text
from core_app.presentation.native_ui.workspace.browser_state_store import BrowserStateStore
from core_app.presentation.native_ui.workspace.download_panel_widget import DownloadPanelWidget
from core_app.presentation.native_ui.workspace.icons import get_svg_icon
from core_app.presentation.native_ui.workspace.isolated_profile import (
    DOM_MEDIA_SCAN_JS,
    IsolatedBrowserContext,
)
from core_app.presentation.native_ui.workspace.new_tab_widget import NewTabWidget
from core_app.presentation.native_ui.workspace.styled_tooltip import (
    StyledTooltipManager,
    set_styled_tooltip,
)
from core_app.presentation.native_ui.workspace.workspace_nav_rail import WorkspaceNavRail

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
        target_chip_w = min(self.maximumWidth(), max(self.minimumWidth(), metrics.horizontalAdvance(self._full_title) + 52))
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


class WebBrowserWorkspace(QWidget):
    """Two-row Web Browser Workspace aligned with .app-container (0, 8, 8, 8) and 16px rounded canvas."""

    return_to_web_nav = Signal(str)
    return_to_web_utility = Signal(str)
    telegram_link_requested = Signal(str)
    _parse_result_ready = Signal(str, dict)
    _folders_ready = Signal()
    _tool_status_updated = Signal(str, bool)
    _tools_ensure_finished = Signal(bool, str)
    _candidate_drm_detected = Signal(object, str)

    def __init__(self, tdrive_service, loop: asyncio.AbstractEventLoop, parent=None):
        super().__init__(parent)
        self._service = tdrive_service
        self._loop = loop
        self._theme = "light"
        self._state_path = utils.get_user_data_dir() / "browser_state.json"
        self._state_store = BrowserStateStore(self._state_path)
        sm = getattr(self._service, "_settings_manager", None)
        initial_proxy = str(sm.get("ingestProxy", "") or "").strip() if sm is not None else None
        self._browser_ctx = IsolatedBrowserContext(proxy_url=initial_proxy, parent=self)
        self._browser_ctx.candidate_captured.connect(self._on_candidate_captured)
        self._browser_ctx.download_intercepted.connect(self._on_download_intercepted)
        self._parse_result_ready.connect(self._on_parse_result_ready)
        self._folders_ready.connect(self._refresh_panel_folders)

        self._tabs: List[Dict[str, Any]] = []
        self._tab_chips: List[_BrowserTabChip] = []
        self._current_tab_index: int = -1
        self._bookmarks: List[Dict[str, str]] = []
        self._ensuring_tools = False
        self._disposed = False

        self._build_ui()
        self._tool_status_updated.connect(self.download_panel.set_tool_status)
        self._tools_ensure_finished.connect(self._on_tools_ensure_finished)
        self._candidate_drm_detected.connect(self._on_tab_drm_detected)
        self.download_panel.tools_retry_requested.connect(self._on_panel_retry_requested)
        self.download_panel.parse_page_requested.connect(self._parse_active_tab_manual)
        self.download_panel.parse_url_requested.connect(self._on_panel_parse_url_requested)
        self.download_panel.mse_capture_start_requested.connect(self._start_mse_capture)
        self.download_panel.mse_capture_save_requested.connect(self._stop_and_save_mse_capture)
        self.download_panel.mse_capture_cancel_requested.connect(self._cancel_mse_capture)
        self._mse_drain_timer = QTimer(self)
        self._mse_drain_timer.setInterval(500)
        self._mse_drain_timer.timeout.connect(self._poll_active_mse_capture)
        self._bind_shortcuts()
        self._load_state_and_restore_lazy_tabs()
        self.retranslate_ui()
        self.apply_theme(self._theme)

    def _build_ui(self) -> None:
        # Match web/css/layout/_app.css `.app-container { padding: 8px 8px 8px 0; }`
        outer = QHBoxLayout(self)
        outer.setContentsMargins(0, 8, 8, 8)
        outer.setSpacing(0)

        self.nav_rail = WorkspaceNavRail(self)
        self.nav_rail.nav_selected.connect(self._on_rail_nav_selected)
        self.nav_rail.utility_clicked.connect(self.return_to_web_utility.emit)
        outer.addWidget(self.nav_rail)

        # Rounded 16px canvas matching web/css/layout/_app.css `.main-content`
        self._canvas = QFrame(self)
        self._canvas.setObjectName("browserCanvas")
        canvas_layout = QVBoxLayout(self._canvas)
        canvas_layout.setContentsMargins(0, 0, 0, 0)
        canvas_layout.setSpacing(0)

        # Row 1: Frontend-matched pill tab strip + New Tab button
        tab_row = QFrame(self._canvas)
        tab_row.setObjectName("browserTabRow")
        tr_layout = QHBoxLayout(tab_row)
        tr_layout.setContentsMargins(12, 8, 12, 6)
        tr_layout.setSpacing(6)

        self._tab_strip_layout = QHBoxLayout()
        self._tab_strip_layout.setContentsMargins(0, 0, 0, 0)
        self._tab_strip_layout.setSpacing(6)

        self._new_tab_btn = QPushButton("", tab_row)
        self._new_tab_btn.setObjectName("browserIconBtn")
        self._new_tab_btn.setFixedSize(28, 28)
        self._new_tab_btn.setIconSize(QSize(14, 14))
        self._new_tab_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._new_tab_btn.clicked.connect(lambda: self.open_new_tab())

        tr_layout.addLayout(self._tab_strip_layout)
        tr_layout.addWidget(self._new_tab_btn, 0)
        tr_layout.addStretch(1)
        canvas_layout.addWidget(tab_row)

        # Row 2: Unified Smart Omnibox Toolbar
        nav_row = QFrame(self._canvas)
        nav_row.setObjectName("browserNavRow")
        nr_layout = QHBoxLayout(nav_row)
        nr_layout.setContentsMargins(12, 4, 12, 10)
        nr_layout.setSpacing(8)

        self._back_btn = QPushButton("", nav_row)
        self._back_btn.setObjectName("browserIconBtn")
        self._back_btn.setFixedSize(32, 32)
        self._back_btn.setIconSize(QSize(15, 15))
        self._back_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._back_btn.clicked.connect(self._go_back)

        self._fwd_btn = QPushButton("", nav_row)
        self._fwd_btn.setObjectName("browserIconBtn")
        self._fwd_btn.setFixedSize(32, 32)
        self._fwd_btn.setIconSize(QSize(15, 15))
        self._fwd_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._fwd_btn.clicked.connect(self._go_forward)

        self._reload_btn = QPushButton("", nav_row)
        self._reload_btn.setObjectName("browserIconBtn")
        self._reload_btn.setFixedSize(32, 32)
        self._reload_btn.setIconSize(QSize(15, 15))
        self._reload_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._reload_btn.clicked.connect(self._reload_current)

        self._omnibox = QLineEdit(nav_row)
        self._omnibox.setObjectName("browserOmnibox")
        self._omnibox.setFixedHeight(34)
        self._omnibox.returnPressed.connect(self._on_omnibox_submit)

        self._sniff_badge_btn = QPushButton("", nav_row)
        self._sniff_badge_btn.setObjectName("browserSniffBadge")
        self._sniff_badge_btn.setFixedHeight(32)
        self._sniff_badge_btn.setIconSize(QSize(14, 14))
        self._sniff_badge_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._sniff_badge_btn.clicked.connect(lambda: self.set_panel_expanded(True))

        self._clear_session_btn = QPushButton("", nav_row)
        self._clear_session_btn.setObjectName("browserActionBtn")
        self._clear_session_btn.setFixedHeight(32)
        self._clear_session_btn.setIconSize(QSize(14, 14))
        self._clear_session_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._clear_session_btn.clicked.connect(self.clear_browser_session)

        self._toggle_panel_btn = QPushButton("", nav_row)
        self._toggle_panel_btn.setObjectName("browserActionBtn")
        self._toggle_panel_btn.setFixedHeight(32)
        self._toggle_panel_btn.setIconSize(QSize(14, 14))
        self._toggle_panel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._toggle_panel_btn.clicked.connect(self.toggle_panel)

        nr_layout.addWidget(self._back_btn)
        nr_layout.addWidget(self._fwd_btn)
        nr_layout.addWidget(self._reload_btn)
        nr_layout.addWidget(self._omnibox, 1)
        nr_layout.addWidget(self._sniff_badge_btn)
        nr_layout.addWidget(self._clear_session_btn)
        nr_layout.addWidget(self._toggle_panel_btn)
        canvas_layout.addWidget(nav_row)

        # Body QSplitter: Tab Stack (Left) + Collapsed-by-Default Download Panel (Right)
        self._splitter = QSplitter(Qt.Orientation.Horizontal, self._canvas)
        self._tab_stack = QStackedWidget(self._splitter)
        self.download_panel = DownloadPanelWidget(self._splitter)
        self.download_panel.collapse_requested.connect(lambda: self.set_panel_expanded(False))
        self.download_panel.ingest_submitted.connect(self._on_ingest_submitted)
        self.download_panel.folder_create_requested.connect(self._on_folder_create_requested)
        self._splitter.addWidget(self._tab_stack)
        self._splitter.addWidget(self.download_panel)
        self._splitter.setStretchFactor(0, 1)
        self._splitter.setStretchFactor(1, 0)
        self.download_panel.hide()

        canvas_layout.addWidget(self._splitter, 1)
        outer.addWidget(self._canvas, 1)

    def retranslate_ui(self) -> None:
        """Synchronize all toolbar buttons, placeholders, chips, NewTab pages, and nav rail with locale."""
        self.nav_rail.retranslate_ui()
        self.download_panel.retranslate_ui()

        set_styled_tooltip(
            self._new_tab_btn,
            get_localized_text("browser.btn_new_tab", "New Tab (Ctrl+T)"),
            placement="bottom",
        )
        set_styled_tooltip(self._back_btn, get_localized_text("browser.btn_back", "Back"), placement="bottom")
        set_styled_tooltip(self._fwd_btn, get_localized_text("browser.btn_forward", "Forward"), placement="bottom")
        set_styled_tooltip(self._reload_btn, get_localized_text("browser.btn_reload", "Reload"), placement="bottom")
        self._omnibox.setPlaceholderText(
            get_localized_text("browser.omnibox_placeholder", "Enter URL, media link, t.me/ link, or search...")
        )
        self._clear_session_btn.setText(get_localized_text("browser.btn_clear_session", "Clear Session"))
        self._toggle_panel_btn.setText(get_localized_text("browser.btn_panel", "Panel"))

        new_tab_title = get_localized_text("browser.new_tab", "New Tab")
        is_dark = self._theme == "dark"
        for idx, rec in enumerate(self._tabs):
            if isinstance(rec.get("widget"), NewTabWidget):
                rec["widget"].retranslate_ui()
                if not rec.get("url"):
                    rec["title"] = new_tab_title
                    if idx < len(self._tab_chips):
                        self._tab_chips[idx].set_title(new_tab_title)
            if idx < len(self._tab_chips):
                self._tab_chips[idx].apply_icons(is_dark, idx == self._current_tab_index)

        self._sync_toolbar_to_current_tab()

    def _bind_shortcuts(self) -> None:
        QShortcut(QKeySequence("Ctrl+T"), self, activated=lambda: self.open_new_tab())
        QShortcut(QKeySequence("Ctrl+W"), self, activated=lambda: self.close_tab(self._current_tab_index))
        QShortcut(QKeySequence("Ctrl+L"), self, activated=self._focus_omnibox)
        QShortcut(QKeySequence("Ctrl+Tab"), self, activated=lambda: self._cycle_tab(1))
        QShortcut(QKeySequence("Ctrl+Shift+Tab"), self, activated=lambda: self._cycle_tab(-1))

    def _focus_omnibox(self) -> None:
        self._omnibox.setFocus()
        self._omnibox.selectAll()

    def _cycle_tab(self, delta: int) -> None:
        if len(self._tabs) > 1:
            self._set_current_tab((self._current_tab_index + delta) % len(self._tabs))

    def _on_rail_nav_selected(self, page_id: str) -> None:
        if page_id == "browser":
            return
        self.return_to_web_nav.emit(page_id)

    def update_nav_rail_state(self, state: Dict[str, Any]) -> None:
        self.nav_rail.update_state(state)
        if "theme" in state:
            self.apply_theme(state["theme"])

    def set_panel_expanded(self, expanded: bool) -> None:
        self.download_panel.setVisible(bool(expanded))
        if expanded:
            self._refresh_panel_folders()
            self._splitter.setSizes([max(500, self.width() - 400), 380])
            self._sync_panel_to_current_tab()
            if self._has_missing_ingest_tools():
                self._trigger_ensure_ingest_tools()
            self._maybe_parse_active_tab()
            if 0 <= self._current_tab_index < len(self._tabs):
                rec = self._tabs[self._current_tab_index]
                if not rec.get("parsed_meta") and rec.get("page") is not None:
                    self._scan_tab_dom_media(rec)

    def _has_missing_ingest_tools(self) -> bool:
        if not self._service or not hasattr(self._service, "get_ingest_tools_status"):
            return False
        try:
            st = self._service.get_ingest_tools_status()
        except Exception as exc:
            logger.debug("Checking ingest tools readiness failed: %s", exc)
            return False
        if not isinstance(st, dict) or not st.get("success"):
            return False
        ytdlp = st.get("ytdlp") or {}
        ff = st.get("ffmpeg") or {}
        if isinstance(ytdlp, dict) and ytdlp and not ytdlp.get("installed"):
            return True
        if isinstance(ff, dict) and "installed" in ff and not ff.get("installed"):
            return True
        return False

    def _trigger_ensure_ingest_tools(self) -> None:
        if self._ensuring_tools or not self._service or not self._loop or not self._loop.is_running():
            return
        if not hasattr(self._service, "ensure_ingest_tools"):
            return
        self._ensuring_tools = True
        init_msg = (
            get_localized_text("browser.tools_downloading", "Downloading missing media engine ({tool}) {pct}...")
            .replace("{tool}", "yt-dlp / FFmpeg")
            .replace("{pct}", "")
            .strip()
        )
        self.download_panel.set_tool_status(init_msg, is_error=False)

        def _on_prog(prog: Dict[str, Any]) -> None:
            comp = str(prog.get("component") or "engine")
            pct = float(prog.get("progress") or 0.0)
            pct_str = f"{int(round(pct))}%" if pct > 0 else ""
            msg = (
                get_localized_text("browser.tools_downloading", "Downloading missing media engine ({tool}) {pct}...")
                .replace("{tool}", comp)
                .replace("{pct}", pct_str)
            )
            self._tool_status_updated.emit(msg, False)

        async def _do_ensure():
            try:
                res = await self._service.ensure_ingest_tools(progress_callback=_on_prog)
                ok = bool(isinstance(res, dict) and res.get("success"))
                err = str((res or {}).get("error_code") or "")
            except Exception as exc:
                logger.debug("Forced ingest tools download failed: %s", exc)
                ok, err = False, "COMPONENT_DOWNLOAD_FAILED"
            self._tools_ensure_finished.emit(ok, err)

        asyncio.run_coroutine_threadsafe(_do_ensure(), self._loop)

    def _on_tools_ensure_finished(self, ok: bool, _err_code: str) -> None:
        self._ensuring_tools = False
        if ok:
            self.download_panel.clear_tool_status()
            if self.download_panel.isVisible():
                self._maybe_parse_active_tab(force_reparse=True)
        else:
            self.download_panel.set_tool_status(
                get_localized_text(
                    "browser.tools_missing_error",
                    "Failed to download yt-dlp or FFmpeg. Check network or GitHub runtime-assets and retry.",
                ),
                is_error=True,
            )

    def _on_panel_retry_requested(self) -> None:
        """Retry missing tool downloads or re-parse tracks for the active media page."""
        if self._has_missing_ingest_tools():
            self._trigger_ensure_ingest_tools()
        else:
            self._maybe_parse_active_tab(force_reparse=True)

    def toggle_panel(self) -> None:
        self.set_panel_expanded(not self.download_panel.isVisible())

    def _refresh_panel_folders(self) -> None:
        try:
            folders = self._service.get_folder_tree_data() if self._service else []
            default_id = (
                self._service.ingest_service.resolve_default_target_folder_id()
                if getattr(self._service, "ingest_service", None)
                else None
            )
            self.download_panel.set_folders(folders, default_folder_id=default_id)
        except Exception as exc:
            logger.debug("Folder list refresh skipped: %s", exc)

    def _create_tab_record(self, url: str = "", title: str = "", lazy: bool = False) -> Dict[str, Any]:
        default_title = get_localized_text("browser.new_tab", "New Tab")
        return {
            "url": str(url or "").strip(),
            "title": str(title or default_title),
            "lazy": bool(lazy),
            "widget": None,
            "view": None,
            "page": None,
            "candidates": [],
            "drm_warn": "",
            "parsed_meta": None,
            "parsing_url": "",
        }

    def open_new_tab(self, url: str = "", switch_to: bool = True) -> int:
        clean_url = str(url or "").strip()
        default_title = get_localized_text("browser.new_tab", "New Tab")
        title = (urlparse(clean_url).netloc or default_title) if clean_url else default_title
        rec = self._create_tab_record(url=clean_url, title=title, lazy=False)
        idx = self._append_tab_record(rec)
        self._materialize_tab(rec)
        if clean_url and rec["view"] is not None:
            rec["view"].setUrl(QUrl(clean_url))
        if switch_to:
            self._set_current_tab(idx)
        self._save_state()
        return idx

    def _create_tab_for_new_window(self) -> QWebEnginePage:
        rec = self._create_tab_record(
            url="",
            title=get_localized_text("browser.loading", "Loading..."),
            lazy=False,
        )
        idx = self._append_tab_record(rec)
        self._materialize_tab(rec, force_webview=True)
        self._set_current_tab(idx)
        return rec["page"]

    def _append_tab_record(self, rec: Dict[str, Any]) -> int:
        placeholder = QWidget(self._tab_stack)
        rec["widget"] = placeholder
        self._tab_stack.addWidget(placeholder)
        self._tabs.append(rec)

        chip = _BrowserTabChip(rec["title"], self._canvas)
        chip.clicked.connect(lambda r=rec: self._set_current_tab(self._tabs.index(r)))
        chip.close_clicked.connect(lambda r=rec: self.close_tab(self._tabs.index(r)))
        chip.apply_icons(self._theme == "dark", False)
        self._tab_chips.append(chip)
        self._tab_strip_layout.addWidget(chip)
        return len(self._tabs) - 1

    def _set_current_tab(self, index: int) -> None:
        if not (0 <= index < len(self._tabs)):
            return
        self._current_tab_index = index
        is_dark = self._theme == "dark"
        for i, chip in enumerate(self._tab_chips):
            active = i == index
            chip.set_active(active)
            chip.apply_icons(is_dark, active)

        rec = self._tabs[index]
        if rec.get("lazy"):
            self._materialize_tab(rec, force_webview=bool(rec.get("url")))
        if rec.get("widget") is not None:
            self._tab_stack.setCurrentWidget(rec["widget"])
        self._update_audio_mute_states()
        self._sync_toolbar_to_current_tab()
        self._sync_panel_to_current_tab()
        if self.download_panel.isVisible():
            self._maybe_parse_active_tab()

    def _materialize_tab(self, rec: Dict[str, Any], force_webview: bool = False) -> None:
        if rec.get("view") is not None:
            return
        if not rec["url"] and not force_webview:
            if not isinstance(rec["widget"], NewTabWidget):
                old = rec["widget"]
                ntw = NewTabWidget(bookmarks=self._bookmarks, parent=self._tab_stack)
                ntw.apply_theme(self._theme)
                ntw.bookmark_clicked.connect(lambda u, r=rec: self.navigate_tab_record(r, u))
                ntw.bookmarks_changed.connect(self._on_bookmarks_changed)
                ntw.batch_entries_submitted.connect(self._on_batch_urls_submitted)
                self._replace_stack_widget(rec, old, ntw)
            rec["lazy"] = False
            return

        view = QWebEngineView(self._tab_stack)
        page = _IsolatedWebPage(self._browser_ctx, self, parent=view)
        view.setPage(page)
        page.drm_detected.connect(lambda msg, r=rec: self._on_tab_drm_detected(r, msg))
        page.sniffed_media_detected.connect(lambda payload, r=rec: self._on_js_sniffed_media(r, payload))
        view.urlChanged.connect(lambda qurl, r=rec: self._on_tab_url_changed(r, qurl.toString()))
        view.titleChanged.connect(lambda t, r=rec: self._on_tab_title_changed(r, t))

        old = rec["widget"]
        rec["view"] = view
        rec["page"] = page
        rec["lazy"] = False
        self._replace_stack_widget(rec, old, view)
        if rec["url"]:
            view.setUrl(QUrl(rec["url"]))

    def _replace_stack_widget(self, rec: Dict[str, Any], old_w: QWidget, new_w: QWidget) -> None:
        was_current = self._tab_stack.currentWidget() is old_w
        self._tab_stack.removeWidget(old_w)
        old_w.deleteLater()
        rec["widget"] = new_w
        self._tab_stack.addWidget(new_w)
        if was_current:
            self._tab_stack.setCurrentWidget(new_w)

    def navigate_tab_record(self, rec: Dict[str, Any], url: str) -> None:
        rec["url"] = url
        rec["candidates"] = []
        rec["drm_warn"] = ""
        self._materialize_tab(rec, force_webview=True)
        if rec["view"] is not None:
            rec["view"].setUrl(QUrl(url))
            self._tab_stack.setCurrentWidget(rec["view"])
        self._sync_toolbar_to_current_tab()
        self._save_state()

    def close_tab(self, index: int) -> None:
        if index < 0 or index >= len(self._tabs):
            return
        rec = self._tabs.pop(index)
        chip = self._tab_chips.pop(index)
        self._tab_strip_layout.removeWidget(chip)
        chip.deleteLater()
        self._dispose_tab_record(rec)

        if not self._tabs:
            self.open_new_tab()
        else:
            next_idx = min(index, len(self._tabs) - 1)
            self._set_current_tab(next_idx)
        self._save_state()

    def _dispose_tab_record(self, rec: Dict[str, Any]) -> None:
        mse_sess = rec.pop("mse_session", None)
        if isinstance(mse_sess, MseCaptureSession):
            mse_sess.active = False
            mse_sess.cleanup()
        page = rec.get("page")
        view = rec.get("view")
        widget = rec.get("widget")
        if widget is not None:
            self._tab_stack.removeWidget(widget)
            widget.deleteLater()
        if view is not None and view is not widget:
            view.deleteLater()
        if page is not None:
            page.deleteLater()
        rec["page"] = None
        rec["view"] = None
        rec["widget"] = None

    def _update_audio_mute_states(self) -> None:
        is_visible = self.isVisible()
        for idx, rec in enumerate(self._tabs):
            page = rec.get("page")
            if page is not None:
                page.setAudioMuted(not is_visible or idx != self._current_tab_index)

    def _sync_toolbar_to_current_tab(self) -> None:
        idx = self._current_tab_index
        if not (0 <= idx < len(self._tabs)):
            return
        rec = self._tabs[idx]
        self._omnibox.setText(rec.get("url") or "")
        n = len(rec.get("candidates") or [])
        self._sniff_badge_btn.setText(
            get_localized_text("browser.sniff_badge", "Downloadable media ({count})").replace("{count}", str(n))
        )
        self._sniff_badge_btn.setProperty("hasMedia", n > 0)
        self._sniff_badge_btn.style().unpolish(self._sniff_badge_btn)
        self._sniff_badge_btn.style().polish(self._sniff_badge_btn)
        self.download_panel.set_drm_warning(rec.get("drm_warn") or "")

    def _register_playable_page_candidate(self, rec: Dict[str, Any]) -> None:
        """Promote playable media platform URLs (e.g. YouTube Shorts/Watch) over raw adaptive chunks."""
        url = str(rec.get("url") or "").strip()
        if not url or not IngestUrlRouter.is_playable_platform_page(url):
            return
        label = str(rec.get("title") or "").strip() or url
        for cand in rec["candidates"]:
            if cand.get("is_page") and cand.get("url") == url:
                cand["label"] = label
                return
        rec["candidates"].insert(0, {"url": url, "label": label, "strategy": "ytdlp_mux", "is_page": True})

    def _sync_panel_to_current_tab(self) -> None:
        if not (0 <= self._current_tab_index < len(self._tabs)):
            self.download_panel.reset_source()
            self.download_panel.set_mse_capture_state(False)
            return
        rec = self._tabs[self._current_tab_index]
        self.download_panel.set_drm_warning(rec.get("drm_warn") or "")
        self._sync_mse_card_to_tab(rec)
        url = str(rec.get("url") or "").strip()
        parsed_meta = rec.get("parsed_meta")
        if isinstance(parsed_meta, dict) and parsed_meta.get("url") == url and url:
            self.download_panel.show_parsed_result(parsed_meta)
        elif rec.get("candidates"):
            self.download_panel.show_sniffed_candidates(rec["candidates"])
        elif rec.get("parsing_url"):
            self.download_panel.show_parsing_state(rec["parsing_url"], title=str(rec.get("title") or ""))
        else:
            self.download_panel.reset_source()

    def _maybe_parse_active_tab(self, force_reparse: bool = False) -> None:
        if not (0 <= self._current_tab_index < len(self._tabs)):
            return
        rec = self._tabs[self._current_tab_index]
        url = str(rec.get("url") or "").strip()
        if not force_reparse and rec.pop("_fallback_nav_url", "") == url:
            return
        if not url or not IngestUrlRouter.is_playable_platform_page(url):
            return
        parsed_meta = rec.get("parsed_meta")
        if not force_reparse and isinstance(parsed_meta, dict) and parsed_meta.get("url") == url and parsed_meta.get("success", True):
            return
        if rec.get("parsing_url") == url:
            return
        rec["parsing_url"] = url
        self._schedule_parse_url(url, fallback_title=str(rec.get("title") or ""), referer=url)

    def _parse_active_tab_manual(self) -> None:
        """Manually parse formats and scan DOM/iframe media for the active browser page."""
        if not (0 <= self._current_tab_index < len(self._tabs)):
            return
        rec = self._tabs[self._current_tab_index]
        self._scan_tab_dom_media(rec)
        url = str(rec.get("url") or "").strip()
        if not url.lower().startswith(("http://", "https://")):
            return
        rec["parsed_meta"] = None
        rec["parsing_url"] = url
        self._schedule_parse_url(url, fallback_title=str(rec.get("title") or ""), referer=url)

    def _on_panel_parse_url_requested(self, url: str, title: str) -> None:
        """Parse a user-clicked sniffed stream or playlist entry with the active page as Referer."""
        clean_url = str(url or "").strip()
        if not clean_url.lower().startswith(("http://", "https://")):
            return
        referer = ""
        extra_headers: Optional[Dict[str, str]] = None
        if 0 <= self._current_tab_index < len(self._tabs):
            rec = self._tabs[self._current_tab_index]
            for cand in rec.get("candidates") or []:
                if cand.get("url") == clean_url:
                    referer = str(cand.get("referer") or "")
                    if isinstance(cand.get("headers"), dict):
                        extra_headers = dict(cand["headers"])
                    break
            if not referer:
                tab_url = str(rec.get("url") or "").strip()
                if tab_url.lower().startswith(("http://", "https://")):
                    referer = tab_url
        self._schedule_parse_url(clean_url, fallback_title=title, referer=referer, extra_headers=extra_headers)

    def _build_request_context(
        self,
        url: str,
        referer: str = "",
        extra_headers: Optional[Dict[str, str]] = None,
    ) -> Tuple[List[Dict[str, Any]], Dict[str, str]]:
        """Gather browser cookies and User-Agent/Referer/auth headers for url."""
        cookies: List[Dict[str, Any]] = []
        seen_keys = set()
        for target in (url, referer):
            if not target or not str(target).lower().startswith(("http://", "https://")):
                continue
            for c in self._browser_ctx.get_cookies_for_url(target):
                key = (c.get("domain", ""), c.get("path", "/"), c.get("name", ""))
                if key not in seen_keys:
                    seen_keys.add(key)
                    cookies.append(c)
        headers: Dict[str, str] = {"User-Agent": self._browser_ctx.get_user_agent()}
        if referer and str(referer).lower().startswith(("http://", "https://")):
            headers["Referer"] = str(referer)
        for k, v in (extra_headers or {}).items():
            kl = str(k or "").strip()
            if not kl or kl.lower() == "cookie" or not v:
                continue
            headers[kl] = str(v)
        return cookies, headers

    @staticmethod
    def _callable_accepts_kwargs(fn: Any, names: Tuple[str, ...]) -> bool:
        try:
            params = inspect.signature(fn).parameters
        except (TypeError, ValueError):
            return False
        if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
            return True
        return all(n in params for n in names)

    def _on_tab_url_changed(self, rec: Dict[str, Any], new_url: str) -> None:
        if rec.get("url") != new_url:
            mse_sess = rec.pop("mse_session", None)
            if isinstance(mse_sess, MseCaptureSession):
                mse_sess.active = False
                mse_sess.cleanup()
            if rec in self._tabs and self._tabs.index(rec) == self._current_tab_index:
                self._mse_drain_timer.stop()
            rec["candidates"] = []
            rec["drm_warn"] = ""
            rec["parsed_meta"] = None
            rec["parsing_url"] = ""
        rec["url"] = new_url
        self._register_playable_page_candidate(rec)
        if rec in self._tabs and self._tabs.index(rec) == self._current_tab_index:
            self._sync_toolbar_to_current_tab()
            if self.download_panel.isVisible():
                self._sync_panel_to_current_tab()
                self._maybe_parse_active_tab()
        self._save_state()

    def _on_tab_title_changed(self, rec: Dict[str, Any], title: str) -> None:
        rec["title"] = (title or rec.get("url") or get_localized_text("browser.new_tab", "New Tab"))[:80]
        if rec in self._tabs:
            idx = self._tabs.index(rec)
            if idx < len(self._tab_chips):
                self._tab_chips[idx].set_title(rec["title"])
            self._register_playable_page_candidate(rec)
            if idx == self._current_tab_index and self.download_panel.isVisible() and rec.get("candidates"):
                self.download_panel.show_sniffed_candidates(rec["candidates"])

    def _on_tab_drm_detected(self, rec: Dict[str, Any], _msg: str) -> None:
        rec["drm_warn"] = get_localized_text(
            "browser.drm_warning",
            "DRM-protected stream detected (EME). Downloading is unsupported.",
        )
        mse_sess = rec.get("mse_session")
        if isinstance(mse_sess, MseCaptureSession):
            mse_sess.abort_for_drm(_msg or "EME DRM detected")
            rec["mse_session"] = None
            page = rec.get("page")
            if page is not None:
                page.runJavaScript("if (window.__tdriveMseAbortDrm) window.__tdriveMseAbortDrm();")
        if rec in self._tabs and self._tabs.index(rec) == self._current_tab_index:
            self._mse_drain_timer.stop()
            self.download_panel.set_drm_warning(rec["drm_warn"])
            if isinstance(mse_sess, MseCaptureSession):
                self.download_panel.set_mse_capture_state(
                    False,
                    note=get_localized_text(
                        "browser.mse_capture_drm_aborted",
                        "DRM-protected stream detected. MSE capture aborted and temp data cleared.",
                    ),
                )

    def _inspect_manifest_candidate_async(self, target_rec: Dict[str, Any], media_url: str, referer: str, headers: Dict[str, str], cookies: List[Dict[str, Any]]) -> None:
        ingest_svc = getattr(self._service, "ingest_service", None) if self._service else None
        sniff_worker = getattr(ingest_svc, "sniff_worker", None) if ingest_svc else None
        inspect_fn = getattr(sniff_worker, "inspect_candidate", None) if sniff_worker else None
        if not (inspect.iscoroutinefunction(inspect_fn) and self._loop and self._loop.is_running()):
            return

        async def _check_manifest_drm():
            try:
                res = await inspect_fn(media_url, headers=headers, cookies=cookies, first_party_url=referer)
                if isinstance(res, dict) and res.get("is_drm") and not self._disposed:
                    self._candidate_drm_detected.emit(target_rec, str(res.get("drm_reason") or "DRM"))
            except Exception as exc:
                logger.debug("Manifest DRM inspection skipped for %s: %s", media_url, exc)

        asyncio.run_coroutine_threadsafe(_check_manifest_drm(), self._loop)

    def _on_candidate_captured(self, first_party: str, media_url: str) -> None:
        if not (0 <= self._current_tab_index < len(self._tabs)):
            return
        target_rec = self._tabs[self._current_tab_index]
        if any(c.get("url") == media_url for c in target_rec["candidates"]):
            return
        referer = first_party or str(target_rec.get("url") or "")
        strat = DownloadPanelWidget._infer_strategy(media_url)
        label = urlparse(media_url).path.rsplit("/", 1)[-1][:50] or media_url.rsplit("/", 1)[-1][:50]
        target_rec["candidates"].append({
            "url": media_url,
            "label": label,
            "strategy": strat,
            "referer": referer,
        })
        self._sync_toolbar_to_current_tab()
        self.download_panel.show_sniffed_candidates(target_rec["candidates"])

        is_manifest = bool(
            SniffWorker.is_candidate_url(media_url)
            and any(tok in media_url.lower() for tok in (".m3u8", ".mpd"))
        )
        if is_manifest:
            cookies, headers = self._build_request_context(media_url, referer=referer)
            self._inspect_manifest_candidate_async(target_rec, media_url, referer, headers, cookies)

    def _on_js_sniffed_media(self, rec: Dict[str, Any], payload: Dict[str, Any]) -> None:
        """Register extensionless or disguised-extension streams detected by Content-Type/payload hooks."""
        if self._disposed or not isinstance(payload, dict) or rec not in self._tabs:
            return
        media_url = str(payload.get("url") or "").strip()
        if not media_url.lower().startswith(("http://", "https://")):
            return
        host = (urlparse(media_url).hostname or "").lower()
        if host == "googlevideo.com" or host.endswith(".googlevideo.com"):
            return

        kind = str(payload.get("kind") or "").lower()
        referer = str(payload.get("referer") or rec.get("url") or "").strip()
        raw_headers = payload.get("headers") if isinstance(payload.get("headers"), dict) else {}
        headers = {
            str(k): str(v)
            for k, v in raw_headers.items()
            if str(k).lower() != "cookie" and v
        }
        origin = str(payload.get("origin") or "").strip()
        if origin and origin != "null" and not any(k.lower() == "origin" for k in headers):
            headers["Origin"] = origin

        existing = next((c for c in rec["candidates"] if c.get("url") == media_url), None)
        if existing is not None:
            if referer and not existing.get("referer"):
                existing["referer"] = referer
            if headers:
                merged = dict(existing.get("headers") or {})
                merged.update(headers)
                existing["headers"] = merged
            return

        strat = "sniffed_hls" if kind in ("hls", "dash") else DownloadPanelWidget._infer_strategy(media_url)
        path_tail = urlparse(media_url).path.rsplit("/", 1)[-1][:50] or host[:50]
        rec["candidates"].append({
            "url": media_url,
            "label": f"[{kind.upper()}] {path_tail}" if kind in ("hls", "dash") else path_tail,
            "strategy": strat,
            "referer": referer,
            "headers": headers,
        })
        if self._tabs.index(rec) == self._current_tab_index:
            self._sync_toolbar_to_current_tab()
            if not self.download_panel.isHidden():
                self.download_panel.show_sniffed_candidates(rec["candidates"])

        if kind in ("hls", "dash"):
            cookies, req_hdrs = self._build_request_context(media_url, referer=referer, extra_headers=headers)
            self._inspect_manifest_candidate_async(rec, media_url, referer, req_hdrs, cookies)

    def _scan_tab_dom_media(self, rec: Dict[str, Any]) -> None:
        """Inspect DOM <video>/<audio>/<source>/<iframe> tags for embedded media URLs."""
        page = rec.get("page")
        if page is None or self._disposed:
            return
        page.runJavaScript(DOM_MEDIA_SCAN_JS, lambda raw, r=rec: self._apply_dom_scan_result(r, raw))

    def _apply_dom_scan_result(self, rec: Dict[str, Any], raw_result: Any) -> None:
        if self._disposed or rec not in self._tabs or not raw_result:
            return
        try:
            data = json.loads(raw_result) if isinstance(raw_result, str) else dict(raw_result)
        except (ValueError, TypeError):
            return
        if not isinstance(data, dict):
            return

        page_url = str(data.get("page_url") or rec.get("url") or "").strip()
        origin = str(data.get("origin") or "").strip()
        headers = {"Origin": origin} if origin and origin != "null" else {}
        added = False

        for item in data.get("media") or []:
            if not isinstance(item, dict):
                continue
            u = str(item.get("url") or "").strip()
            if not u.lower().startswith(("http://", "https://")):
                continue
            if any(c.get("url") == u for c in rec["candidates"]):
                continue
            strat = DownloadPanelWidget._infer_strategy(u)
            lbl = str(item.get("label") or urlparse(u).path.rsplit("/", 1)[-1] or "Media")[:55]
            rec["candidates"].append({
                "url": u,
                "label": lbl,
                "strategy": strat,
                "referer": page_url,
                "headers": dict(headers),
            })
            added = True

        for fr in data.get("iframes") or []:
            if not isinstance(fr, dict):
                continue
            u = str(fr.get("url") or "").strip()
            if not u.lower().startswith(("http://", "https://")):
                continue
            if any(c.get("url") == u for c in rec["candidates"]):
                continue
            lbl = str(fr.get("label") or urlparse(u).netloc or "Embedded Player")[:55]
            rec["candidates"].append({
                "url": u,
                "label": f"[iframe] {lbl}",
                "strategy": "ytdlp_mux",
                "referer": page_url,
                "headers": dict(headers),
            })
            added = True

        if added and self._tabs.index(rec) == self._current_tab_index:
            self._sync_toolbar_to_current_tab()
            if not self.download_panel.isHidden():
                self.download_panel.show_sniffed_candidates(rec["candidates"])

    def _resolve_mse_temp_root(self):
        ingest_svc = getattr(self._service, "ingest_service", None) if self._service else None
        ytdlp_pipe = getattr(ingest_svc, "ytdlp_pipeline", None) if ingest_svc else None
        if ytdlp_pipe is not None and hasattr(ytdlp_pipe, "resolve_temp_root"):
            return ytdlp_pipe.resolve_temp_root()
        return utils.get_user_data_dir() / "ingest_temp"

    def _sync_mse_card_to_tab(self, rec: Dict[str, Any]) -> None:
        sess = rec.get("mse_session")
        if isinstance(sess, MseCaptureSession) and sess.active and not sess.drm_aborted:
            st = sess.get_stats()
            self.download_panel.set_mse_capture_state(
                True,
                video_bytes=st["video_bytes"],
                audio_bytes=st["audio_bytes"],
                total_bytes=st["total_bytes"],
            )
            if not self._mse_drain_timer.isActive():
                self._mse_drain_timer.start()
        else:
            self._mse_drain_timer.stop()
            self.download_panel.set_mse_capture_state(False)

    def _start_mse_capture(self) -> None:
        if not (0 <= self._current_tab_index < len(self._tabs)):
            return
        rec = self._tabs[self._current_tab_index]
        if rec.get("drm_warn"):
            self.download_panel.set_mse_capture_state(
                False,
                note=get_localized_text(
                    "browser.mse_capture_drm_aborted",
                    "DRM-protected stream detected. MSE capture aborted and temp data cleared.",
                ),
            )
            return
        old = rec.pop("mse_session", None)
        if isinstance(old, MseCaptureSession):
            old.cleanup()
        sess = MseCaptureSession(
            session_id=f"{int(self._current_tab_index)}_{secrets.token_hex(4)}",
            temp_root=self._resolve_mse_temp_root(),
            page_url=str(rec.get("url") or ""),
            title=str(rec.get("title") or "captured_stream"),
        )
        rec["mse_session"] = sess
        page = rec.get("page")
        if page is not None:
            page.runJavaScript("window.__tdriveMseSetEnabled ? window.__tdriveMseSetEnabled(true) : false;")
        self._mse_drain_timer.start()
        self.download_panel.set_mse_capture_state(True)

    def _poll_active_mse_capture(self) -> None:
        if self._disposed or not (0 <= self._current_tab_index < len(self._tabs)):
            self._mse_drain_timer.stop()
            return
        rec = self._tabs[self._current_tab_index]
        sess = rec.get("mse_session")
        if not isinstance(sess, MseCaptureSession) or not sess.active:
            self._mse_drain_timer.stop()
            return
        page = rec.get("page")
        if page is not None:
            page.runJavaScript(
                "window.__tdriveMseDrain ? window.__tdriveMseDrain() : ''",
                lambda raw, r=rec: self._on_mse_drain_result(r, raw),
            )

    def _on_mse_drain_result(self, rec: Dict[str, Any], raw_json: Any) -> None:
        if self._disposed or rec not in self._tabs or not raw_json:
            return
        sess = rec.get("mse_session")
        if not isinstance(sess, MseCaptureSession):
            return
        try:
            payload = json.loads(raw_json) if isinstance(raw_json, str) else dict(raw_json)
        except (ValueError, TypeError):
            return
        if not isinstance(payload, dict):
            return
        if payload.get("drm"):
            self._on_tab_drm_detected(rec, "DRM detected during MSE capture")
            return
        for ch in payload.get("chunks") or []:
            if not isinstance(ch, dict):
                continue
            b64 = ch.get("b64") or ""
            if not b64:
                continue
            try:
                raw_bytes = base64.b64decode(b64)
            except Exception:
                continue
            sess.append_chunk(str(ch.get("trackId") or "t_0"), str(ch.get("mime") or ""), raw_bytes)
        if self._tabs.index(rec) == self._current_tab_index and sess.active:
            st = sess.get_stats()
            self.download_panel.set_mse_capture_state(
                True,
                video_bytes=st["video_bytes"],
                audio_bytes=st["audio_bytes"],
                total_bytes=st["total_bytes"],
            )

    def _stop_and_save_mse_capture(self, save_opts: Dict[str, Any]) -> None:
        if not (0 <= self._current_tab_index < len(self._tabs)):
            return
        rec = self._tabs[self._current_tab_index]
        sess = rec.get("mse_session")
        if not isinstance(sess, MseCaptureSession):
            self._mse_drain_timer.stop()
            self.download_panel.set_mse_capture_state(False)
            return
        self._mse_drain_timer.stop()
        page = rec.get("page")
        if page is not None:
            def _after_final_drain(raw_json, r=rec, opts=dict(save_opts or {})):
                self._on_mse_drain_result(r, raw_json)
                page.runJavaScript("if (window.__tdriveMseSetEnabled) window.__tdriveMseSetEnabled(false);")
                self._finalize_mse_save(r, opts)

            page.runJavaScript(
                "window.__tdriveMseDrain ? window.__tdriveMseDrain() : ''",
                _after_final_drain,
            )
        else:
            self._finalize_mse_save(rec, dict(save_opts or {}))

    def _finalize_mse_save(self, rec: Dict[str, Any], save_opts: Dict[str, Any]) -> None:
        sess = rec.pop("mse_session", None)
        if not isinstance(sess, MseCaptureSession):
            self.download_panel.set_mse_capture_state(False)
            return
        if sess.drm_aborted:
            sess.cleanup()
            self.download_panel.set_mse_capture_state(
                False,
                note=get_localized_text(
                    "browser.mse_capture_drm_aborted",
                    "DRM-protected stream detected. MSE capture aborted and temp data cleared.",
                ),
            )
            return
        st = sess.get_stats()
        if int(st.get("total_bytes") or 0) <= 0:
            sess.cleanup()
            self.download_panel.set_mse_capture_state(
                False,
                note=get_localized_text(
                    "browser.mse_capture_empty",
                    "No MSE segments captured yet. Play the video while capturing first.",
                ),
            )
            return
        self.download_panel.set_mse_capture_state(False)
        if (
            self._service
            and hasattr(self._service, "enqueue_mse_mux_ingest")
            and self._loop
            and self._loop.is_running()
        ):
            asyncio.run_coroutine_threadsafe(
                self._service.enqueue_mse_mux_ingest(sess, **save_opts),
                self._loop,
            )
        else:
            sess.cleanup()

    def _cancel_mse_capture(self) -> None:
        self._mse_drain_timer.stop()
        if 0 <= self._current_tab_index < len(self._tabs):
            rec = self._tabs[self._current_tab_index]
            sess = rec.pop("mse_session", None)
            if isinstance(sess, MseCaptureSession):
                sess.active = False
                sess.cleanup()
            page = rec.get("page")
            if page is not None:
                page.runJavaScript("if (window.__tdriveMseSetEnabled) window.__tdriveMseSetEnabled(false);")
        self.download_panel.set_mse_capture_state(False)

    def _on_download_intercepted(self, url: str, suggested: str) -> None:
        self.set_panel_expanded(True)
        self.download_panel.show_parsed_result({
            "success": True,
            "strategy": "memory_stream",
            "url": url,
            "title": suggested or urlparse(url).path.rsplit("/", 1)[-1] or "Download",
        })

    def _on_batch_urls_submitted(self, items: List[Any]) -> None:
        if not items:
            return
        self.set_panel_expanded(True)
        self.download_panel.show_batch_urls(items)

    def _on_bookmarks_changed(self, bookmarks: List[Dict[str, str]]) -> None:
        self._bookmarks = list(bookmarks)
        for rec in self._tabs:
            if isinstance(rec.get("widget"), NewTabWidget):
                rec["widget"].set_bookmarks(self._bookmarks)
        self._save_state()

    def _on_omnibox_submit(self) -> None:
        raw = self._omnibox.text().strip()
        if not raw:
            return
        self.route_and_open(raw)

    def route_and_open(self, raw_input: str, title: str = "") -> Dict[str, Any]:
        """Classify omnibox/external URL in <10ms and dispatch to telegram, direct_ingest, search, or web_browse."""
        res = IngestUrlRouter.classify(raw_input)
        route = res["route"]
        if route == "telegram":
            self.telegram_link_requested.emit(res["url"])
            return res

        idx = self._current_tab_index
        rec = self._tabs[idx] if 0 <= idx < len(self._tabs) else self._tabs[self.open_new_tab()]

        if route == "search":
            search_url = f"https://www.google.com/search?q={quote_plus(res['query'])}"
            self.navigate_tab_record(rec, search_url)
            return res

        target_url = res["url"]
        if route == "direct_ingest":
            self.set_panel_expanded(True)
            self._schedule_parse_url(target_url, fallback_title=title)
        else:
            self.navigate_tab_record(rec, target_url)
        return res

    def _schedule_parse_url(
        self,
        url: str,
        fallback_title: str = "",
        referer: str = "",
        extra_headers: Optional[Dict[str, str]] = None,
    ) -> None:
        self.download_panel.show_parsing_state(url, title=fallback_title)
        if not self._service or not self._loop or not self._loop.is_running():
            self._on_parse_result_ready(
                url,
                {
                    "success": True,
                    "url": url,
                    "strategy": DownloadPanelWidget._infer_strategy(url),
                    "title": fallback_title or url,
                },
            )
            return

        effective_referer = referer
        effective_extra = dict(extra_headers or {})
        if 0 <= self._current_tab_index < len(self._tabs):
            rec = self._tabs[self._current_tab_index]
            for cand in rec.get("candidates") or []:
                if cand.get("url") == url:
                    if not effective_referer and cand.get("referer"):
                        effective_referer = str(cand["referer"])
                    if isinstance(cand.get("headers"), dict) and not effective_extra:
                        effective_extra = dict(cand["headers"])
                    break
            if not effective_referer:
                tab_url = str(rec.get("url") or "").strip()
                if tab_url.lower().startswith(("http://", "https://")):
                    effective_referer = tab_url
        cookies, headers = self._build_request_context(
            url,
            referer=effective_referer,
            extra_headers=effective_extra,
        )
        pass_context = self._callable_accepts_kwargs(self._service.parse_ingest_url, ("cookies", "headers"))

        async def _do_parse():
            try:
                if pass_context:
                    res = await self._service.parse_ingest_url(url, cookies=cookies, headers=headers)
                else:
                    res = await self._service.parse_ingest_url(url)
            except Exception as exc:
                logger.warning("Ingest URL parse failed for %s: %s", url, exc)
                res = {"success": False, "url": url}
            if not isinstance(res, dict):
                res = {"success": False, "url": url}
            if not res.get("url"):
                res["url"] = url
            if not res.get("title") and fallback_title:
                res["title"] = fallback_title
            if not res.get("strategy"):
                res["strategy"] = DownloadPanelWidget._infer_strategy(url)
            # Marshal parsed metadata safely from the asyncio worker thread back to the Qt GUI thread
            self._parse_result_ready.emit(url, res)

        asyncio.run_coroutine_threadsafe(_do_parse(), self._loop)

    def _on_parse_result_ready(self, url: str, res: Dict[str, Any]) -> None:
        clean_url = str(url or "").strip()
        payload = dict(res or {})
        if not payload.get("url"):
            payload["url"] = clean_url
        active_url = ""
        active_rec = None
        if 0 <= self._current_tab_index < len(self._tabs):
            active_rec = self._tabs[self._current_tab_index]
            active_url = str(active_rec.get("url") or "").strip()
        for rec in self._tabs:
            if rec.get("url") == clean_url or rec.get("parsing_url") == clean_url:
                if rec.get("parsing_url") == clean_url:
                    rec["parsing_url"] = ""
                if rec.get("url") == clean_url:
                    rec["parsed_meta"] = payload
                    if payload.get("title"):
                        for cand in rec.get("candidates") or []:
                            if cand.get("is_page") and cand.get("url") == clean_url:
                                cand["label"] = str(payload["title"])
        if not self.download_panel.isHidden() and (
            not active_url or active_url == clean_url or self.download_panel._current_url == clean_url
        ):
            self.download_panel.show_parsed_result(payload)
        if (
            active_rec is not None
            and not active_url
            and payload.get("success") is False
            and payload.get("fallback_web")
            and clean_url.lower().startswith(("http://", "https://"))
        ):
            active_rec["parsed_meta"] = payload
            active_rec["_fallback_nav_url"] = clean_url
            self.navigate_tab_record(active_rec, clean_url)

    def _on_ingest_submitted(self, payload: Dict[str, Any]) -> None:
        if not (self._service and self._loop and self._loop.is_running()):
            return
        req = dict(payload)
        target_url = str(req.get("url") or "").strip()
        if target_url and self._callable_accepts_kwargs(self._service.enqueue_web_ingest, ("cookies", "headers")):
            referer = ""
            extra_headers: Dict[str, str] = {}
            if 0 <= self._current_tab_index < len(self._tabs):
                rec = self._tabs[self._current_tab_index]
                for cand in rec.get("candidates") or []:
                    if cand.get("url") == target_url:
                        if cand.get("referer"):
                            referer = str(cand["referer"])
                        if isinstance(cand.get("headers"), dict):
                            extra_headers = dict(cand["headers"])
                        break
                if not referer:
                    tab_url = str(rec.get("url") or "").strip()
                    if tab_url.lower().startswith(("http://", "https://")):
                        referer = tab_url
            cookies, headers = self._build_request_context(target_url, referer=referer, extra_headers=extra_headers)
            if cookies and not req.get("cookies"):
                req["cookies"] = cookies
            if headers and not req.get("headers"):
                req["headers"] = headers
        asyncio.run_coroutine_threadsafe(self._service.enqueue_web_ingest(**req), self._loop)

    def _on_folder_create_requested(self, name: str, parent_id: int) -> None:
        if not self._service or not self._loop or not self._loop.is_running():
            return

        async def _create():
            res = await self._service.create_folder(parent_id, name)
            if res and res.get("success"):
                self._folders_ready.emit()

        asyncio.run_coroutine_threadsafe(_create(), self._loop)

    def _go_back(self) -> None:
        if 0 <= self._current_tab_index < len(self._tabs) and self._tabs[self._current_tab_index].get("view"):
            self._tabs[self._current_tab_index]["view"].back()

    def _go_forward(self) -> None:
        if 0 <= self._current_tab_index < len(self._tabs) and self._tabs[self._current_tab_index].get("view"):
            self._tabs[self._current_tab_index]["view"].forward()

    def _reload_current(self) -> None:
        if 0 <= self._current_tab_index < len(self._tabs) and self._tabs[self._current_tab_index].get("view"):
            self._tabs[self._current_tab_index]["view"].reload()

    def clear_browser_session(self) -> None:
        """One-click wipe cookies + HTTP cache inside isolated WebEngine profile."""
        self._browser_ctx.clear_browser_session()

    def _load_state_and_restore_lazy_tabs(self) -> None:
        self._state_store.state_path = self._state_path
        state = self._state_store.load()
        if state["bookmarks"]:
            self._bookmarks = state["bookmarks"]
        saved_tabs: List[Dict[str, str]] = state["tabs"]
        active_idx = int(state["active_index"] or 0)

        if not saved_tabs:
            self.open_new_tab()
            return

        default_title = get_localized_text("browser.new_tab", "New Tab")
        for idx, t in enumerate(saved_tabs):
            url = str(t.get("url") or "")
            title = str(t.get("title") or (urlparse(url).netloc if url else default_title) or default_title)
            rec = self._create_tab_record(url=url, title=title, lazy=True)
            self._append_tab_record(rec)
            if idx == active_idx:
                self._materialize_tab(rec, force_webview=bool(url))

        safe_idx = max(0, min(active_idx, len(self._tabs) - 1))
        self._set_current_tab(safe_idx)

    def _save_state(self) -> None:
        if self._disposed:
            return
        self._state_store.state_path = self._state_path
        self._state_store.save(self._bookmarks, self._tabs, self._current_tab_index)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._update_audio_mute_states()

    def hideEvent(self, event) -> None:
        super().hideEvent(event)
        StyledTooltipManager.instance().hide_tooltip()
        self._update_audio_mute_states()

    def apply_theme(self, theme: str) -> None:
        """Apply exact Cool Porcelain / Matte Charcoal shell, canvas, tab, and omnibox tokens."""
        is_dark = str(theme or "light").lower() == "dark"
        self._theme = "dark" if is_dark else "light"
        StyledTooltipManager.instance().set_theme(self._theme)
        self.nav_rail.apply_theme(self._theme)
        self.download_panel.apply_theme(self._theme)
        for rec in self._tabs:
            if isinstance(rec.get("widget"), NewTabWidget):
                rec["widget"].apply_theme(self._theme)

        if is_dark:
            shell_bg, canvas_bg, subtle_bg, hover_bg = "#15181F", "#1C2029", "#232834", "#2B3140"
            border, border_strong = "rgba(210, 220, 238, 0.08)", "rgba(210, 220, 238, 0.14)"
            fg, sec_fg = "#C6CDD8", "#909AA8"
            accent, accent_soft, accent_border = "#4F86E8", "rgba(79, 134, 232, 0.16)", "rgba(100, 150, 238, 0.34)"
        else:
            shell_bg, canvas_bg, subtle_bg, hover_bg = "#F3F5F9", "#FFFFFF", "#F7F9FC", "#EEF2F7"
            border, border_strong = "rgba(15, 23, 42, 0.08)", "rgba(15, 23, 42, 0.14)"
            fg, sec_fg = "#0F172A", "#475569"
            accent, accent_soft, accent_border = "#2563EB", "rgba(37, 99, 235, 0.10)", "rgba(37, 99, 235, 0.28)"

        self._new_tab_btn.setIcon(get_svg_icon("plus", sec_fg, 14))
        self._back_btn.setIcon(get_svg_icon("back", sec_fg, 15))
        self._fwd_btn.setIcon(get_svg_icon("forward", sec_fg, 15))
        self._reload_btn.setIcon(get_svg_icon("reload", sec_fg, 15))
        self._sniff_badge_btn.setIcon(get_svg_icon("download", accent, 14))
        self._clear_session_btn.setIcon(get_svg_icon("broom", sec_fg, 14))
        self._toggle_panel_btn.setIcon(get_svg_icon("panel", sec_fg, 14))
        for i, chip in enumerate(self._tab_chips):
            chip.apply_icons(is_dark, i == self._current_tab_index)

        self.setStyleSheet(
            f"""
            WebBrowserWorkspace {{
                background-color: {shell_bg};
                font-family: 'Segoe UI Variable', 'Inter', 'Noto Sans TC', 'Microsoft JhengHei UI', sans-serif;
            }}
            QFrame#browserCanvas {{
                background-color: {canvas_bg};
                border: 1px solid {border};
                border-radius: 16px;
            }}
            QFrame#browserTabRow {{
                background-color: {canvas_bg};
                border-top-left-radius: 16px;
                border-top-right-radius: 16px;
            }}
            QFrame#browserNavRow {{
                background-color: {canvas_bg};
                border-bottom: 1px solid {border};
            }}
            QFrame#browserTabChip {{
                background-color: transparent;
                border: 1px solid transparent;
                border-radius: 8px;
            }}
            QFrame#browserTabChip:hover {{
                background-color: {hover_bg};
            }}
            QFrame#browserTabChip[active="true"] {{
                background-color: {subtle_bg};
                border: 1px solid {border};
            }}
            QLabel#browserTabChipLabel {{
                color: {fg};
                font-size: 12px;
                font-weight: 500;
            }}
            QFrame#browserTabChip[active="true"] QLabel#browserTabChipLabel {{
                font-weight: 600;
            }}
            QPushButton#browserTabChipClose {{
                border: none;
                border-radius: 9px;
                background: transparent;
                padding: 0;
            }}
            QPushButton#browserTabChipClose:hover {{
                background-color: {border_strong};
            }}
            QLineEdit#browserOmnibox {{
                background-color: {subtle_bg};
                color: {fg};
                border: 1px solid {border};
                border-radius: 10px;
                padding: 4px 12px;
                font-size: 13px;
            }}
            QLineEdit#browserOmnibox:focus {{
                background-color: {canvas_bg};
                border: 1px solid {accent};
            }}
            QPushButton#browserIconBtn {{
                background: transparent;
                border: 1px solid transparent;
                border-radius: 8px;
                color: {sec_fg};
            }}
            QPushButton#browserIconBtn:hover {{
                background-color: {hover_bg};
            }}
            QPushButton#browserActionBtn {{
                background-color: {subtle_bg};
                color: {sec_fg};
                border: 1px solid {border};
                border-radius: 8px;
                padding: 0 11px;
                font-size: 12px;
                font-weight: 500;
            }}
            QPushButton#browserActionBtn:hover {{
                background-color: {hover_bg};
                color: {fg};
                border-color: {border_strong};
            }}
            QPushButton#browserSniffBadge {{
                background-color: {subtle_bg};
                color: {sec_fg};
                border: 1px solid {border};
                border-radius: 8px;
                padding: 0 11px;
                font-size: 12px;
                font-weight: 600;
            }}
            QPushButton#browserSniffBadge[hasMedia="true"] {{
                background-color: {accent_soft};
                color: {accent};
                border: 1px solid {accent_border};
            }}
            QPushButton#browserSniffBadge:hover {{
                background-color: {hover_bg};
            }}
            """
        )

    def play_enter_animation(self) -> None:
        """Play a pure-Qt in-canvas fade-in when entering Browser on a New Tab surface."""
        if not (0 <= self._current_tab_index < len(self._tabs)):
            return
        widget = self._tabs[self._current_tab_index].get("widget")
        if isinstance(widget, NewTabWidget):
            widget.play_enter_animation()

    def dispose(self) -> None:
        """Persist state, dispose all QWebEngineView/QWebEnginePage instances, then clean profile."""
        if self._disposed:
            return
        self._mse_drain_timer.stop()
        StyledTooltipManager.instance().hide_tooltip()
        self._save_state()
        self._disposed = True
        for rec in list(self._tabs):
            self._dispose_tab_record(rec)
        self._tabs.clear()
        self._tab_chips.clear()
        self._browser_ctx.dispose()
