import asyncio
import inspect
import logging
import os
import time
from typing import Dict, Any, List, Callable, Optional

from core_app.core import utils
from core_app.core.app_info import APP_VERSION, OFFICE_DOCUMENT_EXTENSIONS
from core_app.core.errors import ErrorCode
from core_app.core.shared_state import SharedState
from core_app.infrastructure.database.main_db.database import DatabaseConnection
from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository
from core_app.infrastructure.database.main_db.repositories.folder_repository import FolderRepository
from core_app.infrastructure.database.main_db.repositories.trash_repository import TrashRepository
from core_app.infrastructure.database.forward_db.forward_database import ForwardDatabaseConnection
from core_app.infrastructure.database.share_db.share_database import ShareDatabaseConnection
from core_app.infrastructure.database.transfer_db.transfer_database import TransferDatabaseConnection
from core_app.infrastructure.telegram.forward_metadata_manager import ForwardMetadataManager
from core_app.infrastructure.telegram.metadata_manager import MetadataManager
from core_app.infrastructure.telegram.share_metadata_manager import ShareMetadataManager

from core_app.application.auth.auth_service import AuthService
from core_app.application.file_system.file_service import FileService
from core_app.application.ingest.ingest_service import IngestService
from core_app.application.share.share_service import ShareService
from core_app.application.sync.sync_manager import SyncManager
from core_app.application.transfer.transfer_service import TransferService
from core_app.application.file_system.thumbnail.manager import ThumbnailManager
from core_app.application.preview.buffer import StreamBuffer
from core_app.application.preview.video.player import VideoStreamer
from core_app.application.preview.audio.player import AudioPlayerManager
from core_app.application.preview.audio.playlist_manager import PlaylistManager
from core_app.application.preview.vlc_runtime import prewarm_vlc_runtime, release_shared_video_instance
from core_app.application.auth.session_manager import SessionManager
from core_app.application.file_system.preview_cache_manager import PreviewCacheManager
from core_app.application.system.vendor_manager import VendorComponentManager
from core_app.application.system.update_manager import UpdateManager
from core_app.presentation.web_bridge.media_playback_coordinator import MediaPlaybackCoordinator
from core_app.presentation.web_bridge.service_diagnostics import (
    clear_service_preview_cache,
    collect_system_diagnostics,
)

logger = logging.getLogger(__name__)

