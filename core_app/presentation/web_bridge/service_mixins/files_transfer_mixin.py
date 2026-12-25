"""Auth, file/folder CRUD, transfer, share, and runtime facade delegates for TDriveService."""

import os
from typing import Any, Callable, Dict, List, Optional


class FilesTransferServiceMixin:
    """Mixin delegating auth, filesystem, transfer, share, and runtime setting facades."""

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
        if result.get("success"):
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
    ) -> Dict[str, Any]:
        adapter = self._create_progress_adapter(progress_callback)
        task_coro = self._transfer_service.upload_folder_recursive(
            parent_id, folder_path, task_id, adapter, conflict_policy=conflict_policy
        )
        self._schedule_background_task(task_coro)
        return {"success": True}

    def check_local_download_conflicts(self, items: List[Dict[str, Any]], destination_dir: str) -> Dict[str, Any]:
        """Inspect destination_dir for existing local files/folders matching sanitized download item names."""
        from core_app.infrastructure.local_fs import file_processor as fp

        if not destination_dir or not os.path.isdir(destination_dir):
            return {"success": True, "conflicts": []}

        conflicts: List[Dict[str, Any]] = []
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
            if os.path.exists(candidate):
                conflicts.append({
                    "name": raw_name,
                    "type": item_type,
                    "local_path": candidate,
                })
        return {"success": True, "conflicts": conflicts}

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
