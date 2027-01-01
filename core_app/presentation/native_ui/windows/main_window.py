import asyncio
import base64
import json
import logging
import re
import sys
import time
from typing import Any, Optional

from PySide6.QtCore import QBuffer, QEvent, QIODevice, Qt, QTimer, QUrl, Signal
from PySide6.QtWebChannel import QWebChannel
from PySide6.QtWidgets import (
    QApplication,
    QMainWindow,
    QMessageBox,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)
from PySide6.QtGui import QCloseEvent, QColor, QIcon, QPalette, QPixmap
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtWebEngineCore import QWebEngineSettings, QWebEngineUrlRequestInterceptor

from core_app.core.settings_manager import SettingsManager, get_localized_text
from core_app.core.utils import get_resource_path
from core_app.presentation.native_ui.windows.caption_bar import (
    CustomTitleBar,
    _CaptionButton as _CaptionButton,
)
from core_app.presentation.native_ui.windows.win32_frameless import (
    _HTBOTTOM as _HTBOTTOM,
    _HTBOTTOMLEFT as _HTBOTTOMLEFT,
    _HTBOTTOMRIGHT as _HTBOTTOMRIGHT,
    _HTCAPTION as _HTCAPTION,
    _HTLEFT as _HTLEFT,
    _HTRIGHT as _HTRIGHT,
    _HTTOP as _HTTOP,
    _HTTOPLEFT as _HTTOPLEFT,
    _HTTOPRIGHT as _HTTOPRIGHT,
    _HWND_NOTOPMOST,
    _HWND_TOPMOST,
    _MARGINS as _MARGINS,
    _MONITORINFO as _MONITORINFO,
    _NCCALCSIZE_PARAMS as _NCCALCSIZE_PARAMS,
    _SWP_NOMOVE,
    _SWP_NOSIZE,
    _SWP_SHOWWINDOW,
    _WM_ERASEBKGND as _WM_ERASEBKGND,
    _WM_NCACTIVATE as _WM_NCACTIVATE,
    _WM_NCCALCSIZE as _WM_NCCALCSIZE,
    _WM_NCHITTEST as _WM_NCHITTEST,
    _dwmapi as _dwmapi,
    _get_win32_frame_insets as _get_win32_frame_insets,
    _user32,
    Win32FramelessMixin,
)
from core_app.presentation.web_bridge.app_service import TDriveService
from core_app.presentation.web_bridge.api_bridge import Bridge

logger = logging.getLogger(__name__)

__all__ = [
    "LocalMediaRequestInterceptor",
    "MainWindow",
    "TDriveWebEngineView",
    "_CaptionButton",
    "_HTBOTTOM",
    "_HTBOTTOMLEFT",
    "_HTBOTTOMRIGHT",
    "_HTCAPTION",
    "_HTLEFT",
    "_HTRIGHT",
    "_HTTOP",
    "_HTTOPLEFT",
    "_HTTOPRIGHT",
    "_MARGINS",
    "_MONITORINFO",
    "_NCCALCSIZE_PARAMS",
    "_WM_ERASEBKGND",
    "_WM_NCACTIVATE",
    "_WM_NCCALCSIZE",
    "_WM_NCHITTEST",
    "_dwmapi",
    "_get_win32_frame_insets",
]


class TDriveWebEngineView(QWebEngineView):
    """WebEngine view that intercepts OS local file drops with real host paths."""

    local_paths_dropped = Signal(list)
    local_drag_state_changed = Signal(bool)
    _DROP_EVENTS = (QEvent.Type.DragEnter, QEvent.Type.DragMove, QEvent.Type.DragLeave, QEvent.Type.Drop)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._external_drag_active = False
        self._drag_leave_timer = QTimer(self)
        self._drag_leave_timer.setSingleShot(True)
        self._drag_leave_timer.setInterval(60)
        self._drag_leave_timer.timeout.connect(lambda: self._commit_external_drag_state(False))
        self.setAcceptDrops(True)
        self.installEventFilter(self)
        for child in self.children():
            child.installEventFilter(self)

    def _commit_external_drag_state(self, active: bool) -> None:
        if self._external_drag_active != active:
            self._external_drag_active = active
            self.local_drag_state_changed.emit(active)

    def _set_external_drag_active(self, active: bool, immediate: bool = False) -> None:
        """Update external OS drag state with leave-debounce across WebEngine child widgets."""
        if active:
            self._drag_leave_timer.stop()
            self._commit_external_drag_state(True)
        elif immediate:
            self._drag_leave_timer.stop()
            self._commit_external_drag_state(False)
        elif self._external_drag_active:
            self._drag_leave_timer.start()

    @staticmethod
    def extract_local_paths(mime_data) -> list[str]:
        """Return existing-syntax local filesystem paths carried by a Qt drop mime payload."""
        if not mime_data or not mime_data.hasUrls():
            return []
        paths = []
        for url in mime_data.urls():
            if url.isLocalFile():
                local_path = url.toLocalFile()
                if local_path:
                    paths.append(local_path)
        return paths

    def eventFilter(self, watched, event) -> bool:
        """Intercept child WebEngine delegate drops for local files while leaving internal drags intact."""
        event_type = event.type()
        if event_type == QEvent.Type.ChildAdded and event.child() is not None:
            event.child().installEventFilter(self)
            return False
        if watched is self or event_type not in self._DROP_EVENTS:
            return False
        if event_type == QEvent.Type.DragLeave:
            if self._external_drag_active:
                self._set_external_drag_active(False)
            return False
        mime_data = event.mimeData() if hasattr(event, "mimeData") else None
        paths = self.extract_local_paths(mime_data)
        if paths:
            event.acceptProposedAction()
            if event_type == QEvent.Type.Drop:
                self._set_external_drag_active(False, immediate=True)
                self.local_paths_dropped.emit(paths)
            else:
                self._set_external_drag_active(True)
            return True
        return super().eventFilter(watched, event)

    def dragEnterEvent(self, event) -> None:
        if self.extract_local_paths(event.mimeData()):
            self._set_external_drag_active(True)
            event.acceptProposedAction()
            return
        super().dragEnterEvent(event)

    def dragMoveEvent(self, event) -> None:
        if self.extract_local_paths(event.mimeData()):
            self._set_external_drag_active(True)
            event.acceptProposedAction()
            return
        super().dragMoveEvent(event)

    def dragLeaveEvent(self, event) -> None:
        self._set_external_drag_active(False)
        super().dragLeaveEvent(event)

    def dropEvent(self, event) -> None:
        paths = self.extract_local_paths(event.mimeData())
        if paths:
            self._set_external_drag_active(False, immediate=True)
            event.acceptProposedAction()
            self.local_paths_dropped.emit(paths)
            return
        super().dropEvent(event)


