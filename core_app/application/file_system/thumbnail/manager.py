import base64
import logging
import os
import shutil  # noqa: F401 - kept for backward-compatible test monkeypatching
import sqlite3
import threading
import time
from typing import Dict, Optional

from core_app.core.settings_manager import SettingsManager
from core_app.infrastructure.database.main_db.database import DatabaseConnection

from . import pack_codec
from ..preview_cache_manager import PreviewCacheManager

logger = logging.getLogger(__name__)

MAX_THUMBS_CACHE_SIZE = 200 * 1024 * 1024  # 200 MB
MIN_FREE_DISK_BYTES = 512 * 1024 * 1024    # 512 MB disk reserve watermark


class ThumbnailManager:
    """
    Facade over PreviewCacheManager's unified thumbnail_cache.

    Local thumbnail CRUD is delegated to an attached PreviewCacheManager instance.
    Legacy local_thumbs.db handling (folder sync markers and corrupt backup salvage)
    is preserved for backward compatibility and isolated unit tests.
    """

    def __init__(
        self,
        db_path: str = "./file/user_data/local_thumbs.db",
        max_cache_bytes: int = MAX_THUMBS_CACHE_SIZE,
        preview_cache: Optional[PreviewCacheManager] = None,
    ):
        if db_path in (
            "./file/user_data/local_thumbs.db",
            "file/user_data/local_thumbs.db",
            os.path.abspath("./file/user_data/local_thumbs.db"),
            os.path.abspath("file/user_data/local_thumbs.db"),
        ):
            db_path = os.path.join(SettingsManager().settings_dir, "local_thumbs.db")
        self.db_path = db_path
        self._max_cache_bytes_value = int(max_cache_bytes)
        self._lock = threading.RLock()
        self._db_handler = DatabaseConnection()
        self.conn: Optional[sqlite3.Connection] = None
        self._cached_total_bytes: int = 0
        self._pending_access_updates: Dict[int, float] = {}
        self._last_access_flush: float = time.monotonic()
        self._folder_versions_memory: Dict[int, int] = {}
        self._shared_preview_cache = preview_cache is not None
        self._preview_cache: Optional[PreviewCacheManager] = None
        self.preview_cache: Optional[PreviewCacheManager] = None

        if preview_cache is not None:
            # Preserve legacy folder sync markers before the legacy DB file is renamed.
            self._load_legacy_folder_versions_best_effort()
            # One-time import of legacy local_thumbs.db rows into the unified cache.
            try:
                from core_app.migrations import migrate_local_thumbs_db_to_preview_cache

                migrate_local_thumbs_db_to_preview_cache(self.db_path, preview_cache)
            except Exception as exc:
                logger.warning("Legacy local_thumbs.db migration skipped: %s", exc)
            self._preview_cache = preview_cache
            self.preview_cache = preview_cache
        else:
            self._init_local_db()
            self._preview_cache = PreviewCacheManager(
                db_path=self.db_path,
                thumbnail_disk_quota_bytes=self._max_cache_bytes_value,
            )
            self.preview_cache = self._preview_cache
            self._sync_legacy_thumbnails_to_preview_cache()

    @property
    def _max_cache_bytes(self) -> int:
        return self._max_cache_bytes_value

    @_max_cache_bytes.setter
    def _max_cache_bytes(self, value: int) -> None:
        self._max_cache_bytes_value = max(0, int(value))
        pc = getattr(self, "_preview_cache", None)
        if pc is not None:
            pc._thumbnail_disk_quota_bytes = self._max_cache_bytes_value

    def _load_legacy_folder_versions_best_effort(self) -> None:
        """Read folder sync markers from legacy local_thumbs.db before it is renamed."""
        if not self.db_path or self.db_path == ":memory:" or not os.path.isfile(self.db_path):
            return
        src_conn: Optional[sqlite3.Connection] = None
        try:
            src_conn = sqlite3.connect(self.db_path, timeout=5)
            rows = src_conn.execute(
                "SELECT folder_id, thumbs_db_msg_id FROM folder_thumbs_sync"
            ).fetchall()
            for fid, mid in rows:
                self._folder_versions_memory[int(fid)] = int(mid)
        except sqlite3.Error:
            pass
        finally:
            if src_conn is not None:
                try:
                    src_conn.close()
                except sqlite3.Error:
                    pass

    def _sync_legacy_thumbnails_to_preview_cache(self) -> None:
        """Copy rows salvaged into legacy local_thumbs into the unified thumbnail cache."""
        if not self.conn or self._preview_cache is None:
            return
        try:
            rows = self.conn.execute("SELECT file_id, thumb_data FROM local_thumbs").fetchall()
            batch = {int(fid): bytes(blob) for fid, blob in rows if blob}
            if batch:
                self._preview_cache.put_thumbnails_batch(batch)
        except Exception as exc:
            logger.debug("Legacy thumbnail sync to preview cache skipped: %s", exc)

    @staticmethod
    def _now_julianday() -> float:
        return (time.time() / 86400.0) + 2440587.5

    @staticmethod
    def _is_corruption_error(exc: sqlite3.DatabaseError) -> bool:
        """Return True when a sqlite3.DatabaseError indicates a corrupt or non-SQLite cache file."""
        msg = str(exc).lower()
        return any(token in msg for token in ("malformed", "not a database", "corrupt"))

    def _quarantine_corrupt_db_locked(self) -> Optional[str]:
        """Close the broken connection, quarantine corrupt cache files, and return the main backup path."""
        if self.conn is not None:
            try:
                self.conn.close()
            except sqlite3.Error as close_exc:
                logger.debug("Ignored error closing corrupt thumbnail DB: %s", close_exc)
            self.conn = None

        if self.db_path == ":memory:":
            return None

        timestamp = int(time.time())
        main_backup_path: Optional[str] = None
        for suffix in ("", "-wal", "-shm"):
            src = f"{self.db_path}{suffix}"
            if not os.path.exists(src):
                continue
            dst = f"{self.db_path}.corrupt.{timestamp}{suffix}"
            try:
                os.replace(src, dst)
                logger.warning("Quarantined corrupt thumbnail cache file: %s -> %s", src, dst)
                if suffix == "":
                    main_backup_path = dst
            except OSError as move_exc:
                logger.warning("Failed to quarantine %s (%s); removing instead.", src, move_exc)
                try:
                    os.remove(src)
                except OSError as remove_exc:
                    logger.error("Failed to remove corrupt thumbnail cache file %s: %s", src, remove_exc)
        return main_backup_path

    def _find_unrecovered_corrupt_backup_locked(self) -> Optional[str]:
        """Return the newest unrecovered '<db>.corrupt.<ts>' backup path in the cache directory, if any."""
        if self.db_path == ":memory:":
            return None
        cache_dir = os.path.dirname(os.path.abspath(self.db_path))
        prefix = f"{os.path.basename(self.db_path)}.corrupt."
        if not os.path.isdir(cache_dir):
            return None
        candidates: list[tuple[float, str]] = []
        try:
            for entry in os.listdir(cache_dir):
                if not entry.startswith(prefix):
                    continue
                if entry.endswith(("-wal", "-shm", ".recovered")):
                    continue
                full_path = os.path.join(cache_dir, entry)
                if not os.path.isfile(full_path):
                    continue
                try:
                    mtime = os.path.getmtime(full_path)
                except OSError:
                    mtime = 0.0
                candidates.append((mtime, full_path))
        except OSError as exc:
            logger.debug("Failed scanning for corrupt thumbnail backups in '%s': %s", cache_dir, exc)
            return None
        if not candidates:
            return None
        candidates.sort(key=lambda item: (item[0], item[1]))
        return candidates[-1][1]

    def _salvage_from_corrupt_db_locked(self, corrupt_db_path: str) -> int:
        """Salvage readable thumbnails and sync markers row-by-row from a quarantined corrupt DB."""
        if not self.conn or not corrupt_db_path or not os.path.isfile(corrupt_db_path):
            return 0
        salvaged = 0
        skipped = 0
        src_conn: Optional[sqlite3.Connection] = None
        try:
            src_conn = sqlite3.connect(f"file:{corrupt_db_path}?mode=ro&immutable=1", uri=True)
            try:
                file_ids = [int(row[0]) for row in src_conn.execute("SELECT file_id FROM local_thumbs").fetchall()]
            except sqlite3.DatabaseError as scan_exc:
                logger.warning("Cannot scan file_ids from corrupt thumbnail DB '%s': %s", corrupt_db_path, scan_exc)
                file_ids = []

            for fid in file_ids:
                try:
                    row = src_conn.execute(
                        "SELECT thumb_data, last_accessed_at FROM local_thumbs WHERE file_id = ?",
                        (fid,),
                    ).fetchone()
                    if row is None or not row[0]:
                        continue
                    self.conn.execute(
                        "INSERT OR IGNORE INTO local_thumbs (file_id, thumb_data, last_accessed_at) VALUES (?, ?, ?)",
                        (fid, row[0], row[1]),
                    )
                    salvaged += 1
                except sqlite3.DatabaseError:
                    skipped += 1

            try:
                sync_rows = src_conn.execute(
                    "SELECT folder_id, thumbs_db_msg_id FROM folder_thumbs_sync"
                ).fetchall()
                if sync_rows:
                    self.conn.executemany(
                        "INSERT OR IGNORE INTO folder_thumbs_sync (folder_id, thumbs_db_msg_id) VALUES (?, ?)",
                        [(int(r[0]), int(r[1])) for r in sync_rows],
                    )
            except sqlite3.DatabaseError as sync_exc:
                logger.debug("Skipped folder_thumbs_sync salvage from '%s': %s", corrupt_db_path, sync_exc)

            self._cached_total_bytes = int(
                self.conn.execute("SELECT COALESCE(SUM(LENGTH(thumb_data)), 0) FROM local_thumbs").fetchone()[0]
            )
            self.conn.commit()
            logger.info(
                "Salvaged %d thumbnails (skipped %d corrupt rows) from '%s'.",
                salvaged,
                skipped,
                corrupt_db_path,
            )
        except sqlite3.DatabaseError as open_exc:
            logger.warning("Failed opening corrupt thumbnail backup '%s' for salvage: %s", corrupt_db_path, open_exc)
        finally:
            if src_conn is not None:
                try:
                    src_conn.close()
                except sqlite3.Error:
                    pass

        recovered_path = f"{corrupt_db_path}.recovered"
        try:
            os.replace(corrupt_db_path, recovered_path)
        except OSError as rename_exc:
            logger.debug("Could not mark corrupt thumbnail backup as recovered (%s): %s", corrupt_db_path, rename_exc)
        return salvaged

    def _open_and_init_db_locked(self) -> None:
        """Open legacy SQLite connection and ensure compatibility tables exist."""
        os.makedirs(os.path.dirname(os.path.abspath(self.db_path)), exist_ok=True)
        self.conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self.conn.execute("PRAGMA auto_vacuum = INCREMENTAL")
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute("PRAGMA busy_timeout=10000")
        self.conn.execute('''
            CREATE TABLE IF NOT EXISTS local_thumbs (
                file_id INTEGER PRIMARY KEY,
                thumb_data BLOB,
                last_accessed_at REAL DEFAULT (julianday('now'))
            )
        ''')
        cols = {row[1] for row in self.conn.execute("PRAGMA table_info(local_thumbs)").fetchall()}
        if "last_accessed_at" not in cols:
            self.conn.execute("ALTER TABLE local_thumbs ADD COLUMN last_accessed_at REAL")
            self.conn.execute("UPDATE local_thumbs SET last_accessed_at = julianday('now') WHERE last_accessed_at IS NULL")
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_local_thumbs_last_accessed ON local_thumbs(last_accessed_at)"
        )
        self.conn.execute('''
            CREATE TABLE IF NOT EXISTS folder_thumbs_sync (
                folder_id INTEGER PRIMARY KEY,
                thumbs_db_msg_id INTEGER NOT NULL
            )
        ''')
        self._cached_total_bytes = int(
            self.conn.execute("SELECT COALESCE(SUM(LENGTH(thumb_data)), 0) FROM local_thumbs").fetchone()[0]
        )
        self._pending_access_updates.clear()
        self._last_access_flush = time.monotonic()
        self.conn.commit()

    def _init_local_db(self):
        with self._lock:
            try:
                self._open_and_init_db_locked()
            except sqlite3.DatabaseError as exc:
                if not self._is_corruption_error(exc):
                    raise
                logger.warning(
                    "Thumbnail cache DB '%s' is corrupted (%s); quarantining and rebuilding.",
                    self.db_path,
                    exc,
                )
                quarantined_path = self._quarantine_corrupt_db_locked()
                self._open_and_init_db_locked()
                if quarantined_path:
                    self._salvage_from_corrupt_db_locked(quarantined_path)
                return

            if self._cached_total_bytes == 0:
                backup_path = self._find_unrecovered_corrupt_backup_locked()
                if backup_path:
                    self._salvage_from_corrupt_db_locked(backup_path)

    def _flush_access_updates_locked(self, commit: bool = False) -> None:
        """Persist debounced legacy thumbnail access timestamps into SQLite (caller holds _lock)."""
        if not self.conn or not self._pending_access_updates:
            return
        updates = [(ts, fid) for fid, ts in self._pending_access_updates.items()]
        self.conn.executemany(
            "UPDATE local_thumbs SET last_accessed_at = ? WHERE file_id = ?",
            updates,
        )
        self._pending_access_updates.clear()
        self._last_access_flush = time.monotonic()
        if commit:
            self.conn.commit()

    # --- Cloud Package Import / Export ---

    def import_package_bytes(self, db_bytes: bytes):
        """Import either a binary TDTP pack or a legacy SQLite thumbs.db package into local cache."""
        if not db_bytes:
            return
        try:
            if bytes(db_bytes[:4]) == pack_codec.PACK_MAGIC:
                entries = pack_codec.decode_pack_all(db_bytes)
            else:
                from core_app.migrations import read_legacy_folder_thumbs_package

                entries = read_legacy_folder_thumbs_package(db_bytes)
            if entries:
                self.save_thumbnails(entries)
        except Exception as exc:
            logger.error("Failed to import package bytes: %s", exc)

    def build_package_bytes(self, file_ids: list) -> Optional[bytes]:
        """Build a legacy SQLite thumbs.db package containing the specified file_ids."""
        if not file_ids:
            return None
        temp_conn: Optional[sqlite3.Connection] = None
        try:
            raw = self._preview_cache.get_thumbnails_batch(file_ids) if self._preview_cache else {}
            temp_conn = sqlite3.connect(":memory:")
            temp_conn.execute('''
                CREATE TABLE thumbnails (
                    file_id INTEGER PRIMARY KEY,
                    thumb_data BLOB
                )
            ''')
            rows = [(int(fid), sqlite3.Binary(blob)) for fid, blob in raw.items() if blob]
            temp_conn.executemany("INSERT INTO thumbnails (file_id, thumb_data) VALUES (?, ?)", rows)
            temp_conn.commit()
            return temp_conn.serialize()
        except Exception as exc:
            logger.error("Failed to build package bytes: %s", exc)
            return None
        finally:
            if temp_conn is not None:
                try:
                    temp_conn.close()
                except sqlite3.Error:
                    pass

    # --- Local CRUD (delegated to PreviewCacheManager) ---

    def save_thumbnails(self, new_thumbnails: Dict[int, bytes]):
        """Save newly generated thumbnails into the unified thumbnail cache."""
        if not new_thumbnails or self._preview_cache is None:
            return
        try:
            self._preview_cache.put_thumbnails_batch(new_thumbnails)
        except Exception as exc:
            logger.error("Error saving local thumbs: %s", exc)

    def get_existing_file_ids(self, file_ids: list) -> set[int]:
        """Return subset of file_ids whose thumbnails are present in the unified cache."""
        if not file_ids or self._preview_cache is None:
            return set()
        try:
            return self._preview_cache.get_existing_thumbnail_ids(file_ids)
        except Exception as exc:
            logger.error("Error checking existing thumbnail IDs: %s", exc)
            return set()

    def get_thumbnail_bytes(self, file_id: int) -> Optional[bytes]:
        """Return raw thumbnail bytes for a single file_id without base64 encoding."""
        if self._preview_cache is None:
            return None
        try:
            return self._preview_cache.get_thumbnail_bytes(file_id)
        except Exception as exc:
            logger.error("Error reading raw local thumb %s: %s", file_id, exc)
            return None

    def get_thumbnails(self, file_ids: list) -> Dict[str, str]:
        """Return base64-encoded thumbnails keyed by string file_id."""
        if not file_ids or self._preview_cache is None:
            return {}
        try:
            raw = self._preview_cache.get_thumbnails_batch(file_ids)
            return {
                str(int(fid)): base64.b64encode(blob).decode("utf-8")
                for fid, blob in raw.items()
                if blob
            }
        except Exception as exc:
            logger.error("Error reading local thumbs: %s", exc)
            return {}

    def delete_thumbnails(self, file_ids: list[int]):
        """Delete thumbnails for permanently deleted files from the unified cache."""
        if not file_ids or self._preview_cache is None:
            return
        try:
            self._preview_cache.delete_thumbnails(list(file_ids))
        except Exception as exc:
            logger.error("Error deleting local thumbs: %s", exc)

    def evict_idle_memory(self, max_idle_seconds: float = 300.0) -> int:
        """Evict idle in-memory thumbnails from the unified cache."""
        if self._preview_cache is None:
            return 0
        return self._preview_cache.evict_idle_thumbnail_memory(max_idle_seconds)

    def clear_memory_cache(self) -> None:
        """Clear in-memory thumbnails without deleting persisted rows."""
        if self._preview_cache is not None:
            self._preview_cache.clear_thumbnail_memory_cache()

    # --- Legacy Folder Sync Markers ---

    def get_folder_thumbs_versions(self, folder_ids: list[int]) -> Dict[int, int]:
        """Return stored cloud thumbs.db message IDs keyed by folder_id."""
        if not folder_ids:
            return {}
        with self._lock:
            if self._shared_preview_cache:
                return {
                    int(fid): self._folder_versions_memory[int(fid)]
                    for fid in folder_ids
                    if int(fid) in self._folder_versions_memory
                }
            if not self.conn:
                return {}
            try:
                versions: Dict[int, int] = {}
                for i in range(0, len(folder_ids), 900):
                    batch = folder_ids[i:i + 900]
                    placeholders = ",".join("?" for _ in batch)
                    rows = self.conn.execute(
                        f"SELECT folder_id, thumbs_db_msg_id FROM folder_thumbs_sync WHERE folder_id IN ({placeholders})",
                        batch,
                    ).fetchall()
                    for fid, mid in rows:
                        versions[int(fid)] = int(mid)
                return versions
            except sqlite3.Error as e:
                logger.warning("Error reading folder thumbnail sync versions: %s", e)
                return {}

    def set_folder_thumbs_version(self, folder_id: int, msg_id: int) -> None:
        """Persist the cloud thumbs.db message ID last imported for a folder."""
        if not msg_id or int(msg_id) == 0:
            return
        with self._lock:
            if self._shared_preview_cache:
                self._folder_versions_memory[int(folder_id)] = int(msg_id)
                return
            if not self.conn:
                return
            try:
                self.conn.execute(
                    "INSERT OR REPLACE INTO folder_thumbs_sync (folder_id, thumbs_db_msg_id) VALUES (?, ?)",
                    (int(folder_id), int(msg_id)),
                )
                self.conn.commit()
            except sqlite3.Error as e:
                logger.warning("Error saving folder thumbnail sync version: %s", e)

    # --- Backward Compatibility Methods ---

    def get_folder_thumbnails(self, folder_id: int) -> Dict[str, str]:
        try:
            with self._db_handler.locked_connection() as conn:
                cur = conn.cursor()
                cur.execute("SELECT file_id FROM file_folder_map WHERE folder_id = ?", (folder_id,))
                file_ids = [row['file_id'] for row in cur.fetchall()]
            return self.get_thumbnails(file_ids)
        except Exception as e:
            logger.error("Fallback get_folder_thumbnails failed: %s", e)
            return {}

    def has_db(self, folder_id: int) -> bool:
        """Return True only when all expected folder thumbnails are already present locally."""
        try:
            with self._db_handler.locked_connection() as conn:
                cur = conn.cursor()
                cur.execute(
                    """
                    SELECT f.id
                    FROM file_folder_map m
                    JOIN files f ON m.file_id = f.id
                    WHERE m.folder_id = ?
                      AND f.has_thumb = 1
                      AND (f.thumb_src_folder_id IS NULL OR f.thumb_src_folder_id = ?)
                    """,
                    (folder_id, folder_id),
                )
                expected_ids = {int(row[0]) for row in cur.fetchall()}
            if not expected_ids:
                return True
            existing_ids = self.get_existing_file_ids(list(expected_ids))
            return expected_ids.issubset(existing_ids)
        except Exception as e:
            logger.debug("ThumbnailManager.has_db check failed for folder %s: %s", folder_id, e)
            return False

    def load_thumbs_db_from_bytes(self, folder_id: int, db_bytes: bytes):
        self.import_package_bytes(db_bytes)

    def update_thumbs_db(self, folder_id: int, new_thumbnails: Dict[int, bytes]) -> Optional[bytes]:
        self.save_thumbnails(new_thumbnails)
        return self.get_serialized_db(folder_id)

    def get_serialized_db(self, folder_id: int) -> Optional[bytes]:
        try:
            with self._db_handler.locked_connection() as conn:
                cur = conn.cursor()
                cur.execute('''
                    SELECT file_id FROM file_folder_map WHERE folder_id = ?
                    UNION
                    SELECT id as file_id FROM files WHERE thumb_src_folder_id = ?
                ''', (folder_id, folder_id))
                file_ids = [row['file_id'] for row in cur.fetchall()]
            return self.build_package_bytes(file_ids)
        except Exception as e:
            logger.error("Fallback get_serialized_db failed: %s", e)
            return None

    def close(self):
        """Close the unified preview cache and legacy compatibility connection."""
        with self._lock:
            try:
                if hasattr(self, 'conn') and self.conn:
                    self._flush_access_updates_locked(commit=True)
                    self.conn.close()
                    self.conn = None
            except Exception as e:
                logger.error("Error closing thumbnail DB: %s", e)
        if self._preview_cache is not None:
            try:
                self._preview_cache.close()
            except Exception as e:
                logger.error("Error closing unified thumbnail cache: %s", e)

    def reopen(self) -> None:
        """Reopen the unified thumbnail cache and legacy compatibility connection if closed."""
        with self._lock:
            if not self._shared_preview_cache and getattr(self, 'conn', None) is None:
                self._init_local_db()
        if self._preview_cache is not None:
            try:
                self._preview_cache.reopen()
            except Exception as e:
                logger.error("Error reopening unified thumbnail cache: %s", e)
