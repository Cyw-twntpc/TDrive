import asyncio
import os
import logging
from typing import Any, Callable, Dict, List, Optional, Protocol

logger = logging.getLogger(__name__)


class FolderExistenceChecker(Protocol):
    """Minimal repository contract required by FileStatusWatcher for remote folder checks."""

    def check_folder_exists(self, folder_id: int) -> bool: ...


class FileStatusWatcher:
    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        db_handler: FolderExistenceChecker,
        status_change_callback: Callable[[List[Dict]], None],
        check_interval: float = 3.0,
    ):
        self._loop = loop
        self._db = db_handler
        self._callback = status_change_callback
        self._interval = check_interval
        
        # task_id -> { 'type': 'local'|'remote', 'target': path|id }
        self._watch_list: Dict[str, Dict[str, Any]] = {}
        
        # task_id -> last_known_existence_state (True/False)
        self._status_cache: Dict[str, bool] = {}
        
        self._running = False
        self._loop_task: Optional[asyncio.Task] = None

    def start(self):
        if not self._running:
            self._running = True
            if self._loop_task is None or self._loop_task.done():
                self._loop_task = self._loop.create_task(self._check_loop())
            logger.info("FileStatusWatcher started.")

    def stop(self):
        self._running = False
        if self._loop_task and not self._loop_task.done():
            self._loop_task.cancel()
        self._loop_task = None

    def add_watch(self, task_id: str, target: Any, check_type: str = 'local'):
        if not target: return
        self._watch_list[task_id] = {'type': check_type, 'target': target}

    def remove_watch(self, task_id: str):
        self._watch_list.pop(task_id, None)
        self._status_cache.pop(task_id, None)

    def load_initial_watches(self, uploads: Dict[str, Dict], downloads: Dict[str, Dict]):
        for task_id, task in downloads.items():
            if task.get('status') == 'completed':
                path = task.get('save_path') or task.get('local_path')
                if path:
                    self.add_watch(task_id, path, 'local')

        for task_id, task in uploads.items():
            if task.get('status') == 'completed':
                remote_id = task.get('parent_id') or task.get('remote_id')
                if remote_id is not None:
                    self.add_watch(task_id, remote_id, 'remote')

    async def _check_loop(self):
        try:
            while self._running:
                try:
                    items = list(self._watch_list.items())
                    if items:
                        changes = await self._loop.run_in_executor(None, self._run_checks, items)

                        if changes and self._running:
                            try:
                                self._callback(changes)
                            except Exception as e:
                                logger.error(f"Error in FileStatusWatcher callback: {e}")

                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    logger.error(f"Error in FileStatusWatcher loop: {e}")

                if not self._running:
                    break
                await asyncio.sleep(self._interval)
        except asyncio.CancelledError:
            pass
        finally:
            self._running = False
            self._loop_task = None

    def _run_checks(self, items: list) -> list:
        changes = []
        remote_cache: Dict[Any, bool] = {}

        # Deduplicate and batch-query remote folder IDs when real repository batch API is available
        batch_fn = getattr(type(self._db), 'check_folders_exist_batch', None)
        if callable(batch_fn):
            unique_remote_ids = []
            seen_ids = set()
            for _, info in items:
                if info['type'] == 'remote':
                    target = info['target']
                    if str(target) in ('root', '0', 'None', ''):
                        remote_cache[target] = True
                    else:
                        try:
                            fid = int(target)
                        except (TypeError, ValueError):
                            remote_cache[target] = False
                            continue
                        if fid not in seen_ids:
                            seen_ids.add(fid)
                            unique_remote_ids.append(fid)
            if unique_remote_ids:
                try:
                    existing_ids = batch_fn(self._db, unique_remote_ids)
                    for _, info in items:
                        if info['type'] == 'remote':
                            target = info['target']
                            if target not in remote_cache:
                                remote_cache[target] = int(target) in existing_ids
                except Exception as e:
                    logger.warning(f"Failed to batch check remote folders: {e}")

        for task_id, info in items:
            exists = False
            
            if info['type'] == 'local':
                exists = os.path.exists(info['target'])
            elif info['type'] == 'remote':
                target = info['target']
                if target in remote_cache:
                    exists = remote_cache[target]
                else:
                    exists = self._check_remote_exists(target)
                    remote_cache[target] = exists

            previous_state = self._status_cache.get(task_id)
            
            if previous_state != exists:
                self._status_cache[task_id] = exists
                changes.append({
                    "id": task_id,
                    "exists": exists
                })
        return changes

    def _check_remote_exists(self, folder_id: int) -> bool:
        if str(folder_id) in ('root', '0', 'None', ''):
            return True
        try:
            return self._db.check_folder_exists(folder_id)
        except Exception as e:
            logger.warning(f"Failed to check remote folder {folder_id}: {e}")
            return False

    def get_all_statuses(self) -> Dict[str, bool]:
        return self._status_cache.copy()
