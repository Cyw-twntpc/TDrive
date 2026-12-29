"""Single-file and multi-file batch upload orchestration."""

import asyncio
import logging
import os
import time
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional

from core_app.application.file_system.thumbnail.video_generator import VIDEO_PREVIEW_SPEC_VERSION
from core_app.core import errors
from core_app.core.app_info import APP_VERSION
from core_app.core.errors import ErrorCode
from core_app.core.settings_manager import SettingsManager
from core_app.infrastructure.database.transfer_db.queue_repository import QueueRepository
from core_app.infrastructure.local_fs.mp4_faststart import (
    FASTSTART_EXTENSIONS,
    inspect_mp4_moov_layout,
    prepare_faststart_upload_file,
)
from core_app.migrations import VIDEO_THUMBNAIL_EXTENSIONS

logger = logging.getLogger(__name__)


def _facade():
    from core_app.application.transfer.strategies import upload_strategy

    return upload_strategy


class UploadFileBatchMixin:
    """Mixin handling file batch scheduling and single-file upload execution."""

    if TYPE_CHECKING:
        context: Any

        def _sync_sleep_inhibition(self) -> None: ...

        async def _finalize_thumbnails_batch(self, client: Any, main_task_ids: List[str]) -> None: ...

        async def _try_dedup_upload(
            self,
            client: Any,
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
        ) -> None: ...

        async def _generate_upload_previews(
            self,
            file_path: str,
            external_thumb_bytes: bytes | None = None,
            external_only: bool = False,
        ) -> Any: ...

        async def _upload_preview_payload(
            self,
            client: Any,
            sub_task_id: str,
            payload_bytes: bytes,
            hidden_progress_fn: Callable,
            label: str,
        ) -> tuple[Optional[int], Optional[str]]: ...

        async def _finalize_doc_preview(
            self,
            client: Any,
            sub_task_id: str,
            file_path: str,
            doc_preview_task: Any,
            make_hidden_progress: Callable,
            thumb_bytes: Any,
            preview_msg_id: Any,
            preview_hash: Any,
        ) -> Any: ...

        def _insert_or_dedup_uploaded_file(
            self,
            parent_id: int,
            file_name: str,
            file_hash: str,
            total_size: float,
            preview_msg_id: Any,
            preview_hash: Any,
            has_thumb: bool,
            conflict_policy: str = "fail",
            preview_ver: int | None = None,
            format_ver: str | None = None,
            source_hash: str | None = None,
        ) -> Any: ...

        async def _cleanup_orphan_uploaded_messages(
            self,
            client: Any,
            split_files_info: Optional[List],
            preview_msg_id: Optional[int],
        ) -> None: ...

    async def upload_files(self, parent_id: int, upload_items: List[Dict[str, Any]], progress_callback: Callable):
        """Queue and upload a batch of individual local files concurrently."""
        mod = _facade()
        client = await mod.utils.ensure_client_connected(self.context.shared_state)
        if not client:
            logger.warning("Upload paused: Client not connected.")
            for item in upload_items:
                progress_callback(
                    item['task_id'],
                    os.path.basename(item['local_path']),
                    0, 0, 'paused', 0,
                    error_code=ErrorCode.CONNECTION_FAILED,
                )
            return

        self.context.db.sync_manager.set_busy(True)

        try:
            loop = asyncio.get_running_loop()
            tasks_to_run = []
            for item in upload_items:
                task_id = item['task_id']
                file_path = item['local_path']
                target_name = item.get('target_name')
                conflict_policy = str(item.get('conflict_policy') or 'fail')
                file_name = target_name or os.path.basename(file_path)

                try:
                    total_size = await loop.run_in_executor(None, os.path.getsize, file_path)
                    meta = await loop.run_in_executor(None, mod.extract_metadata, file_path)
                except OSError as exc:
                    logger.warning(f"Skipping upload for '{file_path}': {exc}")
                    err_code = ErrorCode.PATH_NOT_FOUND if isinstance(exc, FileNotFoundError) else ErrorCode.TASK_FAILED
                    progress_callback(task_id, file_name, 0, 0, 'failed', 0, is_folder=False, error_code=err_code)
                    continue

                if isinstance(meta, dict):
                    if conflict_policy and conflict_policy != 'fail':
                        meta['_conflict_policy'] = conflict_policy
                    if target_name:
                        meta['_target_name'] = target_name

                await self.context.controller.add_upload_task_async(
                    task_id, file_path, parent_id, total_size, is_folder=False, file_hash=None, file_details=meta
                )

                progress_callback(task_id, file_name, 0, total_size, 'queued', 0, is_folder=False)

                task = asyncio.create_task(
                    self._upload_single_file(
                        client, task_id, task_id,
                        file_path, parent_id,
                        progress_callback,
                        known_total_size=total_size,
                        known_file_details=meta,
                        is_new_task=True,
                        conflict_policy=conflict_policy,
                        target_name=target_name,
                    )
                )
                self.context.shared_state.active_tasks[task_id] = task
                tasks_to_run.append(task)

            await asyncio.gather(*tasks_to_run, return_exceptions=True)

            await self._finalize_thumbnails_batch(client, [item['task_id'] for item in upload_items])

            await self.context.metadata_manager.sync_db_to_cloud(
                client, self.context.shared_state.group_id, self.context.shared_state.api_id
            )

        finally:
            # Release sync_manager only after the whole batch finishes to avoid mid-upload snapshots
            self.context.db.sync_manager.set_busy(False)
            self.context._trigger_folder_refresh([parent_id])

    async def _restore_completed_sub_progress(
        self,
        main_task_id: str,
        sub_task_id: str,
        file_path: str,
        is_new_task: bool,
        resume_context: Optional[List],
        known_total_size: Optional[int] = None,
    ) -> int:
        """Return previously uploaded byte count when resuming an already-completed sub-task."""
        mod = _facade()
        last_uploaded = mod.fp.compute_completed_parts_bytes(resume_context, known_total_size)
        if is_new_task or resume_context:
            return last_uploaded

        loop = asyncio.get_running_loop()
        try:
            ctrl = self.context.controller
            sub_status = None
            if callable(getattr(type(ctrl), 'get_sub_task_status_async', None)):
                sub_status = await ctrl.get_sub_task_status_async(sub_task_id)
                if sub_status is None and main_task_id == sub_task_id and callable(
                    getattr(type(ctrl), 'get_main_task_status_async', None)
                ):
                    sub_status = await ctrl.get_main_task_status_async(main_task_id)
            else:
                task_info = await ctrl.get_task_async(main_task_id)
                if task_info:
                    if task_info.get('is_folder'):
                        child = task_info.get('child_tasks', {}).get(sub_task_id)
                        if child:
                            sub_status = child.get('status')
                    elif main_task_id == sub_task_id:
                        sub_status = task_info.get('status')
            if sub_status == 'completed':
                return await loop.run_in_executor(None, os.path.getsize, file_path)
        except OSError:
            return 0
        except Exception as e:
            logger.warning(f"Error initializing upload progress for {sub_task_id}: {e}")
        return last_uploaded

    async def _resolve_file_details(
        self, main_task_id: str, sub_task_id: str, known_file_details: Optional[Dict[str, Any]], is_new_task: bool
    ) -> Optional[Dict[str, Any]]:
        """Return known metadata or look up persisted task metadata from QueueRepository."""
        if known_file_details is not None or is_new_task:
            return known_file_details
        ctrl = self.context.controller
        if callable(getattr(type(ctrl), 'get_sub_task_file_details_async', None)):
            return await ctrl.get_sub_task_file_details_async(sub_task_id)
        task_data = await ctrl.get_task_async(main_task_id)
        if not task_data:
            return None
        if task_data.get('is_folder'):
            child = task_data.get('child_tasks', {}).get(sub_task_id)
            return child.get('file_details') if child else None
        if main_task_id == sub_task_id:
            return task_data.get('file_details')
        return None

    def _build_upload_callbacks(
        self,
        main_task_id: str,
        sub_task_id: str,
        initial_uploaded: int,
        progress_callback: Callable,
        pending_chunk_writes: List[asyncio.Future],
    ):
        """Create per-chunk DB persistence, speed-reporting, and preview byte tracking callbacks."""
        last_uploaded = initial_uploaded
        last_update_time = time.time()

        def chunk_cb(part_num, msg_id, part_hash):
            running_loop = asyncio.get_running_loop()
            fut = running_loop.run_in_executor(
                None, self.context.controller.update_progress, main_task_id, sub_task_id, part_num, [msg_id, part_hash]
            )
            pending_chunk_writes.append(fut)

        def ui_cb(current, _total):
            nonlocal last_uploaded, last_update_time
            if current <= last_uploaded:
                return
            delta = current - last_uploaded
            now = time.time()
            time_diff = now - last_update_time
            last_uploaded = current
            last_update_time = now
            speed = delta / time_diff if time_diff > 0 else 0
            task = asyncio.create_task(self.context.controller.update_transferred_bytes(delta))
            self.context.shared_state.background_tasks.add(task)
            task.add_done_callback(self.context.shared_state.background_tasks.discard)
            progress_callback(main_task_id, delta, speed)

        def make_hidden_progress():
            last_preview_uploaded = 0

            def _hidden_progress(current, _total):
                nonlocal last_preview_uploaded
                if current <= last_preview_uploaded:
                    return
                delta = current - last_preview_uploaded
                last_preview_uploaded = current
                task = asyncio.create_task(self.context.controller.update_transferred_bytes(delta))
                self.context.shared_state.background_tasks.add(task)
                task.add_done_callback(self.context.shared_state.background_tasks.discard)

            return _hidden_progress

        return chunk_cb, ui_cb, make_hidden_progress

    async def _upload_single_file(
        self,
        client,
        main_task_id: str,
        sub_task_id: str,
        file_path: str,
        parent_id: int,
        progress_callback: Callable,
        resume_context: Optional[List] = None,
        pre_calculated_hash: Optional[str] = None,
        known_total_size: Optional[int] = None,
        known_file_details: Optional[Dict[str, Any]] = None,
        is_new_task: bool = False,
        semaphore_override: Optional[asyncio.Semaphore] = None,
        external_thumb_bytes: bytes | None = None,
        conflict_policy: str = "fail",
        target_name: Optional[str] = None,
    ):
        """Upload one file (with deduplication, preview generation, chunk dispatch, and DB persistence)."""
        mod = _facade()
        details_dict = known_file_details if isinstance(known_file_details, dict) else {}
        original_file_name = target_name or details_dict.get("_target_name") or os.path.basename(file_path)
        file_name = original_file_name
        policy = conflict_policy if conflict_policy != "fail" else str(details_dict.get("_conflict_policy") or "fail")
        pending_chunk_writes: List[asyncio.Future] = []
        last_uploaded = mod.fp.compute_completed_parts_bytes(resume_context, known_total_size)

        curr_task = asyncio.current_task()
        if curr_task is not None:
            # Custom attributes attached to asyncio.Task and read by PrioritySemaphore.
            curr_task._tdrive_main_task_id = main_task_id  # type: ignore[attr-defined]
            denom = known_total_size if (known_total_size and known_total_size > 0) else 0
            progress_ratio = min(1.0, float(last_uploaded) / float(denom)) if (denom > 0 and last_uploaded > 0) else 0.0
            curr_task._tdrive_progress_ratio = progress_ratio  # type: ignore[attr-defined]
            # Register queued task without overwriting an active parent handle (e.g. resume_transfer)
            existing = self.context.shared_state.active_tasks.get(sub_task_id)
            if existing is None or existing.done():
                self.context.shared_state.active_tasks[sub_task_id] = curr_task
        self.context._active_sub_tasks[main_task_id].add(sub_task_id)
        loop = asyncio.get_running_loop()
        active_sem = semaphore_override or self.context._semaphore
        faststart_tmp_path: Optional[str] = None
        try:
            async with active_sem:
                cancelled_ids = getattr(self.context, "_cancelled_task_ids", None)
                if isinstance(cancelled_ids, set) and main_task_id in cancelled_ids:
                    return
                queue_repo = self.context.controller.queue_repo
                main_status = await loop.run_in_executor(None, queue_repo.get_main_task_status, main_task_id)
                if main_status in ('paused', 'cancelled', 'failed'):
                    progress_callback(main_task_id, file_name, -1, -1, main_status, 0, is_folder=False)
                    return
                if main_status is None and isinstance(queue_repo, QueueRepository):
                    return

                last_uploaded = await self._restore_completed_sub_progress(
                    main_task_id, sub_task_id, file_path, is_new_task, resume_context, known_total_size
                )
                chunk_cb, ui_cb, make_hidden_progress = self._build_upload_callbacks(
                    main_task_id, sub_task_id, last_uploaded, progress_callback, pending_chunk_writes
                )
                doc_preview_task = None
                total_size = known_total_size or 0
                split_files_info = list(resume_context) if resume_context else []
                resumed_part_nums = {
                    item[0] for item in split_files_info if isinstance(item, (list, tuple)) and len(item) >= 1
                }
                newly_uploaded_preview_msg_id = None

                try:
                    self._sync_sleep_inhibition()

                    if not await loop.run_in_executor(None, os.path.exists, file_path):
                        raise FileNotFoundError(f"File not found: {file_path}")

                    # Resolve same-name conflict policies before hashing or uploading chunks.
                    if policy == "skip":
                        find_fn = getattr(self.context.file_repo, "find_file_by_name_in_folder", None)
                        existing_in_folder = (
                            await loop.run_in_executor(None, find_fn, parent_id, file_name)
                            if callable(find_fn)
                            else None
                        )
                        if existing_in_folder is not None:
                            await self.context.controller.mark_sub_task_completed_async(main_task_id, sub_task_id)
                            if main_task_id == sub_task_id:
                                progress_callback(main_task_id, file_name, total_size, total_size, 'completed', 0)
                            return None
                    elif policy == "rename" and is_new_task:
                        unique_fn = getattr(self.context.file_repo, "ensure_unique_file_name", None)
                        if callable(unique_fn):
                            file_name = await loop.run_in_executor(None, unique_fn, parent_id, file_name)

                    mark_xfer = getattr(queue_repo, "mark_task_transferring", None)
                    if callable(mark_xfer):
                        await loop.run_in_executor(None, mark_xfer, main_task_id, sub_task_id, time.time())
                    else:
                        await loop.run_in_executor(
                            None, queue_repo.update_sub_task_status, sub_task_id, "transferring"
                        )
                    progress_callback(main_task_id, file_name, -1, -1, 'transferring', 0, is_folder=False)
                    if main_task_id == sub_task_id:
                        self.context._trigger_folder_refresh([parent_id])

                    upload_source_path = file_path
                    source_file_hash: Optional[str] = None
                    stored_source_hash: Optional[str] = None
                    original_file_hash = pre_calculated_hash
                    # Pass original_file_name (not the pre-renamed UI label) when policy == "rename"
                    # so add_file resolves unique numbering exactly once under the DB lock.
                    db_file_name = original_file_name if policy == "rename" else file_name

                    if (
                        is_new_task
                        and not resume_context
                        and bool(SettingsManager().get("autoFaststartOnUpload", True))
                    ):
                        # Option B: hash pre-remux moov_after_mdat MP4s before remuxing so known
                        # source_hash hits can skip both FFmpeg remux and chunk upload entirely.
                        upload_ext = os.path.splitext(file_path)[1].lower()
                        if (
                            not original_file_hash
                            and upload_ext in FASTSTART_EXTENSIONS
                            and await loop.run_in_executor(None, inspect_mp4_moov_layout, file_path) == "moov_after_mdat"
                        ):
                            pre_remux_hash: str = await loop.run_in_executor(
                                None, mod.crypto_handler.hash_data, file_path
                            )
                            source_file_hash = pre_remux_hash
                            find_by_src_fn = getattr(self.context.file_repo, "find_file_by_source_hash", None)
                            existing_by_source = (
                                await loop.run_in_executor(None, find_by_src_fn, pre_remux_hash)
                                if callable(find_by_src_fn)
                                else None
                            )
                            if existing_by_source:
                                get_meta_fn = getattr(self.context.file_repo, "get_file_content_meta", None)
                                content_meta = (
                                    await loop.run_in_executor(None, get_meta_fn, existing_by_source)
                                    if callable(get_meta_fn)
                                    else None
                                )
                                canonical_hash = (
                                    str(content_meta.get("hash") or "")
                                    if isinstance(content_meta, dict)
                                    else ""
                                ) or pre_remux_hash
                                canonical_size = (
                                    int(content_meta.get("size") or 0)
                                    if isinstance(content_meta, dict)
                                    else 0
                                )
                                await self.context.controller.set_file_hash_async(sub_task_id, canonical_hash)
                                src_size = await loop.run_in_executor(None, os.path.getsize, file_path)
                                dedup_total_size = (
                                    canonical_size
                                    if canonical_size > 0
                                    else (
                                        known_total_size
                                        if (known_total_size is not None and known_total_size > 0)
                                        else src_size
                                    )
                                )
                                await self._try_dedup_upload(
                                    client, main_task_id, sub_task_id, parent_id, db_file_name,
                                    existing_by_source, canonical_hash, dedup_total_size, split_files_info,
                                    last_uploaded, is_new_task, progress_callback,
                                    file_path=file_path,
                                    conflict_policy=policy,
                                )
                                return None

                        candidate_path = await loop.run_in_executor(
                            None, prepare_faststart_upload_file, file_path
                        )
                        if candidate_path:
                            faststart_tmp_path = candidate_path
                            upload_source_path = candidate_path
                            if original_file_hash:
                                # Preserve a caller-supplied pre-remux hash as source_hash and re-hash remuxed bytes.
                                source_file_hash = original_file_hash
                                original_file_hash = None
                            elif not source_file_hash:
                                source_file_hash = await loop.run_in_executor(
                                    None, mod.crypto_handler.hash_data, file_path
                                )
                            stored_source_hash = source_file_hash

                    actual_size = await loop.run_in_executor(None, os.path.getsize, upload_source_path)

                    if (
                        not is_new_task
                        and (original_file_hash or split_files_info)
                        and known_total_size is not None
                        and known_total_size > 0
                        and actual_size != known_total_size
                    ):
                        logger.warning(
                            "Local file size changed during resume for '%s' (expected %s, actual %s); resetting partial upload.",
                            file_path, known_total_size, actual_size,
                        )
                        original_file_hash = None
                        split_files_info = []
                        resumed_part_nums = set()
                        last_uploaded = 0
                        chunk_cb, ui_cb, make_hidden_progress = self._build_upload_callbacks(
                            main_task_id, sub_task_id, 0, progress_callback, pending_chunk_writes
                        )
                        clear_async = getattr(self.context.controller, "clear_progress_parts_async", None)
                        if callable(clear_async):
                            await clear_async(sub_task_id)
                        else:
                            clear_sync = getattr(self.context.controller.queue_repo, "clear_progress_parts", None)
                            if callable(clear_sync):
                                await loop.run_in_executor(None, clear_sync, sub_task_id)
                        total_size = actual_size
                    else:
                        total_size = known_total_size if (known_total_size is not None and known_total_size > 0) else actual_size

                    if not original_file_hash:
                        if upload_source_path == file_path and source_file_hash:
                            original_file_hash = source_file_hash
                        else:
                            computed_hash: str = await loop.run_in_executor(
                                None, mod.crypto_handler.hash_data, upload_source_path
                            )
                            original_file_hash = computed_hash
                        await self.context.controller.set_file_hash_async(sub_task_id, original_file_hash)

                    existing_file_id = await loop.run_in_executor(
                        None, self.context.file_repo.find_file_by_hash, original_file_hash
                    )
                    if existing_file_id:
                        if stored_source_hash:
                            update_src_fn = getattr(self.context.file_repo, "update_file_source_hash", None)
                            if callable(update_src_fn):
                                await loop.run_in_executor(
                                    None, update_src_fn, existing_file_id, stored_source_hash
                                )
                        await self._try_dedup_upload(
                            client, main_task_id, sub_task_id, parent_id, db_file_name,
                            existing_file_id, original_file_hash, total_size, split_files_info,
                            last_uploaded, is_new_task, progress_callback,
                            file_path=file_path,
                            conflict_policy=policy,
                        )
                        return None

                    progress_callback(main_task_id, file_name, -1, -1, 'transferring', 0, is_folder=False)
                    thumb_bytes, preview_bytes, doc_preview_task = await self._generate_upload_previews(
                        upload_source_path, external_thumb_bytes=external_thumb_bytes
                    )

                    preview_msg_id, preview_hash = None, None
                    if preview_bytes:
                        preview_msg_id, preview_hash = await self._upload_preview_payload(
                            client, sub_task_id, preview_bytes, make_hidden_progress(), "preview"
                        )
                        newly_uploaded_preview_msg_id = preview_msg_id

                    from core_app.application.transfer.dispatcher import TransferDispatcher

                    skip_chunk_db_cb = is_new_task and main_task_id != sub_task_id and total_size <= mod.fp.CHUNK_SIZE
                    chunk_senders: dict[int, int] = {}
                    split_files_info = await TransferDispatcher.dispatch_upload(
                        self.context.shared_state, self.context.shared_state.group_id,
                        upload_source_path, original_file_hash,
                        progress_callback=ui_cb,
                        resume_context=split_files_info,
                        chunk_callback=None if skip_chunk_db_cb else chunk_cb,
                        chunk_senders_out=chunk_senders,
                    )
                    if pending_chunk_writes:
                        await asyncio.gather(*pending_chunk_writes, return_exceptions=True)
                        pending_chunk_writes.clear()

                    prev_preview_id = preview_msg_id
                    thumb_bytes, preview_msg_id, preview_hash = await self._finalize_doc_preview(
                        client, sub_task_id, file_path, doc_preview_task, make_hidden_progress,
                        thumb_bytes, preview_msg_id, preview_hash,
                    )
                    if preview_msg_id and preview_msg_id != prev_preview_id:
                        newly_uploaded_preview_msg_id = preview_msg_id

                    preview_ver = (
                        VIDEO_PREVIEW_SPEC_VERSION
                        if preview_msg_id and os.path.splitext(file_name)[1].lower() in VIDEO_THUMBNAIL_EXTENSIONS
                        else None
                    )
                    fid, ui_id, reused_existing = await loop.run_in_executor(
                        None,
                        self._insert_or_dedup_uploaded_file,
                        parent_id, db_file_name, original_file_hash, total_size,
                        preview_msg_id, preview_hash, bool(thumb_bytes),
                        policy,
                        preview_ver,
                        APP_VERSION,
                        stored_source_hash,
                    )
                    await self.context.controller.record_created_artifact_async(main_task_id, 'file', ui_id)
                    if policy == "overwrite":
                        self.context._trigger_folder_refresh([parent_id])

                    if reused_existing:
                        orphan_chunks = [
                            item for item in split_files_info
                            if isinstance(item, (list, tuple)) and len(item) >= 2 and item[0] not in resumed_part_nums
                        ]
                        await self._cleanup_orphan_uploaded_messages(
                            client, orphan_chunks, newly_uploaded_preview_msg_id
                        )
                    else:
                        if thumb_bytes:
                            thumb_mgr = getattr(self.context, "thumb_manager", None)
                            if thumb_mgr is not None and callable(getattr(thumb_mgr, "save_thumbnails", None)):
                                try:
                                    await loop.run_in_executor(None, thumb_mgr.save_thumbnails, {fid: thumb_bytes})
                                except Exception as thumb_exc:
                                    logger.debug("Immediate local thumbnail save failed for %s: %s", fid, thumb_exc)
                            await loop.run_in_executor(
                                None, self.context.controller.queue_repo.add_task_thumbnail,
                                main_task_id, parent_id, fid, thumb_bytes,
                            )

                        file_details = await self._resolve_file_details(
                            main_task_id, sub_task_id, known_file_details, is_new_task
                        )

                        ext = os.path.splitext(file_name)[1].lower()
                        if ext in mod.fp.VIDEO_SUBBLOCK_EXTENSIONS and total_size > 0:
                            subblock_parts = sorted(
                                mod.fp.resolve_video_subblock_parts(upload_source_path, total_size)
                            )
                            if faststart_tmp_path:
                                moov_layout = "faststart"
                            elif ext in FASTSTART_EXTENSIONS:
                                moov_layout = await loop.run_in_executor(
                                    None, inspect_mp4_moov_layout, upload_source_path
                                )
                            else:
                                moov_layout = "non_mp4"
                            file_details = dict(file_details) if file_details else {}
                            file_details.update(
                                {
                                    "sb_parts": subblock_parts,
                                    "moov": moov_layout,
                                }
                            )

                        await self.context.metadata_manager.process_file_transfer(
                            client, self.context.shared_state.api_id,
                            parent_id, fid, split_files_info, metadata=file_details,
                            chunk_senders=chunk_senders,
                        )
                    await self.context.controller.mark_sub_task_completed_async(main_task_id, sub_task_id)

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

                except errors.ItemAlreadyExistsError:
                    logger.warning("Upload blocked because item '%s' already exists in parent %s", file_name, parent_id)
                    orphan_chunks = [
                        item for item in split_files_info
                        if isinstance(item, (list, tuple)) and len(item) >= 2 and item[0] not in resumed_part_nums
                    ]
                    await self._cleanup_orphan_uploaded_messages(client, orphan_chunks, newly_uploaded_preview_msg_id)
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
                except asyncio.CancelledError:
                    logger.info(f"Upload task cancelled: {file_name}")
                    raise
                except Exception as e:
                    if mod.utils.is_network_disconnect_error(e, self.context.shared_state):
                        logger.warning(f"Upload paused due to network disconnect '{file_name}': {e}")
                        pause_fn = getattr(self.context, "pause_for_network_disconnect", None)
                        if callable(pause_fn):
                            pause_fn(main_task_id, file_name, progress_callback)
                        else:
                            await self.context.controller.mark_paused_async(
                                main_task_id, error_code=ErrorCode.CONNECTION_FAILED
                            )
                            progress_callback(
                                main_task_id, file_name, -1, total_size, 'paused', 0,
                                error_code=ErrorCode.CONNECTION_FAILED,
                            )
                        emitter = getattr(self.context.shared_state, "connection_emitter", None)
                        if callable(emitter):
                            emitter("lost")
                        if main_task_id != sub_task_id:
                            cancel_fn = getattr(self.context, "cancel_sibling_sub_tasks", None)
                            if callable(cancel_fn):
                                cancel_fn(main_task_id, exclude_sub_id=sub_task_id)
                        return
                    logger.error(f"File upload error '{file_name}': {e}", exc_info=True)
                    await self.context.controller.mark_sub_task_failed_async(
                        main_task_id, sub_task_id, ErrorCode.TASK_FAILED
                    )
                    progress_callback(
                        main_task_id, file_name, 0, total_size, 'failed', 0, error_code=ErrorCode.TASK_FAILED
                    )
                    if main_task_id != sub_task_id:
                        cancel_fn = getattr(self.context, "cancel_sibling_sub_tasks", None)
                        if callable(cancel_fn):
                            cancel_fn(main_task_id, exclude_sub_id=sub_task_id)
                finally:
                    if doc_preview_task is not None and not doc_preview_task.done():
                        doc_preview_task.cancel()
                        await asyncio.gather(doc_preview_task, return_exceptions=True)
        finally:
            if curr_task is not None and self.context.shared_state.active_tasks.get(sub_task_id) is curr_task:
                del self.context.shared_state.active_tasks[sub_task_id]
            self.context._active_sub_tasks[main_task_id].discard(sub_task_id)
            if main_task_id == sub_task_id:
                self.context._active_sub_tasks.pop(main_task_id, None)
            if faststart_tmp_path:
                try:
                    os.unlink(faststart_tmp_path)
                except FileNotFoundError:
                    pass
                except OSError as cleanup_exc:
                    logger.debug("Faststart temp cleanup failed for %s: %s", faststart_tmp_path, cleanup_exc)
            self._sync_sleep_inhibition()
