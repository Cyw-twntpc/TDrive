import contextlib
import sqlite3
import logging
from core_app.application.sync.sync_manager import SyncManager
import threading
import time
from core_app.infrastructure.database.main_db.transaction_logger import TransactionLogger
from core_app.migrations import migrate_main_db

logger = logging.getLogger(__name__)

SHARED_ROOT_INTERNAL_NAME = "__TDRIVE_SHARED_ROOT__"
FOLDER_TYPE_NORMAL = "normal"
FOLDER_TYPE_SHARED_ROOT = "shared_root"
FOLDER_TYPE_SHARED_IMPORT = "shared_import"

class DatabaseConnection:
    _instance = None
    _lock = threading.Lock()
    def __new__(cls, *args, **kwargs):
        if not cls._instance:
            with cls._lock:
                if not cls._instance:
                    cls._instance = super(DatabaseConnection, cls).__new__(cls)
                    cls._instance._initialized = False
        return cls._instance

    def __init__(self, db_path=':memory:', shared_state=None):
        if shared_state is not None:
            self.shared_state = shared_state

        # Only initialize once
        if self._initialized:
            if getattr(self, 'shared_state', None) and getattr(self.shared_state, 'group_id', None) is not None:
                self._seed_default_data()
            return
            
        self.db_path = db_path # Should be ':memory:' for production as per requirement
        self._connection = None
        self._db_lock = threading.RLock()
        self._batch_depth = 0
        self._pending_batch_score = 0
        self._savepoint_seq = 0
        self.transaction_logger = TransactionLogger()
        self.sync_manager = SyncManager()
        self.shared_state = shared_state
        self._init_db()
        self._initialized = True

    def _get_conn(self, db_path=None):
        """
        In memory mode, we must return the SAME connection instance every time.
        If db_path is provided (e.g. for checking old file DBs), we create a new connection.
        """
        if db_path and db_path != ':memory:':
            conn = sqlite3.connect(db_path, cached_statements=0)
            conn.row_factory = sqlite3.Row
            conn.execute('PRAGMA journal_mode=WAL;')
            return conn

        if self._connection is None:
            self._connection = sqlite3.connect(':memory:', check_same_thread=False, cached_statements=100)
            self._connection.row_factory = sqlite3.Row
            self._connection.execute('PRAGMA foreign_keys = ON')
            self._connection.execute('PRAGMA temp_store = MEMORY')
            self._connection.execute('PRAGMA cache_size = -16384')
        
        return self._connection

    @contextlib.contextmanager
    def locked_connection(self):
        """Acquire the shared database RLock and yield the active connection."""
        with self._db_lock:
            yield self._get_conn()

    @contextlib.contextmanager
    def transaction(self):
        """Execute a repository write unit atomically with WAL logging (using SAVEPOINT inside outer batch_write)."""
        with self._db_lock:
            conn = self._get_conn()
            if getattr(self, '_batch_depth', 0) > 0:
                self._savepoint_seq = getattr(self, '_savepoint_seq', 0) + 1
                sp_name = f"tdrive_sp_{self._savepoint_seq}"
                conn.execute(f"SAVEPOINT {sp_name}")
                try:
                    with self.transaction_logger.batch():
                        yield conn
                except BaseException:
                    try:
                        conn.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                        conn.execute(f"RELEASE SAVEPOINT {sp_name}")
                    except sqlite3.Error as rb_err:
                        logger.warning(f"Savepoint rollback failed in transaction: {rb_err}")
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
                        logger.warning(f"Rollback failed in transaction: {rb_err}")
                    raise

    @contextlib.contextmanager
    def batch_write(self):
        """Coalesce WAL fsyncs and SyncManager notifications across bulk DB mutations."""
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
                    logger.error("batch_write entered with an active external transaction; isolating with SAVEPOINT.")
                    self._savepoint_seq = getattr(self, '_savepoint_seq', 0) + 1
                    sp_name = f"tdrive_batch_sp_{self._savepoint_seq}"
                    conn.execute(f"SAVEPOINT {sp_name}")
            else:
                self._savepoint_seq = getattr(self, '_savepoint_seq', 0) + 1
                sp_name = f"tdrive_batch_sp_{self._savepoint_seq}"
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
                        logger.warning(f"Rollback failed in batch_write: {rb_err}")
                elif sp_name is not None:
                    self._pending_batch_score = prev_score
                    try:
                        c = self._get_conn()
                        c.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                        c.execute(f"RELEASE SAVEPOINT {sp_name}")
                    except sqlite3.Error as rb_err:
                        logger.warning(f"Savepoint rollback failed in batch_write: {rb_err}")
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
        """Executes write operation with Write-Ahead Logging (WAL) pattern."""
        with self._db_lock:
            cursor.execute(sql, params)
            self.transaction_logger.append(sql, params)
            if getattr(self, '_batch_depth', 0) > 0:
                self._pending_batch_score += score
            else:
                self.sync_manager.add_change(score)

    def _init_db(self):
        logger.debug(f"Initializing database schema in {self.db_path}...")
        self._create_tables()
        self._seed_default_data()
        self._create_triggers()

    def _create_tables(self):
        conn = self._get_conn()
        cursor = conn.cursor()

        # Folder hierarchy table
        cursor.execute('''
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
        ''')

        # Files table (Content Entity)
        cursor.execute('''
        CREATE TABLE IF NOT EXISTS files (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            hash TEXT UNIQUE NOT NULL,
            size REAL NOT NULL,
            preview_msg_id INTEGER,
            preview_hash TEXT,
            map_msg_id INTEGER,
            thumb_src_folder_id INTEGER REFERENCES folders(id) ON DELETE SET NULL,
            has_thumb BOOLEAN DEFAULT 0
        )
        ''')

        # File-Folder Mapping table
        cursor.execute('''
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
        ''')

        # Trash Metadata
        cursor.execute('''
        CREATE TABLE IF NOT EXISTS trash_metadata (
            item_id INTEGER NOT NULL,
            item_type TEXT NOT NULL, -- 'file' or 'folder'
            original_parent_id INTEGER,
            original_name TEXT NOT NULL,
            trashed_date REAL NOT NULL,
            PRIMARY KEY (item_id, item_type)
        )
        ''')
        
        # Worker Bots (Bot Token Pool)
        cursor.execute('''
        CREATE TABLE IF NOT EXISTS worker_bots (
            bot_id INTEGER PRIMARY KEY,
            token TEXT UNIQUE NOT NULL,
            username TEXT NOT NULL,
            group_joined BOOLEAN DEFAULT 0
        )
        ''')

        # Storage Groups table
        cursor.execute('''
        CREATE TABLE IF NOT EXISTS storage_groups (
            group_index INTEGER PRIMARY KEY,
            telegram_group_id INTEGER NOT NULL UNIQUE,
            group_name TEXT NOT NULL,
            created_at TEXT NOT NULL,
            msg_count INTEGER DEFAULT 0,
            is_active INTEGER DEFAULT 0
        );
        ''')
        migrate_main_db(cursor)
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_storage_groups_tg_id ON storage_groups(telegram_group_id);')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_storage_groups_active ON storage_groups(is_active);')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_ffm_file_id ON file_folder_map(file_id);')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_files_thumb_src ON files(thumb_src_folder_id) WHERE thumb_src_folder_id IS NOT NULL;')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_trash_date ON trash_metadata(trashed_date);')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_trash_type_item ON trash_metadata(item_type, item_id);')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_folders_type ON folders(folder_type);')
        cursor.execute('CREATE UNIQUE INDEX IF NOT EXISTS idx_folders_root_name ON folders(name) WHERE parent_id IS NULL;')
        
        # --- FTS5 Search Index ---
        # Create virtual table for full-text search
        cursor.execute('''
        CREATE VIRTUAL TABLE IF NOT EXISTS search_index USING fts5(
            name, 
            item_type UNINDEXED, 
            item_id UNINDEXED, 
            folder_id UNINDEXED, 
            tokenize='porter unicode61'
        )
        ''')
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
                cursor.execute("INSERT INTO folders (parent_id, name, modif_date) VALUES (?, ?, ?)", 
                               (None, 'TDrive', time.time()))
                tdrive_root_id = cursor.lastrowid
            else:
                tdrive_root_id = root_row[0]

            # Init Special Imported Shares Root Folder
            cursor.execute(
                "SELECT id FROM folders WHERE parent_id = ? AND folder_type = ?",
                (tdrive_root_id, FOLDER_TYPE_SHARED_ROOT)
            )
            if cursor.fetchone() is None:
                cursor.execute(
                    "INSERT INTO folders (parent_id, name, modif_date, total_size, folder_type, icon_data) VALUES (?, ?, ?, ?, ?, ?)",
                    (tdrive_root_id, SHARED_ROOT_INTERNAL_NAME, time.time(), 0, FOLDER_TYPE_SHARED_ROOT, None)
                )

            # Init Recycle Bin
            cursor.execute("SELECT id FROM folders WHERE parent_id IS NULL AND name = 'Recycle Bin'")
            if cursor.fetchone() is None:
                cursor.execute("INSERT INTO folders (parent_id, name, modif_date, total_size) VALUES (?, ?, ?, ?)", 
                               (None, 'Recycle Bin', time.time(), 0))

            # Seed Storage Groups if empty and self.shared_state.group_id is set
            if getattr(self, 'shared_state', None) and getattr(self.shared_state, 'group_id', None) is not None:
                cursor.execute("SELECT COUNT(*) FROM storage_groups")
                row = cursor.fetchone()
                if row and row[0] == 0:
                    tg_id = self.shared_state.group_id
                    now_str = time.strftime('%Y-%m-%d %H:%M:%S')
                    raw_grp_idx = getattr(self.shared_state, 'active_group_index', None)
                    grp_idx = raw_grp_idx if isinstance(raw_grp_idx, int) and raw_grp_idx >= 1 else 1
                    cursor.execute(
                        "INSERT OR IGNORE INTO storage_groups (group_index, telegram_group_id, group_name, created_at, msg_count, is_active) VALUES (?, ?, ?, ?, ?, ?)",
                        (grp_idx, tg_id, "Default Storage Group", now_str, 0, 1)
                    )

            conn.commit()


    def _create_triggers(self):
        conn = self._get_conn()
        cursor = conn.cursor()
        
        for trig in ('folders_ai', 'folders_ad', 'folders_au', 'files_ai', 'files_ad', 'files_au'):
            cursor.execute(f'DROP TRIGGER IF EXISTS {trig}')

        # Triggers for Folders using deterministic FTS5 rowid (id << 1) for O(log N) updates/deletes
        cursor.execute('''
        CREATE TRIGGER IF NOT EXISTS folders_ai AFTER INSERT ON folders BEGIN
            INSERT INTO search_index(rowid, name, item_type, item_id, folder_id) 
            VALUES ((new.id << 1), new.name, 'folder', new.id, new.parent_id);
        END;
        ''')
        cursor.execute('''
        CREATE TRIGGER IF NOT EXISTS folders_ad AFTER DELETE ON folders BEGIN
            DELETE FROM search_index WHERE rowid = (old.id << 1);
        END;
        ''')
        cursor.execute('''
        CREATE TRIGGER IF NOT EXISTS folders_au AFTER UPDATE OF name, parent_id ON folders BEGIN
            UPDATE search_index SET name=new.name, folder_id=new.parent_id 
            WHERE rowid = (new.id << 1);
        END;
        ''')
        # Triggers for Files (file_folder_map) using deterministic FTS5 rowid ((id << 1) | 1)
        cursor.execute('''
        CREATE TRIGGER IF NOT EXISTS files_ai AFTER INSERT ON file_folder_map BEGIN
            INSERT INTO search_index(rowid, name, item_type, item_id, folder_id) 
            VALUES (((new.id << 1) | 1), new.name, 'file', new.id, new.folder_id);
        END;
        ''')
        cursor.execute('''
        CREATE TRIGGER IF NOT EXISTS files_ad AFTER DELETE ON file_folder_map BEGIN
            DELETE FROM search_index WHERE rowid = ((old.id << 1) | 1);
        END;
        ''')
        cursor.execute('''
        CREATE TRIGGER IF NOT EXISTS files_au AFTER UPDATE OF name, folder_id ON file_folder_map BEGIN
            UPDATE search_index SET name=new.name, folder_id=new.folder_id 
            WHERE rowid = ((new.id << 1) | 1);
        END;
        ''')
        conn.commit()

    def rebuild_search_index(self):
        """Manually rebuilds the FTS5 search index."""
        with self._db_lock:
            conn = self._get_conn()
            with conn:
                conn.execute("DELETE FROM search_index")
                conn.execute("""
                    INSERT INTO search_index(rowid, name, item_type, item_id, folder_id)
                    SELECT (id << 1), name, 'folder', id, parent_id FROM folders
                """)
                conn.execute("""
                    INSERT INTO search_index(rowid, name, item_type, item_id, folder_id)
                    SELECT ((id << 1) | 1), name, 'file', id, folder_id FROM file_folder_map
                """)
                logger.info("Search index rebuilt manually.")

    def run_integrity_check(self) -> bool:
        """Executes PRAGMA integrity_check to verify database health."""
        try:
            with self._db_lock:
                conn = self._get_conn()
                cursor = conn.cursor()
                cursor.execute("PRAGMA integrity_check;")
                rows = cursor.fetchall()
            
            # integrity_check returns a single row with 'ok' if healthy
            if rows and len(rows) > 0:
                result = rows[0][0]
                if str(result).lower() == 'ok':
                    return True
                else:
                    errors = [str(r[0]) for r in rows]
                    logger.error(f"Database integrity check failed: {errors}")
                    return False
            return False
        except Exception as e:
            logger.error(f"Error during database integrity check: {e}")
            return False

    def close(self) -> None:
        """Flush buffered WAL batches and close the in-memory SQLite connection."""
        with self._db_lock:
            if hasattr(self, "transaction_logger") and self.transaction_logger and hasattr(self.transaction_logger, "flush_batch"):
                try:
                    self.transaction_logger.flush_batch()
                except Exception as exc:
                    logger.warning(f"Failed flushing WAL batch during DB close: {exc}")
            if self._connection is not None:
                try:
                    self._connection.close()
                except Exception as exc:
                    logger.warning(f"Error closing in-memory database connection: {exc}")
                self._connection = None
            self._initialized = False
            if type(self)._instance is self:
                type(self)._instance = None

    def reset_in_memory_db(self) -> None:
        """Reset the in-memory database and clear WAL logs for account isolation on logout."""
        with self._db_lock:
            if hasattr(self, 'transaction_logger') and self.transaction_logger and hasattr(self.transaction_logger, 'reset_logs'):
                self.transaction_logger.reset_logs()
            if self._connection is not None:
                try:
                    self._connection.close()
                except Exception as e:
                    logger.warning(f"Error closing in-memory connection during reset: {e}")
                self._connection = None
            self._batch_depth = 0
            self._pending_batch_score = 0
            self._init_db()

