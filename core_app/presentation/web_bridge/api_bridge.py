"""QWebChannel Bridge composing domain mixins over shared async task, event-loop, and teardown primitives."""

import asyncio
import inspect
import json
import logging
from typing import Optional

from PySide6.QtCore import QEventLoop as QtEventLoop, QObject, Signal, Slot
from PySide6.QtGui import QDesktopServices  # noqa: F401 - re-exported for test patch targets
from PySide6.QtWidgets import QApplication  # noqa: F401 - re-exported for test patch targets

from core_app.core.errors import ErrorCode
from core_app.core.logger_config import LOG_DIR  # noqa: F401 - re-exported for test patch targets
from core_app.core.utils import check_path_exists  # noqa: F401 - re-exported for test patch targets
from core_app.presentation.native_ui.gui_utils import (  # noqa: F401 - re-exported for test patch targets
    core_select_directory,
    core_select_files,
    reveal_in_explorer,
)
from core_app.presentation.web_bridge.app_service import TDriveService
from core_app.presentation.web_bridge.bridge_mixins import (
    AuthBridgeMixin,
    FilesBridgeMixin,
    IngestBridgeMixin,
    ShareBridgeMixin,
    SystemBridgeMixin,
    TransferBridgeMixin,
)

logger = logging.getLogger(__name__)


def _close_unstarted_coro(coro) -> None:
    """Close a coroutine that has not started executing to prevent RuntimeWarning leaks."""
    if inspect.iscoroutine(coro) and inspect.getcoroutinestate(coro) == inspect.CORO_CREATED:
        coro.close()


