import asyncio
import ctypes
import json
import logging
import os
import sys
import time
from typing import Optional

os.environ['QT_API'] = 'pyside6'

from core_app.application.system.graphics_mode_manager import (  # noqa: E402
    configure_startup_graphics,
    relaunch_application,
)


def _startup_app_root_early() -> str:
    """Resolve app data root before importing PySide6/QtWebEngine."""
    if getattr(sys, "frozen", False):
        local_app_data = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        root = os.path.join(local_app_data, "TDrive")
        os.makedirs(root, exist_ok=True)
        return root
    return os.path.dirname(os.path.abspath(__file__))


from core_app.core.test_mode import (  # noqa: E402
    TestModeRuntime,
    activate_test_mode,
    deactivate_test_mode,
    get_active_test_mode,
    parse_test_mode_args,
)

_EARLY_APP_ROOT = _startup_app_root_early()
_TEST_MODE_SPEC = parse_test_mode_args(sys.argv[1:], _EARLY_APP_ROOT)
if _TEST_MODE_SPEC is not None:
    activate_test_mode(TestModeRuntime(_TEST_MODE_SPEC))

_ACTIVE_TEST_MODE_EARLY = get_active_test_mode()
configure_startup_graphics(
    str(_ACTIVE_TEST_MODE_EARLY.sandbox_root) if _ACTIVE_TEST_MODE_EARLY is not None else _EARLY_APP_ROOT,
    sync_registry=("--smoke-test" not in sys.argv[1:] and _ACTIVE_TEST_MODE_EARLY is None),
)

# Imports below must run after configure_startup_graphics() sets Qt/Chromium env flags.
from PySide6.QtCore import QObject, Qt  # noqa: E402
from PySide6.QtWidgets import QApplication, QMessageBox, QWidget  # noqa: E402

from qasync import QEventLoop  # noqa: E402

from core_app.application.system.autostart_manager import (  # noqa: E402
    is_autostart_launch,
    resolve_initial_autostart_setting,
)
from core_app.core import logger_config  # noqa: E402
from core_app.core.settings_manager import SettingsManager, get_localized_text  # noqa: E402
from core_app.core.utils import get_app_data_dir  # noqa: E402
from core_app.infrastructure.database.forward_db.forward_database import ForwardDatabaseConnection  # noqa: E402
from core_app.infrastructure.database.main_db.database import DatabaseConnection  # noqa: E402
from core_app.infrastructure.database.share_db.share_database import ShareDatabaseConnection  # noqa: E402
from core_app.presentation.native_ui.link_handler import (  # noqa: E402
    ClipboardLinkMonitor,
    SingleInstanceBridge,
    extract_ingest_link_from_argv,
    extract_share_link_from_argv,
    register_windows_url_protocol,
)
from core_app.presentation.native_ui.tray_manager import SystemTrayManager  # noqa: E402
from core_app.presentation.web_bridge.app_service import TDriveService  # noqa: E402
from core_app.presentation.native_ui.windows.login_window import LoginWindow  # noqa: E402
from core_app.presentation.native_ui.windows.main_window import MainWindow  # noqa: E402
from core_app.presentation.native_ui.windows.splash_screen import SplashScreen  # noqa: E402

logger = logging.getLogger(__name__)


