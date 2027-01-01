"""MSE capture muxing and upload coordinator mixin for IngestService."""

import asyncio
import inspect
import secrets
import shutil
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Dict, Optional, Union
from urllib.parse import urlparse

from core_app.application.ingest.contracts import IngestProgressEvent, IngestTaskFileDetails
from core_app.application.ingest.mse_capture import MseCaptureSession
from core_app.core import utils
from core_app.core.errors import ErrorCode

if TYPE_CHECKING:
    from core_app.application.ingest.url_router import IngestUrlRouter
    from core_app.application.ingest.ytdlp_ingest import YtDlpIngestPipeline
    from core_app.infrastructure.database.transfer_db.queue_repository import QueueRepository


def _facade():
    from core_app.application.ingest import ingest_service

    return ingest_service


async def _cleanup_mse_session(session: MseCaptureSession) -> None:
    """Await async MSE session cleanup when supported, falling back to sync cleanup."""
    acleanup_fn = getattr(session, "acleanup", None)
    if inspect.iscoroutinefunction(acleanup_fn):
        await acleanup_fn()
    else:
        session.cleanup()


class MseMuxRunnerMixin:
    """Mixin orchestrating MSE captured-buffer muxing and local/cloud persistence."""

    if TYPE_CHECKING:
        shared_state: Any
        transfer_service: Any
        url_router: IngestUrlRouter
        ytdlp_pipeline: YtDlpIngestPipeline
        queue_repo: QueueRepository
        _active_ingest_tasks: Dict[str, asyncio.Task[Any]]

        @staticmethod
        def _sanitize_title(raw_title: Optional[str], fallback: str = "media") -> str: ...
        @staticmethod
        def _unique_local_path(dest_dir: Path, filename: str) -> Path: ...
        def _emit_progress(self, payload: Union[Dict[str, Any], IngestProgressEvent]) -> None: ...
        def _emit_refresh(self, folder_id: Optional[int]) -> None: ...
        def _schedule_stage_update(self, task_id: str, stage: str) -> None: ...
        async def _drain_stage_updates(self) -> None: ...

        async def _resolve_web_ingest_destination(
            self,
            *,
            target_url: str,
            resolved_mode: str,
            target_folder_id: Optional[int],
            local_dir: Optional[str],
            allow_duplicate: bool,
        ) -> Dict[str, Any]: ...

        async def _persist_web_ingest_task(
            self,
            *,
            task_id: str,
            estimated_bytes: int,
            initial_local_path: str,
            remote_target_id: int,
            file_details: IngestTaskFileDetails,
        ) -> None: ...

        async def ensure_ingest_tools(
            self,
            *,
            force_update_ytdlp: bool = False,
            progress_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
        ) -> Dict[str, Any]: ...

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
        ) -> Any: ...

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
        ) -> None: ...

        async def _mark_task_cancelled(
            self,
            task_id: str,
            strategy: str,
            domain: str,
            file_name: str,
            *,
            save_mode: Optional[str] = None,
        ) -> None: ...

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
        ) -> IngestProgressEvent: ...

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
        mod = _facade()
        if session is None or session.drm_aborted:
            return {"success": False, "error_code": ErrorCode.INGEST_DRM_UNSUPPORTED}

        session.active = False
        flush_fn = getattr(session, "flush_pending_writes", None)
        if inspect.iscoroutinefunction(flush_fn):
            await flush_fn()
        stats = session.get_stats()
        if int(stats.get("total_bytes") or 0) <= 0:
            await _cleanup_mse_session(session)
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
            await _cleanup_mse_session(session)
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

                mux_res = await mod.mux_mse_session(session, self.ytdlp_pipeline, output_stem=safe_title)
                if not mux_res.get("success"):
                    raise mod._IngestPipelineError(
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
                        raise mod._IngestPipelineError(_upload_cb.error_code)
                    finalize_fn = getattr(upload_strategy, "_finalize_thumbnails", None)
                    if callable(finalize_fn):
                        finalize_res = finalize_fn(client, task_id)
                        if inspect.isawaitable(finalize_res):
                            await finalize_res

                if resolved_mode == "local" and saved_local_path:
                    actual_size = Path(saved_local_path).stat().st_size if Path(saved_local_path).exists() else 0
                    await asyncio.to_thread(
                        self.queue_repo.update_task_local_path,
                        task_id,
                        saved_local_path,
                        actual_size if actual_size >= 0 else None,
                    )
                    watcher = getattr(self.transfer_service, "watcher", None)
                    if watcher is not None and callable(getattr(watcher, "add_watch", None)):
                        watcher.add_watch(task_id, saved_local_path, "local")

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
                await self._mark_task_cancelled(
                    task_id, "mse_capture", domain, safe_title, save_mode=resolved_mode
                )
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
                    save_mode=resolved_mode,
                    error_msg=err_code,
                    error_code=err_code,
                    error_detail=detail,
                )
            finally:
                await self._drain_stage_updates()
                await _cleanup_mse_session(session)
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