class Bridge(
    AuthBridgeMixin,
    FilesBridgeMixin,
    TransferBridgeMixin,
    ShareBridgeMixin,
    SystemBridgeMixin,
    IngestBridgeMixin,
    QObject,
):
    """QWebChannel facade exposing domain slots and streaming progress signals to the Web UI."""

    # --- UI Update Signals ---
    queryResultReady = Signal(dict)
    play_video_requested = Signal(str, str)
    audio_state_changed = Signal(str)

    # --- Authentication and State Signals ---
    login_event = Signal(dict)
    transfer_progress_updated = Signal(dict)
    folder_content_refresh_required = Signal(list)
    file_status_changed = Signal(list)
    connection_status_changed = Signal(str)
    login_and_initialization_complete = Signal()
    logout_completed = Signal()
    external_paths_dropped = Signal(str)
    external_drag_state_changed = Signal(bool)
    share_progress_updated = Signal(dict)
    share_operation_finished = Signal(dict)
    share_link_received = Signal(str)
    clipboard_copied_by_app = Signal(str)
    clipboard_monitor_toggled = Signal(bool)
    component_progress_updated = Signal(dict)
    component_operation_finished = Signal(dict)
    update_progress_updated = Signal(dict)
    update_operation_finished = Signal(dict)
    update_install_requested = Signal()
    nav_rail_state_changed = Signal(dict)
    open_workspace_requested = Signal(str, str)
    page_transition_ready = Signal(int)
    telegram_jump_requested = Signal(str)
    ingest_url_received = Signal(str)
    clipboard_media_watch_toggled = Signal(bool)

    # --- Window Dragging Signals ---
    drag_window = Signal(int, int)
    drag_start = Signal(int, int)
    drag_end = Signal()

    # --- Window Action Signals ---
    window_action = Signal(str)
    theme_changed = Signal(str)
    language_changed = Signal(str)
    tray_action_requested = Signal(str)

    def emit_external_paths_dropped(self, paths: list[str]) -> None:
        """Forward OS dropped filesystem paths to the Web UI via QWebChannel."""
        if paths:
            self.external_paths_dropped.emit(json.dumps(paths))

    def emit_external_drag_state(self, active: bool) -> None:
        """Notify the Web UI whether an external OS file drag is hovering over the window."""
        self.external_drag_state_changed.emit(bool(active))

    def __init__(
        self,
        tdrive_service: TDriveService,
        loop: asyncio.AbstractEventLoop,
        parent=None,
        attach_runtime_callbacks: bool = True,
    ):
        super().__init__(parent)
        self._service = tdrive_service
        self._loop = loop
        self._is_busy = False
        self._pending_share_link: Optional[str] = None
        self._pending_ingest_payload: Optional[dict] = None
        self._detached = False
        self._attached_runtime_callbacks = bool(attach_runtime_callbacks)

        if self._attached_runtime_callbacks:
            self._service._transfer_service.set_file_status_callback(self._emit_file_status)
            self._service._transfer_service.set_refresh_callback(self._emit_folder_refresh)
            if getattr(self._service, "_share_service", None) is not None:
                self._service._share_service.set_refresh_callback(self._emit_folder_refresh)
            if getattr(self._service, "audio_player", None) is not None:
                self._service.audio_player.set_state_callback(self._emit_audio_state)
            if getattr(self._service, "ingest_service", None) is not None:
                self._service.ingest_service.set_progress_callback(
                    self._service._create_progress_adapter(self._emit_transfer_progress)
                )
                self._service.ingest_service.set_refresh_callback(self._emit_folder_refresh)

        from core_app.core.settings_manager import SettingsManager

        self._settings_manager = SettingsManager()

        self._active_sync_tasks = set()
        self._active_share_tasks: dict[str, asyncio.Task] = {}
        self._active_bg_tasks: dict[str, asyncio.Task] = {}
        self._active_component_requests: dict[str, str] = {}

        if self._attached_runtime_callbacks:
            vm = getattr(self._service, "vendor_manager", None)
            if vm is not None and callable(getattr(vm, "add_progress_listener", None)):
                vm.add_progress_listener(self._emit_component_progress)
            ing = getattr(self._service, "ingest_service", None)
            ym = getattr(ing, "ytdlp_manager", None) if ing is not None else None
            if ym is not None and callable(getattr(ym, "add_progress_listener", None)):
                ym.add_progress_listener(self._emit_component_progress)

        logger.debug("Bridge initialized (attach_runtime_callbacks=%s).", self._attached_runtime_callbacks)

    def _emit_file_status(self, changes) -> None:
        if self._detached:
            return
        try:
            self.file_status_changed.emit(changes)
        except RuntimeError:
            pass

    def _emit_folder_refresh(self, folder_ids) -> None:
        if self._detached:
            return
        try:
            self.folder_content_refresh_required.emit(folder_ids)
        except RuntimeError:
            pass

    def _emit_audio_state(self, state: dict) -> None:
        if self._detached:
            return
        try:
            self.audio_state_changed.emit(json.dumps(state))
        except RuntimeError:
            pass

    def _emit_transfer_progress(self, payload: dict) -> None:
        if self._detached:
            return
        try:
            self.transfer_progress_updated.emit(payload)
        except RuntimeError:
            pass

    def _emit_component_progress(self, payload: dict) -> None:
        """Broadcast forced/background vendor & ingest-tool download progress globally to the Web UI."""
        if self._detached or not isinstance(payload, dict):
            return
        comp_name = str(payload.get("component") or "")
        if comp_name and comp_name in self._active_component_requests:
            return
        try:
            self.component_progress_updated.emit(dict(payload))
        except RuntimeError:
            pass

    def _cancel_task_handle(self, task_obj) -> None:
        if task_obj is None or not hasattr(task_obj, "done") or task_obj.done():
            return
        try:
            if self._loop and self._loop.is_running():
                try:
                    running_loop = asyncio.get_running_loop()
                except RuntimeError:
                    running_loop = None
                if running_loop is self._loop:
                    task_obj.cancel()
                else:
                    self._loop.call_soon_threadsafe(task_obj.cancel)
            else:
                task_obj.cancel()
        except Exception as exc:
            logger.debug("Failed cancelling bridge task handle: %s", exc)

    def detach(self) -> None:
        """Detach UI callbacks and cancel active bridge RPC tasks before window teardown."""
        if self._detached:
            return
        self._detached = True

        for task in list(self._active_sync_tasks):
            self._cancel_task_handle(task)
        self._active_sync_tasks.clear()

        for task in list(self._active_share_tasks.values()):
            self._cancel_task_handle(task)
        self._active_share_tasks.clear()

        for task in list(self._active_bg_tasks.values()):
            self._cancel_task_handle(task)
        self._active_bg_tasks.clear()

        if self._attached_runtime_callbacks and self._service is not None:
            ss = getattr(self._service, "_shared_state", None)
            if ss is not None and getattr(ss, "connection_emitter", None) == self.connection_status_changed.emit:
                ss.connection_emitter = None

            ts = getattr(self._service, "_transfer_service", None)
            if ts is not None:
                if getattr(ts, "_refresh_callback", None) == self._emit_folder_refresh and hasattr(
                    ts, "set_refresh_callback"
                ):
                    ts.set_refresh_callback(None)
                watcher = getattr(ts, "watcher", None)
                if watcher is not None and getattr(watcher, "_callback", None) == self._emit_file_status:
                    watcher._callback = None

            sh = getattr(self._service, "_share_service", None)
            if sh is not None and getattr(sh, "_refresh_callback", None) == self._emit_folder_refresh and hasattr(
                sh, "set_refresh_callback"
            ):
                sh.set_refresh_callback(None)

            ap = getattr(self._service, "audio_player", None)
            if ap is not None and getattr(ap, "_state_callback", None) == self._emit_audio_state and hasattr(
                ap, "set_state_callback"
            ):
                ap.set_state_callback(None)

            ing = getattr(self._service, "ingest_service", None)
            if ing is not None:
                if hasattr(ing, "set_progress_callback"):
                    ing.set_progress_callback(None)
                if getattr(ing, "_refresh_callback", None) == self._emit_folder_refresh and hasattr(
                    ing, "set_refresh_callback"
                ):
                    ing.set_refresh_callback(None)
                ym = getattr(ing, "ytdlp_manager", None)
                if ym is not None and callable(getattr(ym, "remove_progress_listener", None)):
                    ym.remove_progress_listener(self._emit_component_progress)

            vm = getattr(self._service, "vendor_manager", None)
            if vm is not None and callable(getattr(vm, "remove_progress_listener", None)):
                vm.remove_progress_listener(self._emit_component_progress)

            self._active_component_requests.clear()

    def _fire_and_forget(self, coro):
        """Schedule a background coroutine and close it if task creation fails."""
        if self._detached:
            _close_unstarted_coro(coro)
            return None
        try:
            return self._service._shared_state.create_background_task(coro)
        except BaseException:
            _close_unstarted_coro(coro)
            raise

    def _run_background_task(self, coro, result_signal, request_id):
        """Execute a coroutine in background and emit its completion payload via result_signal."""
        if self._detached:
            _close_unstarted_coro(coro)
            return None

        def _safe_emit(payload):
            if self._detached or not result_signal:
                return
            try:
                result_signal.emit(payload)
            except RuntimeError:
                pass

        async def task_wrapper():
            try:
                result = await coro
                _safe_emit({"data": result, "request_id": request_id})
            except asyncio.CancelledError:
                logger.info("Background task was cancelled (request_id: %s).", request_id)
                _safe_emit({"data": {"success": False, "error_code": ErrorCode.CANCELLED}, "request_id": request_id})
            except Exception as exc:
                logger.error("Background task failed (request_id: %s): %s", request_id, exc, exc_info=True)
                _safe_emit({"data": {"success": False, "error_code": ErrorCode.TASK_FAILED}, "request_id": request_id})

        wrapper_coro = task_wrapper()
        try:
            task = self._fire_and_forget(wrapper_coro)
        except BaseException:
            _close_unstarted_coro(wrapper_coro)
            _close_unstarted_coro(coro)
            raise
        if task is not None:
            task._inner_coro = coro
            if request_id:
                self._active_bg_tasks[request_id] = task
                task.add_done_callback(lambda _t, rid=request_id: self._active_bg_tasks.pop(rid, None))
            task.add_done_callback(lambda _t: _close_unstarted_coro(coro))
        return task

    def _wait_for_async(self, coro, timeout: float = 60.0):
        """Synchronously wait for an async coroutine using a local event loop with timeout guard."""
        if self._detached:
            _close_unstarted_coro(coro)
            return {"success": False, "error_code": ErrorCode.CANCELLED}
        if self._is_busy:
            _close_unstarted_coro(coro)
            logger.warning("BUSY: Rejected overlapping critical operation.")
            return {"success": False, "error_code": ErrorCode.BUSY}

        bounded_coro = asyncio.wait_for(coro, timeout=timeout) if timeout and timeout > 0 else coro

        if not self._loop.is_running():
            try:
                return self._loop.run_until_complete(bounded_coro)
            except BaseException:
                _close_unstarted_coro(bounded_coro)
                _close_unstarted_coro(coro)
                raise

        self._is_busy = True
        try:
            task = asyncio.create_task(bounded_coro)
            self._active_sync_tasks.add(task)

            local_qt_loop = QtEventLoop()

            def on_done(future):
                self._active_sync_tasks.discard(future)
                local_qt_loop.quit()

            task.add_done_callback(on_done)
            local_qt_loop.exec()
            return task.result()
        except BaseException:
            _close_unstarted_coro(bounded_coro)
            _close_unstarted_coro(coro)
            raise
        finally:
            self._is_busy = False

    def _async_call(self, coro):
        try:
            return self._wait_for_async(coro)
        except asyncio.TimeoutError:
            logger.error("Error during async call: Operation timed out.")
            return {"success": False, "error_code": ErrorCode.TIMEOUT}
        except asyncio.CancelledError:
            logger.error("Error during async call: Operation was cancelled.")
            return {"success": False, "error_code": ErrorCode.CANCELLED}
        except Exception as exc:
            logger.error("Error during async call: %s", exc, exc_info=True)
            return {"success": False, "error_code": ErrorCode.ASYNC_CALL_FAILED}

    @staticmethod
    def _parse_json_list(raw_json: str) -> list:
        """Safely decode a JSON string expected to represent a list."""
        try:
            parsed = json.loads(raw_json) if raw_json else []
            return parsed if isinstance(parsed, list) else []
        except (TypeError, ValueError) as exc:
            logger.warning("Invalid JSON array payload: %s", exc)
            return []

    @Slot(str, result=bool)
    def cancel_request(self, request_id: str) -> bool:
        """Cancel any active background bridge request by request_id (e.g. on JS timeout)."""
        task = self._active_bg_tasks.get(request_id) or self._active_share_tasks.get(request_id)
        if task is not None and not task.done():
            self._cancel_task_handle(task)
            return True
        return False
