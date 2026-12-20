from core_app.core.errors import ErrorCode
import os
import time
import uuid
import asyncio
import logging
import sqlite3
from collections import defaultdict
from typing import List, Dict, Any, Callable, Optional

from core_app.application.transfer.strategies.base_strategy import TransferStrategy
from core_app.core import utils
from core_app.infrastructure.telegram import telegram_comms
from core_app.core import crypto_handler
from core_app.core import errors
from core_app.core.settings_manager import get_localized_text
from core_app.infrastructure.local_fs import file_processor as fp
from core_app.application.file_system.thumbnail.video_generator import VideoThumbnailGenerator
from core_app.application.preview.image.viewer import ImagePreviewer
from core_app.application.transfer.metadata_extractor import extract_metadata
from core_app.infrastructure.database.transfer_db.queue_repository import QueueRepository

logger = logging.getLogger(__name__)


def _to_extended_path(path: str) -> str:
    """Convert a Windows local or UNC path to extended-length \\\\?\\ form without double-prefixing."""
    if os.name != 'nt':
        return path
    if path.startswith('\\\\?\\'):
        return path
    absolute = os.path.abspath(path)
    if absolute.startswith('\\\\?\\'):
        return absolute
    if absolute.startswith('\\\\'):
        return '\\\\?\\UNC\\' + absolute[2:]
    return '\\\\?\\' + absolute