class AppController(QObject):
    def __init__(
        self,
        app: QApplication,
        loop: asyncio.AbstractEventLoop,
        splash: Optional[QWidget] = None,
        single_instance: Optional[SingleInstanceBridge] = None,
        clipboard_monitor: Optional[ClipboardLinkMonitor] = None,
        tray_manager: Optional[SystemTrayManager] = None,
        initial_share_link: Optional[str] = None,
        initial_ingest_payload: Optional[dict] = None,
        autostart_launch: bool = False,
    ):
        super().__init__()
        self.app = app
        self.loop = loop
        self.splash: Optional[QWidget] = splash
        self.login_window: Optional[LoginWindow] = None
        self.main_window: Optional[MainWindow] = None
        self._single_instance = single_instance
        self._clipboard_monitor = clipboard_monitor
        self._tray_manager = tray_manager
        self._pending_share_link: Optional[str] = initial_share_link
        self._pending_ingest_payload: Optional[dict] = initial_ingest_payload
        self._autostart_launch = bool(autostart_launch)
        self._pending_external_activation = False
        self._startup_aborted = False
        self._last_tray_audio_sig: Optional[tuple] = None
        self.tdrive_service = TDriveService(loop=self.loop)

        if self._single_instance is not None:
            self._single_instance.activation_received.connect(self.handle_external_activation)
            if hasattr(self._single_instance, "ingest_activation_received"):
                self._single_instance.ingest_activation_received.connect(self.handle_ingest_activation)
        if self._clipboard_monitor is not None:
            self._clipboard_monitor.share_link_detected.connect(self.handle_clipboard_share_link)
            if hasattr(self._clipboard_monitor, "media_url_detected"):
                self._clipboard_monitor.media_url_detected.connect(self.handle_clipboard_media_url)
        if self._tray_manager is not None:
            self._tray_manager.set_state_provider(self._collect_tray_state)
            if hasattr(self._tray_manager, "menu_about_to_show"):
                self._tray_manager.menu_about_to_show.connect(self._on_tray_menu_about_to_show)
            self._tray_manager.open_requested.connect(self.show_or_activate_window)
            self._tray_manager.view_transfers_requested.connect(self.handle_tray_view_transfers)
            self._tray_manager.toggle_transfers_requested.connect(self.handle_tray_toggle_transfers)
            self._tray_manager.audio_action_requested.connect(self.handle_tray_audio_action)
            self._tray_manager.exit_requested.connect(self.request_exit)

    def _collect_tray_state(self) -> dict:
        """Gather live login, transfer queue, and audio player state for the system tray menu."""
        is_logged_in = bool(
            self.main_window is not None
            and getattr(self.tdrive_service, "_shared_state", None)
            and self.tdrive_service._shared_state.is_logged_in
        )
        transfers = {"active": 0, "paused": 0, "total": 0}
        audio = {"state": "stopped", "file_id": None, "file_name": ""}

        if is_logged_in:
            transfer_service = getattr(self.tdrive_service, "_transfer_service", None)
            if transfer_service is not None and hasattr(transfer_service, "get_tray_transfer_summary"):
                transfers = transfer_service.get_tray_transfer_summary()
            audio_player = getattr(self.tdrive_service, "audio_player", None)
            if audio_player is not None and hasattr(audio_player, "get_state"):
                audio = audio_player.get_state()

        return {
            "is_logged_in": is_logged_in,
            "transfers": transfers,
            "audio": audio,
        }

    def show_or_activate_window(self) -> None:
        """Restore and raise whichever TDrive window is currently active."""
        if self.main_window is not None:
            self.main_window.bring_to_front()
            return
        if self.login_window is not None:
            if hasattr(self.login_window, "bring_to_front"):
                self.login_window.bring_to_front()
            else:
                self.login_window.show()
                self.login_window.raise_()
                self.login_window.activateWindow()
            return
        self._pending_external_activation = True

    def handle_external_activation(self, share_link: str = "") -> None:
        """Bring active TDrive window to front and forward any external share link."""
        self.show_or_activate_window()
        if share_link:
            if self.main_window is not None and self.main_window.bridge is not None:
                self.main_window.bridge.deliver_share_link(share_link)
            else:
                self._pending_share_link = share_link

    def handle_ingest_activation(self, payload_json: str) -> None:
        """Bring active TDrive window to front and route an external tdrive://ingest payload."""
        try:
            payload = json.loads(payload_json) if isinstance(payload_json, str) else payload_json
        except (TypeError, ValueError):
            payload = None
        if not isinstance(payload, dict) or not payload.get("url"):
            return
        self.show_or_activate_window()
        if self.main_window is not None and hasattr(self.main_window, "open_ingest_url"):
            self.main_window.open_ingest_url(str(payload["url"]), str(payload.get("title") or ""))
        else:
            self._pending_ingest_payload = payload

    def handle_clipboard_media_url(self, url: str) -> None:
        """Display the in-window lower-right prompt card for copied media URLs (never sends an OS tray toast)."""
        if not url or self.main_window is None:
            return
        if (
            getattr(self.main_window, "_is_logging_out", False)
            or getattr(self.tdrive_service, "_is_logging_out", False)
        ):
            return
        if hasattr(self.main_window, "show_clipboard_prompt"):
            self.main_window.show_clipboard_prompt(url)

    def handle_clipboard_share_link(self, share_link: str) -> None:
        """Raise logged-in main window and pre-fill Import modal when a valid link is copied."""
        if not share_link or self.main_window is None or self.main_window.bridge is None:
            return
        if (
            getattr(self.main_window, "_is_logging_out", False)
            or getattr(self.tdrive_service, "_is_logging_out", False)
        ):
            return
        self.main_window.bring_to_front()
        self.main_window.bridge.deliver_share_link(share_link)

    def handle_tray_view_transfers(self) -> None:
        """Surface the main window and navigate to the Transfers dashboard."""
        if self.main_window is None:
            self.show_or_activate_window()
            return
        self.main_window.bring_to_front()
        if self.main_window.bridge is not None:
            self.main_window.bridge.tray_action_requested.emit("open_transfers")

    def _on_tray_menu_about_to_show(self) -> None:
        """Suppress inactive-focus auto-pause briefly when the user opens the tray menu."""
        if self.main_window is not None and hasattr(self.main_window, "suppress_inactive_auto_pause"):
            self.main_window.suppress_inactive_auto_pause(1.5)

    def _on_audio_state_changed_for_tray(self, payload) -> None:
        """Refresh tray menu only when audio playback state or track identity actually changes."""
        if self._tray_manager is None:
            return
        parsed = payload
        if isinstance(payload, str):
            try:
                parsed = json.loads(payload)
            except (TypeError, ValueError):
                parsed = None
        sig = (
            (
                str(parsed.get("state") or "").lower(),
                parsed.get("file_id"),
                str(parsed.get("file_name") or ""),
            )
            if isinstance(parsed, dict)
            else None
        )
        if sig == self._last_tray_audio_sig and sig is not None:
            return
        self._last_tray_audio_sig = sig
        self._tray_manager.refresh_state()

    def handle_tray_toggle_transfers(self, action: str) -> None:
        """Forward global pause-all or resume-all transfer requests from the tray menu."""
        if self.main_window is None or self.main_window.bridge is None:
            return
        if hasattr(self.main_window, "suppress_inactive_auto_pause"):
            self.main_window.suppress_inactive_auto_pause(1.5)
        if action == "pause_all":
            self.main_window.bridge.tray_action_requested.emit("pause_all_transfers")
        elif action == "resume_all":
            self.main_window.bridge.tray_action_requested.emit("resume_all_transfers")

    def handle_tray_audio_action(self, action: str) -> None:
        """Forward play/pause, track skip, or Audio Studio open actions from the tray menu."""
        if self.main_window is None or self.main_window.bridge is None:
            return
        if hasattr(self.main_window, "suppress_inactive_auto_pause"):
            self.main_window.suppress_inactive_auto_pause(1.5)
        should_bring_front = action == "open_studio"
        if action == "toggle" and not should_bring_front:
            audio_player = getattr(self.tdrive_service, "audio_player", None)
            state_dict = audio_player.get_state() if audio_player is not None and hasattr(audio_player, "get_state") else {}
            audio_state = str((state_dict or {}).get("state") or "stopped").lower()
            has_track = bool((state_dict or {}).get("file_id") or (state_dict or {}).get("file_name")) and audio_state != "stopped"
            if not has_track:
                should_bring_front = True
        if should_bring_front:
            self.main_window.bring_to_front()
        self.main_window.bridge.tray_action_requested.emit(f"audio_{action}")

    def request_exit(self, force_no_prompt: bool = False) -> None:
        """Request full application termination from the tray menu or OS session shutdown."""
        if self.main_window is not None:
            self.main_window.request_quit(force_no_prompt=force_no_prompt)
            return
        if self.login_window is not None:
            self.login_window.close()
            return
        if self._tray_manager is not None:
            self._tray_manager.hide()
        self.app.quit()

    def _show_startup_offline_dialog(self) -> None:
        """Display a native critical dialog informing the user that TDrive cannot start offline."""
        title = get_localized_text("startup.offline_title", "無網路連線")
        message = get_localized_text(
            "startup.offline_message",
            "偵測不到網路連線，無法開啟 TDrive。請檢查您的網路狀態後再試。",
        )
        QMessageBox.critical(None, title, message)

    def start(self):
        login_status = self.loop.run_until_complete(self.tdrive_service.check_startup_login())

        if login_status.get("network_error"):
            logger.warning("Startup aborted due to network error; showing offline dialog.")
            if self.splash:
                self.splash.close()
                self.splash = None
            self._startup_aborted = True
            self._show_startup_offline_dialog()
            return

        if login_status.get("logged_in"):
            tray_available = self._tray_manager is not None and self._tray_manager.is_available()
            start_minimized = bool(SettingsManager().get("startMinimizedOnBoot", True))
            start_hidden = (
                self._autostart_launch
                and tray_available
                and start_minimized
                and not self._pending_external_activation
                and not self._pending_share_link
            )
            self.show_main_window(self.tdrive_service, start_hidden=start_hidden)
            if getattr(self.tdrive_service._shared_state, "db_locked", False) is not True:
                # Queue background services to start safely AFTER the event loop officially runs forever
                self.tdrive_service._shared_state.create_background_task(
                    self.tdrive_service.start_background_services()
                )
        else:
            # If the session has expired, pass the existing API credentials
            # to the login window for a smoother re-login experience.
            api_id = login_status.get("api_id")
            api_hash = login_status.get("api_hash")
            self.show_login_window(api_id=api_id, api_hash=api_hash)

        if self.splash:
            self.splash.close()

    def show_login_window(self, api_id=None, api_hash=None):
        self.login_window = LoginWindow(self.tdrive_service, self.loop, api_id=api_id, api_hash=api_hash)
        self.login_window.login_successful.connect(self.on_login_successful)
        if self._tray_manager is not None:
            self._tray_manager.show()
            self._tray_manager.refresh_state()
        self.login_window.show()

    def show_main_window(self, service_instance: TDriveService, start_hidden: bool = False):
        if self.login_window:
            self.login_window.close()
            self.login_window.deleteLater()
            self.login_window = None

        self.main_window = MainWindow(service_instance, self.loop, tray_manager=self._tray_manager)
        self.main_window.logged_out.connect(self.on_logout)

        # Re-wire the connection status emitter to the new main window's bridge
        # to ensure UI updates for connection status are handled correctly.
        if self.main_window.bridge and self.main_window.bridge.connection_status_changed:
            service_instance._shared_state.connection_emitter = self.main_window.bridge.connection_status_changed.emit

        if self._clipboard_monitor is not None and self.main_window.bridge is not None:
            self.main_window.bridge.clipboard_copied_by_app.connect(self._clipboard_monitor.ignore_link)
            self.main_window.bridge.clipboard_monitor_toggled.connect(self._clipboard_monitor.set_enabled)
            if hasattr(self.main_window.bridge, "clipboard_media_watch_toggled"):
                self.main_window.bridge.clipboard_media_watch_toggled.connect(
                    self._clipboard_monitor.set_media_watch_enabled
                )
            if hasattr(self.main_window, "clipboard_media_ignored"):
                self.main_window.clipboard_media_ignored.connect(self._clipboard_monitor.ignore_media_url)

        if self._tray_manager is not None and self.main_window.bridge is not None:
            self.main_window.bridge.language_changed.connect(lambda _lang: self._tray_manager.refresh_labels())
            if hasattr(service_instance, "audio_player") and service_instance.audio_player is not None:
                self.main_window.bridge.audio_state_changed.connect(self._on_audio_state_changed_for_tray)

        if self._pending_share_link and self.main_window.bridge is not None:
            self.main_window.bridge.set_pending_share_link(self._pending_share_link)
            self._pending_share_link = None

        if self._pending_ingest_payload and hasattr(self.main_window, "open_ingest_url"):
            pending_url = str(self._pending_ingest_payload.get("url") or "")
            pending_title = str(self._pending_ingest_payload.get("title") or "")
            self._pending_ingest_payload = None
            if pending_url:
                self.main_window.open_ingest_url(pending_url, pending_title)

        if self._tray_manager is not None:
            self._tray_manager.show()
            self._tray_manager.refresh_state()

        if start_hidden and not self._pending_external_activation:
            self.main_window._pending_show_maximized = True
            self.main_window._restore_maximized = True
            logger.info("Started silently in system tray (--autostart).")
        else:
            self._pending_external_activation = False
            self.main_window.showMaximized()

    def on_login_successful(self, service_instance: TDriveService):
        self.show_main_window(service_instance)

    def on_logout(self):
        """Close main window, reset DB singletons and service, and show LoginWindow."""
        if self.main_window:
            self.main_window.close()
            self.main_window.deleteLater()
            self.main_window = None

        self._last_tray_audio_sig = None
        DatabaseConnection._instance = None
        ShareDatabaseConnection._instance = None
        ForwardDatabaseConnection._instance = None
        self.tdrive_service = TDriveService(loop=self.loop)
        if self._tray_manager is not None:
            self._tray_manager.refresh_labels()
        self.show_login_window()


