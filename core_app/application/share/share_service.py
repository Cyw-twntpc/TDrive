"""Application service orchestrating TDrive-to-TDrive sharing, deduplication, and import."""

import asyncio
import base64
import io
import logging
import re
import time
from collections import defaultdict
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple, TYPE_CHECKING

from core_app.application.share.forward_importer import ShareForwardImportMixin
from core_app.application.share.relay_helpers import ShareRelayMixin
from core_app.application.share.share_packager import (
    build_auto_share_title,
    build_structure_preview,
    collect_selection_tree,
    summarize_package_tree,
)
from core_app.core import share_crypto, utils
from core_app.core.errors import ErrorCode
from core_app.infrastructure.database.main_db.database import DatabaseConnection
from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository
from core_app.infrastructure.database.share_db.share_database import ShareDatabaseConnection
from core_app.infrastructure.database.share_db.share_repository import ShareRepository
from core_app.infrastructure.telegram import telegram_comms

if TYPE_CHECKING:
    from core_app.application.file_system.thumbnail.manager import ThumbnailManager
    from core_app.application.file_system.thumbnail.pack_publisher import ThumbnailPackPublisher
    from core_app.core.shared_state import SharedState
    from core_app.infrastructure.telegram.share_metadata_manager import ShareMetadataManager

logger = logging.getLogger(__name__)

SUPPORTED_SHARE_PACKAGE_VERSION = 2


