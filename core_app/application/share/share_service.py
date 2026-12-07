"""Application service orchestrating TDrive-to-TDrive sharing, deduplication, and import."""

import asyncio
import base64
import io
import logging
import re
import sqlite3
import time
from collections import defaultdict
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple, TYPE_CHECKING

from core_app.application.share.share_packager import (
    build_auto_share_title,
    build_import_folder_name,
    build_structure_preview,
    collect_selection_tree,
    compress_avatar_bytes,
    summarize_package_tree,
)
from core_app.core import share_crypto, utils
from core_app.core.errors import ErrorCode
from core_app.infrastructure.database.main_db.database import DatabaseConnection, FOLDER_TYPE_SHARED_IMPORT
from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository
from core_app.infrastructure.database.main_db.repositories.folder_repository import FolderRepository
from core_app.infrastructure.database.share_db.share_database import ShareDatabaseConnection
from core_app.infrastructure.database.share_db.share_repository import ShareRepository
from core_app.infrastructure.telegram import telegram_comms

if TYPE_CHECKING:
    from core_app.application.file_system.thumbnail.manager import ThumbnailManager
    from core_app.core.shared_state import SharedState
    from core_app.infrastructure.telegram.share_metadata_manager import ShareMetadataManager

logger = logging.getLogger(__name__)