class LocalMediaRequestInterceptor(QWebEngineUrlRequestInterceptor):
    """Restrict WebEngine requests to local static schemes and the active localhost media proxy."""

    _ALLOWED_LOCAL_SCHEMES = frozenset({"file", "data", "blob", "qrc", "about"})
    _ALLOWED_MEDIA_PATH_PREFIXES = (
        "/thumb/",
        "/preview/",
        "/stream/",
        "/tg_thumb/",
        "/tg_preview/",
        "/tg_avatar/",
    )

    def __init__(self, tdrive_service: TDriveService, parent=None):
        super().__init__(parent)
        self._service = tdrive_service

    def is_url_allowed(self, url: QUrl) -> bool:
        """Return True only for local schemes or the local VideoStreamer HTTP proxy endpoints."""
        scheme = url.scheme().lower()
        if scheme in self._ALLOWED_LOCAL_SCHEMES:
            return True
        if scheme == "devtools" and not getattr(sys, "frozen", False):
            return True

        if scheme != "http" or url.host() != "127.0.0.1":
            return False

        video_player = getattr(self._service, "video_player", None)
        allowed_port = getattr(video_player, "port", None)
        if not isinstance(allowed_port, int) or isinstance(allowed_port, bool) or allowed_port <= 0:
            return False

        if url.port() != allowed_port:
            return False

        return url.path().startswith(self._ALLOWED_MEDIA_PATH_PREFIXES)

    def interceptRequest(self, info) -> None:
        """Block every external or non-allowlisted URL request before it reaches Chromium networking."""
        if not self.is_url_allowed(info.requestUrl()):
            info.block(True)


