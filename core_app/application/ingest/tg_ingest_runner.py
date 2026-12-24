"""Telegram forwarding, encrypted fallback, and direct local download ingest runner mixin."""

import asyncio
import inspect
import logging
import os
import secrets
import shutil
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Set, Union, cast

from core_app.core import utils
from core_app.core.errors import ErrorCode

if TYPE_CHECKING:
    from core_app.application.ingest.contracts import IngestProgressEvent
    from core_app.application.ingest.forward_ingest_service import ForwardIngestService
    from core_app.application.ingest.ytdlp_ingest import YtDlpIngestPipeline
    from core_app.core.settings_manager import SettingsManager
    from core_app.infrastructure.database.transfer_db.queue_repository import QueueRepository

logger = logging.getLogger(__name__)


def _facade():
    from core_app.application.ingest import ingest_service

    return ingest_service


class TelegramIngestRunnerMixin:
    """Mixin ingesting Telegram messages via zero-traffic forward, encrypted upload, or local download."""

    if TYPE_CHECKING:
        shared_state: Any
        transfer_service: Any
        forward_service: ForwardIngestService
        settings_manager: SettingsManager
        ytdlp_pipeline: YtDlpIngestPipeline
        queue_repo: QueueRepository
        _active_ingest_tasks: Dict[str, asyncio.Task[Any]]
        _paused_task_ids: Set[str]

        @staticmethod
        def _sanitize_title(raw_title: Optional[str], fallback: str = "media") -> str: ...
        @staticmethod
        def _unique_local_path(dest_dir: Path, filename: str) -> Path: ...
        def _emit_progress(self, payload: Union[Dict[str, Any], IngestProgressEvent]) -> None: ...
        def _emit_refresh(self, folder_id: Optional[int]) -> None: ...
        def resolve_default_target_folder_id(self) -> Optional[int]: ...
        def forward_metadata_manager_sync_needed(self) -> bool: ...

        async def _resolve_web_ingest_destination(
            self,
            *,
            target_url: str,
            resolved_mode: str,
            target_folder_id: Optional[int],
            local_dir: Optional[str],
            allow_duplicate: bool,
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
    def _cleanup_tg_part_files(dest_dir: Optional[Path], task_id: str) -> None:
        """Remove staged .part files created for a cancelled tg_local download task."""
        if dest_dir is None or not dest_dir.is_dir():
            return
        prefix = f".tdrive_{task_id}_"
        for entry in list(dest_dir.iterdir()):
            if entry.is_file() and entry.name.startswith(prefix) and entry.name.endswith(".part"):
                try:
                    entry.unlink(missing_ok=True)
                except OSError:
                    pass

    async def _download_tg_item_to_local(
        self,
        *,
        client,
        task_id: str,
        msg,
        meta: Dict[str, Any],
        dest_dir: Path,
        display_name: str,
    ) -> Dict[str, Any]:
        """Download a Telegram media message straight to dest_dir with 4096-byte aligned .part resume."""
        raw_name = str(meta.get("file_name") or "").strip()
        if not raw_name:
            extracted = self.forward_service.extract_media_metadata(msg)
            raw_name = str(extracted.get("file_name") or f"tg_{msg.id}")
        safe_name = self._sanitize_title(raw_name, fallback=f"tg_{msg.id}")
        total_size = int(meta.get("file_size") or getattr(getattr(msg, "file", None), "size", 0) or 0)
        dest_dir.mkdir(parents=True, exist_ok=True)
        part_path = dest_dir / f".tdrive_{task_id}_{msg.id}.part"
        final_path = self._unique_local_path(dest_dir, safe_name)

        if total_size == 0:
            part_path.write_bytes(b"")
            os.replace(part_path, final_path)
            return {"success": True, "local_path": str(final_path), "file_size": 0}

        align = 4096
        aligned_offset = 0
        if part_path.is_file():
            existing_size = await asyncio.to_thread(os.path.getsize, str(part_path))
            if existing_size == total_size:
                await asyncio.to_thread(os.replace, str(part_path), str(final_path))
                return {"success": True, "local_path": str(final_path), "file_size": total_size}
            if 0 < existing_size < total_size:
                aligned_offset = (existing_size // align) * align

        def _open_part():
            if aligned_offset > 0:
                fh = open(part_path, "r+b")
                fh.truncate(aligned_offset)
                fh.seek(aligned_offset)
                return fh
            return open(part_path, "wb")

        downloaded = aligned_offset
        last_ts = time.monotonic()
        last_bytes = downloaded
        last_emit = 0.0
        download_limiter = getattr(self.shared_state, "download_rate_limiter", None)

        if aligned_offset > 0:
            stream = client.iter_download(msg.media, offset=aligned_offset)
        else:
            try:
                stream = client.iter_download(msg.media, offset=0)
            except TypeError:
                stream = client.iter_download(msg.media)

        fh = await asyncio.to_thread(_open_part)
        try:
            async for chunk in stream:
                chunk_bytes = bytes(chunk)
                if not chunk_bytes:
                    continue
                if download_limiter is not None and download_limiter.is_enabled():
                    await download_limiter.consume(len(chunk_bytes))
                await asyncio.to_thread(fh.write, chunk_bytes)
                downloaded += len(chunk_bytes)
                now_mono = time.monotonic()
                if (now_mono - last_emit) >= 0.12 or downloaded >= total_size:
                    dt = now_mono - last_ts
                    speed = ((downloaded - last_bytes) / dt) if dt > 0 else 0.0
                    last_ts = now_mono
                    last_bytes = downloaded
                    last_emit = now_mono
                    pct = min(99, int((downloaded * 100) / total_size)) if total_size > 0 else 50
                    self._emit_progress(
                        self._build_ingest_progress(
                            task_id=task_id,
                            strategy="tg_local",
                            save_mode="local",
                            local_path=str(final_path),
                            stage="fetching",
                            stage_progress=pct,
                            domain="t.me",
                            file_name=display_name,
                            status="transferring",
                            progress=pct,
                            downloaded_bytes=downloaded,
                            total_bytes=total_size,
                            speed=speed,
                        )
                    )
        finally:
            await asyncio.to_thread(fh.close)
            if hasattr(stream, "aclose"):
                try:
                    await stream.aclose()
                except Exception:
                    pass
            elif hasattr(stream, "close"):
                try:
                    await stream.close()
                except Exception:
                    pass

        await asyncio.to_thread(os.replace, str(part_path), str(final_path))
        return {"success": True, "local_path": str(final_path), "file_size": downloaded}

    async def enqueue_telegram_ingest(
        self,
        items: List[Dict[str, Any]],
        target_folder_id: Optional[int] = None,
        mode: str = "forward",
        local_dir: Optional[str] = None,
        reuse_task_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Ingest selected Telegram messages via zero-traffic forward, encrypted upload, or local download."""
        mod = _facade()
        if not items:
            return {"success": False, "error_code": ErrorCode.INVALID_OPERATION}

        norm_mode = str(mode or "forward").strip().lower()
        if norm_mode not in ("forward", "encrypted", "local"):
            norm_mode = "forward"
        resolved_save_mode = "local" if norm_mode == "local" else "cloud"

        folder_id: Optional[int] = None
        dest_dir: Optional[Path] = None
        if resolved_save_mode == "local":
            dest_info = await self._resolve_web_ingest_destination(
                target_url="https://t.me/",
                resolved_mode="local",
                target_folder_id=None,
                local_dir=local_dir,
                allow_duplicate=True,
            )
            if not dest_info.get("success"):
                return dest_info
            dest_dir = dest_info["dest_dir"]
        else:
            folder_id = target_folder_id if target_folder_id is not None else await asyncio.to_thread(
                self.resolve_default_target_folder_id
            )
            if folder_id is None:
                return {"success": False, "error_code": ErrorCode.INITIALIZATION_FAILED}
            self.settings_manager.set("lastIngestFolderId", int(folder_id))

        client = await utils.ensure_client_connected(self.shared_state)
        if client is None:
            return {"success": False, "error_code": ErrorCode.CONNECTION_FAILED}

        strategy_map = {
            "forward": "tg_forward",
            "encrypted": "tg_encrypted",
            "local": "tg_local",
        }
        strategy = strategy_map[norm_mode]
        task_id = str(reuse_task_id) if reuse_task_id else f"tg_ingest_{int(time.time() * 1000)}_{secrets.token_hex(3)}"
        now = time.time()
        display_name = str(items[0].get("file_name") or items[0].get("text") or f"Telegram ({len(items)})")[:80]
        total_bytes = sum(int(i.get("file_size") or 0) for i in items)
        normalized_items: List[Dict[str, Any]] = [
            {
                "chat_id": int(i["chat_id"]),
                "msg_id": int(i["msg_id"]),
                "file_name": i.get("file_name"),
                "file_size": int(i.get("file_size") or 0),
                "text": i.get("text"),
            }
            for i in items
        ]

        existing_task = await asyncio.to_thread(self.queue_repo.get_task, task_id) if reuse_task_id else None
        completed_keys: List[str] = []
        if existing_task is not None:
            prior_details = await asyncio.to_thread(self.queue_repo.get_sub_task_file_details, task_id) or {}
            prior_opts = prior_details.get("tg_ingest_options") if isinstance(prior_details, dict) else {}
            if isinstance(prior_opts, dict):
                completed_keys = list(prior_opts.get("completed_keys") or [])

        tg_options: Dict[str, Any] = {
            "items": normalized_items,
            "target_folder_id": int(folder_id) if folder_id is not None else None,
            "mode": norm_mode,
            "local_dir": str(dest_dir) if dest_dir is not None else local_dir,
            "completed_keys": completed_keys,
        }
        file_details: Dict[str, Any] = {
            "source_domain": "t.me",
            "ingest_strategy": strategy,
            "save_mode": resolved_save_mode,
            "title": display_name,
            "tg_ingest_options": tg_options,
        }
        initial_local_path = str(dest_dir / display_name) if (resolved_save_mode == "local" and dest_dir is not None) else display_name
        remote_target_id = int(folder_id) if folder_id is not None else 0

        if existing_task is not None:
            await asyncio.to_thread(self.queue_repo.update_main_task_status, task_id, "transferring", now, "")
            await asyncio.to_thread(self.queue_repo.update_sub_task_status, task_id, "transferring")
            await asyncio.to_thread(self.queue_repo.update_sub_task_details, task_id, file_details)
        else:
            await asyncio.to_thread(
                self.queue_repo.create_main_task,
                {
                    "task_id": task_id,
                    "type": "web_ingest",
                    "is_folder": False,
                    "status": "transferring",
                    "total_size": total_bytes,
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
                    "total_size": total_bytes,
                    "file_hash": None,
                    "file_details": file_details,
                }],
            )

        async def _encrypt_fallback(_client, msg, meta):
            upload_strategy = getattr(self.transfer_service, "uploader", None) or getattr(
                self.transfer_service, "upload_strategy", None
            )
            if upload_strategy is None or folder_id is None:
                return {"success": False, "error_code": ErrorCode.TASK_FAILED}
            tmp_dir = self.ytdlp_pipeline.resolve_temp_root() / f"{task_id}_{msg.id}"
            tmp_dir.mkdir(parents=True, exist_ok=True)
            sub_id = f"{task_id}_enc_{msg.id}"
            try:
                out_path = str(tmp_dir / (meta.get("file_name") or f"tg_{msg.id}"))
                await _client.download_media(msg, file=out_path)
                out_size = os.path.getsize(out_path) if os.path.exists(out_path) else 0
                # Insert ONLY a child sub_task under task_id so no duplicate upload history row is created.
                await asyncio.to_thread(
                    self.queue_repo.create_sub_tasks_bulk,
                    [{
                        "sub_task_id": sub_id,
                        "main_task_id": task_id,
                        "status": "transferring",
                        "local_path": out_path,
                        "remote_id": int(folder_id),
                        "total_size": out_size,
                        "file_hash": None,
                    }],
                )
                fallback_cb = self._make_upload_progress_adapter(
                    task_id=task_id,
                    strategy="tg_encrypted",
                    domain="t.me",
                    file_name=meta.get("file_name") or f"tg_{msg.id}",
                    total_bytes=out_size,
                    save_mode="cloud",
                    base_pct=0,
                    span_pct=99,
                )
                await upload_strategy._upload_single_file(
                    _client, task_id, sub_id, out_path, int(folder_id), fallback_cb, is_new_task=True
                )
                if fallback_cb.error_code:
                    return {"success": False, "error_code": fallback_cb.error_code}
                finalize_fn = getattr(upload_strategy, "_finalize_thumbnails", None)
                if callable(finalize_fn):
                    finalize_res = finalize_fn(_client, task_id)
                    if inspect.isawaitable(finalize_res):
                        await finalize_res
                await asyncio.to_thread(self.queue_repo.complete_sub_task, task_id, sub_id, time.time())
                return {"success": True, "encrypted": True}
            finally:
                shutil.rmtree(tmp_dir, ignore_errors=True)

        async def _tg_worker() -> None:
            results: List[Dict[str, Any]] = []
            saved_paths: List[str] = []
            downloaded_total = 0
            completed_set = set(completed_keys)
            try:
                total = len(normalized_items)
                for idx, item in enumerate(normalized_items):
                    src_chat_id = int(item["chat_id"])
                    src_msg_id = int(item["msg_id"])
                    item_key = f"{src_chat_id}:{src_msg_id}"
                    if item_key in completed_set:
                        results.append({"success": True, "skipped_completed": True})
                        continue

                    fname = item.get("file_name")
                    res: Dict[str, Any]
                    if norm_mode == "local" and dest_dir is not None:
                        msgs = await client.get_messages(src_chat_id, ids=src_msg_id)
                        msg = msgs[0] if isinstance(msgs, (list, tuple)) and msgs else msgs
                        if not msg or not getattr(msg, "media", None):
                            res = {"success": False, "error_code": ErrorCode.INGEST_SOURCE_UNAVAILABLE}
                        else:
                            res = await self._download_tg_item_to_local(
                                client=client,
                                task_id=task_id,
                                msg=msg,
                                meta={"file_name": fname, "file_size": item.get("file_size", 0)},
                                dest_dir=dest_dir,
                                display_name=display_name,
                            )
                            if res.get("success") and res.get("local_path"):
                                saved_paths.append(str(res["local_path"]))
                                downloaded_total += int(res.get("file_size") or 0)
                    elif norm_mode == "encrypted":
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
                            target_folder_id=cast(int, folder_id),
                            file_name=fname,
                            fallback_encrypt_cb=_encrypt_fallback,
                        )
                    results.append(res)
                    if isinstance(res, dict) and res.get("success"):
                        completed_set.add(item_key)
                        tg_options["completed_keys"] = sorted(completed_set)
                        file_details["tg_ingest_options"] = tg_options
                        await asyncio.to_thread(self.queue_repo.update_sub_task_details, task_id, file_details)

                    pct = int(((idx + 1) / total) * 100)
                    stage_name = "forwarding" if norm_mode == "forward" else ("fetching" if norm_mode == "local" else "uploading")
                    self._emit_progress(
                        self._build_ingest_progress(
                            task_id=task_id,
                            strategy=strategy,
                            save_mode=resolved_save_mode,
                            local_path=saved_paths[0] if saved_paths else None,
                            stage=stage_name,
                            stage_progress=pct,
                            domain="t.me",
                            file_name=display_name,
                            status="transferring",
                            progress=pct if idx + 1 < total else min(pct, 99),
                        )
                    )

                failed_results = [r for r in results if not (isinstance(r, dict) and r.get("success"))]
                if results and len(failed_results) == len(results):
                    first_err = failed_results[0].get("error_code") if isinstance(failed_results[0], dict) else None
                    raise mod._IngestPipelineError(first_err or ErrorCode.TASK_FAILED)

                if norm_mode != "local" and self.forward_metadata_manager_sync_needed() and getattr(
                    self.shared_state, "forward_metadata_manager", None
                ):
                    try:
                        await self.shared_state.forward_metadata_manager.sync_db_to_cloud(
                            client, self.shared_state.group_id, self.shared_state.api_id
                        )
                    except Exception as sync_exc:
                        logger.debug("Deferred forward_db sync skipped: %s", sync_exc)

                final_local_path = saved_paths[0] if saved_paths else ""
                if norm_mode == "local" and final_local_path:
                    await asyncio.to_thread(
                        self.queue_repo.update_task_local_path,
                        task_id,
                        final_local_path,
                        downloaded_total if downloaded_total >= 0 else None,
                    )
                    watcher = getattr(self.transfer_service, "watcher", None)
                    if watcher is not None and callable(getattr(watcher, "add_watch", None)):
                        watcher.add_watch(task_id, final_local_path, "local")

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
                    "save_mode": resolved_save_mode,
                    "local_path": final_local_path or None,
                    "stage": "completed",
                    "stage_progress": 100,
                    "source_domain": "t.me",
                    "file_name": Path(final_local_path).name if (norm_mode == "local" and len(saved_paths) == 1) else display_name,
                    "status": "completed",
                    "progress": 100,
                    "failed_count": len(failed_results),
                })
                if folder_id is not None:
                    self._emit_refresh(int(folder_id))
            except asyncio.CancelledError:
                if task_id in self._paused_task_ids:
                    self._paused_task_ids.discard(task_id)
                    await self._mark_task_paused(
                        task_id, strategy, "t.me", display_name, save_mode=resolved_save_mode
                    )
                else:
                    self._cleanup_tg_part_files(dest_dir, task_id)
                    await self._mark_task_cancelled(
                        task_id, strategy, "t.me", display_name, save_mode=resolved_save_mode
                    )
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
                        save_mode=resolved_save_mode,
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
                self._paused_task_ids.discard(task_id)
                self._active_ingest_tasks.pop(task_id, None)

        bg = (
            self.shared_state.create_background_task(_tg_worker())
            if hasattr(self.shared_state, "create_background_task")
            else asyncio.create_task(_tg_worker())
        )
        if bg is not None:
            self._active_ingest_tasks[task_id] = bg
        return {
            "success": True,
            "task_id": task_id,
            "strategy": strategy,
            "save_mode": resolved_save_mode,
            "target_folder_id": int(folder_id) if folder_id is not None else None,
            "local_dir": str(dest_dir) if dest_dir is not None else None,
        }
