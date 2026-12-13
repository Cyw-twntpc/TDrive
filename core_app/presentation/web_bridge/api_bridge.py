import os
import sys
import inspect
import logging
import asyncio
import json
from typing import Optional
from PySide6.QtCore import QObject, Slot, Signal, QUrl, QEventLoop as QtEventLoop
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QApplication
from core_app.presentation.web_bridge.app_service import TDriveService
from core_app.presentation.native_ui.gui_utils import core_select_files, core_select_directory, reveal_in_explorer
from core_app.core.logger_config import LOG_DIR
from core_app.core.utils import check_path_exists
from core_app.core.errors import ErrorCode

logger = logging.getLogger(__name__)


def _close_unstarted_coro(coro) -> None:
    """Closes a coroutine that has not started executing to prevent RuntimeWarning leaks."""
    if inspect.iscoroutine(coro) and inspect.getcoroutinestate(coro) == inspect.CORO_CREATED:
        coro.close()


class Bridge(QObject):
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

    def emit_external_paths_dropped(self, paths: list[str]) -> None:
        """Forward OS dropped filesystem paths to the Web UI via QWebChannel."""
        if paths:
            self.external_paths_dropped.emit(json.dumps(paths))

    def emit_external_drag_state(self, active: bool) -> None:
        """Notify the Web UI whether an external OS file drag is hovering over the window."""
        self.external_drag_state_changed.emit(bool(active))

    # --- Window Dragging Signals ---
    drag_window = Signal(int, int)
    drag_start = Signal(int, int)
    drag_end = Signal()
    
    # --- Window Action Signals ---
    window_action = Signal(str)
    theme_changed = Signal(str)
    language_changed = Signal(str)
    tray_action_requested = Signal(str)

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
        self._is_busy = False # A simple mutex to prevent re-entrant critical async operations.
        self._pending_share_link: Optional[str] = None
        self._detached = False
        self._attached_runtime_callbacks = bool(attach_runtime_callbacks)

        if self._attached_runtime_callbacks:
            # Connect Watcher Signal
            self._service._transfer_service.set_file_status_callback(self._emit_file_status)
            # Connect Folder Refresh Signal
            self._service._transfer_service.set_refresh_callback(self._emit_folder_refresh)
            if getattr(self._service, "_share_service", None) is not None:
                self._service._share_service.set_refresh_callback(self._emit_folder_refresh)
            # Connect Audio Player State Signal
            if getattr(self._service, "audio_player", None) is not None:
                self._service.audio_player.set_state_callback(self._emit_audio_state)

        from core_app.core.settings_manager import SettingsManager
        self._settings_manager = SettingsManager()

        self._active_sync_tasks = set()
        self._active_share_tasks: dict[str, asyncio.Task] = {}
        self._active_bg_tasks: dict[str, asyncio.Task] = {}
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
                if getattr(ts, "_refresh_callback", None) == self._emit_folder_refresh and hasattr(ts, "set_refresh_callback"):
                    ts.set_refresh_callback(None)
                watcher = getattr(ts, "watcher", None)
                if watcher is not None and getattr(watcher, "_callback", None) == self._emit_file_status:
                    watcher._callback = None

            sh = getattr(self._service, "_share_service", None)
            if sh is not None and getattr(sh, "_refresh_callback", None) == self._emit_folder_refresh and hasattr(sh, "set_refresh_callback"):
                sh.set_refresh_callback(None)

            ap = getattr(self._service, "audio_player", None)
            if ap is not None and getattr(ap, "_state_callback", None) == self._emit_audio_state and hasattr(ap, "set_state_callback"):
                ap.set_state_callback(None)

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
        """Executes a coroutine in background and emits result via signal."""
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
                _safe_emit({'data': result, 'request_id': request_id})
            except asyncio.CancelledError:
                logger.info("Background task was cancelled (request_id: %s).", request_id)
                _safe_emit({
                    'data': {"success": False, "error_code": ErrorCode.CANCELLED},
                    'request_id': request_id
                })
            except Exception as e:
                logger.error(f"Background task failed (request_id: %s): {e}", exc_info=True)
                _safe_emit({
                    'data': {"success": False, "error_code": ErrorCode.TASK_FAILED},
                    'request_id': request_id
                })
        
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
        """Synchronously waits for an async coroutine using a local event loop with timeout guard."""
        if self._detached:
            _close_unstarted_coro(coro)
            return {"success": False, "error_code": ErrorCode.CANCELLED}
        if self._is_busy:
            _close_unstarted_coro(coro)
            logger.warning("BUSY: Rejected overlapping critical operation.")
            return {"success": False, "error_code": ErrorCode.BUSY}

        bounded_coro = asyncio.wait_for(coro, timeout=timeout) if timeout and timeout > 0 else coro

        # If the main asyncio loop isn't running, we can run the coroutine directly.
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
                # This callback will run in the asyncio thread, quitting the local Qt loop.
                self._active_sync_tasks.discard(future)
                local_qt_loop.quit()
            
            task.add_done_callback(on_done)
            # This executes the local loop, blocking until quit() is called.
            local_qt_loop.exec()

            return task.result()
        except BaseException:
            _close_unstarted_coro(bounded_coro)
            _close_unstarted_coro(coro)
            raise
        finally:
            self._is_busy = False # Always release the lock

    def _async_call(self, coro):
        try:
            return self._wait_for_async(coro)
        except asyncio.TimeoutError:
            logger.error("Error during async call: Operation timed out.")
            return {"success": False, "error_code": ErrorCode.TIMEOUT}
        except asyncio.CancelledError:
            logger.error("Error during async call: Operation was cancelled.")
            return {"success": False, "error_code": ErrorCode.CANCELLED}
        except Exception as e:
            logger.error(f"Error during async call: {e}", exc_info=True)
            return {"success": False, "error_code": ErrorCode.ASYNC_CALL_FAILED}

    # --- Window Control Slots ---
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

    # --- Native Dialog Slots ---
    @Slot(bool, str, result=list)
    def select_files(self, multiple=False, title=""):
        return core_select_files(multiple, title, None)

    @Slot(str, result=str)
    def select_directory(self, title=""):
        return core_select_directory(title, None)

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

    # --- Authentication Service Slots ---
    @Slot(int, str, result=dict)
    def verify_api_credentials(self, api_id, api_hash):
        return self._async_call(self._service.verify_api_credentials(api_id, api_hash))
    
    @Slot(result=dict)
    def start_qr_login(self):
        # The login_event signal is passed as a callback for real-time updates
        return self._async_call(self._service.start_qr_login(self.login_event.emit))

    @Slot(str, result=dict)
    def send_code_request(self, phone_number):
        return self._async_call(self._service.send_code_request(phone_number))

    @Slot(str, result=dict)
    def submit_verification_code(self, code):
        return self._async_call(self._service.submit_verification_code(code))

    @Slot(str, result=dict)
    def submit_password(self, password):
        return self._async_call(self._service.submit_password(password))
        
    @Slot(result=dict)
    def perform_post_login_initialization(self):
        return self._async_call(self._service.perform_post_login_initialization())

    @Slot(result=dict)
    def get_user_info(self):
        return self._async_call(self._service.get_user_info())

    @Slot(result=dict)
    def get_user_avatar(self):
        return self._async_call(self._service.get_user_avatar())

    @Slot(result=dict)
    def reset_client_for_new_login_method(self):
        return self._async_call(self._service.reset_client_for_new_login_method())

    @Slot(result=dict)
    def logout(self):
        return self._async_call(self._service.logout())

    @Slot()
    def notify_login_complete(self):
        self.login_and_initialization_complete.emit()

    @Slot()
    def notify_logout_complete(self):
        self._pending_share_link = None
        self.logout_completed.emit()

    @Slot(result=dict)
    def get_media_server_info(self):
        return self._service.get_media_server_info()

    @Slot(int, str)
    def get_thumbnail_urls(self, folder_id, request_id):
        coro = self._service.get_thumbnail_urls(folder_id)
        self._run_background_task(coro, self.queryResultReady, request_id)

    @Slot(int)
    def preload_image(self, map_id):
        self._fire_and_forget(self._service.preload_image(map_id))

    @Slot(int, str)
    def get_thumbnails(self, folder_id, request_id):
        coro = self._service._file_service.get_thumbnails(folder_id)
        self._run_background_task(coro, self.queryResultReady, request_id)

    @Slot(int, str)
    def get_preview(self, map_id, request_id):
        coro = self._service._file_service.get_preview(map_id)
        self._run_background_task(coro, self.queryResultReady, request_id)

    @Slot(int, str)
    def get_preview_file(self, map_id, request_id):
        coro = self._service.get_preview_file(map_id)
        self._run_background_task(coro, self.queryResultReady, request_id)

    @Slot(int, str)
    def load_full_document(self, map_id, request_id):
        coro = self._service.load_full_document(map_id)
        self._run_background_task(coro, self.queryResultReady, request_id)

    @Slot(int, str)
    def get_preview_text(self, map_id, request_id):
        coro = self._service.get_preview_text(map_id)
        self._run_background_task(coro, self.queryResultReady, request_id)

    @Slot(int, int, str)
    def get_text_page(self, map_id, page_index, request_id):
        coro = self._service.get_text_page(map_id, page_index)
        self._run_background_task(coro, self.queryResultReady, request_id)

    @Slot(int, str)
    def play_video(self, file_id, request_id):
        async def task_wrapper():
            try:
                payload = await self._service.play_video(file_id)
                if payload.get("success") and not payload.get("stale") and "stream_url" in payload:
                    file_name = payload.get("file_name", "Unknown Video")
                    self.play_video_requested.emit(payload["stream_url"], file_name)
                
                payload_with_req = {'data': payload, 'request_id': request_id}
                self.queryResultReady.emit(payload_with_req)
            except Exception as e:
                logger.error(f"Play video failed (request_id: {request_id}): {e}", exc_info=True)
                error_payload = {
                    'data': {"success": False, "error_code": ErrorCode.TASK_FAILED},
                    'request_id': request_id
                }
                self.queryResultReady.emit(error_payload)
        
        self._fire_and_forget(task_wrapper())

    @staticmethod
    def _parse_json_list(raw_json: str) -> list:
        """Safely decode a JSON string expected to represent a list."""
        try:
            parsed = json.loads(raw_json) if raw_json else []
            return parsed if isinstance(parsed, list) else []
        except (TypeError, ValueError) as exc:
            logger.warning("Invalid JSON array payload: %s", exc)
            return []

    @Slot(int, str)
    def play_audio(self, file_id: int, request_id: str):
        """Start streaming audio playback for a cloud file map ID."""
        coro = self._service.play_audio(file_id)
        self._run_background_task(coro, self.queryResultReady, request_id)

    @Slot(str, int, result=dict)
    def control_audio(self, action: str, value: int):
        """Execute synchronous audio player control action (toggle/pause/resume/stop/seek/volume/mute)."""
        return self._service.control_audio(action, value)

    @Slot(int)
    def preload_audio(self, file_id: int):
        """Trigger non-blocking background preload of the next queued audio track."""
        self._fire_and_forget(self._service.preload_audio(file_id))

    @Slot(result=dict)
    def get_all_audio_files(self):
        """Return all active audio files stored across cloud folders."""
        return self._service.get_all_audio_files()

    @Slot(result=dict)
    def get_playlists(self):
        """Return all locally persisted playlists."""
        return self._service.get_playlists()

    @Slot(str, result=dict)
    def get_playlist_items(self, playlist_id: str):
        """Return tracks inside a specific local playlist."""
        return self._service.get_playlist_items(playlist_id)

    @Slot(str, result=dict)
    def create_playlist(self, name: str):
        """Create a new local playlist."""
        return self._service.create_playlist(name)

    @Slot(str, str, result=dict)
    def rename_playlist(self, playlist_id: str, new_name: str):
        """Rename a local playlist."""
        return self._service.rename_playlist(playlist_id, new_name)

    @Slot(str, result=dict)
    def delete_playlist(self, playlist_id: str):
        """Delete a local playlist."""
        return self._service.delete_playlist(playlist_id)

    @Slot(str, str, result=dict)
    def add_to_playlist(self, playlist_id: str, map_ids_json: str):
        """Add track map IDs (JSON array) to a local playlist."""
        return self._service.add_to_playlist(playlist_id, self._parse_json_list(map_ids_json))

    @Slot(str, int, result=dict)
    def remove_from_playlist(self, playlist_id: str, map_id: int):
        """Remove a track by map ID from a local playlist."""
        return self._service.remove_from_playlist(playlist_id, map_id)

    @Slot(str, str, result=dict)
    def reorder_playlist_items(self, playlist_id: str, ordered_map_ids_json: str):
        """Reorder tracks in a local playlist using a JSON array of map IDs."""
        return self._service.reorder_playlist_items(playlist_id, self._parse_json_list(ordered_map_ids_json))

    # --- File and Folder Service Slots (Event-driven) ---
    @Slot(int, str)
    def get_folder_contents(self, folder_id, request_id):
        coro = self._service.get_folder_contents(folder_id)
        self._run_background_task(coro, self.queryResultReady, request_id)

    @Slot(int, str, str)
    def search_db_items(self, base_folder_id, search_term, request_id):
        emitter = self.queryResultReady.emit
        coro = self._service.search_db_items(base_folder_id, search_term, emitter, request_id)
        task = self._fire_and_forget(coro)
        if task is not None and request_id:
            self._active_bg_tasks[request_id] = task
            task.add_done_callback(lambda _t, rid=request_id: self._active_bg_tasks.pop(rid, None))

    # --- File and Folder Service Slots (Async with return) ---
    @Slot(result=list)
    def get_folder_tree_data(self):
        return self._service.get_folder_tree_data()

    @Slot(int, result=dict)
    def get_folder_contents_recursive(self, folder_id):
        return self._async_call(self._service.get_folder_contents_recursive(folder_id))

    @Slot(int, result=str)
    def get_file_extended_details(self, map_id: int) -> str:
        res_dict = self._async_call(self._service.get_file_extended_details(map_id))
        return json.dumps(res_dict)

    @Slot(int, str, result=dict)
    def create_folder(self, parent_id, folder_name):
        return self._async_call(self._service.create_folder(parent_id, folder_name))

    @Slot(int, str, str, result=dict)
    def rename_item(self, item_id, new_name, item_type):
        return self._async_call(self._service.rename_item(item_id, new_name, item_type))

    @Slot(list, result=dict)
    def delete_items(self, items):
        return self._async_call(self._service.delete_items(items))

    @Slot(list, result=dict)
    def restore_items(self, items):
        return self._async_call(self._service.restore_items(items))

    @Slot(list, result=dict)
    def delete_items_permanently(self, items):
        return self._async_call(self._service.delete_items_permanently(items))

    @Slot(result=dict)
    def empty_trash(self):
        return self._async_call(self._service.empty_trash())

    @Slot(result=dict)
    def get_trash_items(self):
        return self._async_call(self._service.get_trash_items())

    @Slot(list, int, result=dict)
    def move_items(self, items, target_folder_id):
        return self._async_call(self._service.move_items(items, target_folder_id))

    # --- Non-Blocking File / Folder / Trash Slots (queryResultReady) ---
    @Slot(int, str, str)
    def create_folder_async(self, parent_id: int, folder_name: str, request_id: str):
        self._run_background_task(self._service.create_folder(parent_id, folder_name), self.queryResultReady, request_id)

    @Slot(int, str, str, str)
    def rename_item_async(self, item_id: int, new_name: str, item_type: str, request_id: str):
        self._run_background_task(self._service.rename_item(item_id, new_name, item_type), self.queryResultReady, request_id)

    @Slot(list, str)
    def delete_items_async(self, items: list, request_id: str):
        self._run_background_task(self._service.delete_items(items), self.queryResultReady, request_id)

    @Slot(list, str)
    def restore_items_async(self, items: list, request_id: str):
        self._run_background_task(self._service.restore_items(items), self.queryResultReady, request_id)

    @Slot(list, str)
    def delete_items_permanently_async(self, items: list, request_id: str):
        self._run_background_task(self._service.delete_items_permanently(items), self.queryResultReady, request_id)

    @Slot(str)
    def empty_trash_async(self, request_id: str):
        self._run_background_task(self._service.empty_trash(), self.queryResultReady, request_id)

    @Slot(str)
    def get_trash_items_async(self, request_id: str):
        self._run_background_task(self._service.get_trash_items(), self.queryResultReady, request_id)

    @Slot(list, int, str)
    def move_items_async(self, items: list, target_folder_id: int, request_id: str):
        self._run_background_task(self._service.move_items(items, target_folder_id), self.queryResultReady, request_id)

    @Slot(int, str)
    def get_file_extended_details_async(self, map_id: int, request_id: str):
        self._run_background_task(self._service.get_file_extended_details(map_id), self.queryResultReady, request_id)

    # --- Transfer Service Slots ---
    @Slot(int, list, result=dict)
    def upload_files(self, parent_id, local_paths):
        return self._service.upload_files(parent_id, local_paths, self.transfer_progress_updated.emit)

    @Slot(int, str, str, result=dict)
    def upload_folder(self, parent_id, folder_path, task_id):
        return self._service.upload_folder(parent_id, folder_path, task_id, self.transfer_progress_updated.emit)

    @Slot(list, str, result=dict)
    def download_items(self, items, destination_dir):
        return self._service.download_items(items, destination_dir, self.transfer_progress_updated.emit)

    @Slot(str, result=dict)
    def cancel_transfer(self, task_id):
        async def _do_cancel():
            try:
                self._service.cancel_transfer(task_id)
            except Exception as e:
                logger.error(f"Error cancelling task {task_id}: {e}")

        self._fire_and_forget(_do_cancel())
        return {"success": True}

    @Slot(str, result=dict)
    def pause_transfer(self, task_id):
        async def _do_pause():
            try:
                self._service.pause_transfer(task_id, self.transfer_progress_updated.emit)
            except Exception as e:
                logger.error(f"Error pausing task {task_id}: {e}")

        self._fire_and_forget(_do_pause())
        return {"success": True}

    @Slot(str, result=dict)
    def resume_transfer(self, task_id):
        async def _do_resume():
            try:
                self._service.resume_transfer(task_id, self.transfer_progress_updated.emit)
            except Exception as e:
                 logger.error(f"Error resuming task {task_id}: {e}")

        self._fire_and_forget(_do_resume())
        return {"success": True}

    @Slot(str, result=dict)
    def remove_transfer_history(self, task_id):
        return self._service.remove_transfer_history(task_id)

    @Slot(result=dict)
    def get_incomplete_transfers(self):
        return self._service.get_incomplete_transfers()

    @Slot(result=dict)
    def get_all_file_statuses(self):
        return self._service._transfer_service.watcher.get_all_statuses()

    @Slot(result=dict)
    def get_initial_stats(self):
        return self._service.get_transfer_config()

    @Slot(str, result=dict)
    def reorder_transfers(self, ordered_task_ids_json: str):
        """Reorder queued transfer tasks using a JSON array of task IDs."""
        try:
            ordered_ids = json.loads(ordered_task_ids_json) if ordered_task_ids_json else []
        except (TypeError, ValueError) as exc:
            logger.warning("Invalid ordered task IDs JSON in reorder_transfers: %s", exc)
            return {"success": False, "reordered": 0}
        return self._service.reorder_queued_tasks(ordered_ids)

    # --- Settings Management ---
    @Slot(result=str)
    def get_settings(self):
        settings = self._settings_manager.get_all()
        return json.dumps(settings)

    @Slot(str, str)
    def save_setting(self, key: str, value: str):
        # Value is passed as a JSON string from JS for simplicity
        try:
            val = json.loads(value)
        except json.JSONDecodeError:
            val = value

        if key == "maxConcurrentTransfers":
            from core_app.application.transfer.transfer_service import _clamp_concurrency_limit
            val = _clamp_concurrency_limit(val)
            self._settings_manager.set(key, val)
            transfer_service = getattr(self._service, "_transfer_service", None)
            if transfer_service is not None:
                transfer_service.set_concurrency_limit(val)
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

        if key in (
            "minimizeToTrayOnClose",
            "showTrayMinimizeNotification",
            "autoPauseVideoInBackground",
            "autoPauseAudioInBackground",
            "confirmExitOnActiveTransfer",
            "startMinimizedOnBoot",
        ):
            enabled = (val is True) or (isinstance(val, str) and val.lower() == "true")
            self._settings_manager.set(key, enabled)
            return

        if key == "transferSpeedLimitEnabled":
            enabled = (val is True) or (isinstance(val, str) and val.lower() == "true")
            self._settings_manager.set(key, enabled)
            transfer_service = getattr(self._service, "_transfer_service", None)
            if transfer_service is not None and hasattr(transfer_service, "apply_speed_limits"):
                transfer_service.apply_speed_limits(enabled=enabled)
            return

        if key in ("uploadSpeedLimitMbps", "downloadSpeedLimitMbps"):
            from core_app.application.transfer.rate_limiter import clamp_speed_limit_mbps

            clamped = clamp_speed_limit_mbps(val)
            self._settings_manager.set(key, clamped)
            transfer_service = getattr(self._service, "_transfer_service", None)
            if transfer_service is not None and hasattr(transfer_service, "apply_speed_limits"):
                if key == "uploadSpeedLimitMbps":
                    transfer_service.apply_speed_limits(upload_mbps=clamped)
                else:
                    transfer_service.apply_speed_limits(download_mbps=clamped)
            return

        if key == "preventSleepDuringTransfer":
            enabled = (val is True) or (isinstance(val, str) and val.lower() == "true")
            self._settings_manager.set(key, enabled)
            transfer_service = getattr(self._service, "_transfer_service", None)
            if transfer_service is not None and hasattr(transfer_service, "set_prevent_sleep"):
                transfer_service.set_prevent_sleep(enabled)
            return

        if key == "previewCacheLimitGb":
            try:
                parsed_gb = int(val)
            except (TypeError, ValueError):
                parsed_gb = 3
            clamped_gb = max(1, min(10, parsed_gb))
            self._settings_manager.set(key, clamped_gb)
            preview_cache = getattr(self._service, "_preview_cache", None)
            if preview_cache is not None and hasattr(preview_cache, "set_max_cache_size_gb"):
                preview_cache.set_max_cache_size_gb(clamped_gb)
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

        self._settings_manager.set(key, val)

    @Slot()
    def restore_default_settings(self):
        from core_app.application.system import autostart_manager

        self._settings_manager.restore_defaults()
        self.theme_changed.emit(self._settings_manager.get("theme", "light"))
        self.language_changed.emit(self._settings_manager.get("language", "zh-TW"))
        self.clipboard_monitor_toggled.emit(bool(self._settings_manager.get("autoDetectClipboardShare", True)))
        autostart_manager.set_autostart_enabled(bool(self._settings_manager.get("autoStartOnBoot", True)))
        preview_cache = getattr(self._service, "_preview_cache", None)
        if preview_cache is not None and hasattr(preview_cache, "set_max_cache_size_gb"):
            preview_cache.set_max_cache_size_gb(int(self._settings_manager.get("previewCacheLimitGb", 3) or 3))
        transfer_service = getattr(self._service, "_transfer_service", None)
        if transfer_service is not None:
            default_limit = self._settings_manager.get("maxConcurrentTransfers", 3)
            transfer_service.set_concurrency_limit(default_limit)
            if hasattr(transfer_service, "apply_speed_limits"):
                transfer_service.apply_speed_limits(
                    enabled=bool(self._settings_manager.get("transferSpeedLimitEnabled", False)),
                    upload_mbps=self._settings_manager.get("uploadSpeedLimitMbps", 0.0),
                    download_mbps=self._settings_manager.get("downloadSpeedLimitMbps", 0.0),
                )
            if hasattr(transfer_service, "set_prevent_sleep"):
                transfer_service.set_prevent_sleep(
                    bool(self._settings_manager.get("preventSleepDuringTransfer", True))
                )

    def set_pending_share_link(self, share_link: str) -> None:
        """Queue a captured share link until the web UI finishes initializing."""
        self._pending_share_link = str(share_link or "").strip() or None

    def deliver_share_link(self, share_link: str) -> None:
        """Deliver a captured share link immediately to the web UI while keeping a fallback copy."""
        clean = str(share_link or "").strip()
        if not clean:
            return
        self._pending_share_link = clean
        self.share_link_received.emit(clean)

    @Slot(result=str)
    def consume_pending_share_link(self) -> str:
        """Pop and return any pending external share link queued before Web UI readiness."""
        link = self._pending_share_link or ""
        self._pending_share_link = None
        return link

    # --- Share Service Slots ---
    def _track_share_task(self, request_id: str, task: Optional[asyncio.Task]) -> None:
        """Register an active share task by request_id so callers can cancel mid-flight."""
        if task is None:
            return
        self._active_share_tasks[request_id] = task
        task.add_done_callback(lambda _t, rid=request_id: self._active_share_tasks.pop(rid, None))

    @Slot(str, str)
    def create_share_async(self, items_json: str, request_id: str):
        """Create an encrypted share package in background and emit progress/result signals."""
        items = self._parse_json_list(items_json)

        def _on_progress(progress_data: dict):
            self.share_progress_updated.emit({"request_id": request_id, **progress_data})

        coro = self._service.create_share(items, progress_callback=_on_progress)
        task = self._run_background_task(coro, self.share_operation_finished, request_id)
        self._track_share_task(request_id, task)

    @Slot(str, str)
    def preview_share_async(self, share_link: str, request_id: str):
        """Inspect and decrypt a share package header/structure in background before importing."""
        def _on_progress(progress_data: dict):
            self.share_progress_updated.emit({"request_id": request_id, **progress_data})

        coro = self._service.preview_share(share_link, progress_callback=_on_progress)
        task = self._run_background_task(coro, self.share_operation_finished, request_id)
        self._track_share_task(request_id, task)

    @Slot(str, str)
    def import_share_async(self, share_link: str, request_id: str):
        """Import a share link in background and emit progress/result signals."""
        def _on_progress(progress_data: dict):
            self.share_progress_updated.emit({"request_id": request_id, **progress_data})

        coro = self._service.import_share(share_link, progress_callback=_on_progress)
        task = self._run_background_task(coro, self.share_operation_finished, request_id)
        self._track_share_task(request_id, task)

    @Slot(str, result=bool)
    def cancel_share_operation(self, request_id: str) -> bool:
        """Cancel an active share create, preview, or import operation by request_id."""
        task = self._active_share_tasks.get(request_id)
        if task is not None and not task.done():
            self._cancel_task_handle(task)
            return True
        return False

    @Slot(str, result=bool)
    def cancel_request(self, request_id: str) -> bool:
        """Cancel any active background bridge request by request_id (e.g. on JS timeout)."""
        task = self._active_bg_tasks.get(request_id) or self._active_share_tasks.get(request_id)
        if task is not None and not task.done():
            self._cancel_task_handle(task)
            return True
        return False

    @Slot(str)
    def get_shares_async(self, request_id: str):
        """List all created shares asynchronously via queryResultReady."""
        self._run_background_task(self._service.get_shares(), self.queryResultReady, request_id)

    @Slot(int, str)
    def delete_share_async(self, share_id: int, request_id: str):
        """Delete a share package and orphan relay chunks asynchronously."""
        self._run_background_task(self._service.delete_share(share_id), self.share_operation_finished, request_id)

    # --- Non-Blocking Auth & Directory Slots (queryResultReady) ---
    @Slot(str)
    def detect_country_by_ip_async(self, request_id: str):
        """Detect user ISO country code from public IP without blocking the Qt event loop."""
        self._run_background_task(self._service.detect_country_by_ip(), self.queryResultReady, request_id)

    @Slot(str)
    def get_user_info_async(self, request_id: str):
        """Fetch logged-in Telegram user profile without blocking the Qt event loop."""
        self._run_background_task(self._service.get_user_info(), self.queryResultReady, request_id)

    @Slot(str)
    def get_user_avatar_async(self, request_id: str):
        """Fetch user avatar bytes without blocking the Qt event loop."""
        self._run_background_task(self._service.get_user_avatar(), self.queryResultReady, request_id)

    @Slot(str)
    def logout_async(self, request_id: str):
        """Log out asynchronously and emit completion via queryResultReady."""
        self._run_background_task(self._service.logout(), self.queryResultReady, request_id)

    @Slot(str)
    def get_folder_tree_data_async(self, request_id: str):
        """Load the folder tree off the main thread without acquiring _is_busy."""
        coro = asyncio.to_thread(self._service.get_folder_tree_data)
        self._run_background_task(coro, self.queryResultReady, request_id)

    @Slot(int, str)
    def get_folder_contents_recursive_async(self, folder_id: int, request_id: str):
        """Load recursive folder contents asynchronously via queryResultReady."""
        coro = self._service.get_folder_contents_recursive(folder_id)
        self._run_background_task(coro, self.queryResultReady, request_id)

    @Slot(str, result=bool)
    def copy_to_clipboard(self, text: str) -> bool:
        """Copy text reliably to the system clipboard via Qt QApplication."""
        try:
            clipboard = QApplication.clipboard()
            if clipboard is not None:
                clean_text = str(text or "")
                # Notify clipboard monitor before setText synchronously emits dataChanged
                self.clipboard_copied_by_app.emit(clean_text)
                clipboard.setText(clean_text)
                return True
        except Exception as exc:
            logger.warning(f"Failed to copy text to system clipboard: {exc}")
        return False

    @Slot(result=str)
    def read_from_clipboard(self) -> str:
        """Read text reliably from the system clipboard via Qt QApplication."""
        try:
            clipboard = QApplication.clipboard()
            if clipboard is not None:
                return clipboard.text() or ""
        except Exception as exc:
            logger.warning(f"Failed to read text from system clipboard: {exc}")
        return ""

    # --- Diagnostics & Maintenance Slots ---
    @Slot(str)
    def get_system_diagnostics_async(self, request_id: str):
        """Fetch sanitized runtime diagnostics asynchronously without blocking UI."""
        coro = asyncio.to_thread(self._service.get_system_diagnostics)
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
        try:
            abs_log_dir = os.path.abspath(LOG_DIR)
            os.makedirs(abs_log_dir, exist_ok=True)
            if sys.platform == "win32" and hasattr(os, "startfile"):
                os.startfile(abs_log_dir)
                return True
            return bool(reveal_in_explorer(abs_log_dir))
        except Exception as exc:
            logger.warning(f"Failed to open logs folder: {exc}")
            return False

    # --- Non-Blocking Auth, Settings, Transfer & Audio Slots (queryResultReady) ---
    @Slot(int, str, str)
    def verify_api_credentials_async(self, api_id: int, api_hash: str, request_id: str):
        self._run_background_task(
            self._service.verify_api_credentials(api_id, api_hash),
            self.queryResultReady,
            request_id,
        )

    @Slot(str)
    def start_qr_login_async(self, request_id: str):
        self._run_background_task(
            self._service.start_qr_login(self.login_event.emit),
            self.queryResultReady,
            request_id,
        )

    @Slot(str, str)
    def send_code_request_async(self, phone_number: str, request_id: str):
        self._run_background_task(
            self._service.send_code_request(phone_number),
            self.queryResultReady,
            request_id,
        )

    @Slot(str, str)
    def submit_verification_code_async(self, code: str, request_id: str):
        self._run_background_task(
            self._service.submit_verification_code(code),
            self.queryResultReady,
            request_id,
        )

    @Slot(str, str)
    def submit_password_async(self, password: str, request_id: str):
        self._run_background_task(
            self._service.submit_password(password),
            self.queryResultReady,
            request_id,
        )

    @Slot(str)
    def perform_post_login_initialization_async(self, request_id: str):
        self._run_background_task(
            self._service.perform_post_login_initialization(),
            self.queryResultReady,
            request_id,
        )

    @Slot(str)
    def reset_client_for_new_login_method_async(self, request_id: str):
        self._run_background_task(
            self._service.reset_client_for_new_login_method(),
            self.queryResultReady,
            request_id,
        )

    @Slot(str)
    def get_settings_async(self, request_id: str):
        coro = asyncio.to_thread(self._settings_manager.get_all)
        self._run_background_task(coro, self.queryResultReady, request_id)

    @Slot(str)
    def get_incomplete_transfers_async(self, request_id: str):
        coro = asyncio.to_thread(self._service.get_incomplete_transfers)
        self._run_background_task(coro, self.queryResultReady, request_id)

    @Slot(str)
    def get_all_file_statuses_async(self, request_id: str):
        coro = asyncio.to_thread(self._service._transfer_service.watcher.get_all_statuses)
        self._run_background_task(coro, self.queryResultReady, request_id)

    @Slot(str)
    def get_initial_stats_async(self, request_id: str):
        coro = asyncio.to_thread(self._service.get_transfer_config)
        self._run_background_task(coro, self.queryResultReady, request_id)

    @Slot(int, list, str)
    def upload_files_async(self, parent_id: int, local_paths: list, request_id: str):
        async def _op():
            return self._service.upload_files(parent_id, local_paths, self.transfer_progress_updated.emit)

        self._run_background_task(_op(), self.queryResultReady, request_id)

    @Slot(int, str, str, str)
    def upload_folder_async(self, parent_id: int, folder_path: str, task_id: str, request_id: str):
        async def _op():
            return self._service.upload_folder(parent_id, folder_path, task_id, self.transfer_progress_updated.emit)

        self._run_background_task(_op(), self.queryResultReady, request_id)

    @Slot(list, str, str)
    def download_items_async(self, items: list, destination_dir: str, request_id: str):
        async def _op():
            return self._service.download_items(items, destination_dir, self.transfer_progress_updated.emit)

        self._run_background_task(_op(), self.queryResultReady, request_id)

    @Slot(str, str)
    def cancel_transfer_async(self, task_id: str, request_id: str):
        async def _op():
            self._service.cancel_transfer(task_id)
            return {"success": True}

        self._run_background_task(_op(), self.queryResultReady, request_id)

    @Slot(str, str)
    def pause_transfer_async(self, task_id: str, request_id: str):
        async def _op():
            self._service.pause_transfer(task_id, self.transfer_progress_updated.emit)
            return {"success": True}

        self._run_background_task(_op(), self.queryResultReady, request_id)

    @Slot(str, str)
    def resume_transfer_async(self, task_id: str, request_id: str):
        async def _op():
            self._service.resume_transfer(task_id, self.transfer_progress_updated.emit)
            return {"success": True}

        self._run_background_task(_op(), self.queryResultReady, request_id)

    @Slot(str, str)
    def remove_transfer_history_async(self, task_id: str, request_id: str):
        coro = self._service.remove_transfer_history_async(task_id)
        self._run_background_task(coro, self.queryResultReady, request_id)

    @Slot(str, str)
    def reorder_transfers_async(self, ordered_task_ids_json: str, request_id: str):
        async def _op():
            try:
                ordered_ids = json.loads(ordered_task_ids_json) if ordered_task_ids_json else []
            except (TypeError, ValueError) as exc:
                logger.warning("Invalid ordered task IDs JSON in reorder_transfers_async: %s", exc)
                return {"success": False, "reordered": 0}
            return await asyncio.to_thread(self._service.reorder_queued_tasks, ordered_ids)

        self._run_background_task(_op(), self.queryResultReady, request_id)

    @Slot(str, int, str)
    def control_audio_async(self, action: str, value: int, request_id: str):
        coro = asyncio.to_thread(self._service.control_audio, action, value)
        self._run_background_task(coro, self.queryResultReady, request_id)

    @Slot(str)
    def get_all_audio_files_async(self, request_id: str):
        coro = asyncio.to_thread(self._service.get_all_audio_files)
        self._run_background_task(coro, self.queryResultReady, request_id)

    @Slot(str)
    def get_playlists_async(self, request_id: str):
        coro = asyncio.to_thread(self._service.get_playlists)
        self._run_background_task(coro, self.queryResultReady, request_id)

    @Slot(str, str)
    def get_playlist_items_async(self, playlist_id: str, request_id: str):
        coro = asyncio.to_thread(self._service.get_playlist_items, playlist_id)
        self._run_background_task(coro, self.queryResultReady, request_id)

    @Slot(str, str)
    def create_playlist_async(self, name: str, request_id: str):
        coro = asyncio.to_thread(self._service.create_playlist, name)
        self._run_background_task(coro, self.queryResultReady, request_id)

    @Slot(str, str, str)
    def rename_playlist_async(self, playlist_id: str, new_name: str, request_id: str):
        coro = asyncio.to_thread(self._service.rename_playlist, playlist_id, new_name)
        self._run_background_task(coro, self.queryResultReady, request_id)

    @Slot(str, str)
    def delete_playlist_async(self, playlist_id: str, request_id: str):
        coro = asyncio.to_thread(self._service.delete_playlist, playlist_id)
        self._run_background_task(coro, self.queryResultReady, request_id)

    @Slot(str, str, str)
    def add_to_playlist_async(self, playlist_id: str, map_ids_json: str, request_id: str):
        coro = asyncio.to_thread(self._service.add_to_playlist, playlist_id, self._parse_json_list(map_ids_json))
        self._run_background_task(coro, self.queryResultReady, request_id)

    @Slot(str, int, str)
    def remove_from_playlist_async(self, playlist_id: str, map_id: int, request_id: str):
        coro = asyncio.to_thread(self._service.remove_from_playlist, playlist_id, map_id)
        self._run_background_task(coro, self.queryResultReady, request_id)

    @Slot(str, str, str)
    def reorder_playlist_items_async(self, playlist_id: str, ordered_map_ids_json: str, request_id: str):
        coro = asyncio.to_thread(
            self._service.reorder_playlist_items, playlist_id, self._parse_json_list(ordered_map_ids_json)
        )
        self._run_background_task(coro, self.queryResultReady, request_id)

    # --- Runtime Components & Auto-Update Slots ---
    @Slot(str)
    def get_components_status_async(self, request_id: str):
        """Query installed/resumable runtime component states asynchronously."""
        coro = asyncio.to_thread(self._service.get_components_status)
        self._run_background_task(coro, self.queryResultReady, request_id)

    @Slot(str, bool, str)
    def download_component_async(self, component_name: str, reinstall: bool, request_id: str):
        """Download, SHA-256 verify, and extract a vendor component with streaming progress."""
        def _on_progress(progress_data: dict):
            self.component_progress_updated.emit({"request_id": request_id, **progress_data})

        coro = self._service.download_component(
            component_name,
            reinstall=bool(reinstall),
            progress_callback=_on_progress,
        )
        self._run_background_task(coro, self.component_operation_finished, request_id)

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

    @Slot(str, result=bool)
    def open_external_url(self, url: str) -> bool:
        """Open a validated HTTPS URL in the user's default system browser."""
        clean = str(url or "").strip()
        parsed = QUrl(clean)
        if not parsed.isValid() or parsed.scheme().lower() != "https":
            logger.warning("Rejected non-HTTPS external URL: %s", clean)
            return False
        return bool(QDesktopServices.openUrl(parsed))