def _has_live_clients(service: TDriveService) -> bool:
    """Return True if the main Telegram client or any worker bot client is still connected."""
    shared_state = getattr(service, "_shared_state", None)
    if not shared_state:
        return False
    if shared_state.client and shared_state.client.is_connected():
        return True
    return any(bot and bot.is_connected() for bot in (getattr(shared_state, "clients_pool", None) or []))


def _has_pending_proactor_handles(loop: asyncio.AbstractEventLoop) -> bool:
    """Return True if the Windows IOCP proactor still holds pending I/O handles."""
    proactor = getattr(loop, "_proactor", None)
    cache = getattr(proactor, "_cache", None)
    return bool(isinstance(cache, dict) and len(cache) > 0)


def _drain_stale_proactor_handles(loop: asyncio.AbstractEventLoop, max_wait_sec: float = 2.0) -> int:
    """Cancel and bound-poll leftover Windows IOCP handles so IocpProactor.close() never hangs."""
    proactor = getattr(loop, "_proactor", None)
    cache = getattr(proactor, "_cache", None)
    if not isinstance(cache, dict) or not cache:
        return 0

    for entry in list(cache.values()):
        fut = entry[0] if isinstance(entry, tuple) and entry else entry
        if getattr(type(fut), "__name__", "") == "_WaitCancelFuture":
            continue
        if callable(getattr(fut, "cancel", None)):
            try:
                fut.cancel()
            except OSError:
                pass

    poll_fn = getattr(proactor, "_poll", None)
    deadline = time.monotonic() + max(0.0, float(max_wait_sec))
    while cache and callable(poll_fn) and time.monotonic() < deadline:
        try:
            poll_fn(0.05)
        except OSError:
            break

    stale_count = len(cache)
    if stale_count:
        logger.warning(
            "Force-clearing %d stale Windows IOCP proactor handle(s) after %.1fs shutdown timeout.",
            stale_count,
            float(max_wait_sec),
        )
        cache.clear()
    return stale_count