class ShareService(ShareRelayMixin, ShareForwardImportMixin):
    """Handles creating encrypted share packages, importing links, and deleting shares."""

    _PREVIEW_CACHE_TTL_SEC = 300.0
    _PREVIEW_CACHE_MAX_ITEMS = 5
    _PROFILE_CACHE_TTL_SEC = 600.0

    def __init__(
        self,
        shared_state: "SharedState",
        main_db: DatabaseConnection,
        share_db: ShareDatabaseConnection,
        share_metadata_manager: "ShareMetadataManager",
        thumb_manager: "ThumbnailManager",
        *,
        pack_publisher: Optional["ThumbnailPackPublisher"] = None,
    ):
        self.shared_state = shared_state
        self.main_db = main_db
        self.share_db = share_db
        self.share_metadata_manager = share_metadata_manager
        self.thumb_manager = thumb_manager
        self.pack_publisher: Optional["ThumbnailPackPublisher"] = pack_publisher
        self.share_repo = ShareRepository(self.share_db)
        self._refresh_callback: Optional[Callable[[List[int]], None]] = None
        # Short-lived cache of decrypted package_dict keyed by canonical share link so preview -> confirm avoids double download
        self._preview_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}
        self._sharer_profile_cache: Optional[Tuple[int, float, Dict[str, Optional[str]]]] = None
        self._active_op_count: int = 0
        self._share_op_lock: asyncio.Lock = asyncio.Lock()
        self._pending_create_rollback: Optional[Dict[str, Any]] = None

    def reset_caches(self) -> None:
        """Clear in-memory share preview and sharer profile caches on account logout."""
        self._preview_cache.clear()
        self._sharer_profile_cache = None
        self._pending_create_rollback = None

    def _get_share_op_lock(self) -> asyncio.Lock:
        lock = getattr(self, "_share_op_lock", None)
        if lock is None:
            lock = asyncio.Lock()
            self._share_op_lock = lock
        return lock

    @staticmethod
    def _sanitize_import_name(raw: Any, fallback: str = "Untitled") -> str:
        """Normalize untrusted shared folder/file names against Windows reserved chars and system folder collisions."""
        cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(raw or ""))
        cleaned = cleaned.strip().rstrip(". ")
        if not cleaned or cleaned in (".", ".."):
            cleaned = fallback
        if cleaned.lower() in ("recycle bin", "tdrive"):
            cleaned = f"{cleaned} (imported)"
        return cleaned

    @staticmethod
    def _sanitize_avatar_b64(raw: Any) -> Optional[str]:
        """Validate base64-encoded sharer avatar bytes against known raster image headers."""
        if not isinstance(raw, str):
            return None
        cleaned = "".join(raw.split())
        if not cleaned or len(cleaned) > 256 * 1024:
            return None
        try:
            decoded = base64.b64decode(cleaned, validate=True)
        except Exception:
            return None
        is_jpeg = decoded.startswith(b"\xff\xd8\xff")
        is_png = decoded.startswith(b"\x89PNG\r\n\x1a\n")
        is_webp = len(decoded) >= 12 and decoded[:4] == b"RIFF" and decoded[8:12] == b"WEBP"
        if not (is_jpeg or is_png or is_webp):
            return None
        return base64.b64encode(decoded).decode("ascii")

    def has_active_operations(self) -> bool:
        """Return True while any share create, preview, or import operation is running."""
        return self._active_op_count > 0

    @staticmethod
    def _format_preview_size(size_bytes: float) -> str:
        """Format raw byte size into human-readable string matching repository conventions."""
        val = float(size_bytes or 0)
        for unit in ("B", "KB", "MB", "GB", "TB"):
            if val < 1024.0 or unit == "TB":
                return f"{int(val)} B" if unit == "B" else f"{val:.1f} {unit}"
            val /= 1024.0
        return "0 B"

    @staticmethod
    def _format_timestamp(ts: Optional[float]) -> str:
        """Format Unix timestamp into local display string."""
        try:
            return datetime.fromtimestamp(float(ts)).strftime("%Y/%m/%d %H:%M") if ts else ""
        except (TypeError, ValueError, OSError):
            return ""

    def _get_cached_preview(self, share_link: str) -> Optional[Dict[str, Any]]:
        """Return cached decrypted package_dict if fresh, evicting expired entry."""
        entry = self._preview_cache.get(share_link)
        if not entry:
            return None
        cached_at, pkg = entry
        if (time.time() - cached_at) > self._PREVIEW_CACHE_TTL_SEC:
            self._preview_cache.pop(share_link, None)
            return None
        return pkg

    def _store_cached_preview(self, share_link: str, package_dict: Dict[str, Any]) -> None:
        """Store decrypted package_dict in bounded preview cache."""
        while len(self._preview_cache) >= self._PREVIEW_CACHE_MAX_ITEMS:
            oldest_key = min(self._preview_cache, key=lambda k: self._preview_cache[k][0])
            self._preview_cache.pop(oldest_key, None)
        self._preview_cache[share_link] = (time.time(), package_dict)

    def set_refresh_callback(self, callback: Callable[[List[int]], None]) -> None:
        """Register callback invoked with affected folder IDs after share import."""
        self._refresh_callback = callback

    @staticmethod
    def _emit_progress(
        progress_cb: Optional[Callable[[Dict[str, Any]], None]],
        stage: str,
        current: int = 0,
        total: int = 0,
        dedup_count: int = 0,
    ) -> None:
        if progress_cb:
            try:
                progress_cb({
                    "stage": stage,
                    "current": current,
                    "total": total,
                    "dedup_count": dedup_count,
                })
            except Exception as exc:
                logger.debug(f"Share progress callback failed: {exc}")

    async def create_share(
        self,
        items: List[Dict[str, Any]],
        progress_cb: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> Dict[str, Any]:
        """Package selected files/folders, deduplicate & forward chunks to relay, and return encrypted link."""
        client = await utils.ensure_client_connected(self.shared_state)
        if not client:
            return {"success": False, "error_code": ErrorCode.CONNECTION_FAILED}

        relay_channel_id, invite_hash = await self._ensure_relay_ready(client)
        if not relay_channel_id or not invite_hash:
            return {"success": False, "error_code": ErrorCode.SHARE_RELAY_NOT_READY}

        self._emit_progress(progress_cb, "scanning")
        root_items, unique_files, stats = await asyncio.to_thread(collect_selection_tree, self.main_db, items)
        if not root_items:
            return {"success": False, "error_code": ErrorCode.SHARE_EMPTY_SELECTION}

        async with self._get_share_op_lock():
            self._active_op_count += 1
            self.share_db.sync_manager.set_busy(True)
            self._pending_create_rollback = None
            sent_pkg_msg_id: Optional[int] = None
            try:
                total_unique = len(unique_files)
                package_files, dedup_count = await self._prepare_share_files_for_relay(
                    client, relay_channel_id, unique_files, progress_cb
                )
                sharer_profile = await self._fetch_sharer_profile(client)
                has_native_forwarded = any(
                    bool(entry.get("is_forwarded_native")) for entry in package_files.values()
                )
                package_dict = {
                    "v": 2 if has_native_forwarded else 1,
                    "created_at": time.time(),
                    "sharer": sharer_profile,
                    "root_items": root_items,
                    "files": package_files,
                }

                pkg_key, pkg_key_b64 = share_crypto.generate_package_key()
                encrypted_pkg = await asyncio.to_thread(share_crypto.encrypt_share_package, package_dict, pkg_key)

                def _send_pkg():
                    buf = io.BytesIO(encrypted_pkg)
                    buf.name = "share_pkg.bin"
                    return client.send_file(relay_channel_id, file=buf, force_document=True)

                pkg_msg = await telegram_comms._retry_with_backoff(_send_pkg)
                sent_pkg_msg_id = int(pkg_msg.id)
                share_token = share_crypto.encode_share_link(invite_hash, sent_pkg_msg_id, pkg_key_b64)

                share_record = await asyncio.to_thread(
                    self.share_repo.create_share_record,
                    share_token,
                    build_auto_share_title(root_items),
                    sent_pkg_msg_id,
                    relay_channel_id,
                    stats["item_count"],
                    stats["folder_count"],
                    stats["file_count"],
                    stats["total_size"],
                    build_structure_preview(root_items),
                    list(unique_files.keys()),
                )
                self._pending_create_rollback = None
                self._emit_progress(progress_cb, "done", total_unique, total_unique, dedup_count)
                return {"success": True, "share": share_record, "dedup_count": dedup_count}
            except asyncio.CancelledError:
                await self._rollback_failed_create(client, relay_channel_id, sent_pkg_msg_id)
                raise
            except Exception as exc:
                logger.error(f"Failed to create share: {exc}", exc_info=True)
                await self._rollback_failed_create(client, relay_channel_id, sent_pkg_msg_id)
                return {"success": False, "error_code": ErrorCode.TASK_FAILED}
            finally:
                self._pending_create_rollback = None
                self.share_db.sync_manager.set_busy(False)
                self._active_op_count = max(0, self._active_op_count - 1)

    async def _resolve_relay_peer(self, client, invite_hash: str) -> Tuple[Any, bool]:
        """Resolve the relay channel peer for invite_hash, returning (peer, joined_by_us)."""
        own_relay_id = getattr(self.shared_state, "relay_channel_id", None)
        own_invite_hash = getattr(self.shared_state, "relay_invite_hash", None)
        if own_relay_id and own_invite_hash and invite_hash == own_invite_hash:
            return own_relay_id, False
        return await telegram_comms.join_relay_channel(client, invite_hash)

    async def _download_and_decrypt_package(
        self, client, relay_peer: Any, pkg_msg_id: int, pkg_key: bytes
    ) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        """Fetch the encrypted package message from relay_peer and decrypt it."""
        hub = getattr(self.shared_state, "client_hub", None)
        if (
            hub is not None
            and callable(getattr(hub, "execute", None))
            and isinstance(relay_peer, int)
            and not isinstance(relay_peer, bool)
        ):
            from core_app.infrastructure.telegram.client_hub import (
                ClientOp,
                ClientPriority,
                RequestScope,
                RoutingPolicy,
            )

            encrypted_pkg = await hub.execute(
                {
                    "source": "share.download_package",
                    "priority": ClientPriority.P1_INTERACTIVE_UI,
                    "op": ClientOp.DOWNLOAD_BYTES,
                    "target": {
                        "scope": RequestScope.RELAY_CHANNEL,
                        "channel_id": relay_peer,
                        "raw_msg_id": int(pkg_msg_id),
                    },
                    "routing": {
                        "policy": RoutingPolicy.MAIN_ONLY,
                        "allow_worker_bots": False,
                    },
                }
            )
            if not encrypted_pkg:
                return None, ErrorCode.SHARE_PACKAGE_NOT_FOUND
        else:
            msgs = await telegram_comms._retry_with_backoff(
                lambda: client.get_messages(relay_peer, ids=[pkg_msg_id])
            )
            pkg_msg = msgs[0] if isinstance(msgs, (list, tuple)) and msgs else msgs
            if not pkg_msg:
                return None, ErrorCode.SHARE_PACKAGE_NOT_FOUND

            encrypted_pkg = await telegram_comms._retry_with_backoff(lambda: pkg_msg.download_media(file=bytes))
            if not encrypted_pkg:
                return None, ErrorCode.SHARE_PACKAGE_NOT_FOUND

        try:
            package_dict = await asyncio.to_thread(share_crypto.decrypt_share_package, encrypted_pkg, pkg_key)
        except Exception as exc:
            logger.warning(f"Failed to decrypt share package msg {pkg_msg_id}: {exc}")
            return None, ErrorCode.SHARE_DECRYPT_FAILED
        try:
            pkg_version = int(package_dict.get("v", 1))
        except (TypeError, ValueError):
            return None, ErrorCode.SHARE_UNSUPPORTED_VERSION
        if pkg_version > SUPPORTED_SHARE_PACKAGE_VERSION or pkg_version < 1:
            logger.warning(
                "Unsupported share package version v=%s (max supported=%s).",
                pkg_version, SUPPORTED_SHARE_PACKAGE_VERSION,
            )
            return None, ErrorCode.SHARE_UNSUPPORTED_VERSION
        return package_dict, None

    def _compute_existing_file_map(self, files_map: Dict[str, Any]) -> Tuple[Dict[str, int], int]:
        """Return (hash -> existing file_id mapping, dedup_count) against receiver's main_db."""
        file_repo = FileRepository(self.main_db)
        hash_to_file_id = file_repo.find_files_by_hashes(list(files_map.keys()))
        return hash_to_file_id, len(hash_to_file_id)

    async def preview_share(
        self,
        share_link: str,
        progress_cb: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> Dict[str, Any]:
        """Inspect and summarize a share package without importing chunks, then leave relay."""
        self._emit_progress(progress_cb, "parsing")
        clean_link = str(share_link or "").strip()
        try:
            parsed = share_crypto.decode_share_link(clean_link)
        except ValueError as exc:
            logger.warning(f"Invalid share link rejected: {exc}")
            return {"success": False, "error_code": ErrorCode.SHARE_LINK_INVALID}

        client = await utils.ensure_client_connected(self.shared_state)
        if not client:
            return {"success": False, "error_code": ErrorCode.CONNECTION_FAILED}

        invite_hash = parsed["invite_hash"]
        pkg_msg_id = parsed["pkg_msg_id"]
        pkg_key = parsed["pkg_key"]
        own_invite_hash = getattr(self.shared_state, "relay_invite_hash", None)
        is_self_share = bool(own_invite_hash and invite_hash == own_invite_hash)

        package_dict = self._get_cached_preview(clean_link)
        relay_peer = None
        joined_by_us = False
        self._active_op_count += 1
        try:
            if package_dict is None:
                self._emit_progress(progress_cb, "joining")
                try:
                    relay_peer, joined_by_us = await self._resolve_relay_peer(client, invite_hash)
                except Exception as exc:
                    logger.warning(f"Failed to join relay channel via invite hash: {exc}")
                    return {"success": False, "error_code": ErrorCode.SHARE_JOIN_FAILED}

                self._emit_progress(progress_cb, "downloading")
                package_dict, pkg_err = await self._download_and_decrypt_package(
                    client, relay_peer, pkg_msg_id, pkg_key
                )
                if pkg_err or package_dict is None:
                    return {"success": False, "error_code": pkg_err or ErrorCode.SHARE_PACKAGE_NOT_FOUND}

            files_map = package_dict.get("files") or {}
            root_items = package_dict.get("root_items") or []
            sharer = package_dict.get("sharer") or {}
            sharer_name = sharer.get("name") or "TDrive User"
            sharer_avatar_b64 = self._sanitize_avatar_b64(sharer.get("avatar_b64"))
            created_at = package_dict.get("created_at")

            summary = summarize_package_tree(root_items, max_nodes=500)
            _existing_map, dedup_count = await asyncio.to_thread(self._compute_existing_file_map, files_map)
            self._store_cached_preview(clean_link, package_dict)

            self._emit_progress(progress_cb, "done")
            return {
                "success": True,
                "share_link": clean_link,
                "title": build_auto_share_title(root_items),
                "sharer_name": sharer_name,
                "sharer_avatar": sharer_avatar_b64,
                "created_at": created_at,
                "created_at_display": self._format_timestamp(created_at),
                "folder_count": summary["folder_count"],
                "file_count": summary["file_count"],
                "unique_file_count": len(files_map),
                "dedup_count": dedup_count,
                "raw_size": summary["total_size"],
                "size": self._format_preview_size(summary["total_size"]),
                "is_self_share": is_self_share,
                "structure_preview": summary["structure_preview"],
                "truncated": summary["truncated"],
            }
        except Exception as exc:
            logger.error(f"Share preview failed unexpectedly: {exc}", exc_info=True)
            return {"success": False, "error_code": ErrorCode.TASK_FAILED}
        finally:
            if joined_by_us and relay_peer is not None:
                self._emit_progress(progress_cb, "leaving")
                await self._leave_relay_safely(client, relay_peer)
            self._active_op_count = max(0, self._active_op_count - 1)

    async def _load_import_package_and_peer(
        self, client, clean_link: str, parsed: Dict[str, Any], progress_cb
    ) -> Tuple[Optional[Dict[str, Any]], Any, bool, Optional[str]]:
        """Load package from cache or relay channel, joining relay only when forwarding/download is needed."""
        invite_hash = parsed["invite_hash"]
        pkg_msg_id = parsed["pkg_msg_id"]
        pkg_key = parsed["pkg_key"]
        cached_package = self._get_cached_preview(clean_link)
        relay_peer = None
        joined_by_us = False

        if cached_package is not None:
            files_map = cached_package.get("files") or {}
            pre_existing_map, _ = await asyncio.to_thread(self._compute_existing_file_map, files_map)
            needs_forwarding = any(fhash not in pre_existing_map for fhash in files_map.keys())
            if needs_forwarding:
                self._emit_progress(progress_cb, "joining")
                try:
                    relay_peer, joined_by_us = await self._resolve_relay_peer(client, invite_hash)
                except Exception as exc:
                    logger.warning(f"Failed to join relay channel via invite hash: {exc}")
                    return None, None, False, ErrorCode.SHARE_JOIN_FAILED
            return cached_package, relay_peer, joined_by_us, None

        self._emit_progress(progress_cb, "joining")
        try:
            relay_peer, joined_by_us = await self._resolve_relay_peer(client, invite_hash)
        except Exception as exc:
            logger.warning(f"Failed to join relay channel via invite hash: {exc}")
            return None, None, False, ErrorCode.SHARE_JOIN_FAILED

        self._emit_progress(progress_cb, "downloading")
        try:
            package_dict, pkg_err = await self._download_and_decrypt_package(client, relay_peer, pkg_msg_id, pkg_key)
        except BaseException:
            if joined_by_us and relay_peer is not None:
                await self._leave_relay_safely(client, relay_peer)
            raise
        if pkg_err or package_dict is None:
            return None, relay_peer, joined_by_us, pkg_err or ErrorCode.SHARE_PACKAGE_NOT_FOUND
        return package_dict, relay_peer, joined_by_us, None

    async def import_share(
        self,
        share_link: str,
        progress_cb: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> Dict[str, Any]:
        """Join sender relay channel, decrypt package, deduplicate & super-batch import, then leave."""
        self._emit_progress(progress_cb, "parsing")
        clean_link = str(share_link or "").strip()
        try:
            parsed = share_crypto.decode_share_link(clean_link)
        except ValueError as exc:
            logger.warning(f"Invalid share link rejected: {exc}")
            return {"success": False, "error_code": ErrorCode.SHARE_LINK_INVALID}

        client = await utils.ensure_client_connected(self.shared_state)
        if not client:
            return {"success": False, "error_code": ErrorCode.CONNECTION_FAILED}

        async with self._get_share_op_lock():
            self._active_op_count += 1
            relay_peer = None
            joined_by_us = False
            rollback_msgs_by_group: Dict[int, List[int]] = defaultdict(list)
            inserted_file_ids: List[int] = []
            rollback_fwd_keys: List[str] = []
            tree_materialized = False
            try:
                package_dict, relay_peer, joined_by_us, load_err = await self._load_import_package_and_peer(
                    client, clean_link, parsed, progress_cb
                )
                if load_err or package_dict is None:
                    return {"success": False, "error_code": load_err or ErrorCode.SHARE_PACKAGE_NOT_FOUND}

                files_map = package_dict.get("files") or {}
                root_items = package_dict.get("root_items") or []
                sharer = package_dict.get("sharer") or {}
                sharer_name = sharer.get("name") or "TDrive User"
                sharer_avatar_b64 = self._sanitize_avatar_b64(sharer.get("avatar_b64"))
                total_unique = len(files_map)

                self.main_db.sync_manager.set_busy(True)
                try:
                    (
                        hash_to_file_id,
                        new_thumbs_by_file_id,
                        dedup_count,
                        relay_peer,
                        joined_by_us,
                    ) = await self._forward_import_files(
                        client,
                        relay_peer,
                        files_map,
                        FileRepository(self.main_db),
                        progress_cb,
                        invite_hash=parsed["invite_hash"],
                        joined_by_us=joined_by_us,
                        rollback_msgs_by_group=rollback_msgs_by_group,
                        inserted_file_ids=inserted_file_ids,
                        rollback_fwd_keys=rollback_fwd_keys,
                    )
                    self._emit_progress(progress_cb, "creating_structure", total_unique, total_unique, dedup_count)
                    (
                        shared_root_id, import_folder_id, import_folder_name,
                        folder_thumbs_map, imported_folders, imported_files,
                    ) = await asyncio.to_thread(
                        self._materialize_imported_tree,
                        root_items, sharer_name, sharer_avatar_b64, hash_to_file_id, new_thumbs_by_file_id,
                    )
                    tree_materialized = True
                    pack_publisher = getattr(self, "pack_publisher", None)
                    if pack_publisher is not None and folder_thumbs_map:
                        imported_thumbs_map: Dict[int, bytes] = {}
                        for thumbs_dict in folder_thumbs_map.values():
                            for file_id_key, blob in thumbs_dict.items():
                                if blob:
                                    imported_thumbs_map[int(file_id_key)] = bytes(blob)
                        if imported_thumbs_map:
                            await pack_publisher.publish_thumbnails(client, imported_thumbs_map)
                    else:
                        for fid, thumbs_dict in folder_thumbs_map.items():
                            assert self.shared_state.metadata_manager is not None
                            await self.shared_state.metadata_manager.update_folder_thumbnails(
                                client, self.shared_state.group_id, fid, thumbs_dict, self.thumb_manager,
                            )
                finally:
                    self.main_db.sync_manager.set_busy(False)

                if self._refresh_callback:
                    try:
                        self._refresh_callback([-1, shared_root_id, import_folder_id])
                    except Exception as exc:
                        logger.debug(f"Refresh callback error after share import: {exc}")

                self._preview_cache.pop(clean_link, None)
                self._emit_progress(progress_cb, "done", total_unique, total_unique, dedup_count)
                return {
                    "success": True,
                    "shared_root_id": shared_root_id,
                    "import_folder_id": import_folder_id,
                    "import_folder_name": import_folder_name,
                    "sharer_name": sharer_name,
                    "sharer_avatar": sharer_avatar_b64,
                    "folder_count": imported_folders,
                    "file_count": imported_files,
                    "dedup_count": dedup_count,
                }
            except asyncio.CancelledError:
                if not tree_materialized:
                    await self._rollback_failed_import(
                        client, rollback_msgs_by_group, inserted_file_ids, rollback_fwd_keys
                    )
                raise
            except Exception as exc:
                logger.error(f"Share import failed unexpectedly: {exc}", exc_info=True)
                if not tree_materialized:
                    await self._rollback_failed_import(
                        client, rollback_msgs_by_group, inserted_file_ids, rollback_fwd_keys
                    )
                return {"success": False, "error_code": ErrorCode.TASK_FAILED}
            finally:
                if joined_by_us and relay_peer is not None:
                    self._emit_progress(progress_cb, "leaving")
                    await self._leave_relay_safely(client, relay_peer)
                self._active_op_count = max(0, self._active_op_count - 1)

    async def get_shares(self) -> Dict[str, Any]:
        """Return all created shares from the independent share database."""
        try:
            shares = await asyncio.to_thread(self.share_repo.list_shares)
            return {"success": True, "shares": shares}
        except Exception as exc:
            logger.error(f"Failed to list shares: {exc}", exc_info=True)
            return {"success": False, "shares": [], "error_code": ErrorCode.DB_READ_FAILED}

    async def delete_share(self, share_id: int) -> Dict[str, Any]:
        """Delete a share's remote relay messages first, then purge local share_db records."""
        client = await utils.ensure_client_connected(self.shared_state)
        if not client:
            return {"success": False, "error_code": ErrorCode.CONNECTION_FAILED}

        async with self._get_share_op_lock():
            cleanup_plan = await asyncio.to_thread(self.share_repo.plan_share_deletion, int(share_id))
            if not cleanup_plan:
                return {"success": False, "error_code": ErrorCode.SHARE_NOT_FOUND}

            msg_ids = cleanup_plan.get("all_msg_ids_to_delete") or []
            relay_channel_id = cleanup_plan.get("relay_channel_id")
            if msg_ids and relay_channel_id:
                try:
                    await telegram_comms.delete_messages_batched(client, relay_channel_id, msg_ids)
                except Exception as exc:
                    logger.error(f"Failed to delete relay messages for share {share_id}: {exc}", exc_info=True)
                    return {"success": False, "error_code": ErrorCode.TASK_FAILED}

            await asyncio.to_thread(self.share_repo.delete_share_and_collect_orphans, int(share_id))
            self._preview_cache.clear()
            return {"success": True, "deleted_messages": len(msg_ids)}
