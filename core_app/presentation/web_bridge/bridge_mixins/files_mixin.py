"""File system, trash, preview, search, audio playback, and playlist slots for Bridge."""

import asyncio
import json
import logging

from PySide6.QtCore import Slot

from core_app.core.errors import ErrorCode

logger = logging.getLogger(__name__)


class FilesBridgeMixin:
    """Provides folder tree, CRUD, trash, media preview, video/audio playback, and playlist slots."""

    @Slot(result=dict)
    def get_media_server_info(self):
        return self._service.get_media_server_info()

    @Slot(int, str)
    def get_thumbnail_urls(self, folder_id, request_id):
        coro = self._service.get_thumbnail_urls(folder_id)
        self._run_background_task(coro, self.queryResultReady, request_id)

    @Slot(int, str)
    def refresh_video_thumbnail(self, map_id, request_id):
        """Non-blocking manual static video thumbnail refresh for a single map ID."""
        coro = self._service.refresh_video_thumbnail(int(map_id))
        self._run_background_task(coro, self.queryResultReady, request_id)

    @Slot(int)
    def preload_image(self, map_id):
        self._fire_and_forget(self._service.preload_image(map_id))

    @Slot(int, str)
    def get_thumbnails(self, folder_id, request_id):
        coro = self._service.get_thumbnails(folder_id)
        self._run_background_task(coro, self.queryResultReady, request_id)

    @Slot(int, str)
    def get_preview(self, map_id, request_id):
        coro = self._service.get_preview(map_id)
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
                self.queryResultReady.emit({"data": payload, "request_id": request_id})
            except Exception as exc:
                logger.error("Play video failed (request_id: %s): %s", request_id, exc, exc_info=True)
                self.queryResultReady.emit(
                    {"data": {"success": False, "error_code": ErrorCode.TASK_FAILED}, "request_id": request_id}
                )

        self._fire_and_forget(task_wrapper())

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

    @Slot(int)
    def prewarm_video(self, file_id: int):
        """Trigger non-blocking hover-intent prewarm of the video head chunk."""
        self._fire_and_forget(self._service.prewarm_video(int(file_id)))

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

    @Slot(result=list)
    def get_folder_tree_data(self):
        return self._service.get_folder_tree_data()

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

    @Slot(str, result=dict)
    def batch_rename_files(self, items_json: str):
        items = self._parse_json_list(items_json)
        if not items:
            return {"success": False, "error_code": ErrorCode.INVALID_OPERATION}
        return self._async_call(self._service.batch_rename_files(items))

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

    @Slot(int, str, str)
    def create_folder_async(self, parent_id: int, folder_name: str, request_id: str):
        self._run_background_task(self._service.create_folder(parent_id, folder_name), self.queryResultReady, request_id)

    @Slot(int, str, str, str)
    def rename_item_async(self, item_id: int, new_name: str, item_type: str, request_id: str):
        self._run_background_task(
            self._service.rename_item(item_id, new_name, item_type), self.queryResultReady, request_id
        )

    @Slot(str, str)
    def batch_rename_files_async(self, items_json: str, request_id: str):
        items = self._parse_json_list(items_json)
        if not items:
            self.queryResultReady.emit(
                request_id, json.dumps({"success": False, "error_code": ErrorCode.INVALID_OPERATION})
            )
            return
        self._run_background_task(
            self._service.batch_rename_files(items), self.queryResultReady, request_id
        )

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

    @Slot(int, str, str)
    def check_name_conflicts_async(self, target_folder_id: int, candidates_json: str, request_id: str):
        async def _op():
            try:
                candidates = json.loads(candidates_json) if candidates_json else []
                if not isinstance(candidates, list):
                    raise ValueError("candidates_json must be a JSON array")
            except (TypeError, ValueError) as exc:
                logger.warning("Invalid candidates_json in check_name_conflicts_async: %s", exc)
                return {"success": False, "conflicts": [], "error_code": ErrorCode.INVALID_OPERATION}
            return await self._service.check_name_conflicts(target_folder_id, candidates)

        self._run_background_task(_op(), self.queryResultReady, request_id)

    @Slot(list, int, str, str)
    def move_items_with_policy_async(
        self, items: list, target_folder_id: int, conflict_policy: str, request_id: str
    ):
        self._run_background_task(
            self._service.move_items(items, target_folder_id, conflict_policy=str(conflict_policy or "fail")),
            self.queryResultReady,
            request_id,
        )