async def _shutdown_remaining_resources(controller: AppController, loop: asyncio.AbstractEventLoop) -> None:
    """Close any remaining active service connections and cancel leftover asyncio tasks before loop exit."""
    service = getattr(controller, "tdrive_service", None)
    if service is not None and (not getattr(service, "_closed", False) or _has_live_clients(service)):
        try:
            await service.close()
        except Exception as exc:
            logger.error(f"Error closing TDriveService during final cleanup: {exc}", exc_info=True)

    current = asyncio.current_task(loop)
    pending = [task for task in asyncio.all_tasks(loop) if task is not current and not task.done()]
    if pending:
        logger.debug(f"Cancelling {len(pending)} pending asyncio task(s) before event loop close.")
        for task in pending:
            task.cancel()
        try:
            await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), timeout=5.0)
        except asyncio.TimeoutError:
            logger.warning("Timed out waiting for pending asyncio tasks to finish during exit.")

    if hasattr(loop, "shutdown_asyncgens"):
        try:
            await asyncio.wait_for(loop.shutdown_asyncgens(), timeout=2.0)
        except Exception as exc:
            logger.debug(f"Async generator shutdown finished with warning: {exc}")

    # Allow recently closed TCP/TLS/pipe transports a brief window to flush final IOCP completions.
    await asyncio.sleep(0.15)


