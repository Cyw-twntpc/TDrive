import asyncio
import base64
import logging

from core_app.infrastructure.database.main_db.database import DatabaseConnection
from core_app.infrastructure.database.main_db.repositories.folder_repository import FolderRepository

logger = logging.getLogger(__name__)

class DefragWorker:
    def __init__(self, shared_state, file_service):
        self.shared_state = shared_state
        self.file_service = file_service
        self.db = DatabaseConnection()
        self.folder_repo = FolderRepository(self.db)
        self.queue = None
        self.worker_task = None
        self.timer_task = None
        self.timer_interval = 10800
        self.queued_folders = set()
        self.is_running = False

    def start(self):
        if not self.is_running:
            self.is_running = True
            loop = self.shared_state.loop
            self.queue = asyncio.Queue()
            self.worker_task = loop.create_task(self._process_queue())
            self.timer_task = loop.create_task(self._timer_loop())
            logger.info("DefragWorker started.")

    def stop(self):
        self.is_running = False
        if self.worker_task:
            if not self.worker_task.done():
                self.worker_task.cancel()
            self.worker_task = None

        if self.timer_task:
            if not self.timer_task.done():
                self.timer_task.cancel()
            self.timer_task = None

        self.queued_folders.clear()
        logger.info("DefragWorker stopped.")

    def evaluate_folders(self, folder_ids: list[int]):
        """Evaluates legacy folder packages for fragmentation (no-op when health service handles packs)."""
        if not self.is_running:
            return
        if getattr(self.shared_state, "health_service", None) is not None:
            # Immutable thumb packs are compacted by HealthMaintenanceService, not folder thumbs.db rewrites.
            return
            
        # Filter out None and remove duplicates
        valid_ids = list(set(fid for fid in folder_ids if fid is not None))
        if not valid_ids:
            return

        # Query db in background thread
        async def _eval():
            try:
                fragmented = await asyncio.to_thread(self.folder_repo.get_fragmented_folders, valid_ids)
                if not self.is_running:
                    return
                for f_id in fragmented:
                    if f_id not in self.queued_folders:
                        self.queued_folders.add(f_id)
                        assert self.queue is not None
                        await self.queue.put(f_id)
                        logger.info(f"Folder {f_id} queued for defragmentation.")
            except asyncio.CancelledError:
                logger.debug("DefragWorker folder evaluation cancelled.")
            except Exception as e:
                logger.error(f"Error evaluating fragmentation for folders {valid_ids}: {e}")

        self.shared_state.create_background_task(_eval())

    async def _timer_loop(self):
        """Periodically re-evaluates all folders every self.timer_interval seconds."""
        while self.is_running:
            try:
                await asyncio.sleep(self.timer_interval)
                if not self.is_running:
                    break
                logger.info("DefragWorker periodic timer fired. Re-evaluating folders.")
                folders = await asyncio.to_thread(self.folder_repo.get_folder_tree)
                self.evaluate_folders([f['id'] for f in folders if isinstance(f, dict) and 'id' in f])
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"DefragWorker timer error: {e}")

    async def _process_queue(self):
        while self.is_running:
            folder_id = None
            discard_on_exit = True
            try:
                # Wait for a folder to process
                assert self.queue is not None
                folder_id = await self.queue.get()
                
                # Check if system is idle
                # We wait until transfer manager has no active tasks
                while await self._check_system_busy_async():
                    if not self.is_running:
                        return
                    await asyncio.sleep(10) # Check every 10 seconds if busy
                
                logger.info(f"DefragWorker starting defragmentation for folder {folder_id}...")
                
                # Step 1: Pull all thumbnails using ThumbnailManager (via file_service)
                # This will automatically reconstruct missing packages by downloading them
                thumbs_result = await self.file_service.get_thumbnails(folder_id, return_file_id_keys=True)
                
                if thumbs_result and thumbs_result.get("success"):
                    new_thumbs_map = thumbs_result.get("thumbnails", {})
                    
                    # Convert base64 back to bytes
                    binary_thumbs_map = {int(k): base64.b64decode(v) for k, v in new_thumbs_map.items()}
                    
                    client = self.shared_state.client
                    mm = getattr(self.shared_state, "metadata_manager", None)
                    client_connected = bool(client and (not hasattr(client, "is_connected") or client.is_connected()))
                    if binary_thumbs_map and client_connected and mm is not None:
                        # Step 2: Push new package and clear thumb_src_folder_id ONLY for verified packaged file IDs
                        await mm.update_folder_thumbnails(
                            client,
                            self.shared_state.group_id,
                            folder_id,
                            binary_thumbs_map,
                            self.file_service.thumb_manager,
                            updated_file_ids=list(binary_thumbs_map.keys()),
                        )
                        logger.info(f"DefragWorker successfully defragmented folder {folder_id}.")
                
            except (asyncio.CancelledError, RuntimeError):
                discard_on_exit = False
                break
            except Exception as e:
                logger.error(f"DefragWorker error processing folder {folder_id}: {e}", exc_info=True)
            finally:
                if folder_id is not None:
                    if discard_on_exit:
                        self.queued_folders.discard(folder_id)
                    if self.queue is not None:
                        try:
                            self.queue.task_done()
                        except ValueError:
                            pass

    async def _check_system_busy_async(self) -> bool:
        """Non-blocking busy check with O(1) active_tasks fast-path (excluding daemon bg_task_* entries)."""
        if getattr(self._is_system_busy, "__func__", None) is not DefragWorker._is_system_busy:
            return bool(self._is_system_busy())
        active_tasks = getattr(self.shared_state, 'active_tasks', None)
        if isinstance(active_tasks, dict):
            if any(not str(k).startswith("bg_task_") for k in active_tasks.keys()):
                return True
        return await asyncio.to_thread(self._is_system_busy)

    def _is_system_busy(self) -> bool:
        """Checks if the system is currently performing transfers by checking the database."""
        try:
            from core_app.infrastructure.database.transfer_db.transfer_database import TransferDatabaseConnection
            tdb = TransferDatabaseConnection()
            with tdb.locked_connection() as conn:
                cursor = conn.cursor()
                cursor.execute("SELECT 1 FROM main_tasks WHERE status IN ('queued', 'transferring', 'running', 'processing') LIMIT 1")
                return cursor.fetchone() is not None
        except Exception as e:
            logger.error(f"Error checking system busy status: {e}")
            return False
