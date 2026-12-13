"""Independent in-memory SQLite database connection for share records and relay deduplication."""

import contextlib
import logging
import sqlite3
import threading

from core_app.application.sync.sync_manager import SyncManager
from core_app.infrastructure.database.main_db.transaction_logger import TransactionLogger
from core_app.migrations import migrate_share_db

logger = logging.getLogger(__name__)


class ShareDatabaseConnection:
    """Thread-safe singleton managing the in-memory share DB, WAL log, and adaptive sync."""

    _instance = None
    _lock = threading.Lock()

    def __new__(cls, *args, **kwargs):
        if not cls._instance:
            with cls._lock:
                if not cls._instance:
                    cls._instance = super(ShareDatabaseConnection, cls).__new__(cls)
                    cls._instance._initialized = False
        return cls._instance

    def __init__(self, db_path: str = ":memory:", shared_state=None):
        if shared_state is not None:
            self.shared_state = shared_state

        if self._initialized:
            return

        self.db_path = db_path
        self._connection = None
        self._db_lock = threading.RLock()
        self._batch_depth = 0
        self._pending_batch_score = 0
        self._savepoint_seq = 0
        self.transaction_logger = TransactionLogger(log_path="./file/user_data/share_pending_ops.bin")
        self.sync_manager = SyncManager()
        self.shared_state = shared_state
        self._init_db()
        self._initialized = True

    def _get_conn(self, db_path: str | None = None) -> sqlite3.Connection:
        """Return the singleton in-memory SQLite connection (or open a file connection if specified)."""
        if db_path and db_path != ":memory:":
            conn = sqlite3.connect(db_path, cached_statements=0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL;")
            return conn

        if self._connection is None:
            self._connection = sqlite3.connect(":memory:", check_same_thread=False, cached_statements=100)
            self._connection.row_factory = sqlite3.Row
            self._connection.execute("PRAGMA foreign_keys = ON")
            self._connection.execute("PRAGMA temp_store = MEMORY")
            self._connection.execute("PRAGMA cache_size = -16384")

        return self._connection

    @contextlib.contextmanager
    def locked_connection(self):
        """Acquire the share database RLock and yield the active SQLite connection."""
        with self._db_lock:
            yield self._get_conn()

    @contextlib.contextmanager
    def transaction(self):
        """Execute a share repository write unit atomically with WAL logging (using SAVEPOINT inside batch_write)."""
        with self._db_lock:
            conn = self._get_conn()
            if getattr(self, "_batch_depth", 0) > 0:
                self._savepoint_seq = getattr(self, "_savepoint_seq", 0) + 1
                sp_name = f"tdrive_share_sp_{self._savepoint_seq}"
                conn.execute(f"SAVEPOINT {sp_name}")
                try:
                    with self.transaction_logger.batch():
                        yield conn
                except BaseException:
                    try:
                        conn.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                        conn.execute(f"RELEASE SAVEPOINT {sp_name}")
                    except sqlite3.Error as rb_err:
                        logger.warning(f"Savepoint rollback failed in share transaction: {rb_err}")
                    raise
                conn.execute(f"RELEASE SAVEPOINT {sp_name}")
            else:
                try:
                    with self.transaction_logger.batch():
                        yield conn
                    conn.commit()
                except BaseException:
                    try:
                        conn.rollback()
                    except sqlite3.Error as rb_err:
                        logger.warning(f"Rollback failed in share transaction: {rb_err}")
                    raise

    @contextlib.contextmanager
    def batch_write(self):
        """Coalesce WAL fsyncs and SyncManager notifications across bulk share DB mutations."""
        with self._db_lock:
            is_outer = self._batch_depth == 0
            conn = self._get_conn()
            own_transaction = False
            sp_name: str | None = None
            prev_score = self._pending_batch_score
            if is_outer:
                self.sync_manager.set_busy(True)
                self._pending_batch_score = 0
                prev_score = 0
                if not conn.in_transaction:
                    conn.execute("BEGIN IMMEDIATE")
                    own_transaction = True
                else:
                    logger.error("share batch_write entered with an active external transaction; isolating with SAVEPOINT.")
                    self._savepoint_seq = getattr(self, '_savepoint_seq', 0) + 1
                    sp_name = f"tdrive_share_batch_sp_{self._savepoint_seq}"
                    conn.execute(f"SAVEPOINT {sp_name}")
            else:
                self._savepoint_seq = getattr(self, '_savepoint_seq', 0) + 1
                sp_name = f"tdrive_share_batch_sp_{self._savepoint_seq}"
                conn.execute(f"SAVEPOINT {sp_name}")
            self._batch_depth += 1
            succeeded = False
            try:
                with self.transaction_logger.batch():
                    yield
                if is_outer and own_transaction:
                    self._get_conn().commit()
                elif sp_name is not None:
                    self._get_conn().execute(f"RELEASE SAVEPOINT {sp_name}")
                succeeded = True
            except BaseException:
                if is_outer and own_transaction:
                    self._pending_batch_score = 0
                    try:
                        self._get_conn().rollback()
                    except sqlite3.Error as rb_err:
                        logger.warning(f"Rollback failed in share batch_write: {rb_err}")
                elif sp_name is not None:
                    self._pending_batch_score = prev_score
                    try:
                        c = self._get_conn()
                        c.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                        c.execute(f"RELEASE SAVEPOINT {sp_name}")
                    except sqlite3.Error as rb_err:
                        logger.warning(f"Savepoint rollback failed in share batch_write: {rb_err}")
                raise
            finally:
                self._batch_depth = max(0, self._batch_depth - 1)
                if is_outer:
                    pending_score = self._pending_batch_score if succeeded else 0
                    self._pending_batch_score = 0
                    try:
                        if pending_score > 0:
                            self.sync_manager.add_change(pending_score)
                    finally:
                        self.sync_manager.set_busy(False)

    def _execute_write(self, cursor: sqlite3.Cursor, sql: str, params: tuple, score: int = 1):
        """Execute a write SQL statement with WAL logging and adaptive sync scoring."""
        with self._db_lock:
            cursor.execute(sql, params)
            self.transaction_logger.append(sql, params)
            if getattr(self, "_batch_depth", 0) > 0:
                self._pending_batch_score += score
            else:
                self.sync_manager.add_change(score)

    def _init_db(self):
        logger.debug(f"Initializing share database schema in {self.db_path}...")
        self._create_tables()

    def _create_tables(self):
        conn = self._get_conn()
        cursor = conn.cursor()

        cursor.execute("""
        CREATE TABLE IF NOT EXISTS shares (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            share_token TEXT UNIQUE NOT NULL,
            title TEXT NOT NULL,
            pkg_msg_id INTEGER NOT NULL,
            relay_channel_id INTEGER NOT NULL,
            item_count INTEGER NOT NULL DEFAULT 0,
            folder_count INTEGER NOT NULL DEFAULT 0,
            file_count INTEGER NOT NULL DEFAULT 0,
            total_size REAL NOT NULL DEFAULT 0,
            structure_preview_json TEXT NOT NULL DEFAULT '[]',
            created_at REAL NOT NULL
        )
        """)

        cursor.execute("""
        CREATE TABLE IF NOT EXISTS relay_files (
            file_hash TEXT PRIMARY KEY,
            size REAL NOT NULL DEFAULT 0,
            relay_chunk_msg_ids_json TEXT NOT NULL,
            relay_preview_msg_id INTEGER,
            preview_hash TEXT,
            created_at REAL NOT NULL
        )
        """)

        cursor.execute("""
        CREATE TABLE IF NOT EXISTS share_file_refs (
            share_id INTEGER NOT NULL,
            file_hash TEXT NOT NULL,
            PRIMARY KEY (share_id, file_hash),
            FOREIGN KEY (share_id) REFERENCES shares(id) ON DELETE CASCADE,
            FOREIGN KEY (file_hash) REFERENCES relay_files(file_hash) ON DELETE CASCADE
        )
        """)
        migrate_share_db(cursor)
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_share_file_refs_hash ON share_file_refs(file_hash)")
        conn.commit()

    def run_integrity_check(self) -> bool:
        """Execute PRAGMA integrity_check to verify share database health."""
        try:
            with self._db_lock:
                conn = self._get_conn()
                cursor = conn.cursor()
                cursor.execute("PRAGMA integrity_check;")
                rows = cursor.fetchall()
            if rows and len(rows) > 0 and str(rows[0][0]).lower() == "ok":
                return True
            logger.error("Share database integrity check failed.")
            return False
        except Exception as exc:
            logger.error(f"Error during share database integrity check: {exc}")
            return False

    def close(self) -> None:
        """Flush buffered WAL batches and close the in-memory share SQLite connection."""
        with self._db_lock:
            if hasattr(self, "transaction_logger") and self.transaction_logger and hasattr(self.transaction_logger, "flush_batch"):
                try:
                    self.transaction_logger.flush_batch()
                except Exception as exc:
                    logger.warning(f"Failed flushing share WAL batch during DB close: {exc}")
            if self._connection is not None:
                try:
                    self._connection.close()
                except Exception as exc:
                    logger.warning(f"Error closing share in-memory connection: {exc}")
                self._connection = None
            self._initialized = False
            if type(self)._instance is self:
                type(self)._instance = None

    def reset_in_memory_db(self) -> None:
        """Reset the in-memory share database and clear WAL logs for account isolation on logout."""
        with self._db_lock:
            if hasattr(self, "transaction_logger") and self.transaction_logger:
                self.transaction_logger.reset_logs()
            if self._connection is not None:
                try:
                    self._connection.close()
                except Exception as exc:
                    logger.warning(f"Error closing share in-memory connection during reset: {exc}")
                self._connection = None
            self._batch_depth = 0
            self._pending_batch_score = 0
            self._init_db()
