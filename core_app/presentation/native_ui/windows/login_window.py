import asyncio
import json
import logging
import sys
from typing import Any, Optional

from PySide6.QtCore import QUrl, Qt, QPoint, Signal
from PySide6.QtWebChannel import QWebChannel
from PySide6.QtWidgets import QApplication, QMainWindow
from PySide6.QtGui import QIcon, QCloseEvent, QGuiApplication, QColor, QDesktopServices
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineUrlRequestInterceptor

from core_app.core.settings_manager import get_localized_text
from core_app.core.utils import get_resource_path
from core_app.presentation.web_bridge.app_service import TDriveService
from core_app.presentation.web_bridge.api_bridge import Bridge

logger = logging.getLogger(__name__)

class LoginRequestInterceptor(QWebEngineUrlRequestInterceptor):
    """Restrict LoginWindow requests strictly to local bundled assets."""

    _ALLOWED_SCHEMES = frozenset({"file", "data", "blob", "qrc", "about"})

    def is_url_allowed(self, url: QUrl) -> bool:
        scheme = url.scheme().lower()
        if scheme in self._ALLOWED_SCHEMES:
            return True
        if scheme == "devtools" and not getattr(sys, "frozen", False):
            return True
        return False

    def interceptRequest(self, info) -> None:
        if not self.is_url_allowed(info.requestUrl()):
            info.block(True)


class ExternalLinkPage(QWebEnginePage):
    def acceptNavigationRequest(self, url, _type, isMainFrame):
        if _type == QWebEnginePage.NavigationType.NavigationTypeLinkClicked:
            if url.scheme().lower() == "https":
                QDesktopServices.openUrl(url)
            else:
                logger.warning("Blocked non-HTTPS external navigation in LoginWindow: %s", url.scheme())
            return False
        return super().acceptNavigationRequest(url, _type, isMainFrame)

class LoginWindow(QMainWindow):
    login_successful = Signal(TDriveService)

    def __init__(self, tdrive_service: TDriveService, loop: asyncio.AbstractEventLoop, api_id=None, api_hash=None):
        super().__init__()
        self.tdrive_service = tdrive_service
        self._loop = loop
        self._api_id = api_id
        self._api_hash = api_hash
        self._drag_offset: Optional[QPoint] = None
        self._is_ready_to_close = False
        self._is_shutting_down = False
        self._shutdown_task: Optional[asyncio.Task[Any]] = None

        self.setWindowTitle(get_localized_text("login.window_title", "TDrive - Login"))
        self.setWindowIcon(QIcon(str(get_resource_path("web/icon.ico"))))

        self.setWindowFlags(Qt.WindowType.FramelessWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        
        screen = QGuiApplication.primaryScreen()
        screen_geometry = screen.availableGeometry()
        window_width = 440
        window_height = 700
        x = screen_geometry.x() + (screen_geometry.width() - window_width) // 2
        y = screen_geometry.y() + (screen_geometry.height() - window_height) // 2
        self.setGeometry(x, y, window_width, window_height)
        self.setFixedSize(window_width, window_height)

        self.bridge = Bridge(
            self.tdrive_service,
            self._loop,
            parent=self,
            attach_runtime_callbacks=False,
        )
        self.bridge.login_and_initialization_complete.connect(self.on_login_complete)
        self.bridge.window_action.connect(self.handle_window_action)
        self.bridge.drag_window.connect(self.handle_drag_window)
        self.bridge.drag_start.connect(self.handle_drag_start)
        self.bridge.drag_end.connect(self.handle_drag_end)

        self.channel = QWebChannel(self)
        self.channel.registerObject("tdrive_bridge", self.bridge)

        self.web_view = QWebEngineView()
        self.web_view.setPage(ExternalLinkPage(self.web_view))
        self._request_interceptor = LoginRequestInterceptor(self.web_view.page())
        self.web_view.page().setUrlRequestInterceptor(self._request_interceptor)
        self.web_view.page().profile().clearHttpCache()
        self.web_view.page().setWebChannel(self.channel)
        self.web_view.page().setBackgroundColor(QColor(0, 0, 0, 0))
        self.web_view.loadFinished.connect(self.on_load_finished)
        self.web_view.setUrl(QUrl.fromLocalFile(str(get_resource_path("web/login.html"))))
        self.setCentralWidget(self.web_view)

    def on_load_finished(self, success: bool):
        if success and self._api_id and self._api_hash:
            logger.info("Web page loaded. Pre-filling API credentials from expired session.")
            api_id_js = json.dumps(str(self._api_id))
            api_hash_js = json.dumps(str(self._api_hash))
            js_code = f"window.prefill_api_credentials({api_id_js}, {api_hash_js});"
            self.web_view.page().runJavaScript(js_code)

    def on_login_complete(self):
        logger.info("Login process complete. Emitting login_successful signal.")
        self._is_ready_to_close = True
        self.login_successful.emit(self.tdrive_service)

    def bring_to_front(self) -> None:
        """Restore and raise LoginWindow when activated via tray or second-instance launch."""
        if self.isMinimized():
            self.setWindowState((self.windowState() & ~Qt.WindowState.WindowMinimized) | Qt.WindowState.WindowActive)
        self.show()
        self.raise_()
        self.activateWindow()
        
    def handle_window_action(self, action: str):
        if action == "minimize":
            self.showMinimized()
        elif action == "close":
            self.close()
    
    def handle_drag_start(self, global_x: int, global_y: int):
        self._drag_offset = QPoint(global_x - self.pos().x(), global_y - self.pos().y())
    
    def handle_drag_window(self, global_x: int, global_y: int):
        if self._drag_offset:
            self.move(global_x - self._drag_offset.x(), global_y - self._drag_offset.y())

    def handle_drag_end(self):
        self._drag_offset = None

    async def _graceful_shutdown(self):
        """Disconnect any active Telegram client and services before quitting from login window."""
        logger.info("Performing graceful shutdown from LoginWindow...")
        try:
            if self.tdrive_service and hasattr(self.tdrive_service, "close"):
                await self.tdrive_service.close()
        except asyncio.CancelledError:
            logger.warning("LoginWindow graceful shutdown task was cancelled unexpectedly.")
        except Exception as e:
            logger.error(f"Error during LoginWindow shutdown: {e}", exc_info=True)
        finally:
            app = QApplication.instance()
            if app is not None:
                app.quit()

    def _detach_web_channel(self) -> None:
        """Idempotently detach web channel and cancel pending bridge tasks before LoginWindow closes."""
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

    def closeEvent(self, event: QCloseEvent):
        if self._is_ready_to_close:
            self._detach_web_channel()
            event.accept()
            return

        if self._is_shutting_down:
            event.ignore()
            return

        logger.info("Login not complete. Closing the application.")
        self._detach_web_channel()
        if self._loop and self._loop.is_running():
            self._is_shutting_down = True
            self.hide()
            event.ignore()
            self._shutdown_task = self._loop.create_task(self._graceful_shutdown())
            return

        app = QApplication.instance()
        if app is not None:
            app.quit()
        event.accept()
