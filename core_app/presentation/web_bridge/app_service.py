"""Composition root for TDriveService combining domain service mixins."""

import asyncio
import logging
import time
from typing import Callable, Optional

from core_app.application.auth.auth_service import AuthService
from core_app.application.auth.session_manager import SessionManager
from core_app.application.file_system.file_service import FileService
from core_app.application.file_system.preview_cache_manager import PreviewCacheManager
from core_app.application.file_system.thumbnail.manager import ThumbnailManager
from core_app.application.ingest.ingest_service import IngestService
from core_app.application.preview.audio.player import AudioPlayerManager
from core_app.application.preview.audio.playlist_manager import PlaylistManager
from core_app.application.preview.buffer import StreamBuffer
from core_app.application.preview.video.player import VideoStreamer
from core_app.application.preview.vlc_runtime import prewarm_vlc_runtime, release_shared_video_instance
from core_app.application.share.share_service import ShareService
from core_app.application.sync.sync_manager import SyncManager
from core_app.application.system.update_manager import UpdateManager
from core_app.application.system.vendor_manager import VendorComponentManager
from core_app.application.transfer.transfer_service import TransferService
from core_app.core import utils
from core_app.core.shared_state import SharedState
from core_app.infrastructure.database.forward_db.forward_database import ForwardDatabaseConnection
from core_app.infrastructure.database.main_db.database import DatabaseConnection
from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository
from core_app.infrastructure.database.main_db.repositories.folder_repository import FolderRepository
from core_app.infrastructure.database.main_db.repositories.trash_repository import TrashRepository
from core_app.infrastructure.database.share_db.share_database import ShareDatabaseConnection
from core_app.infrastructure.database.transfer_db.transfer_database import TransferDatabaseConnection
from core_app.infrastructure.telegram.forward_metadata_manager import ForwardMetadataManager
from core_app.infrastructure.telegram.metadata_manager import MetadataManager
from core_app.infrastructure.telegram.share_metadata_manager import ShareMetadataManager
from core_app.presentation.web_bridge.media_playback_coordinator import MediaPlaybackCoordinator
from core_app.presentation.web_bridge.service_mixins import (
    FilesTransferServiceMixin,
    LifecycleServiceMixin,
    MediaPreviewServiceMixin,
    SystemIngestServiceMixin,
)

logger = logging.getLogger(__name__)


class TDriveService(
    LifecycleServiceMixin,
    MediaPreviewServiceMixin,
    FilesTransferServiceMixin,
    SystemIngestServiceMixin,
):
    """Unified application service facade composed from cohesive domain mixins."""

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

        self.thumb_manager = ThumbnailManager()
        self._preview_cache = PreviewCacheManager()
        self.metadata_manager.attach_preview_cache(self._preview_cache)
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

        self._auth_service = AuthService(self._shared_state)
        self._file_service = FileService(
            self._shared_state, self.thumb_manager, buffer=self.buffer, preview_cache=self._preview_cache
        )
        self.video_player.attach_file_service(self._file_service)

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

    def _create_progress_adapter(self, bridge_emit_signal: Callable):
        """Normalizes TransferService callbacks for Bridge signals."""
        last_emit_time = {}
        last_status = {}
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

            if len(args) >= 5:
                status = args[4]
                status_changed = task_id not in last_status or last_status[task_id] != status
                if status in ['completed', 'failed', 'cancelled', 'queued', 'paused', 'transferring']:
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
                elif not status_changed and task_id in last_emit_time and (current_time - last_emit_time[task_id] < 0.10):
                    should_emit = False

                if should_emit:
                    data = {
                        "id": args[0],
                        "name": args[1],
                        "status": args[4],
                        "speed": args[5] if len(args) > 5 else 0,
                        "is_folder": kwargs.get("is_folder", False),
                        "error_code": kwargs.get("error_code", ""),
                        "todayTraffic": self._transfer_service.controller.get_today_traffic(),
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
                        "todayTraffic": self._transfer_service.controller.get_today_traffic(),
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

    @property
    def defrag_worker(self):
        return getattr(self._file_service, "defrag_worker", None)


__all__ = [
    "SessionManager",
    "TDriveService",
    "TransferDatabaseConnection",
    "prewarm_vlc_runtime",
    "release_shared_video_instance",
    "utils",
]
