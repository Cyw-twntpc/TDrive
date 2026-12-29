"""Relay forwarding, sender preparation, and thumbnail helpers for ShareService."""

import asyncio
import logging
import time
from collections import defaultdict
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Tuple

from core_app.application.share.share_packager import compress_avatar_bytes

logger = logging.getLogger(__name__)


def _facade():
    from core_app.application.share import share_service

    return share_service


class ShareRelayMixin:
    """Mixin managing relay channel setup, live verification, and sender-side forwarding."""

    if TYPE_CHECKING:
        shared_state: Any
        thumb_manager: Any
        main_db: Any
        share_db: Any
        share_repo: Any
        _sharer_profile_cache: Any
        _PROFILE_CACHE_TTL_SEC: float
        _pending_create_rollback: Optional[Dict[str, Any]]
        def _emit_progress(self, *args: Any, **kwargs: Any) -> None: ...

    async def _ensure_relay_ready(self, client) -> Tuple[Optional[int], Optional[str]]:
        """Ensure the sender's private TDrive_Share relay channel and invite hash are ready."""
        mod = _facade()
        relay_id = getattr(self.shared_state, "relay_channel_id", None)
        if not relay_id:
            relay_id = await mod.telegram_comms.get_or_create_relay_channel(self.shared_state)
            if relay_id:
                self.shared_state.relay_channel_id = relay_id
        if not relay_id:
            return None, None

        invite_hash = getattr(self.shared_state, "relay_invite_hash", None)
        if not invite_hash:
            try:
                invite_link, invite_hash = await mod.telegram_comms.get_or_export_channel_invite(client, relay_id)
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

        mod = _facade()
        id_to_hash = {info["file_id"]: fhash for fhash, info in unique_files.items() if info.get("has_thumb")}
        if not id_to_hash:
            return {}

        file_ids = list(id_to_hash.keys())
        thumbs = await asyncio.to_thread(self.thumb_manager.get_thumbnails, file_ids)
        missing_ids = set(file_ids) - {int(k) for k in thumbs.keys() if str(k).isdigit()}

        if missing_ids:
            def _load_missing_pack_map():
                pack_map: Dict[int, int] = {}
                with self.main_db.locked_connection() as conn:
                    cur = conn.cursor()
                    id_list = list(missing_ids)
                    for i in range(0, len(id_list), 900):
                        batch = id_list[i:i + 900]
                        placeholders = ",".join("?" for _ in batch)
                        try:
                            cur.execute(
                                f"SELECT id, thumb_pack_msg_id FROM files "
                                f"WHERE id IN ({placeholders}) AND thumb_pack_msg_id IS NOT NULL",
                                batch,
                            )
                        except Exception:
                            return {}
                        for row in cur.fetchall():
                            pack_map[int(row["id"])] = int(row["thumb_pack_msg_id"])
                return pack_map

            file_to_pack = await asyncio.to_thread(_load_missing_pack_map)
            pack_ids = list(dict.fromkeys(file_to_pack.values()))
            if pack_ids:
                from core_app.application.file_system.thumbnail import pack_codec

                def _load_packs_info():
                    with self.main_db.locked_connection() as conn:
                        cur = conn.cursor()
                        placeholders = ",".join("?" for _ in pack_ids)
                        cur.execute(
                            f"SELECT msg_id, pack_hash FROM thumb_packs WHERE msg_id IN ({placeholders})",
                            pack_ids,
                        )
                        return cur.fetchall()

                pack_rows = await asyncio.to_thread(_load_packs_info)
                sem = asyncio.Semaphore(4)

                hub = getattr(self.shared_state, "client_hub", None)

                async def _pull_pack(pkg):
                    g_idx, raw_id = mod.utils.decode_global_msg_id(int(pkg["msg_id"]))
                    target_gid = self.shared_state.get_telegram_group_id(g_idx)
                    async with sem:
                        if hub is not None and callable(getattr(hub, "execute", None)):
                            from core_app.infrastructure.telegram.client_hub import (
                                ClientOp,
                                ClientPriority,
                                RequestScope,
                                RoutingPolicy,
                            )

                            payload = await hub.execute(
                                {
                                    "source": "share.thumb_pack",
                                    "priority": ClientPriority.P3_USER_TRANSFER,
                                    "op": ClientOp.DOWNLOAD_BYTES,
                                    "target": {
                                        "scope": RequestScope.STORAGE_GROUP,
                                        "group_id": int(target_gid),
                                        "raw_msg_id": int(raw_id),
                                    },
                                    "routing": {
                                        "policy": RoutingPolicy.OWNER_BOT_OR_MAIN,
                                        "allow_main_fallback": True,
                                    },
                                    "payload": {
                                        "encrypt_mode": "decrypt_chunk",
                                        "crypto_hash": str(pkg["pack_hash"] or ""),
                                    },
                                }
                            )
                        else:
                            payload = await mod.telegram_comms.download_data_as_bytes(
                                client, target_gid, [raw_id], pkg["pack_hash"]
                            )
                    if payload:
                        decoded = await asyncio.to_thread(pack_codec.decode_pack_all, payload)
                        if decoded:
                            await asyncio.to_thread(self.thumb_manager.save_thumbnails, decoded)

                pack_tasks = [_pull_pack(pkg) for pkg in pack_rows if pkg["msg_id"]]
                if pack_tasks:
                    await asyncio.gather(*pack_tasks, return_exceptions=True)
                    newly_packed = await asyncio.to_thread(
                        self.thumb_manager.get_thumbnails, list(file_to_pack.keys())
                    )
                    if newly_packed:
                        thumbs.update(newly_packed)
                        missing_ids -= {int(k) for k in newly_packed.keys() if str(k).isdigit()}

            legacy_missing_ids = {fid for fid in missing_ids if fid not in file_to_pack}
            needed_folders = {
                info.get("thumb_src_folder_id") or info.get("folder_id")
                for info in unique_files.values()
                if info["file_id"] in legacy_missing_ids and (info.get("thumb_src_folder_id") or info.get("folder_id"))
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

                hub = getattr(self.shared_state, "client_hub", None)

                async def _pull_pkg(pkg):
                    g_idx, raw_id = mod.utils.decode_global_msg_id(pkg["thumbs_db_msg_id"])
                    target_gid = self.shared_state.get_telegram_group_id(g_idx)
                    async with sem:
                        if hub is not None and callable(getattr(hub, "execute", None)):
                            from core_app.infrastructure.telegram.client_hub import (
                                ClientOp,
                                ClientPriority,
                                RequestScope,
                                RoutingPolicy,
                            )

                            db_bytes = await hub.execute(
                                {
                                    "source": "share.legacy_thumb_pkg",
                                    "priority": ClientPriority.P3_USER_TRANSFER,
                                    "op": ClientOp.DOWNLOAD_BYTES,
                                    "target": {
                                        "scope": RequestScope.STORAGE_GROUP,
                                        "group_id": int(target_gid),
                                        "raw_msg_id": int(raw_id),
                                    },
                                    "routing": {
                                        "policy": RoutingPolicy.OWNER_BOT_OR_MAIN,
                                        "allow_main_fallback": True,
                                    },
                                    "payload": {
                                        "encrypt_mode": "decrypt_chunk",
                                        "crypto_hash": str(pkg["thumbs_db_hash"] or ""),
                                    },
                                }
                            )
                        else:
                            db_bytes = await mod.telegram_comms.download_data_as_bytes(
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
                    newly_fetched = await asyncio.to_thread(self.thumb_manager.get_thumbnails, list(legacy_missing_ids))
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
        mod = _facade()
        task = asyncio.create_task(mod.telegram_comms.leave_relay_channel(client, relay_peer))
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
        mod = _facade()
        rollback = self._pending_create_rollback or {}
        self._pending_create_rollback = None
        msg_ids = list(rollback.get("msg_ids") or [])
        if sent_pkg_msg_id:
            msg_ids.append(sent_pkg_msg_id)
        unique_msgs = list(dict.fromkeys(mid for mid in msg_ids if isinstance(mid, int) and mid > 0))
        if client and relay_channel_id and unique_msgs:
            del_task = asyncio.create_task(
                mod.telegram_comms.delete_messages_batched(client, relay_channel_id, unique_msgs)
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

        mod = _facade()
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
                g_idx, raw_id = mod.utils.decode_global_msg_id(chunk[1])
                src_gid = self.shared_state.get_telegram_group_id(g_idx)
                part_hash = chunk[2] if len(chunk) > 2 else ""
                grouped_ops[src_gid].append((fhash, "chunk", pos, raw_id, (chunk[0], part_hash)))

            if finfo.get("preview_msg_id"):
                p_g_idx, p_raw_id = mod.utils.decode_global_msg_id(finfo["preview_msg_id"])
                p_src_gid = self.shared_state.get_telegram_group_id(p_g_idx)
                grouped_ops[p_src_gid].append((fhash, "preview", 0, p_raw_id, None))
                op_count += 1

            remaining_ops[fhash] = op_count

        completed_files = initial_done
        for src_gid, ops in grouped_ops.items():
            for i in range(0, len(ops), 100):
                batch_ops = ops[i:i + 100]
                raw_ids = [op[3] for op in batch_ops]
                forwarded_ids = await mod.telegram_comms.forward_messages_batched(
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
        mod = _facade()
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
        hub = getattr(self.shared_state, "client_hub", None)
        use_hub = (
            hub is not None
            and callable(getattr(hub, "execute_batch", None))
            and isinstance(relay_channel_id, int)
            and not isinstance(relay_channel_id, bool)
        )
        for idx in range(0, len(unique_ids), 100):
            batch = unique_ids[idx:idx + 100]
            if use_hub and hub is not None:
                from core_app.infrastructure.telegram.client_hub import (
                    ClientOp,
                    ClientPriority,
                    RequestScope,
                    RoutingPolicy,
                )

                found_map = await hub.execute_batch(
                    {
                        "source": "share.relay_alive_check",
                        "priority": ClientPriority.P3_USER_TRANSFER,
                        "op": ClientOp.GET_MESSAGES_BATCH,
                        "target": {
                            "scope": RequestScope.RELAY_CHANNEL,
                            "channel_id": relay_channel_id,
                            "batch_targets": batch,
                        },
                        "routing": {
                            "policy": RoutingPolicy.MAIN_ONLY,
                            "allow_worker_bots": False,
                        },
                    }
                )
                msgs = list(found_map.values())
            else:
                msgs = await mod.telegram_comms._retry_with_backoff(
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

    async def _prepare_native_files_for_relay(
        self,
        client,
        relay_channel_id: int,
        native_files: Dict[str, Dict[str, Any]],
        package_files: Dict[str, Dict[str, Any]],
        total_unique: int,
        native_done: int,
        dedup_count: int,
        progress_cb: Optional[Callable[[Dict[str, Any]], None]],
    ) -> int:
        """Prepare Share v2 native-forwarded records for relay without downloading bytes."""
        from core_app.infrastructure.database.forward_db import ForwardRepository

        mod = _facade()
        fwd_repo = ForwardRepository()
        raw_native_existing = await asyncio.to_thread(
            self.share_repo.get_relay_files_by_hashes, list(native_files.keys())
        )
        existing_native_relay = await self._filter_alive_relay_records(
            client, relay_channel_id, raw_native_existing
        )
        new_native_relay_records: List[Dict[str, Any]] = []
        for fhash, finfo in native_files.items():
            media_rec = await asyncio.to_thread(fwd_repo.get_media_by_key, str(finfo["forward_key"]))
            if not media_rec:
                raise ValueError(f"Missing forward_db record for forwarded file hash {fhash}")

            if fhash in existing_native_relay:
                dedup_count += 1
                relay_rec = existing_native_relay[fhash]
                relayed_msg_id = int(relay_rec["relay_chunks"][0][1])
            else:
                relayed_ids = await mod.telegram_comms.forward_messages_batched(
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
        return dedup_count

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

        total_unique = len(unique_files)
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
            dedup_count = await self._prepare_native_files_for_relay(
                client, relay_channel_id, native_files, package_files,
                total_unique, dedup_count + len(to_forward), dedup_count, progress_cb,
            )

        self._emit_progress(progress_cb, "packaging", total_unique, total_unique, dedup_count)
        thumbs_by_hash = await self._resolve_file_thumbnails(client, chunked_files)
        for fhash, thumb_b64 in thumbs_by_hash.items():
            if fhash in package_files:
                package_files[fhash]["thumb_b64"] = thumb_b64
        return package_files, dedup_count
