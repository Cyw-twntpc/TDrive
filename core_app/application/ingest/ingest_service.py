"""Unified ingest orchestrator routing Strategy 1-4 tasks, duplicate checks, and startup sweeps."""

import asyncio
import logging
import os
from pathlib import Path
import secrets
import shutil
import time
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
from urllib.parse import urlparse

from core_app.application.ingest.contracts import IngestProgressEvent, IngestTaskFileDetails
from core_app.application.ingest.ephemeral_cookies import sweep_stale_cookie_files
from core_app.application.ingest.forward_ingest_service import ForwardIngestService
from core_app.application.ingest.mse_capture import MseCaptureSession, mux_mse_session
from core_app.application.ingest.sniff_worker import SniffWorker
from core_app.application.ingest.stream_ingest import StreamIngestPipeline
from core_app.application.ingest.telegram_browser_service import TelegramBrowserService
from core_app.application.ingest.url_router import IngestUrlRouter
from core_app.application.ingest.ytdlp_ingest import YtDlpIngestPipeline
from core_app.application.ingest.ytdlp_manager import YtDlpManager
from core_app.core import utils
from core_app.core.errors import ErrorCode
from core_app.core.settings_manager import SettingsManager
from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository
from core_app.infrastructure.database.transfer_db.queue_repository import QueueRepository

logger = logging.getLogger(__name__)


class _IngestPipelineError(RuntimeError):
    """Carries structured ErrorCode plus captured subprocess log tail on ingest failure."""

    def __init__(self, error_code: str, detail: str = "", log_tail: str = ""):
        super().__init__(error_code)
        self.error_code = error_code
        self.detail = detail
        self.log_tail = log_tail


