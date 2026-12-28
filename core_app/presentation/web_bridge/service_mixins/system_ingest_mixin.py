"""Diagnostics, vendor components, updater, Telegram browser, and ingest facade mixin."""

import asyncio
import inspect
import logging
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional

from core_app.application.preview.vlc_runtime import release_shared_video_instance
from core_app.core import utils
from core_app.core.app_info import APP_VERSION
from core_app.core.errors import ErrorCode
from core_app.presentation.web_bridge.service_diagnostics import (
    clear_service_preview_cache,
    collect_system_diagnostics,
)

logger = logging.getLogger(__name__)


class SystemIngestServiceMixin:
    """Mixin delegating diagnostics, updates, vendor components, TG browser, and ingest."""

    if TYPE_CHECKING:
        _auth_service: Any
        _has_unsynced_forward_db_changes: Any
        _shared_state: Any
        audio_player: Any
        forward_metadata_manager: Any
        ingest_service: Any
        metadata_manager: Any
        share_metadata_manager: Any
        start_background_services: Any
        update_manager: Any
        vendor_manager: Any
        video_player: Any

    def get_system_diagnostics(self) -> Dict[str, Any]:
        """Collect sanitized runtime health, storage group, bot pool, and cache metrics."""
        return collect_system_diagnostics(self)

    async def force_cloud_sync(self) -> Dict[str, Any]:
        """Immediately flush main_db, share_db, and forward_db metadata snapshots to Telegram."""
        state = self._shared_state
        client = getattr(state, "client", None)
        if not state or not client or not state.is_logged_in or not client.is_connected():
            return {"success": False, "error_code": ErrorCode.CLIENT_NOT_CONNECTED}

        synced_main = False
        synced_share = False
        synced_forward = False
        share_needed = bool(getattr(self, "share_metadata_manager", None) and getattr(state, "relay_channel_id", None))
        forward_needed = bool(getattr(self, "forward_metadata_manager", None) and self._has_unsynced_forward_db_changes())
        try:
            synced_main = bool(
                await self.metadata_manager.sync_db_to_cloud(client, state.group_id, state.api_id)
            )
            if share_needed:
                synced_share = bool(
                    await self.share_metadata_manager.sync_db_to_cloud(client, state.group_id, state.api_id)
                )
            if forward_needed:
                synced_forward = bool(
                    await self.forward_metadata_manager.sync_db_to_cloud(client, state.group_id, state.api_id)
                )
            overall_ok = bool(synced_main and (synced_share or not share_needed) and (synced_forward or not forward_needed))
            result: Dict[str, Any] = {
                "success": overall_ok,
                "synced_main": synced_main,
                "synced_share": synced_share,
                "synced_forward": synced_forward,
            }
            if not overall_ok:
                result["error_code"] = ErrorCode.INTERNAL_ERROR
            return result
        except Exception as exc:
            logger.error(f"Manual cloud sync failed: {exc}", exc_info=True)
            return {
                "success": False,
                "synced_main": synced_main,
                "synced_share": synced_share,
                "error_code": ErrorCode.INTERNAL_ERROR,
            }

    def get_db_encryption_status(self) -> Dict[str, Any]:
        """Return whether custom cloud DB encryption is enabled and whether the DB is locked."""
        state = getattr(self, "_shared_state", None)
        return {
            "success": True,
            "enabled": bool(getattr(state, "db_encryption_password", None)),
            "locked": bool(getattr(state, "db_locked", False)),
        }

    async def unlock_db_encryption(self, password: str) -> Dict[str, Any]:
        """Unlock password-protected cloud DBs, then start deferred background services."""
        res = await self._auth_service.unlock_cloud_db(password)
        if isinstance(res, dict) and res.get("success"):
            await self.start_background_services()
        return res

    @staticmethod
    def _should_reencrypt_db_snapshot(manager: Any) -> bool:
        """Return True when a secondary DB manager is initialized, has data, or has a cloud base."""
        if manager is None:
            return False
        if getattr(manager, "_base_msg_ref", None) is not None:
            return True
        if getattr(getattr(manager, "db", None), "_initialized", False):
            return True
        try:
            with manager.db.locked_connection() as conn:
                for table in manager.ALLOWED_TABLES:
                    if conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() is not None:
                        return True
        except Exception:
            return False
        return False

    async def update_db_encryption_password(
        self, enabled: bool, new_password: str = "", current_password: str = ""
    ) -> Dict[str, Any]:
        """Enable, change, or disable custom cloud DB encryption with immediate Base re-upload."""
        state = getattr(self, "_shared_state", None)
        client = getattr(state, "client", None)
        if not state or not client or not state.is_logged_in or not client.is_connected():
            return {"success": False, "error_code": ErrorCode.CLIENT_NOT_CONNECTED}
        if getattr(state, "db_locked", False):
            return {"success": False, "error_code": ErrorCode.DB_PASSWORD_REQUIRED}

        prev_password = getattr(state, "db_encryption_password", None)
        if prev_password:
            if current_password != prev_password:
                return {"success": False, "error_code": ErrorCode.DB_PASSWORD_INVALID}
        if enabled:
            if not isinstance(new_password, str) or len(new_password) < 6 or new_password.strip() == "":
                return {"success": False, "error_code": ErrorCode.DB_PASSWORD_TOO_SHORT}
        else:
            if not prev_password:
                return {"success": True, "enabled": False}

        state.db_encryption_password = new_password if enabled else None
        try:
            main_ok = bool(
                await self.metadata_manager.sync_db_to_cloud(
                    client, state.group_id, state.api_id, force_base=True, purge_old_bases=True
                )
            )
            if not main_ok:
                raise RuntimeError("Failed to upload main DB snapshot with the new encryption key.")
            for manager in (
                getattr(self, "share_metadata_manager", None),
                getattr(self, "forward_metadata_manager", None),
            ):
                if manager is None or not self._should_reencrypt_db_snapshot(manager):
                    continue
                ok = bool(
                    await manager.sync_db_to_cloud(
                        client, state.group_id, state.api_id, force_base=True, purge_old_bases=True
                    )
                )
                if not ok:
                    raise RuntimeError(f"Failed to upload {manager.DB_LABEL} snapshot with the new encryption key.")
        except Exception as exc:
            logger.error("Failed to update DB encryption password: %s", exc, exc_info=True)
            state.db_encryption_password = prev_password
            return {"success": False, "error_code": ErrorCode.INTERNAL_ERROR}

        persisted = await asyncio.to_thread(
            self._auth_service.save_db_encryption_password, state.db_encryption_password
        )
        if not persisted:
            logger.warning("DB encryption password updated in memory, but failed to persist to info.json.")
        return {"success": True, "enabled": bool(enabled)}

    def clear_preview_cache(self) -> Dict[str, Any]:
        """Purge decrypted/encrypted local preview caches on disk and in memory."""
        return clear_service_preview_cache(self)

    def get_components_status(self) -> Dict[str, Any]:
        """Return installation and resume statuses for all runtime vendor components."""
        return {
            "success": True,
            "app_version": APP_VERSION,
            "components": self.vendor_manager.get_all_statuses(),
        }

    async def download_component(
        self,
        component_name: str,
        reinstall: bool = False,
        progress_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> Dict[str, Any]:
        """Download, verify SHA-256, and extract a runtime component."""
        if component_name == "vlc" and reinstall:
            if getattr(self, "audio_player", None) and hasattr(self.audio_player, "cleanup"):
                cleanup_fn = self.audio_player.cleanup
                sig_params: Any
                try:
                    sig_params = inspect.signature(cleanup_fn).parameters
                except (TypeError, ValueError):
                    sig_params = {}
                if "release_timer" in sig_params:
                    await asyncio.to_thread(cleanup_fn, False)
                else:
                    await asyncio.to_thread(cleanup_fn)
            await asyncio.to_thread(release_shared_video_instance)
        return await self.vendor_manager.ensure_component(
            component_name,
            reinstall=bool(reinstall),
            progress_callback=progress_callback,
        )

    def cancel_component_download(self, component_name: str) -> Dict[str, Any]:
        """Cancel an in-flight component download while preserving partial progress."""
        cancelled = self.vendor_manager.cancel_download(component_name)
        return {"success": True, "cancelled": bool(cancelled), "component": component_name}

    async def check_for_updates(self, force: bool = False) -> Dict[str, Any]:
        """Check GitHub Releases for a newer version without initiating a download."""
        return await self.update_manager.check_for_updates(force=bool(force))

    async def download_update(
        self,
        progress_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> Dict[str, Any]:
        """Download the update installer explicitly approved by the user."""
        return await self.update_manager.download_update(progress_callback=progress_callback)

    def cancel_update_download(self) -> Dict[str, Any]:
        """Cancel an active installer download."""
        return {"success": True, "cancelled": bool(self.update_manager.cancel_download())}

    def skip_update_version(self, version: str) -> Dict[str, Any]:
        """Record a skipped version so background checks stay quiet for that release."""
        return self.update_manager.skip_version(version)

    def prepare_update_install(self, installer_path: str = "") -> Dict[str, Any]:
        """Verify the staged installer and arm deferred launch for graceful application shutdown."""
        validation = self.update_manager.validate_installer(installer_path or None)
        if validation.get("success"):
            self._pending_update_installer_path = validation["installer_path"]
        return validation

    def install_downloaded_update(self, installer_path: str = "") -> Dict[str, Any]:
        """Launch the downloaded installer so TDrive can shut down and upgrade cleanly."""
        prepared_path = str(getattr(self, "_pending_update_installer_path", "") or "").strip()
        requested_path = str(installer_path or "").strip()
        target = requested_path or prepared_path or None
        self._pending_update_installer_path = ""
        # Skip redundant SHA-256 hashing when prepare_update_install already verified this exact path.
        if prepared_path and (not requested_path or requested_path == prepared_path):
            if hasattr(self.update_manager, "launch_prepared_installer"):
                return self.update_manager.launch_prepared_installer(prepared_path)
        return self.update_manager.launch_installer(target)

    def get_session_logs(self, level: str = "ALL", limit: int = 500) -> Dict[str, Any]:
        """Read sanitized log entries from the active session JSONL log file."""
        from core_app.presentation.web_bridge.service_diagnostics import read_session_logs

        return read_session_logs(level=level, limit=limit)

    async def list_tg_dialogs(self, search_query: str = "") -> Dict[str, Any]:
        """List accessible Telegram dialogs excluding TDrive internal channels."""
        client = await utils.ensure_client_connected(self._shared_state)
        if not client:
            return {"success": False, "error_code": ErrorCode.CLIENT_NOT_CONNECTED, "dialogs": []}
        dialogs = await self.ingest_service.tg_browser_service.list_dialogs(client, search_query=search_query)
        return {"success": True, "dialogs": dialogs}

    async def list_tg_dialogs_page(
        self,
        search_query: str = "",
        limit: int = 25,
        offset_date: float = 0.0,
        force_refresh: bool = False,
    ) -> Dict[str, Any]:
        """List one paginated page of Telegram dialogs with SWR local cache shortcut."""
        tg_browser = self.ingest_service.tg_browser_service
        if not force_refresh and hasattr(tg_browser, "get_cached_dialogs_page"):
            cached = await asyncio.to_thread(
                tg_browser.get_cached_dialogs_page,
                "all",
                str(search_query or ""),
                int(limit or 25),
                float(offset_date or 0.0),
            )
            if isinstance(cached, dict):
                return {"success": True, **cached}
        client = await utils.ensure_client_connected(self._shared_state)
        if not client:
            return {
                "success": False,
                "error_code": ErrorCode.CLIENT_NOT_CONNECTED,
                "dialogs": [],
                "has_more": False,
                "next_offset_date": 0.0,
            }
        res = await tg_browser.list_dialogs_page(
            client,
            search_query=str(search_query or ""),
            limit=int(limit or 25),
            offset_date=float(offset_date or 0.0),
            force_refresh=bool(force_refresh),
        )
        return {"success": True, **res}

    async def list_tg_forum_topics(self, chat_id: int, force_refresh: bool = False) -> Dict[str, Any]:
        """List forum topics for a Telegram supergroup/forum with SWR local cache shortcut."""
        tg_browser = self.ingest_service.tg_browser_service
        if not force_refresh and hasattr(tg_browser, "get_cached_forum_topics"):
            cached = await asyncio.to_thread(tg_browser.get_cached_forum_topics, int(chat_id))
            if isinstance(cached, dict):
                return {"success": True, **cached}
        client = await utils.ensure_client_connected(self._shared_state)
        if not client:
            return {"success": False, "error_code": ErrorCode.CLIENT_NOT_CONNECTED, "topics": []}
        if hasattr(tg_browser, "list_forum_topics_cached"):
            res = await tg_browser.list_forum_topics_cached(
                client, int(chat_id), force_refresh=bool(force_refresh)
            )
            return {"success": True, **res}
        topics = await tg_browser.list_forum_topics(client, int(chat_id))
        return {"success": True, "topics": topics, "from_cache": False, "cache_stale": False}

    async def list_tg_messages(
        self,
        chat_id: int,
        topic_id: Optional[int] = None,
        offset_id: int = 0,
        limit: int = 40,
        media_filter: str = "all",
        search_query: str = "",
        around_msg_id: Optional[int] = None,
        force_refresh: bool = False,
        min_id: int = 0,
        unread_after_msg_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Fetch paginated Telegram messages/media with SWR local cache shortcut."""
        tg_browser = self.ingest_service.tg_browser_service
        if (
            not force_refresh
            and not around_msg_id
            and not min_id
            and not unread_after_msg_id
            and hasattr(tg_browser, "get_cached_messages")
        ):
            cached = await asyncio.to_thread(
                tg_browser.get_cached_messages,
                int(chat_id),
                topic_id,
                str(media_filter or "all"),
                str(search_query or ""),
                int(offset_id),
                int(limit),
            )
            if isinstance(cached, dict):
                return {"success": True, **cached}
        client = await utils.ensure_client_connected(self._shared_state)
        if not client:
            return {"success": False, "error_code": ErrorCode.CLIENT_NOT_CONNECTED, "messages": []}
        res = await tg_browser.list_messages(
            client,
            chat_id=int(chat_id),
            topic_id=topic_id,
            offset_id=int(offset_id),
            limit=int(limit),
            media_filter=str(media_filter or "all"),
            search_query=str(search_query or ""),
            around_msg_id=around_msg_id,
            force_refresh=bool(force_refresh),
            min_id=int(min_id or 0),
            unread_after_msg_id=unread_after_msg_id,
        )
        return {"success": True, **res}

    def resolve_tg_link(self, link: str) -> Optional[Dict[str, Any]]:
        """Parse t.me/ or tg:// links synchronously."""
        return self.ingest_service.tg_browser_service.resolve_tg_link(link)

    async def resolve_tg_target(self, link: str) -> Optional[Dict[str, Any]]:
        """Parse a Telegram link and resolve public usernames to a numeric chat_id."""
        client = await utils.ensure_client_connected(self._shared_state)
        if not client:
            return self.ingest_service.tg_browser_service.resolve_tg_link(link)
        return await self.ingest_service.tg_browser_service.resolve_tg_target(client, link)

    def get_original_tg_source(self, map_id: int) -> Optional[Dict[str, Any]]:
        """Look up original (src_chat_id, src_msg_id) metadata for a forwarded drive file."""
        return self.ingest_service.tg_browser_service.get_original_source_for_file(int(map_id))

    async def prepare_tg_video_preview(self, chat_id: int, msg_id: int, title: str = "Telegram Video") -> Dict[str, Any]:
        """Ensure VideoStreamer is running and return a token-gated /tg_preview/ streaming URL."""
        if not self.video_player:
            return {"success": False, "error_code": ErrorCode.INTERNAL_ERROR}
        if not self.video_player.runner:
            await self.video_player.start()
        url = self.video_player.get_tg_preview_url(int(chat_id), int(msg_id))
        if not url:
            return {"success": False, "error_code": ErrorCode.INTERNAL_ERROR}
        return {"success": True, "url": url, "title": str(title or f"tg_{msg_id}")}

    def classify_ingest_url(self, raw_input: str) -> Dict[str, Any]:
        """Classify omnibox or clipboard URL input in <10ms."""
        return self.ingest_service.url_router.classify(raw_input)

    async def parse_ingest_url(
        self,
        url: str,
        cookies: Optional[List[Dict[str, Any]]] = None,
        headers: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        """Parse a web URL or direct media endpoint for ingest confirmation."""
        return await self.ingest_service.parse_url(url, cookies=cookies, headers=headers)

    async def enqueue_web_ingest(self, **kwargs) -> Dict[str, Any]:
        """Queue a Strategy 1/2/3 web ingest task."""
        return await self.ingest_service.enqueue_web_ingest(**kwargs)

    async def enqueue_mse_mux_ingest(self, session, **kwargs) -> Dict[str, Any]:
        """Losslessly mux captured MSE buffers and save to disk or cloud."""
        return await self.ingest_service.enqueue_mse_mux_ingest(session, **kwargs)

    async def enqueue_telegram_ingest(
        self,
        items: List[Dict[str, Any]],
        target_folder_id: Optional[int] = None,
        mode: str = "forward",
        local_dir: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Queue a Strategy 4 Telegram forward, encrypted re-upload, or direct local download batch."""
        return await self.ingest_service.enqueue_telegram_ingest(
            items=items, target_folder_id=target_folder_id, mode=mode, local_dir=local_dir
        )

    async def cancel_ingest_task(self, task_id: str) -> Dict[str, Any]:
        """Cancel an active web/TG ingest background task."""
        return await self.ingest_service.cancel_ingest_task(task_id)

    def get_ingest_tools_status(self) -> Dict[str, Any]:
        """Return availability status of FFmpeg, yt-dlp, and Deno tools."""
        return self.ingest_service.get_ingest_tools_status()

    async def update_ytdlp_tool(self, force: bool = True) -> Dict[str, Any]:
        """Download and verify latest yt-dlp binary via GitHub SHA2-256SUMS."""
        return await self.ingest_service.update_ytdlp(force=force)

    async def ensure_ingest_tools(
        self,
        force_update_ytdlp: bool = False,
        progress_callback=None,
    ) -> Dict[str, Any]:
        """Ensure managed yt-dlp (+ Deno) and FFmpeg binaries are installed via forced download."""
        return await self.ingest_service.ensure_ingest_tools(
            force_update_ytdlp=bool(force_update_ytdlp),
            progress_callback=progress_callback,
        )

    def get_ingest_task_log(self, task_id: str) -> Dict[str, Any]:
        """Fetch persisted yt-dlp/ffmpeg diagnostic log tail for a failed or active ingest task."""
        return self.ingest_service.get_ingest_task_log(task_id)

    async def recover_unfinished_ingests(self) -> Dict[str, Any]:
        """Resume interrupted recoverable web_ingest tasks."""
        return await self.ingest_service.recover_unfinished_ingests()

    async def retry_failed_ingests(self) -> Dict[str, Any]:
        """Retry failed web_ingest tasks holding persisted ingest options."""
        return await self.ingest_service.retry_failed_ingests()
