"""Ingest task persistence, tool management, progress builders, and recovery helpers."""

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Set, Tuple, Union

from core_app.application.ingest.contracts import IngestProgressEvent
from core_app.application.ingest.ephemeral_cookies import sweep_stale_cookie_files
from core_app.core.errors import ErrorCode

if TYPE_CHECKING:
    from core_app.application.ingest.stream_ingest import StreamIngestPipeline
    from core_app.application.ingest.url_router import IngestUrlRouter
    from core_app.application.ingest.ytdlp_ingest import YtDlpIngestPipeline
    from core_app.application.ingest.ytdlp_manager import YtDlpManager
    from core_app.core.settings_manager import SettingsManager
    from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository
    from core_app.infrastructure.database.transfer_db.queue_repository import QueueRepository

logger = logging.getLogger(__name__)


class IngestTaskRegistryMixin:
    """Mixin managing ingest task lifecycle, tools status, cancellation, and crash recovery."""

    if TYPE_CHECKING:
        vendor_manager: Any
        ytdlp_manager: YtDlpManager
        ytdlp_pipeline: YtDlpIngestPipeline
        stream_pipeline: StreamIngestPipeline
        settings_manager: SettingsManager
        url_router: IngestUrlRouter
        queue_repo: QueueRepository
        file_repo: FileRepository
        main_db: Any
        forward_db: Any
        _tools_ensure_lock: asyncio.Lock
        _active_ingest_tasks: Dict[str, asyncio.Task[Any]]
        _paused_task_ids: Set[str]
        _stage_update_tasks: Set[asyncio.Task[Any]]

        def _emit_progress(self, payload: Union[Dict[str, Any], IngestProgressEvent]) -> None: ...

        async def enqueue_telegram_ingest(
            self,
            items: List[Dict[str, Any]],
            target_folder_id: Optional[int] = None,
            mode: str = "forward",
            local_dir: Optional[str] = None,
            reuse_task_id: Optional[str] = None,
        ) -> Dict[str, Any]: ...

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
        ) -> Dict[str, Any]: ...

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
        details = await asyncio.to_thread(self.queue_repo.get_sub_task_file_details, task_id) or {}
        save_mode = str(details.get("save_mode") or "cloud")
        strategy = str(details.get("ingest_strategy") or "")
        task = self._active_ingest_tasks.pop(str(task_id), None)
        if task is not None and not task.done():
            task.cancel()
        else:
            # A paused or failed Strategy 2 task keeps its uploaded chunks; a real cancel must release them.
            if strategy == "memory_stream":
                await self.stream_pipeline.discard_task_chunks(task_id)
            self._cleanup_tg_local_part_files(task_id, details)
        await asyncio.to_thread(self.queue_repo.update_main_task_status, task_id, "cancelled", time.time(), "")
        await asyncio.to_thread(self.queue_repo.update_sub_task_status, task_id, "cancelled")
        self.ytdlp_pipeline.cleanup_task_dir(task_id)
        payload: Dict[str, Any] = {
            "task_id": task_id,
            "type": "web_ingest",
            "task_type": "web_ingest",
            "save_mode": save_mode,
            "status": "cancelled",
            "stage": "cancelled",
            "stage_progress": 0,
            "progress": 0,
        }
        if strategy:
            payload["ingest_strategy"] = strategy
        self._emit_progress(payload)
        return {"success": True, "task_id": task_id}

    @staticmethod
    def _cleanup_tg_local_part_files(task_id: str, details: Optional[Dict[str, Any]]) -> None:
        """Delete staged .part files created for a cancelled tg_local download task."""
        if not isinstance(details, dict):
            return
        opts = details.get("tg_ingest_options") or {}
        local_dir = str(opts.get("local_dir") or "").strip()
        if not local_dir:
            return
        from pathlib import Path

        dest = Path(local_dir)
        if not dest.is_dir():
            return
        prefix = f".tdrive_{task_id}_"
        for entry in list(dest.iterdir()):
            if entry.is_file() and entry.name.startswith(prefix) and entry.name.endswith(".part"):
                try:
                    entry.unlink(missing_ok=True)
                except OSError:
                    pass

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
        save_mode: Optional[str] = None,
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
                save_mode=save_mode,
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

    async def _mark_task_cancelled(
        self,
        task_id: str,
        strategy: str,
        domain: str,
        file_name: str,
        *,
        save_mode: Optional[str] = None,
    ) -> None:
        """Persist terminal cancelled state to DB and notify listeners safely."""
        await self._mark_task_terminal(task_id, "cancelled", strategy, domain, file_name, save_mode=save_mode)

    async def _mark_task_paused(
        self,
        task_id: str,
        strategy: str,
        domain: str,
        file_name: str,
        *,
        save_mode: Optional[str] = None,
    ) -> None:
        """Persist paused state while preserving partial temp files for later resume."""
        await self._mark_task_terminal(task_id, "paused", strategy, domain, file_name, save_mode=save_mode)

    def is_ingest_task(self, task_id: str) -> bool:
        """Return True if task_id belongs to an active or persisted web_ingest or tg_ingest job."""
        tid = str(task_id or "").strip()
        if not tid:
            return False
        if tid in self._active_ingest_tasks or tid.startswith(("ingest_", "tg_ingest_")):
            return True
        task = self.queue_repo.get_task(tid)
        return bool(task and task.get("type") == "web_ingest")

    async def pause_ingest_task(self, task_id: str) -> Dict[str, Any]:
        """Pause a running ingest task while retaining .part files for lossless yt-dlp/TG resume."""
        tid = str(task_id or "").strip()
        if not tid:
            return {"success": False, "error_code": ErrorCode.INVALID_OPERATION}
        details = await asyncio.to_thread(self.queue_repo.get_sub_task_file_details, tid) or {}
        save_mode = str(details.get("save_mode") or "cloud")
        strategy = str(details.get("ingest_strategy") or "")
        task = self._active_ingest_tasks.get(tid)
        if task is not None and not task.done():
            self._paused_task_ids.add(tid)
            task.cancel()
        else:
            await asyncio.to_thread(self.queue_repo.update_main_task_status, tid, "paused", time.time(), "")
            await asyncio.to_thread(self.queue_repo.update_sub_task_status, tid, "paused")
        payload: Dict[str, Any] = {
            "task_id": tid,
            "type": "web_ingest",
            "task_type": "web_ingest",
            "save_mode": save_mode,
            "status": "paused",
            "stage": "paused",
            "stage_progress": 0,
        }
        if strategy:
            payload["ingest_strategy"] = strategy
        self._emit_progress(payload)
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
        """List paused, failed, or interrupted web_ingest / tg_ingest tasks holding persisted resume options."""
        all_tasks = self.queue_repo.get_all_tasks() or {}
        combined: Dict[str, Dict[str, Any]] = {}
        combined.update(all_tasks.get("uploads") or {})
        combined.update(all_tasks.get("downloads") or {})
        recoverable: List[Dict[str, Any]] = []
        for tid, task in combined.items():
            if task.get("type") != "web_ingest":
                continue
            status = str(task.get("status") or "").lower()
            if status not in ("paused", "failed", "transferring", "queued"):
                continue
            details = self.queue_repo.get_sub_task_file_details(tid) or task.get("file_details") or {}
            if not isinstance(details, dict):
                continue
            web_opts = details.get("ingest_options")
            tg_opts = details.get("tg_ingest_options")
            if isinstance(web_opts, dict) and web_opts.get("url"):
                recoverable.append({"task_id": tid, "status": status, "kind": "web", "options": dict(web_opts)})
            elif isinstance(tg_opts, dict) and tg_opts.get("items"):
                recoverable.append({"task_id": tid, "status": status, "kind": "telegram", "options": dict(tg_opts)})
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
        if not isinstance(details, dict):
            details = {}

        tg_opts = details.get("tg_ingest_options")
        if isinstance(tg_opts, dict) and tg_opts.get("items"):
            return await self.enqueue_telegram_ingest(
                items=list(tg_opts.get("items") or []),
                target_folder_id=tg_opts.get("target_folder_id"),
                mode=str(tg_opts.get("mode") or "forward"),
                local_dir=tg_opts.get("local_dir"),
                reuse_task_id=tid,
            )

        opts = details.get("ingest_options")
        if not isinstance(opts, dict) or not opts.get("url"):
            # Emit failed progress so a UI that optimistically switched to 'queued' never hangs.
            await self._mark_task_terminal(
                tid,
                "failed",
                str(details.get("ingest_strategy") or "ytdlp_mux"),
                str(details.get("source_domain") or ""),
                str(details.get("title") or tid),
                save_mode=str(details.get("save_mode") or "cloud"),
                error_msg=ErrorCode.PATH_NOT_FOUND,
                error_code=ErrorCode.PATH_NOT_FOUND,
            )
            return {"success": False, "error_code": ErrorCode.PATH_NOT_FOUND}

        url = str(opts.get("url") or "")
        cookies = None
        headers = None
        provider = getattr(self, "_request_context_provider", None)
        if callable(provider):
            try:
                ctx = provider(url)
                if isinstance(ctx, tuple) and len(ctx) == 2:
                    cookies, headers = ctx
            except Exception as exc:
                logger.debug("Live request context lookup skipped on retry for %s: %s", tid, exc)

        tf = opts.get("time_frame")
        return await self.enqueue_web_ingest(
            url=url,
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
            cookies=cookies,
            headers=headers,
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

    def forward_metadata_manager_sync_needed(self) -> bool:
        """Return True if forward_db has unsynced local mutations."""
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
