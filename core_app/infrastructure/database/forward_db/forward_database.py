"""Independent in-memory SQLite database connection for Telegram zero-traffic forward vault records."""

import logging
import sqlite3
import threading
from typing import Optional

from core_app.infrastructure.database.in_memory_store import InMemorySqliteMixin
from core_app.infrastructure.database.main_db.transaction_logger import TransactionLogger
from core_app.infrastructure.database.sync_port import NoOpSyncManager, SyncManagerPort
from core_app.migrations import migrate_forward_db

logger = logging.getLogger(__name__)


class ForwardDatabaseConnection(InMemorySqliteMixin):
    """Thread-safe singleton managing the in-memory forward DB, WAL log, and adaptive sync."""

    _DB_LABEL = "forward"
    _SAVEPOINT_PREFIX = "tdrive_fwd"
    _instance = None
    _lock = threading.Lock()

    def __new__(cls, *args, **kwargs):
        if not cls._instance:
            with cls._lock:
                if not cls._instance:
                    cls._instance = super(ForwardDatabaseConnection, cls).__new__(cls)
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
        self.transaction_logger = TransactionLogger(log_path="./file/user_data/forward_pending_ops.bin")
        self.sync_manager = sync_manager if sync_manager is not None else NoOpSyncManager()
        self.shared_state = shared_state
        self._init_db()
        self._initialized = True

    def _init_db(self):
        logger.debug(f"Initializing forward database schema in {self.db_path}...")
        self._create_tables()

    def _create_tables(self):
        conn = self._get_conn()
        cursor = conn.cursor()

        cursor.execute("""
        CREATE TABLE IF NOT EXISTS forward_channels (
            channel_index INTEGER PRIMARY KEY,
            telegram_channel_id INTEGER NOT NULL UNIQUE,
            channel_title TEXT NOT NULL,
            created_at REAL NOT NULL,
            msg_count INTEGER DEFAULT 0,
            is_active INTEGER DEFAULT 1
        )
        """)

        cursor.execute("""
        CREATE TABLE IF NOT EXISTS forwarded_media (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            forward_key TEXT NOT NULL UNIQUE,
            channel_index INTEGER NOT NULL,
            forward_msg_id INTEGER NOT NULL,
            src_chat_id INTEGER NOT NULL,
            src_msg_id INTEGER NOT NULL,
            tg_file_unique_id TEXT,
            media_type TEXT NOT NULL,
            mime_type TEXT,
            duration_sec REAL DEFAULT 0,
            width INTEGER DEFAULT 0,
            height INTEGER DEFAULT 0,
            file_size INTEGER NOT NULL,
            created_at REAL NOT NULL,
            FOREIGN KEY (channel_index) REFERENCES forward_channels(channel_index)
        )
        """)

        migrate_forward_db(cursor)
        cursor.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_fwd_key "
            "ON forwarded_media(forward_key)"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_fwd_unique_id "
            "ON forwarded_media(tg_file_unique_id) WHERE tg_file_unique_id IS NOT NULL"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_fwd_src_msg "
            "ON forwarded_media(src_chat_id, src_msg_id)"
        )
        conn.commit()
