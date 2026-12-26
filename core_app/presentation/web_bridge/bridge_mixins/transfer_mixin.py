"""Upload, download, pause/resume/cancel, queue reorder, and status slots for Bridge."""

import asyncio
import json
import logging

from PySide6.QtCore import Slot

logger = logging.getLogger(__name__)


class TransferBridgeMixin:
    """Provides sync and async transfer queue management slots."""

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
            except Exception as exc:
                logger.error("Error cancelling task %s: %s", task_id, exc)

        self._fire_and_forget(_do_cancel())
        return {"success": True}

    @Slot(str, result=dict)
    def pause_transfer(self, task_id):
        async def _do_pause():
            try:
                self._service.pause_transfer(task_id, self.transfer_progress_updated.emit)
            except Exception as exc:
                logger.error("Error pausing task %s: %s", task_id, exc)

        self._fire_and_forget(_do_pause())
        return {"success": True}

    @Slot(str, result=dict)
    def resume_transfer(self, task_id):
        async def _do_resume():
            try:
                self._service.resume_transfer(task_id, self.transfer_progress_updated.emit)
            except Exception as exc:
                logger.error("Error resuming task %s: %s", task_id, exc)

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
        return self._service.get_all_file_statuses()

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

    @Slot(str)
    def get_incomplete_transfers_async(self, request_id: str):
        coro = asyncio.to_thread(self._service.get_incomplete_transfers)
        self._run_background_task(coro, self.queryResultReady, request_id)

    @Slot(str)
    def get_all_file_statuses_async(self, request_id: str):
        coro = asyncio.to_thread(self._service.get_all_file_statuses)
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

    @Slot(int, str, str, str, str)
    def upload_folder_with_policy_async(
        self, parent_id: int, folder_path: str, task_id: str, conflict_policy: str, request_id: str
    ):
        async def _op():
            return self._service.upload_folder(
                parent_id,
                folder_path,
                task_id,
                self.transfer_progress_updated.emit,
                conflict_policy=str(conflict_policy or "fail"),
            )

        self._run_background_task(_op(), self.queryResultReady, request_id)

    @Slot(int, str, str, str, str, str)
    def upload_folder_with_policies_async(
        self,
        parent_id: int,
        folder_path: str,
        task_id: str,
        conflict_policy: str,
        file_policies_json: str,
        request_id: str,
    ):
        async def _op():
            file_policies = None
            if file_policies_json:
                try:
                    parsed = json.loads(file_policies_json)
                    if isinstance(parsed, dict):
                        file_policies = {str(k): str(v) for k, v in parsed.items()}
                except (TypeError, ValueError) as exc:
                    logger.warning("Invalid file_policies_json in upload_folder_with_policies_async: %s", exc)
                    file_policies = {}
            return self._service.upload_folder(
                parent_id,
                folder_path,
                task_id,
                self.transfer_progress_updated.emit,
                conflict_policy=str(conflict_policy or "fail"),
                file_conflict_policies=file_policies,
            )

        self._run_background_task(_op(), self.queryResultReady, request_id)

    @Slot(str, str, str)
    def check_local_download_conflicts_async(self, items_json: str, destination_dir: str, request_id: str):
        async def _op():
            try:
                items = json.loads(items_json) if items_json else []
                if not isinstance(items, list):
                    raise ValueError("items_json must be a JSON array")
            except (TypeError, ValueError) as exc:
                logger.warning("Invalid items_json in check_local_download_conflicts_async: %s", exc)
                return {"success": False, "conflicts": [], "skipped_same_hash": []}
            return await asyncio.to_thread(self._service.check_local_download_conflicts, items, destination_dir)

        self._run_background_task(_op(), self.queryResultReady, request_id)

    @Slot(int, str, str)
    def check_upload_conflicts_async(self, parent_id: int, local_paths_json: str, request_id: str):
        async def _op():
            try:
                paths = json.loads(local_paths_json) if local_paths_json else []
                if not isinstance(paths, list):
                    raise ValueError("local_paths_json must be a JSON array")
            except (TypeError, ValueError) as exc:
                logger.warning("Invalid local_paths_json in check_upload_conflicts_async: %s", exc)
                return {"success": False, "conflicts": [], "skipped_same_hash": []}
            return await asyncio.to_thread(self._service.check_upload_conflicts, int(parent_id), paths)

        self._run_background_task(_op(), self.queryResultReady, request_id)
