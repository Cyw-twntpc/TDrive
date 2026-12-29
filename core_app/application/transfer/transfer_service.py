import logging
import asyncio
import sqlite3
from core_app.core.settings_manager import SettingsManager
import time
import os
from typing import TYPE_CHECKING, List, Dict, Any, Callable, Optional, cast
from collections import defaultdict

if TYPE_CHECKING:
    from core_app.core.shared_state import SharedState
    from core_app.application.file_system.thumbnail.manager import ThumbnailManager
    from core_app.application.file_system.thumbnail.pack_publisher import ThumbnailPackPublisher
    from core_app.infrastructure.telegram.metadata_manager import MetadataManager

from core_app.application.transfer.priority_semaphore import PrioritySemaphore
from core_app.application.transfer.transfer_controller import TransferController
from core_app.application.transfer.rate_limiter import (
    AsyncRateLimiter,
    DEFAULT_REALTIME_IDLE_SECONDS,
    DEFAULT_REALTIME_THROTTLE_MBPS,
    clamp_speed_limit_mbps,
)
from core_app.application.transfer.realtime_demand import RealtimeDemandController
from core_app.application.system.power_manager import SleepInhibitor
from core_app.application.sync.file_status_watcher import FileStatusWatcher
from core_app.core import utils
from core_app.core.errors import ErrorCode
from core_app.infrastructure.database.main_db.database import DatabaseConnection
from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository
from core_app.infrastructure.database.main_db.repositories.folder_repository import FolderRepository
from core_app.infrastructure.database.main_db.repositories.trash_repository import TrashRepository

from core_app.infrastructure.local_fs import file_processor as fp

# Import Strategies
from core_app.application.transfer.strategies.upload_strategy import UploadStrategy
from core_app.application.transfer.strategies.download_strategy import DownloadStrategy

logger = logging.getLogger(__name__)

DEFAULT_CONCURRENCY = 3
MIN_CONCURRENCY = 1
MAX_CONCURRENCY = 10


def _clamp_concurrency_limit(value: Any, default: int = DEFAULT_CONCURRENCY) -> int:
    """Normalize concurrency setting to a safe integer range [1, 10]."""
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(MIN_CONCURRENCY, min(MAX_CONCURRENCY, parsed))


