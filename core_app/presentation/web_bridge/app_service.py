"""Composition root for TDriveService combining domain service mixins."""

import asyncio
import logging
import time
from typing import Any, Callable, Optional

from core_app.presentation.web_bridge.media_playback_coordinator import MediaPlaybackCoordinator
from core_app.presentation.web_bridge.service_factory import build_service_dependencies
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

    def __init__(self, loop: Optional[asyncio.AbstractEventLoop] = None):
        logger.info("Initializing TDriveService...")
        deps = build_service_dependencies(loop)

        self._shared_state = deps.shared_state
        self.db_handler = deps.db_handler
        self.file_repo = deps.file_repo
        self.folder_repo = deps.folder_repo
        self.trash_repo = deps.trash_repo
        self.metadata_manager = deps.metadata_manager
        self.share_db_handler = deps.share_db_handler
        self.share_metadata_manager = deps.share_metadata_manager
        self.forward_db_handler = deps.forward_db_handler
        self.forward_metadata_manager = deps.forward_metadata_manager
        self.thumb_manager = deps.thumb_manager
        self._preview_cache = deps.preview_cache
        self.health_client_lease = deps.health_client_lease
        self.pack_publisher = deps.pack_publisher
        self.health_service = deps.health_service
        self._metadata_port = deps.metadata_port
        self.buffer = deps.buffer
        self.video_player = deps.video_player
        self.audio_player = deps.audio_player
        self.playlist_manager = deps.playlist_manager
        self._auth_service = deps.auth_service
        self._file_service = deps.file_service
        self._transfer_service = deps.transfer_service
        self._share_service = deps.share_service
        self.vendor_manager = deps.vendor_manager
        self.update_manager = deps.update_manager
        self.ingest_service = deps.ingest_service

        self._audio_play_seq: int = 0
        self._video_play_seq: int = 0
        self._active_video_content_id: Optional[int] = None
        self._video_prewarm_task: Optional[asyncio.Task] = None
        self._active_audio_content_id: Optional[int] = None
        self._audio_prewarm_task: Optional[asyncio.Task] = None
        self._memory_cache_cleanup_task: Optional[asyncio.Task] = None
        self._inflight_ping_tasks: dict[asyncio.Task, Any] = {}
        self._is_logging_out: bool = False
        self._is_closing: bool = False
        self._closed: bool = False
        self._launch_update_after_exit: bool = False
        self._restart_app_after_exit: bool = False
        self._media_coordinator = MediaPlaybackCoordinator(self)

    def _create_progress_adapter(self, bridge_emit_signal: Callable):
        """Normalizes TransferService callbacks for Bridge signals."""
        last_emit_time: dict[Any, Any] = {}
        last_status: dict[Any, Any] = {}
        accumulated_deltas: dict[Any, Any] = {}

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


__all__ = ["TDriveService"]
