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

SUPPORTED_SHARE_PACKAGE_VERSION = 2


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

    @staticmethod
    async def _leave_relay_safely(client, relay_peer: Any) -> None:
        """Leave a temporary relay channel even if the enclosing preview/import task was cancelled."""
        if not client or relay_peer is None:
            return
        task = asyncio.create_task(telegram_comms.leave_relay_channel(client, relay_peer))
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=5.0)
        except BaseException as exc:
            logger.debug("Shielded relay leave finished with %s", type(exc).__name__)

    @staticmethod
    def _validate_package_chunks(file_hash: str, chunks: Any) -> List[List[Any]]:
        """Validate chunk descriptors in a share package or sender map entry."""
        if not isinstance(chunks, (list, tuple)) or not chunks:
            raise ValueError(f"Package entry for {file_hash} contains no chunks.")
        validated: List[List[Any]] = []
        for entry in chunks:
            if not isinstance(entry, (list, tuple)) or len(entry) < 2:
                raise ValueError(f"Malformed chunk descriptor for {file_hash}.")
            msg_id = entry[1]
            if not isinstance(msg_id, int) or isinstance(msg_id, bool) or msg_id <= 0:
                raise ValueError(f"Invalid chunk message ID {msg_id!r} for {file_hash}.")
            validated.append(list(entry))
        return validated

    async def _rollback_failed_create(
        self, client, relay_channel_id: int, sent_pkg_msg_id: Optional[int] = None
    ) -> None:
        """Best-effort shielded cleanup of newly forwarded relay messages and unreferenced relay_files rows."""
        rollback = self._pending_create_rollback or {}
        self._pending_create_rollback = None
        msg_ids = list(rollback.get("msg_ids") or [])
        if sent_pkg_msg_id:
            msg_ids.append(sent_pkg_msg_id)
        unique_msgs = list(dict.fromkeys(mid for mid in msg_ids if isinstance(mid, int) and mid > 0))
        if client and relay_channel_id and unique_msgs:
            del_task = asyncio.create_task(
                telegram_comms.delete_messages_batched(client, relay_channel_id, unique_msgs)
            )
            try:
                await asyncio.wait_for(asyncio.shield(del_task), timeout=8.0)
            except BaseException as exc:
                logger.warning("Failed to roll back relay messages during create_share cleanup: %s", exc)
        file_hashes = list(rollback.get("file_hashes") or [])
        if file_hashes:
            try:
                await asyncio.to_thread(self.share_repo.purge_unreferenced_relay_files, file_hashes)
            except Exception as exc:
                logger.warning("Failed to purge unreferenced relay_files rows during rollback: %s", exc)

    async def _forward_sender_batch_to_relay(
        self,
        client,
        relay_channel_id: int,
        to_forward: List[Dict[str, Any]],
        total_unique: int,
        initial_done: int,
        dedup_count: int,
        progress_cb: Optional[Callable[[Dict[str, Any]], None]],
    ) -> List[Dict[str, Any]]:
        """Forward all missing files' chunks and previews across files using 100-message super-batches."""
        if not to_forward:
            return []

        # Group every chunk & preview forward operation across all missing files by source storage group.
        grouped_ops: Dict[int, List[Tuple[str, str, int, int, Any]]] = defaultdict(list)
        relay_chunks_by_hash: Dict[str, List[Optional[List[Any]]]] = {}
        relay_preview_by_hash: Dict[str, Optional[int]] = {}
        remaining_ops: Dict[str, int] = {}

        for item in to_forward:
            fhash = item["file_hash"]
            chunks = item["chunks"]
            finfo = item["file_info"]
            relay_chunks_by_hash[fhash] = [None] * len(chunks)
            relay_preview_by_hash[fhash] = None
            op_count = len(chunks)

            for pos, chunk in enumerate(chunks):
                g_idx, raw_id = utils.decode_global_msg_id(chunk[1])
                src_gid = self.shared_state.get_telegram_group_id(g_idx)
                part_hash = chunk[2] if len(chunk) > 2 else ""
                grouped_ops[src_gid].append((fhash, "chunk", pos, raw_id, (chunk[0], part_hash)))

            if finfo.get("preview_msg_id"):
                p_g_idx, p_raw_id = utils.decode_global_msg_id(finfo["preview_msg_id"])
                p_src_gid = self.shared_state.get_telegram_group_id(p_g_idx)
                grouped_ops[p_src_gid].append((fhash, "preview", 0, p_raw_id, None))
                op_count += 1

            remaining_ops[fhash] = op_count

        completed_files = initial_done
        for src_gid, ops in grouped_ops.items():
            for i in range(0, len(ops), 100):
                batch_ops = ops[i:i + 100]
                raw_ids = [op[3] for op in batch_ops]
                forwarded_ids = await telegram_comms.forward_messages_batched(
                    client, src_gid, relay_channel_id, raw_ids, batch_size=len(raw_ids)
                )
                if self._pending_create_rollback is not None:
                    self._pending_create_rollback["msg_ids"].extend(forwarded_ids)
                for (fhash, kind, pos, _raw_id, extra), new_relay_id in zip(batch_ops, forwarded_ids):
                    if kind == "chunk":
                        part_num, part_hash = extra
                        relay_chunks_by_hash[fhash][pos] = [part_num, new_relay_id, part_hash]
                    else:
                        relay_preview_by_hash[fhash] = new_relay_id
                    remaining_ops[fhash] -= 1
                    if remaining_ops[fhash] == 0:
                        completed_files += 1
                self._emit_progress(progress_cb, "forwarding", completed_files, total_unique, dedup_count)

        new_records: List[Dict[str, Any]] = []
        for item in to_forward:
            fhash = item["file_hash"]
            finfo = item["file_info"]
            new_records.append({
                "file_hash": fhash,
                "size": finfo["size"],
                "relay_chunks": relay_chunks_by_hash[fhash],
                "relay_preview_msg_id": relay_preview_by_hash[fhash],
                "preview_hash": finfo.get("preview_hash"),
            })

        await asyncio.to_thread(self.share_repo.upsert_relay_files_batch, new_records)
        if self._pending_create_rollback is not None:
            self._pending_create_rollback["file_hashes"].extend(rec["file_hash"] for rec in new_records)
        return new_records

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
        """Deduplicate against live relay messages, super-batch forward missing files, and attach thumbnails."""
        self._pending_create_rollback = {
            "relay_channel_id": relay_channel_id,
            "msg_ids": [],
            "file_hashes": [],
        }
        all_hashes = list(unique_files.keys())
        chunked_files = {
            fhash: finfo for fhash, finfo in unique_files.items() if not finfo.get("is_forwarded_native")
        }
        native_files = {
            fhash: finfo for fhash, finfo in unique_files.items() if finfo.get("is_forwarded_native")
        }

        raw_existing = (
            await asyncio.to_thread(self.share_repo.get_relay_files_by_hashes, list(chunked_files.keys()))
            if chunked_files
            else {}
        )
        existing_relay = await self._filter_alive_relay_records(client, relay_channel_id, raw_existing)

        total_unique = len(all_hashes)
        dedup_count = 0
        package_files: Dict[str, Dict[str, Any]] = {}
        api_id = self.shared_state.api_id

        self._emit_progress(progress_cb, "forwarding", 0, total_unique, 0)
        mm = self.shared_state.metadata_manager
        prefetched_maps: Dict[int, Dict[str, Any]] = {}
        map_msg_ids = [info["map_msg_id"] for info in chunked_files.values() if info.get("map_msg_id")]
        if len(map_msg_ids) > 1 and callable(getattr(type(mm), "_fetch_map_files_batch", None)):
            try:
                prefetched_maps = await mm._fetch_map_files_batch(client, api_id, map_msg_ids, evict_cache=False)
            except Exception as exc:
                logger.debug(f"Share map batch prefetch failed, falling back per-file: {exc}")

        to_forward: List[Dict[str, Any]] = []
        meta_by_hash: Dict[str, Dict[str, Any]] = {}
        for fhash, finfo in chunked_files.items():
            mid = finfo["map_msg_id"]
            map_data = prefetched_maps.get(mid)
            if map_data is None:
                map_data = await mm.fetch_map_file(client, api_id, mid)
            file_entry = map_data.get(str(finfo["file_id"])) if isinstance(map_data, dict) else None
            raw_chunks = file_entry.get("c", []) if isinstance(file_entry, dict) else []
            meta = file_entry.get("m", {}) if isinstance(file_entry, dict) else {}
            if not raw_chunks:
                raise ValueError(f"Missing chunk map for shared file hash {fhash}")
            chunks = self._validate_package_chunks(fhash, raw_chunks)
            meta_by_hash[fhash] = meta or {}

            if fhash in existing_relay:
                dedup_count += 1
                relay_record = existing_relay[fhash]
                preview_id = relay_record.get("relay_preview_msg_id")
                package_files[fhash] = {
                    "size": finfo["size"],
                    "chunks": relay_record["relay_chunks"],
                    "meta": meta_by_hash[fhash],
                    "preview": (
                        {"msg_id": preview_id, "hash": relay_record.get("preview_hash")}
                        if preview_id
                        else None
                    ),
                    "thumb_b64": None,
                }
            else:
                to_forward.append({"file_hash": fhash, "file_info": finfo, "chunks": chunks})

        if dedup_count > 0:
            self._emit_progress(progress_cb, "forwarding", dedup_count, total_unique, dedup_count)

        if to_forward:
            forwarded_records = await self._forward_sender_batch_to_relay(
                client, relay_channel_id, to_forward, total_unique, dedup_count, dedup_count, progress_cb
            )
            for rec in forwarded_records:
                fhash = rec["file_hash"]
                preview_id = rec.get("relay_preview_msg_id")
                package_files[fhash] = {
                    "size": rec["size"],
                    "chunks": rec["relay_chunks"],
                    "meta": meta_by_hash[fhash],
                    "preview": (
                        {"msg_id": preview_id, "hash": rec.get("preview_hash")}
                        if preview_id
                        else None
                    ),
                    "thumb_b64": None,
                }

        if native_files:
            from core_app.infrastructure.database.forward_db import ForwardRepository

            fwd_repo = ForwardRepository()
            raw_native_existing = await asyncio.to_thread(
                self.share_repo.get_relay_files_by_hashes, list(native_files.keys())
            )
            existing_native_relay = await self._filter_alive_relay_records(
                client, relay_channel_id, raw_native_existing
            )
            new_native_relay_records: List[Dict[str, Any]] = []
            native_done = dedup_count + len(to_forward)
            for fhash, finfo in native_files.items():
                media_rec = await asyncio.to_thread(fwd_repo.get_media_by_key, str(finfo["forward_key"]))
                if not media_rec:
                    raise ValueError(f"Missing forward_db record for forwarded file hash {fhash}")

                if fhash in existing_native_relay:
                    dedup_count += 1
                    relay_rec = existing_native_relay[fhash]
                    relayed_msg_id = int(relay_rec["relay_chunks"][0][1])
                else:
                    relayed_ids = await telegram_comms.forward_messages_batched(
                        client,
                        int(media_rec["telegram_channel_id"]),
                        relay_channel_id,
                        [int(media_rec["forward_msg_id"])],
                        batch_size=1,
                    )
                    relayed_msg_id = int(relayed_ids[0])
                    if self._pending_create_rollback is not None:
                        self._pending_create_rollback["msg_ids"].append(relayed_msg_id)
                        self._pending_create_rollback["file_hashes"].append(fhash)
                    new_native_relay_records.append({
                        "file_hash": fhash,
                        "size": finfo["size"],
                        "relay_chunks": [[1, relayed_msg_id, "native"]],
                        "relay_preview_msg_id": None,
                        "preview_hash": None,
                    })

                package_files[fhash] = {
                    "size": finfo["size"],
                    "is_forwarded_native": True,
                    "relay_msg_id": relayed_msg_id,
                    "media_meta": {
                        "tg_file_unique_id": media_rec.get("tg_file_unique_id"),
                        "media_type": media_rec.get("media_type") or "document",
                        "mime_type": media_rec.get("mime_type"),
                        "duration_sec": media_rec.get("duration_sec") or 0.0,
                        "width": media_rec.get("width") or 0,
                        "height": media_rec.get("height") or 0,
                        "src_chat_id": media_rec.get("src_chat_id") or 0,
                        "src_msg_id": media_rec.get("src_msg_id") or 0,
                    },
                    "chunks": [],
                    "meta": {},
                    "preview": None,
                    "thumb_b64": None,
                }
                native_done += 1
                self._emit_progress(progress_cb, "forwarding", native_done, total_unique, dedup_count)

            if new_native_relay_records:
                await asyncio.to_thread(self.share_repo.upsert_relay_files_batch, new_native_relay_records)

        self._emit_progress(progress_cb, "packaging", total_unique, total_unique, dedup_count)
        thumbs_by_hash = await self._resolve_file_thumbnails(client, chunked_files)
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
        try:
            pkg_version = int(package_dict.get("v", 1))
        except (TypeError, ValueError):
            return None, ErrorCode.SHARE_UNSUPPORTED_VERSION
        if pkg_version > SUPPORTED_SHARE_PACKAGE_VERSION or pkg_version < 1:
            logger.warning("Unsupported share package version v=%s (max supported=%s).", pkg_version, SUPPORTED_SHARE_PACKAGE_VERSION)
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

    async def _rollback_failed_import(
        self,
        client,
        rollback_msgs_by_group: Dict[int, List[int]],
        inserted_file_ids: List[int],
        rollback_fwd_keys: Optional[List[str]] = None,
    ) -> None:
        """Best-effort rollback of unreferenced imported file rows, forward_db records, and forwarded/map Telegram messages."""
        if inserted_file_ids:
            def _purge_files():
                unique_fids = list(dict.fromkeys(inserted_file_ids))
                file_repo = FileRepository(self.main_db)
                with self.main_db.batch_write():
                    conn = self.main_db._get_conn()
                    cursor = conn.cursor()
                    for i in range(0, len(unique_fids), 900):
                        batch = unique_fids[i:i + 900]
                        ph = ",".join("?" for _ in batch)
                        file_repo._execute_write(
                            cursor,
                            f"DELETE FROM files WHERE id IN ({ph}) "
                            f"AND NOT EXISTS (SELECT 1 FROM file_folder_map m WHERE m.file_id = files.id)",
                            tuple(batch),
                            score=1,
                        )
            try:
                await asyncio.to_thread(_purge_files)
            except Exception as exc:
                logger.warning("Failed to roll back orphan imported file rows: %s", exc)

        if rollback_fwd_keys:
            def _purge_forward_rows():
                from core_app.infrastructure.database.forward_db import ForwardDatabaseConnection, ForwardRepository

                file_repo = FileRepository(self.main_db)
                # Snapshot unreferenced keys before entering fwd_db.batch_write() to avoid cross-DB lock nesting.
                orphan_keys = [
                    fwd_key
                    for fwd_key in dict.fromkeys(str(k) for k in rollback_fwd_keys if k)
                    if file_repo.count_files_by_forward_key(fwd_key) == 0
                ]
                if not orphan_keys:
                    return
                fwd_db = ForwardDatabaseConnection()
                fwd_repo = ForwardRepository(fwd_db)
                with fwd_db.batch_write():
                    for fwd_key in orphan_keys:
                        fwd_repo.delete_media_by_key(fwd_key)
            try:
                await asyncio.to_thread(_purge_forward_rows)
            except Exception as exc:
                logger.warning("Failed to roll back forward_db records: %s", exc)

        if client and rollback_msgs_by_group:
            for tg_gid, mids in rollback_msgs_by_group.items():
                unique_mids = list(dict.fromkeys(m for m in mids if isinstance(m, int) and m > 0))
                if not tg_gid or not unique_mids:
                    continue
                del_task = asyncio.create_task(
                    telegram_comms.delete_messages_batched(client, tg_gid, unique_mids)
                )
                try:
                    await asyncio.wait_for(asyncio.shield(del_task), timeout=8.0)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("Failed to delete rolled-back import messages in %s: %s", tg_gid, exc)

    async def _forward_import_files(
        self,
        client,
        relay_peer: Any,
        files_map: Dict[str, Any],
        file_repo: FileRepository,
        progress_cb,
        invite_hash: Optional[str] = None,
        joined_by_us: bool = False,
        rollback_msgs_by_group: Optional[Dict[int, List[int]]] = None,
        inserted_file_ids: Optional[List[int]] = None,
        rollback_fwd_keys: Optional[List[str]] = None,
    ) -> Tuple[Dict[str, int], Dict[int, bytes], int, Any, bool]:
        """Deduplicate, super-batch forward missing files, and concurrently upload map files."""
        total_unique = len(files_map)
        self._emit_progress(progress_cb, "forwarding", 0, total_unique, 0)
        if not files_map:
            return {}, {}, 0, relay_peer, joined_by_us

        existing_map = await asyncio.to_thread(file_repo.find_files_by_hashes, list(files_map.keys()))
        hash_to_file_id: Dict[str, int] = dict(existing_map)
        dedup_count = len(existing_map)
        new_thumbs_by_file_id: Dict[int, bytes] = {}
        missing_hashes = [fhash for fhash in files_map.keys() if fhash not in existing_map]

        if dedup_count > 0:
            self._emit_progress(progress_cb, "forwarding", dedup_count, total_unique, dedup_count)

        if not missing_hashes:
            return hash_to_file_id, new_thumbs_by_file_id, dedup_count, relay_peer, joined_by_us

        # Lazy join if preview cache originally saw all files present locally, then a file was deleted before import.
        if relay_peer is None:
            if not invite_hash:
                raise ValueError("Relay peer unavailable for missing shared files.")
            self._emit_progress(progress_cb, "joining")
            relay_peer, joined_by_us = await self._resolve_relay_peer(client, invite_hash)

        flat_ops: List[Tuple[str, str, int, int, Any]] = []
        new_chunks_by_hash: Dict[str, List[Optional[List[Any]]]] = {}
        new_preview_by_hash: Dict[str, Optional[int]] = {}
        remaining_ops: Dict[str, int] = {}

        chunked_missing_hashes = [h for h in missing_hashes if not files_map[h].get("is_forwarded_native")]
        native_missing_hashes = [h for h in missing_hashes if files_map[h].get("is_forwarded_native")]

        for fhash in chunked_missing_hashes:
            fdata = files_map[fhash]
            validated_chunks = self._validate_package_chunks(fhash, fdata.get("chunks"))
            new_chunks_by_hash[fhash] = [None] * len(validated_chunks)
            new_preview_by_hash[fhash] = None
            op_count = len(validated_chunks)

            for pos, chunk in enumerate(validated_chunks):
                part_hash = chunk[2] if len(chunk) > 2 else ""
                flat_ops.append((fhash, "chunk", pos, int(chunk[1]), (chunk[0], part_hash)))

            preview_info = fdata.get("preview")
            if isinstance(preview_info, dict) and preview_info.get("msg_id"):
                flat_ops.append((fhash, "preview", 0, int(preview_info["msg_id"]), None))
                op_count += 1
            remaining_ops[fhash] = op_count

        completed_files = dedup_count
        cursor_idx = 0
        while cursor_idx < len(flat_ops):
            max_msgs = int(getattr(self.shared_state, "max_group_messages", 995000) or 995000)
            cur_msgs = int(getattr(self.shared_state, "current_group_msg_count", 0) or 0)
            capacity = max(1, max_msgs - cur_msgs)
            step = min(100, capacity)
            batch_ops = flat_ops[cursor_idx:cursor_idx + step]
            cursor_idx += len(batch_ops)

            target_g_idx, target_tg_gid = utils.get_upload_target(self.shared_state, self.shared_state.group_id)
            raw_ids = [op[3] for op in batch_ops]
            forwarded_ids = await telegram_comms.forward_messages_batched(
                client, relay_peer, target_tg_gid, raw_ids, batch_size=len(raw_ids)
            )
            if rollback_msgs_by_group is not None and target_tg_gid:
                rollback_msgs_by_group[target_tg_gid].extend(forwarded_ids)

            for (fhash, kind, pos, _raw_id, extra), new_raw_id in zip(batch_ops, forwarded_ids):
                encoded_gid = utils.encode_global_msg_id(target_g_idx, new_raw_id)
                if kind == "chunk":
                    part_num, part_hash = extra
                    new_chunks_by_hash[fhash][pos] = [part_num, encoded_gid, part_hash]
                else:
                    new_preview_by_hash[fhash] = encoded_gid
                remaining_ops[fhash] -= 1
                if remaining_ops[fhash] == 0:
                    completed_files += 1

            self.shared_state.current_group_msg_count += len(forwarded_ids)
            await telegram_comms.check_and_rotate_group_if_needed(self.shared_state)
            self._emit_progress(progress_cb, "forwarding", completed_files, total_unique, dedup_count)

        # Decode thumbnails & batch-insert new chunked files rows using per-row SAVEPOINTs.
        decoded_thumbs: Dict[str, Optional[bytes]] = {}
        for fhash in chunked_missing_hashes:
            fdata = files_map[fhash]
            if fdata.get("thumb_b64"):
                try:
                    decoded_thumbs[fhash] = base64.b64decode(fdata["thumb_b64"])
                except Exception as exc:
                    logger.warning(f"Failed to decode thumbnail bytes for {fhash}: {exc}")

        def _insert_missing_chunked_files() -> Tuple[List[Tuple[str, int]], Dict[str, int]]:
            newly_created: List[Tuple[str, int]] = []
            resolved_existing: Dict[str, int] = {}
            if not chunked_missing_hashes:
                return newly_created, resolved_existing
            with self.main_db.batch_write():
                conn = file_repo._get_conn()
                cursor = conn.cursor()
                for fhash in chunked_missing_hashes:
                    fdata = files_map[fhash]
                    preview_info = fdata.get("preview")
                    p_hash = preview_info.get("hash") if isinstance(preview_info, dict) else None
                    has_thumb = bool(decoded_thumbs.get(fhash))
                    cursor.execute("SAVEPOINT sp_import_file")
                    try:
                        file_repo._execute_write(
                            cursor,
                            "INSERT INTO files (hash, size, preview_msg_id, preview_hash, map_msg_id, has_thumb) VALUES (?, ?, ?, ?, ?, ?)",
                            (
                                fhash,
                                float(fdata.get("size") or 0),
                                new_preview_by_hash[fhash],
                                p_hash,
                                None,
                                1 if has_thumb else 0,
                            ),
                            score=1,
                        )
                        new_fid = cursor.lastrowid
                        cursor.execute("RELEASE SAVEPOINT sp_import_file")
                        newly_created.append((fhash, new_fid))
                    except sqlite3.IntegrityError:
                        cursor.execute("ROLLBACK TO SAVEPOINT sp_import_file")
                        cursor.execute("RELEASE SAVEPOINT sp_import_file")
                        existing_fid = file_repo.find_file_by_hash(fhash)
                        if existing_fid is None:
                            raise
                        resolved_existing[fhash] = existing_fid
            return newly_created, resolved_existing

        newly_created_files, concurrent_existing = await asyncio.to_thread(_insert_missing_chunked_files)
        for fhash, existing_fid in concurrent_existing.items():
            hash_to_file_id[fhash] = existing_fid
            dedup_count += 1
        for fhash, new_fid in newly_created_files:
            hash_to_file_id[fhash] = new_fid
            if inserted_file_ids is not None:
                inserted_file_ids.append(new_fid)
            if decoded_thumbs.get(fhash):
                new_thumbs_by_file_id[new_fid] = decoded_thumbs[fhash]

        # Upload independent map files concurrently (capped to 4 workers) and batch-update map_msg_id.
        if newly_created_files:
            mm = self.shared_state.metadata_manager
            api_id = self.shared_state.api_id
            sem = asyncio.Semaphore(4)
            target_lock = asyncio.Lock()
            map_updates: List[Tuple[int, int]] = []

            async def _upload_one_map(fhash: str, fid: int) -> None:
                map_data = {str(fid): {"c": new_chunks_by_hash[fhash], "m": files_map[fhash].get("meta") or {}}}
                async with sem:
                    async with target_lock:
                        await telegram_comms.check_and_rotate_group_if_needed(self.shared_state)
                        _, map_tg_gid = utils.get_upload_target(self.shared_state, self.shared_state.group_id)
                        self.shared_state.current_group_msg_count += 1
                    map_global_id = await mm.save_map_file(client, map_tg_gid, api_id, map_data)
                    if rollback_msgs_by_group is not None and map_tg_gid:
                        try:
                            _, raw_mid = utils.decode_global_msg_id(map_global_id)
                            rollback_msgs_by_group[map_tg_gid].append(raw_mid)
                        except (TypeError, ValueError):
                            pass
                    map_updates.append((fid, map_global_id))

            async with asyncio.TaskGroup() as tg:
                for fhash, fid in newly_created_files:
                    tg.create_task(_upload_one_map(fhash, fid))
            await asyncio.to_thread(file_repo.update_file_map_msg_ids_batch, map_updates)

        # Share Package v2: zero-traffic forward native items into recipient's private forward vault.
        if native_missing_hashes:
            from core_app.application.ingest.forward_ingest_service import ForwardIngestService
            from core_app.infrastructure.database.forward_db import ForwardRepository

            fwd_ingest = ForwardIngestService(self.shared_state, self.main_db)
            fwd_repo = ForwardRepository()

            for fhash in native_missing_hashes:
                fdata = files_map[fhash]
                relay_msg_id = int(fdata["relay_msg_id"])
                mmeta = fdata.get("media_meta") or {}
                tg_uid = mmeta.get("tg_file_unique_id")

                existing_fwd = await asyncio.to_thread(fwd_repo.find_by_unique_id, tg_uid) if tg_uid else None
                if existing_fwd is not None:
                    fwd_key = str(existing_fwd["forward_key"])
                else:
                    active_chan = await fwd_ingest.ensure_active_forward_channel(client)
                    target_fwd_tg_id = int(active_chan["telegram_channel_id"])
                    fwd_ids = await telegram_comms.forward_messages_batched(
                        client, relay_peer, target_fwd_tg_id, [relay_msg_id], batch_size=1
                    )
                    if rollback_msgs_by_group is not None:
                        rollback_msgs_by_group[target_fwd_tg_id].extend(fwd_ids)
                    fwd_key = await asyncio.to_thread(
                        fwd_repo.add_forwarded_media,
                        int(active_chan["channel_index"]),
                        int(fwd_ids[0]),
                        int(mmeta.get("src_chat_id") or 0),
                        int(mmeta.get("src_msg_id") or 0),
                        str(mmeta.get("media_type") or "document"),
                        int(fdata.get("size") or 0),
                        tg_file_unique_id=tg_uid,
                        mime_type=mmeta.get("mime_type"),
                        duration_sec=float(mmeta.get("duration_sec") or 0.0),
                        width=int(mmeta.get("width") or 0),
                        height=int(mmeta.get("height") or 0),
                    )
                    if rollback_fwd_keys is not None:
                        rollback_fwd_keys.append(fwd_key)

                def _insert_native_file(fh: str = fhash, fk: str = fwd_key, fsz: float = float(fdata.get("size") or 0)) -> int:
                    with self.main_db.batch_write():
                        conn = file_repo._get_conn()
                        cursor = conn.cursor()
                        cursor.execute("SAVEPOINT sp_import_native")
                        try:
                            file_repo._execute_write(
                                cursor,
                                "INSERT INTO files (hash, size, preview_msg_id, preview_hash, map_msg_id, has_thumb, forward_key) "
                                "VALUES (?, ?, NULL, NULL, NULL, 0, ?)",
                                (fh, fsz, fk),
                                score=1,
                            )
                            new_fid = int(cursor.lastrowid)
                            cursor.execute("RELEASE SAVEPOINT sp_import_native")
                            return new_fid
                        except sqlite3.IntegrityError:
                            cursor.execute("ROLLBACK TO SAVEPOINT sp_import_native")
                            cursor.execute("RELEASE SAVEPOINT sp_import_native")
                            existing_fid = file_repo.find_file_by_hash(fh)
                            if existing_fid is None:
                                raise
                            return int(existing_fid)

                fid = await asyncio.to_thread(_insert_native_file)
                hash_to_file_id[fhash] = fid
                if inserted_file_ids is not None:
                    inserted_file_ids.append(fid)
                completed_files += 1
                self._emit_progress(progress_cb, "forwarding", completed_files, total_unique, dedup_count)

        return hash_to_file_id, new_thumbs_by_file_id, dedup_count, relay_peer, joined_by_us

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
