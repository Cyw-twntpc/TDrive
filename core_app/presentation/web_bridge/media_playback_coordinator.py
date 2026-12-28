"""Media playback and stream-prewarm coordinator extracted from TDriveService."""

import asyncio
import logging
import os
from typing import Any, Dict

from core_app.core.errors import ErrorCode
from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository

logger = logging.getLogger(__name__)


class MediaPlaybackCoordinator:
    """Handles video/audio playback validation, proxy setup, stream cancellation, and prewarming."""

    def __init__(self, service):
        self._service = service

    def stop_video_stream(self) -> None:
        """Cancel any in-flight video prewarm or readahead tasks for the active video."""
        svc = self._service
        prewarm_task = getattr(svc, "_video_prewarm_task", None)
        if prewarm_task is not None and hasattr(prewarm_task, "done") and not prewarm_task.done():
            prewarm_task.cancel()
        svc._video_prewarm_task = None
        hover_task = getattr(svc, "_video_hover_prewarm_task", None)
        if hover_task is not None and hasattr(hover_task, "done") and not hover_task.done():
            hover_task.cancel()
        svc._video_hover_prewarm_task = None
        svc._video_hover_prewarm_file_id = None

        content_id = getattr(svc, "_active_video_content_id", None)
        svc._active_video_content_id = None
        buf = getattr(svc, "buffer", None)
        if (
            content_id is not None
            and content_id != getattr(svc, "_active_audio_content_id", None)
            and buf is not None
            and hasattr(buf, "cancel_readaheads")
        ):
            buf.cancel_readaheads(content_id)
        if content_id is not None and content_id != getattr(svc, "_active_audio_content_id", None):
            vp = getattr(svc, "video_player", None)
            if vp is not None and callable(getattr(vp, "cancel_streams", None)):
                vp.cancel_streams(content_id)

    def stop_audio_stream(self) -> None:
        """Cancel any in-flight audio prewarm or readahead tasks for the active track."""
        svc = self._service
        prewarm_task = getattr(svc, "_audio_prewarm_task", None)
        if prewarm_task is not None and hasattr(prewarm_task, "done") and not prewarm_task.done():
            prewarm_task.cancel()
        svc._audio_prewarm_task = None

        content_id = getattr(svc, "_active_audio_content_id", None)
        svc._active_audio_content_id = None
        buf = getattr(svc, "buffer", None)
        if (
            content_id is not None
            and content_id != getattr(svc, "_active_video_content_id", None)
            and buf is not None
            and hasattr(buf, "cancel_readaheads")
        ):
            buf.cancel_readaheads(content_id)
        if content_id is not None and content_id != getattr(svc, "_active_video_content_id", None):
            vp = getattr(svc, "video_player", None)
            if vp is not None and callable(getattr(vp, "cancel_streams", None)):
                vp.cancel_streams(content_id)

    async def play_video(self, file_id: int) -> Dict[str, Any]:
        """Validate active video file, start streaming proxy if needed, and return stream URL."""
        svc = self._service
        if getattr(svc, "vendor_manager", None) and not svc.vendor_manager.is_installed("vlc"):
            logger.info("VLC runtime missing when requesting play_video for file_id=%s", file_id)
            return {
                "success": False,
                "error_code": ErrorCode.COMPONENT_MISSING,
                "missing_component": "vlc",
            }

        svc._video_play_seq = getattr(svc, "_video_play_seq", 0) + 1
        req_seq = svc._video_play_seq

        loop = asyncio.get_running_loop()
        file_info = await loop.run_in_executor(
            None,
            lambda: FileRepository(svc.db_handler).get_active_stream_file_info(file_id),
        )
        if not file_info or int(file_info.get("size") or 0) <= 0:
            logger.warning("Video file not found, empty, or in trash for file_id=%s", file_id)
            return {"success": False, "error_code": ErrorCode.PATH_NOT_FOUND}
        if hasattr(svc.video_player, "seed_file_info"):
            svc.video_player.seed_file_info(file_id, file_info)

        if getattr(svc, "audio_player", None):
            state = svc.audio_player.get_state().get("state")
            if state in ("playing", "buffering"):
                if hasattr(svc.audio_player, "dispatch_control"):
                    svc.audio_player.dispatch_control("pause", 0)
                else:
                    svc.audio_player.control("pause")

        if not svc.video_player.runner:
            await svc.video_player.start()

        url = svc.video_player.get_stream_url(file_id)
        if not url:
            logger.error("Failed to generate stream URL")
            return {"success": False}

        if req_seq != svc._video_play_seq:
            return {"success": True, "stale": True}

        file_name = (
            file_info["name"]
            if file_info.get("name")
            else await loop.run_in_executor(None, svc._get_file_name_by_id, file_id)
        )
        self.stop_video_stream()
        svc._active_video_content_id = int(file_info["content_id"])
        if not file_info.get("forward_key") and hasattr(svc.buffer, "prewarm_stream"):
            svc._video_prewarm_task = svc._schedule_background_task(
                svc.buffer.prewarm_stream(
                    int(file_info["content_id"]),
                    int(file_info["size"]),
                    file_info["hash"],
                    file_name=file_name,
                    category="video_chunk",
                )
            )

        return {"success": True, "stream_url": url, "file_name": file_name}

    def prewarm_video(self, file_id: int) -> None:
        """Start a lightweight hover-intent prewarm of the video head chunk."""
        svc = self._service
        try:
            file_id = int(file_id)
        except (TypeError, ValueError):
            return
        if file_id <= 0:
            return
        previous_file_id = getattr(svc, "_video_hover_prewarm_file_id", None)
        previous_task = getattr(svc, "_video_hover_prewarm_task", None)
        if previous_file_id != file_id and previous_task is not None and hasattr(previous_task, "done") and not previous_task.done():
            previous_task.cancel()
            svc._video_hover_prewarm_task = None
            svc._video_hover_prewarm_file_id = None
        if previous_file_id == file_id and previous_task is not None and hasattr(previous_task, "done") and not previous_task.done():
            return
        if getattr(svc, "_active_video_content_id", None) is not None:
            return

        async def _prewarm_hover() -> None:
            try:
                loop = asyncio.get_running_loop()
                file_info = await loop.run_in_executor(
                    None,
                    lambda: FileRepository(svc.db_handler).get_active_stream_file_info(file_id),
                )
                if not file_info or int(file_info.get("size") or 0) <= 0:
                    return
                content_id = int(file_info["content_id"])
                active_content_id = getattr(svc, "_active_video_content_id", None)
                if active_content_id is not None and active_content_id == content_id:
                    return
                if file_info.get("forward_key"):
                    return
                buf = getattr(svc, "buffer", None)
                if buf is None or not hasattr(buf, "prewarm_stream"):
                    return
                await buf.prewarm_stream(
                    content_id,
                    int(file_info["size"]),
                    file_info["hash"],
                    file_name=file_info.get("name", ""),
                    category="video_chunk",
                    head_only_subblock=True,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("Video hover prewarm skipped for file_id=%s: %s", file_id, exc)

        coro = _prewarm_hover()
        scheduler = getattr(svc, "_schedule_background_task", None)
        if callable(scheduler):
            task = scheduler(coro)
        else:
            task = asyncio.create_task(coro)
        svc._video_hover_prewarm_task = task
        svc._video_hover_prewarm_file_id = file_id

    async def play_audio(self, file_id: int) -> Dict[str, Any]:
        """Start streaming proxy if needed and begin headless VLC audio playback on its worker."""
        svc = self._service
        if getattr(svc, "vendor_manager", None) and not svc.vendor_manager.is_installed("vlc"):
            logger.info("VLC runtime missing when requesting play_audio for file_id=%s", file_id)
            return {
                "success": False,
                "error_code": ErrorCode.COMPONENT_MISSING,
                "missing_component": "vlc",
            }

        svc._audio_play_seq = getattr(svc, "_audio_play_seq", 0) + 1
        req_seq = svc._audio_play_seq

        loop = asyncio.get_running_loop()
        file_info = await loop.run_in_executor(
            None,
            lambda: FileRepository(svc.db_handler).get_active_stream_file_info(file_id),
        )
        if not file_info or int(file_info.get("size") or 0) <= 0:
            logger.warning("Audio track not found or in trash for file_id=%s", file_id)
            return {"success": False, "error_code": ErrorCode.PATH_NOT_FOUND}

        if not svc.video_player.runner:
            await svc.video_player.start()

        url = svc.video_player.get_stream_url(file_id)
        if not url:
            logger.error("Failed to generate audio stream URL for file_id=%s", file_id)
            return {"success": False, "error_code": ErrorCode.INTERNAL_ERROR}

        file_name = file_info.get("name") or "Unknown Audio"
        if req_seq != svc._audio_play_seq:
            return {
                "success": True,
                "stale": True,
                "file_id": file_id,
                "file_name": file_name,
                "stream_url": url,
                "state": svc.audio_player.get_state(),
            }

        self.stop_audio_stream()
        svc._active_audio_content_id = int(file_info["content_id"])
        if not file_info.get("forward_key") and hasattr(svc.buffer, "prewarm_stream"):
            svc._audio_prewarm_task = svc._schedule_background_task(
                svc.buffer.prewarm_stream(
                    int(file_info["content_id"]),
                    int(file_info["size"]),
                    file_info["hash"],
                    file_name=file_name,
                    category="audio_chunk",
                )
            )

        vlc_executor = getattr(svc.audio_player, "vlc_executor", None)
        res = await loop.run_in_executor(
            vlc_executor,
            lambda: svc.audio_player.play_url(file_id, url, file_name=file_name),
        )
        return {
            "success": bool(res.get("success")),
            "file_id": file_id,
            "file_name": file_name,
            "stream_url": url,
            "state": res.get("state", svc.audio_player.get_state()),
        }

    def control_audio(self, action: str, value: int = 0) -> Dict[str, Any]:
        """Dispatch non-blocking audio transport/volume commands."""
        svc = self._service
        if action == "stop":
            svc._audio_play_seq += 1
            self.stop_audio_stream()
        if hasattr(svc.audio_player, "dispatch_control"):
            return svc.audio_player.dispatch_control(action, value)
        return svc.audio_player.control(action, value)

    async def preload_audio(self, file_id: int) -> None:
        """Warm initial stream chunk (and EOF trailer chunk for M4A containers) in StreamBuffer."""
        svc = self._service
        try:
            row = await asyncio.to_thread(
                lambda: FileRepository(svc.db_handler).get_active_stream_file_info(file_id)
            )
            if not row or not row.get("size") or int(row["size"]) <= 0:
                return
            size = int(row["size"])
            content_id = int(row["content_id"])
            forward_key = row.get("forward_key")
            await svc.buffer.read(
                content_id,
                0,
                min(65536, size),
                size,
                row["hash"],
                category="audio_chunk",
                readahead=False,
                forward_key=forward_key,
            )
            ext = os.path.splitext(row.get("name") or "")[1].lower()
            chunk_size = int(getattr(svc.buffer, "chunk_size", 8 * 1024 * 1024) or (8 * 1024 * 1024))
            if ext in (".m4a", ".mp4", ".mov", ".m4v") and size > chunk_size:
                tail_len = min(65536, size)
                tail_offset = max(0, size - tail_len)
                await svc.buffer.read(
                    content_id,
                    tail_offset,
                    tail_len,
                    size,
                    row["hash"],
                    category="audio_chunk",
                    readahead=False,
                    forward_key=forward_key,
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("Audio preload skipped for file_id=%s: %s", file_id, exc)
