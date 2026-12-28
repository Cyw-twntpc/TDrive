import time
import logging
import threading
from datetime import datetime
from typing import Dict, Any, Optional, Tuple
from collections import defaultdict
import asyncio

from core_app.infrastructure.database.transfer_db.transfer_database import TransferDatabaseConnection
from core_app.infrastructure.database.transfer_db.queue_repository import QueueRepository

logger = logging.getLogger(__name__)

class TransferController:
    def __init__(self):
        self.transfer_db = TransferDatabaseConnection()
        self.queue_repo = QueueRepository(self.transfer_db)
        self._today_traffic = 0
        self._unsaved_traffic = 0
        self._traffic_save_threshold = 5 * 1024 * 1024 # 5 MB
        self._last_traffic_flush = time.monotonic()
        self._last_date_str = self._get_today_str()
        self._traffic_state_lock = threading.Lock()
        self._progress_buffer_lock = threading.Lock()
        self._pending_progress_entries: list[tuple[str, str, int, float, Optional[int], Optional[str]]] = []
        self._progress_flush_threshold = 10
        self._progress_flush_interval = 0.5
        self._last_progress_flush = time.monotonic()
        self._load_initial_traffic()
        self._traffic_lock = asyncio.Lock()
        self._main_update_counters = defaultdict(int)

    def _get_today_str(self) -> str:
        return datetime.now().strftime('%Y-%m-%d')

    def _load_initial_traffic(self):
        self._today_traffic = self.queue_repo.get_traffic_by_date(self._last_date_str)

    def _rollover_traffic_date_locked(self, current_date: str) -> Tuple[str, int]:
        """Reset daily counters on date change under _traffic_state_lock and return any unflushed prior traffic."""
        if current_date != self._last_date_str:
            prev_date = self._last_date_str
            prev_unsaved = self._unsaved_traffic
            self._last_date_str = current_date
            self._today_traffic = 0
            self._unsaved_traffic = 0
            return prev_date, prev_unsaved
        return "", 0

    def get_today_traffic(self) -> int:
        current_date = self._get_today_str()
        with self._traffic_state_lock:
            prev_date, prev_unsaved = self._rollover_traffic_date_locked(current_date)
            today_val = self._today_traffic
        if prev_unsaved > 0:
            self._persist_traffic_chunk(prev_date, prev_unsaved)
        return today_val

    async def update_transferred_bytes(self, delta: int):
        if delta <= 0:
            return

        async with self._traffic_lock:
            current_date = self._get_today_str()
            now_mono = time.monotonic()
            with self._traffic_state_lock:
                prev_date, prev_unsaved = self._rollover_traffic_date_locked(current_date)
                self._today_traffic += delta
                self._unsaved_traffic += delta
                should_flush = (
                    self._unsaved_traffic >= self._traffic_save_threshold
                    or (self._unsaved_traffic > 0 and (now_mono - self._last_traffic_flush) >= 3.0)
                )
                to_save = 0
                date_str = self._last_date_str
                if should_flush:
                    to_save = self._unsaved_traffic
                    self._unsaved_traffic = 0
                    self._last_traffic_flush = now_mono

            loop = asyncio.get_running_loop()
            if prev_unsaved > 0:
                try:
                    await loop.run_in_executor(None, self._persist_traffic_chunk, prev_date, prev_unsaved)
                except RuntimeError as e:
                    logger.warning("Failed to persist prior-day traffic chunk: %s", e)

            if to_save > 0:
                try:
                    await loop.run_in_executor(None, self._persist_traffic_chunk, date_str, to_save)
                except RuntimeError as e:
                    logger.warning("Failed to persist traffic chunk: %s", e)

    def _persist_traffic_chunk(self, date_str: str, to_save: int):
        if to_save > 0:
            self.queue_repo.update_traffic(date_str, to_save)

    def save_pending_traffic_stats(self):
        self.flush_pending_progress()
        with self._traffic_state_lock:
            to_save = self._unsaved_traffic
            date_str = self._last_date_str
            self._unsaved_traffic = 0
        if to_save > 0:
            self.queue_repo.update_traffic(date_str, to_save)
        logger.debug("Pending traffic statistics have been persisted.")

    # --- Task Registration ---

    def add_upload_task(self, task_id: str, file_path: str, parent_id: int, 
                        total_size: int, is_folder: bool = False, 
                        file_hash: Optional[str] = None, file_details: Optional[Dict] = None):
        now = time.time()
        
        main_task_data = {
            "task_id": task_id,
            "type": "upload",
            "is_folder": is_folder,
            "status": "queued",
            "total_size": total_size,
            "created_at": now,
            "updated_at": now,
            "local_path": file_path,
            "remote_id": parent_id
        }
        self.queue_repo.create_main_task(main_task_data)

        if not is_folder:
            sub_tasks = [{
                "sub_task_id": task_id,
                "main_task_id": task_id,
                "status": "queued",
                "local_path": file_path,
                "remote_id": parent_id,
                "total_size": total_size,
                "file_hash": file_hash,
                "file_details": file_details
            }]
            self.queue_repo.create_sub_tasks_bulk(sub_tasks)

    def add_download_task(self, task_id: str, db_id: int, save_path: str, 
                          total_size: int, is_folder: bool = False,
                          file_details: Optional[Dict] = None):
        now = time.time()
        
        main_task_data = {
            "task_id": task_id,
            "type": "download",
            "is_folder": is_folder,
            "status": "queued",
            "total_size": total_size,
            "created_at": now,
            "updated_at": now,
            "local_path": save_path,
            "remote_id": db_id
        }
        self.queue_repo.create_main_task(main_task_data)

        if not is_folder:
            sub_tasks = [{
                "sub_task_id": task_id,
                "main_task_id": task_id,
                "status": "queued",
                "local_path": save_path,
                "remote_id": db_id,
                "total_size": total_size,
                "file_details": file_details
            }]
            self.queue_repo.create_sub_tasks_bulk(sub_tasks)

    def add_child_tasks_bulk(self, main_task_id: str, child_tasks_map: Dict[str, Dict]):
        sub_tasks_to_create = []
        for sub_id, data in child_tasks_map.items():
            st_data = {
                "sub_task_id": sub_id,
                "main_task_id": main_task_id,
                "status": data.get("status", "queued"),
                "local_path": data.get("file_path") or data.get("save_path"),
                "remote_id": data.get("parent_id") or data.get("db_id"),
                "total_size": data.get("total_size", 0),
                "file_hash": data.get("file_hash"),
                "file_details": data.get("file_details")
            }
            sub_tasks_to_create.append(st_data)
        
        self.queue_repo.create_sub_tasks_bulk(sub_tasks_to_create)

    # --- Progress Updates ---

    def flush_pending_progress(self) -> int:
        """Persist buffered chunk progress entries in a single batch transaction."""
        with self._progress_buffer_lock:
            if not self._pending_progress_entries:
                return 0
            batch = self._pending_progress_entries
            self._pending_progress_entries = []
            self._last_progress_flush = time.monotonic()
        try:
            self.queue_repo.record_progress_parts_batch(batch)
            return len(batch)
        except Exception as exc:
            # Re-queue failed entries so checkpoint progress is not silently dropped
            with self._progress_buffer_lock:
                self._pending_progress_entries = batch + self._pending_progress_entries
            logger.error("Failed to flush %d pending progress entries: %s", len(batch), exc)
            raise

    async def flush_pending_progress_async(self) -> int:
        """Offload flushing of buffered chunk progress entries to a worker thread."""
        return await asyncio.to_thread(self.flush_pending_progress)

    def update_progress(self, main_task_id: str, sub_task_id: str, part_num: int, extra_info: Any = None):
        msg_id = extra_info[0] if extra_info and len(extra_info) >= 1 else None
        p_hash = extra_info[1] if extra_info and len(extra_info) >= 2 else None

        if isinstance(self.queue_repo, QueueRepository):
            now_wall = time.time()
            now_mono = time.monotonic()
            should_flush = False
            with self._progress_buffer_lock:
                self._pending_progress_entries.append((main_task_id, sub_task_id, part_num, now_wall, msg_id, p_hash))
                if (
                    len(self._pending_progress_entries) >= self._progress_flush_threshold
                    or (now_mono - self._last_progress_flush) >= self._progress_flush_interval
                ):
                    should_flush = True
            if should_flush:
                self.flush_pending_progress()
            return

        self.queue_repo.add_progress_part(sub_task_id, part_num, msg_id, p_hash)

        current_status = self.queue_repo.get_main_task_status(main_task_id)
        if current_status in ("completed", "failed", "cancelled", "paused"):
            return
        if current_status == "queued":
            self.queue_repo.update_main_task_status(main_task_id, "transferring", time.time())
        else:
            self.queue_repo.update_main_task_status(main_task_id, current_status or "transferring", time.time())

        self.queue_repo.update_sub_task_status(sub_task_id, "transferring")

    def mark_sub_task_completed(self, main_task_id: str, sub_task_id: str):
        self.flush_pending_progress()
        if isinstance(self.queue_repo, QueueRepository):
            self.queue_repo.complete_sub_task(main_task_id, sub_task_id, time.time())
            return

        self.queue_repo.update_sub_task_status(sub_task_id, "completed")
        
        if main_task_id == sub_task_id:
            self.queue_repo.update_main_task_status(main_task_id, "completed", time.time())
        else:
            current_status = self.queue_repo.get_main_task_status(main_task_id)
            self.queue_repo.update_main_task_status(main_task_id, current_status or "transferring", time.time())

    def mark_sub_task_failed(self, main_task_id: str, sub_task_id: str, error_code: str):
        self.flush_pending_progress()
        self.queue_repo.update_sub_task_status(sub_task_id, "failed")
        self.queue_repo.update_main_task_status(main_task_id, "failed", time.time(), error_code=error_code)

    # --- State Management ---

    def mark_paused(self, task_id: str, error_code: str = ""):
        self.flush_pending_progress()
        self.queue_repo.update_main_task_status(task_id, "paused", time.time(), error_code=error_code)

    def mark_failed(self, task_id: str, error_code: str = ""):
        self.flush_pending_progress()
        self.queue_repo.update_main_task_status(task_id, "failed", time.time(), error_code=error_code)

    def mark_resumed(self, task_id: str):
        self.queue_repo.update_main_task_status(task_id, "queued", time.time(), error_code="")

    def update_task_total_size(self, task_id: str, new_size: int):
        self.queue_repo.update_main_task_total_size(task_id, new_size)

    def remove_task(self, task_id: str):
        self.flush_pending_progress()
        self.queue_repo.delete_task(task_id)

    def get_task(self, task_id: str) -> Optional[Dict[str, Any]]:
        self.flush_pending_progress()
        return self.queue_repo.get_task(task_id)

    def get_incomplete_transfers(self) -> Dict[str, Dict]:
        self.flush_pending_progress()
        return self.queue_repo.get_all_tasks()

    def set_file_hash(self, sub_task_id: str, file_hash: str):
        self.queue_repo.update_sub_task_hash(sub_task_id, file_hash)

    def set_preview_msg_id(self, sub_task_id: str, msg_id: int):
        self.queue_repo.set_preview_msg_id(sub_task_id, msg_id)

    def clear_progress_parts(self, sub_task_id: str) -> None:
        """Clear persisted chunk progress rows for sub_task_id."""
        self.flush_pending_progress()
        self.queue_repo.clear_progress_parts(sub_task_id)

    def reset_zombie_tasks(self):
        self.queue_repo.reset_zombie_tasks()
        logger.debug("Reset zombie tasks in SQL database to 'paused' state.")

    async def pause_all_sub_tasks(self, main_task_id: str):
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, self.queue_repo.pause_active_sub_tasks, main_task_id)

    # --- Artifact Tracking ---

    def record_created_artifact(self, task_id: str, artifact_type: str, db_id: int):
        self.queue_repo.add_created_artifact(task_id, artifact_type, db_id)

    def get_created_artifacts(self, task_id: str) -> list:
        return self.queue_repo.get_created_artifacts(task_id)

    # --- Async Wrappers (for calling from async context without blocking event loop) ---

    async def add_upload_task_async(self, *args, **kwargs):
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, lambda: self.add_upload_task(*args, **kwargs))

    async def add_download_task_async(self, *args, **kwargs):
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, lambda: self.add_download_task(*args, **kwargs))

    async def add_child_tasks_bulk_async(self, *args, **kwargs):
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, lambda: self.add_child_tasks_bulk(*args, **kwargs))

    async def mark_sub_task_completed_async(self, *args, **kwargs):
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, lambda: self.mark_sub_task_completed(*args, **kwargs))

    async def mark_sub_task_failed_async(self, *args, **kwargs):
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, lambda: self.mark_sub_task_failed(*args, **kwargs))

    async def mark_paused_async(self, *args, **kwargs):
        # Reserved for future async callers; currently unused.
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, lambda: self.mark_paused(*args, **kwargs))

    async def mark_failed_async(self, *args, **kwargs):
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, lambda: self.mark_failed(*args, **kwargs))

    async def mark_resumed_async(self, *args, **kwargs):
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, lambda: self.mark_resumed(*args, **kwargs))

    async def update_task_total_size_async(self, *args, **kwargs):
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, lambda: self.update_task_total_size(*args, **kwargs))

    async def remove_task_async(self, *args, **kwargs):
        # Reserved for future async callers; currently unused.
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, lambda: self.remove_task(*args, **kwargs))

    async def get_task_async(self, *args, **kwargs):
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, lambda: self.get_task(*args, **kwargs))

    async def get_main_task_status_async(self, task_id: str) -> Optional[str]:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self.queue_repo.get_main_task_status, task_id)

    async def get_sub_task_status_async(self, sub_task_id: str) -> Optional[str]:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self.queue_repo.get_sub_task_status, sub_task_id)

    async def get_sub_task_file_details_async(self, sub_task_id: str) -> Optional[dict]:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self.queue_repo.get_sub_task_file_details, sub_task_id)

    async def record_created_artifact_async(self, *args, **kwargs):
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, lambda: self.record_created_artifact(*args, **kwargs))

    async def set_file_hash_async(self, *args, **kwargs):
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, lambda: self.set_file_hash(*args, **kwargs))

    async def set_preview_msg_id_async(self, *args, **kwargs):
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, lambda: self.set_preview_msg_id(*args, **kwargs))

    async def clear_progress_parts_async(self, sub_task_id: str) -> None:
        """Asynchronously clear persisted chunk progress rows for sub_task_id."""
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, self.clear_progress_parts, sub_task_id)