def _resolve_app_root() -> str:
    """Return the writable application data root (Test Mode sandbox, %LOCALAPPDATA%\\TDrive when frozen, else repo root)."""
    active_test = get_active_test_mode()
    if active_test is not None:
        active_test.ensure_directories()
        return str(active_test.sandbox_root)
    if getattr(sys, "frozen", False):
        app_root = str(get_app_data_dir())
        os.makedirs(app_root, exist_ok=True)
        return app_root
    return os.path.dirname(os.path.abspath(__file__))


def _sanitize_telethon_cryptg() -> bool:
    """Disable incomplete cryptg namespace packages left behind by stale _internal directories."""
    from telethon.crypto import aes as telethon_aes

    cryptg_mod = getattr(telethon_aes, "cryptg", None)
    if cryptg_mod is None:
        return False
    if callable(getattr(cryptg_mod, "encrypt_ige", None)) and callable(getattr(cryptg_mod, "decrypt_ige", None)):
        return False
    logger.warning(
        "Detected incomplete 'cryptg' module (%r) without encrypt_ige/decrypt_ige; falling back to Telethon AES.",
        cryptg_mod,
    )
    telethon_aes.cryptg = None
    return True


def _run_smoke_test() -> int:
    """Verify bundled resources, Telethon AES-IGE backend, and QtWebEngine startup/teardown."""
    from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineProfile
    from telethon.crypto.aes import AES
    from core_app.core.app_info import APP_VERSION
    from core_app.core.utils import get_resource_path

    _sanitize_telethon_cryptg()
    sample_plain = b"\x01" * 16
    sample_key = b"\x02" * 32
    sample_iv = b"\x03" * 32
    if AES.decrypt_ige(AES.encrypt_ige(sample_plain, sample_key, sample_iv), sample_key, sample_iv) != sample_plain:
        print("TDRIVE_SMOKE_FAIL telethon_aes_ige_roundtrip", file=sys.stderr)
        return 3

    required_paths = [
        get_resource_path("VERSION"),
        get_resource_path("web/index.html"),
        get_resource_path("web/locales/zh-TW.json"),
        get_resource_path("web/locales/en-US.json"),
    ]
    missing = [str(p) for p in required_paths if not p.is_file()]
    if missing:
        print(f"TDRIVE_SMOKE_FAIL missing={missing}", file=sys.stderr)
        return 2

    QApplication.setAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts)
    app = QApplication.instance() or QApplication(sys.argv)
    profile = QWebEngineProfile()
    page = QWebEnginePage(profile)
    page.setHtml("<html><body>ok</body></html>")
    app.processEvents()
    page.deleteLater()
    profile.deleteLater()
    app.processEvents()
    is_frozen = bool(getattr(sys, "frozen", False))
    print(f"TDRIVE_SMOKE_OK version={APP_VERSION} frozen={is_frozen}")
    return 0


