"""Window controls, native dialogs, settings, diagnostics, components, and update slots for Bridge."""

import asyncio
import json
import logging
import os
import sys

from PySide6.QtCore import QUrl, Slot

logger = logging.getLogger(__name__)


class SystemBridgeMixin:
    """Provides native window/OS dialog helpers, settings, diagnostics, runtime components, and update slots."""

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
        from core_app.presentation.web_bridge import api_bridge as _ab

        return _ab.core_select_files(multiple, title, None)

    @Slot(str, result=str)
    def select_directory(self, title=""):
        from core_app.presentation.web_bridge import api_bridge as _ab

        return _ab.core_select_directory(title, None)

    @Slot(result=str)
    def get_os_sep(self):
        return os.sep

    @Slot(str, result=bool)
    def show_item_in_folder(self, path):
        from core_app.presentation.web_bridge import api_bridge as _ab

        return _ab.reveal_in_explorer(path)

    @Slot(str, result=bool)
    def check_local_exists(self, path):
        from core_app.presentation.web_bridge import api_bridge as _ab

        return _ab.check_path_exists(path)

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

    @Slot(result=str)
    def get_settings(self):
        settings = self._settings_manager.get_all()
        return json.dumps(settings)

    @Slot(str)
    def get_settings_async(self, request_id: str):
        coro = asyncio.to_thread(self._settings_manager.get_all)
        self._run_background_task(coro, self.queryResultReady, request_id)

    @Slot(str, str)
    def save_setting(self, key: str, value: str):
        try:
            val = json.loads(value)
        except json.JSONDecodeError:
            val = value

        if key == "maxConcurrentTransfers":
            from core_app.application.transfer.transfer_service import _clamp_concurrency_limit

            val = _clamp_concurrency_limit(val)
            self._settings_manager.set(key, val)
            self._service.set_transfer_concurrency_limit(val)
            return

        if key == "theme":
            val = "dark" if val == "dark" else "light"
            self._settings_manager.set(key, val)
            self.theme_changed.emit(val)
            return

        if key == "autoDetectClipboardShare":
            enabled = (val is True) or (isinstance(val, str) and val.lower() == "true")
            self._settings_manager.set(key, enabled)
            self.clipboard_monitor_toggled.emit(enabled)
            return

        if key == "clipboardWatchMediaUrls":
            enabled = (val is True) or (isinstance(val, str) and val.lower() == "true")
            self._settings_manager.set(key, enabled)
            self.clipboard_media_watch_toggled.emit(enabled)
            return

        if key in (
            "minimizeToTrayOnClose",
            "showTrayMinimizeNotification",
            "autoPauseVideoInBackground",
            "autoPauseAudioInBackground",
            "confirmExitOnActiveTransfer",
            "startMinimizedOnBoot",
            "ytdlpAutoUpdate",
        ):
            enabled = (val is True) or (isinstance(val, str) and val.lower() == "true")
            self._settings_manager.set(key, enabled)
            return

        if key == "transferSpeedLimitEnabled":
            enabled = (val is True) or (isinstance(val, str) and val.lower() == "true")
            self._settings_manager.set(key, enabled)
            self._service.apply_transfer_speed_limits(enabled=enabled)
            return

        if key in ("uploadSpeedLimitMbps", "downloadSpeedLimitMbps"):
            from core_app.application.transfer.rate_limiter import clamp_speed_limit_mbps

            clamped = clamp_speed_limit_mbps(val)
            self._settings_manager.set(key, clamped)
            if key == "uploadSpeedLimitMbps":
                self._service.apply_transfer_speed_limits(upload_mbps=clamped)
            else:
                self._service.apply_transfer_speed_limits(download_mbps=clamped)
            return

        if key == "realtimeDemandThrottleEnabled":
            enabled = (val is True) or (isinstance(val, str) and val.lower() == "true")
            self._settings_manager.set(key, enabled)
            self._service.apply_realtime_throttle_settings(enabled=enabled)
            return

        if key == "realtimeDemandThrottleMbps":
            from core_app.application.transfer.rate_limiter import clamp_realtime_throttle_mbps

            clamped = clamp_realtime_throttle_mbps(val)
            self._settings_manager.set(key, clamped)
            self._service.apply_realtime_throttle_settings(throttle_mbps=clamped)
            return

        if key == "realtimeDemandIdleSeconds":
            from core_app.application.transfer.rate_limiter import clamp_realtime_idle_seconds

            clamped = clamp_realtime_idle_seconds(val)
            self._settings_manager.set(key, clamped)
            self._service.apply_realtime_throttle_settings(idle_seconds=clamped)
            return

        if key == "preventSleepDuringTransfer":
            enabled = (val is True) or (isinstance(val, str) and val.lower() == "true")
            self._settings_manager.set(key, enabled)
            self._service.set_transfer_prevent_sleep(enabled)
            return

        if key == "previewCacheLimitGb":
            try:
                parsed_gb = int(val)
            except (TypeError, ValueError):
                parsed_gb = 3
            clamped_gb = max(1, min(10, parsed_gb))
            self._settings_manager.set(key, clamped_gb)
            self._service.set_preview_cache_limit_gb(clamped_gb)
            return

        if key == "autoStartOnBoot":
            from core_app.application.system import autostart_manager

            enabled = (val is True) or (isinstance(val, str) and val.lower() == "true")
            self._settings_manager.set(key, enabled)
            autostart_manager.set_autostart_enabled(enabled)
            return

        if key == "language":
            lang_code = str(val or "zh-TW")
            self._settings_manager.set(key, lang_code)
            self.language_changed.emit(lang_code)
            return

        if key == "ingestProxy":
            from core_app.presentation.native_ui.workspace.isolated_profile import apply_ingest_proxy

            proxy_str = str(val or "").strip()
            self._settings_manager.set(key, proxy_str)
            apply_ingest_proxy(proxy_str)
            self.ingest_proxy_changed.emit(proxy_str)
            return

        self._settings_manager.set(key, val)

    @Slot()
    def restore_default_settings(self):
        from core_app.application.system import autostart_manager

        self._settings_manager.restore_defaults()
        self.theme_changed.emit(self._settings_manager.get("theme", "light"))
        self.language_changed.emit(self._settings_manager.get("language", "zh-TW"))
        self.clipboard_monitor_toggled.emit(bool(self._settings_manager.get("autoDetectClipboardShare", True)))
        self.clipboard_media_watch_toggled.emit(bool(self._settings_manager.get("clipboardWatchMediaUrls", False)))
        autostart_manager.set_autostart_enabled(bool(self._settings_manager.get("autoStartOnBoot", True)))
        from core_app.presentation.native_ui.workspace.isolated_profile import apply_ingest_proxy

        proxy_str = str(self._settings_manager.get("ingestProxy", "") or "").strip()
        apply_ingest_proxy(proxy_str)
        self.ingest_proxy_changed.emit(proxy_str)
        self._service.apply_default_runtime_settings(
            preview_cache_limit_gb=int(self._settings_manager.get("previewCacheLimitGb", 3) or 3),
            max_concurrent_transfers=self._settings_manager.get("maxConcurrentTransfers", 3),
            speed_limit_enabled=bool(self._settings_manager.get("transferSpeedLimitEnabled", False)),
            upload_speed_limit_mbps=self._settings_manager.get("uploadSpeedLimitMbps", 0.0),
            download_speed_limit_mbps=self._settings_manager.get("downloadSpeedLimitMbps", 0.0),
            prevent_sleep_during_transfer=bool(self._settings_manager.get("preventSleepDuringTransfer", True)),
            realtime_demand_throttle_enabled=bool(self._settings_manager.get("realtimeDemandThrottleEnabled", True)),
            realtime_demand_throttle_mbps=self._settings_manager.get("realtimeDemandThrottleMbps", 1.0),
            realtime_demand_idle_seconds=self._settings_manager.get("realtimeDemandIdleSeconds", 3.0),
        )

    @Slot(str, result=bool)
    def copy_to_clipboard(self, text: str) -> bool:
        """Copy text reliably to the system clipboard via Qt QApplication."""
        from core_app.presentation.web_bridge import api_bridge as _ab

        try:
            clipboard = _ab.QApplication.clipboard()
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
        from core_app.presentation.web_bridge import api_bridge as _ab

        try:
            clipboard = _ab.QApplication.clipboard()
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
    def clear_preview_cache_async(self, request_id: str):
        """Clear local preview cache storage asynchronously."""
        coro = asyncio.to_thread(self._service.clear_preview_cache)
        self._run_background_task(coro, self.queryResultReady, request_id)

    @Slot(result=bool)
    def open_logs_folder(self) -> bool:
        """Open the application log directory in the OS file explorer."""
        from core_app.core import logger_config as _lc
        from core_app.presentation.web_bridge import api_bridge as _ab

        try:
            target_log_dir = _ab.LOG_DIR if _ab.LOG_DIR != "./file/log" else _lc.LOG_DIR
            if not target_log_dir:
                logger.warning("Failed to open logs folder: empty LOG_DIR")
                return False
            abs_log_dir = os.path.abspath(target_log_dir)
            os.makedirs(abs_log_dir, exist_ok=True)
            if sys.platform == "win32" and hasattr(os, "startfile"):
                os.startfile(abs_log_dir)
                return True
            return bool(_ab.reveal_in_explorer(abs_log_dir))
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

    @Slot(bool)
    def report_network_status(self, is_online: bool):
        """Receive immediate browser offline/online notifications from QtWebEngine."""
        if self._service is not None and callable(getattr(self._service, "report_network_status", None)):
            self._service.report_network_status(bool(is_online))

    @Slot(str, result=bool)
    def open_external_url(self, url: str) -> bool:
        """Open a validated HTTPS URL in the user's default system browser."""
        from core_app.presentation.web_bridge import api_bridge as _ab

        clean = str(url or "").strip()
        parsed = QUrl(clean)
        if not parsed.isValid() or parsed.scheme().lower() != "https":
            logger.warning("Rejected non-HTTPS external URL: %s", clean)
            return False
        return bool(_ab.QDesktopServices.openUrl(parsed))