class ShareService:
    """Handles creating encrypted share packages, importing links, and deleting shares."""

    def __init__(
        self,
        shared_state: "SharedState",
        main_db: DatabaseConnection,
        share_db: ShareDatabaseConnection,
        share_metadata_manager: "ShareMetadataManager",
        thumb_manager: "ThumbnailManager",
    ):
        self.shared_state = shared_state
        self.main_db = main_db
        self.share_db = share_db
        self.share_metadata_manager = share_metadata_manager
        self.thumb_manager = thumb_manager
        self.share_repo = ShareRepository(self.share_db)
        self._refresh_callback: Optional[Callable[[List[int]], None]] = None
        # Short-lived cache of decrypted package_dict keyed by canonical share link so preview -> confirm avoids double download
        self._preview_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}
        self._sharer_profile_cache: Optional[Tuple[int, float, Dict[str, Optional[str]]]] = None
        self._active_op_count: int = 0
        self._share_op_lock: asyncio.Lock = asyncio.Lock()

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

    _PREVIEW_CACHE_TTL_SEC = 300.0
    _PREVIEW_CACHE_MAX_ITEMS = 5
    _PROFILE_CACHE_TTL_SEC = 600.0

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

    async def _ensure_relay_ready(self, client) -> Tuple[Optional[int], Optional[str]]:
        """Ensure the sender's private TDrive_Share relay channel and invite hash are ready."""
        relay_id = getattr(self.shared_state, "relay_channel_id", None)
        if not relay_id:
            relay_id = await telegram_comms.get_or_create_relay_channel(self.shared_state)
            if relay_id:
                self.shared_state.relay_channel_id = relay_id
        if not relay_id:
            return None, None

        invite_hash = getattr(self.shared_state, "relay_invite_hash", None)
        if not invite_hash:
            try:
                invite_link, invite_hash = await telegram_comms.get_or_export_channel_invite(client, relay_id)
                self.shared_state.relay_invite_link = invite_link
                self.shared_state.relay_invite_hash = invite_hash
            except Exception as exc:
                logger.error(f"Failed to export relay channel invite: {exc}", exc_info=True)
                return None, None
        return relay_id, invite_hash

    async def _fetch_sharer_profile(self, client) -> Dict[str, Optional[str]]:
        """Retrieve the current Telegram user's display name and compressed 64x64 JPEG avatar."""
        now_mono = time.monotonic()
        cached = self._sharer_profile_cache
        if cached and cached[0] == id(client) and (now_mono - cached[1]) < self._PROFILE_CACHE_TTL_SEC:
            return dict(cached[2])

        name = "TDrive User"
        avatar_b64 = None
        try:
            me = await client.get_me()
            if me:
                full = f"{getattr(me, 'first_name', '') or ''} {getattr(me, 'last_name', '') or ''}".strip()
                name = full or getattr(me, "username", None) or name
        except Exception as exc:
            logger.warning(f"Failed to fetch sharer user info: {exc}")

        try:
            raw_photo = await client.download_profile_photo("me", file=bytes)
            if isinstance(raw_photo, (bytes, bytearray)) and raw_photo:
                avatar_b64 = await asyncio.to_thread(compress_avatar_bytes, bytes(raw_photo))
        except Exception as exc:
            logger.debug(f"Sharer avatar unavailable or skipped: {exc}")

        profile = {"name": name, "avatar_b64": avatar_b64}
        self._sharer_profile_cache = (id(client), time.monotonic(), profile)
        return dict(profile)

    async def _resolve_file_thumbnails(
        self, client, unique_files: Dict[str, Dict[str, Any]]
    ) -> Dict[str, str]:
        """Collect base64 thumbnails for unique files, pulling remote folder thumbs.db if needed."""
        if not self.thumb_manager or not unique_files:
            return {}

        id_to_hash = {info["file_id"]: fhash for fhash, info in unique_files.items() if info.get("has_thumb")}
        if not id_to_hash:
            return {}

        file_ids = list(id_to_hash.keys())
        thumbs = await asyncio.to_thread(self.thumb_manager.get_thumbnails, file_ids)
        missing_ids = set(file_ids) - {int(k) for k in thumbs.keys() if str(k).isdigit()}

        if missing_ids:
            needed_folders = {
                info.get("thumb_src_folder_id") or info.get("folder_id")
                for info in unique_files.values()
                if info["file_id"] in missing_ids and (info.get("thumb_src_folder_id") or info.get("folder_id"))
            }
            if needed_folders:
                def _load_folder_thumbs_info():
                    with self.main_db.locked_connection() as conn:
                        cur = conn.cursor()
                        placeholders = ",".join("?" for _ in needed_folders)
                        cur.execute(
                            f"SELECT id, thumbs_db_msg_id, thumbs_db_hash FROM folders WHERE id IN ({placeholders})",
                            list(needed_folders),
                        )
                        return cur.fetchall()

                pkg_rows = await asyncio.to_thread(_load_folder_thumbs_info)
                sem = asyncio.Semaphore(4)

                async def _pull_pkg(pkg):
                    g_idx, raw_id = utils.decode_global_msg_id(pkg["thumbs_db_msg_id"])
                    target_gid = self.shared_state.get_telegram_group_id(g_idx)
                    async with sem:
                        db_bytes = await telegram_comms.download_data_as_bytes(
                            client, target_gid, [raw_id], pkg["thumbs_db_hash"]
                        )
                    if db_bytes:
                        await asyncio.to_thread(self.thumb_manager.import_package_bytes, db_bytes)

                pull_tasks = [
                    _pull_pkg(pkg)
                    for pkg in pkg_rows
                    if pkg["thumbs_db_msg_id"] and pkg["thumbs_db_msg_id"] != 0
                ]
                if pull_tasks:
                    await asyncio.gather(*pull_tasks, return_exceptions=True)
                    newly_fetched = await asyncio.to_thread(self.thumb_manager.get_thumbnails, list(missing_ids))
                    if newly_fetched:
                        thumbs.update(newly_fetched)

        result: Dict[str, str] = {}
        for fid_str, b64_val in thumbs.items():
            try:
                fid = int(fid_str)
            except (TypeError, ValueError) as exc:
                logger.debug("Skipping non-numeric thumbnail key %r: %s", fid_str, exc)
                continue
            if fid in id_to_hash and b64_val:
                result[id_to_hash[fid]] = b64_val
        return result

    async def _forward_sender_file_to_relay(
        self,
        client,
        relay_channel_id: int,
        file_hash: str,
        file_info: Dict[str, Any],
        chunks: List[List[Any]],
    ) -> Dict[str, Any]:
        """Forward a file's chunks and optional preview from personal storage to relay channel."""
        grouped_indices: Dict[int, List[Tuple[int, int, int, Any]]] = defaultdict(list)
        for pos, chunk in enumerate(chunks):
            part_num = chunk[0]
            global_chunk_id = chunk[1]
            part_hash = chunk[2] if len(chunk) > 2 else ""
            g_idx, raw_id = utils.decode_global_msg_id(global_chunk_id)
            src_gid = self.shared_state.get_telegram_group_id(g_idx)
            grouped_indices[src_gid].append((pos, part_num, raw_id, part_hash))

        relay_chunks: List[Optional[List[Any]]] = [None] * len(chunks)
        for src_gid, entries in grouped_indices.items():
            raw_ids = [e[2] for e in entries]
            forwarded_ids = await telegram_comms.forward_messages_batched(client, src_gid, relay_channel_id, raw_ids)
            for (pos, part_num, _raw_id, part_hash), new_relay_id in zip(entries, forwarded_ids):
                relay_chunks[pos] = [part_num, new_relay_id, part_hash]

        relay_preview_msg_id: Optional[int] = None
        preview_hash = file_info.get("preview_hash")
        if file_info.get("preview_msg_id"):
            p_g_idx, p_raw_id = utils.decode_global_msg_id(file_info["preview_msg_id"])
            p_src_gid = self.shared_state.get_telegram_group_id(p_g_idx)
            fwd_preview = await telegram_comms.forward_messages_batched(client, p_src_gid, relay_channel_id, [p_raw_id])
            relay_preview_msg_id = fwd_preview[0]

        await asyncio.to_thread(
            self.share_repo.upsert_relay_file,
            file_hash,
            file_info["size"],
            relay_chunks,
            relay_preview_msg_id,
            preview_hash,
        )
        return {
            "relay_chunks": relay_chunks,
            "relay_preview_msg_id": relay_preview_msg_id,
            "preview_hash": preview_hash,
        }

    async def _filter_alive_relay_records(
        self, client, relay_channel_id: int, existing_relay: Dict[str, Dict[str, Any]]
    ) -> Dict[str, Dict[str, Any]]:
        """Verify cached relay message IDs still exist in Telegram and purge stale relay_files entries."""
        if not existing_relay:
            return {}
        all_msg_ids: List[int] = []
        for rec in existing_relay.values():
            for chunk in rec.get("relay_chunks") or []:
                if isinstance(chunk, (list, tuple)) and len(chunk) >= 2 and isinstance(chunk[1], int):
                    all_msg_ids.append(chunk[1])
            if rec.get("relay_preview_msg_id"):
                all_msg_ids.append(int(rec["relay_preview_msg_id"]))
        unique_ids = list(dict.fromkeys(mid for mid in all_msg_ids if mid > 0))
        if not unique_ids:
            return dict(existing_relay)

        alive_ids: set[int] = set()
        for idx in range(0, len(unique_ids), 100):
            batch = unique_ids[idx:idx + 100]
            msgs = await telegram_comms._retry_with_backoff(
                lambda b=batch: client.get_messages(relay_channel_id, ids=b)
            )
            if not isinstance(msgs, (list, tuple)):
                msgs = [msgs] if msgs is not None else []
            for msg in msgs:
                if msg is not None and getattr(msg, "id", None) and type(msg).__name__ != "MessageEmpty":
                    alive_ids.add(int(msg.id))

        valid_records: Dict[str, Dict[str, Any]] = {}
        stale_hashes: List[str] = []
        for fhash, rec in existing_relay.items():
            chunk_ids = [
                chunk[1] for chunk in (rec.get("relay_chunks") or [])
                if isinstance(chunk, (list, tuple)) and len(chunk) >= 2 and isinstance(chunk[1], int)
            ]
            preview_id = rec.get("relay_preview_msg_id")
            chunks_alive = bool(chunk_ids) and all(mid in alive_ids for mid in chunk_ids)
            preview_alive = (not preview_id) or (int(preview_id) in alive_ids)
            if chunks_alive and preview_alive:
                valid_records[fhash] = rec
            else:
                logger.warning("Stale relay record detected for %s (deleted from relay); purging.", fhash)
                stale_hashes.append(fhash)

        if stale_hashes:
            def _purge_stale():
                with self.share_db.batch_write():
                    for fhash in stale_hashes:
                        self.share_repo.delete_relay_file(fhash)
            await asyncio.to_thread(_purge_stale)
        return valid_records

    async def _prepare_share_files_for_relay(
        self,
        client,
        relay_channel_id: int,
        unique_files: Dict[str, Dict[str, Any]],
        progress_cb: Optional[Callable[[Dict[str, Any]], None]],
    ) -> Tuple[Dict[str, Dict[str, Any]], int]:
        """Deduplicate against live relay messages, forward missing chunks, and attach thumbnails."""
        all_hashes = list(unique_files.keys())
        raw_existing = await asyncio.to_thread(self.share_repo.get_relay_files_by_hashes, all_hashes)
        existing_relay = await self._filter_alive_relay_records(client, relay_channel_id, raw_existing)

        total_unique = len(all_hashes)
        dedup_count = 0
        package_files: Dict[str, Dict[str, Any]] = {}
        api_id = self.shared_state.api_id

        self._emit_progress(progress_cb, "forwarding", 0, total_unique, 0)
        mm = self.shared_state.metadata_manager
        prefetched_maps: Dict[int, Dict[str, Any]] = {}
        map_msg_ids = [info["map_msg_id"] for info in unique_files.values() if info.get("map_msg_id")]
        if len(map_msg_ids) > 1 and callable(getattr(type(mm), "_fetch_map_files_batch", None)):
            try:
                prefetched_maps = await mm._fetch_map_files_batch(client, api_id, map_msg_ids, evict_cache=False)
            except Exception as exc:
                logger.debug(f"Share map batch prefetch failed, falling back per-file: {exc}")

        for idx, (fhash, finfo) in enumerate(unique_files.items(), start=1):
            mid = finfo["map_msg_id"]
            map_data = prefetched_maps.get(mid)
            if map_data is None:
                map_data = await mm.fetch_map_file(client, api_id, mid)
            file_entry = map_data.get(str(finfo["file_id"])) if isinstance(map_data, dict) else None
            chunks = file_entry.get("c", []) if isinstance(file_entry, dict) else []
            meta = file_entry.get("m", {}) if isinstance(file_entry, dict) else {}
            if not chunks:
                raise ValueError(f"Missing chunk map for shared file hash {fhash}")

            if fhash in existing_relay:
                dedup_count += 1
                relay_record = existing_relay[fhash]
            else:
                relay_record = await self._forward_sender_file_to_relay(
                    client, relay_channel_id, fhash, finfo, chunks
                )

            preview_entry = None
            if relay_record.get("relay_preview_msg_id"):
                preview_entry = {
                    "msg_id": relay_record["relay_preview_msg_id"],
                    "hash": relay_record.get("preview_hash"),
                }
            package_files[fhash] = {
                "size": finfo["size"],
                "chunks": relay_record["relay_chunks"],
                "meta": meta or {},
                "preview": preview_entry,
                "thumb_b64": None,
            }
            self._emit_progress(progress_cb, "forwarding", idx, total_unique, dedup_count)

        self._emit_progress(progress_cb, "packaging", total_unique, total_unique, dedup_count)
        thumbs_by_hash = await self._resolve_file_thumbnails(client, unique_files)
        for fhash, thumb_b64 in thumbs_by_hash.items():
            if fhash in package_files:
                package_files[fhash]["thumb_b64"] = thumb_b64
        return package_files, dedup_count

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
            try:
                total_unique = len(unique_files)
                package_files, dedup_count = await self._prepare_share_files_for_relay(
                    client, relay_channel_id, unique_files, progress_cb
                )
                sharer_profile = await self._fetch_sharer_profile(client)
                package_dict = {
                    "v": 1,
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
                pkg_msg_id = int(pkg_msg.id)
                share_token = share_crypto.encode_share_link(invite_hash, pkg_msg_id, pkg_key_b64)

                share_record = await asyncio.to_thread(
                    self.share_repo.create_share_record,
                    share_token,
                    build_auto_share_title(root_items),
                    pkg_msg_id,
                    relay_channel_id,
                    stats["item_count"],
                    stats["folder_count"],
                    stats["file_count"],
                    stats["total_size"],
                    build_structure_preview(root_items),
                    list(unique_files.keys()),
                )
                self._emit_progress(progress_cb, "done", total_unique, total_unique, dedup_count)
                return {"success": True, "share": share_record, "dedup_count": dedup_count}
            except Exception as exc:
                logger.error(f"Failed to create share: {exc}", exc_info=True)
                return {"success": False, "error_code": ErrorCode.TASK_FAILED}
            finally:
                self.share_db.sync_manager.set_busy(False)
                self._active_op_count = max(0, self._active_op_count - 1)

    async def _forward_relay_file_to_storage(
        self,
        client,
        relay_peer: Any,
        file_hash: str,
        fdata: Dict[str, Any],
        file_repo: FileRepository,
    ) -> Tuple[int, Optional[bytes]]:
        """Forward file chunks & preview from relay channel into receiver's storage group and register file."""
        chunks = fdata.get("chunks") or []
        if not chunks:
            raise ValueError(f"Package entry for {file_hash} contains no chunks.")

        target_g_idx, target_tg_gid = utils.get_upload_target(self.shared_state, self.shared_state.group_id)
        raw_chunk_ids = [int(c[1]) for c in chunks]
        forwarded_chunk_ids = await telegram_comms.forward_messages_batched(
            client, relay_peer, target_tg_gid, raw_chunk_ids
        )
        new_chunks = [
            [c[0], utils.encode_global_msg_id(target_g_idx, new_raw_id), c[2] if len(c) > 2 else ""]
            for c, new_raw_id in zip(chunks, forwarded_chunk_ids)
        ]
        self.shared_state.current_group_msg_count += len(new_chunks)
        await telegram_comms.check_and_rotate_group_if_needed(self.shared_state)

        new_preview_global_id: Optional[int] = None
        preview_hash: Optional[str] = None
        preview_info = fdata.get("preview")
        if isinstance(preview_info, dict) and preview_info.get("msg_id"):
            p_g_idx, p_tg_gid = utils.get_upload_target(self.shared_state, self.shared_state.group_id)
            fwd_preview = await telegram_comms.forward_messages_batched(
                client, relay_peer, p_tg_gid, [int(preview_info["msg_id"])]
            )
            new_preview_global_id = utils.encode_global_msg_id(p_g_idx, fwd_preview[0])
            preview_hash = preview_info.get("hash")
            self.shared_state.current_group_msg_count += 1
            await telegram_comms.check_and_rotate_group_if_needed(self.shared_state)

        thumb_bytes: Optional[bytes] = None
        if fdata.get("thumb_b64"):
            try:
                thumb_bytes = base64.b64decode(fdata["thumb_b64"])
            except Exception as exc:
                logger.warning(f"Failed to decode thumbnail bytes for {file_hash}: {exc}")

        def _insert_or_lookup_content():
            try:
                return file_repo.insert_file_content(
                    file_hash,
                    float(fdata.get("size") or 0),
                    new_preview_global_id,
                    preview_hash,
                    None,
                    bool(thumb_bytes),
                )
            except sqlite3.IntegrityError:
                existing_fid = file_repo.find_file_by_hash(file_hash)
                if existing_fid is None:
                    raise
                return existing_fid

        new_file_id = await asyncio.to_thread(_insert_or_lookup_content)

        await self.shared_state.metadata_manager.process_file_transfer(
            client,
            self.shared_state.api_id,
            0,
            new_file_id,
            new_chunks,
            metadata=fdata.get("meta") or {},
        )
        return new_file_id, thumb_bytes

    def _materialize_imported_tree(
        self,
        root_items: List[Dict[str, Any]],
        sharer_name: str,
        sharer_avatar_b64: Optional[str],
        hash_to_file_id: Dict[str, int],
        new_thumbs_by_file_id: Dict[int, bytes],
    ) -> Tuple[int, int, str, Dict[int, Dict[int, bytes]], int, int]:
        """Persist imported folder & file hierarchy under the special shared_root folder."""
        folder_repo = FolderRepository(self.main_db)
        file_repo = FileRepository(self.main_db)

        shared_root_id = folder_repo.get_shared_root_id()
        desired_root_name = self._sanitize_import_name(build_import_folder_name(sharer_name), fallback="Shared Import")
        folder_thumbs_map: Dict[int, Dict[int, bytes]] = defaultdict(dict)
        counts = {"folders": 0, "files": 0}

        with self.main_db.batch_write():
            unique_root_name = folder_repo.ensure_unique_folder_name(shared_root_id, desired_root_name)
            import_folder_id = folder_repo.add_folder(
                shared_root_id,
                unique_root_name,
                folder_type=FOLDER_TYPE_SHARED_IMPORT,
                icon_data=self._sanitize_avatar_b64(sharer_avatar_b64),
            )

            def _insert_nodes(parent_id: int, nodes: List[Dict[str, Any]]) -> None:
                for node in nodes:
                    ntype = node.get("type")
                    raw_name = self._sanitize_import_name(node.get("name"), fallback="Untitled")
                    if ntype == "folder":
                        unique_name = folder_repo.ensure_unique_folder_name(parent_id, raw_name)
                        sub_id = folder_repo.add_folder(parent_id, unique_name)
                        counts["folders"] += 1
                        _insert_nodes(sub_id, node.get("children") or [])
                    elif ntype == "file":
                        fhash = node.get("hash")
                        if fhash not in hash_to_file_id:
                            continue
                        fid = hash_to_file_id[fhash]
                        unique_file = self._ensure_unique_file_name(parent_id, raw_name)
                        file_repo.add_file(
                            parent_id,
                            unique_file,
                            float(node.get("modif_date") or time.time()),
                            file_id=fid,
                        )
                        counts["files"] += 1
                        if fid in new_thumbs_by_file_id:
                            folder_thumbs_map[parent_id][fid] = new_thumbs_by_file_id[fid]

            _insert_nodes(import_folder_id, root_items)

        return (
            shared_root_id,
            import_folder_id,
            unique_root_name,
            dict(folder_thumbs_map),
            counts["folders"],
            counts["files"],
        )

    def _ensure_unique_file_name(self, folder_id: int, desired_name: str) -> str:
        """Return a collision-free file name inside folder_id."""
        with self.main_db.locked_connection() as conn:
            cursor = conn.cursor()
            candidate = desired_name
            counter = 1
            while True:
                cursor.execute(
                    "SELECT 1 FROM file_folder_map WHERE folder_id = ? AND name = ? LIMIT 1",
                    (folder_id, candidate),
                )
                if cursor.fetchone() is None:
                    return candidate
                if "." in desired_name and not desired_name.startswith("."):
                    base, ext = desired_name.rsplit(".", 1)
                    candidate = f"{base} ({counter}).{ext}"
                else:
                    candidate = f"{desired_name} ({counter})"
                counter += 1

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
        return package_dict, None

    def _compute_existing_file_map(self, files_map: Dict[str, Any]) -> Tuple[Dict[str, int], int]:
        """Return (hash -> existing file_id mapping, dedup_count) against receiver's main_db."""
        file_repo = FileRepository(self.main_db)
        hash_to_file_id: Dict[str, int] = {}
        dedup_count = 0
        for fhash in files_map.keys():
            existing_id = file_repo.find_file_by_hash(fhash)
            if existing_id is not None:
                hash_to_file_id[fhash] = existing_id
                dedup_count += 1
        return hash_to_file_id, dedup_count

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
                await telegram_comms.leave_relay_channel(client, relay_peer)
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
        except Exception:
            if joined_by_us and relay_peer is not None:
                await telegram_comms.leave_relay_channel(client, relay_peer)
            raise
        if pkg_err or package_dict is None:
            return None, relay_peer, joined_by_us, pkg_err or ErrorCode.SHARE_PACKAGE_NOT_FOUND
        return package_dict, relay_peer, joined_by_us, None

    async def _forward_import_files(
        self, client, relay_peer: Any, files_map: Dict[str, Any], file_repo: FileRepository, progress_cb
    ) -> Tuple[Dict[str, int], Dict[int, bytes], int]:
        """Deduplicate and forward missing unique files from relay_peer to receiver's storage."""
        hash_to_file_id: Dict[str, int] = {}
        new_thumbs_by_file_id: Dict[int, bytes] = {}
        dedup_count = 0
        total_unique = len(files_map)

        self._emit_progress(progress_cb, "forwarding", 0, total_unique, 0)
        for idx, (fhash, fdata) in enumerate(files_map.items(), start=1):
            existing_id = await asyncio.to_thread(file_repo.find_file_by_hash, fhash)
            if existing_id is not None:
                hash_to_file_id[fhash] = existing_id
                dedup_count += 1
            else:
                new_fid, thumb_bytes = await self._forward_relay_file_to_storage(
                    client, relay_peer, fhash, fdata, file_repo
                )
                hash_to_file_id[fhash] = new_fid
                if thumb_bytes:
                    new_thumbs_by_file_id[new_fid] = thumb_bytes
            self._emit_progress(progress_cb, "forwarding", idx, total_unique, dedup_count)
        return hash_to_file_id, new_thumbs_by_file_id, dedup_count

    async def import_share(
        self,
        share_link: str,
        progress_cb: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> Dict[str, Any]:
        """Join sender relay channel, decrypt package, deduplicate & forward chunks, then leave."""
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

        self._active_op_count += 1
        relay_peer = None
        joined_by_us = False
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
                hash_to_file_id, new_thumbs_by_file_id, dedup_count = await self._forward_import_files(
                    client, relay_peer, files_map, FileRepository(self.main_db), progress_cb
                )
                self._emit_progress(progress_cb, "creating_structure", total_unique, total_unique, dedup_count)
                (
                    shared_root_id, import_folder_id, import_folder_name,
                    folder_thumbs_map, imported_folders, imported_files,
                ) = await asyncio.to_thread(
                    self._materialize_imported_tree,
                    root_items, sharer_name, sharer_avatar_b64, hash_to_file_id, new_thumbs_by_file_id,
                )
                for fid, thumbs_dict in folder_thumbs_map.items():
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
        except Exception as exc:
            logger.error(f"Share import failed unexpectedly: {exc}", exc_info=True)
            return {"success": False, "error_code": ErrorCode.TASK_FAILED}
        finally:
            if joined_by_us and relay_peer is not None:
                self._emit_progress(progress_cb, "leaving")
                await telegram_comms.leave_relay_channel(client, relay_peer)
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
        """Delete a share record and purge its package plus unreferenced orphan relay messages."""
        client = await utils.ensure_client_connected(self.shared_state)
        if not client:
            return {"success": False, "error_code": ErrorCode.CONNECTION_FAILED}

        async with self._get_share_op_lock():
            cleanup_info = await asyncio.to_thread(self.share_repo.delete_share_and_collect_orphans, int(share_id))
            if not cleanup_info:
                return {"success": False, "error_code": ErrorCode.SHARE_NOT_FOUND}

            self._preview_cache.clear()
            msg_ids = cleanup_info.get("all_msg_ids_to_delete") or []
            relay_channel_id = cleanup_info.get("relay_channel_id")
            if msg_ids and relay_channel_id:
                try:
                    await telegram_comms.delete_messages_batched(client, relay_channel_id, msg_ids)
                except Exception as exc:
                    logger.error(f"Failed to delete relay messages for share {share_id}: {exc}", exc_info=True)
                    return {"success": False, "error_code": ErrorCode.TASK_FAILED}

            return {"success": True, "deleted_messages": len(msg_ids)}