class IngestService:
    """Façade coordinating URL routing, duplicate detection, and Strategy 1-4 ingest execution."""

    def __init__(
        self,
        shared_state,
        main_db,
        forward_db,
        transfer_db,
        transfer_service,
        vendor_manager,
        metadata_manager,
        video_streamer=None,
        settings_manager: Optional[SettingsManager] = None,
    ):
        self.shared_state = shared_state
        self.main_db = main_db
        self.forward_db = forward_db
        self.transfer_db = transfer_db
        self.transfer_service = transfer_service
        self.vendor_manager = vendor_manager
        self.metadata_manager = metadata_manager
        self.settings_manager = settings_manager if settings_manager is not None else SettingsManager()

        self.url_router = IngestUrlRouter()
        self.ytdlp_manager = YtDlpManager()
        self.ytdlp_pipeline = YtDlpIngestPipeline(
            ytdlp_manager=self.ytdlp_manager,
            vendor_manager=self.vendor_manager,
            settings_manager=self.settings_manager,
        )
        upload_strategy = (
            (getattr(transfer_service, "uploader", None) or getattr(transfer_service, "upload_strategy", None))
            if transfer_service
            else None
        )
        self.stream_pipeline = StreamIngestPipeline(
            shared_state=self.shared_state,
            main_db=self.main_db,
            transfer_db=self.transfer_db,
            upload_strategy=upload_strategy,
            metadata_manager=self.metadata_manager,
        )
        self.forward_service = ForwardIngestService(
            shared_state=self.shared_state,
            main_db=self.main_db,
            forward_db=self.forward_db,
        )
        self.tg_browser_service = TelegramBrowserService(
            shared_state=self.shared_state,
            main_db=self.main_db,
            forward_db=self.forward_db,
            video_streamer=video_streamer,
        )
        self.sniff_worker = SniffWorker(
            proxy_getter=lambda: str(self.settings_manager.get("ingestProxy", "") or "").strip()
        )
        self.queue_repo = QueueRepository(self.transfer_db)
        self.file_repo = FileRepository(self.main_db)
        self._progress_callback: Optional[Callable[[Dict[str, Any]], None]] = None
        self._refresh_callback: Optional[Callable[[List[int]], None]] = None
        self._active_ingest_tasks: Dict[str, asyncio.Task] = {}
        self._paused_task_ids: Set[str] = set()
        self._stage_update_tasks: Set[asyncio.Task] = set()
        self._tools_ensure_lock = asyncio.Lock()

    def set_progress_callback(self, callback: Optional[Callable[[Dict[str, Any]], None]]) -> None:
        """Register callback receiving live web_ingest / tg_forward transfer progress updates."""
        self._progress_callback = callback

    def set_refresh_callback(self, callback: Optional[Callable[[List[int]], None]]) -> None:
        """Register callback invoked when ingested files should refresh target folders in UI."""
        self._refresh_callback = callback

    def _emit_progress(self, payload: Dict[str, Any]) -> None:
        cb = self._progress_callback
        if cb is None:
            return
        try:
            cb(payload)
        except Exception as exc:
            logger.debug("Ingest progress callback failed: %s", exc)

    def _emit_refresh(self, folder_id: Optional[int]) -> None:
        if folder_id is None or self._refresh_callback is None:
            return
        try:
            self._refresh_callback([int(folder_id)])
        except Exception as exc:
            logger.debug("Ingest refresh callback failed: %s", exc)

    def _make_upload_progress_adapter(
        self,
        *,
        task_id: str,
        strategy: str,
        domain: str,
        file_name: str,
        total_bytes: int = 0,
        save_mode: str = "cloud",
        base_pct: int = 60,
        span_pct: int = 40,
    ) -> Callable[..., None]:
        """Adapt UploadStrategy's progress contract into ingest progress events.

        UploadStrategy emits two shapes: ``(task_id, delta, speed)`` for byte deltas and
        ``(task_id, name, transferred, total, status, speed, **kw)`` for state changes.
        A ``failed`` state is recorded on ``callback.error_code`` because UploadStrategy
        reports failures only through the callback and never raises them.
        """
        uploaded = 0

        def _cb(_tid: str, *args: Any, **kwargs: Any) -> None:
            nonlocal uploaded
            if len(args) == 2:
                uploaded += max(0, int(args[0]))
                speed = args[1]
            elif len(args) >= 4:
                if args[3] == "failed":
                    _cb.error_code = kwargs.get("error_code") or ErrorCode.TASK_FAILED
                return
            else:
                return
            pct = min(100, int(uploaded * 100 / total_bytes)) if total_bytes > 0 else 0
            self._emit_progress(
                self._build_ingest_progress(
                    task_id=task_id,
                    strategy=strategy,
                    save_mode=save_mode,
                    stage="uploading",
                    stage_progress=pct,
                    domain=domain,
                    file_name=file_name,
                    status="transferring",
                    progress=min(99, base_pct + int(pct * span_pct / 100)),
                    speed=speed,
                )
            )

        _cb.error_code = None
        return _cb

    def _make_stream_progress_adapter(
        self,
        *,
        task_id: str,
        domain: str,
        file_name: str,
        estimated_bytes: int = 0,
    ) -> Callable[..., None]:
        """Adapt StreamIngestPipeline's ``(task_id, current, total, stage)`` progress callback."""

        def _cb(_tid: str, current: int, total: int, stage: str = "encrypting") -> None:
            pct = min(100, int(current * 100 / total)) if total else 0
            self._emit_progress(
                self._build_ingest_progress(
                    task_id=task_id,
                    strategy="memory_stream",
                    stage=stage,
                    stage_progress=pct,
                    domain=domain,
                    file_name=file_name,
                    status="transferring",
                    progress=pct,
                    uploaded_bytes=int(current),
                    total_bytes=int(total or estimated_bytes or 0),
                )
            )

        return _cb

    def get_ingest_tools_status(self) -> Dict[str, Any]:
        """Report managed availability and versions for FFmpeg, yt-dlp, and Deno."""
        ffmpeg_status: Dict[str, Any] = {}
        if self.vendor_manager is not None:
            if hasattr(self.vendor_manager, "get_component_status"):
                ffmpeg_status = self.vendor_manager.get_component_status("ffmpeg")
            elif hasattr(self.vendor_manager, "get_status"):
                ffmpeg_status = self.vendor_manager.get_status("ffmpeg")
        ytdlp_path = self.ytdlp_manager.get_ytdlp_path()
        deno_path = self.ytdlp_manager.get_deno_path()
        ytdlp_state = (
            self.ytdlp_manager.get_component_state("yt-dlp")
            if hasattr(self.ytdlp_manager, "get_component_state")
            else {}
        )
        deno_state = (
            self.ytdlp_manager.get_component_state("deno")
            if hasattr(self.ytdlp_manager, "get_component_state")
            else {}
        )
        return {
            "success": True,
            "ffmpeg": ffmpeg_status,
            "ytdlp": {
                "installed": bool(ytdlp_path),
                "path": ytdlp_path,
                "version": self.ytdlp_manager.get_active_version(),
                **{k: v for k, v in ytdlp_state.items() if k not in ("installed", "path", "version")},
            },
            "deno": {
                "installed": bool(deno_path),
                "path": deno_path,
                **{k: v for k, v in deno_state.items() if k not in ("installed", "path")},
            },
        }

    async def update_ytdlp(
        self,
        force: bool = True,
        progress_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> Dict[str, Any]:
        """Trigger GitHub Release SHA-256 verified update for yt-dlp.exe and Deno."""
        proxy = str(self.settings_manager.get("ingestProxy", "") or "").strip()
        return await self.ytdlp_manager.update_ytdlp(
            force=bool(force),
            proxy=proxy,
            progress_callback=progress_callback,
        )

    async def ensure_ingest_tools(
        self,
        *,
        force_update_ytdlp: bool = False,
        progress_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> Dict[str, Any]:
        """Force-download missing managed yt-dlp (+ Deno) and FFmpeg binaries without PATH fallback."""
        async with self._tools_ensure_lock:
            proxy = str(self.settings_manager.get("ingestProxy", "") or "").strip()
            auto_val = self.settings_manager.get("ytdlpAutoUpdate", True)
            auto_update = (
                auto_val.lower() not in ("false", "0", "no")
                if isinstance(auto_val, str)
                else bool(auto_val)
            )

            need_ytdlp = (
                not self.ytdlp_manager.is_ready()
                or not self.ytdlp_manager.get_deno_path()
                or bool(force_update_ytdlp)
                or (auto_update and self.ytdlp_manager.should_check_for_update())
            )
            ytdlp_res: Dict[str, Any] = {
                "success": self.ytdlp_manager.is_ready(),
                "version": self.ytdlp_manager.get_active_version() or "",
                "path": self.ytdlp_manager.get_ytdlp_path() or "",
            }
            if need_ytdlp:
                try:
                    ytdlp_res = await self.ytdlp_manager.update_ytdlp(
                        force=not self.ytdlp_manager.is_ready() or bool(force_update_ytdlp),
                        proxy=proxy,
                        progress_callback=progress_callback,
                    )
                except Exception as exc:
                    logger.warning("Managed yt-dlp download/update failed: %s", exc)
                    ytdlp_res = {"success": False, "error_code": ErrorCode.COMPONENT_DOWNLOAD_FAILED}

            ytdlp_ok = bool(self.ytdlp_manager.is_ready())
            ff_res: Dict[str, Any] = {"success": True}
            ffmpeg_ok = True
            if self.vendor_manager is not None:
                ffmpeg_ok = bool(self.vendor_manager.is_installed("ffmpeg"))
                if not ffmpeg_ok:
                    try:
                        ff_res = await self.vendor_manager.ensure_component(
                            "ffmpeg",
                            progress_callback=progress_callback,
                        )
                    except Exception as exc:
                        logger.warning("Managed FFmpeg download failed: %s", exc)
                        ff_res = {"success": False, "error_code": ErrorCode.COMPONENT_DOWNLOAD_FAILED}
                    ffmpeg_ok = bool(self.vendor_manager.is_installed("ffmpeg"))

            missing_tools: List[str] = []
            err_code = ""
            if not ytdlp_ok:
                missing_tools.append("yt-dlp")
                err_code = str(ytdlp_res.get("error_code") or ErrorCode.COMPONENT_MISSING)
            if not ffmpeg_ok:
                missing_tools.append("ffmpeg")
                if not err_code:
                    err_code = str(ff_res.get("error_code") or ErrorCode.COMPONENT_MISSING)

            return {
                "success": bool(ytdlp_ok and ffmpeg_ok),
                "ytdlp": ytdlp_res,
                "ffmpeg": ff_res,
                "missing_tools": missing_tools,
                "error_code": err_code,
            }

    async def cancel_ingest_task(self, task_id: str) -> Dict[str, Any]:
        """Cancel a queued or running ingest background task."""
        task = self._active_ingest_tasks.pop(str(task_id), None)
        if task is not None and not task.done():
            task.cancel()
        else:
            # A paused or failed Strategy 2 task keeps its uploaded chunks; a real cancel must release them.
            details = await asyncio.to_thread(self.queue_repo.get_sub_task_file_details, task_id) or {}
            if details.get("ingest_strategy") == "memory_stream":
                await self.stream_pipeline.discard_task_chunks(task_id)
        await asyncio.to_thread(self.queue_repo.update_main_task_status, task_id, "cancelled", time.time(), "")
        await asyncio.to_thread(self.queue_repo.update_sub_task_status, task_id, "cancelled")
        self.ytdlp_pipeline.cleanup_task_dir(task_id)
        self._emit_progress({
            "task_id": task_id,
            "type": "web_ingest",
            "task_type": "web_ingest",
            "status": "cancelled",
            "stage": "cancelled",
            "stage_progress": 0,
            "progress": 0,
        })
        return {"success": True, "task_id": task_id}

    def _schedule_stage_update(self, task_id: str, stage: str) -> None:
        """Schedule a tracked DB stage update without spawning unmanaged background tasks."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(asyncio.to_thread(self.queue_repo.update_sub_task_stage, task_id, stage))
        self._stage_update_tasks.add(task)

        def _on_done(done_task: asyncio.Task) -> None:
            self._stage_update_tasks.discard(done_task)
            if done_task.cancelled():
                return
            exc = done_task.exception()
            if exc is not None:
                logger.debug("Ingest stage DB update failed for %s (%s): %s", task_id, stage, exc)

        task.add_done_callback(_on_done)

    async def _drain_stage_updates(self) -> None:
        """Wait briefly for tracked stage update tasks to finish before finalizing worker state."""
        pending = [t for t in list(self._stage_update_tasks) if not t.done()]
        if not pending:
            return
        try:
            await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), timeout=1.0)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            for t in pending:
                if not t.done():
                    t.cancel()

    @staticmethod
    def _build_ingest_progress(
        *,
        task_id: str,
        strategy: str,
        stage: str,
        stage_progress: int,
        domain: str,
        file_name: str,
        status: str,
        progress: int,
        save_mode: Optional[str] = None,
        track_mode: Optional[str] = None,
        local_path: Optional[str] = None,
        uploaded_bytes: Optional[int] = None,
        downloaded_bytes: Optional[int] = None,
        total_bytes: Optional[int] = None,
        speed: Optional[float] = None,
        eta: Optional[float] = None,
        sleep_seconds: Optional[float] = None,
        error_code: Optional[str] = None,
        error_detail: Optional[str] = None,
        last_log: Optional[str] = None,
        log_available: Optional[bool] = None,
    ) -> IngestProgressEvent:
        """Build a schema-consistent ingest progress event payload."""
        payload: IngestProgressEvent = {
            "task_id": task_id,
            "type": "web_ingest",
            "task_type": "web_ingest",
            "ingest_strategy": strategy,
            "stage": stage,
            "stage_progress": int(stage_progress),
            "source_domain": domain,
            "file_name": file_name,
            "status": status,
            "progress": int(progress),
        }
        if save_mode is not None:
            payload["save_mode"] = save_mode
        if track_mode is not None:
            payload["track_mode"] = track_mode
        if local_path:
            payload["local_path"] = local_path
        if uploaded_bytes is not None:
            payload["uploaded_bytes"] = int(uploaded_bytes)
        if downloaded_bytes is not None:
            payload["downloaded_bytes"] = int(downloaded_bytes)
        if total_bytes is not None:
            payload["total_bytes"] = int(total_bytes)
        if speed is not None:
            payload["speed"] = speed
        if eta is not None:
            payload["eta"] = eta
        if sleep_seconds is not None:
            payload["sleep_seconds"] = float(sleep_seconds)
        if error_code:
            payload["error_code"] = error_code
        if error_detail:
            payload["error_detail"] = error_detail
        if last_log:
            payload["last_log"] = last_log
        if log_available is not None:
            payload["log_available"] = bool(log_available)
        return payload

    def _make_ytdlp_progress_handler(
        self,
        *,
        task_id: str,
        strategy: str,
        save_mode: str,
        track_mode: str,
        domain: str,
        file_name: str,
        fallback_total_bytes: int,
    ) -> Callable[[Dict[str, Any]], None]:
        """Return a throttled callback mapping yt-dlp progress/sleep dicts to IngestProgressEvent."""
        last_pct = -1

        def _cb(evt: Dict[str, Any]) -> None:
            nonlocal last_pct
            if not isinstance(evt, dict):
                return
            kind = evt.get("kind")
            if kind == "sleeping":
                self._emit_progress(
                    self._build_ingest_progress(
                        task_id=task_id,
                        strategy=strategy,
                        save_mode=save_mode,
                        track_mode=track_mode,
                        stage="fetching",
                        stage_progress=max(0, last_pct),
                        domain=domain,
                        file_name=file_name,
                        status="transferring",
                        progress=(
                            min(95, 5 + int(max(0, last_pct) * 0.90))
                            if save_mode == "local"
                            else min(54, 10 + int(max(0, last_pct) * 0.45))
                        ),
                        sleep_seconds=float(evt.get("sleep_seconds") or 0.0),
                    )
                )
                return

            pct = max(0, min(100, int(round(float(evt.get("percent") or 0.0)))))
            last_pct = pct
            dl = int(evt.get("downloaded_bytes") or 0)
            tot = int(evt.get("total_bytes") or fallback_total_bytes or 0)
            overall = (
                min(95, 5 + int(pct * 0.90))
                if save_mode == "local"
                else min(54, 10 + int(pct * 0.45))
            )
            self._emit_progress(
                self._build_ingest_progress(
                    task_id=task_id,
                    strategy=strategy,
                    save_mode=save_mode,
                    track_mode=track_mode,
                    stage="fetching",
                    stage_progress=pct,
                    domain=domain,
                    file_name=file_name,
                    status="transferring",
                    progress=overall,
                    uploaded_bytes=dl,
                    downloaded_bytes=dl,
                    total_bytes=tot,
                    speed=float(evt.get("speed") or 0.0),
                    eta=float(evt.get("eta") or -1.0),
                )
            )

        return _cb

    async def _mark_task_terminal(
        self,
        task_id: str,
        status: str,
        strategy: str,
        domain: str,
        file_name: str,
        *,
        error_msg: str = "",
        error_code: Optional[str] = None,
        error_detail: Optional[str] = None,
        last_log: Optional[str] = None,
    ) -> None:
        """Persist paused/cancelled/failed state safely to transfer_db and emit progress."""
        try:
            await asyncio.to_thread(self.queue_repo.update_main_task_status, task_id, status, time.time(), error_msg)
            await asyncio.to_thread(self.queue_repo.update_sub_task_status, task_id, status)
        except (Exception, asyncio.CancelledError) as exc:
            logger.debug("%s DB status persistence skipped for %s: %s", status, task_id, exc)
        self._emit_progress(
            self._build_ingest_progress(
                task_id=task_id,
                strategy=strategy,
                stage=status,
                stage_progress=0,
                domain=domain,
                file_name=file_name,
                status=status,
                progress=0,
                error_code=error_code,
                error_detail=error_detail,
                last_log=last_log,
                log_available=bool(last_log),
            )
        )

    async def _mark_task_cancelled(self, task_id: str, strategy: str, domain: str, file_name: str) -> None:
        """Persist terminal cancelled state to DB and notify listeners safely."""
        await self._mark_task_terminal(task_id, "cancelled", strategy, domain, file_name)

    async def _mark_task_paused(self, task_id: str, strategy: str, domain: str, file_name: str) -> None:
        """Persist paused state while preserving partial temp files for later resume."""
        await self._mark_task_terminal(task_id, "paused", strategy, domain, file_name)

    def is_ingest_task(self, task_id: str) -> bool:
        """Return True if task_id belongs to an active or persisted web_ingest job."""
        tid = str(task_id or "").strip()
        if not tid:
            return False
        if tid in self._active_ingest_tasks or tid.startswith("ingest_"):
            return True
        task = self.queue_repo.get_task(tid)
        return bool(task and task.get("type") == "web_ingest")

    async def pause_ingest_task(self, task_id: str) -> Dict[str, Any]:
        """Pause a running ingest task while retaining .part files for lossless yt-dlp resume."""
        tid = str(task_id or "").strip()
        if not tid:
            return {"success": False, "error_code": ErrorCode.INVALID_OPERATION}
        task = self._active_ingest_tasks.get(tid)
        if task is not None and not task.done():
            self._paused_task_ids.add(tid)
            task.cancel()
        else:
            await asyncio.to_thread(self.queue_repo.update_main_task_status, tid, "paused", time.time(), "")
            await asyncio.to_thread(self.queue_repo.update_sub_task_status, tid, "paused")
        self._emit_progress({
            "task_id": tid,
            "type": "web_ingest",
            "task_type": "web_ingest",
            "status": "paused",
            "stage": "paused",
            "stage_progress": 0,
        })
        return {"success": True, "task_id": tid}

    def get_ingest_task_log(self, task_id: str) -> Dict[str, Any]:
        """Return persisted diagnostic subprocess log tail and error message for an ingest task."""
        tid = str(task_id or "").strip()
        if not tid:
            return {"success": False, "error_code": ErrorCode.INVALID_OPERATION}
        task = self.queue_repo.get_task(tid)
        if not task:
            return {"success": False, "error_code": ErrorCode.PATH_NOT_FOUND}
        details = self.queue_repo.get_sub_task_file_details(tid) or task.get("file_details") or {}
        return {
            "success": True,
            "task_id": tid,
            "status": task.get("status") or "",
            "error_message": task.get("error_message") or "",
            "log": str(details.get("last_log") or ""),
        }

    def get_recoverable_ingest_tasks(self) -> List[Dict[str, Any]]:
        """List paused, failed, or interrupted web_ingest tasks that hold persisted resume options."""
        uploads = (self.queue_repo.get_all_tasks() or {}).get("uploads") or {}
        recoverable: List[Dict[str, Any]] = []
        for tid, task in uploads.items():
            if task.get("type") != "web_ingest":
                continue
            status = str(task.get("status") or "").lower()
            if status not in ("paused", "failed", "transferring", "queued"):
                continue
            details = self.queue_repo.get_sub_task_file_details(tid) or task.get("file_details") or {}
            opts = details.get("ingest_options") if isinstance(details, dict) else None
            if isinstance(opts, dict) and opts.get("url"):
                recoverable.append({"task_id": tid, "status": status, "options": dict(opts)})
        return recoverable

    async def resume_or_retry_ingest_task(self, task_id: str) -> Dict[str, Any]:
        """Resume a paused ingest or retry a failed ingest reusing its task directory and .part files."""
        tid = str(task_id or "").strip()
        if not tid:
            return {"success": False, "error_code": ErrorCode.INVALID_OPERATION}
        running = self._active_ingest_tasks.get(tid)
        if running is not None and not running.done():
            return {"success": True, "task_id": tid, "already_running": True}
        details = await asyncio.to_thread(self.queue_repo.get_sub_task_file_details, tid)
        if not isinstance(details, dict):
            task = await asyncio.to_thread(self.queue_repo.get_task, tid)
            details = (task or {}).get("file_details") or {}
        opts = details.get("ingest_options") if isinstance(details, dict) else None
        if not isinstance(opts, dict) or not opts.get("url"):
            return {"success": False, "error_code": ErrorCode.PATH_NOT_FOUND}
        tf = opts.get("time_frame")
        return await self.enqueue_web_ingest(
            url=str(opts.get("url") or ""),
            target_folder_id=opts.get("target_folder_id"),
            strategy=opts.get("strategy"),
            format_id=str(opts.get("format_id") or "bestvideo+bestaudio/best"),
            vcodec=str(opts.get("vcodec") or "avc1"),
            acodec=str(opts.get("acodec") or "mp4a"),
            estimated_bytes=int(opts.get("estimated_bytes") or 0),
            subtitle_mode=opts.get("subtitle_mode"),
            subtitle_langs=opts.get("subtitle_langs"),
            title=opts.get("title"),
            thumbnail_url=opts.get("thumbnail_url"),
            allow_duplicate=True,
            save_mode=str(opts.get("save_mode") or "cloud"),
            local_dir=opts.get("local_dir"),
            track_mode=str(opts.get("track_mode") or "av"),
            time_frame=tuple(tf) if isinstance(tf, (list, tuple)) and len(tf) == 2 else None,
            split_chapters=bool(opts.get("split_chapters", False)),
            playlist_position=opts.get("playlist_position"),
            requires_playlist_items=bool(opts.get("requires_playlist_items", False)),
            include_auto_subs=opts.get("include_auto_subs"),
            reuse_task_id=tid,
        )

    async def recover_unfinished_ingests(self) -> Dict[str, Any]:
        """Re-enqueue all interrupted or paused recoverable web_ingest jobs."""
        items = await asyncio.to_thread(self.get_recoverable_ingest_tasks)
        resumed = []
        for entry in items:
            if entry["status"] in ("paused", "transferring", "queued"):
                res = await self.resume_or_retry_ingest_task(entry["task_id"])
                if res.get("success"):
                    resumed.append(entry["task_id"])
        return {"success": True, "recovered_ids": resumed, "count": len(resumed)}

    async def retry_failed_ingests(self) -> Dict[str, Any]:
        """Retry every failed web_ingest task that holds persisted options."""
        items = await asyncio.to_thread(self.get_recoverable_ingest_tasks)
        retried = []
        for entry in items:
            if entry["status"] == "failed":
                res = await self.resume_or_retry_ingest_task(entry["task_id"])
                if res.get("success"):
                    retried.append(entry["task_id"])
        return {"success": True, "retried_ids": retried, "count": len(retried)}

    def cancel_all_tasks(self) -> List[asyncio.Task]:
        """Cancel all active ingest tasks and terminate any running yt-dlp/ffmpeg child processes."""
        if hasattr(self.ytdlp_pipeline, "terminate_active_processes"):
            self.ytdlp_pipeline.terminate_active_processes()
        cancelled: List[asyncio.Task] = []
        for task in list(self._active_ingest_tasks.values()):
            if task is not None and not task.done():
                task.cancel()
                cancelled.append(task)
        self._active_ingest_tasks.clear()
        for stage_task in list(self._stage_update_tasks):
            if stage_task is not None and not stage_task.done():
                stage_task.cancel()
        return cancelled

    @staticmethod
    def _sanitize_title(raw_title: Optional[str], fallback: str = "media") -> str:
        name = "".join(ch if ch not in '<>:"/\\|?*' else "_" for ch in str(raw_title or "")).strip().strip(".")
        return name[:120] if name else fallback

    @staticmethod
    def _build_output_stem(title: Optional[str]) -> Optional[str]:
        if not title or not str(title).strip():
            return None
        safe = IngestService._sanitize_title(title, fallback="")
        if not safe:
            return None
        lower = safe.lower()
        for ext in (".mp4", ".mkv", ".webm", ".mp3", ".m4a", ".mov", ".flv", ".avi", ".m4v", ".m3u8", ".mpd"):
            if lower.endswith(ext) and len(safe) > len(ext):
                return safe[: -len(ext)].strip()
        return safe

    @staticmethod
    def _unique_local_path(dest_dir: Path, filename: str) -> Path:
        candidate = dest_dir / filename
        if not candidate.exists():
            return candidate
        stem = candidate.stem
        suffix = candidate.suffix
        idx = 1
        while True:
            alt = dest_dir / f"{stem} ({idx}){suffix}"
            if not alt.exists():
                return alt
            idx += 1

    async def _resolve_web_ingest_destination(
        self,
        *,
        target_url: str,
        resolved_mode: str,
        target_folder_id: Optional[int],
        local_dir: Optional[str],
        allow_duplicate: bool,
    ) -> Dict[str, Any]:
        """Validate cloud deduplication / target folder or prepare local output directory."""
        if resolved_mode == "local":
            dir_str = (
                str(local_dir or "").strip()
                or str(self.settings_manager.get("lastLocalIngestPath", "") or "").strip()
                or str(self.settings_manager.get("defaultDownloadPath", "") or "").strip()
                or str(Path.home() / "Downloads")
            )
            dest_dir = Path(dir_str)
            dest_dir.mkdir(parents=True, exist_ok=True)
            self.settings_manager.set("lastLocalIngestPath", str(dest_dir))
            return {"success": True, "folder_id": None, "dest_dir": dest_dir}

        if not allow_duplicate:
            dup = await asyncio.to_thread(self.check_duplicate_url, target_url)
            if dup is not None:
                return {"success": False, "duplicate": dup, "error_code": ErrorCode.ITEM_ALREADY_EXISTS}

        folder_id = target_folder_id if target_folder_id is not None else await asyncio.to_thread(
            self.resolve_default_target_folder_id
        )
        if folder_id is None:
            return {"success": False, "error_code": ErrorCode.INITIALIZATION_FAILED}
        self.settings_manager.set("lastIngestFolderId", int(folder_id))
        return {"success": True, "folder_id": int(folder_id), "dest_dir": None}

    async def _persist_web_ingest_task(
        self,
        *,
        task_id: str,
        estimated_bytes: int,
        initial_local_path: str,
        remote_target_id: int,
        file_details: IngestTaskFileDetails,
    ) -> None:
        """Create linked transfer_db main and sub tasks for an ingest job."""
        now = time.time()
        await asyncio.to_thread(
            self.queue_repo.create_main_task,
            {
                "task_id": task_id,
                "type": "web_ingest",
                "is_folder": False,
                "status": "transferring",
                "total_size": int(estimated_bytes or 0),
                "created_at": now,
                "updated_at": now,
                "local_path": initial_local_path,
                "remote_id": remote_target_id,
            },
        )
        await asyncio.to_thread(
            self.queue_repo.create_sub_tasks_bulk,
            [{
                "sub_task_id": task_id,
                "main_task_id": task_id,
                "status": "transferring",
                "local_path": initial_local_path,
                "remote_id": remote_target_id,
                "total_size": int(estimated_bytes or 0),
                "file_hash": None,
                "file_details": dict(file_details),
            }],
        )

    async def _run_local_web_ingest(
        self,
        *,
        task_id: str,
        target_url: str,
        domain: str,
        dest_dir: Path,
        chosen_strategy: str,
        safe_title: str,
        output_stem: Optional[str],
        format_id: str,
        vcodec: str,
        acodec: str,
        estimated_bytes: int,
        resolved_sub_mode: str,
        subtitle_langs: Optional[List[str]],
        resolved_track_mode: str,
        proxy: str,
        cookies: Optional[List[Dict[str, Any]]],
        headers: Optional[Dict[str, str]],
        time_frame: Optional[Tuple[float, float]] = None,
        split_chapters: bool = False,
        playlist_position: Optional[int] = None,
        requires_playlist_items: bool = False,
        include_auto_subs: Optional[bool] = None,
    ) -> tuple[str, str]:
        """Execute local-destination web ingest via Strategy 2 direct stream or Strategy 1 yt-dlp mux."""
        if chosen_strategy == "memory_stream":
            url_ext = Path(urlparse(target_url).path).suffix
            local_name = safe_title if (Path(safe_title).suffix or not url_ext) else f"{safe_title}{url_ext}"
            target_local = self._unique_local_path(dest_dir, local_name)

            def _on_local_stream_progress(p):
                if not isinstance(p, dict):
                    return
                self._emit_progress(
                    self._build_ingest_progress(
                        task_id=task_id,
                        strategy="memory_stream",
                        save_mode="local",
                        stage=p.get("stage", "fetching"),
                        stage_progress=int(p.get("progress", 0)),
                        domain=domain,
                        file_name=target_local.name,
                        status="transferring",
                        progress=int(p.get("progress", 0)),
                        uploaded_bytes=int(p.get("uploaded_bytes", 0)),
                        total_bytes=int(p.get("total_bytes", estimated_bytes or 0)),
                    )
                )

            res = await self.stream_pipeline.download_to_local(
                task_id=task_id,
                url=target_url,
                dest_path=target_local,
                headers=headers,
                cookies=cookies,
                proxy=proxy,
                progress_callback=_on_local_stream_progress,
            )
            if not res.get("success"):
                raise RuntimeError(res.get("error_code", ErrorCode.TASK_FAILED))
            saved_path = str(res.get("local_path") or target_local)
            return saved_path, Path(saved_path).name

        def _on_local_stage(stage: str, _msg: str) -> None:
            self._schedule_stage_update(task_id, stage)
            self._emit_progress(
                self._build_ingest_progress(
                    task_id=task_id,
                    strategy=chosen_strategy,
                    save_mode="local",
                    track_mode=resolved_track_mode,
                    stage=stage,
                    stage_progress=50 if stage == "fetching" else 0,
                    domain=domain,
                    file_name=safe_title,
                    status="transferring",
                    progress=30 if stage == "fetching" else 75,
                )
            )

        ytdlp_progress_cb = self._make_ytdlp_progress_handler(
            task_id=task_id,
            strategy=chosen_strategy,
            save_mode="local",
            track_mode=resolved_track_mode,
            domain=domain,
            file_name=safe_title,
            fallback_total_bytes=estimated_bytes,
        )
        dl_kwargs: Dict[str, Any] = {
            "task_id": task_id,
            "url": target_url,
            "format_id": format_id,
            "vcodec": vcodec,
            "acodec": acodec,
            "estimated_bytes": estimated_bytes,
            "subtitle_mode": resolved_sub_mode,
            "subtitle_langs": subtitle_langs,
            "proxy": proxy,
            "cookies": cookies,
            "headers": headers,
            "stage_callback": _on_local_stage,
            "output_stem": output_stem,
            "track_mode": resolved_track_mode,
            "progress_callback": ytdlp_progress_cb,
        }
        if time_frame is not None:
            dl_kwargs["time_frame"] = time_frame
        if split_chapters:
            dl_kwargs["split_chapters"] = True
        if playlist_position is not None:
            dl_kwargs["playlist_position"] = playlist_position
        if requires_playlist_items:
            dl_kwargs["requires_playlist_items"] = True
        if include_auto_subs is not None:
            dl_kwargs["include_auto_subs"] = bool(include_auto_subs)

        mux_res = await self.ytdlp_pipeline.download_and_mux(**dl_kwargs)
        if not mux_res.get("success"):
            raise _IngestPipelineError(
                mux_res.get("error_code", ErrorCode.TASK_FAILED),
                detail=str(mux_res.get("detail") or ""),
                log_tail=str(mux_res.get("log_tail") or ""),
            )

        raw_outputs = mux_res.get("output_paths") or [mux_res["output_path"]]
        moved_paths: List[Path] = []
        for out_str in raw_outputs:
            output_path = Path(out_str)
            final_local = self._unique_local_path(dest_dir, output_path.name)
            await asyncio.to_thread(shutil.move, str(output_path), str(final_local))
            moved_paths.append(final_local)
        first_local = moved_paths[0]
        for srt in mux_res.get("external_srt_paths") or []:
            srt_src = Path(srt)
            if srt_src.is_file():
                srt_dst = self._unique_local_path(dest_dir, f"{first_local.stem}{srt_src.suffix}")
                await asyncio.to_thread(shutil.move, str(srt_src), str(srt_dst))
        self.ytdlp_pipeline.cleanup_task_dir(task_id)
        return str(first_local), first_local.name

    async def _run_cloud_web_ingest(
        self,
        *,
        task_id: str,
        target_url: str,
        normalized_url: str,
        domain: str,
        folder_id: int,
        chosen_strategy: str,
        safe_title: str,
        output_stem: Optional[str],
        format_id: str,
        vcodec: str,
        acodec: str,
        estimated_bytes: int,
        resolved_sub_mode: str,
        subtitle_langs: Optional[List[str]],
        resolved_track_mode: str,
        thumbnail_url: Optional[str],
        proxy: str,
        cookies: Optional[List[Dict[str, Any]]],
        headers: Optional[Dict[str, str]],
        time_frame: Optional[Tuple[float, float]] = None,
        split_chapters: bool = False,
        playlist_position: Optional[int] = None,
        requires_playlist_items: bool = False,
        include_auto_subs: Optional[bool] = None,
    ) -> None:
        """Execute cloud-destination web ingest via Strategy 2 stream or Strategy 1 yt-dlp + encrypted upload."""
        if chosen_strategy == "memory_stream":
            _on_stream_progress = self._make_stream_progress_adapter(
                task_id=task_id,
                domain=domain,
                file_name=safe_title,
                estimated_bytes=estimated_bytes or 0,
            )

            res = await self.stream_pipeline.run_stream_ingest(
                task_id=task_id,
                url=target_url,
                target_folder_id=folder_id,
                file_name=safe_title,
                headers=headers,
                cookies=cookies,
                proxy=proxy,
                progress_callback=_on_stream_progress,
            )
            if not res.get("success"):
                raise RuntimeError(res.get("error_code", ErrorCode.TASK_FAILED))
            return

        def _on_stage(stage: str, _msg: str) -> None:
            self._schedule_stage_update(task_id, stage)
            self._emit_progress(
                self._build_ingest_progress(
                    task_id=task_id,
                    strategy=chosen_strategy,
                    track_mode=resolved_track_mode,
                    stage=stage,
                    stage_progress=50 if stage == "fetching" else 0,
                    domain=domain,
                    file_name=safe_title,
                    status="transferring",
                    progress=25 if stage == "fetching" else 55,
                )
            )

        ytdlp_progress_cb = self._make_ytdlp_progress_handler(
            task_id=task_id,
            strategy=chosen_strategy,
            save_mode="cloud",
            track_mode=resolved_track_mode,
            domain=domain,
            file_name=safe_title,
            fallback_total_bytes=estimated_bytes,
        )
        dl_kwargs: Dict[str, Any] = {
            "task_id": task_id,
            "url": target_url,
            "format_id": format_id,
            "vcodec": vcodec,
            "acodec": acodec,
            "estimated_bytes": estimated_bytes,
            "subtitle_mode": resolved_sub_mode,
            "subtitle_langs": subtitle_langs,
            "proxy": proxy,
            "cookies": cookies,
            "headers": headers,
            "stage_callback": _on_stage,
            "output_stem": output_stem,
            "track_mode": resolved_track_mode,
            "progress_callback": ytdlp_progress_cb,
        }
        if time_frame is not None:
            dl_kwargs["time_frame"] = time_frame
        if split_chapters:
            dl_kwargs["split_chapters"] = True
        if playlist_position is not None:
            dl_kwargs["playlist_position"] = playlist_position
        if requires_playlist_items:
            dl_kwargs["requires_playlist_items"] = True
        if include_auto_subs is not None:
            dl_kwargs["include_auto_subs"] = bool(include_auto_subs)

        mux_res = await self.ytdlp_pipeline.download_and_mux(**dl_kwargs)
        if not mux_res.get("success"):
            raise _IngestPipelineError(
                mux_res.get("error_code", ErrorCode.TASK_FAILED),
                detail=str(mux_res.get("detail") or ""),
                log_tail=str(mux_res.get("log_tail") or ""),
            )

        raw_outputs = mux_res.get("output_paths") or [mux_res["output_path"]]
        thumb_bytes = await self.ytdlp_pipeline.download_thumbnail_bytes(thumbnail_url, proxy=proxy)
        upload_strategy = getattr(self.transfer_service, "uploader", None) or getattr(
            self.transfer_service, "upload_strategy", None
        )
        client = await utils.ensure_client_connected(self.shared_state)
        if upload_strategy is None or client is None:
            raise RuntimeError(ErrorCode.CONNECTION_FAILED)

        primary_output = raw_outputs[0]
        file_base = os.path.basename(primary_output)
        self._emit_progress(
            self._build_ingest_progress(
                task_id=task_id,
                strategy=chosen_strategy,
                stage="uploading",
                stage_progress=0,
                domain=domain,
                file_name=file_base,
                status="transferring",
                progress=60,
            )
        )

        _upload_cb = self._make_upload_progress_adapter(
            task_id=task_id,
            strategy=chosen_strategy,
            domain=domain,
            file_name=file_base,
            total_bytes=os.path.getsize(primary_output) if os.path.exists(primary_output) else 0,
        )

        await upload_strategy._upload_single_file(
            client,
            task_id,
            task_id,
            primary_output,
            folder_id,
            _upload_cb,
            is_new_task=True,
            external_thumb_bytes=thumb_bytes,
        )
        if _upload_cb.error_code:
            raise _IngestPipelineError(_upload_cb.error_code)
        for idx, extra_path in enumerate(raw_outputs[1:], start=2):
            sub_id = f"{task_id}_ch_{idx}"
            sub_now = time.time()
            extra_size = os.path.getsize(extra_path) if os.path.exists(extra_path) else 0
            await asyncio.to_thread(
                self.queue_repo.create_main_task,
                {
                    "task_id": sub_id,
                    "type": "upload",
                    "is_folder": False,
                    "status": "transferring",
                    "total_size": extra_size,
                    "created_at": sub_now,
                    "updated_at": sub_now,
                    "local_path": extra_path,
                    "remote_id": int(folder_id),
                },
            )
            await asyncio.to_thread(
                self.queue_repo.create_sub_tasks_bulk,
                [{
                    "sub_task_id": sub_id,
                    "main_task_id": sub_id,
                    "status": "transferring",
                    "local_path": extra_path,
                    "remote_id": int(folder_id),
                    "total_size": extra_size,
                    "file_hash": None,
                }],
            )
            extra_cb = self._make_upload_progress_adapter(
                task_id=task_id,
                strategy=chosen_strategy,
                domain=domain,
                file_name=os.path.basename(extra_path),
                total_bytes=extra_size,
            )
            await upload_strategy._upload_single_file(
                client,
                sub_id,
                sub_id,
                extra_path,
                folder_id,
                extra_cb,
                is_new_task=True,
                external_thumb_bytes=thumb_bytes,
            )
            if extra_cb.error_code:
                raise _IngestPipelineError(extra_cb.error_code)
            await asyncio.to_thread(self.queue_repo.complete_sub_task, sub_id, sub_id, time.time())

        file_hash = await asyncio.to_thread(lambda: (self.queue_repo.get_task(task_id) or {}).get("file_hash"))
        await asyncio.to_thread(
            self.queue_repo.add_ingest_history,
            normalized_url,
            file_hash,
            file_base,
            folder_id,
        )
        self.ytdlp_pipeline.cleanup_task_dir(task_id)

    async def enqueue_web_ingest(
        self,
        url: str,
        target_folder_id: Optional[int] = None,
        strategy: Optional[str] = None,
        format_id: str = "bestvideo+bestaudio/best",
        vcodec: str = "avc1",
        acodec: str = "mp4a",
        estimated_bytes: int = 0,
        subtitle_mode: Optional[str] = None,
        subtitle_langs: Optional[List[str]] = None,
        title: Optional[str] = None,
        thumbnail_url: Optional[str] = None,
        cookies: Optional[List[Dict[str, Any]]] = None,
        headers: Optional[Dict[str, str]] = None,
        allow_duplicate: bool = False,
        save_mode: str = "cloud",
        local_dir: Optional[str] = None,
        track_mode: str = "av",
        time_frame: Optional[Tuple[float, float]] = None,
        split_chapters: bool = False,
        playlist_position: Optional[int] = None,
        requires_playlist_items: bool = False,
        include_auto_subs: Optional[bool] = None,
        reuse_task_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Queue a web URL ingest job (cloud Strategy 1/2 or direct local download)."""
        classified = self.url_router.classify(url)
        target_url = classified.get("url") or str(url or "").strip()
        normalized_url = classified.get("normalized_url") or self.url_router.normalize_url(target_url)
        domain = (urlparse(target_url).hostname or "").lower()
        resolved_mode = "local" if str(save_mode or "cloud").lower() == "local" else "cloud"

        dest_info = await self._resolve_web_ingest_destination(
            target_url=target_url,
            resolved_mode=resolved_mode,
            target_folder_id=target_folder_id,
            local_dir=local_dir,
            allow_duplicate=allow_duplicate,
        )
        if not dest_info.get("success"):
            return dest_info
        folder_id: Optional[int] = dest_info["folder_id"]
        dest_dir: Optional[Path] = dest_info["dest_dir"]

        chosen_strategy = strategy or ("memory_stream" if classified.get("is_direct_file") else "ytdlp_mux")
        resolved_track_mode = str(track_mode or "av").strip().lower()
        if resolved_track_mode not in ("av", "audio", "video"):
            resolved_track_mode = "av"
        resolved_sub_mode = (
            "none"
            if resolved_track_mode != "av"
            else (subtitle_mode or str(self.settings_manager.get("defaultIngestSubtitleMode", "none") or "none"))
        )
        safe_title = self._sanitize_title(title or os.path.basename(urlparse(target_url).path) or "web_media")
        output_stem = self._build_output_stem(title) if title else None
        task_id = str(reuse_task_id) if reuse_task_id else f"ingest_{int(time.time() * 1000)}_{secrets.token_hex(4)}"
        remote_target_id = int(folder_id) if folder_id is not None else 0
        initial_local_path = (
            str(dest_dir / safe_title)
            if resolved_mode == "local" and dest_dir is not None
            else (f"stream://{task_id}" if chosen_strategy == "memory_stream" else safe_title)
        )

        # Persist only non-secret options (never raw cookies/headers) for crash recovery & retry.
        persisted_options: Dict[str, Any] = {
            "url": target_url,
            "target_folder_id": folder_id,
            "strategy": chosen_strategy,
            "format_id": format_id,
            "vcodec": vcodec,
            "acodec": acodec,
            "estimated_bytes": int(estimated_bytes or 0),
            "subtitle_mode": resolved_sub_mode,
            "subtitle_langs": list(subtitle_langs or []),
            "title": title or safe_title,
            "thumbnail_url": thumbnail_url,
            "save_mode": resolved_mode,
            "local_dir": str(dest_dir) if dest_dir is not None else local_dir,
            "track_mode": resolved_track_mode,
            "time_frame": list(time_frame) if time_frame else None,
            "split_chapters": bool(split_chapters),
            "playlist_position": playlist_position,
            "requires_playlist_items": bool(requires_playlist_items),
            "include_auto_subs": include_auto_subs,
        }
        file_details: IngestTaskFileDetails = {
            "source_url": target_url,
            "normalized_url": normalized_url,
            "source_domain": domain,
            "title": safe_title,
            "ingest_strategy": chosen_strategy,
            "save_mode": resolved_mode,
            "track_mode": resolved_track_mode,
            "split_chapters": bool(split_chapters),
            "ingest_options": persisted_options,
        }
        if time_frame and len(time_frame) == 2:
            file_details["time_frame"] = [float(time_frame[0]), float(time_frame[1])]

        existing_task = await asyncio.to_thread(self.queue_repo.get_task, task_id) if reuse_task_id else None
        if existing_task is not None:
            prior_details = await asyncio.to_thread(self.queue_repo.get_sub_task_file_details, task_id) or {}
            merged_details = {**prior_details, **file_details}
            await asyncio.to_thread(self.queue_repo.update_main_task_status, task_id, "transferring", time.time(), "")
            await asyncio.to_thread(self.queue_repo.update_sub_task_status, task_id, "transferring")
            await asyncio.to_thread(self.queue_repo.update_sub_task_details, task_id, merged_details)
        else:
            await self._persist_web_ingest_task(
                task_id=task_id,
                estimated_bytes=estimated_bytes,
                initial_local_path=initial_local_path,
                remote_target_id=remote_target_id,
                file_details=file_details,
            )

        async def _worker() -> None:
            proxy = str(self.settings_manager.get("ingestProxy", "") or "").strip()
            try:
                self._emit_progress(
                    self._build_ingest_progress(
                        task_id=task_id,
                        strategy=chosen_strategy,
                        save_mode=resolved_mode,
                        track_mode=resolved_track_mode,
                        stage="resolving",
                        stage_progress=0,
                        domain=domain,
                        file_name=safe_title,
                        status="transferring",
                        progress=0,
                    )
                )
                if chosen_strategy != "memory_stream" and (
                    not self.ytdlp_manager.is_ready() or not self.ytdlp_pipeline.get_ffmpeg_exe()
                ):
                    ensure_res = await self.ensure_ingest_tools()
                    if not ensure_res.get("success"):
                        raise RuntimeError(ensure_res.get("error_code", ErrorCode.COMPONENT_MISSING))

                saved_local_path = ""
                display_file_name = safe_title
                if resolved_mode == "local" and dest_dir is not None:
                    saved_local_path, display_file_name = await self._run_local_web_ingest(
                        task_id=task_id,
                        target_url=target_url,
                        domain=domain,
                        dest_dir=dest_dir,
                        chosen_strategy=chosen_strategy,
                        safe_title=safe_title,
                        output_stem=output_stem,
                        format_id=format_id,
                        vcodec=vcodec,
                        acodec=acodec,
                        estimated_bytes=estimated_bytes,
                        resolved_sub_mode=resolved_sub_mode,
                        subtitle_langs=subtitle_langs,
                        resolved_track_mode=resolved_track_mode,
                        proxy=proxy,
                        cookies=cookies,
                        headers=headers,
                        time_frame=time_frame,
                        split_chapters=split_chapters,
                        playlist_position=playlist_position,
                        requires_playlist_items=requires_playlist_items,
                        include_auto_subs=include_auto_subs,
                    )
                elif folder_id is not None:
                    await self._run_cloud_web_ingest(
                        task_id=task_id,
                        target_url=target_url,
                        normalized_url=normalized_url,
                        domain=domain,
                        folder_id=folder_id,
                        chosen_strategy=chosen_strategy,
                        safe_title=safe_title,
                        output_stem=output_stem,
                        format_id=format_id,
                        vcodec=vcodec,
                        acodec=acodec,
                        estimated_bytes=estimated_bytes,
                        resolved_sub_mode=resolved_sub_mode,
                        subtitle_langs=subtitle_langs,
                        resolved_track_mode=resolved_track_mode,
                        thumbnail_url=thumbnail_url,
                        proxy=proxy,
                        cookies=cookies,
                        headers=headers,
                        time_frame=time_frame,
                        split_chapters=split_chapters,
                        playlist_position=playlist_position,
                        requires_playlist_items=requires_playlist_items,
                        include_auto_subs=include_auto_subs,
                    )

                await self._drain_stage_updates()
                await asyncio.to_thread(self.queue_repo.complete_sub_task, task_id, task_id, time.time())
                self._emit_progress(
                    self._build_ingest_progress(
                        task_id=task_id,
                        strategy=chosen_strategy,
                        save_mode=resolved_mode,
                        track_mode=resolved_track_mode,
                        local_path=saved_local_path or None,
                        stage="completed",
                        stage_progress=100,
                        domain=domain,
                        file_name=display_file_name,
                        status="completed",
                        progress=100,
                    )
                )
                if resolved_mode == "cloud" and folder_id is not None:
                    self._emit_refresh(int(folder_id))
            except asyncio.CancelledError:
                if task_id in self._paused_task_ids:
                    self._paused_task_ids.discard(task_id)
                    await self._mark_task_paused(task_id, chosen_strategy, domain, safe_title)
                else:
                    if chosen_strategy == "memory_stream":
                        await self.stream_pipeline.discard_task_chunks(task_id)
                    self.ytdlp_pipeline.cleanup_task_dir(task_id)
                    await self._mark_task_cancelled(task_id, chosen_strategy, domain, safe_title)
                raise
            except Exception as exc:
                err_code = str(exc) if str(exc) else ErrorCode.TASK_FAILED
                log_tail = getattr(exc, "log_tail", "") or ""
                detail = getattr(exc, "detail", "") or ""
                if log_tail:
                    cur_details = await asyncio.to_thread(self.queue_repo.get_sub_task_file_details, task_id) or dict(file_details)
                    cur_details["last_log"] = log_tail
                    await asyncio.to_thread(self.queue_repo.update_sub_task_details, task_id, cur_details)
                await asyncio.to_thread(
                    self.queue_repo.update_main_task_status, task_id, "failed", time.time(), err_code
                )
                await asyncio.to_thread(self.queue_repo.update_sub_task_status, task_id, "failed")
                # Keep partial files for yt-dlp failures so user can resume/retry without losing progress.
                if chosen_strategy == "memory_stream":
                    self.ytdlp_pipeline.cleanup_task_dir(task_id)
                self._emit_progress(
                    self._build_ingest_progress(
                        task_id=task_id,
                        strategy=chosen_strategy,
                        stage="failed",
                        stage_progress=0,
                        domain=domain,
                        file_name=safe_title,
                        status="failed",
                        progress=0,
                        error_code=err_code,
                        error_detail=detail,
                        last_log=log_tail,
                        log_available=bool(log_tail),
                    )
                )
            finally:
                await self._drain_stage_updates()
                self._paused_task_ids.discard(task_id)
                self._active_ingest_tasks.pop(task_id, None)

        bg = (
            self.shared_state.create_background_task(_worker())
            if hasattr(self.shared_state, "create_background_task")
            else asyncio.create_task(_worker())
        )
        if bg is not None:
            self._active_ingest_tasks[task_id] = bg
        return {
            "success": True,
            "task_id": task_id,
            "strategy": chosen_strategy,
            "save_mode": resolved_mode,
            "target_folder_id": int(folder_id) if folder_id is not None else None,
            "local_dir": str(dest_dir) if dest_dir is not None else None,
        }

    async def enqueue_mse_mux_ingest(
        self,
        session: MseCaptureSession,
        *,
        target_folder_id: Optional[int] = None,
        title: Optional[str] = None,
        save_mode: str = "cloud",
        local_dir: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Losslessly mux captured non-DRM MSE track buffers and save locally or upload to TDrive."""
        if session is None or session.drm_aborted:
            return {"success": False, "error_code": ErrorCode.INGEST_DRM_UNSUPPORTED}

        session.active = False
        stats = session.get_stats()
        if int(stats.get("total_bytes") or 0) <= 0:
            session.cleanup()
            return {"success": False, "error_code": ErrorCode.INGEST_PARSE_FAILED}

        resolved_mode = "local" if str(save_mode or "cloud").strip().lower() == "local" else "cloud"
        page_url = str(session.page_url or "https://localhost/")
        domain = (urlparse(page_url).hostname or "").lower() or "web"
        dest_res = await self._resolve_web_ingest_destination(
            target_url=page_url,
            resolved_mode=resolved_mode,
            target_folder_id=target_folder_id,
            local_dir=local_dir,
            allow_duplicate=True,
        )
        if not dest_res.get("success"):
            session.cleanup()
            return dest_res

        folder_id: Optional[int] = dest_res["folder_id"]
        dest_dir: Optional[Path] = dest_res["dest_dir"]
        safe_title = self._sanitize_title(title or session.title or "captured_stream")
        task_id = f"ingest_{int(time.time() * 1000)}_{secrets.token_hex(4)}"
        est_bytes = int(stats["total_bytes"])
        initial_local_path = str(dest_dir / safe_title) if resolved_mode == "local" and dest_dir else safe_title
        file_details: IngestTaskFileDetails = {
            "source_url": page_url,
            "normalized_url": self.url_router.normalize_url(page_url),
            "source_domain": domain,
            "title": safe_title,
            "ingest_strategy": "mse_capture",
            "save_mode": resolved_mode,
        }
        await self._persist_web_ingest_task(
            task_id=task_id,
            estimated_bytes=est_bytes,
            initial_local_path=initial_local_path,
            remote_target_id=int(folder_id) if folder_id is not None else 0,
            file_details=file_details,
        )

        async def _mse_worker() -> None:
            try:
                self._schedule_stage_update(task_id, "muxing")
                self._emit_progress(
                    self._build_ingest_progress(
                        task_id=task_id,
                        strategy="mse_capture",
                        save_mode=resolved_mode,
                        stage="muxing",
                        stage_progress=35,
                        domain=domain,
                        file_name=safe_title,
                        status="transferring",
                        progress=35,
                        downloaded_bytes=est_bytes,
                        total_bytes=est_bytes,
                    )
                )
                if not self.ytdlp_pipeline.get_ffmpeg_exe():
                    ensure_res = await self.ensure_ingest_tools()
                    if not ensure_res.get("success") and not self.ytdlp_pipeline.get_ffmpeg_exe():
                        raise RuntimeError(ensure_res.get("error_code", ErrorCode.COMPONENT_MISSING))

                mux_res = await mux_mse_session(session, self.ytdlp_pipeline, output_stem=safe_title)
                if not mux_res.get("success"):
                    raise _IngestPipelineError(
                        str(mux_res.get("error_code") or ErrorCode.TASK_FAILED),
                        detail=str(mux_res.get("detail") or ""),
                    )

                muxed_path = Path(mux_res["output_path"])
                saved_local_path = ""
                display_name = muxed_path.name
                if resolved_mode == "local" and dest_dir is not None:
                    target_local = self._unique_local_path(dest_dir, muxed_path.name)
                    shutil.move(str(muxed_path), str(target_local))
                    saved_local_path = str(target_local)
                    display_name = target_local.name
                elif folder_id is not None:
                    upload_strategy = getattr(self.transfer_service, "uploader", None) or getattr(
                        self.transfer_service, "upload_strategy", None
                    )
                    client = await utils.ensure_client_connected(self.shared_state)
                    if upload_strategy is None or client is None:
                        raise RuntimeError(ErrorCode.CONNECTION_FAILED)
                    self._schedule_stage_update(task_id, "uploading")

                    _upload_cb = self._make_upload_progress_adapter(
                        task_id=task_id,
                        strategy="mse_capture",
                        domain=domain,
                        file_name=display_name,
                        total_bytes=muxed_path.stat().st_size if muxed_path.exists() else 0,
                    )

                    await upload_strategy._upload_single_file(
                        client,
                        task_id,
                        task_id,
                        str(muxed_path),
                        int(folder_id),
                        _upload_cb,
                        is_new_task=True,
                    )
                    if _upload_cb.error_code:
                        raise _IngestPipelineError(_upload_cb.error_code)

                await self._drain_stage_updates()
                await asyncio.to_thread(self.queue_repo.complete_sub_task, task_id, task_id, time.time())
                self._emit_progress(
                    self._build_ingest_progress(
                        task_id=task_id,
                        strategy="mse_capture",
                        save_mode=resolved_mode,
                        local_path=saved_local_path or None,
                        stage="completed",
                        stage_progress=100,
                        domain=domain,
                        file_name=display_name,
                        status="completed",
                        progress=100,
                    )
                )
                if resolved_mode == "cloud" and folder_id is not None:
                    self._emit_refresh(int(folder_id))
            except asyncio.CancelledError:
                await self._mark_task_cancelled(task_id, "mse_capture", domain, safe_title)
                raise
            except Exception as exc:
                err_code = str(getattr(exc, "error_code", "") or str(exc) or ErrorCode.TASK_FAILED)
                detail = str(getattr(exc, "detail", "") or "")
                await self._mark_task_terminal(
                    task_id,
                    "failed",
                    "mse_capture",
                    domain,
                    safe_title,
                    error_msg=err_code,
                    error_code=err_code,
                    error_detail=detail,
                )
            finally:
                await self._drain_stage_updates()
                session.cleanup()
                self._active_ingest_tasks.pop(task_id, None)

        bg = (
            self.shared_state.create_background_task(_mse_worker())
            if hasattr(self.shared_state, "create_background_task")
            else asyncio.create_task(_mse_worker())
        )
        if bg is not None:
            self._active_ingest_tasks[task_id] = bg
        return {
            "success": True,
            "task_id": task_id,
            "strategy": "mse_capture",
            "save_mode": resolved_mode,
            "target_folder_id": int(folder_id) if folder_id is not None else None,
            "local_dir": str(dest_dir) if dest_dir is not None else None,
        }

    async def enqueue_telegram_ingest(
        self,
        items: List[Dict[str, Any]],
        target_folder_id: Optional[int] = None,
        mode: str = "forward",
    ) -> Dict[str, Any]:
        """Ingest selected Telegram messages via zero-traffic forwarding or encrypted fallback."""
        if not items:
            return {"success": False, "error_code": ErrorCode.INVALID_OPERATION}
        folder_id = target_folder_id if target_folder_id is not None else await asyncio.to_thread(
            self.resolve_default_target_folder_id
        )
        if folder_id is None:
            return {"success": False, "error_code": ErrorCode.INITIALIZATION_FAILED}

        client = await utils.ensure_client_connected(self.shared_state)
        if client is None:
            return {"success": False, "error_code": ErrorCode.CONNECTION_FAILED}

        self.settings_manager.set("lastIngestFolderId", int(folder_id))
        strategy = "tg_encrypted" if mode == "encrypted" else "tg_forward"
        task_id = f"tg_ingest_{int(time.time() * 1000)}_{secrets.token_hex(3)}"
        now = time.time()
        display_name = str(items[0].get("file_name") or items[0].get("text") or f"Telegram ({len(items)})")[:80]

        await asyncio.to_thread(
            self.queue_repo.create_main_task,
            {
                "task_id": task_id,
                "type": "web_ingest",
                "is_folder": False,
                "status": "transferring",
                "total_size": sum(int(i.get("file_size") or 0) for i in items),
                "created_at": now,
                "updated_at": now,
                "local_path": display_name,
                "remote_id": int(folder_id),
            },
        )
        await asyncio.to_thread(
            self.queue_repo.create_sub_tasks_bulk,
            [{
                "sub_task_id": task_id,
                "main_task_id": task_id,
                "status": "transferring",
                "local_path": display_name,
                "remote_id": int(folder_id),
                "total_size": sum(int(i.get("file_size") or 0) for i in items),
                "file_hash": None,
                "file_details": {
                    "source_domain": "t.me",
                    "ingest_strategy": strategy,
                    "title": display_name,
                },
            }],
        )

        async def _encrypt_fallback(_client, msg, meta):
            upload_strategy = getattr(self.transfer_service, "uploader", None) or getattr(
                self.transfer_service, "upload_strategy", None
            )
            if upload_strategy is None:
                return {"success": False, "error_code": ErrorCode.TASK_FAILED}
            tmp_dir = self.ytdlp_pipeline.resolve_temp_root() / f"{task_id}_{msg.id}"
            tmp_dir.mkdir(parents=True, exist_ok=True)
            sub_id = f"{task_id}_enc_{msg.id}"
            try:
                out_path = str(tmp_dir / (meta.get("file_name") or f"tg_{msg.id}"))
                await _client.download_media(msg, file=out_path)
                sub_now = time.time()
                await asyncio.to_thread(
                    self.queue_repo.create_main_task,
                    {
                        "task_id": sub_id,
                        "type": "upload",
                        "is_folder": False,
                        "status": "transferring",
                        "total_size": os.path.getsize(out_path) if os.path.exists(out_path) else 0,
                        "created_at": sub_now,
                        "updated_at": sub_now,
                        "local_path": out_path,
                        "remote_id": int(folder_id),
                    },
                )
                await asyncio.to_thread(
                    self.queue_repo.create_sub_tasks_bulk,
                    [{
                        "sub_task_id": sub_id,
                        "main_task_id": sub_id,
                        "status": "transferring",
                        "local_path": out_path,
                        "remote_id": int(folder_id),
                        "total_size": os.path.getsize(out_path) if os.path.exists(out_path) else 0,
                        "file_hash": None,
                    }],
                )
                fallback_cb = self._make_upload_progress_adapter(
                    task_id=task_id,
                    strategy="tg_encrypted",
                    domain="t.me",
                    file_name=meta.get("file_name") or f"tg_{msg.id}",
                    total_bytes=os.path.getsize(out_path) if os.path.exists(out_path) else 0,
                    base_pct=0,
                    span_pct=99,
                )
                await upload_strategy._upload_single_file(
                    _client, sub_id, sub_id, out_path, int(folder_id), fallback_cb, is_new_task=True
                )
                if fallback_cb.error_code:
                    return {"success": False, "error_code": fallback_cb.error_code}
                await asyncio.to_thread(self.queue_repo.complete_sub_task, sub_id, sub_id, time.time())
                return {"success": True, "encrypted": True}
            finally:
                import shutil
                shutil.rmtree(tmp_dir, ignore_errors=True)

        async def _tg_worker() -> None:
            results = []
            try:
                total = len(items)
                for idx, item in enumerate(items):
                    src_chat_id = int(item["chat_id"])
                    src_msg_id = int(item["msg_id"])
                    fname = item.get("file_name")
                    if mode == "encrypted":
                        msgs = await client.get_messages(src_chat_id, ids=src_msg_id)
                        msg = msgs[0] if isinstance(msgs, (list, tuple)) and msgs else msgs
                        res = await _encrypt_fallback(client, msg, {"file_name": fname}) if msg else {
                            "success": False,
                            "error_code": ErrorCode.INGEST_SOURCE_UNAVAILABLE,
                        }
                    else:
                        res = await self.forward_service.ingest_telegram_message(
                            client,
                            src_chat_id=src_chat_id,
                            src_msg_id=src_msg_id,
                            target_folder_id=int(folder_id),
                            file_name=fname,
                            fallback_encrypt_cb=_encrypt_fallback,
                        )
                    results.append(res)
                    pct = int(((idx + 1) / total) * 100)
                    self._emit_progress({
                        "task_id": task_id,
                        "type": "web_ingest",
                        "task_type": "web_ingest",
                        "ingest_strategy": strategy,
                        "stage": "forwarding" if mode != "encrypted" else "uploading",
                        "stage_progress": pct,
                        "source_domain": "t.me",
                        "file_name": display_name,
                        "status": "transferring",
                        "progress": pct if idx + 1 < total else min(pct, 99),
                    })

                failed_results = [r for r in results if not (isinstance(r, dict) and r.get("success"))]
                if results and len(failed_results) == len(results):
                    first_err = failed_results[0].get("error_code") if isinstance(failed_results[0], dict) else None
                    raise _IngestPipelineError(first_err or ErrorCode.TASK_FAILED)

                if self.forward_metadata_manager_sync_needed() and getattr(self.shared_state, "forward_metadata_manager", None):
                    try:
                        await self.shared_state.forward_metadata_manager.sync_db_to_cloud(
                            client, self.shared_state.group_id, self.shared_state.api_id
                        )
                    except Exception as sync_exc:
                        logger.debug("Deferred forward_db sync skipped: %s", sync_exc)

                await asyncio.to_thread(self.queue_repo.complete_sub_task, task_id, task_id, time.time())
                if failed_results:
                    cur_details = await asyncio.to_thread(self.queue_repo.get_sub_task_file_details, task_id) or {}
                    cur_details["failed_count"] = len(failed_results)
                    await asyncio.to_thread(self.queue_repo.update_sub_task_details, task_id, cur_details)
                self._emit_progress({
                    "task_id": task_id,
                    "type": "web_ingest",
                    "task_type": "web_ingest",
                    "ingest_strategy": strategy,
                    "stage": "completed",
                    "stage_progress": 100,
                    "source_domain": "t.me",
                    "file_name": display_name,
                    "status": "completed",
                    "progress": 100,
                    "failed_count": len(failed_results),
                })
                self._emit_refresh(int(folder_id))
            except asyncio.CancelledError:
                await self._mark_task_cancelled(task_id, strategy, "t.me", display_name)
                raise
            except Exception as exc:
                err_code = str(getattr(exc, "error_code", "") or ErrorCode.TASK_FAILED)
                await asyncio.to_thread(
                    self.queue_repo.update_main_task_status, task_id, "failed", time.time(), err_code
                )
                await asyncio.to_thread(self.queue_repo.update_sub_task_status, task_id, "failed")
                self._emit_progress(
                    self._build_ingest_progress(
                        task_id=task_id,
                        strategy=strategy,
                        stage="failed",
                        stage_progress=0,
                        domain="t.me",
                        file_name=display_name,
                        status="failed",
                        progress=0,
                        error_code=err_code,
                    )
                )
            finally:
                self._active_ingest_tasks.pop(task_id, None)

        bg = self.shared_state.create_background_task(_tg_worker()) if hasattr(self.shared_state, "create_background_task") else asyncio.create_task(_tg_worker())
        if bg is not None:
            self._active_ingest_tasks[task_id] = bg
        return {"success": True, "task_id": task_id, "strategy": strategy, "target_folder_id": int(folder_id)}

    def forward_metadata_manager_sync_needed(self) -> bool:
        sync_mgr = getattr(self.forward_db, "sync_manager", None)
        return bool(sync_mgr is not None and hasattr(sync_mgr, "has_pending_changes") and sync_mgr.has_pending_changes())

    def startup_cleanup(self) -> Dict[str, int]:
        """Clean stale ephemeral cookies, unused old yt-dlp versions, and non-recoverable temp dirs."""
        cookies_removed = sweep_stale_cookie_files()
        versions_removed = self.ytdlp_manager.cleanup_unused_versions()
        preserve_ids = {item["task_id"] for item in self.get_recoverable_ingest_tasks()}
        temp_removed = self.ytdlp_pipeline.sweep_orphan_temp_dirs(preserve_task_ids=preserve_ids)
        return {
            "cookies_removed": cookies_removed,
            "versions_removed": versions_removed,
            "temp_dirs_removed": temp_removed,
        }

    def resolve_default_target_folder_id(self) -> Optional[int]:
        """Resolve lastIngestFolderId dynamically, falling back to main_db root 'TDrive' folder."""
        candidate = self.settings_manager.get("lastIngestFolderId", None)
        with self.main_db.locked_connection() as conn:
            cursor = conn.cursor()
            if candidate is not None:
                cursor.execute("SELECT id FROM folders WHERE id = ?", (int(candidate),))
                row = cursor.fetchone()
                if row:
                    return int(row["id"])
            cursor.execute("SELECT id FROM folders WHERE parent_id IS NULL AND name = 'TDrive' LIMIT 1")
            root_row = cursor.fetchone()
            return int(root_row["id"]) if root_row else None

    def check_duplicate_url(self, url: str) -> Optional[Dict[str, Any]]:
        """Check ingest_history and confirm whether the previously ingested file still exists in main_db."""
        normalized = self.url_router.normalize_url(url)
        entries = self.queue_repo.find_ingest_history_by_url(normalized)
        for entry in entries:
            fhash = entry.get("file_hash")
            if fhash and self.file_repo.find_file_by_hash(fhash) is not None:
                return {
                    "normalized_url": normalized,
                    "file_hash": fhash,
                    "file_name": entry["file_name"],
                    "target_folder_id": entry["target_folder_id"],
                    "created_at": entry["created_at"],
                }
        return None

    async def parse_url(
        self,
        url: str,
        cookies: Optional[List[Dict[str, Any]]] = None,
        headers: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        """Analyze a URL and propose Strategy 1 (ytdlp_mux) or Strategy 2 (memory_stream)."""
        classified = self.url_router.classify(url)
        if classified["route"] == "telegram":
            return {"success": True, **classified}
        if classified["route"] == "search":
            return {"success": False, "error_code": ErrorCode.INGEST_PARSE_FAILED, **classified}

        proxy = str(self.settings_manager.get("ingestProxy", "") or "").strip()
        duplicate = await asyncio.to_thread(self.check_duplicate_url, classified["url"])
        default_folder_id = await asyncio.to_thread(self.resolve_default_target_folder_id)

        if classified.get("is_direct_file"):
            pre = await self.stream_pipeline.preflight(
                classified["url"], headers=headers, cookies=cookies, proxy=proxy
            )
            if pre.get("eligible"):
                return {
                    "success": True,
                    "strategy": "memory_stream",
                    "url": classified["url"],
                    "normalized_url": classified["normalized_url"],
                    "content_length": pre["content_length"],
                    "duplicate": duplicate,
                    "default_folder_id": default_folder_id,
                }

        needs_ffmpeg = self.vendor_manager is not None and not self.vendor_manager.is_installed("ffmpeg")
        if not self.ytdlp_manager.is_ready() or needs_ffmpeg:
            ensure_res = await self.ensure_ingest_tools()
            if not self.ytdlp_manager.is_ready():
                return {
                    "success": False,
                    "error_code": ensure_res.get("error_code", ErrorCode.COMPONENT_MISSING),
                    "url": classified["url"],
                    "missing_tools": ensure_res.get("missing_tools", []),
                    "fallback_web": True,
                }

        meta = await self.ytdlp_pipeline.parse_metadata(
            classified["url"], proxy=proxy, cookies=cookies, headers=headers
        )
        if not meta.get("success"):
            return {
                "success": False,
                "error_code": meta.get("error_code", ErrorCode.INGEST_PARSE_FAILED),
                "url": classified["url"],
                "fallback_web": True,
            }

        strategy = "sniffed_hls" if classified.get("is_stream_manifest") else "ytdlp_mux"
        return {
            "success": True,
            "strategy": strategy,
            "url": classified["url"],
            "normalized_url": classified["normalized_url"],
            "duplicate": duplicate,
            "default_folder_id": default_folder_id,
            **meta,
        }
