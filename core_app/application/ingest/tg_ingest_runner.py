"""Telegram forwarding and encrypted fallback ingest runner mixin for IngestService."""

import asyncio
import inspect
import logging
import os
import secrets
import shutil
import time
from typing import Any, Dict, List, Optional

from core_app.core import utils
from core_app.core.errors import ErrorCode

logger = logging.getLogger(__name__)


def _facade():
    from core_app.application.ingest import ingest_service

    return ingest_service


class TelegramIngestRunnerMixin:
    """Mixin ingesting Telegram messages via zero-traffic forwarding or encrypted upload fallback."""

    async def enqueue_telegram_ingest(
        self,
        items: List[Dict[str, Any]],
        target_folder_id: Optional[int] = None,
        mode: str = "forward",
    ) -> Dict[str, Any]:
        """Ingest selected Telegram messages via zero-traffic forwarding or encrypted fallback."""
        mod = _facade()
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
                finalize_fn = getattr(upload_strategy, "_finalize_thumbnails", None)
                if callable(finalize_fn):
                    finalize_res = finalize_fn(_client, sub_id)
                    if inspect.isawaitable(finalize_res):
                        await finalize_res
                await asyncio.to_thread(self.queue_repo.complete_sub_task, sub_id, sub_id, time.time())
                return {"success": True, "encrypted": True}
            finally:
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
                    raise mod._IngestPipelineError(first_err or ErrorCode.TASK_FAILED)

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

        bg = (
            self.shared_state.create_background_task(_tg_worker())
            if hasattr(self.shared_state, "create_background_task")
            else asyncio.create_task(_tg_worker())
        )
        if bg is not None:
            self._active_ingest_tasks[task_id] = bg
        return {"success": True, "task_id": task_id, "strategy": strategy, "target_folder_id": int(folder_id)}
