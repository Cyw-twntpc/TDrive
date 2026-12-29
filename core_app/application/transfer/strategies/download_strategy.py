from core_app.core.errors import ErrorCode
import os
import uuid
import time
import asyncio
import inspect
import logging
from typing import List, Dict, Any, Callable, Optional

from core_app.application.transfer.strategies.base_strategy import TransferStrategy
from core_app.core import utils
from core_app.infrastructure.database.transfer_db.queue_repository import QueueRepository
from core_app.infrastructure.local_fs import file_processor as fp

logger = logging.getLogger(__name__)

class DownloadStrategy(TransferStrategy):

    async def start(self, task_type: str, *args, **kwargs):
        # We only have one entry point for download in original service
        return await self.download_items(*args, **kwargs)

    async def download_items(self, items: List[Dict], destination_dir: str, progress_callback: Callable):
        client = await utils.ensure_client_connected(self.context.shared_state)
        if not client:
            logger.warning("Download paused: Client not connected.")
            for item in items:
                progress_callback(item['task_id'], item.get('name', ''), 0, 0, 'paused', 0, error_code=ErrorCode.CONNECTION_FAILED)
            return

        loop = asyncio.get_running_loop()
        tasks_to_run: List[Any] = []
        single_file_entries = []
        reserved_paths: set[str] = set()
        for item in items:
            if item['type'] == 'folder':
                tasks_to_run.append(
                    self._download_folder(
                        client, item['task_id'], item, destination_dir, progress_callback, reserved_paths=reserved_paths
                    )
                )
            else:
                task_id = item['task_id']
                db_id = item['db_id']
                try:
                    file_details_basic = await loop.run_in_executor(None, self.context.file_repo.get_file_details, db_id)
                except Exception as exc:
                    logger.error(f"Download failed fetching file details for db_id={db_id}: {exc}")
                    file_details_basic = None
                if not file_details_basic:
                    progress_callback(task_id, item.get('name', ''), 0, 0, 'failed', 0, error_code=ErrorCode.TASK_FAILED)
                    continue
                single_file_entries.append((item, file_details_basic))

        chunked_entries = [
            basic['file_id']
            for _, basic in single_file_entries
            if basic.get('forward_key') is None
        ]
        chunks_by_fid = {}
        mm = self.context.metadata_manager
        if len(chunked_entries) > 1 and callable(getattr(type(mm), 'get_files_chunks_batch', None)):
            try:
                chunks_by_fid = await mm.get_files_chunks_batch(
                    client,
                    self.context.shared_state.api_id,
                    chunked_entries,
                )
            except Exception as batch_err:
                logger.warning(f"Batch chunk lookup failed; falling back to per-file lookup: {batch_err}")
                chunks_by_fid = {}

        for item, file_details_basic in single_file_entries:
            task_id = item['task_id']
            db_id = item['db_id']
            file_id = file_details_basic['file_id']
            forward_key = file_details_basic.get('forward_key')
            try:
                if forward_key:
                    chunks = []
                elif file_id in chunks_by_fid:
                    chunks = chunks_by_fid[file_id]
                else:
                    chunks = await mm.get_file_chunks(client, self.context.shared_state.api_id, file_id)

                file_details = {
                    "name": file_details_basic['name'],
                    "size": file_details_basic['size'],
                    "hash": file_details_basic['hash'],
                    "forward_key": forward_key,
                    "chunks": [{"part_num": c[0], "message_id": c[1], "part_hash": c[2]} for c in chunks]
                }

                conflict_policy = str(item.get("conflict_policy") or "rename")
                if conflict_policy == "skip":
                    safe_name = fp.sanitize_local_filename(file_details['name'])
                    candidate_path = os.path.join(destination_dir, safe_name)
                    if await asyncio.to_thread(os.path.exists, candidate_path):
                        progress_callback(
                            task_id, file_details['name'], file_details['size'], file_details['size'],
                            'completed', 0, is_folder=False,
                        )
                        continue
                    norm_candidate = os.path.normcase(os.path.abspath(candidate_path))
                    if norm_candidate in reserved_paths:
                        save_path = await loop.run_in_executor(
                            None, fp.get_unique_filepath, destination_dir, file_details['name'], reserved_paths
                        )
                    else:
                        reserved_paths.add(norm_candidate)
                        save_path = candidate_path
                elif conflict_policy == "overwrite":
                    safe_name = fp.sanitize_local_filename(file_details['name'])
                    candidate_path = os.path.join(destination_dir, safe_name)
                    norm_candidate = os.path.normcase(os.path.abspath(candidate_path))
                    if norm_candidate in reserved_paths:
                        # Avoid two items in the same batch clobbering the same .tdrive.part temp file.
                        save_path = await loop.run_in_executor(
                            None, fp.get_unique_filepath, destination_dir, file_details['name'], reserved_paths
                        )
                    else:
                        reserved_paths.add(norm_candidate)
                        save_path = candidate_path
                else:
                    save_path = await loop.run_in_executor(
                        None, fp.get_unique_filepath, destination_dir, file_details['name'], reserved_paths
                    )

                await self.context.controller.add_download_task_async(
                    task_id, db_id, save_path, file_details['size'], is_folder=False, file_details=file_details
                )

                progress_callback(task_id, file_details['name'], 0, file_details['size'], 'queued', 0, is_folder=False)

                task = asyncio.create_task(
                    self._download_single_item(
                        client, task_id, task_id,
                        save_path, file_details,
                        progress_callback,
                        is_new_task=True
                    )
                )
                self.context.shared_state.active_tasks[task_id] = task
                tasks_to_run.append(task)
            except Exception as setup_err:
                logger.error(f"Failed to prepare download task {task_id} ({file_details_basic.get('name', '')}): {setup_err}", exc_info=True)
                try:
                    await self.context.controller.mark_failed_async(task_id, ErrorCode.TASK_FAILED)
                except Exception as mark_err:
                    logger.debug(f"Failed to mark setup error for {task_id}: {mark_err}")
                progress_callback(
                    task_id, file_details_basic.get('name', item.get('name', '')), 0, 0, 'failed', 0, error_code=ErrorCode.TASK_FAILED
                )

        if tasks_to_run:
            await asyncio.gather(*tasks_to_run, return_exceptions=True)

    async def _download_folder(
        self,
        client,
        main_task_id: str,
        folder_item: Dict,
        dest_path: str,
        progress_callback: Callable,
        reserved_paths: Optional[set] = None,
    ):
        self.context.shared_state.active_tasks[main_task_id] = asyncio.current_task()
        self._sync_sleep_inhibition()

        try:
            loop = asyncio.get_running_loop()
            folder_db_id = folder_item['db_id']
            
            contents = await loop.run_in_executor(None, self.context.folder_repo.get_folder_contents_recursive, folder_db_id)
            if not contents: 
                progress_callback(main_task_id, folder_item['name'], 0, 0, 'failed', 0, error_code=ErrorCode.PATH_NOT_FOUND)
                return
            
            root_folder_name = contents['folder_name']
            conflict_policy = str(folder_item.get("conflict_policy") or "rename")
            raw_file_policies = folder_item.get("file_conflict_policies")
            file_policies: dict[str, str] = (
                {str(k): str(v) for k, v in raw_file_policies.items()}
                if isinstance(raw_file_policies, dict)
                else {}
            )
            if conflict_policy in ("overwrite", "skip"):
                safe_root_name = fp.sanitize_local_filename(root_folder_name, fallback="folder")
                local_root_path = os.path.join(dest_path, safe_root_name)
                if reserved_paths is not None:
                    reserved_paths.add(os.path.normcase(os.path.abspath(local_root_path)))
            else:
                local_root_path = await loop.run_in_executor(
                    None, fp.get_unique_dirpath, dest_path, root_folder_name, reserved_paths
                )
            await asyncio.to_thread(os.makedirs, local_root_path, exist_ok=True)
            
            total_size = 0
            file_items = []
            local_reserved = reserved_paths if reserved_paths is not None else set()
            has_explicit_file_policies = isinstance(raw_file_policies, dict)

            for item in contents['items']:
                relative_path = item['relative_path']
                full_local_path = fp.safe_join_under_root(local_root_path, relative_path)

                if item['type'] == 'folder':
                    await asyncio.to_thread(os.makedirs, full_local_path, exist_ok=True)
                elif item['type'] == 'file':
                    item_id_str = str(item['id'])
                    item_policy = file_policies.get(item_id_str, conflict_policy)
                    norm_local = os.path.normcase(os.path.abspath(full_local_path))
                    parent_local_dir = os.path.dirname(full_local_path)
                    exists_on_disk = await asyncio.to_thread(os.path.exists, full_local_path)
                    collides_in_batch = norm_local in local_reserved

                    if item_policy == "skip" and (exists_on_disk or collides_in_batch):
                        continue
                    if item_policy == "rename" and (exists_on_disk or collides_in_batch):
                        await asyncio.to_thread(os.makedirs, parent_local_dir, exist_ok=True)
                        full_local_path = await loop.run_in_executor(
                            None, fp.get_unique_filepath, parent_local_dir, item['name'], local_reserved
                        )
                    elif collides_in_batch:
                        # Avoid two concurrent subtasks in the same batch clobbering one .tdrive.part file.
                        await asyncio.to_thread(os.makedirs, parent_local_dir, exist_ok=True)
                        full_local_path = await loop.run_in_executor(
                            None, fp.get_unique_filepath, parent_local_dir, item['name'], local_reserved
                        )
                    elif has_explicit_file_policies and item_id_str not in file_policies and exists_on_disk:
                        # Pre-check ran, so preserve unexpected post-check collisions via non-destructive rename.
                        await asyncio.to_thread(os.makedirs, parent_local_dir, exist_ok=True)
                        full_local_path = await loop.run_in_executor(
                            None, fp.get_unique_filepath, parent_local_dir, item['name'], local_reserved
                        )
                    else:
                        local_reserved.add(norm_local)
                    total_size += item['size']
                    file_items.append({
                        "db_id": item['id'],
                        "file_id": item['file_id'],
                        "local_path": full_local_path,
                        "size": item['size'],
                        "hash": item['hash'],
                        "name": item['name'],
                        "forward_key": item.get('forward_key'),
                    })

            await self.context.controller.add_download_task_async(
                main_task_id, folder_db_id, local_root_path, total_size, is_folder=True
            )
            progress_callback(main_task_id, root_folder_name, 0, total_size, 'queued', 0, is_folder=True)

            base_concurrency = getattr(self.context, "concurrency_limit", 3)
            effective_base = base_concurrency if isinstance(base_concurrency, int) and base_concurrency > 0 else 3
            small_file_sem = asyncio.Semaphore(max(effective_base * 4, 12))

            child_tasks_map = {}
            tasks_to_run = []

            mm = self.context.metadata_manager
            chunked_fids = [
                f['file_id']
                for f in file_items
                if f.get('file_id') is not None and not f.get('forward_key')
            ]
            chunks_by_fid = {}
            if len(chunked_fids) > 1 and callable(getattr(type(mm), 'get_files_chunks_batch', None)):
                chunks_by_fid = await mm.get_files_chunks_batch(
                    client,
                    self.context.shared_state.api_id,
                    chunked_fids,
                )

            for f in file_items:
                sub_task_id = str(uuid.uuid4())
                raw_chunks = [] if f.get('forward_key') else chunks_by_fid.get(f['file_id'], [])
                file_details = {
                    "name": f['name'],
                    "size": f['size'],
                    "hash": f['hash'],
                    "forward_key": f.get('forward_key'),
                    "chunks": [{"part_num": c[0], "message_id": c[1], "part_hash": c[2]} for c in raw_chunks],
                    "file_id": f['file_id']
                }
                
                child_tasks_map[sub_task_id] = {
                    "db_id": f['db_id'],
                    "save_path": f['local_path'],
                    "total_size": f['size'],
                    "status": "queued",
                    "file_details": file_details
                }
                
                tasks_to_run.append(
                    self._download_single_item(
                        client, main_task_id, sub_task_id,
                        f['local_path'], file_details,
                        progress_callback,
                        is_new_task=True,
                        semaphore_override=small_file_sem if f['size'] <= fp.CHUNK_SIZE else None
                    )
                )

            if child_tasks_map:
                await self.context.controller.add_child_tasks_bulk_async(main_task_id, child_tasks_map)

            progress_callback(main_task_id, root_folder_name, -1, total_size, 'transferring', 0)
            if tasks_to_run:
                await asyncio.gather(*tasks_to_run, return_exceptions=True)
            
            ctrl = self.context.controller
            if callable(getattr(type(ctrl), 'get_main_task_status_async', None)):
                task_status = await ctrl.get_main_task_status_async(main_task_id)
            else:
                task_info = await ctrl.get_task_async(main_task_id)
                task_status = task_info.get('status') if task_info else None
            if task_status and task_status not in ['cancelled', 'failed', 'paused']:
                await self.context.controller.mark_sub_task_completed_async(main_task_id, main_task_id)
                progress_callback(main_task_id, root_folder_name, total_size, total_size, 'completed', 0)
                self.context.watcher.add_watch(main_task_id, local_root_path, 'local')

        except asyncio.CancelledError:
            logger.info(f"Folder download cancelled: {main_task_id}")
            raise
        except Exception as e:
            if utils.is_network_disconnect_error(e, self.context.shared_state):
                logger.warning(f"Download folder paused due to network disconnect: {e}")
                pause_fn = getattr(self.context, "pause_for_network_disconnect", None)
                if callable(pause_fn):
                    pause_fn(main_task_id, folder_item.get('name', ''), progress_callback)
                else:
                    await self.context.controller.mark_paused_async(
                        main_task_id, error_code=ErrorCode.CONNECTION_FAILED
                    )
                    progress_callback(
                        main_task_id, folder_item.get('name', ''), -1, 0, 'paused', 0,
                        error_code=ErrorCode.CONNECTION_FAILED,
                    )
                emitter = getattr(self.context.shared_state, "connection_emitter", None)
                if callable(emitter):
                    emitter("lost")
                return
            logger.error(f"Download folder failed: {e}", exc_info=True)
            await self.context.controller.mark_failed_async(main_task_id, ErrorCode.TASK_FAILED)
            progress_callback(main_task_id, folder_item.get('name', ''), 0, 0, 'failed', 0, error_code=ErrorCode.TASK_FAILED)
        finally:
            if main_task_id in self.context.shared_state.active_tasks:
                del self.context.shared_state.active_tasks[main_task_id]
            self.context._active_sub_tasks.pop(main_task_id, None)
            self._sync_sleep_inhibition()

    async def _resolve_initial_downloaded_bytes(
        self, main_task_id: str, sub_task_id: str, file_details: Dict, resume_parts: Optional[set] = None, is_new_task: bool = False
    ) -> int:
        """Determine starting byte offset from resumed part count or completed subtask state."""
        if resume_parts:
            return min(len(resume_parts) * fp.CHUNK_SIZE, file_details['size'])
        if is_new_task:
            return 0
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
                return file_details['size']
        except Exception as e:
            logger.warning(f"Error initializing download progress for {sub_task_id}: {e}")
        return 0

    @staticmethod
    def _create_empty_downloaded_file(save_path: str) -> None:
        """Atomically create a 0-byte file at save_path via temporary .tdrive.part staging."""
        parent_dir = os.path.dirname(os.path.abspath(save_path))
        if parent_dir:
            os.makedirs(parent_dir, exist_ok=True)
        part_path = f"{save_path}.tdrive.part"
        with open(part_path, "wb"):
            pass
        os.replace(part_path, save_path)

    async def _download_forwarded_item(
        self,
        client,
        main_task_id: str,
        sub_task_id: str,
        save_path: str,
        file_details: Dict,
        ui_cb: Callable[[int, int], None],
        progress_callback: Callable,
    ) -> None:
        """Download a native forwarded Telegram media file directly from the forward channel."""
        from core_app.infrastructure.database.forward_db import ForwardRepository

        forward_key = str(file_details["forward_key"])
        loop = asyncio.get_running_loop()
        media_rec = await loop.run_in_executor(None, ForwardRepository().get_media_by_key, forward_key)
        if not media_rec:
            raise ValueError(f"Forwarded media record {forward_key} not found.")

        total_size = int(file_details.get("size") or media_rec.get("file_size") or 0)
        if total_size == 0:
            await loop.run_in_executor(None, self._create_empty_downloaded_file, save_path)
            await self.context.controller.mark_sub_task_completed_async(main_task_id, sub_task_id)
            if main_task_id == sub_task_id:
                progress_callback(main_task_id, file_details["name"], 0, 0, "completed", 0)
                self.context.watcher.add_watch(main_task_id, save_path, "local")
            return

        msgs = await client.get_messages(
            int(media_rec["telegram_channel_id"]),
            ids=int(media_rec["forward_msg_id"]),
        )
        msg = msgs[0] if isinstance(msgs, (list, tuple)) and msgs else msgs
        if not msg or not getattr(msg, "media", None):
            raise ValueError(
                f"Forwarded message {media_rec['forward_msg_id']} missing media in channel {media_rec['telegram_channel_id']}"
            )

        parent_dir = os.path.dirname(os.path.abspath(save_path))
        if parent_dir:
            await asyncio.to_thread(os.makedirs, parent_dir, exist_ok=True)
        part_path = f"{save_path}.tdrive.part"

        align = 4096
        aligned_offset = 0
        if await asyncio.to_thread(os.path.exists, part_path):
            existing_size = await loop.run_in_executor(None, os.path.getsize, part_path)
            if total_size > 0 and existing_size == total_size:
                await loop.run_in_executor(None, os.replace, part_path, save_path)
                await self.context.controller.mark_sub_task_completed_async(main_task_id, sub_task_id)
                if main_task_id == sub_task_id:
                    progress_callback(main_task_id, file_details["name"], total_size, total_size, "completed", 0)
                    self.context.watcher.add_watch(main_task_id, save_path, "local")
                return
            if 0 < existing_size < total_size:
                aligned_offset = (existing_size // align) * align

        def _open_staging():
            if aligned_offset > 0:
                fh = open(part_path, "r+b")
                fh.truncate(aligned_offset)
                fh.seek(aligned_offset)
                return fh
            return open(part_path, "wb")

        downloaded = aligned_offset
        if aligned_offset > 0:
            progress_callback(main_task_id, file_details["name"], downloaded, total_size, "transferring", 0)
        else:
            progress_callback(main_task_id, file_details["name"], -1, -1, "transferring", 0)

        download_limiter = getattr(self.context.shared_state, "download_rate_limiter", None)
        if aligned_offset > 0:
            stream = client.iter_download(msg.media, offset=aligned_offset)
        else:
            try:
                stream = client.iter_download(msg.media, offset=0)
            except TypeError:
                stream = client.iter_download(msg.media)
        f_handle = None
        try:
            f_handle = await loop.run_in_executor(None, _open_staging)
            async for chunk in stream:
                cancelled_ids = getattr(self.context, "_cancelled_task_ids", None)
                if isinstance(cancelled_ids, set) and main_task_id in cancelled_ids:
                    raise asyncio.CancelledError()
                chunk_bytes = bytes(chunk)
                if not chunk_bytes:
                    continue
                if download_limiter is not None and download_limiter.is_enabled():
                    await download_limiter.consume(len(chunk_bytes))
                await loop.run_in_executor(None, f_handle.write, chunk_bytes)
                downloaded += len(chunk_bytes)
                ui_cb(min(downloaded, total_size), total_size)
        except BaseException:
            if f_handle is not None:
                await loop.run_in_executor(None, f_handle.close)
                f_handle = None
            cancelled_ids = getattr(self.context, "_cancelled_task_ids", None)
            is_cancelled = isinstance(cancelled_ids, set) and main_task_id in cancelled_ids
            if not is_cancelled:
                try:
                    cur_status = await loop.run_in_executor(
                        None, self.context.controller.queue_repo.get_main_task_status, main_task_id
                    )
                    is_cancelled = cur_status == "cancelled"
                except Exception:
                    is_cancelled = False
            # Preserve .tdrive.part on pause or network disconnect so resume continues from aligned_offset.
            if is_cancelled and await asyncio.to_thread(os.path.exists, part_path):
                try:
                    await asyncio.to_thread(os.remove, part_path)
                except OSError:
                    pass
            raise
        finally:
            if f_handle is not None:
                await loop.run_in_executor(None, f_handle.close)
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

        await loop.run_in_executor(None, os.replace, part_path, save_path)
        await self.context.controller.mark_sub_task_completed_async(main_task_id, sub_task_id)
        if main_task_id == sub_task_id:
            progress_callback(main_task_id, file_details["name"], total_size, total_size, "completed", 0)
            self.context.watcher.add_watch(main_task_id, save_path, "local")

    async def _download_single_item(self, client, main_task_id: str, sub_task_id: str, 
                                    save_path: str, file_details: Dict,
                                    progress_callback: Callable,
                                    resume_parts: Optional[set] = None,
                                    is_new_task: bool = False,
                                    semaphore_override: asyncio.Semaphore | None = None):
        pending_chunk_writes: List[asyncio.Future] = []

        def chunk_cb(part_num):
            loop = asyncio.get_running_loop()
            fut = loop.run_in_executor(None, self.context.controller.update_progress, main_task_id, sub_task_id, part_num)
            pending_chunk_writes.append(fut)

        last_downloaded = await self._resolve_initial_downloaded_bytes(
            main_task_id, sub_task_id, file_details, resume_parts, is_new_task
        )
        last_update_time = time.time()

        def ui_cb(current, total):
            nonlocal last_downloaded, last_update_time
            if current <= last_downloaded:
                return

            delta = current - last_downloaded
            now = time.time()
            time_diff = now - last_update_time

            last_downloaded = current
            last_update_time = now
            speed = delta / time_diff if time_diff > 0 else 0
            _t = asyncio.create_task(self.context.controller.update_transferred_bytes(delta))
            self.context.shared_state.background_tasks.add(_t)
            _t.add_done_callback(self.context.shared_state.background_tasks.discard)
            progress_callback(main_task_id, delta, speed)

        curr_task = asyncio.current_task()
        if curr_task is not None:
            # Custom attributes attached to asyncio.Task and read by PrioritySemaphore.
            curr_task._tdrive_main_task_id = main_task_id  # type: ignore[attr-defined]
            total_size = int(file_details.get('size') or 0)
            progress_ratio = min(1.0, float(last_downloaded) / float(total_size)) if (total_size > 0 and last_downloaded > 0) else 0.0
            curr_task._tdrive_progress_ratio = progress_ratio  # type: ignore[attr-defined]
            # Register queued task without overwriting an active parent handle (e.g. resume_transfer)
            existing = self.context.shared_state.active_tasks.get(sub_task_id)
            if existing is None or existing.done():
                self.context.shared_state.active_tasks[sub_task_id] = curr_task
        self.context._active_sub_tasks[main_task_id].add(sub_task_id)
        loop = asyncio.get_running_loop()
        sem = semaphore_override or self.context._semaphore
        try:
            async with sem:
                cancelled_ids = getattr(self.context, "_cancelled_task_ids", None)
                if isinstance(cancelled_ids, set) and main_task_id in cancelled_ids:
                    return
                queue_repo = self.context.controller.queue_repo
                main_status = await loop.run_in_executor(None, queue_repo.get_main_task_status, main_task_id)
                if main_status in ('paused', 'cancelled', 'failed'):
                    progress_callback(main_task_id, file_details.get('name', ''), -1, -1, main_status, 0)
                    return
                if main_status is None and isinstance(queue_repo, QueueRepository):
                    return

                try:
                    self._sync_sleep_inhibition()
                    mark_xfer = getattr(queue_repo, "mark_task_transferring", None)
                    if callable(mark_xfer):
                        await loop.run_in_executor(None, mark_xfer, main_task_id, sub_task_id, time.time())
                    progress_callback(main_task_id, file_details.get('name', ''), -1, -1, 'transferring', 0)

                    if file_details.get('forward_key'):
                        await self._download_forwarded_item(
                            client,
                            main_task_id,
                            sub_task_id,
                            save_path,
                            file_details,
                            ui_cb,
                            progress_callback,
                        )
                        return

                    # JIT Chunk Fetching
                    if not file_details.get('chunks') and file_details.get('file_id'):
                        chunks = await self.context.metadata_manager.get_file_chunks(
                            client, self.context.shared_state.api_id, file_details['file_id']
                        )
                        file_details['chunks'] = [{"part_num": c[0], "message_id": c[1], "part_hash": c[2]} for c in chunks]

                    if not file_details.get('chunks'):
                        if int(file_details.get('size', 0) or 0) == 0:
                            await loop.run_in_executor(None, self._create_empty_downloaded_file, save_path)
                            await self.context.controller.mark_sub_task_completed_async(main_task_id, sub_task_id)
                            if main_task_id == sub_task_id:
                                progress_callback(main_task_id, file_details['name'], 0, 0, 'completed', 0)
                                self.context.watcher.add_watch(main_task_id, save_path, 'local')
                            return
                        raise Exception("Unable to retrieve file chunks from cloud.")

                    if resume_parts:
                        expected_size = int(file_details.get('size', 0) or 0)
                        part_path = f"{save_path}.tdrive.part"
                        part_valid = await loop.run_in_executor(
                            None,
                            lambda: os.path.exists(part_path) and os.path.getsize(part_path) == expected_size,
                        )
                        already_promoted = (
                            not part_valid
                            and len(resume_parts) == len(file_details['chunks'])
                            and await loop.run_in_executor(
                                None,
                                lambda: os.path.exists(save_path) and os.path.getsize(save_path) == expected_size,
                            )
                        )
                        if not part_valid and not already_promoted:
                            logger.warning(
                                "Resume partial file missing or size mismatched for '%s'; resetting %d recorded parts.",
                                part_path, len(resume_parts),
                            )
                            resume_parts = set()
                            last_downloaded = 0
                            clear_async = getattr(self.context.controller, 'clear_progress_parts_async', None)
                            if inspect.iscoroutinefunction(clear_async):
                                await clear_async(sub_task_id)
                            else:
                                clear_sync = getattr(self.context.controller, 'clear_progress_parts', None)
                                if callable(clear_sync):
                                    await loop.run_in_executor(None, clear_sync, sub_task_id)

                    progress_callback(main_task_id, file_details['name'], -1, -1, 'transferring', 0)

                    from core_app.application.transfer.dispatcher import TransferDispatcher

                    await TransferDispatcher.dispatch_download(
                        self.context.shared_state, file_details, save_path,
                        progress_callback=ui_cb,
                        completed_parts=resume_parts,
                        chunk_callback=chunk_cb
                    )
                    # Ensure all queued chunk progress DB writes finish before marking completion
                    if pending_chunk_writes:
                        await asyncio.gather(*pending_chunk_writes, return_exceptions=True)
                        pending_chunk_writes.clear()

                    await self.context.controller.mark_sub_task_completed_async(main_task_id, sub_task_id)

                    if main_task_id == sub_task_id:
                        progress_callback(main_task_id, file_details['name'], file_details['size'], file_details['size'], 'completed', 0)
                        self.context.watcher.add_watch(main_task_id, save_path, 'local')

                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    if utils.is_network_disconnect_error(e, self.context.shared_state):
                        logger.warning(f"Download paused due to network disconnect {save_path}: {e}")
                        pause_fn = getattr(self.context, "pause_for_network_disconnect", None)
                        if callable(pause_fn):
                            pause_fn(main_task_id, file_details.get('name', ''), progress_callback)
                        else:
                            await self.context.controller.mark_paused_async(
                                main_task_id, error_code=ErrorCode.CONNECTION_FAILED
                            )
                            progress_callback(
                                main_task_id, file_details.get('name', ''), -1, 0, 'paused', 0,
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
                    logger.error(f"Download failed {save_path}: {e}")
                    await self.context.controller.mark_sub_task_failed_async(main_task_id, sub_task_id, ErrorCode.TASK_FAILED)
                    progress_callback(main_task_id, file_details.get('name', ''), 0, 0, 'failed', 0, error_code=ErrorCode.TASK_FAILED)
                    if main_task_id != sub_task_id:
                        cancel_fn = getattr(self.context, "cancel_sibling_sub_tasks", None)
                        if callable(cancel_fn):
                            cancel_fn(main_task_id, exclude_sub_id=sub_task_id)
        finally:
            if curr_task is not None and self.context.shared_state.active_tasks.get(sub_task_id) is curr_task:
                del self.context.shared_state.active_tasks[sub_task_id]
            self.context._active_sub_tasks[main_task_id].discard(sub_task_id)
            # Clean up tracking set for standalone tasks
            if main_task_id == sub_task_id:
                self.context._active_sub_tasks.pop(main_task_id, None)
            self._sync_sleep_inhibition()

    async def cleanup(self, task_info: Dict[str, Any]):
        paths_to_delete = []
        is_folder = task_info.get('is_folder')
        
        if is_folder:
            child_tasks = task_info.get('child_tasks', {})
            for child in child_tasks.values():
                if child.get('save_path'):
                    paths_to_delete.append(child['save_path'])
        else:
            if task_info.get('save_path'):
                paths_to_delete.append(task_info['save_path'])

        for path in paths_to_delete:
            for candidate in (path, f"{path}.tdrive.part"):
                if os.path.exists(candidate):
                    try:
                        os.remove(candidate)
                    except OSError as e:
                        logger.warning("Failed to delete %s: %s", candidate, e)

        if is_folder:
            root_dir = task_info.get('save_path')
            if root_dir and os.path.isdir(root_dir):
                for dirpath, _dirnames, _filenames in os.walk(root_dir, topdown=False):
                    try:
                        os.rmdir(dirpath)
                    except OSError:
                        pass