def main():
    if "--smoke-test" in sys.argv[1:]:
        raise SystemExit(_run_smoke_test())

    _sanitize_telethon_cryptg()

    # Browser/shell URL protocol launches often inherit a read-only CWD such as System32 or Program Files.
    os.chdir(_resolve_app_root())

    QApplication.setAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts)

    app = QApplication(sys.argv)

    initial_share_link = extract_share_link_from_argv(sys.argv)
    initial_ingest_payload = extract_ingest_link_from_argv(sys.argv)
    autostart_launch = is_autostart_launch(sys.argv)

    active_test_mode = get_active_test_mode()
    if active_test_mode is not None:
        from core_app.presentation.native_ui.link_handler import SERVER_NAME as _BASE_SERVER_NAME

        test_server_name = f"{_BASE_SERVER_NAME}_TestMode"
        single_instance = SingleInstanceBridge(
            server_name=test_server_name,
            mutex_name="Local\\TDrive_TestMode_SingleInstance_Mutex_v1",
        )
        if not single_instance.acquire_instance_lock():
            SingleInstanceBridge.try_forward_with_retry(
                share_link=initial_share_link or "",
                server_name=test_server_name,
                payload=initial_ingest_payload,
            )
            return
    else:
        single_instance = SingleInstanceBridge()
        if not single_instance.acquire_instance_lock():
            SingleInstanceBridge.try_forward_with_retry(
                share_link=initial_share_link or "",
                payload=initial_ingest_payload,
            )
            return

    logger_config.setup_logging()
    app.setQuitOnLastWindowClosed(False)
    if active_test_mode is not None:
        logger.info(
            "Starting TDrive in TEST MODE (sandbox=%s, config=%s).",
            active_test_mode.sandbox_root,
            active_test_mode.config_path,
        )

    # Set AppUserModelID for Windows taskbar icon
    myappid = 'tdrive.client.v1'
    try:
        windll = getattr(ctypes, "windll", None)
        if windll is not None:
            windll.shell32.SetCurrentProcessExplicitAppUserModelID(myappid)
    except Exception as e:
        logger.warning(f"Could not set AppUserModelID: {e}")

    if active_test_mode is None:
        register_windows_url_protocol()
    settings_manager = SettingsManager()
    if active_test_mode is None:
        resolve_initial_autostart_setting(settings_manager)

    from core_app.presentation.native_ui.workspace.isolated_profile import apply_ingest_proxy

    apply_ingest_proxy(str(settings_manager.get("ingestProxy", "") or ""))

    single_instance.start_server()
    clipboard_monitor = ClipboardLinkMonitor(
        app,
        enabled=bool(settings_manager.get("autoDetectClipboardShare", True)),
        media_watch_enabled=bool(settings_manager.get("clipboardWatchMediaUrls", False)),
    )
    tray_manager = SystemTrayManager()

    # Skip splash screen during silent Windows boot auto-start when tray and startMinimizedOnBoot are enabled
    splash = None
    start_minimized_boot = bool(settings_manager.get("startMinimizedOnBoot", True))
    if not (autostart_launch and tray_manager.is_available() and start_minimized_boot):
        splash = SplashScreen()
        splash.show()

    loop = QEventLoop(app)
    asyncio.set_event_loop(loop)

    controller = AppController(
        app,
        loop,
        splash,
        single_instance=single_instance,
        clipboard_monitor=clipboard_monitor,
        tray_manager=tray_manager,
        initial_share_link=initial_share_link,
        initial_ingest_payload=initial_ingest_payload,
        autostart_launch=autostart_launch,
    )
    app.commitDataRequest.connect(lambda _mgr: controller.request_exit(force_no_prompt=True))

    with loop:
        try:
            controller.start()
            if not getattr(controller, "_startup_aborted", False):
                loop.run_forever()
        finally:
            try:
                if hasattr(tray_manager, "cleanup"):
                    tray_manager.cleanup()
                else:
                    tray_manager.hide()
                clipboard_monitor.close()
                service = getattr(controller, "tdrive_service", None)
                has_pending = any(not task.done() for task in asyncio.all_tasks(loop))
                needs_service_close = service is not None and (
                    not getattr(service, "_closed", False) or _has_live_clients(service)
                )
                if needs_service_close or has_pending or _has_pending_proactor_handles(loop):
                    try:
                        loop.run_until_complete(_shutdown_remaining_resources(controller, loop))
                    except Exception as exc:
                        logger.error(f"Failed to drain pending tasks on shutdown: {exc}", exc_info=True)
            finally:
                # Keep OS single-instance lock active until all DB syncs and task drains complete.
                single_instance.close()
                _drain_stale_proactor_handles(loop, max_wait_sec=2.0)
                if active_test_mode is not None:
                    active_test_mode.close()
                    deactivate_test_mode()

    # Launch the verified update installer only after Qt, WebEngine, and the event loop are torn down.
    service = getattr(controller, "tdrive_service", None)
    if service is not None and getattr(service, "_launch_update_after_exit", False):
        service._launch_update_after_exit = False
        pending_path = getattr(service, "_pending_update_installer_path", "")
        if pending_path and hasattr(service, "install_downloaded_update"):
            launch_res = service.install_downloaded_update(pending_path)
            if not isinstance(launch_res, dict) or not launch_res.get("success"):
                logger.error("Post-shutdown update installer launch failed: %s", launch_res)
    elif service is not None and getattr(service, "_restart_app_after_exit", False):
        service._restart_app_after_exit = False
        if not relaunch_application():
            logger.error("Post-shutdown application relaunch failed.")


if __name__ == "__main__":
    main()
