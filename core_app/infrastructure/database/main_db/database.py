import logging
import sqlite3
import threading
import time
from typing import Optional

from core_app.infrastructure.database.in_memory_store import InMemorySqliteMixin
from core_app.infrastructure.database.main_db.transaction_logger import TransactionLogger
from core_app.infrastructure.database.sync_port import NoOpSyncManager, SyncManagerPort
from core_app.migrations import migrate_main_db

logger = logging.getLogger(__name__)

SHARED_ROOT_INTERNAL_NAME = "__TDRIVE_SHARED_ROOT__"
FOLDER_TYPE_NORMAL = "normal"
FOLDER_TYPE_SHARED_ROOT = "shared_root"
FOLDER_TYPE_SHARED_IMPORT = "shared_import"


class DatabaseConnection(InMemorySqliteMixin):
    _DB_LABEL = "main"
    _SAVEPOINT_PREFIX = "tdrive"
    _instance = None
    _lock = threading.Lock()

    def __new__(cls, *args, **kwargs):
        if not cls._instance:
            with cls._lock:
                if not cls._instance:
                    cls._instance = super(DatabaseConnection, cls).__new__(cls)
                    cls._instance._initialized = False
        return cls._instance

    def __init__(self, db_path=":memory:", shared_state=None, sync_manager: Optional[SyncManagerPort] = None):
        if shared_state is not None:
            self.shared_state = shared_state

        # Only initialize once
        if self._initialized:
            if sync_manager is not None:
                self.set_sync_manager(sync_manager)
            if getattr(self, "shared_state", None) and getattr(self.shared_state, "group_id", None) is not None:
                self._seed_default_data()
            return

        self.db_path = db_path  # Should be ':memory:' for production as per requirement
        self._connection: Optional[sqlite3.Connection] = None
        self._db_lock = threading.RLock()
        self._batch_depth = 0
        self._pending_batch_score = 0
        self._savepoint_seq = 0
        self.transaction_logger = TransactionLogger()
        self.sync_manager = sync_manager if sync_manager is not None else NoOpSyncManager()
        self.shared_state = shared_state
        self._init_db()
        self._initialized = True

    def _init_db(self):
        logger.debug(f"Initializing database schema in {self.db_path}...")
        self._create_tables()
        self._seed_default_data()
        self._create_triggers()

    def _create_tables(self):
        conn = self._get_conn()
        cursor = conn.cursor()

        # Folder hierarchy table
        cursor.execute("""
        CREATE TABLE IF NOT EXISTS folders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            parent_id INTEGER,
            name TEXT NOT NULL,
            total_size REAL DEFAULT 0,
            modif_date REAL,
            thumbs_db_msg_id INTEGER,
            thumbs_db_hash TEXT,
            folder_type TEXT DEFAULT 'normal',
            icon_data TEXT DEFAULT NULL,
            FOREIGN KEY (parent_id) REFERENCES folders (id) ON DELETE CASCADE,
            UNIQUE (parent_id, name)
        )
        """)

        # Files table (Content Entity)
        cursor.execute("""
        CREATE TABLE IF NOT EXISTS files (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            hash TEXT UNIQUE NOT NULL,
            size REAL NOT NULL,
            preview_msg_id INTEGER,
            preview_hash TEXT,
            preview_ver INTEGER DEFAULT NULL,
            format_ver TEXT DEFAULT NULL,
            source_hash TEXT DEFAULT NULL,
            map_msg_id INTEGER,
            thumb_src_folder_id INTEGER REFERENCES folders(id) ON DELETE SET NULL,
            has_thumb BOOLEAN DEFAULT 0,
            thumb_pack_msg_id INTEGER DEFAULT NULL,
            thumb_offset INTEGER DEFAULT NULL,
            thumb_length INTEGER DEFAULT NULL,
            map_sender_id INTEGER DEFAULT NULL
        )
        """)

        # Immutable thumbnail pack registry
        cursor.execute("""
        CREATE TABLE IF NOT EXISTS thumb_packs (
            msg_id INTEGER PRIMARY KEY,
            pack_hash TEXT NOT NULL,
            total_entries INTEGER NOT NULL,
            total_bytes INTEGER NOT NULL,
            created_at REAL NOT NULL
        )
        """)

        # File-Folder Mapping table
        cursor.execute("""
        CREATE TABLE IF NOT EXISTS file_folder_map (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            folder_id INTEGER NOT NULL,
            file_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            modif_date REAL,
            FOREIGN KEY (folder_id) REFERENCES folders (id) ON DELETE CASCADE,
            FOREIGN KEY (file_id) REFERENCES files (id) ON DELETE RESTRICT,
            UNIQUE (folder_id, name)
        )
        """)

        # Trash Metadata
        cursor.execute("""
        CREATE TABLE IF NOT EXISTS trash_metadata (
            item_id INTEGER NOT NULL,
            item_type TEXT NOT NULL, -- 'file' or 'folder'
            original_parent_id INTEGER,
            original_name TEXT NOT NULL,
            trashed_date REAL NOT NULL,
            PRIMARY KEY (item_id, item_type)
        )
        """)

        # Worker Bots (Bot Token Pool)
        cursor.execute("""
        CREATE TABLE IF NOT EXISTS worker_bots (
            bot_id INTEGER PRIMARY KEY,
            token TEXT UNIQUE NOT NULL,
            username TEXT NOT NULL,
            group_joined BOOLEAN DEFAULT 0
        )
        """)

        # Storage Groups table
        cursor.execute("""
        CREATE TABLE IF NOT EXISTS storage_groups (
            group_index INTEGER PRIMARY KEY,
            telegram_group_id INTEGER NOT NULL UNIQUE,
            group_name TEXT NOT NULL,
            created_at TEXT NOT NULL,
            msg_count INTEGER DEFAULT 0,
            is_active INTEGER DEFAULT 0
        );
        """)
        migrate_main_db(cursor)
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_storage_groups_tg_id ON storage_groups(telegram_group_id);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_storage_groups_active ON storage_groups(is_active);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_ffm_file_id ON file_folder_map(file_id);")
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_files_thumb_src ON files(thumb_src_folder_id) WHERE thumb_src_folder_id IS NOT NULL;"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_files_thumb_pack ON files(thumb_pack_msg_id) WHERE thumb_pack_msg_id IS NOT NULL;"
        )
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_files_format_ver ON files(format_ver);")
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_files_source_hash ON files(source_hash) WHERE source_hash IS NOT NULL;"
        )
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_trash_date ON trash_metadata(trashed_date);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_trash_type_item ON trash_metadata(item_type, item_id);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_folders_type ON folders(folder_type);")
        cursor.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_folders_root_name ON folders(name) WHERE parent_id IS NULL;"
        )

        # --- FTS5 Search Index (isolated in temp schema to keep main pages pure for TDDB diffs) ---
        cursor.execute("""
        CREATE VIRTUAL TABLE IF NOT EXISTS temp.search_index USING fts5(
            name, 
            item_type UNINDEXED, 
            item_id UNINDEXED, 
            folder_id UNINDEXED, 
            tokenize='porter unicode61'
        )
        """)
        conn.commit()

    def _seed_default_data(self):
        """Inserts mandatory root objects if they don't exist."""
        with self._db_lock:
            conn = self._get_conn()
            cursor = conn.cursor()

            # Init Root
            cursor.execute("SELECT id FROM folders WHERE parent_id IS NULL AND name = 'TDrive'")
            root_row = cursor.fetchone()
            if root_row is None:
                cursor.execute(
                    "INSERT INTO folders (parent_id, name, modif_date) VALUES (?, ?, ?)", (None, "TDrive", time.time())
                )
                tdrive_root_id = cursor.lastrowid
            else:
                tdrive_root_id = root_row[0]

            # Init Special Imported Shares Root Folder
            cursor.execute(
                "SELECT id FROM folders WHERE parent_id = ? AND folder_type = ?",
                (tdrive_root_id, FOLDER_TYPE_SHARED_ROOT),
            )
            if cursor.fetchone() is None:
                cursor.execute(
                    "INSERT INTO folders (parent_id, name, modif_date, total_size, folder_type, icon_data) VALUES (?, ?, ?, ?, ?, ?)",
                    (tdrive_root_id, SHARED_ROOT_INTERNAL_NAME, time.time(), 0, FOLDER_TYPE_SHARED_ROOT, None),
                )

            # Init Recycle Bin
            cursor.execute("SELECT id FROM folders WHERE parent_id IS NULL AND name = 'Recycle Bin'")
            if cursor.fetchone() is None:
                cursor.execute(
                    "INSERT INTO folders (parent_id, name, modif_date, total_size) VALUES (?, ?, ?, ?)",
                    (None, "Recycle Bin", time.time(), 0),
                )

            # Seed Storage Groups if empty and self.shared_state.group_id is set
            if getattr(self, "shared_state", None) and getattr(self.shared_state, "group_id", None) is not None:
                cursor.execute("SELECT COUNT(*) FROM storage_groups")
                row = cursor.fetchone()
                if row and row[0] == 0:
                    tg_id = self.shared_state.group_id
                    now_str = time.strftime("%Y-%m-%d %H:%M:%S")
                    raw_grp_idx = getattr(self.shared_state, "active_group_index", None)
                    grp_idx = raw_grp_idx if isinstance(raw_grp_idx, int) and raw_grp_idx >= 1 else 1
                    cursor.execute(
                        "INSERT OR IGNORE INTO storage_groups (group_index, telegram_group_id, group_name, created_at, msg_count, is_active) VALUES (?, ?, ?, ?, ?, ?)",
                        (grp_idx, tg_id, "Default Storage Group", now_str, 0, 1),
                    )

            conn.commit()

    def _create_triggers(self):
        conn = self._get_conn()
        cursor = conn.cursor()

        for trig in ("folders_ai", "folders_ad", "folders_au", "files_ai", "files_ad", "files_au"):
            cursor.execute(f"DROP TRIGGER IF EXISTS temp.{trig}")

        # TEMP triggers mirror main table mutations into temp.search_index without touching main pages.
        cursor.execute("""
        CREATE TEMP TRIGGER IF NOT EXISTS folders_ai AFTER INSERT ON main.folders BEGIN
            INSERT INTO search_index(rowid, name, item_type, item_id, folder_id) 
            VALUES ((new.id << 1), new.name, 'folder', new.id, new.parent_id);
        END;
        """)
        cursor.execute("""
        CREATE TEMP TRIGGER IF NOT EXISTS folders_ad AFTER DELETE ON main.folders BEGIN
            DELETE FROM search_index WHERE rowid = (old.id << 1);
        END;
        """)
        cursor.execute("""
        CREATE TEMP TRIGGER IF NOT EXISTS folders_au AFTER UPDATE OF name, parent_id ON main.folders BEGIN
            UPDATE search_index SET name=new.name, folder_id=new.parent_id 
            WHERE rowid = (new.id << 1);
        END;
        """)
        # Triggers for Files (file_folder_map) using deterministic FTS5 rowid ((id << 1) | 1)
        cursor.execute("""
        CREATE TEMP TRIGGER IF NOT EXISTS files_ai AFTER INSERT ON main.file_folder_map BEGIN
            INSERT INTO search_index(rowid, name, item_type, item_id, folder_id) 
            VALUES (((new.id << 1) | 1), new.name, 'file', new.id, new.folder_id);
        END;
        """)
        cursor.execute("""
        CREATE TEMP TRIGGER IF NOT EXISTS files_ad AFTER DELETE ON main.file_folder_map BEGIN
            DELETE FROM search_index WHERE rowid = ((old.id << 1) | 1);
        END;
        """)
        cursor.execute("""
        CREATE TEMP TRIGGER IF NOT EXISTS files_au AFTER UPDATE OF name, folder_id ON main.file_folder_map BEGIN
            UPDATE search_index SET name=new.name, folder_id=new.folder_id 
            WHERE rowid = ((new.id << 1) | 1);
        END;
        """)
        conn.commit()

    def rebuild_search_index(self):
        """Manually rebuilds the temp-schema FTS5 search index."""
        with self._db_lock:
            conn = self._get_conn()
            with conn:
                conn.execute("""
                CREATE VIRTUAL TABLE IF NOT EXISTS temp.search_index USING fts5(
                    name,
                    item_type UNINDEXED,
                    item_id UNINDEXED,
                    folder_id UNINDEXED,
                    tokenize='porter unicode61'
                )
                """)
                conn.execute("DELETE FROM temp.search_index")
                conn.execute("""
                    INSERT INTO temp.search_index(rowid, name, item_type, item_id, folder_id)
                    SELECT (id << 1), name, 'folder', id, parent_id FROM main.folders
                """)
                conn.execute("""
                    INSERT INTO temp.search_index(rowid, name, item_type, item_id, folder_id)
                    SELECT ((id << 1) | 1), name, 'file', id, folder_id FROM main.file_folder_map
                """)
                logger.info("Search index rebuilt manually.")
