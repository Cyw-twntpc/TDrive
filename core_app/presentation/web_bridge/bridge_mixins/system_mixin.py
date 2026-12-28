"""Window controls, native dialogs, settings, diagnostics, components, and update slots for Bridge."""

import asyncio
import json
import logging
import os
import sys
from typing import TYPE_CHECKING, Any, Optional

from PySide6.QtCore import QUrl, Slot
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QApplication

from core_app.core import logger_config as _lc
from core_app.core.logger_config import LOG_DIR
from core_app.core.utils import check_path_exists
from core_app.presentation.native_ui.gui_utils import (
    core_select_directory,
    core_select_files,
    reveal_in_explorer,
)

logger = logging.getLogger(__name__)


class SystemBridgeMixin:
    """Provides native window/OS dialog helpers, settings, diagnostics, runtime components, and update slots."""

    if TYPE_CHECKING:
        _service: Any
        _settings_manager: Any
        _active_component_requests: dict[str, Any]
        _run_background_task: Any
        _fire_and_forget: Any
        app_restart_requested: Any
        clipboard_copied_by_app: Any
        component_operation_finished: Any
        component_progress_updated: Any
        drag_end: Any
        drag_start: Any
        drag_window: Any
        queryResultReady: Any
        update_install_requested: Any
        update_operation_finished: Any
        update_progress_updated: Any
        window_action: Any

    @Slot()
    def minimize_window(self):
        self.window_action.emit("minimize")

    @Slot()
    def close_window(self):
        self.window_action.emit("close")

    @Slot(int, int)
    def handle_drag_start(self, global_x, global_y):
        self.drag_start.emit(global_x, global_y)

    @Slot(int, int)
    def handle_drag_move(self, global_x, global_y):
        self.drag_window.emit(global_x, global_y)

    @Slot()
    def handle_drag_end(self):
        self.drag_end.emit()

    @Slot(bool, str, result=list)
    def select_files(self, multiple=False, title=""):
        return core_select_files(multiple, title, "")

    @Slot(str, result=str)
    def select_directory(self, title=""):
        return core_select_directory(title, "")

    @Slot(result=str)
    def get_os_sep(self):
        return os.sep

    @Slot(str, result=bool)
    def show_item_in_folder(self, path):
        return reveal_in_explorer(path)

    @Slot(str, result=bool)
    def check_local_exists(self, path):
        return check_path_exists(path)

    @Slot(str, result=str)
    def classify_local_paths(self, paths_json: str) -> str:
        """Classify dropped local filesystem paths into existing files and folders."""
        files = []
        folders = []
        try:
            paths = json.loads(paths_json) if paths_json else []
        except (TypeError, ValueError) as exc:
            logger.warning("Invalid paths JSON in classify_local_paths: %s", exc)
            return json.dumps({"files": [], "folders": []})

        if isinstance(paths, list):
            for raw_path in paths:
                if not isinstance(raw_path, str) or not raw_path:
                    continue
                if os.path.isdir(raw_path):
                    folders.append(raw_path)
                elif os.path.isfile(raw_path):
                    files.append(raw_path)
        return json.dumps({"files": files, "folders": folders})

    @Slot(str)
    def get_settings_async(self, request_id: str):
        coro = asyncio.to_thread(self._settings_manager.get_all)
        self._run_background_task(coro, self.queryResultReady, request_id)

    @Slot(result=str)
    def get_account_scope(self) -> str:
        """Return a stable string identifier scoping per-path UI preferences to the active account."""
        api_id = getattr(getattr(self._service, "_shared_state", None), "api_id", None)
        return str(api_id) if api_id else "default"

    def _get_settings_coordinator(self):
        """Return a SettingsCoordinator bound to the current settings manager and service."""
        coordinator = getattr(self, "_settings_coordinator", None)
        if (
            coordinator is None
            or coordinator._settings_manager is not self._settings_manager
            or coordinator._service is not self._service
        ):
            from core_app.application.system.settings_coordinator import SettingsCoordinator

            coordinator = SettingsCoordinator(self._settings_manager, self._service)
            self._settings_coordinator = coordinator
        return coordinator

    def _dispatch_settings_ui_effects(self, ui_signals: dict, ingest_proxy: Optional[str]) -> None:
        """Apply presentation-layer proxy updates before emitting Qt setting signals."""
        if ingest_proxy is not None:
            from core_app.presentation.native_ui.workspace.isolated_profile import apply_ingest_proxy

            apply_ingest_proxy(ingest_proxy)
        for signal_name, payload in ui_signals.items():
            getattr(self, signal_name).emit(payload)

    @Slot(str, str)
    def save_setting(self, key: str, value: str):
        result = self._get_settings_coordinator().save_setting(key, value)
        self._dispatch_settings_ui_effects(result.ui_signals, result.ingest_proxy)

    @Slot()
    def restore_default_settings(self):
        result = self._get_settings_coordinator().restore_defaults()
        self._dispatch_settings_ui_effects(result.ui_signals, result.ingest_proxy)

    @Slot(str, result=bool)
    def copy_to_clipboard(self, text: str) -> bool:
        """Copy text reliably to the system clipboard via Qt QApplication."""
        try:
            clipboard = QApplication.clipboard()
            if clipboard is not None:
                clean_text = str(text or "")
                self.clipboard_copied_by_app.emit(clean_text)
                clipboard.setText(clean_text)
                return True
        except Exception as exc:
            logger.warning("Failed to copy text to system clipboard: %s", exc)
        return False

    @Slot(result=str)
    def read_from_clipboard(self) -> str:
        """Read text reliably from the system clipboard via Qt QApplication."""
        try:
            clipboard = QApplication.clipboard()
            if clipboard is not None:
                return clipboard.text() or ""
        except Exception as exc:
            logger.warning("Failed to read text from system clipboard: %s", exc)
        return ""

    @Slot(str)
    def get_system_diagnostics_async(self, request_id: str):
        """Fetch sanitized runtime diagnostics asynchronously without blocking UI."""
        coro = asyncio.to_thread(self._service.get_system_diagnostics)
        self._run_background_task(coro, self.queryResultReady, request_id)

    @Slot(str, int, str)
    def get_session_logs_async(self, level: str, limit: int, request_id: str) -> None:
        """Read and filter active session logs asynchronously without blocking UI."""
        coro = asyncio.to_thread(self._service.get_session_logs, level, limit)
        self._run_background_task(coro, self.queryResultReady, request_id)

    @Slot(str)
    def force_cloud_sync_async(self, request_id: str):
        """Flush database metadata snapshots to Telegram immediately."""
        self._run_background_task(self._service.force_cloud_sync(), self.queryResultReady, request_id)

    @Slot(str)
    def get_db_encryption_status_async(self, request_id: str):
        """Return custom cloud DB encryption enabled/locked status asynchronously."""
        coro = asyncio.to_thread(self._service.get_db_encryption_status)
        self._run_background_task(coro, self.queryResultReady, request_id)

    @Slot(str, str)
    def unlock_db_encryption_async(self, password: str, request_id: str):
        """Unlock password-protected cloud databases asynchronously."""
        self._run_background_task(
            self._service.unlock_db_encryption(password), self.queryResultReady, request_id
        )

    @Slot(bool, str, str, str)
    def update_db_encryption_password_async(
        self, enabled: bool, new_password: str, current_password: str, request_id: str
    ):
        """Enable, change, or disable custom cloud DB encryption asynchronously."""
        self._run_background_task(
            self._service.update_db_encryption_password(bool(enabled), new_password, current_password),
            self.queryResultReady,
            request_id,
        )

    @Slot(str)
    def clear_preview_cache_async(self, request_id: str):
        """Clear local preview cache storage asynchronously."""
        coro = asyncio.to_thread(self._service.clear_preview_cache)
        self._run_background_task(coro, self.queryResultReady, request_id)

    @Slot(result=bool)
    def open_logs_folder(self) -> bool:
        """Open the application log directory in the OS file explorer."""
        try:
            target_log_dir = LOG_DIR if LOG_DIR is not None else _lc.resolve_log_dir()
            if not target_log_dir:
                logger.warning("Failed to open logs folder: empty LOG_DIR")
                return False
            abs_log_dir = os.path.abspath(target_log_dir)
            os.makedirs(abs_log_dir, exist_ok=True)
            if sys.platform == "win32" and hasattr(os, "startfile"):
                os.startfile(abs_log_dir)
                return True
            return bool(reveal_in_explorer(abs_log_dir))
        except Exception as exc:
            logger.warning("Failed to open logs folder: %s", exc)
            return False

    @Slot(str)
    def get_components_status_async(self, request_id: str):
        """Query installed/resumable runtime component states asynchronously."""
        coro = asyncio.to_thread(self._service.get_components_status)
        self._run_background_task(coro, self.queryResultReady, request_id)

    @Slot(str, bool, str)
    def download_component_async(self, component_name: str, reinstall: bool, request_id: str):
        """Download, SHA-256 verify, and extract a vendor component with streaming progress."""
        comp_key = str(component_name or "")
        self._active_component_requests[comp_key] = request_id

        def _on_progress(progress_data: dict):
            self.component_progress_updated.emit({"request_id": request_id, **progress_data})

        async def _op():
            try:
                return await self._service.download_component(
                    component_name,
                    reinstall=bool(reinstall),
                    progress_callback=_on_progress,
                )
            finally:
                if self._active_component_requests.get(comp_key) == request_id:
                    self._active_component_requests.pop(comp_key, None)

        self._run_background_task(_op(), self.component_operation_finished, request_id)

    @Slot(str, result=dict)
    def cancel_component_download(self, component_name: str) -> dict:
        """Cancel an in-flight component download while preserving .part progress."""
        return self._service.cancel_component_download(component_name)

    @Slot(bool, str)
    def check_for_updates_async(self, force: bool, request_id: str):
        """Check GitHub Releases API for a newer version without downloading anything."""
        coro = self._service.check_for_updates(force=bool(force))
        self._run_background_task(coro, self.queryResultReady, request_id)

    @Slot(str)
    def download_update_async(self, request_id: str):
        """Download the update installer explicitly confirmed by the user."""
        def _on_progress(progress_data: dict):
            self.update_progress_updated.emit({"request_id": request_id, **progress_data})

        coro = self._service.download_update(progress_callback=_on_progress)
        self._run_background_task(coro, self.update_operation_finished, request_id)

    @Slot(result=dict)
    def cancel_update_download(self) -> dict:
        """Cancel an active installer download."""
        return self._service.cancel_update_download()

    @Slot(str, result=dict)
    def skip_update_version(self, version: str) -> dict:
        """Persist a version string that the user chose to skip."""
        return self._service.skip_update_version(version)

    @Slot(str, str)
    def install_update_async(self, installer_path: str, request_id: str):
        """Validate the downloaded installer first, then trigger graceful shutdown before launching it."""
        async def _op():
            res = await asyncio.to_thread(self._service.prepare_update_install, installer_path)
            self.queryResultReady.emit({"data": res, "request_id": request_id})
            if res.get("success"):
                await asyncio.sleep(0.1)
                self.update_install_requested.emit()

        self._fire_and_forget(_op())

    @Slot(result=str)
    def get_graphics_runtime_info(self) -> str:
        """Return the active startup graphics profile and current persisted toggle value as JSON."""
        from core_app.application.system import graphics_mode_manager

        info = graphics_mode_manager.get_active_graphics_profile().to_dict()
        info["saved_gpu_rendering_enabled"] = bool(self._settings_manager.get("gpuRenderingEnabled", True))
        return json.dumps(info)

    @Slot(bool, result=bool)
    def set_gpu_rendering_and_restart(self, enabled: bool) -> bool:
        """Persist gpuRenderingEnabled preference and request a clean shutdown plus relaunch."""
        self._get_settings_coordinator().save_setting("gpuRenderingEnabled", bool(enabled))
        if self._service is not None:
            self._service._restart_app_after_exit = True
        self.app_restart_requested.emit()
        return True

    @Slot(bool)
    def report_network_status(self, is_online: bool):
        """Receive immediate browser offline/online notifications from QtWebEngine."""
        if self._service is not None and callable(getattr(self._service, "report_network_status", None)):
            self._service.report_network_status(bool(is_online))

    @Slot(str, result=bool)
    def open_external_url(self, url: str) -> bool:
        """Open a validated HTTPS URL in the user's default system browser."""
        clean = str(url or "").strip()
        parsed = QUrl(clean)
        if not parsed.isValid() or parsed.scheme().lower() != "https":
            logger.warning("Rejected non-HTTPS external URL: %s", clean)
            return False
        return bool(QDesktopServices.openUrl(parsed))