class TransferService:
    def __init__(
        self,
        shared_state: 'SharedState',
        thumb_manager: 'ThumbnailManager',
        metadata_manager: 'MetadataManager',
        *,
        db: Optional[DatabaseConnection] = None,
        file_repo: Optional[FileRepository] = None,
        folder_repo: Optional[FolderRepository] = None,
        trash_repo: Optional[TrashRepository] = None,
        controller: Optional[TransferController] = None,
        watcher: Optional[FileStatusWatcher] = None,
        settings_manager: Optional[SettingsManager] = None,
        sleep_inhibitor: Optional[SleepInhibitor] = None,
        pack_publisher: Optional['ThumbnailPackPublisher'] = None,
        health_service: Optional[Any] = None,
    ):
        self.shared_state = shared_state
        self.db = db if db is not None else DatabaseConnection()
        self.file_repo = file_repo if file_repo is not None else FileRepository(self.db)
        self.folder_repo = folder_repo if folder_repo is not None else FolderRepository(self.db)
        self.trash_repo = trash_repo if trash_repo is not None else TrashRepository(self.db)
        self.pack_publisher: Optional['ThumbnailPackPublisher'] = pack_publisher
        self.health_service: Optional[Any] = health_service

        self.metadata_manager = metadata_manager
        self.controller = controller if controller is not None else TransferController()
        self.watcher = watcher if watcher is not None else FileStatusWatcher(
            self.shared_state.loop,
            self.folder_repo,
            status_change_callback=lambda x: None,
        )
        self.thumb_manager = thumb_manager

        settings = settings_manager if settings_manager is not None else SettingsManager()
        self.concurrency_limit = _clamp_concurrency_limit(
            settings.get("maxConcurrentTransfers", DEFAULT_CONCURRENCY)
        )
        self._semaphore = PrioritySemaphore(self.concurrency_limit)
        self._speed_limit_enabled = bool(settings.get("transferSpeedLimitEnabled", False))
        self._upload_limit_mbps = clamp_speed_limit_mbps(settings.get("uploadSpeedLimitMbps", 0.0))
        self._download_limit_mbps = clamp_speed_limit_mbps(settings.get("downloadSpeedLimitMbps", 0.0))
        self.upload_rate_limiter = AsyncRateLimiter(
            self._upload_limit_mbps if self._speed_limit_enabled else 0.0
        )
        self.download_rate_limiter = AsyncRateLimiter(
            self._download_limit_mbps if self._speed_limit_enabled else 0.0
        )
        self.shared_state.upload_rate_limiter = self.upload_rate_limiter
        self.shared_state.download_rate_limiter = self.download_rate_limiter
        client_hub = getattr(self.shared_state, "client_hub", None)
        if client_hub is not None and callable(getattr(client_hub, "attach_rate_limiters", None)):
            self.realtime_demand_controller = client_hub.attach_rate_limiters(
                self.upload_rate_limiter,
                self.download_rate_limiter,
                loop=getattr(self.shared_state, "loop", None),
                enabled=bool(settings.get("realtimeDemandThrottleEnabled", True)),
                throttle_mbps=settings.get("realtimeDemandThrottleMbps", DEFAULT_REALTIME_THROTTLE_MBPS),
                idle_seconds=settings.get("realtimeDemandIdleSeconds", DEFAULT_REALTIME_IDLE_SECONDS),
            )
        else:
            self.realtime_demand_controller = RealtimeDemandController(
                self.upload_rate_limiter,
                self.download_rate_limiter,
                loop=getattr(self.shared_state, "loop", None),
                enabled=bool(settings.get("realtimeDemandThrottleEnabled", True)),
                throttle_mbps=settings.get("realtimeDemandThrottleMbps", DEFAULT_REALTIME_THROTTLE_MBPS),
                idle_seconds=settings.get("realtimeDemandIdleSeconds", DEFAULT_REALTIME_IDLE_SECONDS),
            )
        self.shared_state.realtime_demand_controller = self.realtime_demand_controller
        self.sleep_inhibitor = sleep_inhibitor if sleep_inhibitor is not None else SleepInhibitor(
            enabled=bool(settings.get("preventSleepDuringTransfer", True))
        )
        # Tracking active sub-tasks for cancellation
        self._active_sub_tasks: Dict[str, set] = defaultdict(set)
        self._cancelled_task_ids: set[str] = set()
        self._network_paused_task_ids: set[str] = set()
        self._progress_callback: Optional[Callable] = None
        
        self._refresh_callback: Optional[Callable] = None
        self._last_refresh_time: float = 0
        self._pending_refresh_folders: set[int] = set()
        self._refresh_timer_task: Optional[asyncio.TimerHandle] = None

        # Initialize Strategies
        self.uploader = UploadStrategy(self)
        self.downloader = DownloadStrategy(self)

        self.controller.reset_zombie_tasks()
        all_tasks = self.controller.get_incomplete_transfers()
        self.watcher.load_initial_watches(all_tasks['uploads'], all_tasks['downloads'])

    def set_health_service(self, health_service: Optional[Any]) -> None:
        """Attach or replace the HealthMaintenanceService reference."""
        self.health_service = health_service

    def shutdown(self):
        """Stops the watcher and cancels all active tasks during shutdown."""
        logger.info("Shutting down TransferService...")
        demand_ctrl = getattr(self, "realtime_demand_controller", None)
        if demand_ctrl is not None:
            demand_ctrl.shutdown()
        client_hub = getattr(getattr(self, "shared_state", None), "client_hub", None)
        if client_hub is not None and callable(getattr(client_hub, "shutdown", None)):
            client_hub.shutdown()
        sleep_inhibitor = getattr(self, "sleep_inhibitor", None)
        if sleep_inhibitor is not None:
            sleep_inhibitor.release()
        self.watcher.stop()
        
        if self._refresh_timer_task:
            try:
                self._refresh_timer_task.cancel()
            except Exception as e:
                logger.debug(f"Failed to cancel refresh timer task: {e}")
            self._refresh_timer_task = None

        # Pause active transfers rather than cancelling them so resume state and traffic stats are preserved.
        active_ids = list(self._active_sub_tasks.keys())
        for task_id in active_ids:
            self.pause_transfer(task_id, sync_sub_tasks=True)

        # Ensure any buffered progress and queued/transferring rows are flushed/paused on exit.
        ctrl = getattr(self, "controller", None)
        if ctrl is not None and callable(getattr(ctrl, "flush_pending_progress", None)):
            try:
                ctrl.flush_pending_progress()
            except Exception as exc:
                logger.debug(f"Failed flushing pending progress during shutdown: {exc}")
        if ctrl is not None and callable(getattr(ctrl, "reset_zombie_tasks", None)):
            try:
                ctrl.reset_zombie_tasks()
            except Exception as exc:
                logger.debug(f"Failed normalizing queued tasks during shutdown: {exc}")
            
        if self.shared_state:
            try:
                current_task = asyncio.current_task()
            except RuntimeError:
                current_task = None
            tasks = list(getattr(self.shared_state, "background_tasks", []))
            for t in tasks:
                if t is not current_task and not t.done():
                    t.cancel()

        logger.info("TransferService shutdown complete.")

    def apply_speed_limits(
        self,
        enabled: Optional[bool] = None,
        upload_mbps: Optional[float] = None,
        download_mbps: Optional[float] = None,
    ) -> None:
        """Apply global upload/download MB/s rate limits immediately to active limiters."""
        if enabled is not None:
            self._speed_limit_enabled = bool(enabled)
        if upload_mbps is not None:
            self._upload_limit_mbps = clamp_speed_limit_mbps(upload_mbps)
        if download_mbps is not None:
            self._download_limit_mbps = clamp_speed_limit_mbps(download_mbps)

        eff_upload = self._upload_limit_mbps if self._speed_limit_enabled else 0.0
        eff_download = self._download_limit_mbps if self._speed_limit_enabled else 0.0
        self.upload_rate_limiter.set_limit_mbps(eff_upload)
        self.download_rate_limiter.set_limit_mbps(eff_download)
        logger.debug(
            "Updated transfer speed limits (enabled=%s, upload=%.2f MB/s, download=%.2f MB/s)",
            self._speed_limit_enabled,
            self._upload_limit_mbps,
            self._download_limit_mbps,
        )

    def apply_realtime_throttle_settings(
        self,
        *,
        enabled: Optional[bool] = None,
        throttle_mbps: Optional[float] = None,
        idle_seconds: Optional[float] = None,
    ) -> None:
        """Update realtime frontend-demand throttling settings on the active controller."""
        client_hub = getattr(getattr(self, "shared_state", None), "client_hub", None)
        if client_hub is not None and callable(getattr(client_hub, "configure_throttle", None)):
            client_hub.configure_throttle(
                enabled=enabled,
                throttle_mbps=throttle_mbps,
                idle_seconds=idle_seconds,
            )
        ctrl = getattr(self, "realtime_demand_controller", None)
        if ctrl is not None:
            ctrl.configure(
                enabled=enabled,
                throttle_mbps=throttle_mbps,
                idle_seconds=idle_seconds,
            )

    def sync_sleep_inhibition(self) -> bool:
        """Synchronize OS sleep inhibition with whether any transfer tasks are currently running."""
        sleep_inhibitor = getattr(self, "sleep_inhibitor", None)
        if sleep_inhibitor is None:
            return False
        return sleep_inhibitor.update(self.has_active_transfers())

    def set_prevent_sleep(self, enabled: bool) -> None:
        """Toggle prevent-sleep-during-transfer behavior and sync OS power state immediately."""
        sleep_inhibitor = getattr(self, "sleep_inhibitor", None)
        if sleep_inhibitor is not None:
            sleep_inhibitor.set_enabled(bool(enabled), is_active=self.has_active_transfers())

    def has_active_transfers(self) -> bool:
        """Returns True if any upload or download transfer task is currently active."""
        if any(bool(sub_ids) for sub_ids in self._active_sub_tasks.values()):
            return True
        if self.shared_state and getattr(self.shared_state, "active_tasks", None):
            for task_id, task in self.shared_state.active_tasks.items():
                if not str(task_id).startswith("bg_task_") and task and not task.done():
                    return True
        return False

    def get_tray_transfer_summary(self) -> Dict[str, int]:
        """Return active and paused transfer counts from local queue state for tray menu display."""
        try:
            tasks = self.controller.get_incomplete_transfers() or {}
        except Exception as exc:
            logger.debug("Failed reading tray transfer summary: %s", exc)
            return {"active": 0, "paused": 0, "total": 0}

        if isinstance(tasks.get("uploads"), dict) or isinstance(tasks.get("downloads"), dict):
            entries = list((tasks.get("uploads") or {}).values()) + list((tasks.get("downloads") or {}).values())
        else:
            entries = list(tasks.values())

        active = 0
        paused = 0
        for info in entries:
            status = str((info or {}).get("status") or "").lower()
            if status in ("transferring", "queued"):
                active += 1
            elif status in ("paused", "failed"):
                paused += 1
        return {"active": active, "paused": paused, "total": active + paused}

    # --- Common Helper Methods for Strategies ->
    
    def set_refresh_callback(self, callback: Callable):
        self._refresh_callback = callback

    def _trigger_folder_refresh(self, folder_ids: List[int]):
        """
        Throttled trigger for folder list refresh.
        Ensures signal is sent at most once per second and is safe across threads.
        """
        if not self._refresh_callback or not folder_ids:
            return

        valid_ids = [fid for fid in folder_ids if fid]
        if not valid_ids:
            return

        self._pending_refresh_folders.update(valid_ids)
        loop = getattr(self.shared_state, "loop", None)

        def _emit():
            if self._refresh_callback and self._pending_refresh_folders:
                ids = list(self._pending_refresh_folders)
                self._pending_refresh_folders.clear()
                self._refresh_callback(ids)
                self._last_refresh_time = time.time()
            self._refresh_timer_task = None

        def _schedule_on_loop():
            if self._refresh_timer_task:
                return
            elapsed = time.time() - self._last_refresh_time
            if elapsed >= 1.0 or loop is None:
                _emit()
            else:
                delay = 1.0 - elapsed
                self._refresh_timer_task = loop.call_later(delay, _emit)

        if loop and loop.is_running():
            try:
                running_loop = asyncio.get_running_loop()
            except RuntimeError:
                running_loop = None
            if running_loop is loop:
                _schedule_on_loop()
            else:
                loop.call_soon_threadsafe(_schedule_on_loop)
        else:
            _schedule_on_loop()

    def cancel_sibling_sub_tasks(self, main_task_id: str, exclude_sub_id: Optional[str] = None) -> int:
        """Cancel active sibling sub-tasks belonging to the same folder transfer."""
        loop = getattr(self.shared_state, "loop", None)
        loop_running = bool(loop and loop.is_running())
        cancelled_count = 0
        sub_ids = list(self._active_sub_tasks.get(main_task_id, set()))
        for sub_id in sub_ids:
            if sub_id == exclude_sub_id or sub_id == main_task_id:
                continue
            sub_task = self.shared_state.active_tasks.get(sub_id)
            if sub_task and not sub_task.done():
                if loop is not None and loop_running:
                    try:
                        running_loop = asyncio.get_running_loop()
                    except RuntimeError:
                        running_loop = None
                    if running_loop is loop:
                        sub_task.cancel()
                    else:
                        loop.call_soon_threadsafe(sub_task.cancel)
                else:
                    sub_task.cancel()
                cancelled_count += 1
        return cancelled_count

    def set_file_status_callback(self, callback: Callable):
        self.watcher._callback = callback
        self.watcher.start()

    def _normalize_path(self, path: str) -> str:
        if not path:
            return ""
        p = path.replace(r'\\?\\', '').replace('\\\\?\\', '')
        return os.path.normpath(os.path.abspath(p))
    
    def _get_folder_db_info(self, folder_id):
        conn = self.db._get_conn()
        cur = conn.cursor()
        cur.execute("SELECT thumbs_db_msg_id, thumbs_db_hash FROM folders WHERE id = ?", (folder_id,))
        return cur.fetchone()

    # --- Public API (Delegates to Strategies) ---

    async def upload_files(self, parent_id: int, upload_items: List[Dict[str, Any]], progress_callback: Callable):
        cancelled = getattr(self, "_cancelled_task_ids", None)
        if isinstance(cancelled, set):
            for item in upload_items:
                cancelled.discard(item.get('task_id'))
        return await self.uploader.start('files', parent_id, upload_items, progress_callback)

    async def upload_folder_recursive(
        self,
        parent_id: int,
        local_folder_path: str,
        main_task_id: str,
        progress_callback: Callable,
        conflict_policy: str = "fail",
        file_conflict_policies: Optional[Dict[str, str]] = None,
    ):
        cancelled = getattr(self, "_cancelled_task_ids", None)
        if isinstance(cancelled, set):
            cancelled.discard(main_task_id)
        return await self.uploader.start(
            'folder',
            parent_id,
            local_folder_path,
            main_task_id,
            progress_callback,
            conflict_policy=conflict_policy,
            file_conflict_policies=file_conflict_policies,
        )

    async def download_items(self, items: List[Dict], destination_dir: str, progress_callback: Callable):
        cancelled = getattr(self, "_cancelled_task_ids", None)
        if isinstance(cancelled, set):
            for item in items:
                cancelled.discard(item.get('task_id'))
        return await self.downloader.start('items', items, destination_dir, progress_callback)

    # --- Task Control & Cleanup ---

    def set_progress_callback(self, callback: Optional[Callable]) -> None:
        """Store the UI progress callback used for network auto-pause/auto-resume notifications."""
        self._progress_callback = callback

    def cancel_transfer(self, task_id: str) -> Dict[str, Any]:
        if not hasattr(self, "_cancelled_task_ids") or self._cancelled_task_ids is None:
            self._cancelled_task_ids = set()
        self._cancelled_task_ids.add(task_id)
        if hasattr(self, "_network_paused_task_ids") and isinstance(self._network_paused_task_ids, set):
            self._network_paused_task_ids.discard(task_id)
        self.pause_transfer(task_id)
        self.watcher.remove_watch(task_id)
        
        if task_id in self._active_sub_tasks:
            del self._active_sub_tasks[task_id]
        self.sync_sleep_inhibition()
        
        task_info = self.controller.get_task(task_id)
        if task_info:
            task_info['created_artifacts'] = self.controller.get_created_artifacts(task_id)
            
        self.controller.remove_task(task_id)
        
        if task_info:
            coro = self._cleanup_task_data(task_info)
            if self.shared_state and getattr(self.shared_state, "loop", None) and self.shared_state.loop.is_running():
                self.shared_state.create_background_task(coro)
            else:
                try:
                    coro.close()
                except Exception as e:
                    logger.debug(f"Failed to close unscheduled cleanup coroutine: {e}")

        return {"success": True}

    async def cancel_transfer_async(self, task_id: str) -> Dict[str, Any]:
        """Cancel a transfer keeping in-memory state on the event loop and DB I/O off-loop."""
        if not hasattr(self, "_cancelled_task_ids") or self._cancelled_task_ids is None:
            self._cancelled_task_ids = set()
        self._cancelled_task_ids.add(task_id)
        if hasattr(self, "_network_paused_task_ids") and isinstance(self._network_paused_task_ids, set):
            self._network_paused_task_ids.discard(task_id)

        await self.pause_transfer_async(task_id)

        self.watcher.remove_watch(task_id)
        if task_id in self._active_sub_tasks:
            del self._active_sub_tasks[task_id]
        self.sync_sleep_inhibition()

        def _remove_from_db():
            ctrl = self.controller
            info = ctrl.get_task(task_id)
            if info:
                info["created_artifacts"] = ctrl.get_created_artifacts(task_id)
            ctrl.remove_task(task_id)
            return info

        task_info = await asyncio.to_thread(_remove_from_db)

        if task_info:
            coro = self._cleanup_task_data(task_info)
            if self.shared_state and getattr(self.shared_state, "loop", None) and self.shared_state.loop.is_running():
                self.shared_state.create_background_task(coro)
            else:
                try:
                    coro.close()
                except Exception as e:
                    logger.debug(f"Failed to close unscheduled cleanup coroutine: {e}")

        return {"success": True}

    async def _cleanup_task_data(self, task_info: Dict[str, Any]):
        task_type = task_info.get('type')
        try:
            if task_type == 'upload':
                await self.uploader.cleanup(task_info)
            elif task_type == 'download':
                await self.downloader.cleanup(task_info)
        except Exception as e:
            logger.error(f"Error during cleanup for task {task_info.get('task_id')}: {e}", exc_info=True)

    def pause_transfer(
        self,
        task_id: str,
        sync_sub_tasks: bool = False,
        *,
        error_code: str = "",
        preserve_network_pause_flag: bool = False,
    ):
        if not preserve_network_pause_flag and isinstance(getattr(self, "_network_paused_task_ids", None), set):
            self._network_paused_task_ids.discard(task_id)
        ctrl = getattr(self, "controller", None)
        if ctrl is not None:
            try:
                if error_code:
                    try:
                        ctrl.mark_paused(task_id, error_code=error_code)
                    except TypeError:
                        ctrl.mark_paused(task_id)
                else:
                    ctrl.mark_paused(task_id)
            except Exception as e:
                logger.debug(f"Failed to mark task {task_id} paused in DB: {e}")

        loop = getattr(self.shared_state, "loop", None)
        loop_running = bool(loop and loop.is_running())

        active_tasks = getattr(self.shared_state, "active_tasks", None) or {}
        task = active_tasks.get(task_id)
        if task and not task.done():
            if loop is not None and loop_running:
                loop.call_soon_threadsafe(task.cancel)
            else:
                task.cancel()

        sub_tasks = self._active_sub_tasks.get(task_id, set()).copy()
        for sub_id in sub_tasks:
            sub_task = active_tasks.get(sub_id)
            if sub_task and not sub_task.done():
                if loop is not None and loop_running:
                    loop.call_soon_threadsafe(sub_task.cancel)
                else:
                    sub_task.cancel()

        if task_id in self._active_sub_tasks:
            self._active_sub_tasks[task_id].clear()
        if hasattr(self, "sync_sleep_inhibition"):
            self.sync_sleep_inhibition()

        if ctrl is not None:
            if sync_sub_tasks or not loop_running:
                try:
                    ctrl.queue_repo.pause_active_sub_tasks(task_id)
                except Exception as e:
                    logger.debug(f"Failed to pause active sub-tasks for {task_id}: {e}")
            else:
                coro = ctrl.pause_all_sub_tasks(task_id)
                if loop_running:
                    self.shared_state.create_background_task(coro)
                else:
                    try:
                        coro.close()
                    except Exception as e:
                        logger.debug(f"Failed to close unscheduled pause_all_sub_tasks coroutine: {e}")
                    ctrl.queue_repo.pause_active_sub_tasks(task_id)

        logger.debug(f"Task {task_id} marked as paused (Sub-tasks cancelled: {len(sub_tasks)}).")

    async def pause_transfer_async(
        self,
        task_id: str,
        *,
        error_code: str = "",
        preserve_network_pause_flag: bool = False,
    ) -> None:
        """Pause a transfer keeping in-memory cancellation on-loop and SQLite writes off-loop."""
        if not preserve_network_pause_flag and isinstance(getattr(self, "_network_paused_task_ids", None), set):
            self._network_paused_task_ids.discard(task_id)

        ctrl = getattr(self, "controller", None)
        if ctrl is not None:
            def _mark_paused_db():
                try:
                    if error_code:
                        try:
                            ctrl.mark_paused(task_id, error_code=error_code)
                        except TypeError:
                            ctrl.mark_paused(task_id)
                    else:
                        ctrl.mark_paused(task_id)
                except Exception as e:
                    logger.debug(f"Failed to mark task {task_id} paused in DB: {e}")

            await asyncio.to_thread(_mark_paused_db)

        loop = getattr(self.shared_state, "loop", None)
        loop_running = bool(loop and loop.is_running())

        active_tasks = getattr(self.shared_state, "active_tasks", None) or {}
        task = active_tasks.get(task_id)
        if task and not task.done():
            task.cancel()

        sub_tasks = self._active_sub_tasks.get(task_id, set()).copy()
        for sub_id in sub_tasks:
            sub_task = active_tasks.get(sub_id)
            if sub_task and not sub_task.done():
                sub_task.cancel()

        if task_id in self._active_sub_tasks:
            self._active_sub_tasks[task_id].clear()
        if hasattr(self, "sync_sleep_inhibition"):
            self.sync_sleep_inhibition()

        if ctrl is not None:
            if loop_running:
                coro = ctrl.pause_all_sub_tasks(task_id)
                self.shared_state.create_background_task(coro)
            else:
                def _pause_subs_db():
                    try:
                        ctrl.queue_repo.pause_active_sub_tasks(task_id)
                    except Exception as e:
                        logger.debug(f"Failed to pause active sub-tasks for {task_id}: {e}")

                await asyncio.to_thread(_pause_subs_db)

        logger.debug(f"Task {task_id} marked as paused asynchronously (Sub-tasks cancelled: {len(sub_tasks)}).")

    def pause_for_network_disconnect(
        self,
        task_id: str,
        name: str = "",
        progress_callback: Optional[Callable] = None,
    ) -> None:
        """Pause a transfer because network connectivity dropped and mark it for auto-resume."""
        if not isinstance(getattr(self, "_network_paused_task_ids", None), set):
            self._network_paused_task_ids = set()
        self._network_paused_task_ids.add(task_id)
        self.pause_transfer(
            task_id,
            error_code=ErrorCode.CONNECTION_FAILED,
            preserve_network_pause_flag=True,
        )
        cb = progress_callback or getattr(self, "_progress_callback", None)
        if callable(cb):
            cb(task_id, name, -1, -1, "paused", 0, error_code=ErrorCode.CONNECTION_FAILED)

    def pause_all_for_disconnect(self, progress_callback: Optional[Callable] = None) -> list[str]:
        """Auto-pause all transferring/queued tasks when network drops without touching manual pauses."""
        ctrl = getattr(self, "controller", None)
        if ctrl is None:
            return []
        try:
            all_tasks = ctrl.get_incomplete_transfers() or {}
        except Exception as exc:
            logger.warning("Failed listing incomplete transfers during disconnect pause: %s", exc)
            return []

        paused_ids: list[str] = []
        for bucket in ("uploads", "downloads"):
            bucket_map = all_tasks.get(bucket) or {}
            for task_id, info in list(bucket_map.items()):
                if not isinstance(info, dict):
                    continue
                if info.get("status") not in ("transferring", "queued", "pending"):
                    continue
                if info.get("type") == "web_ingest":
                    continue
                name = info.get("file_details", {}).get("name") if isinstance(info.get("file_details"), dict) else ""
                if not name:
                    raw_path = info.get("file_path") or info.get("save_path") or ""
                    name = os.path.basename(raw_path) if raw_path else ""
                self.pause_for_network_disconnect(task_id, name, progress_callback=progress_callback)
                paused_ids.append(task_id)
        return paused_ids

    def resume_network_paused_transfers(self, progress_callback: Optional[Callable] = None) -> list[str]:
        """Auto-resume only tasks previously paused by a network disconnect."""
        tracked = getattr(self, "_network_paused_task_ids", None)
        if not isinstance(tracked, set) or not tracked:
            return []
        task_ids = list(tracked)
        tracked.clear()

        cb = progress_callback or getattr(self, "_progress_callback", None)
        if not callable(cb):
            return []

        candidates: list[tuple[float, int, str, dict]] = []
        for idx, task_id in enumerate(task_ids):
            try:
                task_info = self.controller.get_task(task_id)
            except Exception as exc:
                logger.debug("Failed loading task %s for auto-resume: %s", task_id, exc)
                continue
            if not task_info or task_info.get("status") != "paused":
                continue
            total_size = float(task_info.get("total_size") or 0)
            ratio = (
                min(1.0, float(self._compute_initial_resume_progress(task_info)) / total_size)
                if total_size > 0
                else 0.0
            )
            candidates.append((ratio, idx, task_id, task_info))

        # Resume higher-completion tasks first; keep original order for equal ratios.
        candidates.sort(key=lambda entry: (-entry[0], entry[1]))
        resumed_ids: list[str] = []
        for _ratio, _idx, task_id, task_info in candidates:
            name = task_info.get("name", "")
            cb(task_id, name, -1, -1, "queued", 0)
            self.shared_state.create_background_task(self.resume_transfer(task_id, cb))
            resumed_ids.append(task_id)
        return resumed_ids

    # --- Resume Logic (Complex, kept here for now as it orchestrates both) ---

    @staticmethod
    def _compute_initial_resume_progress(task_info: dict) -> int:
        """Estimate resumed byte progress from persisted chunk counts and completed children."""
        initial_progress = 0
        if not task_info.get("is_folder"):
            if task_info.get('status') == 'completed':
                initial_progress = task_info.get('total_size', 0)
            else:
                initial_progress = fp.compute_completed_parts_bytes(
                    task_info.get('transferred_parts', []), task_info.get('total_size')
                )
        else:
            for sub_data in task_info.get("child_tasks", {}).values():
                if sub_data.get('status') == 'completed':
                    initial_progress += sub_data.get('total_size', 0)
                else:
                    initial_progress += fp.compute_completed_parts_bytes(
                        sub_data.get('transferred_parts', []), sub_data.get('total_size')
                    )
        return min(initial_progress, task_info.get('total_size', 0))

    def _build_resume_coroutines(
        self, client, task_id: str, task_info: dict, progress_callback: Callable
    ) -> list:
        """Build sub-task upload/download coroutines for a single-file or folder resume."""
        is_upload = task_info['type'] == 'upload'
        if not task_info.get("is_folder"):
            if is_upload:
                details = task_info.get('file_details')
                details_dict = details if isinstance(details, dict) else {}
                return [
                    self.uploader._upload_single_file(
                        client, task_id, task_id,
                        task_info['file_path'], task_info['parent_id'],
                        progress_callback,
                        resume_context=task_info.get('split_files_info'),
                        pre_calculated_hash=task_info.get('file_hash'),
                        known_total_size=task_info.get('total_size'),
                        known_file_details=details,
                        conflict_policy=str(details_dict.get("_conflict_policy") or "fail"),
                        target_name=details_dict.get("_target_name"),
                    )
                ]
            return [
                self.downloader._download_single_item(
                    client, task_id, task_id,
                    task_info['save_path'], task_info['file_details'],
                    progress_callback,
                    resume_parts=set(task_info.get('transferred_parts', [])),
                )
            ]

        incomplete_children: list[tuple[float, int, str, dict]] = []
        for idx, (sub_id, sub_data) in enumerate(task_info.get("child_tasks", {}).items()):
            if sub_data['status'] == 'completed':
                continue
            total_size = float(sub_data.get('total_size') or 0)
            completed_bytes = fp.compute_completed_parts_bytes(
                sub_data.get('transferred_parts', []), sub_data.get('total_size')
            )
            ratio = min(1.0, float(completed_bytes) / total_size) if total_size > 0 else 0.0
            incomplete_children.append((ratio, idx, sub_id, sub_data))

        incomplete_children.sort(key=lambda entry: (-entry[0], entry[1]))

        tasks_to_run = []
        for _ratio, _idx, sub_id, sub_data in incomplete_children:
            sub_data['status'] = 'queued'
            if is_upload:
                details = sub_data.get('file_details')
                details_dict = details if isinstance(details, dict) else {}
                tasks_to_run.append(
                    self.uploader._upload_single_file(
                        client, task_id, sub_id,
                        sub_data['file_path'], sub_data['parent_id'],
                        progress_callback,
                        resume_context=sub_data.get('split_files_info'),
                        pre_calculated_hash=sub_data.get('file_hash'),
                        known_total_size=sub_data.get('total_size'),
                        known_file_details=details,
                        conflict_policy=str(details_dict.get("_conflict_policy") or "fail"),
                        target_name=details_dict.get("_target_name"),
                    )
                )
            else:
                tasks_to_run.append(
                    self.downloader._download_single_item(
                        client, task_id, sub_id,
                        sub_data['save_path'], sub_data['file_details'],
                        progress_callback,
                        resume_parts=set(sub_data.get('transferred_parts', [])),
                    )
                )
        return tasks_to_run

    async def resume_transfer(self, task_id: str, progress_callback: Callable):
        """Resume a paused or interrupted single-file or folder transfer task."""
        cancelled = getattr(self, "_cancelled_task_ids", None)
        if isinstance(cancelled, set):
            cancelled.discard(task_id)
        resume_task = asyncio.current_task()
        if resume_task is not None:
            self.shared_state.active_tasks[task_id] = resume_task
        self.sync_sleep_inhibition()
        try:
            task_info = await self.controller.get_task_async(task_id)
            if not task_info:
                progress_callback(task_id, '', 0, 0, 'failed', 0, error_code=ErrorCode.TASK_FAILED)
                return

            await self.controller.mark_resumed_async(task_id)
            client = await utils.ensure_client_connected(self.shared_state)
            if not client:
                self.pause_for_network_disconnect(task_id, task_info.get('name', ''), progress_callback)
                return

            initial_progress = self._compute_initial_resume_progress(task_info)
            progress_callback(task_id, task_info.get('name', ''), initial_progress, task_info.get('total_size', 0), 'transferring', 0)

            tasks_to_run = self._build_resume_coroutines(client, task_id, task_info, progress_callback)
            is_upload_resume = task_info['type'] == 'upload'
            sync_mgr = getattr(getattr(self, "db", None), "sync_manager", None) if is_upload_resume else None
            if sync_mgr is not None and callable(getattr(sync_mgr, "set_busy", None)):
                sync_mgr.set_busy(True)
            try:
                results = await asyncio.gather(*tasks_to_run, return_exceptions=True)

                cancelled_errors = [res for res in results if isinstance(res, asyncio.CancelledError)]
                if cancelled_errors:
                    status_fn = getattr(type(self.controller), "get_main_task_status_async", None)
                    if callable(status_fn):
                        latest_status = await self.controller.get_main_task_status_async(task_id)
                    else:
                        latest_info = await self.controller.get_task_async(task_id)
                        latest_status = latest_info.get("status") if latest_info else None
                    if latest_status != "failed":
                        logger.debug(f"Resume task {task_id} caught cancellation signal in child tasks.")
                        raise cancelled_errors[0]
                    return

                failed_exceptions = [res for res in results if isinstance(res, Exception)]
                if failed_exceptions:
                    if any(utils.is_network_disconnect_error(exc, self.shared_state) for exc in failed_exceptions):
                        logger.warning(f"Resume task {task_id} paused due to network disconnect: {failed_exceptions}")
                        self.pause_for_network_disconnect(task_id, task_info.get('name', ''), progress_callback)
                        emitter = getattr(self.shared_state, "connection_emitter", None)
                        if callable(emitter):
                            emitter("lost")
                        return
                    logger.error(f"Resume task {task_id} encountered sub-task exceptions: {failed_exceptions}")
                    await self.controller.mark_failed_async(task_id, ErrorCode.TASK_FAILED)
                    progress_callback(task_id, task_info.get('name', ''), 0, task_info.get('total_size', 0), 'failed', 0, error_code=ErrorCode.TASK_FAILED)
                    return

                latest_info = await self.controller.get_task_async(task_id)
                if not latest_info or latest_info.get('status') in ('cancelled', 'failed', 'paused'):
                    logger.debug(f"Resume task {task_id} ended with status '{latest_info.get('status') if latest_info else 'missing'}', skipping completion.")
                    return

                already_completed = (not task_info.get("is_folder")) and latest_info.get("status") == "completed"
                if is_upload_resume:
                    await self.uploader._finalize_thumbnails(client, task_id)
                    await self.metadata_manager.sync_db_to_cloud(
                        client,
                        cast(int, self.shared_state.group_id),
                        cast(int, self.shared_state.api_id),
                    )

                if not already_completed:
                    await self.controller.mark_sub_task_completed_async(task_id, task_id)
                    progress_callback(task_id, task_info.get('name', ''), task_info.get('total_size', 0), task_info.get('total_size', 0), 'completed', 0)
            finally:
                if sync_mgr is not None and callable(getattr(sync_mgr, "set_busy", None)):
                    sync_mgr.set_busy(False)

        except asyncio.CancelledError:
            logger.debug(f"Resume task {task_id} cancelled/paused.")
            raise
        finally:
            if self.shared_state.active_tasks.get(task_id) is resume_task:
                del self.shared_state.active_tasks[task_id]
            self._active_sub_tasks.pop(task_id, None)
            self.sync_sleep_inhibition()

    # --- Other Methods ---

    async def _cleanup_orphan_upload_messages(self, orphan_msg_ids: List[int]) -> None:
        """Delete orphaned upload chunk/preview messages when Telegram client is available."""
        try:
            client = await utils.ensure_client_connected(self.shared_state)
            if not client:
                return
            await self.uploader.delete_orphan_messages(client, orphan_msg_ids)
        except Exception as exc:
            logger.error(f"Error cleaning up orphan upload messages: {exc}", exc_info=True)

    def remove_transfer_history(self, task_id: str) -> Dict[str, Any]:
        task_info = self.controller.get_task(task_id)
        self.controller.remove_task(task_id)
        self.watcher.remove_watch(task_id)
        if isinstance(task_info, dict) and task_info.get('type') == 'upload' and task_info.get('status') != 'completed':
            orphan_msg_ids = self.uploader.collect_unreferenced_orphan_msg_ids(task_info)
            if orphan_msg_ids:
                coro = self._cleanup_orphan_upload_messages(orphan_msg_ids)
                if self.shared_state and getattr(self.shared_state, "loop", None) and self.shared_state.loop.is_running():
                    self.shared_state.create_background_task(coro)
                else:
                    try:
                        coro.close()
                    except Exception as e:
                        logger.debug(f"Failed to close unscheduled orphan cleanup coroutine: {e}")
        return {"success": True}

    async def remove_transfer_history_async(self, task_id: str) -> Dict[str, Any]:
        """Remove a transfer history entry and delete unreferenced Telegram chunks for incomplete uploads."""
        task_info = await asyncio.to_thread(self.controller.get_task, task_id)
        if isinstance(task_info, dict) and task_info.get('type') == 'upload' and task_info.get('status') != 'completed':
            orphan_msg_ids = await asyncio.to_thread(
                self.uploader.collect_unreferenced_orphan_msg_ids, task_info
            )
            if orphan_msg_ids:
                client = await utils.ensure_client_connected(self.shared_state)
                if not client:
                    return {"success": False, "error_code": ErrorCode.CONNECTION_FAILED}
                deleted_ok = await self.uploader.delete_orphan_messages(client, orphan_msg_ids)
                if not deleted_ok:
                    return {"success": False, "error_code": ErrorCode.TASK_FAILED}
        await asyncio.to_thread(self.controller.remove_task, task_id)
        self.watcher.remove_watch(task_id)
        return {"success": True}

    def get_transfer_config(self) -> Dict[str, Any]:
        return {
            "todayTraffic": self.controller.get_today_traffic(),
            "chunkSize": fp.CHUNK_SIZE,
            "concurrencyLimit": self.concurrency_limit
        }

    @staticmethod
    def _expected_part_count(total_size: int) -> int:
        if total_size and total_size > 0:
            return max(1, (total_size + fp.CHUNK_SIZE - 1) // fp.CHUNK_SIZE)
        return 0

    def _is_upload_persisted_in_main_db(
        self,
        main_task_id: str,
        file_path: Optional[str],
        parent_id: Optional[int],
        total_size: int,
        file_hash: Optional[str],
        transferred_parts: List[Any],
        has_file_artifact: bool,
    ) -> bool:
        """Return True when upload DB evidence and main_db confirm the file is already stored."""
        if parent_id is None or not file_path or not file_hash:
            return False
        expected_parts = self._expected_part_count(total_size)
        has_all_parts = (expected_parts == 0 and bool(file_hash)) or (
            expected_parts > 0 and len(transferred_parts or []) >= expected_parts
        )
        if not (has_all_parts or has_file_artifact):
            return False
        file_name = os.path.basename(file_path)
        try:
            return bool(self.file_repo.has_file_in_folder(parent_id, file_name, file_hash=file_hash, require_map=True))
        except sqlite3.OperationalError as e:
            logger.debug(f"Skipping upload reconciliation for task {main_task_id}; main_db not ready: {e}")
            return False

    def reconcile_completed_uploads(self, all_tasks: Optional[Dict[str, Dict]] = None) -> int:
        """Promote stale incomplete upload tasks whose files are already fully persisted in main_db."""
        if all_tasks is None:
            all_tasks = self.controller.get_incomplete_transfers()
        uploads = all_tasks.get("uploads", {}) if isinstance(all_tasks, dict) else {}
        reconciled = 0
        if not uploads:
            return 0

        repo = getattr(self.controller, "queue_repo", None)
        artifacts_grouped = None
        if repo is not None and callable(getattr(type(repo), "get_all_created_artifacts_grouped", None)):
            artifacts_grouped = repo.get_all_created_artifacts_grouped()

        for task_id, info in uploads.items():
            status = info.get("status")
            if status in ("completed", "failed", "cancelled"):
                continue
            if self._active_sub_tasks.get(task_id):
                continue
            active_tasks = getattr(self.shared_state, "active_tasks", None) or {}
            active_task = active_tasks.get(task_id)
            if active_task and not active_task.done():
                continue

            if artifacts_grouped is not None:
                artifacts = artifacts_grouped.get(task_id, [])
            else:
                artifacts = self.controller.get_created_artifacts(task_id)
            has_file_artifact = isinstance(artifacts, list) and any(
                isinstance(a, dict) and a.get("artifact_type") == "file" for a in artifacts
            )

            if not info.get("is_folder"):
                if self._is_upload_persisted_in_main_db(
                    task_id,
                    info.get("file_path"),
                    info.get("parent_id"),
                    info.get("total_size") or 0,
                    info.get("file_hash"),
                    info.get("transferred_parts") or [],
                    has_file_artifact,
                ):
                    self.controller.mark_sub_task_completed(task_id, task_id)
                    info["status"] = "completed"
                    self.watcher.add_watch(task_id, info.get("parent_id"), "remote")
                    reconciled += 1
            else:
                child_tasks = info.get("child_tasks") or {}
                if not child_tasks:
                    continue
                all_children_completed = True
                for sub_id, sub_data in child_tasks.items():
                    if sub_data.get("status") == "completed":
                        continue
                    if self._is_upload_persisted_in_main_db(
                        task_id,
                        sub_data.get("file_path"),
                        sub_data.get("parent_id"),
                        sub_data.get("total_size") or 0,
                        sub_data.get("file_hash"),
                        sub_data.get("transferred_parts") or [],
                        has_file_artifact,
                    ):
                        self.controller.mark_sub_task_completed(task_id, sub_id)
                        sub_data["status"] = "completed"
                        reconciled += 1
                    else:
                        all_children_completed = False
                if all_children_completed:
                    self.controller.mark_sub_task_completed(task_id, task_id)
                    info["status"] = "completed"
                    if info.get("parent_id") is not None:
                        self.watcher.add_watch(task_id, info.get("parent_id"), "remote")

        if reconciled > 0:
            logger.info(f"Reconciled {reconciled} stale already-uploaded task(s) to completed.")
        return reconciled

    def _snapshot_active_task_ids(self) -> set[str]:
        """Collect task IDs that currently have active sub-tasks or running asyncio tasks."""
        active_ids: set[str] = {tid for tid, subs in self._active_sub_tasks.items() if subs}
        active_tasks = getattr(self.shared_state, "active_tasks", None) or {}
        for tid, task in active_tasks.items():
            if task and not task.done():
                active_ids.add(tid)
        return active_ids

    def _reconcile_completed_uploads_db(
        self,
        all_tasks: Dict[str, Dict],
        active_task_ids: set[str],
    ) -> tuple[int, list[tuple[str, Any, str]]]:
        """Reconcile stale already-persisted uploads in DB without touching event-loop watcher state."""
        reconciled = 0
        watches_to_add: list[tuple[str, Any, str]] = []
        uploads = all_tasks.get("uploads") or {}
        if not uploads:
            return 0, watches_to_add

        repo = getattr(self.controller, "queue_repo", None)
        artifacts_grouped = None
        if repo is not None and callable(getattr(type(repo), "get_all_created_artifacts_grouped", None)):
            artifacts_grouped = repo.get_all_created_artifacts_grouped()

        for task_id, info in uploads.items():
            status = info.get("status")
            if status in ("completed", "failed", "cancelled"):
                continue
            if task_id in active_task_ids:
                continue

            if artifacts_grouped is not None:
                artifacts = artifacts_grouped.get(task_id, [])
            else:
                artifacts = self.controller.get_created_artifacts(task_id)
            has_file_artifact = isinstance(artifacts, list) and any(
                isinstance(a, dict) and a.get("artifact_type") == "file" for a in artifacts
            )

            if not info.get("is_folder"):
                if self._is_upload_persisted_in_main_db(
                    task_id,
                    info.get("file_path"),
                    info.get("parent_id"),
                    info.get("total_size") or 0,
                    info.get("file_hash"),
                    info.get("transferred_parts") or [],
                    has_file_artifact,
                ):
                    self.controller.mark_sub_task_completed(task_id, task_id)
                    info["status"] = "completed"
                    watches_to_add.append((task_id, info.get("parent_id"), "remote"))
                    reconciled += 1
            else:
                child_tasks = info.get("child_tasks") or {}
                if not child_tasks:
                    continue
                all_children_completed = True
                for sub_id, sub_data in child_tasks.items():
                    if sub_data.get("status") == "completed":
                        continue
                    if self._is_upload_persisted_in_main_db(
                        task_id,
                        sub_data.get("file_path"),
                        sub_data.get("parent_id"),
                        sub_data.get("total_size") or 0,
                        sub_data.get("file_hash"),
                        sub_data.get("transferred_parts") or [],
                        has_file_artifact,
                    ):
                        self.controller.mark_sub_task_completed(task_id, sub_id)
                        sub_data["status"] = "completed"
                        reconciled += 1
                    else:
                        all_children_completed = False
                if all_children_completed:
                    self.controller.mark_sub_task_completed(task_id, task_id)
                    info["status"] = "completed"
                    if info.get("parent_id") is not None:
                        watches_to_add.append((task_id, info.get("parent_id"), "remote"))

        if reconciled > 0:
            logger.info(f"Reconciled {reconciled} stale already-uploaded task(s) to completed.")
        return reconciled, watches_to_add

    def get_incomplete_transfers(self) -> Dict[str, Dict]:
        """Reconcile any already-persisted stale uploads before returning transfer DB state."""
        all_tasks = self.controller.get_incomplete_transfers()
        self.reconcile_completed_uploads(all_tasks=all_tasks)
        return all_tasks

    async def get_incomplete_transfers_async(self) -> Dict[str, Dict]:
        """Fetch incomplete transfers off-loop and apply watcher updates back on the event loop."""
        active_ids = self._snapshot_active_task_ids()

        def _fetch_and_reconcile():
            all_tasks = self.controller.get_incomplete_transfers()
            _reconciled, watches_to_add = self._reconcile_completed_uploads_db(all_tasks, active_ids)
            return all_tasks, watches_to_add

        all_tasks, watches_to_add = await asyncio.to_thread(_fetch_and_reconcile)
        for tid, parent_id, watch_type in watches_to_add:
            self.watcher.add_watch(tid, parent_id, watch_type)
        return all_tasks

    def set_concurrency_limit(self, limit: int):
        """Dynamically update concurrency limit without dropping waiting tasks."""
        limit = _clamp_concurrency_limit(limit, default=MIN_CONCURRENCY)
        self.concurrency_limit = limit
        if hasattr(self._semaphore, "set_limit"):
            self._semaphore.set_limit(limit)
        logger.debug(f"Concurrency limit updated to {self.concurrency_limit}")

    def reorder_queued_tasks(self, ordered_task_ids: list[str]) -> Dict[str, Any]:
        """Reorder queued transfer waiters according to requested task ID order."""
        if not isinstance(ordered_task_ids, list):
            return {"success": False, "reordered": 0}
        reordered = 0
        if hasattr(self._semaphore, "reorder_waiters"):
            reordered = self._semaphore.reorder_waiters(ordered_task_ids)
        return {"success": True, "reordered": reordered}