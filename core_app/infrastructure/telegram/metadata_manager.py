import json
import gzip
import zlib
import base64
import logging
import asyncio
import io
import itertools
import re
import sqlite3
from typing import Any, Dict, List, OrderedDict, Optional
from collections import OrderedDict as SysOrderedDict, defaultdict

from core_app.core import utils
from core_app.core import crypto_handler as cr
from core_app.migrations import decrypt_with_migrations, strip_legacy_main_fts5_objects
from core_app.infrastructure.telegram import telegram_comms
from core_app.infrastructure.telegram.base_snapshot_manager import BaseCloudSnapshotManager
from core_app.infrastructure.database.main_db.database import DatabaseConnection
from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository
from core_app.infrastructure.database.main_db.repositories.folder_repository import FolderRepository
from core_app.infrastructure.database.main_db.repositories.trash_repository import TrashRepository

# Avoid circular import if SharedState is only for typing
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from core_app.core.shared_state import SharedState

logger = logging.getLogger(__name__)


class MetadataManager(BaseCloudSnapshotManager):
    """
    Manages the lifecycle of the in-memory database and Cloud Map Files.
    Acts as a high-level facade for DB operations involving cloud data.
    """

    SNAPSHOT_TAG = "#tdrive_db_snapshot"
    DELTA_TAG = "#tdrive_db_delta"
    CACHE_SCOPE = "main_db"
    ENABLE_INCREMENTAL_SYNC = True
    ALLOWED_TABLES = frozenset(
        {"folders", "files", "file_folder_map", "trash_metadata", "worker_bots", "storage_groups", "thumb_packs"}
    )
    SNAPSHOT_FILENAME_PREFIX = "tdrive_snapshot"
    DB_LABEL = "DB"
    _USE_RETRY_BACKOFF = False
    _RERAISE_SQL_RESTORE_ERROR = True

    _map_rr_counter = itertools.count()

    def __init__(self, db_handler: DatabaseConnection, shared_state: "SharedState"):
        super().__init__(db_handler, shared_state)
        self.folder_repo = FolderRepository(self.db)
        self.file_repo = FileRepository(self.db)
        self.trash_repo = TrashRepository(self.db)
        # LRU Cache for Map Files: { msg_id: { "file_id": [chunks...] } }
        self._map_cache: OrderedDict[int, Dict] = SysOrderedDict()
        self._cache_size = 20
        # Optional local encrypted map/sender cache wired after construction.
        self._preview_cache = None
        # Folder-level locks for map file updates
        self._folder_locks: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)

    def attach_preview_cache(self, preview_cache) -> None:
        """Attach a PreviewCacheManager-like instance for persistent map/sender cache lookups."""
        self._preview_cache = preview_cache

    def _get_preview_cache(self):
        """Return the wired preview cache or fall back to the shared_state preview cache."""
        cache = getattr(self, "_preview_cache", None)
        if cache is None:
            state = getattr(self, "shared_state", None)
            cache = getattr(state, "preview_cache", None) if state is not None else None
        return cache

    def reset_state(self) -> None:
        """Clear cached cloud maps and snapshot pointers (used during logout isolation)."""
        self._map_cache.clear()
        super().reset_state()

    # --- Database Snapshot Hook Overrides ---

    def _record_group_mapping(self, idx: Any, tg_id: int) -> None:
        """Persist storage group index -> Telegram chat ID mapping into shared_state."""
        if hasattr(self, "shared_state") and self.shared_state:
            if not hasattr(self.shared_state, "group_id_map") or self.shared_state.group_id_map is None:
                self.shared_state.group_id_map = {}
            self.shared_state.group_id_map[idx] = tg_id

    async def _collect_group_ids_async(self, group_id: int | list[int] | None) -> list[int]:
        return await self._collect_storage_group_ids(group_id)

    async def _collect_storage_group_ids(self, group_id: int | list[int] | None) -> list[int]:
        """Gather candidate storage group IDs from args, Telegram discovery, and shared_state."""
        group_ids_to_search: list[int] = []
        if isinstance(group_id, (list, tuple, set)):
            for item in group_id:
                if isinstance(item, int):
                    group_ids_to_search.append(item)
                elif isinstance(item, (list, tuple)) and len(item) >= 2:
                    idx, tg_id = item[0], item[1]
                    group_ids_to_search.append(tg_id)
                    self._record_group_mapping(idx, tg_id)
        elif isinstance(group_id, int):
            group_ids_to_search.append(group_id)

        existing_map = (
            getattr(self.shared_state, "group_id_map", None)
            if hasattr(self, "shared_state") and self.shared_state
            else None
        )
        if existing_map:
            group_ids_to_search.extend(existing_map.values())
        else:
            try:
                discovered_groups = await telegram_comms.get_all_tdrive_groups(self.shared_state)
                for idx, tg_id, _name in discovered_groups:
                    group_ids_to_search.append(tg_id)
                    self._record_group_mapping(idx, tg_id)
            except Exception as ge:
                logger.warning(f"Could not discover TDrive groups from client: {ge}")

        if hasattr(self, "shared_state") and self.shared_state and self.shared_state.group_id:
            group_ids_to_search.append(self.shared_state.group_id)

        unique_group_ids: list[int] = []
        for gid in group_ids_to_search:
            if gid not in unique_group_ids:
                unique_group_ids.append(gid)
        return unique_group_ids

    def _post_binary_restore_locked(self, conn: sqlite3.Connection) -> None:
        strip_legacy_main_fts5_objects(conn)
        self.db._create_tables()
        self.db._seed_default_data()
        self.db._create_triggers()
        self.db.rebuild_search_index()

    def _drop_objects_before_sql_restore(self, conn: sqlite3.Connection) -> None:
        cursor = conn.cursor()
        for obj_type in ("trigger", "view"):
            cursor.execute(f"SELECT name FROM main.sqlite_master WHERE type='{obj_type}'")
            for row in cursor.fetchall():
                escaped = str(row[0]).replace('"', '""')
                cursor.execute(f'DROP {obj_type.upper()} IF EXISTS main."{escaped}"')
        super()._drop_objects_before_sql_restore(conn)

    def _post_sql_restore_locked(self, conn: sqlite3.Connection) -> None:
        strip_legacy_main_fts5_objects(conn)
        self.db._seed_default_data()
        self.db._create_triggers()
        self.db.rebuild_search_index()

    def _prepare_snapshot_temp_conn(self, temp_conn: sqlite3.Connection) -> None:
        """No-op: temp.search_index lives outside main and compaction controls VACUUM."""

    @staticmethod
    def _execute_snapshot_insert(conn: sqlite3.Connection, table_name: str, stmt: str) -> None:
        """Execute a snapshot INSERT statement, mapping positional values when schema adds trailing columns."""
        try:
            conn.execute(stmt)
        except sqlite3.OperationalError as exc:
            mismatch = re.search(r"has (\d+) columns but (\d+) values were supplied", str(exc))
            positional = re.match(
                r"^(INSERT\s+INTO\s+(?:\"[^\"]+\"|'[^']+'|\w+))\s+(VALUES\b.*)$",
                stmt,
                re.IGNORECASE | re.DOTALL,
            )
            if not mismatch or not positional:
                raise
            expected_cols = int(mismatch.group(1))
            supplied_vals = int(mismatch.group(2))
            if supplied_vals <= 0 or supplied_vals >= expected_cols:
                raise
            table_cols = conn.execute(f'PRAGMA table_info("{table_name}")').fetchall()
            if len(table_cols) < supplied_vals:
                raise
            col_list = ", ".join(f'"{row[1]}"' for row in table_cols[:supplied_vals])
            rewritten = f"{positional.group(1)} ({col_list}) {positional.group(2)}"
            conn.execute(rewritten)

    # --- Map File Management ---

    @staticmethod
    def _decode_map_bytes_sync(
        raw_payload, is_inline_tdm: bool, key: bytes, map_msg_id: int, api_id: Any = None
    ) -> Dict:
        """Decrypt, decompress, and parse TDM or media map bytes inside an executor thread."""
        key_args = (str(api_id),) if api_id is not None else ()
        if is_inline_tdm:
            compressed_data = base64.b64decode(raw_payload)
            decrypted = decrypt_with_migrations(compressed_data, key, "cloud_db", *key_args)
            json_data = json.loads(zlib.decompress(decrypted).decode("utf-8"))
        else:
            decrypted = decrypt_with_migrations(raw_payload, key, "cloud_db", *key_args)
            decompressed = gzip.decompress(decrypted)
            json_data = json.loads(decompressed.decode("utf-8"))

        if not isinstance(json_data, dict):
            raise ValueError(f"Invalid map file format for {map_msg_id}: expected dict, got {type(json_data)}")
        return json_data

    async def _decode_map_message(self, msg, key: bytes, map_msg_id: int, api_id: Any = None) -> Dict:
        """Decode an inline TDM text message or media map message off the event loop."""
        if getattr(msg, "text", None) and str(msg.text).startswith("TDM:"):
            encoded_data = msg.text[4:]
            return await asyncio.to_thread(self._decode_map_bytes_sync, encoded_data, True, key, map_msg_id, api_id)
        enc_data = await msg.download_media(file=bytes)
        return await asyncio.to_thread(self._decode_map_bytes_sync, enc_data, False, key, map_msg_id, api_id)

    def _hydrate_map_chunk_senders(self, map_data: Any) -> None:
        """Populate client_hub.sender_cache from optional per-file 's' chunk-sender maps."""
        if not isinstance(map_data, dict):
            return
        shared_state = getattr(self, "shared_state", None)
        hub = getattr(shared_state, "client_hub", None) if shared_state is not None else None
        sender_cache = getattr(hub, "sender_cache", None) if hub is not None else None
        if sender_cache is None or not callable(getattr(sender_cache, "put", None)):
            return
        get_gid = getattr(shared_state, "get_telegram_group_id", None)
        if not callable(get_gid):
            return
        worker_ids: set[int] = set()
        for bot in getattr(shared_state, "clients_pool", None) or ():
            wid = getattr(bot, "tdrive_worker_id", None)
            if isinstance(wid, int) and not isinstance(wid, bool) and wid > 0:
                worker_ids.add(wid)
        for file_entry in map_data.values():
            if not isinstance(file_entry, dict):
                continue
            raw_senders = file_entry.get("s")
            if not isinstance(raw_senders, dict):
                continue
            for gmid_key, raw_sid in raw_senders.items():
                try:
                    gmid = int(gmid_key)
                    sid = int(raw_sid)
                except (TypeError, ValueError):
                    continue
                if gmid <= 0 or sid <= 0:
                    continue
                try:
                    g_idx, raw_id = utils.decode_global_msg_id(gmid)
                    target_gid = get_gid(g_idx)
                except Exception:
                    continue
                if target_gid is None:
                    continue
                sender_cache.put(
                    int(target_gid),
                    int(raw_id),
                    sid,
                    is_bot_sender=(sid in worker_ids),
                )

    async def fetch_map_file(
        self,
        client,
        api_id: int,
        map_msg_id: int,
        *,
        known_sender_id: Optional[int] = None,
        priority: Any = None,
        cancel_group: Optional[str] = None,
    ) -> Dict:
        if map_msg_id in self._map_cache:
            self._map_cache.move_to_end(map_msg_id)
            cached = self._map_cache[map_msg_id]
            self._hydrate_map_chunk_senders(cached)
            return cached

        preview_cache = self._get_preview_cache()
        if preview_cache is not None:
            try:
                persisted = await asyncio.to_thread(preview_cache.get_chunk_map, int(map_msg_id), api_id)
                if isinstance(persisted, tuple) and len(persisted) == 2 and isinstance(persisted[0], dict):
                    local_map_data = persisted[0]
                    if len(self._map_cache) >= self._cache_size:
                        self._map_cache.popitem(last=False)
                    self._map_cache[map_msg_id] = local_map_data
                    self._hydrate_map_chunk_senders(local_map_data)
                    return local_map_data
            except Exception as cache_exc:
                logger.debug("Local chunk map cache lookup skipped for %s: %s", map_msg_id, cache_exc)

        try:
            g_idx, raw_map_msg_id = utils.decode_global_msg_id(map_msg_id)
            logger.debug(f"fetch_map_file: decoded global_id={map_msg_id} -> group={g_idx}, raw={raw_map_msg_id}")
            target_gid = self.shared_state.get_telegram_group_id(g_idx)

            hub = getattr(self.shared_state, "client_hub", None) if hasattr(self, "shared_state") and self.shared_state else None
            used_hub = hub is not None
            if hub is not None:
                obs: Dict[str, Any] = {"tag": f"map_msg_id={map_msg_id}"}
                if cancel_group is not None:
                    obs["cancel_group"] = cancel_group
                routing_cfg: Dict[str, Any] = {
                    "policy": "owner_bot_or_main",
                    "allow_main_fallback": True,
                }
                if (
                    isinstance(known_sender_id, int)
                    and not isinstance(known_sender_id, bool)
                    and known_sender_id > 0
                ):
                    routing_cfg["known_sender_id"] = known_sender_id
                msg = await hub.execute(
                    {
                        "source": "metadata.fetch_map_file",
                        "op": "get_messages",
                        "priority": 3 if priority is None else priority,
                        "target": {
                            "scope": "storage_group",
                            "group_id": target_gid,
                            "raw_msg_id": raw_map_msg_id,
                        },
                        "routing": routing_cfg,
                        "traffic": {"trigger_bg_throttle": False},
                        "observability": obs,
                    }
                )
                msgs = [msg] if msg is not None else []
            else:
                msgs = await client.get_messages(target_gid, ids=[raw_map_msg_id])
            if not msgs or not msgs[0]:
                via = (
                    "client_hub"
                    if used_hub
                    else (
                        getattr(client, "tdrive_worker_name", "Main_Account")
                        if client is not None
                        else "unknown"
                    )
                )
                logger.warning(
                    f"fetch_map_file: no messages returned for map_msg_id={map_msg_id} "
                    f"(raw={raw_map_msg_id}, group={target_gid}, via={via})"
                )
                return {}

            key = cr.generate_key_from_api_id(str(api_id))
            json_data = await self._decode_map_message(msgs[0], key, map_msg_id, api_id=api_id)

            # Cache it and hydrate chunk sender hints immediately.
            if len(self._map_cache) >= self._cache_size:
                self._map_cache.popitem(last=False)
            self._map_cache[map_msg_id] = json_data
            self._hydrate_map_chunk_senders(json_data)

            if preview_cache is not None:
                try:
                    await asyncio.to_thread(preview_cache.put_chunk_map, int(map_msg_id), api_id, json_data)
                except Exception as cache_exc:
                    logger.debug("Local chunk map cache write skipped for %s: %s", map_msg_id, cache_exc)

            return json_data
        except Exception as e:
            logger.error(f"Failed to fetch map file {map_msg_id}: {e}")
            return {}

    async def _fetch_maps_individually(
        self,
        client,
        api_id: int,
        map_msg_ids: List[int],
        results: Dict[int, Dict],
        *,
        known_senders: Optional[Dict[int, Optional[int]]] = None,
        priority: Any = None,
        cancel_group: Optional[str] = None,
    ) -> None:
        """Fetch map payloads one by one via fetch_map_file and evict them from cache."""
        extra_kwargs: Dict[str, Any] = {}
        if priority is not None:
            extra_kwargs["priority"] = priority
        if cancel_group is not None:
            extra_kwargs["cancel_group"] = cancel_group
        for mid in map_msg_ids:
            try:
                per_call = dict(extra_kwargs)
                if known_senders and known_senders.get(mid) is not None:
                    per_call["known_sender_id"] = known_senders[mid]
                results[mid] = await self.fetch_map_file(client, api_id, mid, **per_call)
            except Exception as e:
                logger.error(f"Failed to fetch map {mid} during deletion: {e}")
            finally:
                self._map_cache.pop(mid, None)

    async def _fetch_group_map_batch(
        self,
        client,
        api_id: int,
        target_gid: int,
        pairs: List[tuple[int, int]],
        key: bytes,
        results: Dict[int, Dict],
        legacy_downloads: List[tuple[int, Any]],
        *,
        known_sender_id: Optional[int] = None,
        priority: Any = None,
        cancel_group: Optional[str] = None,
    ) -> None:
        """Fetch up to 100 map messages from one Telegram group and queue media map downloads."""
        raw_to_global = {raw_id: gid for raw_id, gid in pairs}
        raw_ids = [raw_id for raw_id, _ in pairs]
        try:
            hub = getattr(self.shared_state, "client_hub", None) if hasattr(self, "shared_state") and self.shared_state else None
            if hub is not None:
                obs: Dict[str, Any] = {}
                if cancel_group is not None:
                    obs["cancel_group"] = cancel_group
                if (
                    isinstance(known_sender_id, int)
                    and not isinstance(known_sender_id, bool)
                    and known_sender_id > 0
                ):
                    routing_cfg: Dict[str, Any] = {
                        "policy": "owner_bot_or_main",
                        "allow_main_fallback": True,
                        "known_sender_id": known_sender_id,
                    }
                else:
                    # Mixed or unknown map senders go straight to Main_Account in one batch RPC.
                    routing_cfg = {
                        "policy": "main_only",
                        "allow_worker_bots": False,
                    }
                found_map = await hub.execute_batch(
                    {
                        "source": "metadata.fetch_map_batch",
                        "op": "get_messages_batch",
                        "priority": 3 if priority is None else priority,
                        "target": {
                            "scope": "storage_group",
                            "group_id": target_gid,
                            "batch_targets": raw_ids,
                        },
                        "routing": routing_cfg,
                        "traffic": {"trigger_bg_throttle": False},
                        "observability": obs,
                    }
                )
                msgs = [found_map.get(rid) for rid in raw_ids]
            else:
                msgs = await client.get_messages(target_gid, ids=raw_ids)
        except Exception as e:
            logger.error(f"Batch get_messages failed for group {target_gid}: {e}")
            return

        if not isinstance(msgs, (list, tuple)):
            await self._fetch_maps_individually(
                client,
                api_id,
                [gid for _, gid in pairs],
                results,
                priority=priority,
                cancel_group=cancel_group,
            )
            return

        for idx, msg in enumerate(msgs):
            if msg is None:
                continue
            msg_id_val = getattr(msg, "id", None)
            if isinstance(msg_id_val, int) and msg_id_val in raw_to_global:
                global_msg_id = raw_to_global[msg_id_val]
            elif idx < len(pairs):
                global_msg_id = pairs[idx][1]
            else:
                continue

            if getattr(msg, "text", None) and str(msg.text).startswith("TDM:"):
                try:
                    decoded = await self._decode_map_message(msg, key, global_msg_id, api_id=api_id)
                    results[global_msg_id] = decoded
                    self._hydrate_map_chunk_senders(decoded)
                except Exception as e:
                    logger.error(f"Failed to decode map {global_msg_id} during deletion: {e}")
            else:
                legacy_downloads.append((global_msg_id, msg))

    async def _fetch_map_files_batch(
        self,
        client,
        api_id: int,
        map_msg_ids: List[int],
        default_group_id: Optional[int] = None,
        evict_cache: bool = True,
        *,
        known_senders: Optional[Dict[int, Optional[int]]] = None,
        priority: Any = None,
        cancel_group: Optional[str] = None,
    ) -> Dict[int, Dict]:
        """Fetch map payloads in batched 100-ID Telegram RPCs, optionally keeping them cached."""
        results: Dict[int, Dict] = {}
        unique_ids = list(dict.fromkeys(map_msg_ids))
        if getattr(self.fetch_map_file, "__func__", None) is not MetadataManager.fetch_map_file:
            await self._fetch_maps_individually(
                client,
                api_id,
                unique_ids,
                results,
                known_senders=known_senders,
                priority=priority,
                cancel_group=cancel_group,
            )
            return results

        uncached_ids = [mid for mid in unique_ids if mid not in self._map_cache]
        for mid in unique_ids:
            if mid in self._map_cache:
                if evict_cache:
                    results[mid] = self._map_cache.pop(mid)
                else:
                    self._map_cache.move_to_end(mid)
                    results[mid] = self._map_cache[mid]
                self._hydrate_map_chunk_senders(results[mid])

        if not uncached_ids:
            return results
        if len(uncached_ids) == 1:
            await self._fetch_maps_individually(
                client,
                api_id,
                uncached_ids,
                results,
                known_senders=known_senders,
                priority=priority,
                cancel_group=cancel_group,
            )
            if evict_cache:
                self._map_cache.pop(uncached_ids[0], None)
            return results

        key = cr.generate_key_from_api_id(str(api_id))
        by_group: Dict[Any, List[tuple[int, int]]] = defaultdict(list)
        for global_msg_id in uncached_ids:
            g_idx, raw_id = utils.decode_global_msg_id(global_msg_id)
            target_gid = (
                self.shared_state.get_telegram_group_id(g_idx)
                if hasattr(self, "shared_state") and self.shared_state
                else default_group_id
            )
            by_group[target_gid].append((raw_id, global_msg_id))

        legacy_downloads: List[tuple[int, Any]] = []
        for target_gid, pairs in by_group.items():
            # Group by uniform known_sender_id when available so bot-owned maps avoid Main_Account.
            for i in range(0, len(pairs), 100):
                slice_pairs = pairs[i : i + 100]
                slice_senders = {
                    (known_senders.get(gid) if known_senders else None)
                    for _, gid in slice_pairs
                }
                uniform_sender = next(iter(slice_senders)) if len(slice_senders) == 1 else None
                await self._fetch_group_map_batch(
                    client,
                    api_id,
                    target_gid,
                    slice_pairs,
                    key,
                    results,
                    legacy_downloads,
                    known_sender_id=uniform_sender,
                    priority=priority,
                    cancel_group=cancel_group,
                )

        if legacy_downloads:
            sem = asyncio.Semaphore(5)

            async def _download_legacy(gid: int, message):
                async with sem:
                    try:
                        decoded = await self._decode_map_message(message, key, gid, api_id=api_id)
                        results[gid] = decoded
                        self._hydrate_map_chunk_senders(decoded)
                    except Exception as e:
                        logger.error(f"Failed to download legacy map {gid} during deletion: {e}")

            await asyncio.gather(*(_download_legacy(gid, m) for gid, m in legacy_downloads), return_exceptions=True)

        if not evict_cache:
            for mid in uncached_ids:
                if mid in results:
                    if len(self._map_cache) >= self._cache_size:
                        self._map_cache.popitem(last=False)
                    self._map_cache[mid] = results[mid]

        return results

    @staticmethod
    def _encode_map_payload_sync(map_data: Dict, api_id: int) -> tuple[str, bytes | None]:
        """Serialize, compress, and encrypt map JSON inside worker thread."""
        json_str = json.dumps(map_data, separators=(",", ":"))
        json_bytes = json_str.encode("utf-8")
        compressed = zlib.compress(json_bytes)
        key = cr.generate_key_from_api_id(str(api_id))
        encrypted = cr.encrypt(compressed, key)
        b64_encoded = base64.b64encode(encrypted).decode("utf-8")
        text_payload = f"TDM:{b64_encoded}"
        if len(text_payload) < 4000:
            return text_payload, None
        legacy_compressed = gzip.compress(json_bytes)
        legacy_encrypted = cr.encrypt(legacy_compressed, key)
        return text_payload, legacy_encrypted

    async def save_map_file_with_sender(
        self,
        client,
        group_id: int,
        api_id: int,
        map_data: Dict,
        *,
        priority: Any = None,
    ) -> tuple[int, Optional[int]]:
        """Compress, encrypt, and upload a Map file, returning ``(global_msg_id, sender_id)``."""
        try:
            from telethon.errors import FloodWaitError

            from core_app.infrastructure.telegram.client_hub import (
                ClientOp,
                ClientPriority,
                ClientRequest,
                ClientRouting,
                ClientTarget,
                RoutingPolicy,
                TelegramClientHub,
                ThrottleLane,
            )
            from core_app.infrastructure.telegram.client_hub.routing import resolve_client_sender_id

            text_payload, legacy_encrypted = await asyncio.to_thread(
                self._encode_map_payload_sync, map_data, api_id
            )
            shared_state = getattr(self, "shared_state", None)
            raw_hub = getattr(shared_state, "client_hub", None) if shared_state is not None else None
            hub = raw_hub if isinstance(raw_hub, TelegramClientHub) else None
            effective_prio = priority if priority is not None else ClientPriority.P3_USER_TRANSFER

            if hub is not None:
                req = ClientRequest(
                    source="metadata.save_map_file",
                    op=ClientOp.SEND_TEXT if legacy_encrypted is None else ClientOp.UPLOAD_BYTES,
                    priority=effective_prio,
                    target=ClientTarget(group_id=int(group_id)),
                    routing=ClientRouting(
                        policy=RoutingPolicy.WORKER_ROUND_ROBIN_THEN_MAIN,
                        allow_main_fallback=True,
                        max_attempts=3,
                    ),
                )
                candidates = hub.resolve_candidates(req)
                if not candidates and client is not None:
                    candidates = [client]
            else:
                available_bots = (
                    [
                        b
                        for b in (getattr(shared_state, "clients_pool", None) or [])
                        if b and b.is_connected()
                    ]
                    if shared_state is not None
                    else []
                )
                cooldowns = (
                    getattr(shared_state, "bot_cooldown_until", None)
                    if shared_state is not None
                    else None
                )
                if isinstance(cooldowns, dict) and available_bots:
                    now = __import__("time").monotonic()
                    healthy_bots = [b for b in available_bots if cooldowns.get(id(b), 0.0) <= now]
                    if healthy_bots:
                        available_bots = healthy_bots
                if available_bots:
                    start = next(MetadataManager._map_rr_counter) % len(available_bots)
                    candidates = available_bots[start:] + available_bots[:start]
                    if client is not None and client not in candidates:
                        candidates.append(client)
                else:
                    candidates = [client] if client is not None else []

            if not candidates:
                raise ConnectionError("No connected Telegram client available to save map file.")

            # Snapshot group index BEFORE sending to prevent rotation races mid-upload
            active_g_idx = 1
            if shared_state is not None:
                group_map = getattr(shared_state, "group_id_map", None) or {}
                matched_idx = next((idx for idx, gid in group_map.items() if gid == group_id), None)
                active_g_idx = (
                    matched_idx
                    if matched_idx is not None
                    else getattr(shared_state, "active_group_index", 1)
                )

            msg = None
            send_client = None
            last_exc: Optional[BaseException] = None
            for attempt_idx, candidate in enumerate(candidates):
                try:
                    if hub is not None:
                        async with hub.acquire_slot(
                            candidate,
                            priority=effective_prio,
                            source="metadata.save_map_file",
                            throttle_lane=ThrottleLane.UPLOAD,
                            trigger_bg_throttle=False,
                        ):
                            if legacy_encrypted is None:
                                msg = await candidate.send_message(group_id, text_payload)
                            else:
                                f = io.BytesIO(legacy_encrypted)
                                f.name = "map.bin"
                                msg = await candidate.send_file(
                                    group_id, file=f, force_document=True
                                )
                    else:
                        if legacy_encrypted is None:
                            msg = await candidate.send_message(group_id, text_payload)
                        else:
                            f = io.BytesIO(legacy_encrypted)
                            f.name = "map.bin"
                            msg = await candidate.send_file(group_id, file=f, force_document=True)
                    send_client = candidate
                    break
                except asyncio.CancelledError:
                    raise
                except FloodWaitError as exc:
                    last_exc = exc
                    if hub is not None:
                        hub.mark_cooldown(candidate, exc.seconds + 1.0)
                    elif (
                        shared_state is not None
                        and isinstance(getattr(shared_state, "bot_cooldown_until", None), dict)
                    ):
                        shared_state.bot_cooldown_until[id(candidate)] = (
                            __import__("time").monotonic() + float(exc.seconds) + 1.0
                        )
                    logger.warning(
                        "save_map_file FloodWait (%ss) on %s (attempt %d/%d)",
                        exc.seconds,
                        getattr(candidate, "tdrive_worker_name", "Main_Account"),
                        attempt_idx + 1,
                        len(candidates),
                    )
                except Exception as exc:
                    last_exc = exc
                    if attempt_idx + 1 >= len(candidates):
                        raise
                    logger.warning(
                        "save_map_file failed on %s (attempt %d/%d): %s",
                        getattr(candidate, "tdrive_worker_name", "Main_Account"),
                        attempt_idx + 1,
                        len(candidates),
                        exc,
                    )

            if msg is None or send_client is None:
                if last_exc is not None:
                    raise last_exc
                raise RuntimeError("Failed to upload map file across all candidate clients.")

            main_client = getattr(shared_state, "client", None) if shared_state is not None else None
            main_uid_raw = (
                getattr(main_client, "_self_id", None) if main_client is not None else None
            )
            if not (isinstance(main_uid_raw, int) and not isinstance(main_uid_raw, bool) and main_uid_raw > 0):
                main_uid_raw = getattr(hub, "_main_user_id", None) if hub is not None else None
            main_uid = (
                main_uid_raw
                if isinstance(main_uid_raw, int) and not isinstance(main_uid_raw, bool) and main_uid_raw > 0
                else None
            )
            map_sender_id, _ = resolve_client_sender_id(
                send_client, main_user_id=main_uid if send_client is main_client else None
            )

            if hub is not None and getattr(msg, "id", None) is not None:
                hub.record_uploaded_message(group_id, msg.id, send_client)

            global_msg_id = utils.encode_global_msg_id(active_g_idx, msg.id)
            logger.debug(
                f"save_map_file: encoded group_index={active_g_idx}, raw_msg_id={msg.id} -> global={global_msg_id}, sender={map_sender_id}"
            )

            # Cache the result immediately and hydrate chunk sender hints.
            if len(self._map_cache) >= self._cache_size:
                self._map_cache.popitem(last=False)
            self._map_cache[global_msg_id] = map_data
            self._hydrate_map_chunk_senders(map_data)

            preview_cache = self._get_preview_cache()
            if preview_cache is not None:
                try:
                    await asyncio.to_thread(preview_cache.put_chunk_map, int(global_msg_id), api_id, map_data)
                except Exception as cache_exc:
                    logger.debug("Local chunk map cache write skipped for %s: %s", global_msg_id, cache_exc)

            return global_msg_id, map_sender_id
        except Exception as e:
            logger.error(f"Failed to save map file: {e}")
            raise

    async def save_map_file(self, client, group_id: int, api_id: int, map_data: Dict) -> int:
        """Compresses, Encrypts (API_ID Key), Uploads Map. Returns bit-packed global_msg_id."""
        global_msg_id, _sender_id = await self.save_map_file_with_sender(
            client, group_id, api_id, map_data
        )
        return global_msg_id

    def get_file_map_msg_id(self, file_id: int) -> Optional[int]:
        """Return the cloud map message ID stored for a file ID, or None when unavailable."""
        try:
            with self.db.locked_connection() as conn:
                row = conn.execute("SELECT map_msg_id FROM files WHERE id = ?", (int(file_id),)).fetchone()
            if row and row["map_msg_id"]:
                return int(row["map_msg_id"])
        except (sqlite3.Error, TypeError, ValueError) as exc:
            logger.debug("get_file_map_msg_id lookup failed for file_id=%s: %s", file_id, exc)
        return None

    async def get_file_map_entry(
        self,
        client,
        api_id: int,
        file_id: int,
        *,
        priority: Any = None,
        cancel_group: Optional[str] = None,
    ) -> tuple[List[List[Any]], Dict[str, Any]]:
        """Retrieve both chunk list and metadata dict for a file from its cloud map entry."""
        with self.db.locked_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT map_msg_id, map_sender_id
                FROM files
                WHERE id = ?
                """,
                (file_id,),
            )
            row = cursor.fetchone()

        if not row or not row["map_msg_id"]:
            logger.warning(
                f"get_file_map_entry: map_msg_id is null/empty for file {file_id}; file may have been uploaded incompletely"
            )
            return [], {}

        map_sender_id = row["map_sender_id"]
        map_data = await self.fetch_map_file(
            client,
            api_id,
            row["map_msg_id"],
            known_sender_id=map_sender_id,
            priority=priority,
            cancel_group=cancel_group,
        )
        if not isinstance(map_data, dict):
            return [], {}

        file_data = map_data.get(str(file_id))
        if isinstance(file_data, dict):
            raw_chunks = file_data.get("c")
            chunks = raw_chunks if isinstance(raw_chunks, list) else []
            raw_meta = file_data.get("m")
            meta = dict(raw_meta) if isinstance(raw_meta, dict) else {}
            return chunks, meta
        if isinstance(file_data, list):
            return file_data, {}
        return [], {}

    async def get_file_chunks(
        self,
        client,
        api_id: int,
        file_id: int,
        *,
        priority: Any = None,
        cancel_group: Optional[str] = None,
    ) -> List[List[Any]]:
        """
        Retrieves chunk list for a specific file from its Map.
        """
        with self.db.locked_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT map_msg_id, map_sender_id
                FROM files
                WHERE id = ?
            """,
                (file_id,),
            )
            row = cursor.fetchone()

        if not row or not row["map_msg_id"]:
            logger.warning(
                f"get_file_chunks: map_msg_id is null/empty for file {file_id}; file may have been uploaded incompletely"
            )
            return []

        map_msg_id = row["map_msg_id"]
        map_sender_id = row["map_sender_id"]

        map_data = await self.fetch_map_file(
            client,
            api_id,
            map_msg_id,
            known_sender_id=map_sender_id,
            priority=priority,
            cancel_group=cancel_group,
        )

        file_data = map_data.get(str(file_id))
        if isinstance(file_data, dict) and "c" in file_data:
            chunks = file_data["c"]
            logger.debug(f"get_file_chunks: retrieved {len(chunks)} chunks for file_id={file_id}")
            return chunks

        logger.warning(
            f"get_file_chunks: map_data missing or malformed for file_id={file_id}, returning raw={file_data}"
        )
        return file_data if isinstance(file_data, list) else []

    async def get_files_chunks_batch(
        self,
        client,
        api_id: int,
        file_ids: List[int],
        *,
        priority: Any = None,
        cancel_group: Optional[str] = None,
    ) -> Dict[int, List[List[Any]]]:
        """Batch-fetch chunk lists for multiple file_ids using 100-ID Telegram RPC slices."""
        if not file_ids:
            return {}
        unique_fids = list(dict.fromkeys(file_ids))
        fid_to_map_id: Dict[int, int] = {}
        map_senders: Dict[int, Optional[int]] = {}
        with self.db.locked_connection() as conn:
            cursor = conn.cursor()
            for i in range(0, len(unique_fids), 900):
                batch = unique_fids[i : i + 900]
                placeholders = ",".join("?" for _ in batch)
                cursor.execute(
                    f"SELECT id, map_msg_id, map_sender_id FROM files WHERE id IN ({placeholders})",
                    batch,
                )
                for row in cursor.fetchall():
                    if row["map_msg_id"]:
                        mid = row["map_msg_id"]
                        fid_to_map_id[row["id"]] = mid
                        map_senders[mid] = row["map_sender_id"]

        if not fid_to_map_id:
            return {}

        fetched_maps = await self._fetch_map_files_batch(
            client,
            api_id,
            list(fid_to_map_id.values()),
            evict_cache=False,
            known_senders=map_senders,
            priority=priority,
            cancel_group=cancel_group,
        )
        chunks_by_fid: Dict[int, List[List[Any]]] = {}
        for fid, map_msg_id in fid_to_map_id.items():
            map_data = fetched_maps.get(map_msg_id)
            if isinstance(map_data, dict):
                file_data = map_data.get(str(fid))
                if isinstance(file_data, dict) and "c" in file_data:
                    chunks_by_fid[fid] = file_data["c"]
                elif isinstance(file_data, list):
                    chunks_by_fid[fid] = file_data
        return chunks_by_fid

    # --- Transfer Integration Logic ---

    async def _build_chunk_senders_map(
        self,
        chunks: List[List],
        provided_senders: Optional[Dict[int, int]] = None,
    ) -> Dict[str, int]:
        """Build string-keyed {'<global_msg_id>': <sender_id>} map from upload hints, cache, or probe."""
        senders_map: Dict[str, int] = {}
        missing_by_gid: Dict[int, List[tuple[int, int]]] = defaultdict(list)
        shared_state = getattr(self, "shared_state", None)
        hub = getattr(shared_state, "client_hub", None) if shared_state is not None else None
        sender_cache = getattr(hub, "sender_cache", None) if hub is not None else None
        get_gid = getattr(shared_state, "get_telegram_group_id", None) if shared_state is not None else None

        for entry in chunks or ():
            if not isinstance(entry, (list, tuple)) or len(entry) < 2:
                continue
            try:
                gmid = int(entry[1])
            except (TypeError, ValueError):
                continue
            if gmid <= 0:
                continue
            sid: Optional[int] = None
            if provided_senders:
                raw_sid = provided_senders.get(gmid)
                if isinstance(raw_sid, int) and not isinstance(raw_sid, bool) and raw_sid > 0:
                    sid = raw_sid
            if sid is None and sender_cache is not None and callable(get_gid):
                try:
                    g_idx, raw_id = utils.decode_global_msg_id(gmid)
                    tg_gid = get_gid(g_idx)
                    if tg_gid is not None:
                        cached = sender_cache.get(int(tg_gid), int(raw_id))
                        if cached is not None and isinstance(cached[0], int) and cached[0] > 0:
                            sid = cached[0]
                except Exception:
                    pass
            if sid is not None:
                senders_map[str(gmid)] = sid
            elif hub is not None and callable(getattr(hub, "prefetch_senders", None)) and callable(get_gid):
                try:
                    g_idx, raw_id = utils.decode_global_msg_id(gmid)
                    tg_gid = get_gid(g_idx)
                    if tg_gid is not None:
                        missing_by_gid[int(tg_gid)].append((int(raw_id), gmid))
                except Exception:
                    pass

        for tg_gid, pairs in missing_by_gid.items():
            try:
                raw_ids = [raw_id for raw_id, _ in pairs]
                raw_to_gmid = {raw_id: gmid for raw_id, gmid in pairs}
                found = await hub.prefetch_senders(tg_gid, raw_ids)  # type: ignore[union-attr]
                if isinstance(found, dict):
                    for rid, msg in found.items():
                        if msg is None:
                            continue
                        val = getattr(msg, "sender_id", None)
                        if not (isinstance(val, int) and not isinstance(val, bool) and val > 0):
                            val = getattr(getattr(msg, "from_id", None), "user_id", None)
                        if isinstance(val, int) and not isinstance(val, bool) and val > 0:
                            mapped_gmid = raw_to_gmid.get(int(rid))
                            if mapped_gmid is not None:
                                senders_map[str(mapped_gmid)] = val
            except Exception as exc:
                logger.debug("Chunk sender backfill probe skipped for group=%s: %s", tg_gid, exc)
        return senders_map

    async def process_file_transfer(
        self,
        client,
        api_id: int,
        folder_id: int,
        file_id: int,
        chunks: List[List],
        metadata: Optional[Dict] = None,
        *,
        chunk_senders: Optional[Dict[int, int]] = None,
    ):
        """
        Saves file chunk mapping, optional chunk sender map 's', and metadata to an independent Map File.
        """
        logger.info(
            f"process_file_transfer: file_id={file_id}, target_group_index={self.shared_state.active_group_index}"
        )
        target_gid = self.shared_state.active_telegram_group_id
        assert target_gid is not None
        senders_map = await self._build_chunk_senders_map(chunks, chunk_senders)
        file_entry: Dict[str, Any] = {"c": chunks, "m": metadata or {}}
        if senders_map:
            file_entry["s"] = senders_map
        map_data = {str(file_id): file_entry}
        map_global_msg_id, map_sender_id = await self.save_map_file_with_sender(
            client, target_gid, api_id, map_data
        )
        self.shared_state.current_group_msg_count += 1
        await telegram_comms.check_and_rotate_group_if_needed(self.shared_state)
        await asyncio.to_thread(
            self.file_repo.update_file_map_msg_id,
            file_id,
            map_global_msg_id,
            map_sender_id,
        )

    async def handle_deletion(self, client, group_id: int, api_id: int, deletion_results: List[Dict]):
        """
        Process deletion results from DB. Independent Maps mean we must fetch the map,
        extract chunk and preview IDs, and delete them along with the map itself.
        """
        messages_to_delete = set()
        maps_to_delete_cloud_ids = set()

        for res in deletion_results:
            if not res.get("orphan"):
                continue

            cloud_msg_id = res.get("map_msg_id_to_delete")
            if cloud_msg_id:
                maps_to_delete_cloud_ids.add(cloud_msg_id)
                messages_to_delete.add(cloud_msg_id)

        if maps_to_delete_cloud_ids:
            try:
                fetched_maps = await self._fetch_map_files_batch(
                    client, api_id, list(maps_to_delete_cloud_ids), default_group_id=group_id
                )
                for map_msg_id in maps_to_delete_cloud_ids:
                    map_data = fetched_maps.get(map_msg_id)
                    if not map_data:
                        messages_to_delete.discard(map_msg_id)
                        continue
                    for _file_key, file_info in map_data.items():
                        if isinstance(file_info, dict):
                            if "c" in file_info:
                                # Handle chunk lists (list of lists)
                                for chunk_batch in file_info["c"]:
                                    if isinstance(chunk_batch, list):
                                        if len(chunk_batch) >= 2:
                                            messages_to_delete.add(chunk_batch[1])
                                        elif len(chunk_batch) == 1:
                                            messages_to_delete.add(chunk_batch[0])
                                    else:
                                        messages_to_delete.add(chunk_batch)

                            # Check for preview inside 'm' just in case
                            if "m" in file_info and isinstance(file_info["m"], dict):
                                m_data = file_info["m"]
                                if "p" in m_data and m_data["p"]:
                                    messages_to_delete.add(m_data["p"])

                if messages_to_delete:
                    msgs_by_group = defaultdict(set)
                    for global_msg_id in messages_to_delete:
                        g_idx, raw_id = utils.decode_global_msg_id(global_msg_id)
                        target_gid = (
                            self.shared_state.get_telegram_group_id(g_idx)
                            if hasattr(self, "shared_state") and self.shared_state
                            else group_id
                        )
                        msgs_by_group[target_gid].add(raw_id)

                    total_deleted = 0
                    for target_gid, raw_ids in msgs_by_group.items():
                        raw_list = list(raw_ids)
                        try:
                            total_deleted += await telegram_comms.delete_messages_batched(client, target_gid, raw_list)
                        except Exception as del_err:
                            logger.error(
                                f"Failed deleting batch of {len(raw_list)} cloud messages in group {target_gid}: {del_err}"
                            )
                    logger.info(
                        f"Deleted {len(maps_to_delete_cloud_ids)} map files and {max(0, total_deleted - len(maps_to_delete_cloud_ids))} chunks across target groups."
                    )
            except Exception as e:
                logger.error(f"Failed to delete map files and chunks: {e}", exc_info=True)

    async def update_folder_thumbnails(
        self,
        client,
        group_id: int,
        folder_id: int,
        new_thumbs_map: Dict[int, bytes],
        thumb_manager: Any,
        updated_file_ids: list[int] | None = None,
    ) -> bool:
        """
        Thread-safe method to update thumbs.db for a specific folder.
        Handles download, merge, re-upload, and cleanup of old versions.
        thumbs_db_msg_id in DB is stored as a global_msg_id (bit-packed group_index + raw_msg_id).
        Returns True when the updated package was persisted and uploaded successfully.
        """
        async with self._folder_locks[folder_id]:
            try:
                upload_group_index, target_gid = utils.get_upload_target(getattr(self, "shared_state", None), group_id)

                # 1. Check if DB is loaded; if not, try to download
                if not thumb_manager.has_db(folder_id):
                    with self.db.locked_connection() as conn:
                        cur = conn.cursor()
                        cur.execute("SELECT thumbs_db_msg_id, thumbs_db_hash FROM folders WHERE id = ?", (folder_id,))
                        db_info = cur.fetchone()

                    if db_info and db_info["thumbs_db_msg_id"]:
                        g_idx, old_raw_id = utils.decode_global_msg_id(db_info["thumbs_db_msg_id"])
                        old_target_gid = (
                            self.shared_state.get_telegram_group_id(g_idx) if self.shared_state else target_gid
                        )
                        assert old_target_gid is not None
                        logger.debug(f"Downloading existing thumbs.db for folder {folder_id} before update...")
                        old_db_bytes = await telegram_comms.download_data_as_bytes(
                            client, old_target_gid, [old_raw_id], db_info["thumbs_db_hash"]
                        )
                        if old_db_bytes:
                            await asyncio.to_thread(thumb_manager.load_thumbs_db_from_bytes, folder_id, old_db_bytes)
                        else:
                            # Abort rather than uploading a partial package that drops existing cloud thumbnails.
                            logger.warning(
                                "Aborting thumbs.db update for folder %s: failed to download existing cloud package %s.",
                                folder_id,
                                db_info["thumbs_db_msg_id"],
                            )
                            return False

                logger.debug(f"Updating thumbs.db for folder {folder_id} with {len(new_thumbs_map)} new items.")

                db_bytes = await asyncio.to_thread(thumb_manager.update_thumbs_db, folder_id, new_thumbs_map)
                if not db_bytes:
                    logger.warning("Skipped thumbs.db upload for folder %s: serialized package is empty.", folder_id)
                    return False

                loop = asyncio.get_running_loop()
                db_hash = await loop.run_in_executor(None, cr.hash_bytes, db_bytes)
                assert target_gid is not None
                upload_info = await telegram_comms.upload_data_as_file(client, target_gid, db_bytes, db_hash)
                if not upload_info:
                    logger.warning("Failed to upload thumbs.db package for folder %s.", folder_id)
                    return False

                raw_new_msg_id = upload_info[0][1]
                new_msg_id = utils.encode_global_msg_id(upload_group_index, raw_new_msg_id)

                # 4-6. Read old msg id & update folder/file records atomically under batch_write + WAL
                def _persist_folder_thumbs_meta():
                    with self.db.batch_write():
                        with self.db.transaction() as conn:
                            cur = conn.cursor()
                            cur.execute("SELECT thumbs_db_msg_id FROM folders WHERE id = ?", (folder_id,))
                            row = cur.fetchone()
                            old_id = row["thumbs_db_msg_id"] if row else None

                            self.folder_repo.update_folder_thumbs_info(folder_id, new_msg_id, db_hash)
                            if updated_file_ids is None:
                                self.db._execute_write(
                                    cur,
                                    """
                                    UPDATE files SET thumb_src_folder_id = NULL 
                                    WHERE id IN (SELECT file_id FROM file_folder_map WHERE folder_id = ?)
                                    """,
                                    (folder_id,),
                                    score=1,
                                )
                            else:
                                clean_ids = [int(fid) for fid in dict.fromkeys(updated_file_ids)]
                                for i in range(0, len(clean_ids), 900):
                                    batch = clean_ids[i : i + 900]
                                    ph = ",".join("?" for _ in batch)
                                    self.db._execute_write(
                                        cur,
                                        f"UPDATE files SET thumb_src_folder_id = NULL WHERE id IN ({ph}) AND id IN (SELECT file_id FROM file_folder_map WHERE folder_id = ?)",
                                        tuple(batch) + (folder_id,),
                                        score=1,
                                    )
                            return old_id

                old_msg_id = await asyncio.to_thread(_persist_folder_thumbs_meta)
                if callable(getattr(thumb_manager, "set_folder_thumbs_version", None)):
                    await asyncio.to_thread(thumb_manager.set_folder_thumbs_version, int(folder_id), int(new_msg_id))

                # 7. Delete Old Cloud Message (best-effort cleanup)
                if old_msg_id and old_msg_id != new_msg_id and old_msg_id != 0:
                    try:
                        g_idx, old_del_raw_id = utils.decode_global_msg_id(old_msg_id)
                        old_del_gid = (
                            self.shared_state.get_telegram_group_id(g_idx) if self.shared_state else target_gid
                        )
                        await client.delete_messages(old_del_gid, [old_del_raw_id])
                    except Exception as e:
                        logger.warning(f"Failed to delete old thumbs.db message {old_msg_id}: {e}")
                return True

            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"Error updating thumbs.db for folder {folder_id}: {e}", exc_info=True)
                return False