class UploadStrategy(TransferStrategy):
    
    async def start(self, task_type: str, *args, **kwargs):
        if task_type == 'files':
            return await self.upload_files(*args, **kwargs)
        elif task_type == 'folder':
            return await self.upload_folder_recursive(*args, **kwargs)

    async def upload_files(self, parent_id: int, upload_items: List[Dict[str, Any]], progress_callback: Callable):
        client = await utils.ensure_client_connected(self.context.shared_state)
        if not client:
            logger.error("Upload failed: Client not connected.")
            for item in upload_items:
                progress_callback(item['task_id'], os.path.basename(item['local_path']), 0, 0, 'failed', 0, error_code=ErrorCode.CONNECTION_FAILED)
            return

        self.context.db.sync_manager.set_busy(True)
        
        try:
            loop = asyncio.get_running_loop()
            tasks_to_run = []
            for item in upload_items:
                task_id = item['task_id']
                file_path = item['local_path']
                file_name = os.path.basename(file_path)
                
                try:
                    total_size = await loop.run_in_executor(None, os.path.getsize, file_path)
                    meta = await loop.run_in_executor(None, extract_metadata, file_path)
                except OSError as exc:
                    logger.warning(f"Skipping upload for '{file_path}': {exc}")
                    err_code = ErrorCode.PATH_NOT_FOUND if isinstance(exc, FileNotFoundError) else ErrorCode.TASK_FAILED
                    progress_callback(task_id, file_name, 0, 0, 'failed', 0, is_folder=False, error_code=err_code)
                    continue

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
                        is_new_task=True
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

    def _scan_local_tree(
        self, local_folder_path: str
    ) -> tuple[int, list[tuple[str, int]], list[tuple[str, list[str]]]]:
        """Single-pass walk collecting total size, normalized file tuples, and directory hierarchy."""
        total = 0
        files_list = []
        dir_walk_entries: list[tuple[str, list[str]]] = []
        scan_path = _to_extended_path(local_folder_path)
        for root, dirs, files in os.walk(scan_path):
            dir_walk_entries.append((root, list(dirs)))
            for f in files:
                full_path = os.path.join(root, f)
                try:
                    f_size = os.path.getsize(full_path)
                    total += f_size
                    stored_path = self.context._normalize_path(full_path)
                    files_list.append((stored_path, f_size))
                except OSError as e:
                    logger.warning(f"[SizeCalc] Skipping file due to error: {full_path} - {e}")
        return total, files_list, dir_walk_entries

    def _scan_local_folder(self, local_folder_path: str) -> tuple[int, list[tuple[str, int]]]:
        """Walk local_folder_path (with Windows long-path support) and collect normalized files and sizes."""
        total, files_list, _ = self._scan_local_tree(local_folder_path)
        return total, files_list

    async def _ensure_remote_folder_hierarchy(
        self,
        parent_id: int,
        local_folder_path: str,
        base_folder_name: str,
        main_task_id: str,
        dir_walk_entries: Optional[list[tuple[str, list[str]]]] = None,
    ) -> dict[str, int]:
        """Create root and nested remote folders idempotently inside one WAL batch."""
        loop = asyncio.get_running_loop()
        if dir_walk_entries is None:
            scan_path_structure = _to_extended_path(local_folder_path)
            dir_walk_entries = await loop.run_in_executor(
                None, lambda: [(root, list(dirs)) for root, dirs, _ in os.walk(scan_path_structure)]
            )

        local_folder_normalized = self.context._normalize_path(local_folder_path).lower()

        def _create_hierarchy_sync() -> tuple[dict[str, int], list[int]]:
            created_folder_ids: list[int] = []
            with self.context.db.batch_write():
                try:
                    root_remote_id = self.context.folder_repo.add_folder(parent_id, base_folder_name)
                    created_folder_ids.append(root_remote_id)
                except errors.ItemAlreadyExistsError:
                    existing = self.context.folder_repo.get_folder_contents(parent_id)
                    found = next((f for f in existing['folders'] if f['name'] == base_folder_name), None)
                    if not found:
                        raise Exception(
                            get_localized_text("errors.FOLDER_EXISTS_NOT_FOUND", "Folder already exists but could not be found.")
                        )
                    root_remote_id = found['id']

                path_to_remote_id = {local_folder_normalized: root_remote_id}
                for root, dirs in dir_walk_entries:
                    current_remote_id = path_to_remote_id.get(self.context._normalize_path(root).lower())
                    if current_remote_id is None:
                        continue
                    for d in dirs:
                        local_dir_key = self.context._normalize_path(os.path.join(root, d)).lower()
                        try:
                            new_folder_id = self.context.folder_repo.add_folder(current_remote_id, d)
                            created_folder_ids.append(new_folder_id)
                            path_to_remote_id[local_dir_key] = new_folder_id
                        except errors.ItemAlreadyExistsError:
                            contents = self.context.folder_repo.get_folder_contents(current_remote_id)
                            found = next((f for f in contents['folders'] if f['name'] == d), None)
                            if found:
                                path_to_remote_id[local_dir_key] = found['id']

            return path_to_remote_id, created_folder_ids

        path_to_remote_id, created_folder_ids = await loop.run_in_executor(None, _create_hierarchy_sync)
        for fid in created_folder_ids:
            await self.context.controller.record_created_artifact_async(main_task_id, 'folder', fid)

        return path_to_remote_id

    async def _build_folder_upload_tasks(
        self,
        client,
        main_task_id: str,
        base_folder_name: str,
        parent_id: int,
        total_size: int,
        file_list: list[tuple[str, int]],
        path_to_remote_id: dict[str, int],
        progress_callback: Callable,
    ) -> tuple[list, int]:
        """Extract metadata, queue bulk child tasks in DB, and return coroutines plus verified total size."""
        loop = asyncio.get_running_loop()
        valid_files = []
        for file_path, f_size in file_list:
            file_dir = self.context._normalize_path(os.path.dirname(file_path)).lower()
            target_parent_id = path_to_remote_id.get(file_dir)
            if target_parent_id:
                valid_files.append((file_path, f_size, target_parent_id))
            else:
                logger.warning(f"[TaskGen] Skipping file {file_path} because parent folder ID not found.")

        meta_sem = asyncio.Semaphore(8)

        async def _extract_bounded(fp_path: str):
            async with meta_sem:
                return await loop.run_in_executor(None, extract_metadata, fp_path)

        metas = await asyncio.gather(
            *(_extract_bounded(fp_path) for fp_path, _, _ in valid_files)
        ) if valid_files else []

        base_concurrency = getattr(self.context, "concurrency_limit", 3)
        effective_base = base_concurrency if isinstance(base_concurrency, int) and base_concurrency > 0 else 3
        small_file_sem = asyncio.Semaphore(max(effective_base * 4, 12))

        child_tasks_map = {}
        tasks_to_run = []
        real_total_size = 0

        for (file_path, f_size, target_parent_id), meta in zip(valid_files, metas):
            sub_task_id = str(uuid.uuid4())
            real_total_size += f_size
            child_tasks_map[sub_task_id] = {
                "file_path": file_path,
                "parent_id": target_parent_id,
                "total_size": f_size,
                "file_details": meta,
                "status": "queued"
            }
            tasks_to_run.append(
                self._upload_single_file(
                    client, main_task_id, sub_task_id,
                    file_path, target_parent_id,
                    progress_callback,
                    known_total_size=f_size,
                    known_file_details=meta,
                    is_new_task=True,
                    semaphore_override=small_file_sem if f_size <= fp.CHUNK_SIZE else None
                )
            )

        if real_total_size != total_size:
            await self.context.controller.update_task_total_size_async(main_task_id, real_total_size)
            total_size = real_total_size
            progress_callback(main_task_id, base_folder_name, 0, total_size, 'transferring', 0)

        await self.context.controller.add_child_tasks_bulk_async(main_task_id, child_tasks_map)
        return tasks_to_run, total_size

    async def upload_folder_recursive(self, parent_id: int, local_folder_path: str, main_task_id: str, progress_callback: Callable):
        """Recursively upload a local directory while preserving hierarchy and batching DB snapshots."""
        base_folder_name = os.path.basename(local_folder_path)
        logger.info(f"Starting folder upload: '{local_folder_path}' (Task: {main_task_id})")
        self.context.shared_state.active_tasks[main_task_id] = asyncio.current_task()
        self._sync_sleep_inhibition()
        self.context.db.sync_manager.set_busy(True)

        try:
            loop = asyncio.get_running_loop()
            total_size, file_list, dir_walk_entries = await loop.run_in_executor(None, self._scan_local_tree, local_folder_path)

            await self.context.controller.add_upload_task_async(
                main_task_id, local_folder_path, parent_id, total_size, is_folder=True
            )
            progress_callback(main_task_id, base_folder_name, 0, total_size, 'queued', 0, is_folder=True)

            client = await utils.ensure_client_connected(self.context.shared_state)
            if not client:
                await self.context.controller.mark_failed_async(main_task_id, ErrorCode.CLIENT_NOT_CONNECTED)
                progress_callback(main_task_id, base_folder_name, 0, 0, 'failed', 0, error_code=ErrorCode.CLIENT_NOT_CONNECTED)
                return

            try:
                path_to_remote_id = await self._ensure_remote_folder_hierarchy(
                    parent_id, local_folder_path, base_folder_name, main_task_id, dir_walk_entries=dir_walk_entries
                )
                self.context._trigger_folder_refresh([parent_id, -1])

                tasks_to_run, total_size = await self._build_folder_upload_tasks(
                    client, main_task_id, base_folder_name, parent_id, total_size,
                    file_list, path_to_remote_id, progress_callback
                )
                progress_callback(main_task_id, base_folder_name, -1, total_size, 'transferring', 0)

                results = await asyncio.gather(*tasks_to_run, return_exceptions=True)
                for res in results:
                    if isinstance(res, Exception):
                        logger.error(f"Sub-task failed: {res}")

                affected_folders = list(set(path_to_remote_id.values())) + [parent_id]
                self.context._trigger_folder_refresh(affected_folders)
                await self._finalize_thumbnails(client, main_task_id)

                ctrl = self.context.controller
                status_fn = getattr(type(ctrl), 'get_main_task_status_async', None)
                if callable(status_fn):
                    task_status = await ctrl.get_main_task_status_async(main_task_id)
                else:
                    task_info = await ctrl.get_task_async(main_task_id)
                    task_status = task_info.get('status') if task_info else None
                if task_status not in ('cancelled', 'paused'):
                    await self.context.metadata_manager.sync_db_to_cloud(
                        client, self.context.shared_state.group_id, self.context.shared_state.api_id
                    )
                if task_status and task_status not in ['cancelled', 'failed', 'paused']:
                    await self.context.controller.mark_sub_task_completed_async(main_task_id, main_task_id)
                    progress_callback(main_task_id, base_folder_name, total_size, total_size, 'completed', 0)
                    self.context.watcher.add_watch(main_task_id, parent_id, 'remote')

            except asyncio.CancelledError:
                logger.info(f"Folder upload cancelled/paused: {main_task_id}")
                raise
            except Exception as e:
                logger.error(f"Folder upload failed: {e}", exc_info=True)
                await self.context.controller.mark_failed_async(main_task_id, ErrorCode.TASK_FAILED)
                progress_callback(main_task_id, base_folder_name, 0, 0, 'failed', 0, error_code=ErrorCode.TASK_FAILED)
        finally:
            if main_task_id in self.context.shared_state.active_tasks:
                del self.context.shared_state.active_tasks[main_task_id]
            self.context._active_sub_tasks.pop(main_task_id, None)
            self._sync_sleep_inhibition()
            # Release sync_manager only after the folder upload completes to avoid mid-upload DB snapshots
            self.context.db.sync_manager.set_busy(False)

    async def _restore_completed_sub_progress(
        self, main_task_id: str, sub_task_id: str, file_path: str, is_new_task: bool, resume_context: Optional[List]
    ) -> int:
        """Return previously uploaded byte count when resuming an already-completed sub-task."""
        last_uploaded = len(resume_context) * fp.CHUNK_SIZE if resume_context else 0
        if is_new_task or resume_context:
            return last_uploaded

        loop = asyncio.get_running_loop()
        try:
            ctrl = self.context.controller
            sub_status = None
            if callable(getattr(type(ctrl), 'get_sub_task_status_async', None)):
                sub_status = await ctrl.get_sub_task_status_async(sub_task_id)
                if sub_status is None and main_task_id == sub_task_id and callable(getattr(type(ctrl), 'get_main_task_status_async', None)):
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
    ) -> None:
        """Handle sec-upload deduplication and idempotent resume reconciliation for existing file hashes."""
        loop = asyncio.get_running_loop()
        logger.debug(f"Sec-upload (Deduplication) triggered for {file_name}")
        try:
            def _dedup_add():
                fid, ui_id = self.context.file_repo.add_file(parent_id, file_name, time.time(), file_id=existing_file_id)
                self.context.controller.record_created_artifact(main_task_id, 'file', ui_id)
                return fid

            await loop.run_in_executor(None, _dedup_add)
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
                expected_parts = max(1, (total_size + fp.CHUNK_SIZE - 1) // fp.CHUNK_SIZE) if total_size > 0 else 0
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

            await self.context.controller.mark_sub_task_failed_async(main_task_id, sub_task_id, ErrorCode.ITEM_ALREADY_EXISTS)
            progress_callback(main_task_id, file_name, 0, total_size, 'failed', 0, error_code=ErrorCode.ITEM_ALREADY_EXISTS)
            if main_task_id != sub_task_id:
                cancel_fn = getattr(self.context, "cancel_sibling_sub_tasks", None)
                if callable(cancel_fn):
                    cancel_fn(main_task_id, exclude_sub_id=sub_task_id)

    @staticmethod
    def _encode_external_thumbnail(raw_bytes: bytes) -> Optional[bytes]:
        """Validate and normalize external source thumbnail bytes into a bounded JPEG thumbnail."""
        if not raw_bytes:
            return None
        import io
        from PIL import Image

        try:
            with Image.open(io.BytesIO(raw_bytes)) as img:
                img = img.convert("RGB")
                img.thumbnail((480, 480), Image.Resampling.LANCZOS)
                out = io.BytesIO()
                img.save(out, format="JPEG", quality=80, optimize=True)
                return out.getvalue()
        except Exception as exc:
            logger.debug(f"Invalid external thumbnail bytes ignored: {exc}")
            return None

    async def _generate_upload_previews(
        self,
        file_path: str,
        external_thumb_bytes: bytes | None = None,
        external_only: bool = False,
    ):
        """Prepare thumbnail bytes, inline preview bytes, or background PDF preview task by extension."""
        loop = asyncio.get_running_loop()
        if external_thumb_bytes:
            encoded_thumb = await loop.run_in_executor(None, self._encode_external_thumbnail, external_thumb_bytes)
            if encoded_thumb:
                return encoded_thumb, None, None
        if external_only:
            return None, None, None
        ext = os.path.splitext(file_path)[1].lower()
        if ext in {'.jpg', '.jpeg', '.png', '.gif', '.bmp', '.webp', '.ico', '.tiff'}:
            thumb_bytes, preview_bytes = await loop.run_in_executor(
                None, lambda p: ImagePreviewer.generate_preview_and_thumbnail(p)[::-1], file_path
            )
            return thumb_bytes, preview_bytes, None
        if ext in {'.mp4', '.avi', '.mkv', '.mov', '.wmv', '.webm', '.flv'}:
            thumb_bytes = await loop.run_in_executor(None, VideoThumbnailGenerator.generate, file_path)
            return thumb_bytes, None, None
        if ext == '.pdf':
            doc_preview_task = asyncio.create_task(UploadStrategy._generate_pdf_preview_async(file_path, ext))
            return None, None, doc_preview_task
        return None, None, None

    async def _upload_preview_payload(
        self, client, sub_task_id: str, payload_bytes: bytes, hidden_progress_fn: Callable, label: str
    ) -> tuple[Optional[int], Optional[str]]:
        """Hash, encrypt-upload, and persist a preview asset message ID for an upload task."""
        loop = asyncio.get_running_loop()
        preview_hash = await loop.run_in_executor(None, crypto_handler.hash_bytes, payload_bytes)
        upload_group_index, target_upload_group_id = utils.get_upload_target(
            self.context.shared_state, self.context.shared_state.group_id
        )
        logger.debug(f"Upload {label}: target_group={target_upload_group_id} (idx={upload_group_index})")
        preview_upload_info = await telegram_comms.upload_data_as_file(
            client, target_upload_group_id, payload_bytes, preview_hash,
            progress_callback=hidden_progress_fn
        )
        preview_msg_id = None
        if preview_upload_info:
            raw_preview_msg_id = preview_upload_info[0][1]
            preview_msg_id = utils.encode_global_msg_id(upload_group_index, raw_preview_msg_id)
            logger.debug(f"Upload {label}: encoded preview_msg_id -> global_id={preview_msg_id}")
            self.context.shared_state.current_group_msg_count += len(preview_upload_info)
            await telegram_comms.check_and_rotate_group_if_needed(self.context.shared_state)
            await self.context.controller.set_preview_msg_id_async(sub_task_id, preview_msg_id)
        return preview_msg_id, preview_hash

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

    async def _finalize_doc_preview(
        self, client, sub_task_id: str, file_path: str, doc_preview_task, make_hidden_progress: Callable,
        thumb_bytes, preview_msg_id, preview_hash
    ):
        """Await deferred document preview generation and upload its PDF preview if produced."""
        if not doc_preview_task:
            return thumb_bytes, preview_msg_id, preview_hash
        preview_result = None
        try:
            preview_result = await doc_preview_task
        except Exception as exc:
            logger.warning(f"Document preview failed for {file_path}: {exc}")
        if preview_result:
            preview_pdf_bytes, doc_thumb_bytes, _source_hash = preview_result
            thumb_bytes = doc_thumb_bytes
            if preview_pdf_bytes:
                preview_msg_id, preview_hash = await self._upload_preview_payload(
                    client, sub_task_id, preview_pdf_bytes, make_hidden_progress(), "doc_preview"
                )
        return thumb_bytes, preview_msg_id, preview_hash

    async def _cleanup_orphan_uploaded_messages(
        self, client, split_files_info: Optional[List], preview_msg_id: Optional[int]
    ) -> None:
        """Delete orphaned Telegram chunks/previews when a fresh upload fails or hits concurrent dedup."""
        if not client:
            return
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
                g_idx, raw_id = utils.decode_global_msg_id(global_msg_id)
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

    def _insert_or_dedup_uploaded_file(
        self, parent_id: int, file_name: str, file_hash: str, total_size: float,
        preview_msg_id, preview_hash, has_thumb: bool,
    ):
        """Insert file record into main_db, reusing existing file_id on concurrent hash collision."""
        try:
            fid, ui_id = self.context.file_repo.add_file(
                parent_id, file_name, time.time(),
                file_hash=file_hash, size=total_size,
                preview_msg_id=preview_msg_id, preview_hash=preview_hash,
                map_msg_id=None, has_thumb=has_thumb,
            )
            return fid, ui_id, False
        except sqlite3.IntegrityError:
            existing_id = self.context.file_repo.find_file_by_hash(file_hash)
            if existing_id:
                fid, ui_id = self.context.file_repo.add_file(
                    parent_id, file_name, time.time(), file_id=existing_id
                )
                return fid, ui_id, True
            raise

    async def _upload_single_file(self, client, main_task_id: str, sub_task_id: str,
                                  file_path: str, parent_id: int, 
                                  progress_callback: Callable,
                                  resume_context: List = None, pre_calculated_hash: str = None,
                                  known_total_size: int = None,
                                  known_file_details: Dict[str, Any] = None,
                                  is_new_task: bool = False,
                                  semaphore_override: asyncio.Semaphore = None,
                                  external_thumb_bytes: bytes | None = None):
        """Upload one file (with deduplication, preview generation, chunk dispatch, and DB persistence)."""
        file_name = os.path.basename(file_path)
        pending_chunk_writes: List[asyncio.Future] = []
        last_uploaded = len(resume_context) * fp.CHUNK_SIZE if resume_context else 0

        curr_task = asyncio.current_task()
        if curr_task is not None:
            curr_task._tdrive_main_task_id = main_task_id
            # Register queued task without overwriting an active parent handle (e.g. resume_transfer)
            existing = self.context.shared_state.active_tasks.get(sub_task_id)
            if existing is None or existing.done():
                self.context.shared_state.active_tasks[sub_task_id] = curr_task
        self.context._active_sub_tasks[main_task_id].add(sub_task_id)
        loop = asyncio.get_running_loop()
        active_sem = semaphore_override or self.context._semaphore
        try:
            async with active_sem:
                cancelled_ids = getattr(self.context, "_cancelled_task_ids", None)
                if isinstance(cancelled_ids, set) and main_task_id in cancelled_ids:
                    return
                queue_repo = self.context.controller.queue_repo
                main_status = await loop.run_in_executor(None, queue_repo.get_main_task_status, main_task_id)
                if main_status in ('paused', 'cancelled', 'failed'):
                    return
                if main_status is None and isinstance(queue_repo, QueueRepository):
                    return

                last_uploaded = await self._restore_completed_sub_progress(
                    main_task_id, sub_task_id, file_path, is_new_task, resume_context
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

                    await loop.run_in_executor(None, self.context.controller.queue_repo.update_sub_task_status, sub_task_id, "transferring")
                    if main_task_id == sub_task_id:
                        self.context._trigger_folder_refresh([parent_id])

                    actual_size = await loop.run_in_executor(None, os.path.getsize, file_path)
                    original_file_hash = pre_calculated_hash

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
                        original_file_hash = await loop.run_in_executor(None, crypto_handler.hash_data, file_path)
                        await self.context.controller.set_file_hash_async(sub_task_id, original_file_hash)

                    existing_file_id = await loop.run_in_executor(None, self.context.file_repo.find_file_by_hash, original_file_hash)
                    if existing_file_id:
                        await self._try_dedup_upload(
                            client, main_task_id, sub_task_id, parent_id, file_name,
                            existing_file_id, original_file_hash, total_size, split_files_info,
                            last_uploaded, is_new_task, progress_callback
                        )
                        return None

                    progress_callback(main_task_id, file_name, -1, -1, 'transferring', 0, is_folder=False)
                    thumb_bytes, preview_bytes, doc_preview_task = await self._generate_upload_previews(
                        file_path, external_thumb_bytes=external_thumb_bytes
                    )

                    preview_msg_id, preview_hash = None, None
                    if preview_bytes:
                        preview_msg_id, preview_hash = await self._upload_preview_payload(
                            client, sub_task_id, preview_bytes, make_hidden_progress(), "preview"
                        )
                        newly_uploaded_preview_msg_id = preview_msg_id

                    from core_app.application.transfer.dispatcher import TransferDispatcher

                    skip_chunk_db_cb = is_new_task and main_task_id != sub_task_id and total_size <= fp.CHUNK_SIZE
                    split_files_info = await TransferDispatcher.dispatch_upload(
                        self.context.shared_state, self.context.shared_state.group_id, file_path, original_file_hash,
                        progress_callback=ui_cb,
                        resume_context=split_files_info,
                        chunk_callback=None if skip_chunk_db_cb else chunk_cb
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

                    fid, ui_id, reused_existing = await loop.run_in_executor(
                        None,
                        self._insert_or_dedup_uploaded_file,
                        parent_id, file_name, original_file_hash, total_size,
                        preview_msg_id, preview_hash, bool(thumb_bytes),
                    )
                    await self.context.controller.record_created_artifact_async(main_task_id, 'file', ui_id)

                    if reused_existing:
                        orphan_chunks = [
                            item for item in split_files_info
                            if isinstance(item, (list, tuple)) and len(item) >= 2 and item[0] not in resumed_part_nums
                        ]
                        await self._cleanup_orphan_uploaded_messages(client, orphan_chunks, newly_uploaded_preview_msg_id)
                    else:
                        if thumb_bytes:
                            await loop.run_in_executor(
                                None, self.context.controller.queue_repo.add_task_thumbnail, main_task_id, parent_id, fid, thumb_bytes
                            )

                        file_details = await self._resolve_file_details(main_task_id, sub_task_id, known_file_details, is_new_task)

                        await self.context.metadata_manager.process_file_transfer(
                            client, self.context.shared_state.api_id,
                            parent_id, fid, split_files_info, metadata=file_details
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
                    logger.error(f"File upload error '{file_name}': {e}", exc_info=True)
                    await self.context.controller.mark_sub_task_failed_async(main_task_id, sub_task_id, ErrorCode.TASK_FAILED)
                    progress_callback(main_task_id, file_name, 0, total_size, 'failed', 0, error_code=ErrorCode.TASK_FAILED)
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
            self._sync_sleep_inhibition()

    async def _finalize_thumbnails(self, client, main_task_id: str):
        try:
            loop = asyncio.get_running_loop()
            logger.debug(f"Processing thumbnails for task {main_task_id}...")
            thumbs = await loop.run_in_executor(None, self.context.controller.queue_repo.get_task_thumbnails, main_task_id)
            
            if thumbs:
                thumbs_by_folder = defaultdict(dict)
                for item in thumbs:
                    thumbs_by_folder[item['target_folder_id']][item['file_id']] = item['thumbnail_blob']
                
                for f_id, new_thumbs_map in thumbs_by_folder.items():
                    # Delegate thread-safe update to MetadataManager
                    await self.context.metadata_manager.update_folder_thumbnails(
                        client, 
                        self.context.shared_state.group_id, 
                        f_id, 
                        new_thumbs_map,
                        self.context.thumb_manager
                    )
                
                await loop.run_in_executor(None, self.context.controller.queue_repo.delete_task_thumbnails, main_task_id)
                
        except Exception as e:
            logger.error(f"Error during thumbnail DB sync for task {main_task_id}: {e}", exc_info=True)

    async def _finalize_thumbnails_batch(self, client, main_task_ids: List[str]) -> None:
        """Merge pending thumbnails across tasks by target folder and update folders concurrently."""
        if not main_task_ids:
            return
        try:
            loop = asyncio.get_running_loop()

            def _load_all_thumbs():
                loaded: list[tuple[str, list[dict]]] = []
                for tid in main_task_ids:
                    rows = self.context.controller.queue_repo.get_task_thumbnails(tid)
                    if rows:
                        loaded.append((tid, rows))
                return loaded

            task_thumbs = await loop.run_in_executor(None, _load_all_thumbs)
            if not task_thumbs:
                return

            thumbs_by_folder: Dict[int, Dict[int, bytes]] = defaultdict(dict)
            folders_by_task: Dict[str, set[int]] = {}
            for tid, rows in task_thumbs:
                folder_set: set[int] = set()
                for item in rows:
                    f_id = item['target_folder_id']
                    thumbs_by_folder[f_id][item['file_id']] = item['thumbnail_blob']
                    folder_set.add(f_id)
                folders_by_task[tid] = folder_set

            sem = asyncio.Semaphore(4)

            async def _update_folder(f_id: int, new_thumbs_map: dict):
                async with sem:
                    await self.context.metadata_manager.update_folder_thumbnails(
                        client,
                        self.context.shared_state.group_id,
                        f_id,
                        new_thumbs_map,
                        self.context.thumb_manager,
                    )

            folder_items = list(thumbs_by_folder.items())
            results = await asyncio.gather(
                *(_update_folder(f_id, tmap) for f_id, tmap in folder_items),
                return_exceptions=True,
            )
            failed_folders: set[int] = set()
            for (f_id, _), res in zip(folder_items, results):
                if isinstance(res, BaseException):
                    failed_folders.add(f_id)
                    logger.error(f"Error updating folder thumbnails for folder {f_id}: {res}")

            succeeded_task_ids = [
                tid for tid, f_ids in folders_by_task.items() if f_ids.isdisjoint(failed_folders)
            ]
            if succeeded_task_ids:
                def _delete_succeeded():
                    for tid in succeeded_task_ids:
                        self.context.controller.queue_repo.delete_task_thumbnails(tid)

                await loop.run_in_executor(None, _delete_succeeded)
        except Exception as e:
            logger.error(f"Error during batched thumbnail DB sync: {e}", exc_info=True)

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

        msgs_by_group = defaultdict(set)
        for global_msg_id in message_ids:
            try:
                g_idx, raw_id = utils.decode_global_msg_id(global_msg_id)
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
        client = await utils.ensure_client_connected(self.context.shared_state)
        if not client: return

        # Suppress DB sync during batch cleanup
        self.context.db.sync_manager.set_busy(True)
        
        message_ids_to_delete = []
        affected_parents = set()

        try:
            # Clean up created DB artifacts via Metadata Manager (handles map cleanup)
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
                                if res: results.append(res)
                            elif artifact['artifact_type'] == 'folder':
                                res_list = self.context.trash_repo.remove_folder(artifact['db_id'])
                                results.extend(res_list)
                        except Exception as e:
                            logger.warning(f"Cleanup: failed to remove DB artifact {artifact.get('artifact_type', '?')} {artifact.get('db_id', '?')}: {e}")
                    return results

                deletion_results = await self.context.shared_state.loop.run_in_executor(None, _cleanup_db_items)
                
                # Collect affected parents for list refresh
                for res in deletion_results:
                    if res.get('parent_id'):
                        affected_parents.add(res['parent_id'])
                
                # Process cloud map cleanup
                await self.context.metadata_manager.handle_deletion(client, self.context.shared_state.group_id, self.context.shared_state.api_id, deletion_results)
                
                # Collect extra msg ids (thumbs, previews etc)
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
            self.context.db.sync_manager.set_busy(False) # Release and trigger ONE sync
                    
        logger.debug("Cleanup completed successfully.")
        
        refresh_ids = list(affected_parents) + [-1]
        
        # Check parent_id (upload) or db_id (download)
        main_remote_id = task_info.get('parent_id') or task_info.get('db_id')
        if main_remote_id:
            refresh_ids.append(main_remote_id)
        
        self.context._trigger_folder_refresh(refresh_ids)

    @staticmethod
    async def _generate_pdf_preview_async(file_path: str, ext: str):
        from core_app.application.preview.document.viewer import generate_pdf_preview
        import asyncio
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, generate_pdf_preview, file_path, ext)