class TDriveService:
    def __init__(self, loop: asyncio.AbstractEventLoop = None):
        logger.info("Initializing TDriveService...")
        resolved_loop = loop
        if resolved_loop:
            logger.info(f"TDriveService is using the provided event loop: {resolved_loop}")
        else:
            try:
                resolved_loop = asyncio.get_running_loop()
            except RuntimeError:
                logger.warning("No running event loop found. Creating a new one.")
                resolved_loop = asyncio.new_event_loop()
                asyncio.set_event_loop(resolved_loop)

        self._shared_state = SharedState(loop=resolved_loop)

        # Initialize Data Layer with injected application-layer SyncManager instances
        self.db_handler = DatabaseConnection(sync_manager=SyncManager())
        self.file_repo = FileRepository(self.db_handler)
        self.folder_repo = FolderRepository(self.db_handler)
        self.trash_repo = TrashRepository(self.db_handler)
        self.metadata_manager = MetadataManager(self.db_handler, self._shared_state)
        self._shared_state.metadata_manager = self.metadata_manager
        self.share_db_handler = ShareDatabaseConnection(sync_manager=SyncManager())
        self.share_metadata_manager = ShareMetadataManager(self.share_db_handler, self._shared_state)
        self._shared_state.share_metadata_manager = self.share_metadata_manager
        self.forward_db_handler = ForwardDatabaseConnection(sync_manager=SyncManager())
        self.forward_metadata_manager = ForwardMetadataManager(self.forward_db_handler, self._shared_state)
        self._shared_state.forward_metadata_manager = self.forward_metadata_manager
        
        # Initialize Thumbnail Manager (Shared Instance)
        self.thumb_manager = ThumbnailManager()
        
        # Initialize Preview Cache before StreamBuffer so streaming shares the encrypted disk cache
        self._preview_cache = PreviewCacheManager()

        # Initialize Streaming Components
        self.buffer = StreamBuffer(self._shared_state, preview_cache=self._preview_cache)

        self.video_player = VideoStreamer(self.buffer, self.db_handler)
        self.audio_player = AudioPlayerManager()
        self._audio_play_seq: int = 0
        self._video_play_seq: int = 0
        self._active_video_content_id: Optional[int] = None
        self._video_prewarm_task: Optional[asyncio.Task] = None
        self._active_audio_content_id: Optional[int] = None
        self._audio_prewarm_task: Optional[asyncio.Task] = None
        self._memory_cache_cleanup_task: Optional[asyncio.Task] = None
        self._is_logging_out: bool = False
        self._is_closing: bool = False
        self._closed: bool = False
        self.playlist_manager = PlaylistManager(
            db_handler=self.db_handler,
            account_scope_getter=lambda: getattr(self._shared_state, "api_id", None),
        )

        # Initialize sub-services
        self._auth_service = AuthService(self._shared_state)
        self._file_service = FileService(self._shared_state, self.thumb_manager, buffer=self.buffer, preview_cache=self._preview_cache)
        self.video_player.attach_file_service(self._file_service)
        
        # Inject MetadataManager into TransferService
        self._transfer_service = TransferService(self._shared_state, self.thumb_manager, self.metadata_manager)
        self._share_service = ShareService(
            self._shared_state,
            self.db_handler,
            self.share_db_handler,
            self.share_metadata_manager,
            self.thumb_manager,
        )
        self.vendor_manager = VendorComponentManager()
        self.update_manager = UpdateManager()
        self.ingest_service = IngestService(
            shared_state=self._shared_state,
            main_db=self.db_handler,
            forward_db=self.forward_db_handler,
            transfer_db=self._transfer_service.controller.transfer_db,
            transfer_service=self._transfer_service,
            vendor_manager=self.vendor_manager,
            metadata_manager=self.metadata_manager,
            video_streamer=self.video_player,
        )
        self._media_coordinator = MediaPlaybackCoordinator(self)

    # --- Helper: Progress Adapter ---
    
    def _create_progress_adapter(self, bridge_emit_signal: Callable):
        """Normalizes TransferService callbacks for Bridge signals."""
        last_emit_time = {}
        last_status = {} # Track status changes to bypass throttle
        accumulated_deltas = {}

        def adapter(*args, **kwargs):
            if len(args) == 1 and isinstance(args[0], dict):
                payload = dict(args[0])
                payload.setdefault("id", payload.get("task_id"))
                payload.setdefault("name", payload.get("file_name") or "Media Ingest")
                payload.setdefault("task_type", payload.get("type", "web_ingest"))
                if "transferred" not in payload:
                    if payload.get("downloaded_bytes") is not None:
                        payload["transferred"] = int(payload["downloaded_bytes"])
                    elif payload.get("uploaded_bytes") is not None:
                        payload["transferred"] = int(payload["uploaded_bytes"])
                if "total" not in payload and payload.get("total_bytes"):
                    payload["total"] = int(payload["total_bytes"])
                payload.setdefault("todayTraffic", self._transfer_service.controller.get_today_traffic())
                bridge_emit_signal(payload)
                return

            current_time = time.time()
            data = {}
            should_emit = True
            task_id = args[0]

            # Type 1: Initialization or Full Status Update
            if len(args) >= 5: 
                status = args[4]
                
                # Check if status has changed
                status_changed = task_id not in last_status or last_status[task_id] != status
                
                if status in ['completed', 'failed', 'cancelled', 'queued', 'paused', 'transferring']:
                    # Force emit on status change or critical states
                    if status_changed:
                        should_emit = True
                    elif task_id in last_emit_time and (current_time - last_emit_time[task_id] < 0.10):
                        should_emit = False
                    
                    if status in ['completed', 'failed', 'cancelled']:
                        last_emit_time.pop(task_id, None)
                        last_status.pop(task_id, None)
                        accumulated_deltas.pop(task_id, None)
                    else:
                        last_status[task_id] = status
                else:
                    if not status_changed and task_id in last_emit_time and (current_time - last_emit_time[task_id] < 0.10):
                        should_emit = False
                
                if should_emit:
                    data = {
                        "id": args[0],
                        "name": args[1],
                        "status": args[4],
                        "speed": args[5] if len(args) > 5 else 0,
                        "is_folder": kwargs.get("is_folder", False),
                        "error_code": kwargs.get("error_code", ""),
                        "todayTraffic": self._transfer_service.controller.get_today_traffic()
                    }
                    
                    if args[2] >= 0:
                        data["transferred"] = args[2]
                        accumulated_deltas.pop(task_id, None)
                    elif status not in ['completed', 'failed', 'cancelled'] and accumulated_deltas.get(task_id, 0) > 0:
                        data["delta"] = accumulated_deltas.pop(task_id)
                    
                    if args[3] > 0:
                        data["total"] = args[3]
                    for opt_key in ("task_type", "ingest_strategy", "stage", "stage_progress", "source_domain"):
                        if opt_key in kwargs:
                            data[opt_key] = kwargs[opt_key]

            # Type 2: Delta Update (Progress)
            elif len(args) == 3:
                delta = args[1]
                accumulated_deltas[task_id] = accumulated_deltas.get(task_id, 0) + delta
                
                if task_id in last_emit_time and (current_time - last_emit_time[task_id] < 0.10):
                    should_emit = False
                else:
                    data = {
                        "id": args[0],
                        "delta": accumulated_deltas[task_id],
                        "speed": args[2],
                        "todayTraffic": self._transfer_service.controller.get_today_traffic()
                    }
                    accumulated_deltas[task_id] = 0
            
            if should_emit and data:
                last_emit_time[task_id] = current_time
                bridge_emit_signal(data)
        
        return adapter

    def _schedule_background_task(self, coro) -> Optional[asyncio.Task]:
        def _task_wrapper() -> asyncio.Task:
            task = self._shared_state.loop.create_task(coro)
            task_id = f"bg_task_{id(task)}"
            self._shared_state.active_tasks[task_id] = task
            self._shared_state.background_tasks.add(task)
            
            def _on_done(t):
                self._shared_state.active_tasks.pop(task_id, None)
                self._shared_state.background_tasks.discard(t)
                if getattr(self, "_memory_cache_cleanup_task", None) is t:
                    self._memory_cache_cleanup_task = None
                if not t.cancelled():
                    try:
                        exc = t.exception()
                        if exc:
                            logger.error(f"Background task failed: {exc}", exc_info=exc)
                    except (asyncio.CancelledError, RuntimeError) as e:
                        logger.debug(f"Background task {task_id} completion check skipped: {e}")
                
            task.add_done_callback(_on_done)
            return task

        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None

        if running_loop is self._shared_state.loop:
            return _task_wrapper()
        if self._shared_state.loop.is_running():
            self._shared_state.loop.call_soon_threadsafe(_task_wrapper)
            return None
        task = self._shared_state.create_background_task(coro)
        if task is not None:
            task_id = f"bg_task_{id(task)}"
            self._shared_state.active_tasks[task_id] = task
        return task

    # --- Application Lifecycle ---

    async def check_startup_login(self) -> Dict[str, Any]:
        # initialize_drive() inside check_startup_login already calls initialize_db()
        return await self._auth_service.check_startup_login()

    MEMORY_CACHE_IDLE_TTL_SECONDS = 300.0
    MEMORY_CACHE_SWEEP_INTERVAL_SECONDS = 60.0

    def evict_idle_memory_caches(self, max_idle_seconds: float = MEMORY_CACHE_IDLE_TTL_SECONDS) -> int:
        """Evict idle entries from StreamBuffer, ImagePreviewer, and TextPreviewer memory caches."""
        evicted = 0
        if getattr(self, "buffer", None) and hasattr(self.buffer, "evict_idle"):
            evicted += self.buffer.evict_idle(max_idle_seconds)
        if getattr(self, "_file_service", None) and hasattr(self._file_service, "evict_idle_memory_caches"):
            evicted += self._file_service.evict_idle_memory_caches(max_idle_seconds)
        return evicted

    async def _memory_cache_cleanup_loop(self):
        """Periodically evict idle preview memory caches while the app stays open."""
        self._memory_cache_cleanup_task = asyncio.current_task()
        try:
            while True:
                await asyncio.sleep(self.MEMORY_CACHE_SWEEP_INTERVAL_SECONDS)
                evicted = self.evict_idle_memory_caches()
                if evicted > 0:
                    logger.debug("Evicted %d idle preview entries from memory caches", evicted)
        except asyncio.CancelledError:
            return
        finally:
            if getattr(self, "_memory_cache_cleanup_task", None) is asyncio.current_task():
                self._memory_cache_cleanup_task = None

    async def start_background_services(self):
        """Starts background tasks safely decoupled from synchronous initialization phases."""
        # Ensure local HTTP media proxy is running for streaming, thumbnails, images, and PDF previews
        if getattr(self, "video_player", None) and not self.video_player.runner:
            self._schedule_background_task(self.video_player.start())
        # Schedule maintenance tasks (prevent duplicate cleanup loops across re-login)
        self._schedule_background_task(self._file_service.cleanup_expired_trash())
        if getattr(self, "_preview_cache", None) and callable(getattr(self._preview_cache, "cleanup_orphan_blobs", None)):
            self._schedule_background_task(asyncio.to_thread(self._preview_cache.cleanup_orphan_blobs))
        existing_cleanup = getattr(self, "_memory_cache_cleanup_task", None)
        if not (isinstance(existing_cleanup, asyncio.Future) and not existing_cleanup.done()):
            cleanup_coro = self._memory_cache_cleanup_loop()
            cleanup_task = self._shared_state.create_background_task(cleanup_coro)
            if isinstance(cleanup_task, asyncio.Future):
                self._memory_cache_cleanup_task = cleanup_task
            elif cleanup_task is not None and inspect.iscoroutine(cleanup_coro) and getattr(cleanup_coro, "cr_frame", None) is not None:
                cleanup_coro.close()
        
        # --- Start Bot Token Pool provisioning in background ---
        try:
            from core_app.infrastructure.telegram.bot_manager import BotManager
            bot_manager = BotManager()
            
            async def setup_worker_bots():
                await bot_manager.init_saved_bots(self._shared_state)
                await bot_manager.recover_lost_bots(self._shared_state)
                await bot_manager.provision_missing_bots(self._shared_state, target_count=5)
            
            self._schedule_background_task(setup_worker_bots())
        except Exception as e:
            logger.error(f"Failed to start bot manager: {e}", exc_info=True)

        if getattr(self, "vendor_manager", None) and self.vendor_manager.is_installed("vlc"):
            self._schedule_background_task(asyncio.to_thread(prewarm_vlc_runtime))

        if getattr(self, "ingest_service", None) is not None:
            self._schedule_background_task(asyncio.to_thread(self.ingest_service.startup_cleanup))

            async def _ensure_ingest_tools_bg():
                try:
                    await self.ingest_service.ensure_ingest_tools()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.debug("Background ingest tools ensure skipped: %s", exc)

            self._schedule_background_task(_ensure_ingest_tools_bg())
            
    async def _disconnect_worker_bots(self):
        """Disconnect and clear all worker bot clients in the shared pool."""
        pool = getattr(self._shared_state, "clients_pool", None) if self._shared_state else None
        if not pool:
            return
        for bot_client in list(pool):
            try:
                if bot_client and bot_client.is_connected():
                    await bot_client.disconnect()
            except Exception as e:
                logger.warning(f"Failed to disconnect worker bot during shutdown: {e}")
        if isinstance(pool, list):
            pool.clear()

    async def _cancel_and_drain_tasks(self) -> None:
        """Stop maintenance workers, cancel scheduled tasks/timers, and drain them before teardown."""
        try:
            running_loop = asyncio.get_running_loop()
            current_task = asyncio.current_task()
        except RuntimeError:
            running_loop = None
            current_task = None

        tasks_to_wait: list[asyncio.Future] = []

        def _collect_pending_task(task_obj):
            if (
                isinstance(task_obj, asyncio.Future)
                and task_obj is not current_task
                and not task_obj.done()
                and (running_loop is None or task_obj.get_loop() is running_loop)
                and task_obj not in tasks_to_wait
            ):
                tasks_to_wait.append(task_obj)

        if hasattr(self, "_file_service") and getattr(self._file_service, "defrag_worker", None):
            defrag_worker = self._file_service.defrag_worker
            _collect_pending_task(getattr(defrag_worker, "worker_task", None))
            _collect_pending_task(getattr(defrag_worker, "timer_task", None))
            defrag_worker.stop()

        for handler_attr in ("db_handler", "share_db_handler", "forward_db_handler"):
            handler = getattr(self, handler_attr, None)
            sync_mgr = getattr(handler, "sync_manager", None) if handler is not None else None
            if sync_mgr is not None:
                get_futs = getattr(sync_mgr, "get_active_sync_futures", None)
                if callable(get_futs):
                    active_futs = get_futs()
                    if isinstance(active_futs, (list, tuple, set)):
                        for fut in active_futs:
                            if not fut.done():
                                try:
                                    fut.cancel()
                                except Exception as exc:
                                    logger.debug(f"Failed cancelling active sync future: {exc}")
                                if running_loop is not None:
                                    try:
                                        _collect_pending_task(asyncio.wrap_future(fut, loop=running_loop))
                                    except Exception as exc:
                                        logger.debug(f"Failed wrapping active sync future: {exc}")
                sync_mgr.stop()

        transfer_service = getattr(self, "_transfer_service", None)
        if transfer_service is not None:
            watcher = getattr(transfer_service, "watcher", None)
            if watcher is not None:
                _collect_pending_task(getattr(watcher, "_loop_task", None))

        if self._shared_state and self._shared_state.db_upload_timer:
            self._shared_state.db_upload_timer.cancel()
            self._shared_state.db_upload_timer = None

        # Shutdown TransferService before collecting background/active tasks so any cleanup or
        # pause tasks spawned during shutdown are captured, cancelled, and drained together.
        if transfer_service is not None:
            transfer_service.shutdown()

        vendor_mgr = getattr(self, "vendor_manager", None)
        if vendor_mgr is not None:
            active_vendor = getattr(vendor_mgr, "_active_tasks", None)
            if isinstance(active_vendor, dict):
                for task in list(active_vendor.values()):
                    if isinstance(task, asyncio.Future) and task is not current_task and not task.done():
                        _collect_pending_task(task)
                        task.cancel()

        update_mgr = getattr(self, "update_manager", None)
        if update_mgr is not None:
            upd_task = getattr(update_mgr, "_active_task", None)
            if isinstance(upd_task, asyncio.Future) and upd_task is not current_task and not upd_task.done():
                _collect_pending_task(upd_task)
                upd_task.cancel()

        ingest_svc = getattr(self, "ingest_service", None)
        if ingest_svc is not None and callable(getattr(ingest_svc, "cancel_all_tasks", None)):
            for task in ingest_svc.cancel_all_tasks() or ():
                _collect_pending_task(task)

        self.stop_audio_stream()
        self.stop_video_stream()

        if self._shared_state:
            for task in list(getattr(self._shared_state, "background_tasks", []) or []):
                if task is not current_task and not task.done():
                    _collect_pending_task(task)
                    task.cancel()
            active_tasks = getattr(self._shared_state, "active_tasks", None)
            if isinstance(active_tasks, dict):
                for task in list(active_tasks.values()):
                    if task is not current_task and not task.done():
                        _collect_pending_task(task)
                        task.cancel()

        self._memory_cache_cleanup_task = None

        # Drain cancelled background tasks before disconnecting clients or wiping user_data
        # so in-flight setup/IO tasks cannot spawn connections or re-open closed SQLite files.
        if tasks_to_wait:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*tasks_to_wait, return_exceptions=True),
                    timeout=5.0,
                )
            except asyncio.TimeoutError:
                logger.warning("Timed out waiting for background tasks to cancel during teardown.")

    def _has_unsynced_db_changes(self) -> bool:
        """Return True if SyncManager or WAL still holds un-synced DB mutations."""
        db_handler = getattr(self, "db_handler", None)
        if db_handler is None:
            return True
        sync_mgr = getattr(db_handler, "sync_manager", None)
        txn_logger = getattr(db_handler, "transaction_logger", None)
        if sync_mgr is not None and hasattr(sync_mgr, "has_pending_changes"):
            has_sync_dirty = bool(sync_mgr.has_pending_changes())
            has_wal_ops = bool(txn_logger.has_pending_ops()) if (txn_logger is not None and hasattr(txn_logger, "has_pending_ops")) else False
            return has_sync_dirty or has_wal_ops
        return True

    def _has_unsynced_share_db_changes(self) -> bool:
        """Return True if ShareDatabaseConnection SyncManager or WAL holds un-synced mutations."""
        share_db = getattr(self, "share_db_handler", None)
        if share_db is None:
            return False
        sync_mgr = getattr(share_db, "sync_manager", None)
        txn_logger = getattr(share_db, "transaction_logger", None)
        has_sync_dirty = bool(sync_mgr.has_pending_changes()) if (sync_mgr and hasattr(sync_mgr, "has_pending_changes")) else False
        has_wal_ops = bool(txn_logger.has_pending_ops()) if (txn_logger and hasattr(txn_logger, "has_pending_ops")) else False
        return has_sync_dirty or has_wal_ops

    def _has_unsynced_forward_db_changes(self) -> bool:
        """Return True if ForwardDatabaseConnection SyncManager or WAL holds un-synced mutations."""
        forward_db = getattr(self, "forward_db_handler", None)
        if forward_db is None:
            return False
        sync_mgr = getattr(forward_db, "sync_manager", None)
        txn_logger = getattr(forward_db, "transaction_logger", None)
        has_sync_dirty = bool(sync_mgr.has_pending_changes()) if (sync_mgr and hasattr(sync_mgr, "has_pending_changes")) else False
        has_wal_ops = bool(txn_logger.has_pending_ops()) if (txn_logger and hasattr(txn_logger, "has_pending_ops")) else False
        return has_sync_dirty or has_wal_ops

    CLOSE_SYNC_TIMEOUT_SECONDS = 15.0
    CLOSE_DISCONNECT_TIMEOUT_SECONDS = 5.0

    @staticmethod
    def _has_wal_pending_ops(db_handler) -> bool:
        """Return True if TransactionLogger still holds buffered or persisted WAL mutations."""
        if db_handler is None:
            return False
        txn_logger = getattr(db_handler, "transaction_logger", None)
        if txn_logger is not None and callable(getattr(txn_logger, "has_pending_ops", None)):
            return bool(txn_logger.has_pending_ops())
        return False

    async def close(self):
        """Gracefully stop background workers, timers, clients, and local storage."""
        if getattr(self, "_is_closing", False) or getattr(self, "_closed", False):
            logger.debug("Skipping duplicate TDriveService.close() invocation.")
            return

        self._is_closing = True
        try:
            if getattr(self, "vendor_manager", None):
                self.vendor_manager.cancel_all()
            if getattr(self, "update_manager", None):
                self.update_manager.cancel_download()

            needs_db_sync_before = self._has_unsynced_db_changes()
            needs_share_db_sync_before = self._has_unsynced_share_db_changes()
            needs_forward_db_sync_before = self._has_unsynced_forward_db_changes()
            await self._cancel_and_drain_tasks()
            needs_db_sync = needs_db_sync_before or self._has_wal_pending_ops(getattr(self, "db_handler", None))
            needs_share_db_sync = needs_share_db_sync_before or self._has_wal_pending_ops(
                getattr(self, "share_db_handler", None)
            )
            needs_forward_db_sync = needs_forward_db_sync_before or self._has_wal_pending_ops(
                getattr(self, "forward_db_handler", None)
            )

            if getattr(self, "audio_player", None):
                await asyncio.to_thread(self.audio_player.cleanup)

            if getattr(self, "video_player", None):
                await self.video_player.stop()

            await asyncio.to_thread(release_shared_video_instance)

            if getattr(self, "buffer", None) and hasattr(self.buffer, "clear"):
                self.buffer.clear()

            if getattr(self, "_file_service", None) and hasattr(self._file_service, "clear_memory_caches"):
                self._file_service.clear_memory_caches()

            preview_cache = getattr(self, "_preview_cache", None)
            if preview_cache and hasattr(preview_cache, "close"):
                preview_cache.close()

            thumb_mgr = getattr(self, "thumb_manager", None)
            if thumb_mgr and hasattr(thumb_mgr, "close"):
                thumb_mgr.close()

            self._transfer_service.controller.save_pending_traffic_stats()

            if self._shared_state and self._shared_state.client and self._shared_state.client.is_connected() and self._shared_state.is_logged_in:
                try:
                    SessionManager.save_session(self._shared_state.client.session, self._shared_state.api_id)
                    if needs_db_sync:
                        logger.info("Syncing database to cloud before shutdown...")
                        await asyncio.wait_for(
                            self.metadata_manager.sync_db_to_cloud(
                                self._shared_state.client,
                                self._shared_state.group_id,
                                self._shared_state.api_id,
                            ),
                            timeout=self.CLOSE_SYNC_TIMEOUT_SECONDS,
                        )
                    else:
                        logger.info("No pending DB changes; skipping shutdown cloud sync.")
                    if needs_share_db_sync and getattr(self, "share_metadata_manager", None):
                        logger.info("Syncing share database to cloud before shutdown...")
                        await asyncio.wait_for(
                            self.share_metadata_manager.sync_db_to_cloud(
                                self._shared_state.client,
                                self._shared_state.group_id,
                                self._shared_state.api_id,
                            ),
                            timeout=self.CLOSE_SYNC_TIMEOUT_SECONDS,
                        )
                    if needs_forward_db_sync and getattr(self, "forward_metadata_manager", None):
                        logger.info("Syncing forward database to cloud before shutdown...")
                        await asyncio.wait_for(
                            self.forward_metadata_manager.sync_db_to_cloud(
                                self._shared_state.client,
                                self._shared_state.group_id,
                                self._shared_state.api_id,
                            ),
                            timeout=self.CLOSE_SYNC_TIMEOUT_SECONDS,
                        )
                except asyncio.TimeoutError:
                    logger.warning("Timed out syncing database to cloud during shutdown.")
                except Exception as e:
                    logger.error(f"Failed to sync DB on exit: {e}")

            TransferDatabaseConnection.close_all()
            for handler_attr in ("db_handler", "share_db_handler", "forward_db_handler"):
                handler = getattr(self, handler_attr, None)
                close_fn = getattr(handler, "close", None) if handler is not None else None
                if callable(close_fn):
                    try:
                        close_fn()
                    except Exception as exc:
                        logger.warning(f"Failed closing {handler_attr} on exit: {exc}")

            try:
                await asyncio.wait_for(
                    self._disconnect_worker_bots(),
                    timeout=self.CLOSE_DISCONNECT_TIMEOUT_SECONDS,
                )
            except asyncio.TimeoutError:
                logger.warning("Timed out disconnecting worker bots during shutdown.")

            client = self._shared_state.client if self._shared_state else None
            if client and client.is_connected():
                logger.info("Disconnecting from Telegram...")
                try:
                    await asyncio.wait_for(
                        client.disconnect(),
                        timeout=self.CLOSE_DISCONNECT_TIMEOUT_SECONDS,
                    )
                except asyncio.TimeoutError:
                    logger.warning("Timed out disconnecting main Telegram client during shutdown.")
                except Exception as e:
                    logger.error(f"Error during Telegram client disconnection: {e}", exc_info=True)

            # Yield briefly so closed sockets/transports settle their final IOCP callbacks before teardown.
            await asyncio.sleep(0.05)

            logger.info("TDriveService has been closed.")
        finally:
            self._is_closing = False
            self._closed = True

    @property
    def defrag_worker(self):
        return getattr(self._file_service, "defrag_worker", None)

    # --- Streaming Logic ---
    def _get_file_name_by_id(self, file_id: int, default_name: str = "Unknown Video") -> str:
        with self.db_handler.locked_connection() as conn:
            cur = conn.cursor()
            cur.execute("SELECT name FROM file_folder_map WHERE id = ?", (file_id,))
            row = cur.fetchone()
            return row['name'] if row else default_name

    def _media(self) -> MediaPlaybackCoordinator:
        """Lazily initialize the media coordinator so __new__-constructed test stubs still work."""
        coord = getattr(self, "_media_coordinator", None)
        if coord is None:
            coord = MediaPlaybackCoordinator(self)
            self._media_coordinator = coord
        return coord

    def stop_video_stream(self) -> None:
        """Cancel any in-flight video prewarm or readahead tasks for the active video."""
        self._media().stop_video_stream()

    def stop_audio_stream(self) -> None:
        """Cancel any in-flight audio prewarm or readahead tasks for the active track."""
        self._media().stop_audio_stream()

    async def play_video(self, file_id: int) -> Dict[str, Any]:
        """Validates the active video file, starts the streaming proxy if needed, and returns the stream URL."""
        return await self._media().play_video(file_id)

    async def play_audio(self, file_id: int) -> Dict[str, Any]:
        """Start streaming proxy if needed and begin headless VLC audio playback on its worker."""
        return await self._media().play_audio(file_id)

    def control_audio(self, action: str, value: int = 0) -> Dict[str, Any]:
        """Dispatch non-blocking audio transport/volume commands."""
        return self._media().control_audio(action, value)

    async def preload_audio(self, file_id: int) -> None:
        """Warm the initial stream chunk (and EOF trailer chunk for M4A containers) in StreamBuffer."""
        await self._media().preload_audio(file_id)

    def get_all_audio_files(self) -> Dict[str, Any]:
        """Return all non-trashed cloud audio files."""
        return self._file_service.get_all_audio_files_sync()

    def get_playlists(self) -> Dict[str, Any]:
        """Return summary metadata for all local playlists."""
        return {"success": True, "playlists": self.playlist_manager.get_playlists()}

    def get_playlist_items(self, playlist_id: str) -> Dict[str, Any]:
        """Return resolved tracks for a given local playlist."""
        return self.playlist_manager.get_playlist_items(playlist_id)

    def create_playlist(self, name: str) -> Dict[str, Any]:
        """Create a new local playlist."""
        return self.playlist_manager.create_playlist(name)

    def rename_playlist(self, playlist_id: str, new_name: str) -> Dict[str, Any]:
        """Rename a local playlist."""
        return self.playlist_manager.rename_playlist(playlist_id, new_name)

    def delete_playlist(self, playlist_id: str) -> Dict[str, Any]:
        """Delete a local playlist."""
        return self.playlist_manager.delete_playlist(playlist_id)

    def add_to_playlist(self, playlist_id: str, map_ids: list[int]) -> Dict[str, Any]:
        """Add cloud audio tracks by map ID to a local playlist."""
        return self.playlist_manager.add_items_to_playlist(playlist_id, map_ids)

    def remove_from_playlist(self, playlist_id: str, map_id: int) -> Dict[str, Any]:
        """Remove an audio track from a local playlist."""
        return self.playlist_manager.remove_item_from_playlist(playlist_id, map_id)

    def reorder_playlist_items(self, playlist_id: str, ordered_map_ids: list[int]) -> Dict[str, Any]:
        """Reorder tracks in a local playlist."""
        return self.playlist_manager.reorder_playlist_items(playlist_id, ordered_map_ids)

    # --- Local HTTP Media Serving Helpers ---
    def get_media_server_info(self) -> Dict[str, Any]:
        """Return local authenticated HTTP media server port and token when active."""
        vp = getattr(self, "video_player", None)
        if not vp or not getattr(vp, "port", None):
            return {"port": None, "token": None, "base_url": ""}
        return vp.get_server_info()

    async def get_thumbnail_urls(self, folder_id: int) -> Dict[str, Any]:
        """Ensure folder thumbnails exist on disk and return local HTTP URLs instead of base64."""
        if not self.video_player.runner:
            await self.video_player.start()
        if not self.video_player.port:
            return await self._file_service.get_thumbnails(folder_id)
        try:
            map_to_cid = await self._file_service.preview_service.prepare_folder_thumbnail_map_ids(folder_id)
            thumb_urls = {
                str(map_id): self.video_player.get_thumb_url(map_id)
                for map_id in map_to_cid.keys()
            }
            return {"success": True, "thumb_urls": thumb_urls}
        except Exception as exc:
            logger.error("Failed preparing HTTP thumbnail URLs for folder %s: %s", folder_id, exc, exc_info=True)
            return {"success": False, "thumb_urls": {}}

    async def preload_image(self, map_id: int) -> None:
        """Warm preview cache for an adjacent gallery image without returning base64 over QWebChannel."""
        await self._file_service.preview_service.preload_image(map_id)

    async def get_thumbnails(self, folder_id: int) -> Dict[str, Any]:
        """Fetch base64 thumbnail payloads for items inside folder_id."""
        return await self._file_service.get_thumbnails(folder_id)

    async def get_preview(self, map_id: int) -> Dict[str, Any]:
        """Fetch image preview payload for map_id."""
        return await self._file_service.get_preview(map_id)

    # --- Preview Delegates ---
    async def _check_document_runtime_ready(self, map_id: int) -> Optional[Dict[str, Any]]:
        """Ensure LibreOffice is installed before converting non-PDF Office documents."""
        if getattr(self, "vendor_manager", None) is None:
            return None
        file_name = await asyncio.to_thread(self._get_file_name_by_id, map_id, "")
        ext = os.path.splitext(file_name)[1].lower()
        if ext in OFFICE_DOCUMENT_EXTENSIONS and not self.vendor_manager.is_installed("LibreOffice"):
            logger.info("LibreOffice runtime missing for Office preview of '%s'", file_name)
            return {
                "success": False,
                "error_code": ErrorCode.COMPONENT_MISSING,
                "missing_component": "LibreOffice",
                "file_name": file_name,
            }
        return None

    async def _ensure_doc_proxy_ready(self) -> bool:
        """Start the localhost media proxy if needed and return True when its HTTP port is active."""
        vp = getattr(self, "video_player", None)
        if not vp:
            return False
        if not getattr(vp, "runner", None) and not getattr(vp, "port", None):
            await vp.start()
        return bool(getattr(vp, "port", None))

    async def get_preview_file(self, map_id: int) -> dict:
        missing = await self._check_document_runtime_ready(map_id)
        if missing is not None:
            return missing
        if await self._ensure_doc_proxy_ready():
            from core_app.application.preview.document.viewer import DocumentPreviewer
            pdf_bytes, is_full, file_name = await DocumentPreviewer.get_preview_bytes(
                map_id, self._file_service, full=False
            )
            if hasattr(self.video_player, "cache_doc_bytes"):
                self.video_player.cache_doc_bytes(map_id, is_full, pdf_bytes)
            return {
                "media_url": self.video_player.get_doc_preview_url(map_id, full=is_full),
                "is_full": is_full,
                "file_name": file_name,
            }
        return await self._file_service.get_preview_file(map_id)

    async def load_full_document(self, map_id: int) -> dict:
        missing = await self._check_document_runtime_ready(map_id)
        if missing is not None:
            return missing
        if await self._ensure_doc_proxy_ready():
            from core_app.application.preview.document.viewer import DocumentPreviewer
            pdf_bytes, is_full, file_name = await DocumentPreviewer.get_preview_bytes(
                map_id, self._file_service, full=True
            )
            if hasattr(self.video_player, "cache_doc_bytes"):
                self.video_player.cache_doc_bytes(map_id, True, pdf_bytes)
            return {
                "media_url": self.video_player.get_doc_preview_url(map_id, full=True),
                "is_full": is_full,
                "file_name": file_name,
            }
        return await self._file_service.load_full_document(map_id)

    async def get_preview_text(self, map_id: int) -> dict:
        return await self._file_service.get_preview_text(map_id)

    async def get_text_page(self, map_id: int, page_index: int) -> dict:
        return await self._file_service.get_text_page(map_id, page_index)

    # --- Authentication Service ---
    async def verify_api_credentials(self, api_id: int, api_hash: str) -> Dict[str, Any]:
        return await self._auth_service.verify_api_credentials(api_id, api_hash)

    async def start_qr_login(self, event_callback: Callable) -> Dict[str, Any]:
        return await self._auth_service.start_qr_login(event_callback)

    async def send_code_request(self, phone_number: str) -> Dict[str, Any]:
        return await self._auth_service.send_code_request(phone_number)

    async def detect_country_by_ip(self) -> Dict[str, Any]:
        """Detect user ISO country code from public IP via AuthService."""
        return await self._auth_service.detect_country_by_ip()

    async def submit_verification_code(self, code: str) -> Dict[str, Any]:
        return await self._auth_service.submit_verification_code(code)

    async def submit_password(self, password: str) -> Dict[str, Any]:
        return await self._auth_service.submit_password(password)
        
    async def perform_post_login_initialization(self) -> Dict[str, Any]:
        # Reopen local caches and re-bind SyncManager callback if coming from a same-process logout
        self._closed = False
        preview_cache = getattr(self, "_preview_cache", None)
        if preview_cache and hasattr(preview_cache, "reopen"):
            preview_cache.reopen()
        thumb_mgr = getattr(self, "thumb_manager", None)
        if thumb_mgr and hasattr(thumb_mgr, "reopen"):
            thumb_mgr.reopen()
        sync_mgr = getattr(getattr(self, "db_handler", None), "sync_manager", None)
        metadata_mgr = getattr(self, "metadata_manager", None)
        if sync_mgr is not None and metadata_mgr is not None and getattr(sync_mgr, "_sync_callback", None) is None:
            sync_mgr.set_callback(metadata_mgr._trigger_background_sync, self._shared_state.loop)
        share_sync_mgr = getattr(getattr(self, "share_db_handler", None), "sync_manager", None)
        share_meta_mgr = getattr(self, "share_metadata_manager", None)
        if share_sync_mgr is not None and share_meta_mgr is not None and getattr(share_sync_mgr, "_sync_callback", None) is None:
            share_sync_mgr.set_callback(share_meta_mgr._trigger_background_sync, self._shared_state.loop)
        fwd_sync_mgr = getattr(getattr(self, "forward_db_handler", None), "sync_manager", None)
        fwd_meta_mgr = getattr(self, "forward_metadata_manager", None)
        if fwd_sync_mgr is not None and fwd_meta_mgr is not None and getattr(fwd_sync_mgr, "_sync_callback", None) is None:
            fwd_sync_mgr.set_callback(fwd_meta_mgr._trigger_background_sync, self._shared_state.loop)

        # initialize_drive() already calls initialize_db() internally
        result = await self._auth_service.initialize_drive()
        
        if result.get("success"):
            self._schedule_background_task(self.start_background_services())
            
        return result

    async def get_user_info(self) -> Dict[str, Any]:
        return await self._auth_service.get_user_info()

    async def get_user_avatar(self) -> Dict[str, Any]:
        return await self._auth_service.get_user_avatar()

    async def logout(self) -> Dict[str, Any]:
        if getattr(self, "_is_logging_out", False):
            logger.warning("Logout already in progress; rejecting duplicate logout request.")
            return {"success": False, "error_code": ErrorCode.BUSY}

        self._is_logging_out = True
        try:
            logger.info("Logging out, shutting down services...")
            if getattr(self, "vendor_manager", None):
                self.vendor_manager.cancel_all()
            if getattr(self, "update_manager", None):
                self.update_manager.cancel_download()

            needs_db_sync = self._has_unsynced_db_changes()
            needs_share_db_sync = self._has_unsynced_share_db_changes()
            needs_forward_db_sync = self._has_unsynced_forward_db_changes()

            await self._cancel_and_drain_tasks()

            if self._shared_state and self._shared_state.client and self._shared_state.client.is_connected() and self._shared_state.is_logged_in:
                try:
                    if needs_db_sync and getattr(self, "metadata_manager", None):
                        logger.info("Syncing main database to cloud before logout...")
                        await asyncio.wait_for(
                            self.metadata_manager.sync_db_to_cloud(
                                self._shared_state.client,
                                self._shared_state.group_id,
                                self._shared_state.api_id,
                            ),
                            timeout=15.0,
                        )
                    if needs_share_db_sync and getattr(self, "share_metadata_manager", None):
                        logger.info("Syncing share database to cloud before logout...")
                        await asyncio.wait_for(
                            self.share_metadata_manager.sync_db_to_cloud(
                                self._shared_state.client,
                                self._shared_state.group_id,
                                self._shared_state.api_id,
                            ),
                            timeout=15.0,
                        )
                    if needs_forward_db_sync and getattr(self, "forward_metadata_manager", None):
                        logger.info("Syncing forward database to cloud before logout...")
                        await asyncio.wait_for(
                            self.forward_metadata_manager.sync_db_to_cloud(
                                self._shared_state.client,
                                self._shared_state.group_id,
                                self._shared_state.api_id,
                            ),
                            timeout=15.0,
                        )
                except Exception as exc:
                    logger.warning("Failed to sync databases to cloud during logout: %s", exc)

            if getattr(self, 'audio_player', None):
                await asyncio.to_thread(self.audio_player.cleanup)

            if getattr(self, 'video_player', None):
                await self.video_player.stop()

            if getattr(self, "buffer", None) and hasattr(self.buffer, "clear"):
                self.buffer.clear()

            if getattr(self, "_file_service", None) and hasattr(self._file_service, "clear_memory_caches"):
                self._file_service.clear_memory_caches()

            if getattr(self, "_preview_cache", None) and hasattr(self._preview_cache, "close"):
                self._preview_cache.close()

            if hasattr(self, 'thumb_manager') and hasattr(self.thumb_manager, 'close'):
                self.thumb_manager.close()

            if getattr(self, "metadata_manager", None) and hasattr(self.metadata_manager, "reset_state"):
                self.metadata_manager.reset_state()

            if getattr(self, "db_handler", None) and hasattr(self.db_handler, "reset_in_memory_db"):
                self.db_handler.reset_in_memory_db()

            if getattr(self, "share_metadata_manager", None) and hasattr(self.share_metadata_manager, "reset_state"):
                self.share_metadata_manager.reset_state()

            if getattr(self, "share_db_handler", None) and hasattr(self.share_db_handler, "reset_in_memory_db"):
                self.share_db_handler.reset_in_memory_db()

            if getattr(self, "forward_metadata_manager", None) and hasattr(self.forward_metadata_manager, "reset_state"):
                self.forward_metadata_manager.reset_state()

            if getattr(self, "forward_db_handler", None) and hasattr(self.forward_db_handler, "reset_in_memory_db"):
                self.forward_db_handler.reset_in_memory_db()

            if getattr(self, "_share_service", None) and hasattr(self._share_service, "reset_caches"):
                self._share_service.reset_caches()

            TransferDatabaseConnection.close_all()

            return await self._auth_service.perform_logout()
        finally:
            self._is_logging_out = False

    async def reset_client_for_new_login_method(self) -> Dict[str, bool]:
        return await self._auth_service.reset_client_for_new_login_method()

    # --- Folder Service ---
    def get_folder_tree_data(self) -> List[Dict[str, Any]]:
        return self._file_service.get_folder_tree_data()

    # --- File Service ---
    async def get_folder_contents(self, folder_id: int) -> Dict[str, Any]:
        return await self._file_service.get_folder_contents(folder_id)

    async def get_folder_contents_recursive(self, folder_id: int) -> Dict[str, Any]:
        return await self._file_service.get_folder_contents_recursive(folder_id)

    async def get_file_extended_details(self, map_id: int) -> Dict[str, Any]:
        return await self._file_service.get_file_extended_details(map_id)

    async def search_db_items(self, base_folder_id: int, search_term: str, result_signal_emitter: Callable, request_id: str):
        await self._file_service.search_db_items(base_folder_id, search_term, result_signal_emitter, request_id)

    async def create_folder(self, parent_id: int, folder_name: str) -> Dict[str, Any]:
        return await self._file_service.create_folder(parent_id, folder_name)

    def _invalidate_media_proxy_caches(self, map_ids: Optional[List[int]] = None) -> None:
        """Evict VideoStreamer RAM caches after rename, trash, deletion, or manual cache clear."""
        vp = getattr(self, "video_player", None)
        if vp is None:
            return
        if not map_ids:
            if hasattr(vp, "invalidate_doc_cache"):
                vp.invalidate_doc_cache()
            if hasattr(vp, "invalidate_file_info"):
                vp.invalidate_file_info()
            return
        for mid in map_ids:
            if hasattr(vp, "invalidate_doc_cache"):
                vp.invalidate_doc_cache(mid)
            if hasattr(vp, "invalidate_file_info"):
                vp.invalidate_file_info(mid)

    async def rename_item(self, item_id: int, new_name: str, item_type: str) -> Dict[str, Any]:
        res = await self._file_service.rename_item(item_id, new_name, item_type)
        if isinstance(res, dict) and res.get("success"):
            self._invalidate_media_proxy_caches([item_id] if item_type == "file" else None)
        return res

    async def delete_items(self, items: List[Dict[str, Any]]) -> Dict[str, Any]:
        res = await self._file_service.delete_items(items)
        if isinstance(res, dict) and res.get("success"):
            file_ids = [int(it["id"]) for it in (items or []) if it.get("type") == "file" and it.get("id") is not None]
            has_folders = any(it.get("type") != "file" for it in (items or []))
            self._invalidate_media_proxy_caches(None if has_folders else file_ids)
        return res

    async def restore_items(self, items: List[Dict[str, Any]]) -> Dict[str, Any]:
        return await self._file_service.restore_items(items)

    async def delete_items_permanently(self, items: List[Dict[str, Any]]) -> Dict[str, Any]:
        res = await self._file_service.delete_items_permanently(items)
        if isinstance(res, dict) and res.get("success"):
            file_ids = [int(it["id"]) for it in (items or []) if it.get("type") == "file" and it.get("id") is not None]
            has_folders = any(it.get("type") != "file" for it in (items or []))
            self._invalidate_media_proxy_caches(None if has_folders else file_ids)
        return res

    async def empty_trash(self) -> Dict[str, Any]:
        res = await self._file_service.empty_trash()
        if isinstance(res, dict) and res.get("success"):
            self._invalidate_media_proxy_caches()
        return res

    async def get_trash_items(self) -> Dict[str, Any]:
        return await self._file_service.get_trash_items()

    async def move_items(self, items: List[Dict[str, Any]], target_folder_id: int) -> Dict[str, Any]:
        return await self._file_service.move_items(items, target_folder_id)

    # --- Transfer Service ---
    def get_transfer_config(self) -> Dict[str, Any]:
        return self._transfer_service.get_transfer_config()

    def get_all_file_statuses(self) -> Dict[str, Any]:
        """Return live file transfer watch statuses keyed by task/file ID."""
        return self._transfer_service.watcher.get_all_statuses()

    def upload_files(self, parent_id: int, files: List[Dict], progress_callback: Callable) -> Dict[str, Any]:
        adapter = self._create_progress_adapter(progress_callback)
        task_coro = self._transfer_service.upload_files(parent_id, files, adapter)
        self._schedule_background_task(task_coro)
        return {"success": True}

    def upload_folder(self, parent_id: int, folder_path: str, task_id: str, progress_callback: Callable) -> Dict[str, Any]:
        adapter = self._create_progress_adapter(progress_callback)
        task_coro = self._transfer_service.upload_folder_recursive(parent_id, folder_path, task_id, adapter)
        self._schedule_background_task(task_coro)
        return {"success": True}

    def download_items(self, items: List[Dict], destination_dir: str, progress_callback: Callable) -> Dict[str, Any]:
        adapter = self._create_progress_adapter(progress_callback)
        task_coro = self._transfer_service.download_items(items, destination_dir, adapter)
        self._schedule_background_task(task_coro)
        return {"success": True}

    def cancel_transfer(self, task_id: str) -> Dict[str, Any]:
        if getattr(self, "ingest_service", None) is not None and self.ingest_service.is_ingest_task(task_id):
            self._schedule_background_task(self.ingest_service.cancel_ingest_task(task_id))
            return {"success": True}
        return self._transfer_service.cancel_transfer(task_id)

    def pause_transfer(self, task_id: str, progress_callback: Callable) -> Dict[str, Any]:
        if getattr(self, "ingest_service", None) is not None and self.ingest_service.is_ingest_task(task_id):
            self._schedule_background_task(self.ingest_service.pause_ingest_task(task_id))
            adapter = self._create_progress_adapter(progress_callback)
            adapter(task_id, '', -1, -1, 'paused', 0)
            return {"success": True}
        self._transfer_service.pause_transfer(task_id)

        # Use adapter to send immediate status update with -1 to preserve UI progress
        adapter = self._create_progress_adapter(progress_callback)
        adapter(task_id, '', -1, -1, 'paused', 0)

        return {"success": True}

    def resume_transfer(self, task_id: str, progress_callback: Callable) -> Dict[str, Any]:
        adapter = self._create_progress_adapter(progress_callback)

        # Preserve existing UI progress instead of resetting bar to 0 B before resume runs
        adapter(task_id, '', -1, -1, 'queued', 0)

        if getattr(self, "ingest_service", None) is not None and self.ingest_service.is_ingest_task(task_id):
            self._schedule_background_task(self.ingest_service.resume_or_retry_ingest_task(task_id))
            return {"success": True}

        # Schedule the actual resume operation
        task_coro = self._transfer_service.resume_transfer(task_id, adapter)
        self._schedule_background_task(task_coro)

        return {"success": True}

    def get_incomplete_transfers(self) -> Dict[str, Dict]:
        return self._transfer_service.get_incomplete_transfers()

    def remove_transfer_history(self, task_id: str) -> Dict[str, Any]:
        if getattr(self, "ingest_service", None) is not None and str(task_id).startswith("ingest_"):
            self.ingest_service.ytdlp_pipeline.cleanup_task_dir(task_id)
        return self._transfer_service.remove_transfer_history(task_id)

    async def remove_transfer_history_async(self, task_id: str) -> Dict[str, Any]:
        """Asynchronously remove transfer history and reclaim orphaned upload chunks if incomplete."""
        if getattr(self, "ingest_service", None) is not None and str(task_id).startswith("ingest_"):
            self.ingest_service.ytdlp_pipeline.cleanup_task_dir(task_id)
        return await self._transfer_service.remove_transfer_history_async(task_id)

    def reorder_queued_tasks(self, ordered_task_ids: list[str]) -> Dict[str, Any]:
        """Reorder queued transfer tasks according to frontend drag priority."""
        return self._transfer_service.reorder_queued_tasks(ordered_task_ids)

    # --- Share Service ---
    def has_active_share_operations(self) -> bool:
        """Return True if any share create, preview, or import task is currently in flight."""
        return bool(self._share_service and self._share_service.has_active_operations())

    async def create_share(self, items: List[Dict[str, Any]], progress_callback: Optional[Callable] = None) -> Dict[str, Any]:
        """Create an encrypted TDrive share package for the selected items."""
        return await self._share_service.create_share(items, progress_cb=progress_callback)

    async def preview_share(self, share_link: str, progress_callback: Optional[Callable] = None) -> Dict[str, Any]:
        """Inspect and summarize an encrypted TDrive share package before importing."""
        return await self._share_service.preview_share(share_link, progress_cb=progress_callback)

    async def import_share(self, share_link: str, progress_callback: Optional[Callable] = None) -> Dict[str, Any]:
        """Import a TDrive share link into the receiver's drive."""
        return await self._share_service.import_share(share_link, progress_cb=progress_callback)

    async def get_shares(self) -> Dict[str, Any]:
        """Return all created shares from the independent share database."""
        return await self._share_service.get_shares()

    async def delete_share(self, share_id: int) -> Dict[str, Any]:
        """Delete a share record and purge unreferenced messages from the relay channel."""
        return await self._share_service.delete_share(share_id)

    # --- Diagnostics & Maintenance ---
    def get_system_diagnostics(self) -> Dict[str, Any]:
        """Collect sanitized runtime health, storage group, bot pool, and cache metrics."""
        return collect_system_diagnostics(self)

    async def force_cloud_sync(self) -> Dict[str, Any]:
        """Immediately flush both main_db and share_db metadata snapshots to Telegram."""
        state = self._shared_state
        client = getattr(state, "client", None)
        if not state or not client or not state.is_logged_in or not client.is_connected():
            return {"success": False, "error_code": ErrorCode.CLIENT_NOT_CONNECTED}

        synced_main = False
        synced_share = False
        synced_forward = False
        share_needed = bool(getattr(self, "share_metadata_manager", None) and getattr(state, "relay_channel_id", None))
        forward_needed = bool(getattr(self, "forward_metadata_manager", None) and self._has_unsynced_forward_db_changes())
        try:
            synced_main = bool(
                await self.metadata_manager.sync_db_to_cloud(client, state.group_id, state.api_id)
            )
            if share_needed:
                synced_share = bool(
                    await self.share_metadata_manager.sync_db_to_cloud(client, state.group_id, state.api_id)
                )
            if forward_needed:
                synced_forward = bool(
                    await self.forward_metadata_manager.sync_db_to_cloud(client, state.group_id, state.api_id)
                )
            overall_ok = bool(synced_main and (synced_share or not share_needed) and (synced_forward or not forward_needed))
            result: Dict[str, Any] = {
                "success": overall_ok,
                "synced_main": synced_main,
                "synced_share": synced_share,
                "synced_forward": synced_forward,
            }
            if not overall_ok:
                result["error_code"] = ErrorCode.INTERNAL_ERROR
            return result
        except Exception as exc:
            logger.error(f"Manual cloud sync failed: {exc}", exc_info=True)
            return {
                "success": False,
                "synced_main": synced_main,
                "synced_share": synced_share,
                "error_code": ErrorCode.INTERNAL_ERROR,
            }

    def clear_preview_cache(self) -> Dict[str, Any]:
        """Purge decrypted/encrypted local preview caches on disk and in memory."""
        return clear_service_preview_cache(self)

    # --- Runtime Components & Auto-Update ---
    def get_components_status(self) -> Dict[str, Any]:
        """Return installation and resume statuses for all runtime vendor components."""
        return {
            "success": True,
            "app_version": APP_VERSION,
            "components": self.vendor_manager.get_all_statuses(),
        }

    async def download_component(
        self,
        component_name: str,
        reinstall: bool = False,
        progress_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> Dict[str, Any]:
        """Download, verify SHA-256, and extract a runtime component."""
        if component_name == "vlc" and reinstall:
            if getattr(self, "audio_player", None) and hasattr(self.audio_player, "cleanup"):
                cleanup_fn = self.audio_player.cleanup
                try:
                    sig_params = inspect.signature(cleanup_fn).parameters
                except (TypeError, ValueError):
                    sig_params = {}
                if "release_timer" in sig_params:
                    await asyncio.to_thread(cleanup_fn, False)
                else:
                    await asyncio.to_thread(cleanup_fn)
            await asyncio.to_thread(release_shared_video_instance)
        return await self.vendor_manager.ensure_component(
            component_name,
            reinstall=bool(reinstall),
            progress_callback=progress_callback,
        )

    def cancel_component_download(self, component_name: str) -> Dict[str, Any]:
        """Cancel an in-flight component download while preserving partial progress."""
        cancelled = self.vendor_manager.cancel_download(component_name)
        return {"success": True, "cancelled": bool(cancelled), "component": component_name}

    async def check_for_updates(self, force: bool = False) -> Dict[str, Any]:
        """Check GitHub Releases for a newer version without initiating a download."""
        return await self.update_manager.check_for_updates(force=bool(force))

    async def download_update(
        self,
        progress_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> Dict[str, Any]:
        """Download the update installer explicitly approved by the user."""
        return await self.update_manager.download_update(progress_callback=progress_callback)

    def cancel_update_download(self) -> Dict[str, Any]:
        """Cancel an active installer download."""
        return {"success": True, "cancelled": bool(self.update_manager.cancel_download())}

    def skip_update_version(self, version: str) -> Dict[str, Any]:
        """Record a skipped version so background checks stay quiet for that release."""
        return self.update_manager.skip_version(version)

    def prepare_update_install(self, installer_path: str = "") -> Dict[str, Any]:
        """Verify the staged installer and arm deferred launch for graceful application shutdown."""
        validation = self.update_manager.validate_installer(installer_path or None)
        if validation.get("success"):
            self._pending_update_installer_path = validation["installer_path"]
        return validation

    def install_downloaded_update(self, installer_path: str = "") -> Dict[str, Any]:
        """Launch the downloaded installer so TDrive can shut down and upgrade cleanly."""
        target = installer_path or getattr(self, "_pending_update_installer_path", "") or None
        self._pending_update_installer_path = ""
        return self.update_manager.launch_installer(target)

    # --- Telegram Browser & Media Ingest ---
    async def list_tg_dialogs(self, search_query: str = "") -> Dict[str, Any]:
        """List accessible Telegram dialogs excluding TDrive internal storage/relay/forward channels."""
        client = await utils.ensure_client_connected(self._shared_state)
        if not client:
            return {"success": False, "error_code": ErrorCode.CLIENT_NOT_CONNECTED, "dialogs": []}
        dialogs = await self.ingest_service.tg_browser_service.list_dialogs(client, search_query=search_query)
        return {"success": True, "dialogs": dialogs}

    async def list_tg_forum_topics(self, chat_id: int) -> Dict[str, Any]:
        """List forum topics for a Telegram supergroup/forum."""
        client = await utils.ensure_client_connected(self._shared_state)
        if not client:
            return {"success": False, "error_code": ErrorCode.CLIENT_NOT_CONNECTED, "topics": []}
        topics = await self.ingest_service.tg_browser_service.list_forum_topics(client, int(chat_id))
        return {"success": True, "topics": topics}

    async def list_tg_messages(
        self,
        chat_id: int,
        topic_id: Optional[int] = None,
        offset_id: int = 0,
        limit: int = 40,
        media_filter: str = "all",
        search_query: str = "",
    ) -> Dict[str, Any]:
        """Fetch paginated Telegram messages/media for Timeline or Media Grid modes."""
        client = await utils.ensure_client_connected(self._shared_state)
        if not client:
            return {"success": False, "error_code": ErrorCode.CLIENT_NOT_CONNECTED, "messages": []}
        res = await self.ingest_service.tg_browser_service.list_messages(
            client,
            chat_id=int(chat_id),
            topic_id=topic_id,
            offset_id=int(offset_id),
            limit=int(limit),
            media_filter=str(media_filter or "all"),
            search_query=str(search_query or ""),
        )
        return {"success": True, **res}

    def resolve_tg_link(self, link: str) -> Optional[Dict[str, Any]]:
        """Parse t.me/ or tg:// links synchronously."""
        return self.ingest_service.tg_browser_service.resolve_tg_link(link)

    async def resolve_tg_target(self, link: str) -> Optional[Dict[str, Any]]:
        """Parse a Telegram link and resolve public usernames to a numeric chat_id (None when unresolvable)."""
        client = await utils.ensure_client_connected(self._shared_state)
        if not client:
            return self.ingest_service.tg_browser_service.resolve_tg_link(link)
        return await self.ingest_service.tg_browser_service.resolve_tg_target(client, link)

    def get_original_tg_source(self, map_id: int) -> Optional[Dict[str, Any]]:
        """Look up original (src_chat_id, src_msg_id) metadata for a forwarded drive file."""
        return self.ingest_service.tg_browser_service.get_original_source_for_file(int(map_id))

    async def prepare_tg_video_preview(self, chat_id: int, msg_id: int, title: str = "Telegram Video") -> Dict[str, Any]:
        """Ensure VideoStreamer is running and return a token-gated /tg_preview/ streaming URL."""
        if not self.video_player:
            return {"success": False, "error_code": ErrorCode.INTERNAL_ERROR}
        if not self.video_player.runner:
            await self.video_player.start()
        url = self.video_player.get_tg_preview_url(int(chat_id), int(msg_id))
        if not url:
            return {"success": False, "error_code": ErrorCode.INTERNAL_ERROR}
        return {"success": True, "url": url, "title": str(title or f"tg_{msg_id}")}

    def classify_ingest_url(self, raw_input: str) -> Dict[str, Any]:
        """Classify omnibox or clipboard URL input in <10ms."""
        return self.ingest_service.url_router.classify(raw_input)

    async def parse_ingest_url(
        self,
        url: str,
        cookies: Optional[List[Dict[str, Any]]] = None,
        headers: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        """Parse a web URL or direct media endpoint for ingest confirmation."""
        return await self.ingest_service.parse_url(url, cookies=cookies, headers=headers)

    async def enqueue_web_ingest(self, **kwargs) -> Dict[str, Any]:
        """Queue a Strategy 1/2/3 web ingest task."""
        return await self.ingest_service.enqueue_web_ingest(**kwargs)

    async def enqueue_mse_mux_ingest(self, session, **kwargs) -> Dict[str, Any]:
        """Losslessly mux captured MSE buffers and save to disk or cloud."""
        return await self.ingest_service.enqueue_mse_mux_ingest(session, **kwargs)

    async def enqueue_telegram_ingest(
        self,
        items: List[Dict[str, Any]],
        target_folder_id: Optional[int] = None,
        mode: str = "forward",
    ) -> Dict[str, Any]:
        """Queue a Strategy 4 Telegram forward or encrypted re-upload ingest batch."""
        return await self.ingest_service.enqueue_telegram_ingest(
            items=items, target_folder_id=target_folder_id, mode=mode
        )

    async def cancel_ingest_task(self, task_id: str) -> Dict[str, Any]:
        """Cancel an active web/TG ingest background task."""
        return await self.ingest_service.cancel_ingest_task(task_id)

    def get_ingest_tools_status(self) -> Dict[str, Any]:
        """Return availability status of FFmpeg, yt-dlp, and Deno tools."""
        return self.ingest_service.get_ingest_tools_status()

    async def update_ytdlp_tool(self, force: bool = True) -> Dict[str, Any]:
        """Download and verify latest yt-dlp binary via GitHub SHA2-256SUMS."""
        return await self.ingest_service.update_ytdlp(force=force)

    async def ensure_ingest_tools(
        self,
        force_update_ytdlp: bool = False,
        progress_callback=None,
    ) -> Dict[str, Any]:
        """Ensure managed yt-dlp (+ Deno) and FFmpeg binaries are installed via forced download."""
        return await self.ingest_service.ensure_ingest_tools(
            force_update_ytdlp=bool(force_update_ytdlp),
            progress_callback=progress_callback,
        )

    def get_ingest_task_log(self, task_id: str) -> Dict[str, Any]:
        """Fetch persisted yt-dlp/ffmpeg diagnostic log tail for a failed or active ingest task."""
        return self.ingest_service.get_ingest_task_log(task_id)

    async def recover_unfinished_ingests(self) -> Dict[str, Any]:
        """Resume interrupted recoverable web_ingest tasks."""
        return await self.ingest_service.recover_unfinished_ingests()

    async def retry_failed_ingests(self) -> Dict[str, Any]:
        """Retry failed web_ingest tasks holding persisted ingest options."""
        return await self.ingest_service.retry_failed_ingests()