"""Auth, file/folder CRUD, transfer, share, and runtime facade delegates for TDriveService."""

import os
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional


class FilesTransferServiceMixin:
    """Mixin delegating auth, filesystem, transfer, share, and runtime setting facades."""

    if TYPE_CHECKING:
        _auth_service: Any
        _create_progress_adapter: Any
        _file_service: Any
        _invalidate_media_proxy_caches: Any
        _preview_cache: Any
        _schedule_background_task: Any
        _share_service: Any
        _shared_state: Any
        _transfer_service: Any
        audio_player: Any
        ingest_service: Any
        start_background_services: Any

    # --- Authentication Service ---
    async def verify_api_credentials(self, api_id: int, api_hash: str) -> Dict[str, Any]:
        return await self._auth_service.verify_api_credentials(api_id, api_hash)

    async def start_qr_login(self, event_callback: Callable) -> Dict[str, Any]:
        return await self._auth_service.start_qr_login(event_callback)

    async def send_code_request(self, phone_number: str) -> Dict[str, Any]:
        return await self._auth_service.send_code_request(phone_number)

    async def detect_country_by_ip(self) -> Dict[str, Any]:
        """Detect user ISO country code from public IP via AuthService."""
        return await self._auth_service.detect_country_by_ip()

    async def submit_verification_code(self, code: str) -> Dict[str, Any]:
        return await self._auth_service.submit_verification_code(code)

    async def submit_password(self, password: str) -> Dict[str, Any]:
        return await self._auth_service.submit_password(password)

    async def perform_post_login_initialization(self) -> Dict[str, Any]:
        # Reopen local caches and re-bind SyncManager callback if coming from a same-process logout
        self._closed = False
        preview_cache = getattr(self, "_preview_cache", None)
        if preview_cache and hasattr(preview_cache, "reopen"):
            preview_cache.reopen()
        thumb_mgr = getattr(self, "thumb_manager", None)
        if thumb_mgr and hasattr(thumb_mgr, "reopen"):
            thumb_mgr.reopen()
        sync_mgr = getattr(getattr(self, "db_handler", None), "sync_manager", None)
        metadata_mgr = getattr(self, "metadata_manager", None)
        if sync_mgr is not None and metadata_mgr is not None and getattr(sync_mgr, "_sync_callback", None) is None:
            sync_mgr.set_callback(metadata_mgr._trigger_background_sync, self._shared_state.loop)
        share_sync_mgr = getattr(getattr(self, "share_db_handler", None), "sync_manager", None)
        share_meta_mgr = getattr(self, "share_metadata_manager", None)
        if share_sync_mgr is not None and share_meta_mgr is not None and getattr(share_sync_mgr, "_sync_callback", None) is None:
            share_sync_mgr.set_callback(share_meta_mgr._trigger_background_sync, self._shared_state.loop)
        fwd_sync_mgr = getattr(getattr(self, "forward_db_handler", None), "sync_manager", None)
        fwd_meta_mgr = getattr(self, "forward_metadata_manager", None)
        if fwd_sync_mgr is not None and fwd_meta_mgr is not None and getattr(fwd_sync_mgr, "_sync_callback", None) is None:
            fwd_sync_mgr.set_callback(fwd_meta_mgr._trigger_background_sync, self._shared_state.loop)

        result = await self._auth_service.initialize_drive()
        if result.get("success") and not getattr(self._shared_state, "db_locked", False):
            self._schedule_background_task(self.start_background_services())
        return result

    async def get_user_info(self) -> Dict[str, Any]:
        return await self._auth_service.get_user_info()

    async def get_user_avatar(self) -> Dict[str, Any]:
        return await self._auth_service.get_user_avatar()

    async def reset_client_for_new_login_method(self) -> Dict[str, bool]:
        return await self._auth_service.reset_client_for_new_login_method()

    # --- Folder & File Service ---
    def get_folder_tree_data(self) -> List[Dict[str, Any]]:
        return self._file_service.get_folder_tree_data()

    async def get_folder_contents(self, folder_id: int) -> Dict[str, Any]:
        return await self._file_service.get_folder_contents(folder_id)

    async def get_folder_contents_recursive(self, folder_id: int) -> Dict[str, Any]:
        return await self._file_service.get_folder_contents_recursive(folder_id)

    async def get_file_extended_details(self, map_id: int) -> Dict[str, Any]:
        return await self._file_service.get_file_extended_details(map_id)

    async def search_db_items(self, base_folder_id: int, search_term: str, result_signal_emitter: Callable, request_id: str):
        await self._file_service.search_db_items(base_folder_id, search_term, result_signal_emitter, request_id)

    async def create_folder(self, parent_id: int, folder_name: str) -> Dict[str, Any]:
        return await self._file_service.create_folder(parent_id, folder_name)

    async def rename_item(self, item_id: int, new_name: str, item_type: str) -> Dict[str, Any]:
        res = await self._file_service.rename_item(item_id, new_name, item_type)
        if isinstance(res, dict) and res.get("success"):
            self._invalidate_media_proxy_caches([item_id] if item_type == "file" else None)
        return res

    async def batch_rename_files(self, items: List[Dict[str, Any]]) -> Dict[str, Any]:
        res = await self._file_service.batch_rename_files(items)
        if isinstance(res, dict) and res.get("success"):
            renamed_ids = [
                int(entry["id"])
                for entry in (res.get("renamed") or [])
                if isinstance(entry, dict) and entry.get("id") is not None
            ]
            if renamed_ids:
                self._invalidate_media_proxy_caches(renamed_ids)
        return res

    async def delete_items(self, items: List[Dict[str, Any]]) -> Dict[str, Any]:
        res = await self._file_service.delete_items(items)
        if isinstance(res, dict) and res.get("success"):
            file_ids = [int(it["id"]) for it in (items or []) if it.get("type") == "file" and it.get("id") is not None]
            has_folders = any(it.get("type") != "file" for it in (items or []))
            self._invalidate_media_proxy_caches(None if has_folders else file_ids)
        return res

    async def restore_items(self, items: List[Dict[str, Any]]) -> Dict[str, Any]:
        return await self._file_service.restore_items(items)

    async def delete_items_permanently(self, items: List[Dict[str, Any]]) -> Dict[str, Any]:
        res = await self._file_service.delete_items_permanently(items)
        if isinstance(res, dict) and res.get("success"):
            file_ids = [int(it["id"]) for it in (items or []) if it.get("type") == "file" and it.get("id") is not None]
            has_folders = any(it.get("type") != "file" for it in (items or []))
            self._invalidate_media_proxy_caches(None if has_folders else file_ids)
        return res

    async def empty_trash(self) -> Dict[str, Any]:
        res = await self._file_service.empty_trash()
        if isinstance(res, dict) and res.get("success"):
            self._invalidate_media_proxy_caches()
        return res

    async def get_trash_items(self) -> Dict[str, Any]:
        return await self._file_service.get_trash_items()

    async def check_name_conflicts(
        self, target_folder_id: int, candidates: List[Dict[str, Any]]
    ) -> Dict[str, Any]:
        return await self._file_service.check_name_conflicts(target_folder_id, candidates)

    async def move_items(
        self,
        items: List[Dict[str, Any]],
        target_folder_id: int,
        conflict_policy: str = "fail",
    ) -> Dict[str, Any]:
        res = await self._file_service.move_items(items, target_folder_id, conflict_policy=conflict_policy)
        if isinstance(res, dict) and res.get("success") and (res.get("overwritten", 0) or res.get("merged", 0)):
            self._invalidate_media_proxy_caches()
        return res

    # --- Transfer Service ---
    def get_transfer_config(self) -> Dict[str, Any]:
        return self._transfer_service.get_transfer_config()

    def get_all_file_statuses(self) -> Dict[str, Any]:
        """Return live file transfer watch statuses keyed by task/file ID."""
        return self._transfer_service.watcher.get_all_statuses()

    def upload_files(self, parent_id: int, files: List[Dict], progress_callback: Callable) -> Dict[str, Any]:
        adapter = self._create_progress_adapter(progress_callback)
        task_coro = self._transfer_service.upload_files(parent_id, files, adapter)
        self._schedule_background_task(task_coro)
        return {"success": True}

    def upload_folder(
        self,
        parent_id: int,
        folder_path: str,
        task_id: str,
        progress_callback: Callable,
        conflict_policy: str = "fail",
        file_conflict_policies: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        adapter = self._create_progress_adapter(progress_callback)
        task_coro = self._transfer_service.upload_folder_recursive(
            parent_id,
            folder_path,
            task_id,
            adapter,
            conflict_policy=conflict_policy,
            file_conflict_policies=file_conflict_policies,
        )
        self._schedule_background_task(task_coro)
        return {"success": True}

    @staticmethod
    def _normalize_conflict_local_path(path: str) -> str:
        """Normalize a local path without Windows extended-length prefixes."""
        cleaned = str(path or "").replace(r'\\?\\', '').replace('\\\\?\\', '')
        return os.path.normpath(os.path.abspath(cleaned))

    @staticmethod
    def _local_matches_remote_hash(local_path: str, remote_details: Dict[str, Any], to_extended_fn: Callable[[str], str]) -> bool:
        """Return True when local file size and SHA-256 hash match remote metadata."""
        try:
            from core_app.core import crypto_handler

            scan_path = to_extended_fn(local_path)
            local_size = os.path.getsize(scan_path)
            remote_size = int(remote_details.get("size") or 0)
            remote_hash = str(remote_details.get("hash") or "")
            if local_size != remote_size or not remote_hash:
                return False
            local_hash = crypto_handler.hash_data(scan_path)
            return bool(local_hash and local_hash == remote_hash)
        except OSError:
            return False

    def check_upload_conflicts(self, parent_id: int, local_paths: List[str]) -> Dict[str, Any]:
        """Inspect local files/folders against remote DB, auto-skipping matching SHA-256 hashes."""
        from core_app.application.transfer.strategies.upload.folder_upload import _to_extended_path
        from core_app.infrastructure.database.main_db.database import DatabaseConnection
        from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository
        from core_app.infrastructure.database.main_db.repositories.folder_repository import FolderRepository

        db = DatabaseConnection()
        file_repo = FileRepository(db)
        folder_repo = FolderRepository(db)
        conflicts: List[Dict[str, Any]] = []
        skipped_same_hash: List[Dict[str, Any]] = []

        for raw_path in local_paths or []:
            if not raw_path or not isinstance(raw_path, str):
                continue
            norm_path = self._normalize_conflict_local_path(raw_path)
            scan_path = _to_extended_path(norm_path)
            if os.path.isfile(scan_path):
                file_name = os.path.basename(norm_path)
                if not file_name:
                    continue
                existing_map_id = file_repo.find_file_by_name_in_folder(parent_id, file_name)
                if existing_map_id is None:
                    continue
                details = file_repo.get_file_details(existing_map_id)
                entry = {
                    "key": norm_path,
                    "local_path": norm_path,
                    "name": file_name,
                    "display_name": file_name,
                    "type": "file",
                }
                if details and self._local_matches_remote_hash(norm_path, details, _to_extended_path):
                    skipped_same_hash.append(entry)
                else:
                    conflicts.append(entry)
            elif os.path.isdir(scan_path):
                base_name = os.path.basename(norm_path)
                if not base_name:
                    continue
                # Same-name folders always merge seamlessly; inspect only nested files inside matched dirs.
                remote_root_id = folder_repo.find_folder_by_name_in_parent(parent_id, base_name)
                if remote_root_id is None:
                    continue
                dir_to_remote_id: Dict[str, int] = {os.path.normcase(norm_path): remote_root_id}
                for root, dirs, files in os.walk(scan_path):
                    norm_root = self._normalize_conflict_local_path(root)
                    cur_remote_id = dir_to_remote_id.get(os.path.normcase(norm_root))
                    if cur_remote_id is None:
                        dirs[:] = []
                        continue
                    matched_dirs = []
                    for d in dirs:
                        sub_remote_id = folder_repo.find_folder_by_name_in_parent(cur_remote_id, d)
                        if sub_remote_id is not None:
                            matched_dirs.append(d)
                            dir_to_remote_id[os.path.normcase(os.path.join(norm_root, d))] = sub_remote_id
                    dirs[:] = matched_dirs
                    for fname in files:
                        existing_map_id = file_repo.find_file_by_name_in_folder(cur_remote_id, fname)
                        if existing_map_id is None:
                            continue
                        full_path = os.path.join(norm_root, fname)
                        rel_posix = os.path.relpath(full_path, norm_path).replace("\\", "/")
                        details = file_repo.get_file_details(existing_map_id)
                        entry = {
                            "key": full_path,
                            "local_path": full_path,
                            "name": fname,
                            "display_name": f"{base_name}/{rel_posix}",
                            "type": "file",
                        }
                        if details and self._local_matches_remote_hash(full_path, details, _to_extended_path):
                            skipped_same_hash.append(entry)
                        else:
                            conflicts.append(entry)

        return {"success": True, "conflicts": conflicts, "skipped_same_hash": skipped_same_hash}

    def check_local_download_conflicts(self, items: List[Dict[str, Any]], destination_dir: str) -> Dict[str, Any]:
        """Inspect destination_dir for file conflicts, auto-skipping matching SHA-256 hashes and merging folders."""
        from core_app.application.transfer.strategies.upload.folder_upload import _to_extended_path
        from core_app.infrastructure.database.main_db.database import DatabaseConnection
        from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository
        from core_app.infrastructure.database.main_db.repositories.folder_repository import FolderRepository
        from core_app.infrastructure.local_fs import file_processor as fp

        if not destination_dir or not os.path.isdir(destination_dir):
            return {"success": True, "conflicts": [], "skipped_same_hash": []}

        db = DatabaseConnection()
        file_repo = FileRepository(db)
        folder_repo = FolderRepository(db)
        conflicts: List[Dict[str, Any]] = []
        skipped_same_hash: List[Dict[str, Any]] = []

        for item in items or []:
            if not isinstance(item, dict):
                continue
            raw_name = str(item.get("name") or "")
            item_type = str(item.get("type") or "file")
            if not raw_name:
                continue
            fallback = "folder" if item_type == "folder" else "unnamed"
            safe_name = fp.sanitize_local_filename(raw_name, fallback=fallback)
            candidate = os.path.join(destination_dir, safe_name)
            db_id = item.get("db_id")

            if item_type == "folder":
                if not os.path.isdir(candidate) or db_id is None:
                    continue
                folder_db_id = int(db_id)
                contents = folder_repo.get_folder_contents_recursive(folder_db_id)
                if not contents:
                    continue
                for entry in contents.get("items") or []:
                    if entry.get("type") != "file":
                        continue
                    rel_path = str(entry.get("relative_path") or entry.get("name") or "")
                    if not rel_path:
                        continue
                    full_local = fp.safe_join_under_root(candidate, rel_path)
                    if not os.path.isfile(full_local):
                        continue
                    col_entry = {
                        "key": f"folder:{folder_db_id}:{entry['id']}",
                        "folder_db_id": folder_db_id,
                        "db_id": entry["id"],
                        "name": entry["name"],
                        "display_name": f"{raw_name}/{rel_path}",
                        "type": "file",
                        "local_path": full_local,
                    }
                    if self._local_matches_remote_hash(full_local, entry, _to_extended_path):
                        skipped_same_hash.append(col_entry)
                    else:
                        conflicts.append(col_entry)
            elif os.path.isfile(candidate):
                details = file_repo.get_file_details(int(db_id)) if db_id is not None else None
                col_entry = {
                    "key": f"file:{db_id}",
                    "db_id": db_id,
                    "name": raw_name,
                    "display_name": raw_name,
                    "type": "file",
                    "local_path": candidate,
                }
                if details and self._local_matches_remote_hash(candidate, details, _to_extended_path):
                    skipped_same_hash.append(col_entry)
                else:
                    conflicts.append(col_entry)

        return {"success": True, "conflicts": conflicts, "skipped_same_hash": skipped_same_hash}

    def download_items(self, items: List[Dict], destination_dir: str, progress_callback: Callable) -> Dict[str, Any]:
        adapter = self._create_progress_adapter(progress_callback)
        task_coro = self._transfer_service.download_items(items, destination_dir, adapter)
        self._schedule_background_task(task_coro)
        return {"success": True}

    def cancel_transfer(self, task_id: str) -> Dict[str, Any]:
        if getattr(self, "ingest_service", None) is not None and self.ingest_service.is_ingest_task(task_id):
            self._schedule_background_task(self.ingest_service.cancel_ingest_task(task_id))
            return {"success": True}
        return self._transfer_service.cancel_transfer(task_id)

    async def cancel_transfer_async(self, task_id: str) -> Dict[str, Any]:
        """Cancel a transfer or ingest task without blocking the event loop on SQLite I/O."""
        if getattr(self, "ingest_service", None) is not None and self.ingest_service.is_ingest_task(task_id):
            self._schedule_background_task(self.ingest_service.cancel_ingest_task(task_id))
            return {"success": True}
        return await self._transfer_service.cancel_transfer_async(task_id)

    def pause_transfer(self, task_id: str, progress_callback: Callable) -> Dict[str, Any]:
        if getattr(self, "ingest_service", None) is not None and self.ingest_service.is_ingest_task(task_id):
            self._schedule_background_task(self.ingest_service.pause_ingest_task(task_id))
            adapter = self._create_progress_adapter(progress_callback)
            adapter(task_id, '', -1, -1, 'paused', 0)
            return {"success": True}
        self._transfer_service.pause_transfer(task_id)
        adapter = self._create_progress_adapter(progress_callback)
        adapter(task_id, '', -1, -1, 'paused', 0)
        return {"success": True}

    async def pause_transfer_async(self, task_id: str, progress_callback: Callable) -> Dict[str, Any]:
        """Pause a transfer or ingest task and emit paused progress back on the event loop."""
        if getattr(self, "ingest_service", None) is not None and self.ingest_service.is_ingest_task(task_id):
            self._schedule_background_task(self.ingest_service.pause_ingest_task(task_id))
            adapter = self._create_progress_adapter(progress_callback)
            adapter(task_id, '', -1, -1, 'paused', 0)
            return {"success": True}
        await self._transfer_service.pause_transfer_async(task_id)
        adapter = self._create_progress_adapter(progress_callback)
        adapter(task_id, '', -1, -1, 'paused', 0)
        return {"success": True}

    def resume_transfer(self, task_id: str, progress_callback: Callable) -> Dict[str, Any]:
        adapter = self._create_progress_adapter(progress_callback)
        adapter(task_id, '', -1, -1, 'queued', 0)
        if getattr(self, "ingest_service", None) is not None and self.ingest_service.is_ingest_task(task_id):
            self._schedule_background_task(self.ingest_service.resume_or_retry_ingest_task(task_id))
            return {"success": True}
        task_coro = self._transfer_service.resume_transfer(task_id, adapter)
        self._schedule_background_task(task_coro)
        return {"success": True}

    def get_incomplete_transfers(self) -> Dict[str, Dict]:
        return self._transfer_service.get_incomplete_transfers()

    async def get_incomplete_transfers_async(self) -> Dict[str, Dict]:
        """Return incomplete transfers with off-loop DB reconciliation and on-loop watcher updates."""
        return await self._transfer_service.get_incomplete_transfers_async()

    def remove_transfer_history(self, task_id: str) -> Dict[str, Any]:
        if getattr(self, "ingest_service", None) is not None and str(task_id).startswith(("ingest_", "tg_ingest_")):
            self.ingest_service.ytdlp_pipeline.cleanup_task_dir(task_id)
        return self._transfer_service.remove_transfer_history(task_id)

    async def remove_transfer_history_async(self, task_id: str) -> Dict[str, Any]:
        """Asynchronously remove transfer history and reclaim orphaned upload chunks if incomplete."""
        if getattr(self, "ingest_service", None) is not None and str(task_id).startswith(("ingest_", "tg_ingest_")):
            self.ingest_service.ytdlp_pipeline.cleanup_task_dir(task_id)
        return await self._transfer_service.remove_transfer_history_async(task_id)

    def reorder_queued_tasks(self, ordered_task_ids: list[str]) -> Dict[str, Any]:
        """Reorder queued transfer tasks according to frontend drag priority."""
        return self._transfer_service.reorder_queued_tasks(ordered_task_ids)

    # --- Share Service ---
    def has_active_share_operations(self) -> bool:
        """Return True if any share create, preview, or import task is currently in flight."""
        return bool(self._share_service and self._share_service.has_active_operations())

    async def create_share(self, items: List[Dict[str, Any]], progress_callback: Optional[Callable] = None) -> Dict[str, Any]:
        """Create an encrypted TDrive share package for the selected items."""
        return await self._share_service.create_share(items, progress_cb=progress_callback)

    async def preview_share(self, share_link: str, progress_callback: Optional[Callable] = None) -> Dict[str, Any]:
        """Inspect and summarize an encrypted TDrive share package before importing."""
        return await self._share_service.preview_share(share_link, progress_cb=progress_callback)

    async def import_share(self, share_link: str, progress_callback: Optional[Callable] = None) -> Dict[str, Any]:
        """Import a TDrive share link into the receiver's drive."""
        return await self._share_service.import_share(share_link, progress_cb=progress_callback)

    async def get_shares(self) -> Dict[str, Any]:
        """Return all created shares from the independent share database."""
        return await self._share_service.get_shares()

    async def delete_share(self, share_id: int) -> Dict[str, Any]:
        """Delete a share record and purge unreferenced messages from the relay channel."""
        return await self._share_service.delete_share(share_id)

    # --- Runtime Setting & Bridge Callback Facades ---
    def set_transfer_concurrency_limit(self, limit: int) -> None:
        """Forward transfer concurrency limit updates through the service facade."""
        if self._transfer_service is not None:
            self._transfer_service.set_concurrency_limit(limit)

    def apply_transfer_speed_limits(
        self,
        *,
        enabled: Optional[bool] = None,
        upload_mbps: Optional[float] = None,
        download_mbps: Optional[float] = None,
    ) -> None:
        """Forward transfer rate-limit updates through the service facade."""
        if self._transfer_service is not None and hasattr(self._transfer_service, "apply_speed_limits"):
            kwargs: Dict[str, Any] = {}
            if enabled is not None:
                kwargs["enabled"] = enabled
            if upload_mbps is not None:
                kwargs["upload_mbps"] = upload_mbps
            if download_mbps is not None:
                kwargs["download_mbps"] = download_mbps
            self._transfer_service.apply_speed_limits(**kwargs)

    def set_transfer_prevent_sleep(self, enabled: bool) -> None:
        """Forward sleep-inhibition setting updates through the service facade."""
        if self._transfer_service is not None and hasattr(self._transfer_service, "set_prevent_sleep"):
            self._transfer_service.set_prevent_sleep(enabled)

    def set_preview_cache_limit_gb(self, limit_gb: float) -> None:
        """Forward preview cache size limit updates through the service facade."""
        if self._preview_cache is not None and hasattr(self._preview_cache, "set_max_cache_size_gb"):
            self._preview_cache.set_max_cache_size_gb(limit_gb)

    def apply_realtime_throttle_settings(
        self,
        *,
        enabled: Optional[bool] = None,
        throttle_mbps: Optional[float] = None,
        idle_seconds: Optional[float] = None,
    ) -> None:
        """Forward realtime demand throttle setting updates through the service facade."""
        if self._transfer_service is not None and hasattr(self._transfer_service, "apply_realtime_throttle_settings"):
            self._transfer_service.apply_realtime_throttle_settings(
                enabled=enabled,
                throttle_mbps=throttle_mbps,
                idle_seconds=idle_seconds,
            )

    def apply_default_runtime_settings(
        self,
        *,
        preview_cache_limit_gb: int = 3,
        max_concurrent_transfers: int = 3,
        speed_limit_enabled: bool = False,
        upload_speed_limit_mbps: float = 0.0,
        download_speed_limit_mbps: float = 0.0,
        prevent_sleep_during_transfer: bool = True,
        realtime_demand_throttle_enabled: bool = True,
        realtime_demand_throttle_mbps: float = 1.0,
        realtime_demand_idle_seconds: float = 3.0,
    ) -> None:
        """Apply restored default runtime settings across transfer and cache services."""
        self.set_preview_cache_limit_gb(int(preview_cache_limit_gb))
        self.set_transfer_concurrency_limit(max_concurrent_transfers)
        self.apply_transfer_speed_limits(
            enabled=bool(speed_limit_enabled),
            upload_mbps=upload_speed_limit_mbps,
            download_mbps=download_speed_limit_mbps,
        )
        self.apply_realtime_throttle_settings(
            enabled=bool(realtime_demand_throttle_enabled),
            throttle_mbps=realtime_demand_throttle_mbps,
            idle_seconds=realtime_demand_idle_seconds,
        )
        self.set_transfer_prevent_sleep(bool(prevent_sleep_during_transfer))

    def attach_bridge_callbacks(
        self,
        *,
        file_status_cb: Optional[Callable] = None,
        folder_refresh_cb: Optional[Callable] = None,
        audio_state_cb: Optional[Callable] = None,
        transfer_progress_cb: Optional[Callable] = None,
        component_progress_cb: Optional[Callable] = None,
    ) -> None:
        """Attach UI bridge event emitters to underlying domain services."""
        if self._transfer_service is not None:
            if file_status_cb is not None:
                self._transfer_service.set_file_status_callback(file_status_cb)
            if folder_refresh_cb is not None:
                self._transfer_service.set_refresh_callback(folder_refresh_cb)
            if transfer_progress_cb is not None and callable(getattr(self._transfer_service, "set_progress_callback", None)):
                self._transfer_service.set_progress_callback(self._create_progress_adapter(transfer_progress_cb))
        if getattr(self, "_share_service", None) is not None and folder_refresh_cb is not None:
            self._share_service.set_refresh_callback(folder_refresh_cb)
        if getattr(self, "audio_player", None) is not None and audio_state_cb is not None:
            self.audio_player.set_state_callback(audio_state_cb)
        ing = getattr(self, "ingest_service", None)
        if ing is not None:
            if transfer_progress_cb is not None:
                ing.set_progress_callback(self._create_progress_adapter(transfer_progress_cb))
            if folder_refresh_cb is not None:
                ing.set_refresh_callback(folder_refresh_cb)
            ym = getattr(ing, "ytdlp_manager", None)
            if ym is not None and component_progress_cb is not None and callable(getattr(ym, "add_progress_listener", None)):
                ym.add_progress_listener(component_progress_cb)
        vm = getattr(self, "vendor_manager", None)
        if vm is not None and component_progress_cb is not None and callable(getattr(vm, "add_progress_listener", None)):
            vm.add_progress_listener(component_progress_cb)

    def detach_bridge_callbacks(
        self,
        *,
        connection_emitter: Optional[Callable] = None,
        file_status_cb: Optional[Callable] = None,
        folder_refresh_cb: Optional[Callable] = None,
        audio_state_cb: Optional[Callable] = None,
        component_progress_cb: Optional[Callable] = None,
    ) -> None:
        """Detach UI bridge event emitters only if they are still owned by the caller."""
        ss = getattr(self, "_shared_state", None)
        if ss is not None and connection_emitter is not None and getattr(ss, "connection_emitter", None) == connection_emitter:
            ss.connection_emitter = None

        ts = getattr(self, "_transfer_service", None)
        if ts is not None:
            if folder_refresh_cb is not None and getattr(ts, "_refresh_callback", None) == folder_refresh_cb and hasattr(ts, "set_refresh_callback"):
                ts.set_refresh_callback(None)
            if callable(getattr(ts, "set_progress_callback", None)):
                ts.set_progress_callback(None)
            watcher = getattr(ts, "watcher", None)
            if file_status_cb is not None and watcher is not None and getattr(watcher, "_callback", None) == file_status_cb:
                watcher._callback = None

        sh = getattr(self, "_share_service", None)
        if sh is not None and folder_refresh_cb is not None and getattr(sh, "_refresh_callback", None) == folder_refresh_cb and hasattr(sh, "set_refresh_callback"):
            sh.set_refresh_callback(None)

        ap = getattr(self, "audio_player", None)
        if ap is not None and audio_state_cb is not None and getattr(ap, "_state_callback", None) == audio_state_cb and hasattr(ap, "set_state_callback"):
            ap.set_state_callback(None)

        ing = getattr(self, "ingest_service", None)
        if ing is not None:
            if hasattr(ing, "set_progress_callback"):
                ing.set_progress_callback(None)
            if folder_refresh_cb is not None and getattr(ing, "_refresh_callback", None) == folder_refresh_cb and hasattr(ing, "set_refresh_callback"):
                ing.set_refresh_callback(None)
            ym = getattr(ing, "ytdlp_manager", None)
            if ym is not None and component_progress_cb is not None and callable(getattr(ym, "remove_progress_listener", None)):
                ym.remove_progress_listener(component_progress_cb)

        vm = getattr(self, "vendor_manager", None)
        if vm is not None and component_progress_cb is not None and callable(getattr(vm, "remove_progress_listener", None)):
            vm.remove_progress_listener(component_progress_cb)
