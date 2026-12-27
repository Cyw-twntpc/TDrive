import json
import gzip
import zlib
import base64
import logging
import asyncio
import io
import itertools
import re
import time
import sqlite3
from typing import Any, Dict, List, OrderedDict, Optional
from collections import OrderedDict as SysOrderedDict, defaultdict

from core_app.core import utils
from core_app.core import crypto_handler as cr
from core_app.migrations import decrypt_with_migrations
from core_app.infrastructure.telegram import telegram_comms
from core_app.infrastructure.database.main_db.database import DatabaseConnection
from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository
from core_app.infrastructure.database.main_db.repositories.folder_repository import FolderRepository
from core_app.infrastructure.database.main_db.repositories.trash_repository import TrashRepository
# Avoid circular import if SharedState is only for typing
from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from core_app.core.shared_state import SharedState

logger = logging.getLogger(__name__)

class MetadataManager:
    """
    Manages the lifecycle of the in-memory database and Cloud Map Files.
    Acts as a high-level facade for DB operations involving cloud data.
    """

    _map_rr_counter = itertools.count()
    
    def __init__(self, db_handler: DatabaseConnection, shared_state: 'SharedState'):
        self.db = db_handler
        self.shared_state = shared_state
        self.folder_repo = FolderRepository(self.db)
        self.file_repo = FileRepository(self.db)
        self.trash_repo = TrashRepository(self.db)
        # LRU Cache for Map Files: { msg_id: { "file_id": [chunks...] } }
        self._map_cache: OrderedDict[int, Dict] = SysOrderedDict()
        self._cache_size = 20
        self._lock = asyncio.Lock()
        self._sync_pending = False
        # Optional local encrypted map/sender cache wired after construction.
        self._preview_cache = None
        
        # Folder-level locks for map file updates
        self._folder_locks: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._last_snapshot_msg_id: Optional[int] = None
        self._last_snapshot_group_id: Optional[int] = None
        self._clutter_cleaned = False
        
        # Setup SyncManager callback
        # SyncManager is initialized in DatabaseConnection
        if hasattr(self.db, 'sync_manager'):
             self.db.sync_manager.set_callback(self._trigger_background_sync, self.shared_state.loop)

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
        self._last_snapshot_msg_id = None
        self._last_snapshot_group_id = None
        self._clutter_cleaned = False
        self._sync_pending = False

    async def _trigger_background_sync(self) -> bool | None:
        """Callback for SyncManager to trigger DB upload, coalescing concurrent triggers."""
        if not self.shared_state.is_logged_in or not self.shared_state.client:
            logger.debug("Skipping background sync: Not logged in.")
            return None

        if utils.is_client_disconnected(self.shared_state.client):
            logger.info("Deferring background DB sync: Telegram client is disconnected.")
            return None

        if self._lock.locked():
            self._sync_pending = True
            logger.debug("Coalescing background sync: previous sync already in progress.")
            return None

        try:
            while True:
                self._sync_pending = False
                gid = self.shared_state.group_id
                aid = self.shared_state.api_id
                if gid is None or aid is None:
                    return False
                if utils.is_client_disconnected(self.shared_state.client):
                    logger.info("Deferring background DB sync: Telegram client disconnected.")
                    return None
                logger.debug("Executing adaptive background sync...")
                ok = await self.sync_db_to_cloud(
                    self.shared_state.client,
                    gid,
                    aid
                )
                if ok is False:
                    if utils.is_client_disconnected(self.shared_state.client):
                        return None
                    return False
                if not self._sync_pending:
                    break
            return True
        except Exception as e:
            logger.error(f"Background sync failed: {e}")
            return False

    # --- Database Snapshot Management ---

    async def initialize_db(self, client, group_id: int | list[int] | None = None, api_id: int | None = None) -> bool:
        """Download and restore the latest DB snapshot across storage groups, then replay pending ops."""
        try:
            if api_id is None and hasattr(self, 'shared_state') and self.shared_state:
                api_id = getattr(self.shared_state, 'api_id', None)

            unique_group_ids = await self._collect_storage_group_ids(group_id)
            logger.info(f"Searching {len(unique_group_ids)} unique storage groups for DB snapshot")

            snapshot_msg, selected_group_id = await self._find_latest_snapshot_message(client, unique_group_ids)
            conn = self.db._get_conn()

            if snapshot_msg:
                restored = await self._restore_db_from_snapshot(snapshot_msg, selected_group_id, api_id, conn)
                if not restored:
                    return False
            else:
                logger.info("No remote DB snapshot found. Starting with fresh in-memory DB.")

            await asyncio.to_thread(self._replay_pending_transactions, conn)
            return True
        except Exception as e:
            logger.error(f"Error initializing DB: {e}", exc_info=True)
            return False

    def _record_group_mapping(self, idx: Any, tg_id: int) -> None:
        """Persist storage group index -> Telegram chat ID mapping into shared_state."""
        if hasattr(self, 'shared_state') and self.shared_state:
            if not hasattr(self.shared_state, 'group_id_map') or self.shared_state.group_id_map is None:
                self.shared_state.group_id_map = {}
            self.shared_state.group_id_map[idx] = tg_id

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

        existing_map = getattr(self.shared_state, 'group_id_map', None) if hasattr(self, 'shared_state') and self.shared_state else None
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

        if hasattr(self, 'shared_state') and self.shared_state and self.shared_state.group_id:
            group_ids_to_search.append(self.shared_state.group_id)

        unique_group_ids: list[int] = []
        for gid in group_ids_to_search:
            if gid not in unique_group_ids:
                unique_group_ids.append(gid)
        return unique_group_ids

    async def _find_latest_snapshot_message(self, client, group_ids: list[int]):
        """Scan candidate storage groups for #tdrive_db_snapshot messages and pick the newest."""
        def _extract_msg_date(msg) -> float:
            d = getattr(msg, 'date', None)
            if d is None:
                return 0.0
            if hasattr(d, 'timestamp'):
                return d.timestamp()
            try:
                return float(d)
            except (ValueError, TypeError):
                return 0.0

        scan_results = await asyncio.gather(
            *(self._find_snapshot_in_group(client, gid) for gid in group_ids),
            return_exceptions=True,
        )
        candidate_snapshots = [
            (res, gid)
            for gid, res in zip(group_ids, scan_results)
            if res and not isinstance(res, Exception)
        ]

        if not candidate_snapshots:
            return None, None
        snapshot_msg, selected_group_id = max(candidate_snapshots, key=lambda pair: _extract_msg_date(pair[0]))
        logger.info(f"Selected snapshot from group {selected_group_id} (latest date)")
        return snapshot_msg, selected_group_id

    async def _find_snapshot_in_group(self, client, gid: int):
        """Locate the most recent #tdrive_db_snapshot message within a single storage group."""
        try:
            iter_res = client.iter_messages(gid, limit=50)
            if hasattr(iter_res, '__aiter__'):
                async for message in iter_res:
                    if message and getattr(message, 'text', None) and '#tdrive_db_snapshot' in str(message.text):
                        return message
            elif isinstance(iter_res, (list, tuple)):
                for message in iter_res:
                    if message and getattr(message, 'text', None) and '#tdrive_db_snapshot' in str(message.text):
                        return message
        except Exception as iter_err:
            logger.debug(f"iter_messages failed for group {gid}: {iter_err}")

        try:
            get_msg_res = client.get_messages(gid, limit=1, search='#tdrive_db_snapshot')
            messages = await get_msg_res if (asyncio.iscoroutine(get_msg_res) or hasattr(get_msg_res, '__await__')) else get_msg_res
            if isinstance(messages, (list, tuple)) and len(messages) > 0 and messages[0]:
                return messages[0]
        except Exception as search_err:
            logger.debug(f"get_messages search failed for group {gid}: {search_err}")
        return None

    async def _restore_db_from_snapshot(self, snapshot_msg, selected_group_id: int, api_id: int | None, conn) -> bool:
        """Download, decrypt, and import SQL statements from a Telegram DB snapshot message."""
        logger.info(f"Found DB snapshot (ID: {snapshot_msg.id}). Downloading...")

        dl_res = snapshot_msg.download_media(file=bytes) if hasattr(snapshot_msg, 'download_media') else None
        if dl_res is not None:
            encrypted_bytes = await dl_res if (asyncio.iscoroutine(dl_res) or hasattr(dl_res, '__await__')) else dl_res
        else:
            encrypted_bytes = None

        if not encrypted_bytes:
            logger.error("Snapshot download failed (empty).")
            return False

        key = cr.generate_key_from_api_id(str(api_id))
        def _decrypt_and_restore():
            decrypted_gzip = decrypt_with_migrations(encrypted_bytes, key, "cloud_db", str(api_id))
            raw_bytes = gzip.decompress(decrypted_gzip)
            if raw_bytes.startswith(b"SQLite format 3\x00"):
                temp_conn = sqlite3.connect(":memory:")
                try:
                    temp_conn.deserialize(raw_bytes)
                    with self.db._db_lock:
                        conn.execute("PRAGMA foreign_keys = OFF")
                        try:
                            temp_conn.backup(conn)
                            self.db._create_tables()
                            self.db._seed_default_data()
                            self.db._create_triggers()
                            self.db.rebuild_search_index()
                        finally:
                            conn.execute("PRAGMA foreign_keys = ON")
                finally:
                    temp_conn.close()
            else:
                sql_dump = raw_bytes.decode('utf-8')
                self._apply_snapshot_sql(conn, sql_dump)

        try:
            await asyncio.to_thread(_decrypt_and_restore)
        except Exception as e:
            logger.error(f"Failed to decrypt/restore snapshot: {e}", exc_info=True)
            self._last_snapshot_msg_id = None
            self._last_snapshot_group_id = None
            with self.db._db_lock:
                self.db._init_db()
            return False

        self._last_snapshot_msg_id = snapshot_msg.id
        self._last_snapshot_group_id = selected_group_id
        return True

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

    def _apply_snapshot_sql(self, conn, sql_dump: str) -> None:
        """Reset schema and replay INSERT statements into allowed core tables from decrypted dump."""
        allowed_tables = {'folders', 'files', 'file_folder_map', 'trash_metadata', 'worker_bots', 'storage_groups'}
        with self.db._db_lock:
            try:
                conn.execute("PRAGMA foreign_keys = OFF")
                cursor = conn.cursor()
                for obj_type in ("trigger", "view"):
                    cursor.execute(f"SELECT name FROM sqlite_master WHERE type='{obj_type}'")
                    for row in cursor.fetchall():
                        cursor.execute(f"DROP {obj_type.upper()} IF EXISTS {row[0]}")
                cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")
                for table in cursor.fetchall():
                    cursor.execute(f"DROP TABLE IF EXISTS {table[0]}")

                self.db._create_tables()

                statements: list[str] = []
                current_stmt: list[str] = []
                for line in sql_dump.replace('\r\n', '\n').split('\n'):
                    if not line.strip() and not current_stmt:
                        continue
                    current_stmt.append(line)
                    stmt_str = '\n'.join(current_stmt)
                    if sqlite3.complete_statement(stmt_str):
                        statements.append(stmt_str)
                        current_stmt = []

                for statement in statements:
                    stmt = statement.strip()
                    if stmt.upper().startswith("INSERT INTO"):
                        try:
                            parts = stmt.split()
                            if len(parts) > 2:
                                table_name = parts[2].split('(')[0].strip('"').strip("'").lower()
                                if table_name in allowed_tables:
                                    self._execute_snapshot_insert(conn, table_name, stmt)
                        except Exception as e:
                            logger.warning(f"Skipping problematic INSERT: {e}")

                self.db._seed_default_data()
                self.db._create_triggers()
                self.db.rebuild_search_index()
                logger.info("Database successfully restored from snapshot.")
            except Exception as restore_err:
                logger.error(f"SQL execution failed during restoration: {restore_err}", exc_info=True)
                self.db._init_db()
                raise
            finally:
                try:
                    conn.execute("PRAGMA foreign_keys = ON")
                except sqlite3.Error:
                    pass

    def _replay_pending_transactions(self, conn) -> None:
        """Replay pending WAL operations, quarantine corrupt logs, and flag SyncManager if records replayed."""
        if not hasattr(self.db, 'transaction_logger'):
            return
        txn_logger = self.db.transaction_logger
        try:
            with self.db._db_lock:
                txn_logger.replay(conn)
            if getattr(txn_logger, 'last_replay_count', 0) > 0 and getattr(self.db, 'sync_manager', None):
                self.db.sync_manager.add_change(1)
            if getattr(txn_logger, 'last_replay_had_corruption', False) and hasattr(txn_logger, 'quarantine_corrupt_logs'):
                txn_logger.quarantine_corrupt_logs()
        except Exception as log_err:
            logger.error(f"Transaction log replay failed: {log_err}")
            if "malformed" in str(log_err) or "corrupt" in str(log_err):
                logger.warning("Quarantining corrupt transaction log files.")
                if hasattr(txn_logger, 'quarantine_corrupt_logs'):
                    txn_logger.quarantine_corrupt_logs()
                else:
                    txn_logger.clear()

    async def sync_db_to_cloud(self, client, group_id: int, api_id: int) -> bool:
        """
        Dumps in-memory DB, compresses, encrypts, and uploads.
        Drains any coalesced _sync_pending flag before releasing the lock.
        Returns True on successful upload, False on integrity failure or upload error.
        """
        if utils.is_client_disconnected(client):
            logger.warning("Skipping DB cloud sync: Telegram client is disconnected.")
            return False

        async with self._lock:
            try:
                sync_mgr = getattr(self.db, 'sync_manager', None)

                while True:
                    self._sync_pending = False
                    if utils.is_client_disconnected(client):
                        logger.warning("Skipping DB cloud sync: Telegram client is disconnected.")
                        return False
                    sync_seq = getattr(sync_mgr, '_change_seq', None) if sync_mgr is not None else None

                    def _dump_and_encrypt():
                        # 0. Pre-Sync Integrity Check inside worker thread
                        if hasattr(self.db, 'run_integrity_check') and not self.db.run_integrity_check():
                            return None

                        temp_conn = sqlite3.connect(":memory:")
                        try:
                            with self.db._db_lock:
                                if getattr(self.db, '_connection', None) is None:
                                    return None
                                conn = self.db._get_conn()
                                epoch_row = conn.execute("PRAGMA user_version").fetchone()
                                next_epoch = (int(epoch_row[0]) if epoch_row else 0) + 1
                                conn.execute(f"PRAGMA user_version = {next_epoch}")
                                if conn.in_transaction:
                                    conn.commit()
                                if hasattr(self.db, 'transaction_logger'):
                                    self.db.transaction_logger.rotate(epoch=next_epoch)
                                conn.backup(temp_conn)

                            # Strip FTS5 shadow tables/triggers and VACUUM outside _db_lock to shrink snapshot ~65%
                            for trig in ('folders_ai', 'folders_ad', 'folders_au', 'files_ai', 'files_ad', 'files_au'):
                                temp_conn.execute(f"DROP TRIGGER IF EXISTS {trig}")
                            temp_conn.execute("DROP TABLE IF EXISTS search_index")
                            temp_conn.execute("VACUUM")
                            raw_db_bytes = temp_conn.serialize()
                        finally:
                            temp_conn.close()

                        compressed_data = gzip.compress(raw_db_bytes, compresslevel=3)
                        key = cr.generate_key_from_api_id(str(api_id))
                        return cr.encrypt(compressed_data, key)

                    loop = asyncio.get_running_loop()
                    encrypted_data = await loop.run_in_executor(None, _dump_and_encrypt)
                    if encrypted_data is None:
                        logger.error("DB integrity check failed. Aborting cloud sync.")
                        return False

                    # 4. Upload
                    caption = "#tdrive_db_snapshot"
                    timestamp = int(time.time())
                    file_obj = io.BytesIO(encrypted_data)
                    file_obj.name = f"tdrive_snapshot_{timestamp}.bin"

                    msg = await client.send_file(group_id, file=file_obj, caption=caption)
                    logger.info(f"Database snapshot uploaded (Msg ID: {msg.id}).")

                    # 5. Clear Log: Remove the backed-up log since it's now in cloud
                    if hasattr(self.db, 'transaction_logger'):
                        await asyncio.to_thread(self.db.transaction_logger.clear)
                    if sync_mgr is not None and hasattr(sync_mgr, 'mark_synced'):
                        sync_mgr.mark_synced(sync_seq)

                    # Cleanup old snapshots reliably using in-memory tracker across storage groups
                    try:
                        prev_group_id = self._last_snapshot_group_id or group_id
                        if self._last_snapshot_msg_id and (prev_group_id != group_id or self._last_snapshot_msg_id != msg.id):
                            await client.delete_messages(prev_group_id, [self._last_snapshot_msg_id])
                        self._last_snapshot_msg_id = msg.id
                        self._last_snapshot_group_id = group_id

                        if not self._clutter_cleaned:
                            self._clutter_cleaned = True
                            old_msgs = await client.get_messages(group_id, limit=10, search='#tdrive_db_snapshot')
                            ids_to_del = [m.id for m in (old_msgs or []) if m.id != msg.id]
                            if ids_to_del:
                                await client.delete_messages(group_id, ids_to_del)
                    except Exception:
                        logger.warning("Failed to clean up old database snapshots.", exc_info=True)

                    if not getattr(self, '_sync_pending', False):
                        break
                return True

            except ConnectionError as e:
                if utils.is_client_disconnected(client) or "cannot send requests while disconnected" in str(e).lower():
                    logger.warning("Deferred DB cloud sync: Telegram client disconnected (%s).", e)
                else:
                    logger.error(f"Failed to sync DB to cloud: {e}", exc_info=True)
                return False
            except Exception as e:
                logger.error(f"Failed to sync DB to cloud: {e}", exc_info=True)
                return False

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
            json_data = json.loads(zlib.decompress(decrypted).decode('utf-8'))
        else:
            decrypted = decrypt_with_migrations(raw_payload, key, "cloud_db", *key_args)
            decompressed = gzip.decompress(decrypted)
            json_data = json.loads(decompressed.decode('utf-8'))

        if not isinstance(json_data, dict):
            raise ValueError(f"Invalid map file format for {map_msg_id}: expected dict, got {type(json_data)}")
        return json_data

    async def _decode_map_message(self, msg, key: bytes, map_msg_id: int, api_id: Any = None) -> Dict:
        """Decode an inline TDM text message or media map message off the event loop."""
        if getattr(msg, 'text', None) and str(msg.text).startswith("TDM:"):
            encoded_data = msg.text[4:]
            return await asyncio.to_thread(
                self._decode_map_bytes_sync, encoded_data, True, key, map_msg_id, api_id
            )
        enc_data = await msg.download_media(file=bytes)
        return await asyncio.to_thread(
            self._decode_map_bytes_sync, enc_data, False, key, map_msg_id, api_id
        )

    async def fetch_map_file(self, client, api_id: int, map_msg_id: int) -> Dict:
        if map_msg_id in self._map_cache:
            self._map_cache.move_to_end(map_msg_id)
            cached = self._map_cache[map_msg_id]
            return cached

        preview_cache = self._get_preview_cache()
        if preview_cache is not None:
            try:
                persisted = await asyncio.to_thread(
                    preview_cache.get_chunk_map, int(map_msg_id), api_id
                )
                if (
                    isinstance(persisted, tuple)
                    and len(persisted) == 2
                    and isinstance(persisted[0], dict)
                ):
                    local_map_data = persisted[0]
                    if len(self._map_cache) >= self._cache_size:
                        self._map_cache.popitem(last=False)
                    self._map_cache[map_msg_id] = local_map_data
                    return local_map_data
            except Exception as cache_exc:
                logger.debug("Local chunk map cache lookup skipped for %s: %s", map_msg_id, cache_exc)

        try:
            g_idx, raw_map_msg_id = utils.decode_global_msg_id(map_msg_id)
            logger.debug(f"fetch_map_file: decoded global_id={map_msg_id} -> group={g_idx}, raw={raw_map_msg_id}")
            target_gid = self.shared_state.get_telegram_group_id(g_idx)

            msgs = await client.get_messages(target_gid, ids=[raw_map_msg_id])
            if not msgs or not msgs[0]:
                logger.warning(f"fetch_map_file: no messages returned for map_msg_id={map_msg_id} (raw={raw_map_msg_id}, group={target_gid})")
                return {}
            
            key = cr.generate_key_from_api_id(str(api_id))
            json_data = await self._decode_map_message(msgs[0], key, map_msg_id, api_id=api_id)

            # Cache it
            if len(self._map_cache) >= self._cache_size:
                self._map_cache.popitem(last=False)
            self._map_cache[map_msg_id] = json_data

            if preview_cache is not None:
                try:
                    await asyncio.to_thread(
                        preview_cache.put_chunk_map, int(map_msg_id), api_id, json_data
                    )
                except Exception as cache_exc:
                    logger.debug("Local chunk map cache write skipped for %s: %s", map_msg_id, cache_exc)

            return json_data
        except Exception as e:
            logger.error(f"Failed to fetch map file {map_msg_id}: {e}")
            return {}

    async def _fetch_maps_individually(self, client, api_id: int, map_msg_ids: List[int], results: Dict[int, Dict]) -> None:
        """Fetch map payloads one by one via fetch_map_file and evict them from cache."""
        for mid in map_msg_ids:
            try:
                results[mid] = await self.fetch_map_file(client, api_id, mid)
            except Exception as e:
                logger.error(f"Failed to fetch map {mid} during deletion: {e}")
            finally:
                self._map_cache.pop(mid, None)

    async def _fetch_group_map_batch(
        self, client, api_id: int, target_gid: int, pairs: List[tuple[int, int]],
        key: bytes, results: Dict[int, Dict], legacy_downloads: List[tuple[int, Any]]
    ) -> None:
        """Fetch up to 100 map messages from one Telegram group and queue media map downloads."""
        raw_to_global = {raw_id: gid for raw_id, gid in pairs}
        raw_ids = [raw_id for raw_id, _ in pairs]
        try:
            msgs = await client.get_messages(target_gid, ids=raw_ids)
        except Exception as e:
            logger.error(f"Batch get_messages failed for group {target_gid}: {e}")
            return

        if not isinstance(msgs, (list, tuple)):
            await self._fetch_maps_individually(client, api_id, [gid for _, gid in pairs], results)
            return

        for idx, msg in enumerate(msgs):
            if msg is None:
                continue
            msg_id_val = getattr(msg, 'id', None)
            if isinstance(msg_id_val, int) and msg_id_val in raw_to_global:
                global_msg_id = raw_to_global[msg_id_val]
            elif idx < len(pairs):
                global_msg_id = pairs[idx][1]
            else:
                continue

            if getattr(msg, 'text', None) and str(msg.text).startswith("TDM:"):
                try:
                    results[global_msg_id] = await self._decode_map_message(
                        msg, key, global_msg_id, api_id=api_id
                    )
                except Exception as e:
                    logger.error(f"Failed to decode map {global_msg_id} during deletion: {e}")
            else:
                legacy_downloads.append((global_msg_id, msg))

    async def _fetch_map_files_batch(
        self, client, api_id: int, map_msg_ids: List[int], default_group_id: Optional[int] = None, evict_cache: bool = True
    ) -> Dict[int, Dict]:
        """Fetch map payloads in batched 100-ID Telegram RPCs, optionally keeping them cached."""
        results: Dict[int, Dict] = {}
        unique_ids = list(dict.fromkeys(map_msg_ids))
        if getattr(self.fetch_map_file, "__func__", None) is not MetadataManager.fetch_map_file:
            await self._fetch_maps_individually(client, api_id, unique_ids, results)
            return results

        uncached_ids = [mid for mid in unique_ids if mid not in self._map_cache]
        for mid in unique_ids:
            if mid in self._map_cache:
                if evict_cache:
                    results[mid] = self._map_cache.pop(mid)
                else:
                    self._map_cache.move_to_end(mid)
                    results[mid] = self._map_cache[mid]

        if not uncached_ids:
            return results
        if len(uncached_ids) == 1:
            await self._fetch_maps_individually(client, api_id, uncached_ids, results)
            if evict_cache:
                self._map_cache.pop(uncached_ids[0], None)
            return results

        key = cr.generate_key_from_api_id(str(api_id))
        by_group: Dict[Any, List[tuple[int, int]]] = defaultdict(list)
        for global_msg_id in uncached_ids:
            g_idx, raw_id = utils.decode_global_msg_id(global_msg_id)
            target_gid = (
                self.shared_state.get_telegram_group_id(g_idx)
                if hasattr(self, 'shared_state') and self.shared_state
                else default_group_id
            )
            by_group[target_gid].append((raw_id, global_msg_id))

        legacy_downloads: List[tuple[int, Any]] = []
        for target_gid, pairs in by_group.items():
            for i in range(0, len(pairs), 100):
                await self._fetch_group_map_batch(
                    client, api_id, target_gid, pairs[i:i + 100], key, results, legacy_downloads
                )

        if legacy_downloads:
            sem = asyncio.Semaphore(5)

            async def _download_legacy(gid: int, message):
                async with sem:
                    try:
                        results[gid] = await self._decode_map_message(
                            message, key, gid, api_id=api_id
                        )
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
        json_str = json.dumps(map_data, separators=(',', ':'))
        json_bytes = json_str.encode('utf-8')
        compressed = zlib.compress(json_bytes)
        key = cr.generate_key_from_api_id(str(api_id))
        encrypted = cr.encrypt(compressed, key)
        b64_encoded = base64.b64encode(encrypted).decode('utf-8')
        text_payload = f"TDM:{b64_encoded}"
        if len(text_payload) < 4000:
            return text_payload, None
        legacy_compressed = gzip.compress(json_bytes)
        legacy_encrypted = cr.encrypt(legacy_compressed, key)
        return text_payload, legacy_encrypted

    async def save_map_file(self, client, group_id: int, api_id: int, map_data: Dict) -> int:
        """
        Compresses, Encrypts (API_ID Key), Uploads Map. Returns bit-packed global_msg_id.
        """
        try:
            text_payload, legacy_encrypted = await asyncio.to_thread(
                self._encode_map_payload_sync, map_data, api_id
            )

            available_bots = [
                b for b in (getattr(self.shared_state, 'clients_pool', None) or [])
                if b and b.is_connected()
            ] if hasattr(self, 'shared_state') and self.shared_state else []
            send_client = (
                available_bots[next(MetadataManager._map_rr_counter) % len(available_bots)]
                if available_bots else client
            )
            
            # Snapshot group index BEFORE sending to prevent rotation races mid-upload
            active_g_idx = 1
            if hasattr(self, 'shared_state') and self.shared_state:
                group_map = getattr(self.shared_state, 'group_id_map', None) or {}
                matched_idx = next((idx for idx, gid in group_map.items() if gid == group_id), None)
                active_g_idx = matched_idx if matched_idx is not None else getattr(self.shared_state, 'active_group_index', 1)

            if legacy_encrypted is None:
                msg = await send_client.send_message(group_id, text_payload)
            else:
                f = io.BytesIO(legacy_encrypted)
                f.name = "map.bin"
                msg = await send_client.send_file(group_id, file=f, force_document=True)

            global_msg_id = utils.encode_global_msg_id(active_g_idx, msg.id)
            logger.debug(f"save_map_file: encoded group_index={active_g_idx}, raw_msg_id={msg.id} -> global={global_msg_id}")

            # Cache the result immediately
            if len(self._map_cache) >= self._cache_size:
                self._map_cache.popitem(last=False)
            self._map_cache[global_msg_id] = map_data

            preview_cache = self._get_preview_cache()
            if preview_cache is not None:
                try:
                    await asyncio.to_thread(
                        preview_cache.put_chunk_map, int(global_msg_id), api_id, map_data
                    )
                except Exception as cache_exc:
                    logger.debug(
                        "Local chunk map cache write skipped for %s: %s", global_msg_id, cache_exc
                    )
            
            return global_msg_id
        except Exception as e:
            logger.error(f"Failed to save map file: {e}")
            raise

    def get_file_map_msg_id(self, file_id: int) -> Optional[int]:
        """Return the cloud map message ID stored for a file ID, or None when unavailable."""
        try:
            with self.db.locked_connection() as conn:
                row = conn.execute(
                    "SELECT map_msg_id FROM files WHERE id = ?", (int(file_id),)
                ).fetchone()
            if row and row["map_msg_id"]:
                return int(row["map_msg_id"])
        except (sqlite3.Error, TypeError, ValueError) as exc:
            logger.debug("get_file_map_msg_id lookup failed for file_id=%s: %s", file_id, exc)
        return None

    async def get_file_chunks(self, client, api_id: int, file_id: int) -> List[List[Any]]:
        """
        Retrieves chunk list for a specific file from its Map.
        """
        with self.db.locked_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT map_msg_id 
                FROM files 
                WHERE id = ?
            """, (file_id,))
            row = cursor.fetchone()

        if not row or not row['map_msg_id']:
            logger.warning(f"get_file_chunks: map_msg_id is null/empty for file {file_id}; file may have been uploaded incompletely")
            return []

        map_msg_id = row['map_msg_id']

        map_data = await self.fetch_map_file(client, api_id, map_msg_id)

        file_data = map_data.get(str(file_id))
        if isinstance(file_data, dict) and 'c' in file_data:
            chunks = file_data['c']
            logger.debug(f"get_file_chunks: retrieved {len(chunks)} chunks for file_id={file_id}")
            return chunks

        logger.warning(f"get_file_chunks: map_data missing or malformed for file_id={file_id}, returning raw={file_data}")
        return file_data if isinstance(file_data, list) else []

    async def get_files_chunks_batch(self, client, api_id: int, file_ids: List[int]) -> Dict[int, List[List[Any]]]:
        """Batch-fetch chunk lists for multiple file_ids using 100-ID Telegram RPC slices."""
        if not file_ids:
            return {}
        unique_fids = list(dict.fromkeys(file_ids))
        fid_to_map_id: Dict[int, int] = {}
        with self.db.locked_connection() as conn:
            cursor = conn.cursor()
            for i in range(0, len(unique_fids), 900):
                batch = unique_fids[i:i + 900]
                placeholders = ",".join("?" for _ in batch)
                cursor.execute(f"SELECT id, map_msg_id FROM files WHERE id IN ({placeholders})", batch)
                for row in cursor.fetchall():
                    if row['map_msg_id']:
                        fid_to_map_id[row['id']] = row['map_msg_id']

        if not fid_to_map_id:
            return {}

        fetched_maps = await self._fetch_map_files_batch(
            client, api_id, list(fid_to_map_id.values()), evict_cache=False
        )
        chunks_by_fid: Dict[int, List[List[Any]]] = {}
        for fid, map_msg_id in fid_to_map_id.items():
            map_data = fetched_maps.get(map_msg_id)
            if isinstance(map_data, dict):
                file_data = map_data.get(str(fid))
                if isinstance(file_data, dict) and 'c' in file_data:
                    chunks_by_fid[fid] = file_data['c']
                elif isinstance(file_data, list):
                    chunks_by_fid[fid] = file_data
        return chunks_by_fid

    # --- Transfer Integration Logic ---



    async def process_file_transfer(self, client, api_id: int,
                                    folder_id: int, file_id: int, chunks: List[List], metadata: Optional[Dict] = None):
        """
        Saves file chunk mapping and metadata to an independent Map File.
        """
        logger.info(f"process_file_transfer: file_id={file_id}, target_group_index={self.shared_state.active_group_index}")
        target_gid = self.shared_state.active_telegram_group_id
        assert target_gid is not None
        map_data = {str(file_id): {'c': chunks, 'm': metadata or {}}}
        map_global_msg_id = await self.save_map_file(client, target_gid, api_id, map_data)
        self.shared_state.current_group_msg_count += 1
        await telegram_comms.check_and_rotate_group_if_needed(self.shared_state)
        await asyncio.to_thread(self.file_repo.update_file_map_msg_id, file_id, map_global_msg_id)

    async def handle_deletion(self, client, group_id: int, api_id: int, deletion_results: List[Dict]):
        """
        Process deletion results from DB. Independent Maps mean we must fetch the map, 
        extract chunk and preview IDs, and delete them along with the map itself.
        """
        messages_to_delete = set()
        maps_to_delete_cloud_ids = set()
        
        for res in deletion_results:
            if not res.get('orphan'): continue
            
            cloud_msg_id = res.get('map_msg_id_to_delete')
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
                            if 'c' in file_info:
                                # Handle chunk lists (list of lists)
                                for chunk_batch in file_info['c']:
                                    if isinstance(chunk_batch, list):
                                        if len(chunk_batch) >= 2:
                                            messages_to_delete.add(chunk_batch[1])
                                        elif len(chunk_batch) == 1:
                                            messages_to_delete.add(chunk_batch[0])
                                    else:
                                        messages_to_delete.add(chunk_batch)
                                        
                            # Check for preview inside 'm' just in case
                            if 'm' in file_info and isinstance(file_info['m'], dict):
                                m_data = file_info['m']
                                if 'p' in m_data and m_data['p']:
                                    messages_to_delete.add(m_data['p'])

                if messages_to_delete:
                    msgs_by_group = defaultdict(set)
                    for global_msg_id in messages_to_delete:
                        g_idx, raw_id = utils.decode_global_msg_id(global_msg_id)
                        target_gid = self.shared_state.get_telegram_group_id(g_idx) if hasattr(self, 'shared_state') and self.shared_state else group_id
                        msgs_by_group[target_gid].add(raw_id)

                    total_deleted = 0
                    for target_gid, raw_ids in msgs_by_group.items():
                        raw_list = list(raw_ids)
                        try:
                            total_deleted += await telegram_comms.delete_messages_batched(client, target_gid, raw_list)
                        except Exception as del_err:
                            logger.error(f"Failed deleting batch of {len(raw_list)} cloud messages in group {target_gid}: {del_err}")
                    logger.info(f"Deleted {len(maps_to_delete_cloud_ids)} map files and {max(0, total_deleted - len(maps_to_delete_cloud_ids))} chunks across target groups.")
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
                upload_group_index, target_gid = utils.get_upload_target(
                    getattr(self, 'shared_state', None), group_id
                )

                # 1. Check if DB is loaded; if not, try to download
                if not thumb_manager.has_db(folder_id):
                    with self.db.locked_connection() as conn:
                        cur = conn.cursor()
                        cur.execute("SELECT thumbs_db_msg_id, thumbs_db_hash FROM folders WHERE id = ?", (folder_id,))
                        db_info = cur.fetchone()
                    
                    if db_info and db_info['thumbs_db_msg_id']:
                        g_idx, old_raw_id = utils.decode_global_msg_id(db_info['thumbs_db_msg_id'])
                        old_target_gid = self.shared_state.get_telegram_group_id(g_idx) if self.shared_state else target_gid
                        assert old_target_gid is not None
                        logger.debug(f"Downloading existing thumbs.db for folder {folder_id} before update...")
                        old_db_bytes = await telegram_comms.download_data_as_bytes(
                            client, old_target_gid, [old_raw_id], db_info['thumbs_db_hash']
                        )
                        if old_db_bytes:
                            await asyncio.to_thread(thumb_manager.load_thumbs_db_from_bytes, folder_id, old_db_bytes)
                        else:
                            # Abort rather than uploading a partial package that drops existing cloud thumbnails.
                            logger.warning(
                                "Aborting thumbs.db update for folder %s: failed to download existing cloud package %s.",
                                folder_id,
                                db_info['thumbs_db_msg_id'],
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
                upload_info = await telegram_comms.upload_data_as_file(
                    client, target_gid, db_bytes, db_hash
                )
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
                            old_id = row['thumbs_db_msg_id'] if row else None

                            self.folder_repo.update_folder_thumbs_info(folder_id, new_msg_id, db_hash)
                            if updated_file_ids is None:
                                self.db._execute_write(
                                    cur,
                                    '''
                                    UPDATE files SET thumb_src_folder_id = NULL 
                                    WHERE id IN (SELECT file_id FROM file_folder_map WHERE folder_id = ?)
                                    ''',
                                    (folder_id,),
                                    score=1,
                                )
                            else:
                                clean_ids = [int(fid) for fid in dict.fromkeys(updated_file_ids)]
                                for i in range(0, len(clean_ids), 900):
                                    batch = clean_ids[i:i + 900]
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
                    await asyncio.to_thread(
                        thumb_manager.set_folder_thumbs_version, int(folder_id), int(new_msg_id)
                    )

                # 7. Delete Old Cloud Message (best-effort cleanup)
                if old_msg_id and old_msg_id != new_msg_id and old_msg_id != 0:
                    try:
                        g_idx, old_del_raw_id = utils.decode_global_msg_id(old_msg_id)
                        old_del_gid = self.shared_state.get_telegram_group_id(g_idx) if self.shared_state else target_gid
                        await client.delete_messages(old_del_gid, [old_del_raw_id])
                    except Exception as e:
                        logger.warning(f"Failed to delete old thumbs.db message {old_msg_id}: {e}")
                return True

            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"Error updating thumbs.db for folder {folder_id}: {e}", exc_info=True)
                return False