class MainWindow(Win32FramelessMixin, QMainWindow):
    logged_out = Signal()
    clipboard_media_ignored = Signal(str)
    _RESIZE_BORDER_PX = 4

    def __init__(self, tdrive_service: TDriveService, loop: asyncio.AbstractEventLoop, tray_manager=None):
        super().__init__()
        self.tdrive_service = tdrive_service
        self._loop = loop
        self._tray_manager = tray_manager
        self._force_quit = False
        self._force_quit_no_prompt = False
        self._pending_show_maximized = False
        self._restore_maximized = False
        self._is_logging_out = False
        self._launch_update_on_exit = False
        self._suppress_inactive_pause_until: float = 0.0
        self._win32_frameless_applied = False
        self._current_theme = SettingsManager().get("theme", "light")
        if self._current_theme not in ("light", "dark"):
            self._current_theme = "light"

        from core_app.core.test_mode import is_test_mode_enabled

        self.setWindowTitle("TDrive [TEST MODE]" if is_test_mode_enabled() else "TDrive")
        self.setWindowIcon(QIcon(str(get_resource_path("web/icon.ico"))))
        self.setWindowFlags(
            Qt.WindowType.Window
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowSystemMenuHint
            | Qt.WindowType.WindowMinMaxButtonsHint
        )
        self.setMinimumSize(800, 600)
        self.resize(1280, 800)
        if sys.platform != "win32":
            self.setMouseTracking(True)

        self.bridge = Bridge(self.tdrive_service, self._loop, parent=self)
        self.bridge.theme_changed.connect(self.apply_theme)
        self.bridge.language_changed.connect(self._on_language_changed)

        self.channel = QWebChannel(self)
        self.channel.registerObject("tdrive_bridge", self.bridge)

        # Frameless shell container with custom title bar and stacked content
        self._root_container = QWidget(self)
        self._root_container.setObjectName("MainWindowFrame")
        if sys.platform != "win32":
            self._root_container.setMouseTracking(True)
        self._root_layout = QVBoxLayout(self._root_container)
        margin = 0 if sys.platform == "win32" else self._RESIZE_BORDER_PX
        self._root_layout.setContentsMargins(margin, margin, margin, margin)
        self._root_layout.setSpacing(0)

        self.title_bar = CustomTitleBar(self)
        self.stacked_widget = QStackedWidget()

        self._root_layout.addWidget(self.title_bar)
        self._root_layout.addWidget(self.stacked_widget, 1)
        self.setCentralWidget(self._root_container)

        self.web_view: Any = TDriveWebEngineView()
        self.web_view.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)
        self.web_view.local_paths_dropped.connect(self.bridge.emit_external_paths_dropped)
        self.web_view.local_drag_state_changed.connect(self.bridge.emit_external_drag_state)
        self.web_view.page().profile().clearHttpCache()
        self.web_view.page().setWebChannel(self.channel)
        self.web_view.page().settings().setAttribute(QWebEngineSettings.WebAttribute.JavascriptCanOpenWindows, True)
        self.web_view.page().settings().setAttribute(QWebEngineSettings.WebAttribute.PdfViewerEnabled, True)
        self.web_view.page().settings().setAttribute(QWebEngineSettings.WebAttribute.LocalContentCanAccessFileUrls, True)
        # Allow file:// UI to load thumbnails/previews from localhost HTTP proxy, strictly gated by LocalMediaRequestInterceptor.
        self._request_interceptor = LocalMediaRequestInterceptor(
            self.tdrive_service, parent=self.web_view.page()
        )
        self.web_view.page().setUrlRequestInterceptor(self._request_interceptor)
        self.web_view.page().settings().setAttribute(QWebEngineSettings.WebAttribute.LocalContentCanAccessRemoteUrls, True)
        self.web_view.page().settings().setAttribute(QWebEngineSettings.WebAttribute.PluginsEnabled, True)

        self.web_view.setUrl(QUrl.fromLocalFile(str(get_resource_path("web/index.html"))))
        self.stacked_widget.addWidget(self.web_view)

        # Connect bridge signals
        self.bridge.play_video_requested.connect(self.handle_play_video)
        self.bridge.audio_state_changed.connect(self._on_audio_state_changed)
        self.bridge.logout_completed.connect(self.on_logout_complete)
        self.bridge.update_install_requested.connect(self.handle_update_install_exit)
        if hasattr(self.bridge, "app_restart_requested"):
            self.bridge.app_restart_requested.connect(self.handle_app_restart_exit)
        if hasattr(self.bridge, "nav_rail_state_changed"):
            self.bridge.nav_rail_state_changed.connect(self._on_nav_rail_state_changed)
        if hasattr(self.bridge, "open_workspace_requested"):
            self.bridge.open_workspace_requested.connect(self._on_open_workspace_requested)
        if hasattr(self.bridge, "page_transition_ready"):
            self.bridge.page_transition_ready.connect(self._on_page_transition_ready)
        if hasattr(self.bridge, "ingest_proxy_changed"):
            self.bridge.ingest_proxy_changed.connect(self._on_ingest_proxy_changed)

        from core_app.presentation.native_ui.widgets.clipboard_prompt_card import ClipboardPromptCard
        from core_app.presentation.native_ui.workspace.transition_veil import WorkspaceTransitionVeil

        self.player_widget: Any = None
        self._video_fullscreen_active = False
        self._pre_video_fs_maximized = False
        self._return_widget: Any = self.web_view
        self.browser_workspace: Any = None
        self._nav_rail_state: dict = {"theme": self._current_theme}
        self._browser_utility_overlay_active: bool = False
        self._transition_veil: Any = WorkspaceTransitionVeil(
            self.stacked_widget, parent_window=self
        )
        self._transition_token = 0
        self._transition_fade_duration_ms = 140
        self._pending_web_return_token: Optional[int] = None
        self._transition_fallback_timer = QTimer(self)
        self._transition_fallback_timer.setSingleShot(True)
        self._transition_fallback_timer.timeout.connect(self._on_transition_fallback_timeout)
        self._clipboard_prompt = ClipboardPromptCard(self)
        self._clipboard_prompt.ingest_requested.connect(lambda u: self.open_ingest_url(u))
        self._clipboard_prompt.ignore_requested.connect(self.clipboard_media_ignored.emit)
        self._clipboard_prompt.apply_theme(self._current_theme)
        self._app_state_signal_connected = False
        app = QApplication.instance()
        app_state_sig = getattr(app, "applicationStateChanged", None) if app is not None else None
        if app_state_sig is not None:
            app_state_sig.connect(self._on_application_state_changed)
            self._app_state_signal_connected = True
        self._setup_win32_frameless()
        self.apply_theme(self._current_theme)

    def _disconnect_app_state_signal(self) -> None:
        if not getattr(self, "_app_state_signal_connected", False):
            return
        self._app_state_signal_connected = False
        app = QApplication.instance()
        app_state_sig = getattr(app, "applicationStateChanged", None) if app is not None else None
        if app_state_sig is not None:
            try:
                app_state_sig.disconnect(self._on_application_state_changed)
            except (RuntimeError, TypeError):
                pass

    def suppress_inactive_auto_pause(self, duration_sec: float = 1.5) -> None:
        """Temporarily ignore window-inactive auto-pause while interacting with the system tray menu."""
        self._suppress_inactive_pause_until = max(
            getattr(self, "_suppress_inactive_pause_until", 0.0),
            time.monotonic() + float(duration_sec),
        )

    def _handle_entered_background(self, reason: str) -> None:
        """Pause active video/audio playback when TDrive enters the background according to user settings."""
        if self._is_logging_out:
            return
        if reason == "inactive" and time.monotonic() < getattr(self, "_suppress_inactive_pause_until", 0.0):
            return
        existing_task = getattr(self, "_shutdown_task", None)
        if isinstance(existing_task, asyncio.Future) and not existing_task.done():
            return

        settings = SettingsManager()
        if bool(settings.get("autoPauseVideoInBackground", True)):
            if self.player_widget is not None and hasattr(self.player_widget, "pause_for_background"):
                paused_video = self.player_widget.pause_for_background()
                if paused_video:
                    logger.debug("Auto-paused video playback on background (%s).", reason)
        elif self.player_widget is not None and hasattr(self.player_widget, "hide_overlays"):
            self.player_widget.hide_overlays()

        if bool(settings.get("autoPauseAudioInBackground", False)):
            audio_player = getattr(self.tdrive_service, "audio_player", None)
            if audio_player is not None and hasattr(audio_player, "get_state"):
                audio_state = str((audio_player.get_state() or {}).get("state") or "").lower()
                if audio_state in ("playing", "opening", "buffering"):
                    logger.debug("Auto-pausing audio playback on background (%s).", reason)
                    audio_player.dispatch_control("pause")

    def _on_application_state_changed(self, state: Qt.ApplicationState) -> None:
        if state != Qt.ApplicationState.ApplicationActive:
            self._handle_entered_background("inactive")

    def apply_theme(self, theme: str) -> None:
        """Synchronize native window frame, custom title bar, WebEngine canvas, and video player with active theme."""
        normalized = "dark" if theme == "dark" else "light"
        self._current_theme = normalized
        self._apply_chrome_theme(normalized)
        player_widget = getattr(self, "player_widget", None)
        if player_widget is not None and hasattr(player_widget, "apply_theme"):
            try:
                player_widget.apply_theme(normalized)
            except RuntimeError:
                pass

    def _on_language_changed(self, _lang: str) -> None:
        """Refresh localized strings across native titlebar, clipboard prompt, browser workspace, and video player."""
        if getattr(self, "title_bar", None) is not None:
            self.title_bar.min_btn.setToolTip(get_localized_text("window.minimize", "Minimize"))
            self.title_bar.close_btn.setToolTip(get_localized_text("window.close", "Close"))
            self.title_bar.set_maximized(self.isMaximized())
        if getattr(self, "_clipboard_prompt", None) is not None:
            self._clipboard_prompt.retranslate_ui()
        ws_lang = getattr(self, "browser_workspace", None)
        if ws_lang is not None:
            ws_lang.retranslate_ui()
        player_widget = getattr(self, "player_widget", None)
        if player_widget is not None and hasattr(player_widget, "retranslate_ui"):
            try:
                player_widget.retranslate_ui()
            except RuntimeError:
                pass

    def _apply_chrome_theme(self, theme: str) -> None:
        is_dark = theme == "dark"
        shell_hex = "#15181F" if is_dark else "#F3F5F9"
        border_hex = "#2B3140" if is_dark else "#CBD5E1"
        shell_qcolor = QColor(shell_hex)
        frame_border = "none" if (self._win32_frameless_applied or self.isMaximized()) else f"1px solid {border_hex}"
        self.setStyleSheet(f"QMainWindow {{ background-color: {shell_hex}; }}")
        self._root_container.setStyleSheet(
            f"#MainWindowFrame {{ background-color: {shell_hex}; border: {frame_border}; }}"
        )
        for widget in (self, self._root_container, self.stacked_widget, self.web_view):
            pal = widget.palette()
            pal.setColor(QPalette.ColorRole.Window, shell_qcolor)
            widget.setPalette(pal)
        self.stacked_widget.setStyleSheet(f"QStackedWidget {{ background-color: {shell_hex}; border: none; }}")
        self.title_bar.apply_theme(theme)
        self.web_view.page().setBackgroundColor(shell_qcolor)
        if getattr(self, "_clipboard_prompt", None) is not None:
            self._clipboard_prompt.apply_theme(theme)
        ws_theme = getattr(self, "browser_workspace", None)
        if ws_theme is not None:
            ws_theme.apply_theme(theme)
            if getattr(self, "_browser_utility_overlay_active", False):
                snapshot_url = self._capture_browser_canvas_data_url()
                page = self.web_view.page() if getattr(self, "web_view", None) else None
                if page is not None and snapshot_url:
                    page.runJavaScript(
                        f"window.updateBrowserOverlaySnapshot && window.updateBrowserOverlaySnapshot({json.dumps(snapshot_url)});"
                    )
        if getattr(self, "_transition_veil", None) is not None:
            self._transition_veil.set_theme(theme)
        self._apply_dwm_theme(is_dark)

    def ensure_browser_workspace(self):
        """Lazily create and mount WebBrowserWorkspace inside stacked_widget."""
        if self.browser_workspace is None:
            from core_app.presentation.native_ui.workspace.web_browser_workspace import WebBrowserWorkspace

            ws = WebBrowserWorkspace(self.tdrive_service, self._loop, parent=self.stacked_widget)
            ws.return_to_web_nav.connect(self._on_workspace_return_nav)
            ws.return_to_web_utility.connect(self._on_workspace_return_utility)
            ws.telegram_link_requested.connect(self._on_workspace_telegram_link)
            ws.fullscreen_toggled.connect(self.set_video_fullscreen)
            if self._nav_rail_state:
                ws.update_nav_rail_state(self._nav_rail_state)
            ws.apply_theme(self._current_theme)
            self.stacked_widget.addWidget(ws)
            self.browser_workspace = ws
            ingest_svc = getattr(self.tdrive_service, "ingest_service", None)
            if ingest_svc is not None and callable(getattr(ingest_svc, "set_request_context_provider", None)):
                ingest_svc.set_request_context_provider(ws.get_request_context_for_url)
        return self.browser_workspace

    def _on_ingest_proxy_changed(self, proxy_url: str) -> None:
        ws = getattr(self, "browser_workspace", None)
        ctx = getattr(ws, "_browser_ctx", None) if ws is not None else None
        if ctx is not None:
            ctx._proxy_url = str(proxy_url or "").strip()

    def _on_nav_rail_state_changed(self, state: dict) -> None:
        if isinstance(state, dict):
            synced = dict(state)
            # Keep MainWindow._current_theme authoritative so stale JS states cannot invert WorkspaceNavRail
            synced["theme"] = self._current_theme
            self._nav_rail_state = synced
            if self.browser_workspace is not None:
                self.browser_workspace.update_nav_rail_state(synced)

    def _next_transition_token(self) -> int:
        self._transition_token += 1
        self._transition_fallback_timer.stop()
        self._pending_web_return_token = None
        return self._transition_token

    def _finish_workspace_transition(self, token: int) -> None:
        if token != self._transition_token:
            return
        self._transition_fallback_timer.stop()
        self._pending_web_return_token = None
        if getattr(self, "_transition_veil", None) is not None:
            self._transition_veil.cancel()

    def _raise_foreground_cards(self) -> None:
        if getattr(self, "_clipboard_prompt", None) is not None and self._clipboard_prompt.isVisible():
            self._clipboard_prompt.raise_()

    def _on_page_transition_ready(self, token: int) -> None:
        self._finish_workspace_transition(int(token))

    def _on_transition_fallback_timeout(self) -> None:
        token = self._transition_token
        if self._pending_web_return_token == token and getattr(self, "web_view", None) is not None:
            self.stacked_widget.setCurrentWidget(self.web_view)
        self._finish_workspace_transition(token)

    def _cancel_workspace_transition(self, dispose: bool = False) -> None:
        self._transition_token += 1
        self._pending_web_return_token = None
        if getattr(self, "_transition_fallback_timer", None) is not None:
            self._transition_fallback_timer.stop()
        veil = getattr(self, "_transition_veil", None)
        if veil is not None:
            veil.cancel()
            if dispose:
                self._transition_veil = None
                veil.close()
                veil.deleteLater()

    def _switch_to_browser_with_transition(self, ws, url: str = "", title: str = "") -> None:
        resuming_from_overlay = bool(getattr(self, "_browser_utility_overlay_active", False))
        self._browser_utility_overlay_active = False
        self._next_transition_token()
        veil = getattr(self, "_transition_veil", None)
        if veil is not None:
            veil.cancel()
        self.stacked_widget.setCurrentWidget(ws)
        self._raise_foreground_cards()
        if resuming_from_overlay:
            page = self.web_view.page() if getattr(self, "web_view", None) else None
            if page is not None:
                page.runJavaScript("window.cleanupBrowserUtilityOverlay && window.cleanupBrowserUtilityOverlay();")
        if url:
            ws.route_and_open(url, title=title)
        elif not resuming_from_overlay and self.isVisible() and not self.isMinimized():
            ws.play_enter_animation()

    def _grab_browser_canvas_pixmap(self) -> Optional[QPixmap]:
        """Render the browser canvas widget directly via Qt (never screen.grabWindow, which captures black on Win11)."""
        ws = getattr(self, "browser_workspace", None)
        canvas = getattr(ws, "_canvas", None) if ws is not None else None
        if canvas is None or not self.isVisible() or self.isMinimized():
            return None
        try:
            pixmap = canvas.grab()
            return pixmap if not pixmap.isNull() else None
        except Exception as exc:
            logger.debug("Browser canvas snapshot grab skipped: %s", exc)
            return None

    def _capture_browser_canvas_data_url(self, pixmap: Optional[QPixmap] = None) -> str:
        """Encode the browser canvas pixmap as lossless PNG so borders and text match pixel-for-pixel."""
        pix = pixmap if pixmap is not None else self._grab_browser_canvas_pixmap()
        if pix is None or pix.isNull():
            return ""
        try:
            buf = QBuffer()
            buf.open(QIODevice.OpenModeFlag.WriteOnly)
            ok = pix.save(buf, "PNG")
            raw = bytes(buf.data().data())
            buf.close()
            if not ok or not raw:
                return ""
            return "data:image/png;base64," + base64.b64encode(raw).decode("ascii")
        except Exception as exc:
            logger.debug("Browser canvas snapshot encode skipped: %s", exc)
            return ""

    def _return_to_web_with_transition(self, action: str) -> None:
        self._browser_utility_overlay_active = False
        token = self._next_transition_token()
        page = self.web_view.page() if getattr(self, "web_view", None) else None
        if not self.isVisible() or self.isMinimized() or page is None:
            self.stacked_widget.setCurrentWidget(self.web_view)
            if page is not None:
                page.runJavaScript(f"window.openNavActionFromNative && window.openNavActionFromNative({json.dumps(action)});")
            return

        rail_pix = self.browser_workspace.nav_rail.grab() if self.browser_workspace is not None else None
        canvas_pix = self._grab_browser_canvas_pixmap()
        self._transition_fade_duration_ms = 0
        if self._transition_veil is not None:
            self._transition_veil.cover(self._current_theme, rail_pixmap=rail_pix, canvas_pixmap=canvas_pix)
        self._raise_foreground_cards()
        self._pending_web_return_token = token
        self._transition_fallback_timer.start(350)

        def _after_dom_prepared(_res=None, t=token) -> None:
            if t != self._transition_token or self._is_logging_out:
                return
            self._pending_web_return_token = None
            self.stacked_widget.setCurrentWidget(self.web_view)
            if getattr(self, "_transition_veil", None) is not None and self._transition_veil.isVisible():
                self._transition_veil.raise_()
            self._raise_foreground_cards()
            page.runJavaScript(f"window.commitNativePageReturn && window.commitNativePageReturn({t});")

        page.runJavaScript(
            f"window.prepareNativePageReturn && window.prepareNativePageReturn({json.dumps(action)}, {token});",
            _after_dom_prepared,
        )

    def _on_open_workspace_requested(self, workspace_name: str, payload_json: str) -> None:
        if workspace_name != "browser":
            return
        url = ""
        try:
            payload = json.loads(payload_json) if payload_json else {}
            url = str(payload.get("url") or "").strip()
        except (TypeError, ValueError):
            url = ""
        ws = self.ensure_browser_workspace()
        self._switch_to_browser_with_transition(ws, url=url)

    def _on_workspace_return_nav(self, page_id: str) -> None:
        self._return_to_web_with_transition(page_id)

    def _on_workspace_return_utility(self, action: str) -> None:
        page = self.web_view.page() if getattr(self, "web_view", None) else None
        if action == "theme":
            next_theme = "light" if self._current_theme == "dark" else "dark"
            self.bridge.save_setting("theme", json.dumps(next_theme))
            if getattr(self, "_transition_veil", None) is not None:
                self._transition_veil.set_theme(next_theme)
            if page is not None:
                page.runJavaScript(
                    f"window.applyThemeFromNative && window.applyThemeFromNative({json.dumps(next_theme)});"
                )
            return

        canvas_pix = self._grab_browser_canvas_pixmap()
        snapshot_url = self._capture_browser_canvas_data_url(canvas_pix)
        self._browser_utility_overlay_active = True
        token = self._next_transition_token()
        if not self.isVisible() or self.isMinimized() or page is None:
            self.stacked_widget.setCurrentWidget(self.web_view)
            if page is not None:
                page.runJavaScript(
                    f"window.openBrowserUtilityOverlay && window.openBrowserUtilityOverlay({json.dumps(action)}, {json.dumps(snapshot_url)}, {token});"
                )
            return

        rail_pix = self.browser_workspace.nav_rail.grab() if self.browser_workspace is not None else None
        # Overlay shares the identical canvas_pix backdrop, so drop the veil in 0ms once Chromium paints
        self._transition_fade_duration_ms = 0
        if self._transition_veil is not None:
            self._transition_veil.cover(self._current_theme, rail_pixmap=rail_pix, canvas_pixmap=canvas_pix)
        self._raise_foreground_cards()
        self._pending_web_return_token = token
        self._transition_fallback_timer.start(350)

        def _after_overlay_prepared(_res=None, t=token) -> None:
            if t != self._transition_token or self._is_logging_out:
                return
            self._pending_web_return_token = None
            self.stacked_widget.setCurrentWidget(self.web_view)
            if getattr(self, "_transition_veil", None) is not None and self._transition_veil.isVisible():
                self._transition_veil.raise_()
            self._raise_foreground_cards()
            page.runJavaScript(f"window.commitNativePageReturn && window.commitNativePageReturn({t});")

        page.runJavaScript(
            f"window.openBrowserUtilityOverlay && window.openBrowserUtilityOverlay({json.dumps(action)}, {json.dumps(snapshot_url)}, {token});",
            _after_overlay_prepared,
        )

    def _on_workspace_telegram_link(self, url: str) -> None:
        self._browser_utility_overlay_active = False
        token = self._next_transition_token()
        resolved = None
        if getattr(self.tdrive_service, "resolve_tg_link", None):
            resolved = self.tdrive_service.resolve_tg_link(url)

        veil = getattr(self, "_transition_veil", None)
        rail_pix = self.browser_workspace.nav_rail.grab() if self.browser_workspace is not None else None
        canvas_pix = self._grab_browser_canvas_pixmap()
        self._transition_fade_duration_ms = 0
        shown = (
            veil.cover(self._current_theme, rail_pixmap=rail_pix, canvas_pixmap=canvas_pix)
            if veil is not None
            else False
        )
        page = self.web_view.page() if getattr(self, "web_view", None) else None

        if resolved and (resolved.get("chat_id") is not None or resolved.get("username")):
            self.stacked_widget.setCurrentWidget(self.web_view)
            if shown and veil is not None:
                veil.raise_()
            self._raise_foreground_cards()
            if resolved.get("chat_id") is not None:
                self.bridge.request_telegram_jump(str(resolved["chat_id"]), int(resolved.get("msg_id") or 0))
            else:
                # Public t.me/<username> links need a Telegram lookup, which #page-telegram performs.
                self.bridge.request_telegram_link_jump(url)
            if shown and page is not None:
                self._transition_fallback_timer.start(350)
                page.runJavaScript(f"window.commitNativePageReturn && window.commitNativePageReturn({token});")
            elif shown:
                self._finish_workspace_transition(token)
            return

        self.stacked_widget.setCurrentWidget(self.web_view)
        if shown and veil is not None:
            veil.raise_()
        self._raise_foreground_cards()
        if page is not None:
            if shown:
                self._transition_fallback_timer.start(350)
                page.runJavaScript(
                    f"window.prepareNativePageReturn && window.prepareNativePageReturn('telegram', {token});",
                    lambda _r=None, t=token: page.runJavaScript(
                        f"window.commitNativePageReturn && window.commitNativePageReturn({t});"
                    ),
                )
            else:
                page.runJavaScript("window.switchPage && window.switchPage('telegram');")
        elif shown:
            self._finish_workspace_transition(token)

    def open_ingest_url(self, url: str, title: str = "") -> None:
        """Surface WebBrowserWorkspace and route an external or clipboard media URL."""
        ws = self.ensure_browser_workspace()
        self._switch_to_browser_with_transition(ws, url=url, title=title)

    def show_clipboard_prompt(self, url: str) -> None:
        """Display non-activating lower-right floating card over whichever view is active."""
        if getattr(self, "_clipboard_prompt", None) is not None:
            self._clipboard_prompt.show_for_url(url)

    def _dispose_browser_workspace(self) -> None:
        ws_dispose = self.browser_workspace
        if ws_dispose is None:
            return
        if getattr(self, "_video_fullscreen_active", False) and getattr(ws_dispose, "_is_web_fullscreen", False):
            self.set_video_fullscreen(False)
        self.browser_workspace = None
        ingest_svc = getattr(self.tdrive_service, "ingest_service", None)
        if ingest_svc is not None and callable(getattr(ingest_svc, "set_request_context_provider", None)):
            ingest_svc.set_request_context_provider(None)
        try:
            if getattr(self, "_return_widget", None) is ws_dispose:
                self._return_widget = self.web_view
            self.stacked_widget.removeWidget(ws_dispose)
            ws_dispose.dispose()
            ws_dispose.deleteLater()
        except Exception as exc:
            logger.debug("WebBrowserWorkspace disposal skipped: %s", exc)

    def _hit_test_edges(self, pos) -> Qt.Edge:
        """Return Qt.Edge flags if cursor lies inside the outer frameless resize border (non-Win32 fallback)."""
        if self.isMaximized():
            return Qt.Edge(0)
        m = self._RESIZE_BORDER_PX + 2
        edges = Qt.Edge(0)
        if pos.x() <= m:
            edges |= Qt.Edge.LeftEdge
        elif pos.x() >= self.width() - m:
            edges |= Qt.Edge.RightEdge
        if pos.y() <= m:
            edges |= Qt.Edge.TopEdge
        elif pos.y() >= self.height() - m:
            edges |= Qt.Edge.BottomEdge
        return edges

    def _cursor_for_edges(self, edges: Qt.Edge) -> Qt.CursorShape:
        if edges in (Qt.Edge.LeftEdge | Qt.Edge.TopEdge, Qt.Edge.RightEdge | Qt.Edge.BottomEdge):
            return Qt.CursorShape.SizeFDiagCursor
        if edges in (Qt.Edge.RightEdge | Qt.Edge.TopEdge, Qt.Edge.LeftEdge | Qt.Edge.BottomEdge):
            return Qt.CursorShape.SizeBDiagCursor
        if edges in (Qt.Edge.LeftEdge, Qt.Edge.RightEdge):
            return Qt.CursorShape.SizeHorCursor
        if edges in (Qt.Edge.TopEdge, Qt.Edge.BottomEdge):
            return Qt.CursorShape.SizeVerCursor
        return Qt.CursorShape.ArrowCursor

    def mouseMoveEvent(self, event) -> None:
        if not self._win32_frameless_applied:
            edges = self._hit_test_edges(event.position().toPoint())
            self.setCursor(self._cursor_for_edges(edges))
        super().mouseMoveEvent(event)

    def mousePressEvent(self, event) -> None:
        if not self._win32_frameless_applied and event.button() == Qt.MouseButton.LeftButton and not self.isMaximized():
            edges = self._hit_test_edges(event.position().toPoint())
            if edges != Qt.Edge(0):
                handle = self.windowHandle()
                if handle is not None:
                    handle.startSystemResize(edges)
                    event.accept()
                    return
        super().mousePressEvent(event)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._setup_win32_frameless()
        if self.player_widget is not None and hasattr(self.player_widget, "sync_overlay_positions"):
            self.player_widget.sync_overlay_positions()

    def moveEvent(self, event) -> None:
        super().moveEvent(event)
        if self.player_widget is not None and hasattr(self.player_widget, "sync_overlay_positions"):
            self.player_widget.sync_overlay_positions()
        if getattr(self, "_transition_veil", None) is not None and self._transition_veil.isVisible():
            self._transition_veil.sync_geometry()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if self.player_widget is not None and hasattr(self.player_widget, "sync_overlay_positions"):
            self.player_widget.sync_overlay_positions()
        if getattr(self, "_clipboard_prompt", None) is not None and self._clipboard_prompt.isVisible():
            self._clipboard_prompt.reposition()
        if getattr(self, "_transition_veil", None) is not None and self._transition_veil.isVisible():
            self._transition_veil.sync_geometry()

    def hideEvent(self, event) -> None:
        self._cancel_workspace_transition()
        if self.player_widget is not None and hasattr(self.player_widget, "hide_overlays"):
            self.player_widget.hide_overlays()
        super().hideEvent(event)

    def bring_to_front(self) -> None:
        """Restore if hidden or minimized and pulse foreground activation so TDrive surfaces cleanly."""
        if self._pending_show_maximized:
            self._pending_show_maximized = False
            self.showMaximized()
        elif not self.isVisible():
            if self._restore_maximized:
                self.showMaximized()
            else:
                self.show()
        if self.isMinimized():
            self.setWindowState((self.windowState() & ~Qt.WindowState.WindowMinimized) | Qt.WindowState.WindowActive)
        self.show()
        self.raise_()
        self.activateWindow()

        if sys.platform == "win32" and _user32 is not None and QApplication.platformName() == "windows":
            try:
                hwnd = int(self.winId())
                flags = _SWP_NOMOVE | _SWP_NOSIZE | _SWP_SHOWWINDOW
                _user32.SetWindowPos(hwnd, _HWND_TOPMOST, 0, 0, 0, 0, flags)
                _user32.SetWindowPos(hwnd, _HWND_NOTOPMOST, 0, 0, 0, 0, flags)
                _user32.SetForegroundWindow(hwnd)
            except Exception as exc:
                logger.debug("Win32 bring_to_front fallback skipped: %s", exc)

    def changeEvent(self, event) -> None:
        if event.type() == QEvent.Type.WindowStateChange:
            maximized = self.isMaximized()
            self.title_bar.set_maximized(maximized)
            if not self._win32_frameless_applied:
                m = 0 if maximized else self._RESIZE_BORDER_PX
                self._root_layout.setContentsMargins(m, m, m, m)
            self._apply_chrome_theme("dark" if self.player_widget is not None else self._current_theme)
            if self.isMinimized():
                self._cancel_workspace_transition()
                self._handle_entered_background("minimized")
            else:
                if (
                    self.isVisible()
                    and self.player_widget is not None
                    and hasattr(self.player_widget, "sync_overlay_positions")
                ):
                    self.player_widget.sync_overlay_positions()
        super().changeEvent(event)

    def _detach_request_interceptor(self) -> None:
        """Idempotently detach the page-scoped URL request interceptor safely during teardown."""
        if getattr(self, "_request_interceptor_detached", False):
            return
        self._request_interceptor_detached = True
        try:
            web_view = getattr(self, "web_view", None)
            page = web_view.page() if web_view is not None else None
            if page is not None:
                page.setUrlRequestInterceptor(None)
        except RuntimeError:
            pass

    def _detach_web_channel(self) -> None:
        """Idempotently detach the page web channel and deregister bridge safely during teardown."""
        if getattr(self, "_web_channel_detached", False):
            return
        self._web_channel_detached = True
        try:
            web_view = getattr(self, "web_view", None)
            page = web_view.page() if web_view is not None else None
            if page is not None:
                page.setWebChannel(None)
            channel = getattr(self, "channel", None)
            bridge = getattr(self, "bridge", None)
            if channel is not None and bridge is not None:
                channel.deregisterObject(bridge)
            if bridge is not None and hasattr(bridge, "detach"):
                bridge.detach()
        except RuntimeError:
            pass

    def _dispose_web_view(self) -> None:
        """Stop and release the main QWebEngineView so QtWebEngineProcess children exit promptly."""
        web_view = getattr(self, "web_view", None)
        if web_view is None:
            return
        try:
            web_view.stop()
        except RuntimeError:
            pass
        try:
            if hasattr(self, "stacked_widget") and self.stacked_widget is not None:
                self.stacked_widget.removeWidget(web_view)
        except RuntimeError:
            pass
        try:
            web_view.setParent(None)
            web_view.deleteLater()
        except RuntimeError:
            pass
        self.web_view = None
        if getattr(self, "_return_widget", None) is web_view:
            self._return_widget = None

    def on_logout_complete(self):
        """Handle logout completion by shutting down active player and notifying AppController."""
        logger.info("Logout complete signal received. Returning to login window.")
        self._is_logging_out = True
        self._browser_utility_overlay_active = False
        self._cancel_workspace_transition(dispose=True)
        self._disconnect_app_state_signal()
        self._dispose_browser_workspace()
        self._detach_request_interceptor()
        self._detach_web_channel()
        if self.player_widget:
            self.player_widget.close_player()
        self.logged_out.emit()

    def _on_audio_state_changed(self, raw_state: str) -> None:
        """Pause any active embedded video player when background audio begins playing."""
        player_widget = getattr(self, "player_widget", None)
        if player_widget is None:
            return
        try:
            payload = json.loads(raw_state)
        except (TypeError, ValueError):
            return
        if isinstance(payload, dict) and payload.get("state") in ("playing", "buffering"):
            if hasattr(player_widget, "pause_for_background"):
                player_widget.pause_for_background()

    def _destroy_video_player_widget(self) -> None:
        """Fully destroy the embedded video widget and release its VLC resources."""
        player_widget = getattr(self, "player_widget", None)
        if player_widget is None:
            return
        self.player_widget = None
        previous_closing = getattr(self, "_closing_player", False)
        self._closing_player = True
        try:
            try:
                player_widget.close_player(destroy=True)
            except Exception as exc:
                logger.debug("Video player destroy close skipped: %s", exc)
            try:
                self.stacked_widget.removeWidget(player_widget)
            except Exception as exc:
                logger.debug("Video player removeWidget skipped: %s", exc)
            try:
                player_widget.deleteLater()
            except Exception as exc:
                logger.debug("Video player deleteLater skipped: %s", exc)
        finally:
            self._closing_player = previous_closing

    @staticmethod
    def _extract_stream_map_id(stream_url: str) -> int | None:
        """Extract numeric map_id from a local /stream/{map_id} URL."""
        match = re.search(r"/stream/(\d+)", str(stream_url or ""))
        if not match:
            return None
        try:
            return int(match.group(1))
        except (TypeError, ValueError):
            return None

    def _list_cloud_subtitles(self, stream_url: str) -> tuple[int | None, list[dict]]:
        """Query non-trashed cloud subtitle rows and the current video's owning folder_id."""
        from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository

        db = getattr(self.tdrive_service, "db", None)
        if db is None:
            return None, []
        repo = FileRepository(db)
        map_id = self._extract_stream_map_id(stream_url)
        folder_id = repo.get_file_folder_id(map_id) if map_id is not None else None
        rows = repo.get_all_subtitle_files()
        return folder_id, rows

    def _fetch_cloud_subtitle_async(self, map_id: int, file_name: str, on_loaded, on_error) -> None:
        """Download cloud subtitle bytes via StreamBuffer on the asyncio loop and marshal back to Qt."""
        from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository

        loop = getattr(self, "_loop", None)
        video_streamer = getattr(self.tdrive_service, "video_player", None)
        buffer = getattr(video_streamer, "buffer", None) if video_streamer is not None else None
        db = getattr(self.tdrive_service, "db", None)
        if loop is None or buffer is None or db is None:
            QTimer.singleShot(0, lambda: on_error("Streaming buffer unavailable"))
            return

        max_bytes = 20 * 1024 * 1024

        async def _download_subtitle() -> None:
            try:
                file_info = await asyncio.to_thread(
                    lambda: FileRepository(db).get_active_stream_file_info(int(map_id))
                )
                if not file_info:
                    raise RuntimeError("Subtitle file not found")
                file_size = int(file_info.get("size") or 0)
                if file_size <= 0:
                    raise RuntimeError("Subtitle file is empty")
                if file_size > max_bytes:
                    raise RuntimeError("Subtitle file exceeds 20 MB limit")

                content_id = file_info["content_id"]
                file_hash = file_info["hash"]
                forward_key = file_info.get("forward_key")
                chunks: list[bytes] = []
                offset = 0
                remaining = file_size
                while remaining > 0:
                    read_size = min(remaining, 256 * 1024)
                    if forward_key:
                        data = await buffer.read(
                            content_id,
                            offset,
                            read_size,
                            file_size,
                            file_hash,
                            category="subtitle",
                            forward_key=forward_key,
                            readahead=False,
                        )
                    else:
                        data = await buffer.read(
                            content_id,
                            offset,
                            read_size,
                            file_size,
                            file_hash,
                            category="subtitle",
                            readahead=False,
                        )
                    if not data:
                        break
                    chunks.append(data)
                    offset += len(data)
                    remaining -= len(data)
                raw = b"".join(chunks)
                if not raw:
                    raise RuntimeError("Downloaded subtitle is empty")
                QTimer.singleShot(0, lambda payload=raw, name=file_name: on_loaded(payload, name))
            except Exception as exc:
                err_msg = str(exc)
                QTimer.singleShot(0, lambda msg=err_msg: on_error(msg))

        try:
            asyncio.run_coroutine_threadsafe(_download_subtitle(), loop)
        except Exception as exc:
            err_msg = str(exc)
            QTimer.singleShot(0, lambda msg=err_msg: on_error(msg))

    def _schedule_auto_cloud_subtitle(self, player_widget, stream_url: str, file_name: str) -> None:
        """Auto-load a matching same-folder cloud subtitle when starting a /stream/{map_id} video."""
        if self._extract_stream_map_id(stream_url) is None:
            return
        from core_app.presentation.native_ui.widgets.video_subtitle_support import (
            find_matching_cloud_subtitles,
        )

        try:
            folder_id, rows = self._list_cloud_subtitles(stream_url)
        except Exception as exc:
            logger.debug("Auto cloud subtitle lookup skipped: %s", exc)
            return
        matches = find_matching_cloud_subtitles(file_name, folder_id, rows)
        if not matches:
            return
        best = matches[0]
        sub_map_id = best.get("id")
        sub_name = str(best.get("name") or "")
        if sub_map_id is None or not sub_name:
            return
        expected_gen = int(getattr(player_widget, "_media_generation", 0))

        def _on_loaded(raw_bytes: bytes, loaded_name: str) -> None:
            if (
                getattr(player_widget, "_is_closed", False)
                or getattr(player_widget, "_is_standby", False)
                or int(getattr(player_widget, "_media_generation", 0)) != expected_gen
            ):
                return
            player_widget.import_subtitle_from_bytes(raw_bytes, loaded_name, auto_loaded=True)

        def _on_error(msg: str) -> None:
            logger.debug("Auto cloud subtitle '%s' skipped: %s", sub_name, msg)

        self._fetch_cloud_subtitle_async(int(sub_map_id), sub_name, _on_loaded, _on_error)

    def handle_play_video(self, stream_url: str, file_name: str):
        from core_app.presentation.native_ui.widgets.video_player_widget import VideoPlayerWidget
        redacted_url = re.sub(r"([?&]token=)[^&]+", r"\1[REDACTED]", str(stream_url))
        logger.info(f"Embedding video player for URL: {redacted_url}")

        current = self.stacked_widget.currentWidget()
        self._return_widget = current if (current is not None and current is not self.player_widget) else self.web_view
        active_theme = getattr(self, "_current_theme", "dark")

        existing = getattr(self, "player_widget", None)
        if existing is not None and not getattr(existing, "_is_closed", False):
            try:
                self._apply_chrome_theme(active_theme)
                if hasattr(existing, "apply_theme"):
                    existing.apply_theme(active_theme)
                if hasattr(existing, "set_cloud_subtitle_provider"):
                    existing.set_cloud_subtitle_provider(
                        self._list_cloud_subtitles,
                        self._fetch_cloud_subtitle_async,
                    )
                existing._reusable_mode = True
                self.stacked_widget.setCurrentWidget(existing)
                existing.load_media(stream_url, file_name, auto_start=True)
                self._schedule_auto_cloud_subtitle(existing, stream_url, file_name)
                return
            except Exception as exc:
                logger.error("Failed to reuse embedded video player: %s", exc, exc_info=True)

        if self.player_widget:
            if getattr(self, "_video_fullscreen_active", False):
                self.set_video_fullscreen(False)
            self._destroy_video_player_widget()

        self._apply_chrome_theme(active_theme)
        try:
            player_widget = VideoPlayerWidget(
                stream_url,
                file_name,
                auto_start=False,
                theme=active_theme,
            )
            player_widget._reusable_mode = True
            if hasattr(player_widget, "set_cloud_subtitle_provider"):
                player_widget.set_cloud_subtitle_provider(
                    self._list_cloud_subtitles,
                    self._fetch_cloud_subtitle_async,
                )
            player_widget.closed.connect(self.close_player)
            player_widget.fullscreen_toggled.connect(self.set_video_fullscreen)
            self.player_widget = player_widget
            self.stacked_widget.addWidget(player_widget)
            self.stacked_widget.setCurrentWidget(player_widget)
            player_widget.start_playback()
            self._schedule_auto_cloud_subtitle(player_widget, stream_url, file_name)
        except Exception as exc:
            logger.error("Failed to initialize embedded video player: %s", exc, exc_info=True)
            self._destroy_video_player_widget()
            self.stacked_widget.setCurrentWidget(self.web_view)
            self._apply_chrome_theme(self._current_theme)

    def _sync_player_fullscreen_state(self, enabled: bool) -> None:
        """Synchronize fullscreen state and overlay geometry on the embedded video widget."""
        player_widget = getattr(self, "player_widget", None)
        if player_widget is None:
            return
        try:
            if hasattr(player_widget, "set_fullscreen_state"):
                player_widget.set_fullscreen_state(bool(enabled))
            if hasattr(player_widget, "sync_overlay_positions"):
                player_widget.sync_overlay_positions()
        except RuntimeError:
            pass

    def set_video_fullscreen(self, enabled: bool) -> None:
        """Enter or exit native window fullscreen for embedded playback and hide the title bar."""
        enabled = bool(enabled)
        if enabled and getattr(self, "_video_fullscreen_active", False):
            self._sync_player_fullscreen_state(True)
            return
        title_bar = getattr(self, "title_bar", None)
        if title_bar is not None:
            if enabled:
                title_bar.hide()
            else:
                title_bar.show()
        if enabled:
            self._pre_video_fs_maximized = bool(self.isMaximized())
            self._video_fullscreen_active = True
            self.showFullScreen()
        else:
            self._video_fullscreen_active = False
            if getattr(self, "_pre_video_fs_maximized", False):
                self.showMaximized()
            else:
                self.showNormal()
        self._sync_player_fullscreen_state(enabled)

    def close_player(self):
        if getattr(self, "_closing_player", False):
            return
        self._closing_player = True
        try:
            logger.info("Closing embedded video player")
            if getattr(self, "_video_fullscreen_active", False):
                self.set_video_fullscreen(False)
            if hasattr(self.tdrive_service, "stop_video_stream"):
                self.tdrive_service.stop_video_stream()
            target = getattr(self, "_return_widget", None)
            if target is None or self.stacked_widget.indexOf(target) < 0:
                target = self.web_view
            self.stacked_widget.setCurrentWidget(target)
            self._return_widget = self.web_view
            player_widget = getattr(self, "player_widget", None)
            if player_widget is not None and hasattr(player_widget, "reset_for_reuse"):
                try:
                    player_widget.reset_for_reuse()
                except Exception as exc:
                    logger.debug("Resetting reusable video player skipped: %s", exc)
            self._apply_chrome_theme(self._current_theme)
        finally:
            self._closing_player = False

    async def _graceful_shutdown(self):
        logger.info("Performing graceful shutdown (Window hidden)...")
        try:
            await self.tdrive_service.close()
        except asyncio.CancelledError:
            logger.warning("Graceful shutdown task was cancelled unexpectedly.")
        except Exception as e:
            logger.error(f"Error during shutdown: {e}", exc_info=True)
        finally:
            logger.info("Shutdown complete. Quitting application.")
            app = QApplication.instance()
            if app is not None:
                app.quit()

    def request_quit(self, force_no_prompt: bool = False) -> None:
        """Bypass minimize-to-tray and initiate application exit through closeEvent."""
        self._force_quit = True
        self._force_quit_no_prompt = bool(force_no_prompt)
        self.close()

    def closeEvent(self, event: QCloseEvent):
        if self._is_logging_out:
            self._cancel_workspace_transition(dispose=True)
            self._dispose_browser_workspace()
            self._detach_request_interceptor()
            self._detach_web_channel()
            self._destroy_video_player_widget()
            event.accept()
            return

        if getattr(self.tdrive_service, "_is_logging_out", False):
            logger.debug("Ignoring closeEvent while logout is in progress.")
            self._force_quit = False
            self._force_quit_no_prompt = False
            event.ignore()
            return

        existing_task = getattr(self, "_shutdown_task", None)
        if isinstance(existing_task, asyncio.Future) and not existing_task.done():
            event.ignore()
            return

        settings = SettingsManager()
        minimize_to_tray = bool(settings.get("minimizeToTrayOnClose", True))
        if (
            not self._force_quit
            and self._tray_manager is not None
            and self._tray_manager.is_available()
            and minimize_to_tray
        ):
            self._restore_maximized = self.isMaximized()
            self._handle_entered_background("tray")
            self.hide()
            event.ignore()
            self._tray_manager.notify_minimized_once()
            return

        transfer_service = getattr(self.tdrive_service, "_transfer_service", None)
        has_active_transfers = bool(
            transfer_service and hasattr(transfer_service, "has_active_transfers") and transfer_service.has_active_transfers()
        )
        has_active_shares = bool(
            hasattr(self.tdrive_service, "has_active_share_operations")
            and self.tdrive_service.has_active_share_operations()
        )
        confirm_exit = bool(settings.get("confirmExitOnActiveTransfer", True))
        if confirm_exit and not self._force_quit_no_prompt and (has_active_transfers or has_active_shares):
            if not self.isVisible():
                self.bring_to_front()
            reply = QMessageBox.question(
                self,
                get_localized_text("native.exit_confirm_title", "Confirm Exit"),
                get_localized_text(
                    "native.exit_confirm_msg",
                    "There are active transfers in progress. Are you sure you want to cancel them and exit?"
                ),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No
            )
            if reply != QMessageBox.StandardButton.Yes:
                self._force_quit = False
                self._force_quit_no_prompt = False
                event.ignore()
                return

        # Hide window and detach bridge/channel immediately for clean shutdown
        self._cancel_workspace_transition(dispose=True)
        self._disconnect_app_state_signal()
        self._dispose_browser_workspace()
        self._detach_request_interceptor()
        self._detach_web_channel()
        if self._tray_manager is not None:
            self._tray_manager.hide()
        self.hide()
        event.ignore() # Prevent Qt from killing the app immediately

        # Stop video playback immediately so it releases connections to the streaming proxy
        self._destroy_video_player_widget()

        # Start background shutdown task
        self._shutdown_task = asyncio.create_task(self._graceful_shutdown())
        self.tdrive_service._shared_state.background_tasks.add(self._shutdown_task)
        self._shutdown_task.add_done_callback(self.tdrive_service._shared_state.background_tasks.discard)

    def handle_update_install_exit(self) -> None:
        """Gracefully sync cloud metadata and exit so the verified update installer launches after teardown."""
        if self._is_logging_out or getattr(self.tdrive_service, "_is_logging_out", False):
            return
        existing_task = getattr(self, "_shutdown_task", None)
        if isinstance(existing_task, asyncio.Future) and not existing_task.done():
            return
        logger.info("Update installation confirmed; shutting down gracefully before launching installer...")
        self._launch_update_on_exit = True
        self.tdrive_service._launch_update_after_exit = True
        self._force_quit = True
        self._force_quit_no_prompt = True
        self._cancel_workspace_transition(dispose=True)
        self._disconnect_app_state_signal()
        self._dispose_browser_workspace()
        self._detach_request_interceptor()
        self._detach_web_channel()
        self._dispose_web_view()
        if self._tray_manager is not None:
            self._tray_manager.hide()
        self.hide()
        if self.player_widget:
            self._destroy_video_player_widget()
        self._shutdown_task = asyncio.create_task(self._graceful_shutdown())
        self.tdrive_service._shared_state.background_tasks.add(self._shutdown_task)
        self._shutdown_task.add_done_callback(self.tdrive_service._shared_state.background_tasks.discard)

    def handle_app_restart_exit(self) -> None:
        """Gracefully sync cloud metadata and exit so main() relaunches TDrive with the new graphics mode."""
        if self._is_logging_out or getattr(self.tdrive_service, "_is_logging_out", False):
            return
        existing_task = getattr(self, "_shutdown_task", None)
        if isinstance(existing_task, asyncio.Future) and not existing_task.done():
            return
        logger.info("Application restart requested for graphics mode change; shutting down gracefully...")
        self.tdrive_service._restart_app_after_exit = True
        self._force_quit = True
        self._force_quit_no_prompt = True
        self._cancel_workspace_transition(dispose=True)
        self._disconnect_app_state_signal()
        self._dispose_browser_workspace()
        self._detach_request_interceptor()
        self._detach_web_channel()
        self._dispose_web_view()
        if self._tray_manager is not None:
            self._tray_manager.hide()
        self.hide()
        if self.player_widget:
            self._destroy_video_player_widget()
        self._shutdown_task = asyncio.create_task(self._graceful_shutdown())
        self.tdrive_service._shared_state.background_tasks.add(self._shutdown_task)
        self._shutdown_task.add_done_callback(self.tdrive_service._shared_state.background_tasks.discard)
