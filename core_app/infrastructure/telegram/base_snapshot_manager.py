"""Shared cloud snapshot sync base class for encrypted in-memory SQLite databases."""

import asyncio
import gzip
import io
import logging
import sqlite3
import time
from typing import Any, Optional, TYPE_CHECKING

from core_app.core import crypto_handler as cr
from core_app.core import utils
from core_app.infrastructure.telegram import telegram_comms
from core_app.migrations import decrypt_with_migrations

if TYPE_CHECKING:
    from core_app.core.shared_state import SharedState


class BaseCloudSnapshotManager:
    """Manages encrypted cloud snapshot discovery, restore, WAL replay, and upload."""

    SNAPSHOT_TAG: str = ""
    ALLOWED_TABLES: frozenset[str] = frozenset()
    SNAPSHOT_FILENAME_PREFIX: str = "tdrive_snapshot"
    DB_LABEL: str = "DB"
    _USE_RETRY_BACKOFF: bool = True
    _RERAISE_SQL_RESTORE_ERROR: bool = False

    def __init__(self, db_handler: Any, shared_state: "SharedState"):
        self.db = db_handler
        self.shared_state = shared_state
        self._lock = asyncio.Lock()
        self._sync_pending = False
        self._last_snapshot_msg_id: Optional[int] = None
        self._last_snapshot_group_id: Optional[int] = None
        self._clutter_cleaned = False
        # Log under the concrete subclass module so module-scoped caplog assertions keep working.
        self._logger = logging.getLogger(type(self).__module__)

        if hasattr(self.db, "sync_manager"):
            self.db.sync_manager.set_callback(self._trigger_background_sync, self.shared_state.loop)

    def reset_state(self) -> None:
        """Clear cached snapshot pointers on logout."""
        self._last_snapshot_msg_id = None
        self._last_snapshot_group_id = None
        self._clutter_cleaned = False
        self._sync_pending = False

    async def _trigger_background_sync(self) -> bool | None:
        """Callback for SyncManager to upload snapshots, coalescing concurrent triggers."""
        if not self.shared_state.is_logged_in or not self.shared_state.client:
            self._logger.debug("Skipping %s background sync: not logged in.", self.DB_LABEL)
            return None

        if utils.is_client_disconnected(self.shared_state.client):
            self._logger.info("Deferring %s background sync: Telegram client is disconnected.", self.DB_LABEL)
            return None

        if self._lock.locked():
            self._sync_pending = True
            self._logger.debug("Coalescing %s background sync: previous sync in progress.", self.DB_LABEL)
            return None

        try:
            while True:
                self._sync_pending = False
                gid = self.shared_state.group_id
                aid = self.shared_state.api_id
                if gid is None or aid is None:
                    return False
                if utils.is_client_disconnected(self.shared_state.client):
                    self._logger.info("Deferring %s background sync: Telegram client disconnected.", self.DB_LABEL)
                    return None
                self._logger.debug("Executing adaptive %s background sync...", self.DB_LABEL)
                ok = await self.sync_db_to_cloud(self.shared_state.client, gid, aid)
                if ok is False:
                    if utils.is_client_disconnected(self.shared_state.client):
                        return None
                    return False
                if not self._sync_pending:
                    break
            return True
        except Exception as exc:
            self._logger.error("%s background sync failed: %s", self.DB_LABEL, exc)
            return False

    async def initialize_db(
        self, client, group_id: int | list[int] | None = None, api_id: int | None = None
    ) -> bool:
        """Restore the latest snapshot across candidate storage groups, then replay pending WAL."""
        try:
            if api_id is None and hasattr(self, "shared_state") and self.shared_state:
                api_id = getattr(self.shared_state, "api_id", None)

            group_ids = await self._collect_group_ids_async(group_id)
            self._logger.info("Searching %d unique storage groups for %s snapshot", len(group_ids), self.DB_LABEL)

            snapshot_msg, selected_gid = await self._find_latest_snapshot_message(client, group_ids)
            conn = self.db._get_conn()

            if snapshot_msg:
                restored = await self._restore_db_from_snapshot(snapshot_msg, selected_gid, api_id, conn)
                if not restored:
                    return False
            else:
                self._logger.info("No remote %s snapshot found. Starting with fresh in-memory DB.", self.DB_LABEL)

            await asyncio.to_thread(self._replay_pending_transactions, conn)
            return True
        except Exception as exc:
            self._logger.error("Error initializing %s: %s", self.DB_LABEL, exc, exc_info=True)
            return False

    def _collect_group_ids(self, group_id: int | list[int] | None) -> list[int]:
        """Collect unique candidate storage group IDs from arguments and shared_state."""
        candidates: list[int] = []
        if isinstance(group_id, (list, tuple, set)):
            candidates.extend(int(g) for g in group_id if isinstance(g, int))
        elif isinstance(group_id, int):
            candidates.append(group_id)

        existing_map = getattr(self.shared_state, "group_id_map", None) if self.shared_state else None
        if existing_map:
            candidates.extend(existing_map.values())
        if self.shared_state and self.shared_state.group_id is not None:
            candidates.append(self.shared_state.group_id)

        unique: list[int] = []
        for gid in candidates:
            if gid not in unique:
                unique.append(gid)
        return unique

    async def _collect_group_ids_async(self, group_id: int | list[int] | None) -> list[int]:
        """Hook for subclasses requiring asynchronous storage-group discovery."""
        return self._collect_group_ids(group_id)

    async def _find_latest_snapshot_message(self, client, group_ids: list[int]):
        """Scan candidate storage groups for snapshot messages and select the newest."""

        def _extract_msg_date(msg) -> float:
            d = getattr(msg, "date", None)
            if d is None:
                return 0.0
            if hasattr(d, "timestamp"):
                return d.timestamp()
            try:
                return float(d)
            except (ValueError, TypeError):
                return 0.0

        scan_results = await asyncio.gather(
            *(self._find_snapshot_in_group(client, gid) for gid in group_ids),
            return_exceptions=True,
        )
        candidates = [
            (res, gid)
            for gid, res in zip(group_ids, scan_results)
            if res and not isinstance(res, Exception)
        ]

        if not candidates:
            return None, None
        snapshot_msg, selected_gid = max(candidates, key=lambda pair: _extract_msg_date(pair[0]))
        self._logger.info("Selected %s snapshot from group %s (latest date)", self.DB_LABEL, selected_gid)
        return snapshot_msg, selected_gid

    async def _find_snapshot_in_group(self, client, gid: int):
        """Locate the most recent tagged snapshot message inside a single storage group."""
        tag = self.SNAPSHOT_TAG
        try:
            iter_res = client.iter_messages(gid, limit=50)
            if asyncio.iscoroutine(iter_res):
                iter_res.close()
            elif hasattr(iter_res, "__aiter__"):
                async for message in iter_res:
                    if message and getattr(message, "text", None) and tag in str(message.text):
                        return message
            elif isinstance(iter_res, (list, tuple)):
                for message in iter_res:
                    if message and getattr(message, "text", None) and tag in str(message.text):
                        return message
        except Exception as exc:
            self._logger.debug("%s iter_messages failed for group %s: %s", self.DB_LABEL, gid, exc)

        try:
            get_res = client.get_messages(gid, limit=1, search=tag)
            messages = await get_res if (asyncio.iscoroutine(get_res) or hasattr(get_res, "__await__")) else get_res
            if isinstance(messages, (list, tuple)) and len(messages) > 0 and messages[0]:
                return messages[0]
        except Exception as exc:
            self._logger.debug("%s get_messages search failed for group %s: %s", self.DB_LABEL, gid, exc)
        return None

    def _post_binary_restore_locked(self, conn: sqlite3.Connection) -> None:
        """Hook invoked under db._db_lock immediately after binary SQLite backup restore."""
        self.db._create_tables()
        conn.commit()

    def _drop_objects_before_sql_restore(self, conn: sqlite3.Connection) -> None:
        """Hook to drop existing schema objects before replaying SQL INSERT statements."""
        cursor = conn.cursor()
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")
        for table in cursor.fetchall():
            cursor.execute(f"DROP TABLE IF EXISTS {table[0]}")

    def _execute_snapshot_insert(self, conn: sqlite3.Connection, table_name: str, stmt: str) -> None:
        """Hook to execute a single snapshot INSERT statement."""
        conn.execute(stmt)

    def _post_sql_restore_locked(self, conn: sqlite3.Connection) -> None:
        """Hook invoked under db._db_lock after SQL INSERT replay completes."""
        conn.commit()

    def _prepare_snapshot_temp_conn(self, temp_conn: sqlite3.Connection) -> None:
        """Hook invoked outside db._db_lock before serializing a snapshot for upload."""

    async def _restore_db_from_snapshot(
        self, snapshot_msg, selected_group_id: int, api_id: Optional[int], conn
    ) -> bool:
        """Download, decrypt, and restore an in-memory database from a Telegram snapshot message."""
        self._logger.info("Found %s snapshot (ID: %s). Downloading...", self.DB_LABEL, snapshot_msg.id)

        dl_res = snapshot_msg.download_media(file=bytes) if hasattr(snapshot_msg, "download_media") else None
        encrypted_bytes = (
            await dl_res
            if (dl_res is not None and (asyncio.iscoroutine(dl_res) or hasattr(dl_res, "__await__")))
            else dl_res
        )
        if not encrypted_bytes:
            self._logger.error("%s snapshot download returned empty bytes.", self.DB_LABEL)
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
                            self._post_binary_restore_locked(conn)
                        finally:
                            conn.execute("PRAGMA foreign_keys = ON")
                finally:
                    temp_conn.close()
            else:
                sql_dump = raw_bytes.decode("utf-8")
                self._apply_snapshot_sql(conn, sql_dump)

        try:
            await asyncio.to_thread(_decrypt_and_restore)
        except Exception as exc:
            self._logger.error("Failed to decrypt/restore %s snapshot: %s", self.DB_LABEL, exc, exc_info=True)
            with self.db._db_lock:
                self.db._init_db()
            self._last_snapshot_msg_id = None
            self._last_snapshot_group_id = None
            return False

        self._last_snapshot_msg_id = snapshot_msg.id
        self._last_snapshot_group_id = selected_group_id
        return True

    def _apply_snapshot_sql(self, conn, sql_dump: str) -> None:
        """Reset schema and replay allowed INSERT statements from a decrypted SQL dump."""
        allowed_tables = self.ALLOWED_TABLES
        with self.db._db_lock:
            try:
                conn.execute("PRAGMA foreign_keys = OFF")
                self._drop_objects_before_sql_restore(conn)
                self.db._create_tables()

                statements: list[str] = []
                current_stmt: list[str] = []
                for line in sql_dump.replace("\r\n", "\n").split("\n"):
                    if not line.strip() and not current_stmt:
                        continue
                    current_stmt.append(line)
                    stmt_str = "\n".join(current_stmt)
                    if sqlite3.complete_statement(stmt_str):
                        statements.append(stmt_str)
                        current_stmt = []

                for statement in statements:
                    stmt = statement.strip()
                    if stmt.upper().startswith("INSERT INTO"):
                        try:
                            parts = stmt.split()
                            if len(parts) > 2:
                                table_name = parts[2].split("(")[0].strip('"').strip("'").lower()
                                if table_name in allowed_tables:
                                    self._execute_snapshot_insert(conn, table_name, stmt)
                        except Exception as exc:
                            self._logger.warning("Skipping problematic %s INSERT: %s", self.DB_LABEL, exc)

                self._post_sql_restore_locked(conn)
                self._logger.info("%s successfully restored from snapshot.", self.DB_LABEL)
            except Exception as exc:
                self._logger.error("%s SQL execution failed during restoration: %s", self.DB_LABEL, exc, exc_info=True)
                self.db._init_db()
                if self._RERAISE_SQL_RESTORE_ERROR:
                    raise
            finally:
                try:
                    conn.execute("PRAGMA foreign_keys = ON")
                except sqlite3.Error:
                    pass

    def _replay_pending_transactions(self, conn) -> None:
        """Replay pending WAL operations, quarantine corrupt logs, and flag SyncManager if records replayed."""
        if not hasattr(self.db, "transaction_logger"):
            return
        txn_logger = self.db.transaction_logger
        try:
            with self.db._db_lock:
                txn_logger.replay(conn)
            if getattr(txn_logger, "last_replay_count", 0) > 0 and getattr(self.db, "sync_manager", None):
                self.db.sync_manager.add_change(1)
            if getattr(txn_logger, "last_replay_had_corruption", False) and hasattr(txn_logger, "quarantine_corrupt_logs"):
                txn_logger.quarantine_corrupt_logs()
        except Exception as exc:
            self._logger.error("%s transaction log replay failed: %s", self.DB_LABEL, exc)
            if "malformed" in str(exc) or "corrupt" in str(exc):
                if hasattr(txn_logger, "quarantine_corrupt_logs"):
                    txn_logger.quarantine_corrupt_logs()
                else:
                    txn_logger.clear()

    async def _invoke_tg_op(self, fn):
        if self._USE_RETRY_BACKOFF:
            return await telegram_comms._retry_with_backoff(fn)
        return await fn()

    async def sync_db_to_cloud(self, client, group_id: int, api_id: int) -> bool:
        """Dump, compress, encrypt, and upload a DB snapshot to the user's storage group."""
        if not client or not group_id or not api_id:
            return False
        if utils.is_client_disconnected(client):
            self._logger.warning("Skipping %s cloud sync: Telegram client is disconnected.", self.DB_LABEL)
            return False

        async with self._lock:
            try:
                sync_mgr = getattr(self.db, "sync_manager", None)

                while True:
                    self._sync_pending = False
                    if utils.is_client_disconnected(client):
                        self._logger.warning("Skipping %s cloud sync: Telegram client is disconnected.", self.DB_LABEL)
                        return False
                    sync_seq = getattr(sync_mgr, "_change_seq", None) if sync_mgr is not None else None

                    def _dump_and_encrypt():
                        if hasattr(self.db, "run_integrity_check") and not self.db.run_integrity_check():
                            return None
                        temp_conn = sqlite3.connect(":memory:")
                        try:
                            with self.db._db_lock:
                                if getattr(self.db, "_connection", None) is None:
                                    return None
                                conn = self.db._get_conn()
                                epoch_row = conn.execute("PRAGMA user_version").fetchone()
                                next_epoch = (int(epoch_row[0]) if epoch_row else 0) + 1
                                conn.execute(f"PRAGMA user_version = {next_epoch}")
                                if conn.in_transaction:
                                    conn.commit()
                                if hasattr(self.db, "transaction_logger"):
                                    self.db.transaction_logger.rotate(epoch=next_epoch)
                                conn.backup(temp_conn)
                            self._prepare_snapshot_temp_conn(temp_conn)
                            raw_db_bytes = temp_conn.serialize()
                        finally:
                            temp_conn.close()
                        compressed = gzip.compress(raw_db_bytes, compresslevel=3)
                        key = cr.generate_key_from_api_id(str(api_id))
                        return cr.encrypt(compressed, key)

                    encrypted_data = await asyncio.to_thread(_dump_and_encrypt)
                    if encrypted_data is None:
                        self._logger.error("%s integrity check failed. Aborting cloud sync.", self.DB_LABEL)
                        return False

                    def _send_snapshot(_data=encrypted_data):
                        file_obj = io.BytesIO(_data)
                        file_obj.name = f"{self.SNAPSHOT_FILENAME_PREFIX}_{int(time.time())}.bin"
                        return client.send_file(group_id, file=file_obj, caption=self.SNAPSHOT_TAG)

                    msg = await self._invoke_tg_op(_send_snapshot)
                    self._logger.info("%s snapshot uploaded (Msg ID: %s).", self.DB_LABEL, msg.id)

                    if hasattr(self.db, "transaction_logger"):
                        await asyncio.to_thread(self.db.transaction_logger.clear)
                    if sync_mgr is not None and hasattr(sync_mgr, "mark_synced"):
                        sync_mgr.mark_synced(sync_seq)

                    try:
                        prev_gid = self._last_snapshot_group_id or group_id
                        if self._last_snapshot_msg_id and (prev_gid != group_id or self._last_snapshot_msg_id != msg.id):
                            await self._invoke_tg_op(
                                lambda pg=prev_gid, mid=self._last_snapshot_msg_id: client.delete_messages(pg, [mid])  # type: ignore[misc]
                            )
                        self._last_snapshot_msg_id = msg.id
                        self._last_snapshot_group_id = group_id

                        if not self._clutter_cleaned:
                            self._clutter_cleaned = True
                            old_msgs = await self._invoke_tg_op(
                                lambda: client.get_messages(group_id, limit=10, search=self.SNAPSHOT_TAG)
                            )
                            ids_to_del = [m.id for m in (old_msgs or []) if m.id != msg.id]
                            if ids_to_del:
                                await self._invoke_tg_op(
                                    lambda ids=ids_to_del: client.delete_messages(group_id, ids)  # type: ignore[misc]
                                )
                    except Exception:
                        self._logger.warning("Failed to clean up old %s snapshots.", self.DB_LABEL, exc_info=True)

                    if not getattr(self, "_sync_pending", False):
                        break
                return True
            except ConnectionError as exc:
                if utils.is_client_disconnected(client) or "cannot send requests while disconnected" in str(exc).lower():
                    self._logger.warning("Deferred %s cloud sync: Telegram client disconnected (%s).", self.DB_LABEL, exc)
                else:
                    self._logger.error("Failed to sync %s to cloud: %s", self.DB_LABEL, exc, exc_info=True)
                return False
            except Exception as exc:
                self._logger.error("Failed to sync %s to cloud: %s", self.DB_LABEL, exc, exc_info=True)
                return False
