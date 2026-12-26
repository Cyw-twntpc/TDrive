"""Recursive local folder scanning, remote hierarchy creation, and folder upload."""

import asyncio
import logging
import os
import uuid
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional

from core_app.core import errors
from core_app.core.errors import ErrorCode
from core_app.core.settings_manager import get_localized_text

logger = logging.getLogger(__name__)


def _facade():
    from core_app.application.transfer.strategies import upload_strategy

    return upload_strategy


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


class UploadFolderMixin:
    """Mixin handling local folder tree traversal and recursive cloud upload orchestration."""

    if TYPE_CHECKING:
        context: Any

        def _sync_sleep_inhibition(self) -> None: ...

        async def _upload_single_file(
            self,
            client: Any,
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
        ) -> Any: ...

        async def _finalize_thumbnails(self, client: Any, main_task_id: str) -> Any: ...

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
        conflict_policy: str = "fail",
    ) -> dict[str, int]:
        """Create root and nested remote folders idempotently inside one WAL batch."""
        loop = asyncio.get_running_loop()
        if dir_walk_entries is None:
            scan_path_structure = _to_extended_path(local_folder_path)
            walk_entries: list[tuple[str, list[str]]] = await loop.run_in_executor(
                None, lambda: [(root, list(dirs)) for root, dirs, _ in os.walk(scan_path_structure)]
            )
        else:
            walk_entries = dir_walk_entries

        local_folder_normalized = self.context._normalize_path(local_folder_path).lower()

        def _create_hierarchy_sync() -> tuple[dict[str, int], list[int]]:
            created_folder_ids: list[int] = []
            with self.context.db.batch_write():
                effective_root_name = base_folder_name
                if conflict_policy == "rename":
                    unique_folder_fn = getattr(self.context.folder_repo, "ensure_unique_folder_name", None)
                    if callable(unique_folder_fn):
                        effective_root_name = unique_folder_fn(parent_id, base_folder_name)
                try:
                    root_remote_id = self.context.folder_repo.add_folder(parent_id, effective_root_name)
                    created_folder_ids.append(root_remote_id)
                except errors.ItemAlreadyExistsError:
                    existing = self.context.folder_repo.get_folder_contents(parent_id)
                    found = next((f for f in existing['folders'] if f['name'] == effective_root_name), None)
                    if not found:
                        raise Exception(
                            get_localized_text(
                                "errors.FOLDER_EXISTS_NOT_FOUND",
                                "Folder already exists but could not be found.",
                            )
                        ) from None
                    root_remote_id = found['id']

                path_to_remote_id = {local_folder_normalized: root_remote_id}
                for root, dirs in walk_entries:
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
        conflict_policy: str = "fail",
        file_conflict_policies: Optional[Dict[str, str]] = None,
    ) -> tuple[list, int]:
        """Extract metadata, queue bulk child tasks in DB, and return coroutines plus verified total size."""
        mod = _facade()
        loop = asyncio.get_running_loop()
        normalized_policies: dict[str, str] = {}
        if isinstance(file_conflict_policies, dict):
            for raw_path, raw_policy in file_conflict_policies.items():
                if raw_path and isinstance(raw_policy, str):
                    normalized_policies[self.context._normalize_path(raw_path).lower()] = raw_policy

        valid_files = []
        for file_path, f_size in file_list:
            file_dir = self.context._normalize_path(os.path.dirname(file_path)).lower()
            target_parent_id = path_to_remote_id.get(file_dir)
            if not target_parent_id:
                logger.warning(f"[TaskGen] Skipping file {file_path} because parent folder ID not found.")
                continue
            norm_file_key = self.context._normalize_path(file_path).lower()
            effective_policy = normalized_policies.get(norm_file_key, conflict_policy)
            if effective_policy == "skip":
                continue
            valid_files.append((file_path, f_size, target_parent_id, effective_policy))

        meta_sem = asyncio.Semaphore(8)

        async def _extract_bounded(fp_path: str):
            async with meta_sem:
                return await loop.run_in_executor(None, mod.extract_metadata, fp_path)

        metas = await asyncio.gather(
            *(_extract_bounded(fp_path) for fp_path, _, _, _ in valid_files)
        ) if valid_files else []

        base_concurrency = getattr(self.context, "concurrency_limit", 3)
        effective_base = base_concurrency if isinstance(base_concurrency, int) and base_concurrency > 0 else 3
        small_file_sem = asyncio.Semaphore(max(effective_base * 4, 12))

        child_tasks_map = {}
        tasks_to_run = []
        real_total_size = 0

        for (file_path, f_size, target_parent_id, effective_policy), meta in zip(valid_files, metas):
            sub_task_id = str(uuid.uuid4())
            real_total_size += f_size
            if isinstance(meta, dict) and effective_policy and effective_policy != "fail":
                meta["_conflict_policy"] = effective_policy
            child_tasks_map[sub_task_id] = {
                "file_path": file_path,
                "parent_id": target_parent_id,
                "total_size": f_size,
                "file_details": meta,
                "status": "queued",
            }
            tasks_to_run.append(
                self._upload_single_file(
                    client, main_task_id, sub_task_id,
                    file_path, target_parent_id,
                    progress_callback,
                    known_total_size=f_size,
                    known_file_details=meta,
                    is_new_task=True,
                    semaphore_override=small_file_sem if f_size <= mod.fp.CHUNK_SIZE else None,
                    conflict_policy=effective_policy,
                )
            )

        if real_total_size != total_size:
            await self.context.controller.update_task_total_size_async(main_task_id, real_total_size)
            total_size = real_total_size
            progress_callback(main_task_id, base_folder_name, 0, total_size, 'transferring', 0)

        if child_tasks_map:
            await self.context.controller.add_child_tasks_bulk_async(main_task_id, child_tasks_map)
        return tasks_to_run, total_size

    async def upload_folder_recursive(
        self,
        parent_id: int,
        local_folder_path: str,
        main_task_id: str,
        progress_callback: Callable,
        conflict_policy: str = "fail",
        file_conflict_policies: Optional[Dict[str, str]] = None,
    ):
        """Recursively upload a local directory while preserving hierarchy and batching DB snapshots."""
        mod = _facade()
        base_folder_name = os.path.basename(local_folder_path)
        logger.info(f"Starting folder upload: '{local_folder_path}' (Task: {main_task_id})")
        self.context.shared_state.active_tasks[main_task_id] = asyncio.current_task()
        self._sync_sleep_inhibition()
        self.context.db.sync_manager.set_busy(True)

        try:
            loop = asyncio.get_running_loop()
            total_size, file_list, dir_walk_entries = await loop.run_in_executor(
                None, self._scan_local_tree, local_folder_path
            )

            await self.context.controller.add_upload_task_async(
                main_task_id, local_folder_path, parent_id, total_size, is_folder=True
            )
            progress_callback(main_task_id, base_folder_name, 0, total_size, 'queued', 0, is_folder=True)

            client = await mod.utils.ensure_client_connected(self.context.shared_state)
            if not client:
                pause_fn = getattr(self.context, "pause_for_network_disconnect", None)
                if callable(pause_fn):
                    pause_fn(main_task_id, base_folder_name, progress_callback)
                else:
                    await self.context.controller.mark_paused_async(
                        main_task_id, error_code=ErrorCode.CONNECTION_FAILED
                    )
                    progress_callback(
                        main_task_id, base_folder_name, -1, total_size, 'paused', 0,
                        error_code=ErrorCode.CONNECTION_FAILED,
                    )
                return

            try:
                path_to_remote_id = await self._ensure_remote_folder_hierarchy(
                    parent_id,
                    local_folder_path,
                    base_folder_name,
                    main_task_id,
                    dir_walk_entries=dir_walk_entries,
                    conflict_policy=conflict_policy,
                )
                self.context._trigger_folder_refresh([parent_id, -1])

                tasks_to_run, total_size = await self._build_folder_upload_tasks(
                    client, main_task_id, base_folder_name, parent_id, total_size,
                    file_list, path_to_remote_id, progress_callback,
                    conflict_policy=conflict_policy,
                    file_conflict_policies=file_conflict_policies,
                )
                progress_callback(main_task_id, base_folder_name, -1, total_size, 'transferring', 0)

                if tasks_to_run:
                    results = await asyncio.gather(*tasks_to_run, return_exceptions=True)
                    for res in results:
                        if isinstance(res, Exception):
                            logger.error(f"Sub-task failed: {res}")

                affected_folders = list(set(path_to_remote_id.values())) + [parent_id]
                await self._finalize_thumbnails(client, main_task_id)
                self.context._trigger_folder_refresh(affected_folders)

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
                if mod.utils.is_network_disconnect_error(e, self.context.shared_state):
                    logger.warning(f"Folder upload paused due to network disconnect: {e}")
                    pause_fn = getattr(self.context, "pause_for_network_disconnect", None)
                    if callable(pause_fn):
                        pause_fn(main_task_id, base_folder_name, progress_callback)
                    else:
                        await self.context.controller.mark_paused_async(
                            main_task_id, error_code=ErrorCode.CONNECTION_FAILED
                        )
                        progress_callback(
                            main_task_id, base_folder_name, -1, total_size, 'paused', 0,
                            error_code=ErrorCode.CONNECTION_FAILED,
                        )
                    emitter = getattr(self.context.shared_state, "connection_emitter", None)
                    if callable(emitter):
                        emitter("lost")
                    return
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
