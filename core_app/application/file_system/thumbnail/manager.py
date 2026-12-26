import sqlite3
import logging
import base64
import os
import shutil
import threading
import time
from typing import Dict, Optional

from core_app.core.settings_manager import SettingsManager
from core_app.infrastructure.database.main_db.database import DatabaseConnection

logger = logging.getLogger(__name__)

MAX_THUMBS_CACHE_SIZE = 200 * 1024 * 1024  # 200 MB
MIN_FREE_DISK_BYTES = 512 * 1024 * 1024    # 512 MB disk reserve watermark


class ThumbnailManager:
    """
    Manages the local on-disk thumbnail database (local_thumbs.db).
    Handles thread-safe CRUD, LRU eviction, cloud package import/export, and folder-level queries.
    Preview image caching (in-memory LRU) lives in preview.image.viewer.ImagePreviewer.
    """

    def __init__(
        self,
        db_path: str = "./file/user_data/local_thumbs.db",
        max_cache_bytes: int = MAX_THUMBS_CACHE_SIZE,
    ):
        if db_path in (
            "./file/user_data/local_thumbs.db",
            "file/user_data/local_thumbs.db",
            os.path.abspath("./file/user_data/local_thumbs.db"),
            os.path.abspath("file/user_data/local_thumbs.db"),
        ):
            db_path = os.path.join(SettingsManager().settings_dir, "local_thumbs.db")
        self.db_path = db_path
        self._max_cache_bytes = max_cache_bytes
        self._lock = threading.RLock()
        self._db_handler = DatabaseConnection()
        self.conn: Optional[sqlite3.Connection] = None
        self._cached_total_bytes: int = 0
        self._pending_access_updates: Dict[int, float] = {}
        self._last_access_flush: float = time.monotonic()
        self._init_local_db()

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
        """Open SQLite connection, ensure schema/indexes exist, and compute cached byte total."""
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
        """Persist debounced thumbnail access timestamps into SQLite (caller holds _lock)."""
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

    def _sum_existing_bytes_locked(self, file_ids: list) -> int:
        if not self.conn or not file_ids:
            return 0
        existing = 0
        for i in range(0, len(file_ids), 900):
            batch = file_ids[i:i + 900]
            placeholders = ",".join("?" for _ in batch)
            existing += int(
                self.conn.execute(
                    f"SELECT COALESCE(SUM(LENGTH(thumb_data)), 0) FROM local_thumbs WHERE file_id IN ({placeholders})",
                    batch,
                ).fetchone()[0]
            )
        return existing

    def _evict_if_needed_locked(self) -> None:
        """Evict least-recently-used thumbnails when total BLOB size exceeds max_cache_bytes."""
        if not self.conn or self._max_cache_bytes <= 0:
            return
        self._flush_access_updates_locked()
        if self._cached_total_bytes <= self._max_cache_bytes:
            return
        evicted = 0
        while self._cached_total_bytes > self._max_cache_bytes:
            rows = self.conn.execute(
                "SELECT file_id, COALESCE(LENGTH(thumb_data), 0) FROM local_thumbs ORDER BY last_accessed_at ASC LIMIT 50"
            ).fetchall()
            if not rows:
                self._cached_total_bytes = 0
                break
            to_delete = []
            for fid, size in rows:
                to_delete.append(fid)
                self._cached_total_bytes = max(0, self._cached_total_bytes - int(size))
                evicted += 1
                if self._cached_total_bytes <= self._max_cache_bytes:
                    break
            placeholders = ",".join("?" for _ in to_delete)
            self.conn.execute(f"DELETE FROM local_thumbs WHERE file_id IN ({placeholders})", to_delete)
        if evicted > 0:
            self.conn.execute("PRAGMA incremental_vacuum(32)")
            try:
                self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.OperationalError as e:
                logger.debug("Thumbnail WAL checkpoint skipped during eviction: %s", e)

    def _ensure_disk_space_locked(self, incoming_bytes: int) -> bool:
        """Ensure sufficient free disk space remains after caching thumbnails; fail-open if low."""
        if not self.conn:
            return False
        self._flush_access_updates_locked()
        cache_dir = os.path.dirname(os.path.abspath(self.db_path))
        evicted = 0
        stalled_passes = 0
        while True:
            try:
                free_bytes = shutil.disk_usage(cache_dir).free
            except OSError:
                return True
            if free_bytes - incoming_bytes >= MIN_FREE_DISK_BYTES:
                if evicted > 0:
                    self.conn.execute("PRAGMA incremental_vacuum(32)")
                    try:
                        self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                    except sqlite3.OperationalError as e:
                        logger.debug("Thumbnail WAL checkpoint skipped after disk cleanup: %s", e)
                return True
            rows = self.conn.execute(
                "SELECT file_id, COALESCE(LENGTH(thumb_data), 0) FROM local_thumbs ORDER BY last_accessed_at ASC LIMIT 50"
            ).fetchall()
            if not rows:
                logger.warning(
                    "Low disk space (%d free bytes < %d reserve); skipping thumbnail cache write",
                    free_bytes,
                    MIN_FREE_DISK_BYTES,
                )
                return False
            del_ids = [r[0] for r in rows]
            reclaimed = sum(int(r[1]) for r in rows)
            placeholders = ",".join("?" for _ in del_ids)
            self.conn.execute(f"DELETE FROM local_thumbs WHERE file_id IN ({placeholders})", del_ids)
            self._cached_total_bytes = max(0, self._cached_total_bytes - reclaimed)
            evicted += len(del_ids)
            self.conn.commit()
            try:
                self.conn.execute("PRAGMA incremental_vacuum(64)")
                self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.OperationalError as e:
                logger.debug("Thumbnail WAL checkpoint skipped during disk cleanup: %s", e)
            try:
                new_free_bytes = shutil.disk_usage(cache_dir).free
            except OSError:
                return True
            if new_free_bytes <= free_bytes:
                stalled_passes += 1
                if stalled_passes >= 2:
                    logger.warning(
                        "Disk free space (%d bytes) did not increase after thumbnail eviction; aborting cache write.",
                        new_free_bytes,
                    )
                    return False
            else:
                stalled_passes = 0

    # --- Cloud Package Import / Export ---

    def import_package_bytes(self, db_bytes: bytes):
        """Deserializes a downloaded thumbs package and imports it into the local cache."""
        with self._lock:
            if not self.conn:
                return
            temp_conn = None
            try:
                temp_conn = sqlite3.connect(":memory:")
                temp_conn.deserialize(db_bytes)
                cursor = temp_conn.cursor()
                cursor.execute("SELECT file_id, thumb_data FROM thumbnails")
                rows = cursor.fetchall()

                incoming_bytes = sum(len(r[1]) for r in rows if r[1])
                if not self._ensure_disk_space_locked(incoming_bytes):
                    self.conn.commit()
                    return

                old_bytes = self._sum_existing_bytes_locked([r[0] for r in rows])
                now_jd = self._now_julianday()
                rows_with_ts = [(fid, blob, now_jd) for fid, blob in rows]
                self.conn.executemany(
                    "INSERT OR REPLACE INTO local_thumbs (file_id, thumb_data, last_accessed_at) VALUES (?, ?, ?)",
                    rows_with_ts,
                )
                for fid, _ in rows:
                    self._pending_access_updates.pop(fid, None)
                self._cached_total_bytes = max(0, self._cached_total_bytes - old_bytes + incoming_bytes)
                self._evict_if_needed_locked()
                self.conn.commit()
                logger.info(f"Imported {len(rows)} thumbnails into local cache.")
            except Exception as e:
                logger.error(f"Failed to import package bytes: {e}")
            finally:
                if temp_conn is not None:
                    temp_conn.close()

    def build_package_bytes(self, file_ids: list) -> Optional[bytes]:
        """Builds a thumbs.db package containing the specified file_ids for upload."""
        if not file_ids:
            return None
        with self._lock:
            if not self.conn:
                return None
            temp_conn = None
            try:
                temp_conn = sqlite3.connect(":memory:")
                cursor = temp_conn.cursor()
                cursor.execute('''
                    CREATE TABLE thumbnails (
                        file_id INTEGER PRIMARY KEY,
                        thumb_data BLOB
                    )
                ''')

                local_cursor = self.conn.cursor()
                rows = []
                for i in range(0, len(file_ids), 900):
                    batch = file_ids[i:i + 900]
                    placeholders = ",".join("?" for _ in batch)
                    local_cursor.execute(
                        f"SELECT file_id, thumb_data FROM local_thumbs WHERE file_id IN ({placeholders})", batch
                    )
                    rows.extend(local_cursor.fetchall())

                cursor.executemany("INSERT INTO thumbnails (file_id, thumb_data) VALUES (?, ?)", rows)
                temp_conn.commit()

                return temp_conn.serialize()
            except Exception as e:
                logger.error(f"Failed to build package bytes: {e}")
                return None
            finally:
                if temp_conn is not None:
                    temp_conn.close()

    # --- Local CRUD ---

    def save_thumbnails(self, new_thumbnails: Dict[int, bytes]):
        """Saves newly generated thumbnails to local cache."""
        if not new_thumbnails:
            return
        with self._lock:
            if not self.conn:
                return
            try:
                incoming_bytes = sum(len(blob) for blob in new_thumbnails.values() if blob)
                if not self._ensure_disk_space_locked(incoming_bytes):
                    self.conn.commit()
                    return
                fids = list(new_thumbnails.keys())
                old_bytes = self._sum_existing_bytes_locked(fids)
                now_jd = self._now_julianday()
                data_to_insert = [(fid, blob, now_jd) for fid, blob in new_thumbnails.items()]
                self.conn.executemany(
                    "INSERT OR REPLACE INTO local_thumbs (file_id, thumb_data, last_accessed_at) VALUES (?, ?, ?)",
                    data_to_insert,
                )
                for fid in fids:
                    self._pending_access_updates.pop(fid, None)
                self._cached_total_bytes = max(0, self._cached_total_bytes - old_bytes + incoming_bytes)
                self._evict_if_needed_locked()
                self.conn.commit()
            except Exception as e:
                logger.error(f"Error saving local thumbs: {e}")

    def get_existing_file_ids(self, file_ids: list) -> set[int]:
        """Return subset of file_ids whose thumbnails are present in local SQLite cache."""
        if not file_ids:
            return set()
        with self._lock:
            if not self.conn:
                return set()
            try:
                found: set[int] = set()
                cur = self.conn.cursor()
                for i in range(0, len(file_ids), 900):
                    batch = file_ids[i:i + 900]
                    placeholders = ",".join("?" for _ in batch)
                    cur.execute(
                        f"SELECT file_id FROM local_thumbs WHERE file_id IN ({placeholders}) AND thumb_data IS NOT NULL AND LENGTH(thumb_data) > 0",
                        batch,
                    )
                    for row in cur.fetchall():
                        found.add(int(row[0]))
                return found
            except Exception as e:
                logger.error(f"Error checking existing thumbnail IDs: {e}")
                return set()

    def get_thumbnail_bytes(self, file_id: int) -> Optional[bytes]:
        """Return raw JPEG thumbnail bytes for a single file_id without base64 encoding."""
        with self._lock:
            if not self.conn:
                return None
            try:
                row = self.conn.execute(
                    "SELECT thumb_data FROM local_thumbs WHERE file_id = ?", (file_id,)
                ).fetchone()
                if not row or not row[0]:
                    return None
                self._pending_access_updates[file_id] = self._now_julianday()
                if len(self._pending_access_updates) >= 50 or (time.monotonic() - self._last_access_flush) >= 30.0:
                    self._flush_access_updates_locked(commit=True)
                return bytes(row[0])
            except Exception as e:
                logger.error(f"Error reading raw local thumb {file_id}: {e}")
                return None

    def get_thumbnails(self, file_ids: list) -> Dict[str, str]:
        """Gets base64 thumbnails for the given file_ids from the local cache."""
        if not file_ids:
            return {}
        raw_blobs: list[tuple[int, bytes]] = []
        with self._lock:
            if not self.conn:
                return {}
            try:
                hit_ids = []
                cursor = self.conn.cursor()
                for i in range(0, len(file_ids), 900):
                    batch = file_ids[i:i + 900]
                    placeholders = ",".join("?" for _ in batch)
                    cursor.execute(
                        f"SELECT file_id, thumb_data FROM local_thumbs WHERE file_id IN ({placeholders})", batch
                    )
                    for fid, blob in cursor.fetchall():
                        if blob:
                            raw_blobs.append((fid, blob))
                            hit_ids.append(fid)
                if hit_ids:
                    now_jd = self._now_julianday()
                    for fid in hit_ids:
                        self._pending_access_updates[fid] = now_jd
                    if len(self._pending_access_updates) >= 50 or (time.monotonic() - self._last_access_flush) >= 30.0:
                        self._flush_access_updates_locked(commit=True)
            except Exception as e:
                logger.error(f"Error reading local thumbs: {e}")
                return {}

        return {
            str(fid): base64.b64encode(blob).decode('utf-8')
            for fid, blob in raw_blobs
        }

    def delete_thumbnails(self, file_ids: list[int]):
        """Delete thumbnails for permanently deleted files from local cache."""
        if not file_ids:
            return
        with self._lock:
            if not self.conn:
                return
            try:
                deleted_bytes = self._sum_existing_bytes_locked(list(file_ids))
                deleted = 0
                for i in range(0, len(file_ids), 900):
                    batch = file_ids[i:i + 900]
                    for fid in batch:
                        self._pending_access_updates.pop(fid, None)
                    placeholders = ",".join("?" for _ in batch)
                    cur = self.conn.execute(
                        f"DELETE FROM local_thumbs WHERE file_id IN ({placeholders})", batch
                    )
                    deleted += cur.rowcount or 0
                if deleted > 0:
                    self._cached_total_bytes = max(0, self._cached_total_bytes - deleted_bytes)
                    self.conn.execute("PRAGMA incremental_vacuum(32)")
                self.conn.commit()
            except Exception as e:
                logger.error(f"Error deleting local thumbs: {e}")

    def get_folder_thumbs_versions(self, folder_ids: list[int]) -> Dict[int, int]:
        """Return stored cloud thumbs.db message IDs keyed by folder_id."""
        if not folder_ids:
            return {}
        with self._lock:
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
                logger.warning(f"Error reading folder thumbnail sync versions: {e}")
                return {}

    def set_folder_thumbs_version(self, folder_id: int, msg_id: int) -> None:
        """Persist the cloud thumbs.db message ID last imported for a folder."""
        if not msg_id or int(msg_id) == 0:
            return
        with self._lock:
            if not self.conn:
                return
            try:
                self.conn.execute(
                    "INSERT OR REPLACE INTO folder_thumbs_sync (folder_id, thumbs_db_msg_id) VALUES (?, ?)",
                    (int(folder_id), int(msg_id)),
                )
                self.conn.commit()
            except sqlite3.Error as e:
                logger.warning(f"Error saving folder thumbnail sync version: {e}")

    # --- Backward Compatibility Methods ---

    def get_folder_thumbnails(self, folder_id: int) -> Dict[str, str]:
        try:
            with self._db_handler.locked_connection() as conn:
                cur = conn.cursor()
                cur.execute("SELECT file_id FROM file_folder_map WHERE folder_id = ?", (folder_id,))
                file_ids = [row['file_id'] for row in cur.fetchall()]
            return self.get_thumbnails(file_ids)
        except Exception as e:
            logger.error(f"Fallback get_folder_thumbnails failed: {e}")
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
            logger.error(f"Fallback get_serialized_db failed: {e}")
            return None

    def close(self):
        """Closes the local thumbnail database connection safely under lock."""
        with self._lock:
            try:
                if hasattr(self, 'conn') and self.conn:
                    self._flush_access_updates_locked(commit=True)
                    self.conn.close()
                    self.conn = None
            except Exception as e:
                logger.error(f"Error closing thumbnail DB: {e}")

    def reopen(self) -> None:
        """Reopen the local thumbnail database if closed (e.g. same-process re-login)."""
        with self._lock:
            if getattr(self, 'conn', None) is None:
                self._init_local_db()
