"""Full-viewport native WebBrowserWorkspace matching TDrive's 56px rail + rounded canvas shell."""

import asyncio
import logging
import threading
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote_plus, urlparse

from PySide6.QtCore import QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWebEngineCore import QWebEnginePage
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from core_app.application.ingest.mse_capture import MseCaptureSession
from core_app.application.ingest.url_router import IngestUrlRouter
from core_app.core import utils
from core_app.core.errors import ErrorCode
from core_app.core.settings_manager import get_localized_text
from core_app.presentation.native_ui.workspace.browser_mse_controller import BrowserMseMixin
from core_app.presentation.native_ui.workspace.browser_parse_coordinator import BrowserParseMixin
from core_app.presentation.native_ui.workspace.browser_state_store import BrowserStateStore
from core_app.presentation.native_ui.workspace.browser_tab_widgets import (
    _BrowserTabChip,
    _IsolatedWebPage,
)
from core_app.presentation.native_ui.workspace.browser_theme import apply_workspace_theme
from core_app.presentation.native_ui.workspace.download_panel_widget import DownloadPanelWidget
from core_app.presentation.native_ui.workspace.isolated_profile import IsolatedBrowserContext
from core_app.presentation.native_ui.workspace.new_tab_widget import NewTabWidget
from core_app.presentation.native_ui.workspace.styled_tooltip import (
    StyledTooltipManager,
    set_styled_tooltip,
)
from core_app.presentation.native_ui.workspace.workspace_nav_rail import WorkspaceNavRail

logger = logging.getLogger(__name__)


