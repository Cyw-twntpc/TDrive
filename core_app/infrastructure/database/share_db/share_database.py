"""Independent in-memory SQLite database connection for share records and relay deduplication."""

import logging
import sqlite3
import threading
from typing import Optional

from core_app.infrastructure.database.in_memory_store import InMemorySqliteMixin
from core_app.infrastructure.database.main_db.transaction_logger import TransactionLogger
from core_app.infrastructure.database.sync_port import NoOpSyncManager, SyncManagerPort
from core_app.migrations import migrate_share_db

logger = logging.getLogger(__name__)


class ShareDatabaseConnection(InMemorySqliteMixin):
    """Thread-safe singleton managing the in-memory share DB, WAL log, and adaptive sync."""

    _DB_LABEL = "share"
    _SAVEPOINT_PREFIX = "tdrive_share"
    _instance = None
    _lock = threading.Lock()

    def __new__(cls, *args, **kwargs):
        if not cls._instance:
            with cls._lock:
                if not cls._instance:
                    cls._instance = super(ShareDatabaseConnection, cls).__new__(cls)
                    cls._instance._initialized = False
        return cls._instance

    def __init__(
        self,
        db_path: str = ":memory:",
        shared_state=None,
        sync_manager: Optional[SyncManagerPort] = None,
    ):
        if shared_state is not None:
            self.shared_state = shared_state

        if self._initialized:
            if sync_manager is not None:
                self.set_sync_manager(sync_manager)
            return

        self.db_path = db_path
        self._connection: Optional[sqlite3.Connection] = None
        self._db_lock = threading.RLock()
        self._batch_depth = 0
        self._pending_batch_score = 0
        self._savepoint_seq = 0
        self.transaction_logger = TransactionLogger(log_path="./file/user_data/share_pending_ops.bin")
        self.sync_manager = sync_manager if sync_manager is not None else NoOpSyncManager()
        self.shared_state = shared_state
        self._init_db()
        self._initialized = True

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
