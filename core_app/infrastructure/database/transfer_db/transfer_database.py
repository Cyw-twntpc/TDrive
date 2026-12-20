import contextlib
import sqlite3
import os
import logging
import threading
from typing import Dict

logger = logging.getLogger(__name__)

_POOL_LOCK = threading.Lock()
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
                    except sqlite3.Error:
                        pass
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
            _DB_POOL[self._abs_db_path] = (conn, lock)

    @contextlib.contextmanager
    def locked_connection(self):
        """Acquire the per-DB RLock and yield the persistent pooled connection."""
        with self._lock:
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
            logger.error(f'Failed to initialize transfer DB: {e}')
            raise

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

