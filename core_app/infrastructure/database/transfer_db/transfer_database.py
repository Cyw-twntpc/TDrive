import contextlib
import sqlite3
import os
import logging
import threading
import time
from typing import Dict
from urllib.parse import quote

logger = logging.getLogger(__name__)

_POOL_LOCK = threading.RLock()
_DB_POOL: Dict[str, tuple] = {}
_MAX_POOLED_DBS = 16

class TransferDatabaseConnection:
    SCHEMA_DEFINITION = {'main_tasks': {'columns': {'task_id': 'TEXT PRIMARY KEY', 'type': 'TEXT NOT NULL', 'is_folder': 'INTEGER DEFAULT 0', 'status': "TEXT DEFAULT 'queued'", 'total_size': 'INTEGER DEFAULT 0', 'created_at': 'REAL', 'updated_at': 'REAL', 'local_path': 'TEXT', 'remote_id': 'INTEGER', 'error_message': 'TEXT'}, 'constraints': []}, 'sub_tasks': {'columns': {'sub_task_id': 'TEXT PRIMARY KEY', 'main_task_id': 'TEXT NOT NULL', 'status': "TEXT DEFAULT 'queued'", 'stage': "TEXT DEFAULT 'init'", 'local_path': 'TEXT NOT NULL', 'remote_id': 'INTEGER', 'total_size': 'INTEGER DEFAULT 0', 'file_hash': 'TEXT', 'preview_msg_id': 'INTEGER', 'file_details_json': 'TEXT'}, 'constraints': ['FOREIGN KEY (main_task_id) REFERENCES main_tasks (task_id) ON DELETE CASCADE']}, 'task_progress': {'columns': {'sub_task_id': 'TEXT NOT NULL', 'part_num': 'INTEGER NOT NULL', 'message_id': 'INTEGER', 'part_hash': 'TEXT'}, 'constraints': ['PRIMARY KEY (sub_task_id, part_num)', 'FOREIGN KEY (sub_task_id) REFERENCES sub_tasks (sub_task_id) ON DELETE CASCADE']}, 'traffic_stats': {'columns': {'date': 'TEXT PRIMARY KEY', 'bytes': 'INTEGER DEFAULT 0'}, 'constraints': []}, 'created_artifacts': {'columns': {'id': 'INTEGER PRIMARY KEY AUTOINCREMENT', 'task_id': 'TEXT NOT NULL', 'artifact_type': 'TEXT NOT NULL', 'db_id': 'INTEGER NOT NULL', 'created_at': 'REAL'}, 'constraints': ['FOREIGN KEY (task_id) REFERENCES main_tasks (task_id) ON DELETE CASCADE']}, 'task_thumbnails': {'columns': {'id': 'INTEGER PRIMARY KEY AUTOINCREMENT', 'task_id': 'TEXT NOT NULL', 'target_folder_id': 'INTEGER NOT NULL', 'file_id': 'INTEGER NOT NULL', 'thumbnail_blob': 'BLOB'}, 'constraints': ['FOREIGN KEY (task_id) REFERENCES main_tasks (task_id) ON DELETE CASCADE']}, 'ingest_history': {'columns': {'id': 'INTEGER PRIMARY KEY AUTOINCREMENT', 'normalized_url': 'TEXT NOT NULL', 'file_hash': 'TEXT', 'file_name': 'TEXT NOT NULL', 'target_folder_id': 'INTEGER NOT NULL', 'created_at': 'REAL NOT NULL'}, 'constraints': []}}

    def __init__(self, db_path='./file/user_data/transfer_history.db'):
        self.db_path = db_path
        self._abs_db_path = os.path.abspath(self.db_path)
        os.makedirs(os.path.dirname(self._abs_db_path), exist_ok=True)
        self._ensure_pool_entry()

    def _open_configured_conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._abs_db_path, timeout=15.0, check_same_thread=False, cached_statements=100)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA busy_timeout = 15000')
        conn.execute('PRAGMA synchronous = NORMAL')
        conn.execute('PRAGMA temp_store = MEMORY')
        conn.execute('PRAGMA foreign_keys = ON')
        return conn

    def _ensure_pool_entry(self):
        with _POOL_LOCK:
            entry = _DB_POOL.get(self._abs_db_path)
            if entry is not None:
                conn, lock = entry
                if os.path.exists(self._abs_db_path):
                    try:
                        conn.execute('SELECT 1')
                        self._conn = conn
                        self._lock = lock
                        return
                    except sqlite3.Error as exc:
                        if self.is_corruption_error(exc):
                            logger.error(
                                "Pooled transfer DB '%s' failed health probe with corruption: %s",
                                self._abs_db_path,
                                exc,
                            )
                            try:
                                from core_app.core.logger_config import get_health_logger

                                get_health_logger().warning(
                                    "event=transfer_db_corrupt_detected path=%s error=%s",
                                    self._abs_db_path,
                                    exc,
                                )
                            except Exception:
                                pass
                            self._conn = conn
                            self._lock = lock
                            _DB_POOL.pop(self._abs_db_path, None)
                            self.quarantine_and_salvage()
                            return
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
                _DB_POOL.pop(self._abs_db_path, None)

            if len(_DB_POOL) >= _MAX_POOLED_DBS:
                oldest_key = next(iter(_DB_POOL))
                old_conn, old_lock = _DB_POOL.pop(oldest_key)
                with old_lock:
                    try:
                        old_conn.close()
                    except sqlite3.Error:
                        pass

            conn = self._open_configured_conn()
            lock = threading.RLock()
            self._conn = conn
            self._lock = lock
            self._init_db_on_conn(conn)
            # A corruption repair inside _init_db_on_conn may have replaced self._conn
            # with a fresh healthy connection and already registered it in the pool.
            if self._conn is conn:
                _DB_POOL[self._abs_db_path] = (conn, lock)

    @contextlib.contextmanager
    def locked_connection(self):
        """Acquire the per-DB RLock and yield the current pooled connection."""
        with _POOL_LOCK:
            entry = _DB_POOL.get(self._abs_db_path)
            if entry is not None:
                pooled_conn, pooled_lock = entry
                if pooled_conn is not self._conn or pooled_lock is not self._lock:
                    self._conn = pooled_conn
                    self._lock = pooled_lock
            lock = self._lock
        with lock:
            yield self._conn

    def _get_conn(self):
        return self._open_configured_conn()

    def _init_db(self):
        conn = self._get_conn()
        try:
            self._init_db_on_conn(conn)
        finally:
            conn.close()

    def _init_db_on_conn(self, conn: sqlite3.Connection):
        try:
            cursor = conn.cursor()
            cursor.execute('PRAGMA journal_mode=WAL;')
            for table_name, definition in self.SCHEMA_DEFINITION.items():
                self._sync_table_schema(conn, table_name, definition)
            cursor.execute('CREATE INDEX IF NOT EXISTS idx_sub_main ON sub_tasks(main_task_id)')
            cursor.execute('CREATE INDEX IF NOT EXISTS idx_sub_remote_status ON sub_tasks(remote_id, status)')
            cursor.execute('CREATE INDEX IF NOT EXISTS idx_main_status ON main_tasks(status)')
            cursor.execute('CREATE INDEX IF NOT EXISTS idx_main_updated ON main_tasks(updated_at)')
            cursor.execute('CREATE INDEX IF NOT EXISTS idx_artifacts_task ON created_artifacts(task_id)')
            cursor.execute('CREATE INDEX IF NOT EXISTS idx_thumbs_task ON task_thumbnails(task_id)')
            cursor.execute('CREATE INDEX IF NOT EXISTS idx_ingest_hist_url ON ingest_history(normalized_url)')
            from core_app.migrations import migrate_transfer_db

            migrate_transfer_db(cursor)
            conn.commit()
        except Exception as e:
            if self.is_corruption_error(e) and not getattr(self, "_quarantine_in_progress", False):
                logger.error(f'Failed to initialize transfer DB due to corruption: {e}')
                try:
                    from core_app.core.logger_config import get_health_logger

                    get_health_logger().error(
                        "event=transfer_db_init_corruption path=%s error=%s",
                        self._abs_db_path,
                        e,
                    )
                except Exception:
                    pass
                self.quarantine_and_salvage()
                return
            logger.error(f'Failed to initialize transfer DB: {e}')
            raise

    def set_corruption_handler(self, callback, *, loop=None) -> None:
        """Register an optional reactive corruption repair callback (sync or async)."""
        self._corruption_handler = callback
        self._corruption_loop = loop

    def handle_corruption(self, exc: BaseException) -> bool:
        """Coordinate single-flight corruption repair via callback or local salvage."""
        if not self.is_corruption_error(exc) or getattr(self, "_quarantine_in_progress", False):
            return False
        handler = getattr(self, "_corruption_handler", None)
        if callable(handler):
            try:
                import asyncio
                import inspect

                maybe = handler(exc)
                if inspect.isawaitable(maybe):
                    loop = getattr(self, "_corruption_loop", None) or getattr(handler, "_tdrive_loop", None)
                    try:
                        running_loop = asyncio.get_running_loop()
                    except RuntimeError:
                        running_loop = None
                    if loop is not None and loop.is_running() and running_loop is not loop:
                        if inspect.iscoroutine(maybe):
                            fut = asyncio.run_coroutine_threadsafe(maybe, loop)
                            res = fut.result(timeout=30.0)
                            return bool(res.get("success")) if isinstance(res, dict) else bool(res)
                        raise TypeError("Async transfer DB corruption handler must return a coroutine.")
                    if inspect.iscoroutine(maybe):
                        maybe.close()
                    self.quarantine_and_salvage()
                    return True
                return bool(maybe.get("success")) if isinstance(maybe, dict) else bool(maybe)
            except Exception as cb_exc:
                logger.warning("Transfer DB corruption handler failed; falling back to local salvage: %s", cb_exc)
        self.quarantine_and_salvage()
        return True

    @staticmethod
    def is_corruption_error(exc: BaseException) -> bool:
        """Return True when a sqlite3.DatabaseError indicates corruption or a non-DB file."""
        if not isinstance(exc, sqlite3.DatabaseError):
            return False
        msg = str(exc).lower()
        return any(token in msg for token in ("malformed", "not a database", "corrupt"))

    def quick_check(self) -> tuple[bool, str]:
        """Run SQLite PRAGMA quick_check on the pooled connection under lock."""
        with self._lock:
            try:
                row = self._conn.execute('PRAGMA quick_check').fetchone()
                detail = str(row[0]) if row and row[0] is not None else ""
                return (detail.lower() == "ok", detail or "empty")
            except sqlite3.DatabaseError as exc:
                return (False, str(exc))

    @staticmethod
    def _empty_salvage_stats() -> dict[str, int]:
        """Return zeroed per-table salvage counters."""
        stats: dict[str, int] = {}
        for table in (
            "main_tasks",
            "sub_tasks",
            "task_progress",
            "created_artifacts",
            "task_thumbnails",
            "traffic_stats",
            "ingest_history",
        ):
            stats[f"{table}_salvaged"] = 0
            stats[f"{table}_skipped"] = 0
        stats["total_salvaged"] = 0
        stats["total_skipped"] = 0
        return stats

    def _quarantine_db_files_locked(self) -> str | None:
        """Move the broken DB file and WAL/SHM sidecars aside; caller holds locks."""
        timestamp = int(time.time())
        quarantined_path: str | None = None
        for suffix in ("", "-wal", "-shm"):
            src = f"{self._abs_db_path}{suffix}"
            if not os.path.exists(src):
                continue
            dst = f"{self._abs_db_path}.corrupt.{timestamp}{suffix}"
            try:
                os.replace(src, dst)
                if suffix == "":
                    quarantined_path = dst
            except OSError as move_exc:
                logger.warning("Failed to quarantine transfer DB file %s: %s", src, move_exc)
                try:
                    os.remove(src)
                except OSError:
                    pass
        return quarantined_path

    @staticmethod
    def _salvage_row_allowed(
        table: str,
        row: sqlite3.Row,
        main_ids: set[str],
        sub_ids: set[str],
    ) -> bool:
        """Enforce parent-before-child FK ordering while salvaging quarantined rows."""
        if table == "sub_tasks":
            return str(row["main_task_id"]) in main_ids
        if table == "task_progress":
            return str(row["sub_task_id"]) in sub_ids
        if table in ("created_artifacts", "task_thumbnails"):
            return str(row["task_id"]) in main_ids
        return True

    def _salvage_quarantined_db(
        self,
        quarantined_path: str,
        fresh_conn: sqlite3.Connection,
    ) -> dict[str, int]:
        """Copy intact rows from a quarantined DB into the fresh schema in FK order."""
        stats = self._empty_salvage_stats()
        table_keys: tuple[tuple[str, tuple[str, ...]], ...] = (
            ("main_tasks", ("task_id",)),
            ("sub_tasks", ("sub_task_id",)),
            ("task_progress", ("sub_task_id", "part_num")),
            ("created_artifacts", ("id",)),
            ("task_thumbnails", ("id",)),
            ("traffic_stats", ("date",)),
            ("ingest_history", ("id",)),
        )
        active_statuses = frozenset({"queued", "pending", "transferring"})
        main_ids: set[str] = set()
        sub_ids: set[str] = set()
        src_conn: sqlite3.Connection | None = None
        uri_path = quote(os.path.abspath(quarantined_path).replace("\\", "/"), safe="/:")
        try:
            src_conn = sqlite3.connect(f"file:{uri_path}?mode=ro&immutable=1", uri=True)
            src_conn.row_factory = sqlite3.Row
            for table, pk_cols in table_keys:
                try:
                    pk_sql = ", ".join(pk_cols)
                    keys = [
                        tuple(row[col] for col in pk_cols)
                        for row in src_conn.execute(f"SELECT {pk_sql} FROM {table}").fetchall()
                    ]
                except sqlite3.DatabaseError:
                    continue
                for key in keys:
                    try:
                        where_sql = " AND ".join(f"{col} = ?" for col in pk_cols)
                        row = src_conn.execute(
                            f"SELECT * FROM {table} WHERE {where_sql}",
                            key,
                        ).fetchone()
                        if row is None or not self._salvage_row_allowed(table, row, main_ids, sub_ids):
                            stats[f"{table}_skipped"] += 1
                            continue
                        values = dict(row)
                        if table in ("main_tasks", "sub_tasks"):
                            status = values.get("status")
                            if isinstance(status, str) and status.lower() in active_statuses:
                                values["status"] = "paused"
                        schema_cols = self.SCHEMA_DEFINITION[table]["columns"]
                        target_columns = (
                            list(schema_cols.keys()) if isinstance(schema_cols, dict) else list(schema_cols)
                        )
                        insert_cols = [col for col in target_columns if col in values]
                        cols_sql = ", ".join(insert_cols)
                        placeholders = ", ".join("?" for _ in insert_cols)
                        cursor = fresh_conn.execute(
                            f"INSERT OR IGNORE INTO {table} ({cols_sql}) VALUES ({placeholders})",
                            tuple(values[col] for col in insert_cols),
                        )
                        if cursor.rowcount and cursor.rowcount > 0:
                            stats[f"{table}_salvaged"] += 1
                            if table == "main_tasks":
                                main_ids.add(str(row["task_id"]))
                            elif table == "sub_tasks":
                                sub_ids.add(str(row["sub_task_id"]))
                        else:
                            stats[f"{table}_skipped"] += 1
                    except (sqlite3.DatabaseError, KeyError, TypeError, ValueError):
                        stats[f"{table}_skipped"] += 1
        except sqlite3.DatabaseError as exc:
            logger.warning("Failed opening quarantined transfer DB '%s': %s", quarantined_path, exc)
        finally:
            if src_conn is not None:
                try:
                    src_conn.close()
                except sqlite3.Error:
                    pass
            fresh_conn.commit()
        stats["total_salvaged"] = sum(
            value for key, value in stats.items() if key.endswith("_salvaged") and key != "total_salvaged"
        )
        stats["total_skipped"] = sum(
            value for key, value in stats.items() if key.endswith("_skipped") and key != "total_skipped"
        )
        return stats

    def quarantine_and_salvage(self) -> dict[str, int]:
        """Quarantine a corrupted transfer DB, rebuild schema, and salvage intact rows."""
        stats = self._empty_salvage_stats()
        if str(self.db_path) == ":memory:":
            return stats
        with _POOL_LOCK:
            old_lock = getattr(self, "_lock", None)
            lock_acquired = False
            if old_lock is not None:
                old_lock.acquire()
                lock_acquired = True
            try:
                pool_entry = _DB_POOL.pop(self._abs_db_path, None)
                conns_to_close = []
                if pool_entry is not None and pool_entry[0] is not None:
                    conns_to_close.append(pool_entry[0])
                current_conn = getattr(self, "_conn", None)
                if current_conn is not None and all(current_conn is not c for c in conns_to_close):
                    conns_to_close.append(current_conn)
                for conn in conns_to_close:
                    try:
                        conn.close()
                    except sqlite3.Error:
                        pass
                self._conn = None

                quarantined_path = self._quarantine_db_files_locked()
                os.makedirs(os.path.dirname(self._abs_db_path), exist_ok=True)
                fresh_conn = self._open_configured_conn()
                fresh_lock = threading.RLock()
                self._conn = fresh_conn
                self._lock = fresh_lock
                self._quarantine_in_progress = True
                try:
                    self._init_db_on_conn(fresh_conn)
                finally:
                    self._quarantine_in_progress = False
                _DB_POOL[self._abs_db_path] = (fresh_conn, fresh_lock)

                if quarantined_path and os.path.isfile(quarantined_path):
                    try:
                        stats = self._salvage_quarantined_db(quarantined_path, fresh_conn)
                    except Exception as salvage_exc:
                        logger.error("Unexpected error salvaging transfer DB '%s': %s", quarantined_path, salvage_exc)
                    try:
                        os.replace(quarantined_path, f"{quarantined_path}.recovered")
                    except OSError as rename_exc:
                        logger.debug("Could not mark quarantined transfer DB as recovered: %s", rename_exc)
                try:
                    from core_app.core.logger_config import get_health_logger

                    get_health_logger().warning(
                        "event=transfer_db_quarantine_salvaged path=%s stats=%s",
                        self._abs_db_path,
                        stats,
                    )
                except Exception:
                    pass
                return stats
            finally:
                if lock_acquired and old_lock is not None:
                    old_lock.release()

    @classmethod
    def close_all(cls):
        """Close all pooled transfer DB connections."""
        with _POOL_LOCK:
            for conn, lock in _DB_POOL.values():
                with lock:
                    try:
                        conn.close()
                    except sqlite3.Error:
                        pass
            _DB_POOL.clear()

    def _sync_table_schema(self, conn: sqlite3.Connection, table_name: str, definition: Dict):
        cursor = conn.cursor()
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table_name,))
        if not cursor.fetchone():
            self._create_table(cursor, table_name, definition)
            return
        cursor.execute(f'PRAGMA table_info({table_name})')
        current_cols_info = cursor.fetchall()
        current_cols = {row['name'] for row in current_cols_info}
        target_cols = set(definition['columns'].keys())
        missing = target_cols - current_cols
        extra = current_cols - target_cols
        if not missing and (not extra):
            return
        logger.info(f'Schema mismatch for {table_name}. Missing: {missing}, Extra: {extra}. Rebuilding...')
        self._rebuild_table(conn, table_name, definition, current_cols & target_cols)

    def _create_table(self, cursor: sqlite3.Cursor, table_name: str, definition: Dict):
        cols_def = [f'{col} {dtype}' for col, dtype in definition['columns'].items()]
        constraints = definition.get('constraints', [])
        full_def = ', '.join(cols_def + constraints)
        sql = f'CREATE TABLE {table_name} ({full_def})'
        cursor.execute(sql)

    def _rebuild_table(self, conn: sqlite3.Connection, table_name: str, definition: Dict, common_cols: set):
        """
            Recreates the table preserving data for common columns without cascading child deletes.
            SQLite standard migration pattern: FK OFF -> BEGIN -> New -> Copy -> Drop Old -> Rename -> COMMIT -> FK check -> FK ON
            """
        temp_table = f'{table_name}_new'
        if conn.in_transaction:
            conn.commit()
        conn.execute('PRAGMA foreign_keys = OFF')
        try:
            conn.execute('BEGIN')
            try:
                cursor = conn.cursor()
                cursor.execute(f'DROP TABLE IF EXISTS {temp_table}')
                self._create_table(cursor, temp_table, definition)
                if common_cols:
                    cols_str = ', '.join(list(common_cols))
                    cursor.execute(f'INSERT INTO {temp_table} ({cols_str}) SELECT {cols_str} FROM {table_name}')
                cursor.execute(f'DROP TABLE {table_name}')
                cursor.execute(f'ALTER TABLE {temp_table} RENAME TO {table_name}')
                conn.commit()
            except Exception:
                if conn.in_transaction:
                    conn.rollback()
                raise
            fk_errors = conn.execute('PRAGMA foreign_key_check').fetchall()
            if fk_errors:
                raise sqlite3.IntegrityError(f'Foreign key check failed after rebuilding {table_name}: {len(fk_errors)} violations')
        finally:
            conn.execute('PRAGMA foreign_keys = ON')

