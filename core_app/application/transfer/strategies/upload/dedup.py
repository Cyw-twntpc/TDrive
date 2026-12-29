"""Upload deduplication, DB collision reconciliation, and orphan message cleanup."""

import asyncio
import logging
import os
import sqlite3
import time
from collections import defaultdict
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional

from core_app.core import errors
from core_app.core.errors import ErrorCode
from core_app.migrations import IMAGE_THUMBNAIL_EXTENSIONS, VIDEO_THUMBNAIL_EXTENSIONS

logger = logging.getLogger(__name__)


def _facade():
    from core_app.application.transfer.strategies import upload_strategy

    return upload_strategy


class UploadDedupMixin:
    """Mixin handling hash deduplication, resume reconciliation, and orphan cleanup."""

    if TYPE_CHECKING:
        context: Any

        async def _generate_upload_previews(
            self,
            file_path: str,
            external_thumb_bytes: bytes | None = None,
            external_only: bool = False,
        ) -> Any: ...

    async def _backfill_dedup_thumbnail_if_missing(
        self,
        main_task_id: str,
        parent_id: int,
        existing_file_id: int,
        file_path: str,
    ) -> None:
        """Opportunistically generate and queue a thumbnail when dedup hits a legacy has_thumb=0 file."""
        if not file_path or not hasattr(self, "_generate_upload_previews"):
            return
        ext = os.path.splitext(file_path)[1].lower()
        if ext not in IMAGE_THUMBNAIL_EXTENSIONS and ext not in VIDEO_THUMBNAIL_EXTENSIONS:
            return
        loop = asyncio.get_running_loop()

        if ext in VIDEO_THUMBNAIL_EXTENSIONS:
            from core_app.migrations import backfill_dedup_video_preview_if_missing

            db = getattr(self.context, "db", None)
            thumb_mgr = getattr(self.context, "thumb_manager", None)
            metadata_manager = getattr(self.context, "metadata_manager", None)
            queue_repo = getattr(getattr(self.context, "controller", None), "queue_repo", None)
            shared_state = getattr(self.context, "shared_state", None)
            client = getattr(shared_state, "client", None) if shared_state is not None else None
            try:
                await backfill_dedup_video_preview_if_missing(
                    db,
                    thumb_mgr,
                    metadata_manager,
                    queue_repo,
                    client,
                    shared_state,
                    main_task_id,
                    parent_id,
                    existing_file_id,
                    file_path,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("Opportunistic dedup video preview backfill skipped for %s: %s", existing_file_id, exc)
            return

        def _needs_thumb() -> bool:
            db = getattr(self.context, "db", None)
            if db is None or not hasattr(db, "locked_connection"):
                return False
            with db.locked_connection() as conn:
                row = conn.execute(
                    "SELECT COALESCE(has_thumb, 0) FROM files WHERE id = ?",
                    (existing_file_id,),
                ).fetchone()
                return bool(row is not None and int(row[0]) == 0)

        try:
            if not await loop.run_in_executor(None, _needs_thumb):
                return
            thumb_bytes, _preview_bytes, doc_task = await self._generate_upload_previews(file_path)
            if doc_task is not None and not doc_task.done():
                doc_task.cancel()
                await asyncio.gather(doc_task, return_exceptions=True)
            if not thumb_bytes:
                return

            thumb_mgr = getattr(self.context, "thumb_manager", None)
            if thumb_mgr is not None and callable(getattr(thumb_mgr, "save_thumbnails", None)):
                await loop.run_in_executor(None, thumb_mgr.save_thumbnails, {existing_file_id: thumb_bytes})

            def _mark_has_thumb() -> None:
                db = self.context.db
                with db.batch_write():
                    with db.transaction() as conn:
                        cur = conn.cursor()
                        if hasattr(db, "_execute_write"):
                            db._execute_write(
                                cur,
                                "UPDATE files SET has_thumb = 1 WHERE id = ? AND COALESCE(has_thumb, 0) != 1",
                                (existing_file_id,),
                                score=1,
                            )
                        else:
                            cur.execute(
                                "UPDATE files SET has_thumb = 1 WHERE id = ? AND COALESCE(has_thumb, 0) != 1",
                                (existing_file_id,),
                            )

            await loop.run_in_executor(None, _mark_has_thumb)
            queue_repo = getattr(getattr(self.context, "controller", None), "queue_repo", None)
            if queue_repo is not None and callable(getattr(queue_repo, "add_task_thumbnail", None)):
                await loop.run_in_executor(
                    None, queue_repo.add_task_thumbnail, main_task_id, parent_id, existing_file_id, thumb_bytes
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("Opportunistic dedup thumbnail backfill skipped for %s: %s", existing_file_id, exc)

    async def _try_dedup_upload(
        self,
        client,
        main_task_id: str,
        sub_task_id: str,
        parent_id: int,
        file_name: str,
        existing_file_id: int,
        original_file_hash: str,
        total_size: int,
        split_files_info: List,
        last_uploaded: int,
        is_new_task: bool,
        progress_callback: Callable,
        file_path: Optional[str] = None,
        conflict_policy: str = "fail",
    ) -> None:
        """Handle sec-upload deduplication and idempotent resume reconciliation for existing file hashes."""
        mod = _facade()
        loop = asyncio.get_running_loop()
        logger.debug(f"Sec-upload (Deduplication) triggered for {file_name}")
        try:
            def _dedup_add():
                if conflict_policy == "fail":
                    fid, ui_id = self.context.file_repo.add_file(
                        parent_id, file_name, time.time(), file_id=existing_file_id
                    )
                else:
                    fid, ui_id = self.context.file_repo.add_file(
                        parent_id, file_name, time.time(),
                        file_id=existing_file_id, conflict_policy=conflict_policy,
                    )
                self.context.controller.record_created_artifact(main_task_id, 'file', ui_id)
                return fid

            await loop.run_in_executor(None, _dedup_add)
            if conflict_policy == "overwrite":
                self.context._trigger_folder_refresh([parent_id])
            if file_path:
                await self._backfill_dedup_thumbnail_if_missing(main_task_id, parent_id, existing_file_id, file_path)
            await self.context.controller.mark_sub_task_completed_async(main_task_id, sub_task_id)

            remaining = total_size - last_uploaded
            if remaining > 0:
                progress_callback(main_task_id, remaining, 0)

            if main_task_id == sub_task_id:
                sync_mgr = getattr(self.context.db, 'sync_manager', None)
                is_batch_busy = (
                    getattr(sync_mgr, '_busy_count', 0) > 0
                    or bool(getattr(sync_mgr, '_busy', False))
                )
                if not is_batch_busy:
                    await self.context.metadata_manager.sync_db_to_cloud(
                        client, self.context.shared_state.group_id, self.context.shared_state.api_id
                    )
                progress_callback(main_task_id, file_name, total_size, total_size, 'completed', 0)
                self.context.watcher.add_watch(main_task_id, parent_id, 'remote')
            return
        except errors.ItemAlreadyExistsError:
            # Handle idempotent resume if this task had already persisted the same file in main_db
            is_reconcilable = False
            if not is_new_task:
                expected_parts = max(1, (total_size + mod.fp.CHUNK_SIZE - 1) // mod.fp.CHUNK_SIZE) if total_size > 0 else 0
                has_all_parts = (expected_parts == 0) or (len(split_files_info) >= expected_parts)
                artifacts = await loop.run_in_executor(None, self.context.controller.get_created_artifacts, main_task_id)
                has_file_artifact = isinstance(artifacts, list) and any(
                    isinstance(a, dict) and a.get('artifact_type') == 'file' for a in artifacts
                )
                has_file_fn = getattr(self.context.file_repo, 'has_file_in_folder', None)
                if (has_all_parts or has_file_artifact) and callable(has_file_fn):
                    try:
                        is_reconcilable = bool(
                            await loop.run_in_executor(
                                None, has_file_fn, parent_id, file_name, original_file_hash, True
                            )
                        )
                    except Exception as e:
                        logger.warning(f"Failed to verify existing file during upload resume for {file_name}: {e}")

            if is_reconcilable:
                await self.context.controller.mark_sub_task_completed_async(main_task_id, sub_task_id)
                remaining = total_size - last_uploaded
                if remaining > 0:
                    progress_callback(main_task_id, remaining, 0)
                if main_task_id == sub_task_id:
                    progress_callback(main_task_id, file_name, total_size, total_size, 'completed', 0)
                    self.context.watcher.add_watch(main_task_id, parent_id, 'remote')
                return

            await self.context.controller.mark_sub_task_failed_async(
                main_task_id, sub_task_id, ErrorCode.ITEM_ALREADY_EXISTS
            )
            progress_callback(
                main_task_id, file_name, 0, total_size, 'failed', 0, error_code=ErrorCode.ITEM_ALREADY_EXISTS
            )
            if main_task_id != sub_task_id:
                cancel_fn = getattr(self.context, "cancel_sibling_sub_tasks", None)
                if callable(cancel_fn):
                    cancel_fn(main_task_id, exclude_sub_id=sub_task_id)

    def _insert_or_dedup_uploaded_file(
        self,
        parent_id: int,
        file_name: str,
        file_hash: str,
        total_size: float,
        preview_msg_id,
        preview_hash,
        has_thumb: bool,
        conflict_policy: str = "fail",
        preview_ver: int | None = None,
        format_ver: str | None = None,
        source_hash: str | None = None,
    ):
        """Insert file record into main_db, reusing existing file_id on concurrent hash collision."""
        try:
            if conflict_policy == "fail":
                fid, ui_id = self.context.file_repo.add_file(
                    parent_id, file_name, time.time(),
                    file_hash=file_hash, size=total_size,
                    preview_msg_id=preview_msg_id, preview_hash=preview_hash,
                    map_msg_id=None, has_thumb=has_thumb,
                    preview_ver=preview_ver,
                    format_ver=format_ver,
                    source_hash=source_hash,
                )
            else:
                fid, ui_id = self.context.file_repo.add_file(
                    parent_id, file_name, time.time(),
                    file_hash=file_hash, size=total_size,
                    preview_msg_id=preview_msg_id, preview_hash=preview_hash,
                    map_msg_id=None, has_thumb=has_thumb,
                    conflict_policy=conflict_policy,
                    preview_ver=preview_ver,
                    format_ver=format_ver,
                    source_hash=source_hash,
                )
            return fid, ui_id, False
        except sqlite3.IntegrityError:
            existing_id = self.context.file_repo.find_file_by_hash(file_hash)
            if existing_id:
                if source_hash:
                    update_src_fn = getattr(self.context.file_repo, "update_file_source_hash", None)
                    if callable(update_src_fn):
                        update_src_fn(existing_id, source_hash)
                if conflict_policy == "fail":
                    fid, ui_id = self.context.file_repo.add_file(
                        parent_id, file_name, time.time(), file_id=existing_id
                    )
                else:
                    fid, ui_id = self.context.file_repo.add_file(
                        parent_id, file_name, time.time(), file_id=existing_id,
                        conflict_policy=conflict_policy,
                    )
                return fid, ui_id, True
            raise

    async def _cleanup_orphan_uploaded_messages(
        self, client, split_files_info: Optional[List], preview_msg_id: Optional[int]
    ) -> None:
        """Delete orphaned Telegram chunks/previews when a fresh upload fails or hits concurrent dedup."""
        if not client:
            return
        mod = _facade()
        msg_ids = []
        if split_files_info:
            for item in split_files_info:
                if isinstance(item, (list, tuple)) and len(item) >= 2 and item[1]:
                    msg_ids.append(item[1])
        if preview_msg_id:
            msg_ids.append(preview_msg_id)
        if not msg_ids:
            return

        msgs_by_group = defaultdict(set)
        for global_msg_id in msg_ids:
            try:
                g_idx, raw_id = mod.utils.decode_global_msg_id(global_msg_id)
                target_gid = self.context.shared_state.get_telegram_group_id(g_idx)
                if target_gid and raw_id:
                    msgs_by_group[target_gid].add(raw_id)
            except Exception as exc:
                logger.debug(f"Skipping invalid global message ID during orphan cleanup ({global_msg_id}): {exc}")

        for target_gid, raw_ids in msgs_by_group.items():
            raw_list = list(raw_ids)
            for i in range(0, len(raw_list), 100):
                batch = raw_list[i:i + 100]
                try:
                    await client.delete_messages(target_gid, batch)
                except Exception as del_err:
                    logger.warning(f"Failed to delete orphan messages in {target_gid}: {del_err}")

    def collect_unreferenced_orphan_msg_ids(self, task_info: Dict[str, Any]) -> List[int]:
        """Collect Telegram chunk/preview message IDs for incomplete uploads not referenced in main_db."""
        orphan_ids: List[int] = []
        referenced_hashes: dict[str, bool] = {}

        def _is_hash_referenced(file_hash: Optional[str]) -> bool:
            if not file_hash:
                return False
            if file_hash not in referenced_hashes:
                referenced_hashes[file_hash] = bool(self.context.file_repo.find_file_by_hash(file_hash))
            return referenced_hashes[file_hash]

        def _collect_from_item(info: Dict[str, Any]) -> None:
            if not isinstance(info, dict):
                return
            if info.get('status') == 'completed':
                return
            if _is_hash_referenced(info.get('file_hash')):
                return
            if info.get('split_files_info'):
                for item in info['split_files_info']:
                    if isinstance(item, (list, tuple)) and len(item) >= 2 and item[1]:
                        orphan_ids.append(item[1])
            if info.get('preview_msg_id'):
                orphan_ids.append(info['preview_msg_id'])

        if task_info.get('is_folder'):
            for child in (task_info.get('child_tasks') or {}).values():
                _collect_from_item(child)
        else:
            _collect_from_item(task_info)

        return list(dict.fromkeys(orphan_ids))

    async def delete_orphan_messages(self, client, message_ids: List[int]) -> bool:
        """Delete orphaned Telegram messages in 100-message batches per storage group."""
        if not client or not message_ids:
            return True

        mod = _facade()
        msgs_by_group = defaultdict(set)
        for global_msg_id in message_ids:
            try:
                g_idx, raw_id = mod.utils.decode_global_msg_id(global_msg_id)
                target_gid = self.context.shared_state.get_telegram_group_id(g_idx)
                if target_gid and raw_id:
                    msgs_by_group[target_gid].add(raw_id)
            except Exception as exc:
                logger.debug(f"Skipping invalid global message ID during orphan cleanup ({global_msg_id}): {exc}")

        logger.debug(f"Cleanup: decoded {len(message_ids)} global IDs into {len(msgs_by_group)} groups")
        all_ok = True
        for target_gid, raw_ids in msgs_by_group.items():
            raw_list = list(raw_ids)
            for i in range(0, len(raw_list), 100):
                batch = raw_list[i:i + 100]
                try:
                    await client.delete_messages(target_gid, batch)
                except Exception as del_err:
                    all_ok = False
                    logger.error(f"Failed to delete messages in cleanup: {del_err}")
        return all_ok

    async def cleanup(self, task_info: Dict[str, Any]):
        """Remove created DB artifacts and delete unreferenced cloud messages for cancelled/failed uploads."""
        mod = _facade()
        client = await mod.utils.ensure_client_connected(self.context.shared_state)
        if not client:
            return

        # Suppress DB sync during batch cleanup
        self.context.db.sync_manager.set_busy(True)

        message_ids_to_delete = []
        affected_parents = set()

        try:
            task_id = task_info.get('task_id')
            logger.debug(f"Cleanup: Starting artifact cleanup for task {task_id}")
            if task_id:
                artifacts = task_info.get('created_artifacts', [])

                def _cleanup_db_items():
                    results = []
                    for artifact in artifacts:
                        try:
                            if artifact['artifact_type'] == 'file':
                                res = self.context.trash_repo.remove_file(artifact['db_id'])
                                if res:
                                    results.append(res)
                            elif artifact['artifact_type'] == 'folder':
                                res_list = self.context.trash_repo.remove_folder(artifact['db_id'])
                                results.extend(res_list)
                        except Exception as e:
                            logger.warning(
                                f"Cleanup: failed to remove DB artifact {artifact.get('artifact_type', '?')} "
                                f"{artifact.get('db_id', '?')}: {e}"
                            )
                    return results

                deletion_results = await self.context.shared_state.loop.run_in_executor(None, _cleanup_db_items)

                for res in deletion_results:
                    if res.get('parent_id'):
                        affected_parents.add(res['parent_id'])

                await self.context.metadata_manager.handle_deletion(
                    client, self.context.shared_state.group_id, self.context.shared_state.api_id, deletion_results
                )

                for res in deletion_results:
                    if res.get('msg_ids_to_delete'):
                        message_ids_to_delete.extend(res['msg_ids_to_delete'])

            orphan_ids = await self.context.shared_state.loop.run_in_executor(
                None, self.collect_unreferenced_orphan_msg_ids, task_info
            )
            message_ids_to_delete.extend(orphan_ids)

            if message_ids_to_delete:
                await self.delete_orphan_messages(client, message_ids_to_delete)
        finally:
            self.context.db.sync_manager.set_busy(False)  # Release and trigger ONE sync

        logger.debug("Cleanup completed successfully.")

        refresh_ids = list(affected_parents) + [-1]
        main_remote_id = task_info.get('parent_id') or task_info.get('db_id')
        if main_remote_id:
            refresh_ids.append(main_remote_id)

        self.context._trigger_folder_refresh(refresh_ids)