class WebBrowserWorkspace(BrowserMseMixin, BrowserParseMixin, QWidget):
    """Two-row Web Browser Workspace aligned with .app-container (0, 8, 8, 8) and 16px rounded canvas."""

    return_to_web_nav = Signal(str)
    return_to_web_utility = Signal(str)
    telegram_link_requested = Signal(str)
    fullscreen_toggled = Signal(bool)
    _parse_result_ready = Signal(str, dict)
    _folders_ready = Signal()
    _tool_status_updated = Signal(str, bool)
    _tools_ensure_finished = Signal(bool, str)
    _candidate_drm_detected = Signal(object, str)
    _candidate_meta_updated = Signal(object, str, dict)
    _mse_state_changed = Signal(bool, int, int, int, str)
    _ingest_submit_result = Signal(dict)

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
        self._is_web_fullscreen = False
        self._pre_fs_panel_visible = False
        self._ctx_cache_lock = threading.Lock()
        self._request_headers_cache: Dict[str, Tuple[str, Dict[str, str]]] = {}

        self._build_ui()
        self._tool_status_updated.connect(self.download_panel.set_tool_status)
        self._tools_ensure_finished.connect(self._on_tools_ensure_finished)
        self._candidate_drm_detected.connect(self._on_tab_drm_detected)
        self._candidate_meta_updated.connect(self._on_candidate_meta_updated)
        self._mse_state_changed.connect(self._on_mse_state_changed)
        self._ingest_submit_result.connect(self._on_ingest_submit_result)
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
        outer = QHBoxLayout(self)
        outer.setContentsMargins(0, 8, 8, 8)
        outer.setSpacing(0)
        self._outer_layout = outer

        self.nav_rail = WorkspaceNavRail(self)
        self.nav_rail.nav_selected.connect(self._on_rail_nav_selected)
        self.nav_rail.utility_clicked.connect(self.return_to_web_utility.emit)
        outer.addWidget(self.nav_rail)

        self._canvas = QFrame(self)
        self._canvas.setObjectName("browserCanvas")
        canvas_layout = QVBoxLayout(self._canvas)
        canvas_layout.setContentsMargins(0, 0, 0, 0)
        canvas_layout.setSpacing(0)

        tab_row = QFrame(self._canvas)
        tab_row.setObjectName("browserTabRow")
        self._tab_row = tab_row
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

        nav_row = QFrame(self._canvas)
        nav_row.setObjectName("browserNavRow")
        self._nav_row = nav_row
        nr_layout = QHBoxLayout(nav_row)
        nr_layout.setContentsMargins(12, 4, 12, 10)
        nr_layout.setSpacing(8)

        self._back_btn = self._make_icon_btn(nav_row, 32, 15, self._go_back)
        self._fwd_btn = self._make_icon_btn(nav_row, 32, 15, self._go_forward)
        self._reload_btn = self._make_icon_btn(nav_row, 32, 15, self._reload_current)

        self._omnibox = QLineEdit(nav_row)
        self._omnibox.setObjectName("browserOmnibox")
        self._omnibox.setFixedHeight(34)
        self._omnibox.returnPressed.connect(self._on_omnibox_submit)

        self._sniff_badge_btn = self._make_action_btn(
            nav_row, "browserSniffBadge", self.toggle_panel
        )
        self._clear_session_btn = self._make_action_btn(
            nav_row, "browserActionBtn", self._on_clear_session_clicked
        )

        nr_layout.addWidget(self._back_btn)
        nr_layout.addWidget(self._fwd_btn)
        nr_layout.addWidget(self._reload_btn)
        nr_layout.addWidget(self._omnibox, 1)
        nr_layout.addWidget(self._sniff_badge_btn)
        nr_layout.addWidget(self._clear_session_btn)
        canvas_layout.addWidget(nav_row)

        self._tab_stack = QStackedWidget(self._canvas)
        canvas_layout.addWidget(self._tab_stack, 1)

        self.download_panel = DownloadPanelWidget(parent=self)
        self.download_panel.collapse_requested.connect(lambda: self.set_panel_expanded(False))
        self.download_panel.ingest_submitted.connect(self._on_ingest_submitted)
        self.download_panel.folder_create_requested.connect(self._on_folder_create_requested)
        self.download_panel.hide()

        outer.addWidget(self._canvas, 1)

    @staticmethod
    def _make_icon_btn(parent, btn_size: int, icon_size: int, slot) -> QPushButton:
        btn = QPushButton("", parent)
        btn.setObjectName("browserIconBtn")
        btn.setFixedSize(btn_size, btn_size)
        btn.setIconSize(QSize(icon_size, icon_size))
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.clicked.connect(slot)
        return btn

    @staticmethod
    def _make_action_btn(parent, object_name: str, slot) -> QPushButton:
        btn = QPushButton("", parent)
        btn.setObjectName(object_name)
        btn.setFixedHeight(32)
        btn.setIconSize(QSize(14, 14))
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.clicked.connect(slot)
        return btn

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
        sc_new = QShortcut(QKeySequence("Ctrl+T"), self)
        sc_new.activated.connect(lambda: self.open_new_tab())
        sc_close = QShortcut(QKeySequence("Ctrl+W"), self)
        sc_close.activated.connect(lambda: self.close_tab(self._current_tab_index))
        sc_omni = QShortcut(QKeySequence("Ctrl+L"), self)
        sc_omni.activated.connect(self._focus_omnibox)
        sc_next = QShortcut(QKeySequence("Ctrl+Tab"), self)
        sc_next.activated.connect(lambda: self._cycle_tab(1))
        sc_prev = QShortcut(QKeySequence("Ctrl+Shift+Tab"), self)
        sc_prev.activated.connect(lambda: self._cycle_tab(-1))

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
        if expanded:
            self._refresh_panel_folders()
            self._sync_panel_to_current_tab()
            self.download_panel.show_centered_on(self.window() or self)
            if self._has_missing_ingest_tools():
                self._trigger_ensure_ingest_tools()
            self._maybe_parse_active_tab()
            if 0 <= self._current_tab_index < len(self._tabs):
                rec = self._tabs[self._current_tab_index]
                if not rec.get("parsed_meta") and rec.get("page") is not None:
                    self._scan_tab_dom_media(rec)
        else:
            self.download_panel.hide()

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
        page.fullScreenRequested.connect(self._on_page_fullscreen_requested)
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
        if self._is_web_fullscreen and index == self._current_tab_index:
            self._set_web_fullscreen(False)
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
            mse_sess.cleanup_async(loop=self._loop)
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

    def _sync_panel_to_current_tab(self) -> None:
        if not (0 <= self._current_tab_index < len(self._tabs)):
            self.download_panel.reset_source()
            self.download_panel.set_mse_capture_state(False)
            return
        rec = self._tabs[self._current_tab_index]
        self.download_panel.set_drm_warning(rec.get("drm_warn") or "")
        self._sync_mse_card_to_tab(rec)
        url = str(rec.get("url") or "").strip()
        page_title = self._get_tab_page_title(rec)
        self.download_panel.set_page_title(page_title)
        parsed_meta = rec.get("parsed_meta")
        if isinstance(parsed_meta, dict) and parsed_meta.get("url") == url and url:
            self.download_panel.show_parsed_result(parsed_meta)
        elif rec.get("candidates"):
            self.download_panel.show_sniffed_candidates(rec["candidates"], page_title=page_title)
        elif rec.get("parsing_url"):
            self.download_panel.show_parsing_state(rec["parsing_url"], title=page_title)
        else:
            self.download_panel.reset_source()

    @staticmethod
    def _get_tab_page_title(rec: Dict[str, Any]) -> str:
        """Return the webpage title when it is not empty, a raw URL, or a tab placeholder."""
        raw = str(rec.get("title") or "").strip()
        if not raw:
            return ""
        url = str(rec.get("url") or "").strip()
        if raw == url or raw.lower().startswith(("http://", "https://")):
            return ""
        placeholders = {
            get_localized_text("browser.new_tab", "New Tab"),
            get_localized_text("browser.loading", "Loading..."),
            "New Tab",
            "Loading...",
        }
        return "" if raw in placeholders else raw

    def _on_tab_url_changed(self, rec: Dict[str, Any], new_url: str) -> None:
        if rec.get("url") != new_url:
            mse_sess = rec.pop("mse_session", None)
            if isinstance(mse_sess, MseCaptureSession):
                mse_sess.active = False
                mse_sess.cleanup_async(loop=self._loop)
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
            if idx == self._current_tab_index and self.download_panel.isVisible():
                page_title = self._get_tab_page_title(rec)
                self.download_panel.set_page_title(page_title)
                if rec.get("candidates"):
                    self.download_panel.show_sniffed_candidates(rec["candidates"], page_title=page_title)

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

    def _remember_request_context(
        self, url: str, referer: str = "", extra_headers: Optional[Dict[str, str]] = None
    ) -> None:
        clean_url = str(url or "").strip()
        if not clean_url:
            return
        safe_extra = {
            str(k): str(v)
            for k, v in (extra_headers or {}).items()
            if str(k).lower() != "cookie" and v
        }
        with self._ctx_cache_lock:
            self._request_headers_cache[clean_url] = (str(referer or "").strip(), safe_extra)
            while len(self._request_headers_cache) > 128:
                oldest = next(iter(self._request_headers_cache))
                self._request_headers_cache.pop(oldest, None)

    def get_request_context_for_url(self, url: str) -> Tuple[List[Dict[str, Any]], Dict[str, str]]:
        """Thread-safe lookup returning live cookies and cached Referer/headers for retry/resume."""
        clean_url = str(url or "").strip()
        if not clean_url:
            return [], {}
        with self._ctx_cache_lock:
            referer, extra_headers = self._request_headers_cache.get(clean_url, ("", {}))
            extra_headers = dict(extra_headers)
        cookies, headers = self._build_request_context(
            clean_url, referer=referer, extra_headers=extra_headers
        )
        return cookies, headers

    def _on_mse_state_changed(
        self, active: bool, video_bytes: int, audio_bytes: int, total_bytes: int, note: str
    ) -> None:
        if self._disposed:
            return
        self.download_panel.set_mse_capture_state(
            active,
            video_bytes=video_bytes,
            audio_bytes=audio_bytes,
            total_bytes=total_bytes,
            note=note,
        )

    def _on_ingest_submit_result(self, res: Dict[str, Any]) -> None:
        if self._disposed or not isinstance(res, dict):
            return
        if res.get("success"):
            self.download_panel.clear_tool_status()
            return
        err_code = str(res.get("error_code") or ErrorCode.TASK_FAILED)
        if err_code == ErrorCode.ITEM_ALREADY_EXISTS and isinstance(res.get("duplicate"), dict):
            self.download_panel.show_duplicate_warning(str(res["duplicate"].get("file_name") or ""))
            return
        prefix = get_localized_text("common.error", "Error")
        detail = str(res.get("error_detail") or res.get("detail") or "").strip()
        msg = f"{prefix}: {err_code}" if not detail else f"{prefix}: {err_code} ({detail})"
        self.download_panel.set_tool_status(msg, is_error=True)

    def _on_ingest_submitted(self, payload: Dict[str, Any]) -> None:
        if not (self._service and self._loop and self._loop.is_running()):
            return
        req = dict(payload)
        target_url = str(req.get("url") or "").strip()
        if target_url and self._callable_accepts_kwargs(self._service.enqueue_web_ingest, ("cookies", "headers")):
            referer, extra_headers = self._lookup_candidate_context(target_url)
            self._remember_request_context(target_url, referer=referer, extra_headers=extra_headers)
            cookies, headers = self._build_request_context(
                target_url, referer=referer, extra_headers=extra_headers
            )
            if cookies and not req.get("cookies"):
                req["cookies"] = cookies
            if headers and not req.get("headers"):
                req["headers"] = headers

        async def _do_enqueue() -> None:
            try:
                res = await self._service.enqueue_web_ingest(**req)
            except Exception as exc:
                logger.warning("Web ingest enqueue failed for %s: %s", target_url, exc)
                res = {"success": False, "error_code": ErrorCode.TASK_FAILED, "detail": str(exc)}
            if not self._disposed and isinstance(res, dict):
                self._ingest_submit_result.emit(res)

        asyncio.run_coroutine_threadsafe(_do_enqueue(), self._loop)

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

    def _on_clear_session_clicked(self) -> None:
        """Prompt for confirmation before wiping isolated browser cookies and HTTP cache."""
        title = get_localized_text("browser.dialog_clear_session_title", "Clear Browser Session")
        msg = get_localized_text(
            "browser.dialog_clear_session_msg",
            "This will sign you out of all websites opened in the built-in browser and clear its HTTP cache.\n\n"
            "Your Telegram login, cloud files, bookmarks, and open tabs will not be affected.",
        )
        reply = QMessageBox.question(
            self.window() or self,
            title,
            msg,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        if reply == QMessageBox.StandardButton.Yes:
            self.clear_browser_session()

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

    def _on_page_fullscreen_requested(self, request) -> None:
        """Accept HTML5 fullscreen requests from web pages and toggle workspace chrome."""
        toggle_on = bool(request.toggleOn())
        request.accept()
        self._set_web_fullscreen(toggle_on)

    def _set_web_fullscreen(self, enabled: bool) -> None:
        """Hide/restore workspace chrome when an embedded HTML5 video enters or exits fullscreen."""
        target = bool(enabled)
        if target == self._is_web_fullscreen:
            return
        self._is_web_fullscreen = target
        if target:
            self._pre_fs_panel_visible = not self.download_panel.isHidden()
            self._outer_layout.setContentsMargins(0, 0, 0, 0)
            self.nav_rail.hide()
            self._tab_row.hide()
            self._nav_row.hide()
            self.download_panel.hide()
        else:
            self._outer_layout.setContentsMargins(0, 8, 8, 8)
            self.nav_rail.show()
            self._tab_row.show()
            self._nav_row.show()
            self.download_panel.setVisible(self._pre_fs_panel_visible)
        self.fullscreen_toggled.emit(target)

    def _pause_all_media(self) -> None:
        """Pause active HTML5 video/audio elements in materialized tabs when workspace is hidden."""
        pause_js = "document.querySelectorAll('video, audio').forEach((m) => { try { if (!m.paused) m.pause(); } catch (_e) {} });"
        for rec in self._tabs:
            page = rec.get("page")
            if page is not None:
                page.runJavaScript(pause_js)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._update_audio_mute_states()

    def hideEvent(self, event) -> None:
        super().hideEvent(event)
        StyledTooltipManager.instance().hide_tooltip()
        if not self._disposed:
            if self._is_web_fullscreen:
                self._set_web_fullscreen(False)
            if self.download_panel.isVisible():
                self.download_panel.hide()
            self._pause_all_media()
        self._update_audio_mute_states()

    def apply_theme(self, theme: str) -> None:
        """Apply exact Cool Porcelain / Matte Charcoal shell, canvas, tab, and omnibox tokens."""
        apply_workspace_theme(self, theme)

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
        if self._is_web_fullscreen:
            self._set_web_fullscreen(False)
        StyledTooltipManager.instance().hide_tooltip()
        self._save_state()
        self._disposed = True
        for rec in list(self._tabs):
            self._dispose_tab_record(rec)
        self._tabs.clear()
        self._tab_chips.clear()
        self.download_panel.hide()
        self.download_panel.deleteLater()
        self._browser_ctx.dispose()


__all__ = [
    "MseCaptureSession",
    "WebBrowserWorkspace",
    "_BrowserTabChip",
    "_IsolatedWebPage",
]
