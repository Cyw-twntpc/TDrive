"""Web URL parsing, local download, and cloud upload runners for IngestService."""

import asyncio
import inspect
import logging
import os
import secrets
import shutil
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Set, Tuple, Union
from urllib.parse import urlparse

from core_app.application.ingest.contracts import IngestProgressEvent, IngestTaskFileDetails
from core_app.core import utils
from core_app.core.errors import ErrorCode

if TYPE_CHECKING:
    from core_app.application.ingest.stream_ingest import StreamIngestPipeline
    from core_app.application.ingest.url_router import IngestUrlRouter
    from core_app.application.ingest.ytdlp_ingest import YtDlpIngestPipeline
    from core_app.application.ingest.ytdlp_manager import YtDlpManager
    from core_app.core.settings_manager import SettingsManager
    from core_app.infrastructure.database.transfer_db.queue_repository import QueueRepository

logger = logging.getLogger(__name__)


def _facade():
    from core_app.application.ingest import ingest_service

    return ingest_service


class WebIngestRunnerMixin:
    """Mixin implementing Strategy 1/2 URL parsing and local/cloud web ingest jobs."""

    if TYPE_CHECKING:
        shared_state: Any
        transfer_service: Any
        vendor_manager: Any
        settings_manager: SettingsManager
        url_router: IngestUrlRouter
        ytdlp_manager: YtDlpManager
        ytdlp_pipeline: YtDlpIngestPipeline
        stream_pipeline: StreamIngestPipeline
        queue_repo: QueueRepository
        _active_ingest_tasks: Dict[str, asyncio.Task[Any]]
        _paused_task_ids: Set[str]

        def _emit_progress(self, payload: Union[Dict[str, Any], IngestProgressEvent]) -> None: ...
        def _emit_refresh(self, folder_id: Optional[int]) -> None: ...
        def _schedule_stage_update(self, task_id: str, stage: str) -> None: ...
        async def _drain_stage_updates(self) -> None: ...
        def check_duplicate_url(self, url: str) -> Optional[Dict[str, Any]]: ...
        def resolve_default_target_folder_id(self) -> Optional[int]: ...

        async def ensure_ingest_tools(
            self,
            *,
            force_update_ytdlp: bool = False,
            progress_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
        ) -> Dict[str, Any]: ...

        async def _mark_task_cancelled(
            self,
            task_id: str,
            strategy: str,
            domain: str,
            file_name: str,
            *,
            save_mode: Optional[str] = None,
        ) -> None: ...

        async def _mark_task_paused(
            self,
            task_id: str,
            strategy: str,
            domain: str,
            file_name: str,
            *,
            save_mode: Optional[str] = None,
        ) -> None: ...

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

        def _make_stream_progress_adapter(
            self,
            *,
            task_id: str,
            domain: str,
            file_name: str,
            estimated_bytes: int = 0,
        ) -> Callable[..., None]: ...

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
        ) -> Callable[[Dict[str, Any]], None]: ...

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

    @staticmethod
    def _sanitize_title(raw_title: Optional[str], fallback: str = "media") -> str:
        name = "".join(ch if ch not in '<>:"/\\|?*' else "_" for ch in str(raw_title or "")).strip().strip(".")
        return name[:120] if name else fallback

    @classmethod
    def _build_output_stem(cls, title: Optional[str]) -> Optional[str]:
        if not title or not str(title).strip():
            return None
        safe = cls._sanitize_title(title, fallback="")
        if not safe:
            return None
        lower = safe.lower()
        for ext in (".mp4", ".mkv", ".webm", ".mp3", ".m4a", ".mov", ".flv", ".avi", ".m4v", ".m3u8", ".mpd"):
            if lower.endswith(ext) and len(safe) > len(ext):
                return safe[: -len(ext)].strip()
        return safe

    @staticmethod
    def _build_external_srt_filename(target_stem: str, srt_src: Path, raw_primary_stem: str = "") -> str:
        """Preserve language suffixes (e.g. .zh-TW.srt, .en.srt) when renaming external subtitles."""
        srt_name = srt_src.name
        if raw_primary_stem and srt_name.startswith(raw_primary_stem):
            tail = srt_name[len(raw_primary_stem):]
            if tail.lower().endswith(".srt"):
                return f"{target_stem}{tail}"
        if srt_name.lower().endswith(".srt"):
            base_no_ext = srt_name[:-4]
            if "." in base_no_ext:
                lang_part = base_no_ext.rsplit(".", 1)[1].strip()
                if lang_part and len(lang_part) <= 24:
                    return f"{target_stem}.{lang_part}.srt"
        return f"{target_stem}{srt_src.suffix}"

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
        mod = _facade()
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
            raise mod._IngestPipelineError(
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
        raw_primary_stem = Path(raw_outputs[0]).stem if raw_outputs else ""
        for srt in mux_res.get("external_srt_paths") or []:
            srt_src = Path(srt)
            if srt_src.is_file():
                srt_name = self._build_external_srt_filename(first_local.stem, srt_src, raw_primary_stem)
                srt_dst = self._unique_local_path(dest_dir, srt_name)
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
        mod = _facade()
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
            raise mod._IngestPipelineError(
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
            raise mod._IngestPipelineError(_upload_cb.error_code)
        finalize_fn = getattr(upload_strategy, "_finalize_thumbnails", None)
        if callable(finalize_fn):
            finalize_res = finalize_fn(client, task_id)
            if inspect.isawaitable(finalize_res):
                await finalize_res
        for idx, extra_path in enumerate(raw_outputs[1:], start=2):
            sub_id = f"{task_id}_ch_{idx}"
            extra_size = os.path.getsize(extra_path) if os.path.exists(extra_path) else 0
            # Insert ONLY a child sub_task under task_id so no duplicate upload history row is created.
            await asyncio.to_thread(
                self.queue_repo.create_sub_tasks_bulk,
                [{
                    "sub_task_id": sub_id,
                    "main_task_id": task_id,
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
                task_id,
                sub_id,
                extra_path,
                folder_id,
                extra_cb,
                is_new_task=True,
                external_thumb_bytes=thumb_bytes,
            )
            if extra_cb.error_code:
                raise mod._IngestPipelineError(extra_cb.error_code)
            finalize_fn = getattr(upload_strategy, "_finalize_thumbnails", None)
            if callable(finalize_fn):
                finalize_res = finalize_fn(client, task_id)
                if inspect.isawaitable(finalize_res):
                    await finalize_res
            await asyncio.to_thread(self.queue_repo.complete_sub_task, task_id, sub_id, time.time())

        # Upload external SRT subtitle files (preserving language suffixes) before cleaning task_dir.
        primary_stem = Path(primary_output).stem
        for idx, srt in enumerate(mux_res.get("external_srt_paths") or [], start=1):
            srt_src = Path(srt)
            if not srt_src.is_file():
                continue
            srt_name = self._build_external_srt_filename(primary_stem, srt_src, primary_stem)
            srt_upload_path = srt_src.with_name(srt_name)
            if srt_upload_path != srt_src:
                if srt_upload_path.exists():
                    srt_upload_path = srt_src
                else:
                    await asyncio.to_thread(srt_src.rename, srt_upload_path)
            srt_size = srt_upload_path.stat().st_size if srt_upload_path.exists() else 0
            srt_sub_id = f"{task_id}_srt_{idx}"
            await asyncio.to_thread(
                self.queue_repo.create_sub_tasks_bulk,
                [{
                    "sub_task_id": srt_sub_id,
                    "main_task_id": task_id,
                    "status": "transferring",
                    "local_path": str(srt_upload_path),
                    "remote_id": int(folder_id),
                    "total_size": srt_size,
                    "file_hash": None,
                }],
            )
            srt_cb = self._make_upload_progress_adapter(
                task_id=task_id,
                strategy=chosen_strategy,
                domain=domain,
                file_name=srt_upload_path.name,
                total_bytes=srt_size,
            )
            await upload_strategy._upload_single_file(
                client,
                task_id,
                srt_sub_id,
                str(srt_upload_path),
                folder_id,
                srt_cb,
                is_new_task=True,
            )
            if srt_cb.error_code:
                logger.warning("External subtitle upload failed for %s: %s", srt_upload_path.name, srt_cb.error_code)
            await asyncio.to_thread(self.queue_repo.complete_sub_task, task_id, srt_sub_id, time.time())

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

                if resolved_mode == "local" and saved_local_path:
                    actual_size = os.path.getsize(saved_local_path) if os.path.exists(saved_local_path) else 0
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
                    await self._mark_task_paused(
                        task_id, chosen_strategy, domain, safe_title, save_mode=resolved_mode
                    )
                else:
                    if chosen_strategy == "memory_stream":
                        await self.stream_pipeline.discard_task_chunks(task_id)
                    self.ytdlp_pipeline.cleanup_task_dir(task_id)
                    await self._mark_task_cancelled(
                        task_id, chosen_strategy, domain, safe_title, save_mode=resolved_mode
                    )
                raise
            except Exception as exc:
                err_code = str(exc) if str(exc) else ErrorCode.TASK_FAILED
                log_tail = getattr(exc, "log_tail", "") or ""
                detail = getattr(exc, "detail", "") or ""
                if log_tail:
                    cur_details = (
                        await asyncio.to_thread(self.queue_repo.get_sub_task_file_details, task_id)
                        or dict(file_details)
                    )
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
                        save_mode=resolved_mode,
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
