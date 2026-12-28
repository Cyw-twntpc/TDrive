"""Thin facade delegating local thumbnail storage to PreviewCacheManager and legacy hooks to migrations."""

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
from core_app.migrations import (
    build_legacy_thumbs_package_bytes,
    find_unrecovered_corrupt_legacy_thumbs_backup,
    is_sqlite_corruption_error,
    load_legacy_folder_versions_best_effort,
    migrate_local_thumbs_db_to_preview_cache,
    open_and_init_legacy_thumbs_db,
    quarantine_corrupt_legacy_thumbs_db,
    read_legacy_folder_thumbs_package,
    salvage_from_corrupt_legacy_thumbs_db,
    sync_legacy_thumbnails_to_preview_cache,
)

from . import pack_codec
from ..preview_cache_manager import PreviewCacheManager

logger = logging.getLogger(__name__)

MAX_THUMBS_CACHE_SIZE = 200 * 1024 * 1024  # 200 MB
MIN_FREE_DISK_BYTES = 512 * 1024 * 1024    # 512 MB disk reserve watermark


class ThumbnailManager:
    """Facade over PreviewCacheManager's unified thumbnail_cache."""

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
            self._folder_versions_memory.update(load_legacy_folder_versions_best_effort(self.db_path))
            try:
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
            sync_legacy_thumbnails_to_preview_cache(self.conn, self._preview_cache)

    @property
    def _max_cache_bytes(self) -> int:
        return self._max_cache_bytes_value

    @_max_cache_bytes.setter
    def _max_cache_bytes(self, value: int) -> None:
        self._max_cache_bytes_value = max(0, int(value))
        pc = getattr(self, "_preview_cache", None)
        if pc is not None:
            pc._thumbnail_disk_quota_bytes = self._max_cache_bytes_value

    # --- Thin migration hooks preserved for isolated unit test patching ---

    def _open_and_init_db_locked(self) -> None:
        self.conn, self._cached_total_bytes = open_and_init_legacy_thumbs_db(self.db_path)
        self._pending_access_updates.clear()
        self._last_access_flush = time.monotonic()

    def _quarantine_corrupt_db_locked(self) -> Optional[str]:
        if self.conn is not None:
            try:
                self.conn.close()
            except sqlite3.Error as close_exc:
                logger.debug("Ignored error closing corrupt thumbnail DB: %s", close_exc)
            self.conn = None
        return quarantine_corrupt_legacy_thumbs_db(self.db_path)

    def _salvage_from_corrupt_db_locked(self, corrupt_db_path: str) -> int:
        salvaged, total_bytes = salvage_from_corrupt_legacy_thumbs_db(self.conn, corrupt_db_path)
        self._cached_total_bytes = total_bytes
        return salvaged

    def _init_local_db(self) -> None:
        with self._lock:
            try:
                self._open_and_init_db_locked()
            except sqlite3.DatabaseError as exc:
                if not is_sqlite_corruption_error(exc):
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
                backup_path = find_unrecovered_corrupt_legacy_thumbs_backup(self.db_path)
                if backup_path:
                    self._salvage_from_corrupt_db_locked(backup_path)

    # --- Cloud Package Import / Export ---

    def import_package_bytes(self, db_bytes: bytes) -> None:
        """Import either a binary TDTP pack or a legacy SQLite thumbs.db package into local cache."""
        if not db_bytes:
            return
        try:
            if bytes(db_bytes[:4]) == pack_codec.PACK_MAGIC:
                entries = pack_codec.decode_pack_all(db_bytes)
            else:
                entries = read_legacy_folder_thumbs_package(db_bytes)
            if entries:
                self.save_thumbnails(entries)
        except Exception as exc:
            logger.error("Failed to import package bytes: %s", exc)

    def build_package_bytes(self, file_ids: list) -> Optional[bytes]:
        """Build a legacy SQLite thumbs.db package containing the specified file_ids."""
        if not file_ids or self._preview_cache is None:
            return None
        return build_legacy_thumbs_package_bytes(self._preview_cache.get_thumbnails_batch(file_ids))

    # --- Local CRUD (delegated to PreviewCacheManager) ---

    def save_thumbnails(self, new_thumbnails: Dict[int, bytes]) -> None:
        if not new_thumbnails or self._preview_cache is None:
            return
        try:
            self._preview_cache.put_thumbnails_batch(new_thumbnails)
        except Exception as exc:
            logger.error("Error saving local thumbs: %s", exc)

    def get_existing_file_ids(self, file_ids: list) -> set[int]:
        if not file_ids or self._preview_cache is None:
            return set()
        try:
            return self._preview_cache.get_existing_thumbnail_ids(file_ids)
        except Exception as exc:
            logger.error("Error checking existing thumbnail IDs: %s", exc)
            return set()

    def get_thumbnail_pack_ids(self, file_ids: list) -> Dict[int, Optional[int]]:
        if not file_ids or self._preview_cache is None:
            return {}
        try:
            return self._preview_cache.get_thumbnail_pack_ids(file_ids)
        except Exception as exc:
            logger.error("Error reading thumbnail pack IDs: %s", exc)
            return {}

    def get_thumbnail_bytes(self, file_id: int) -> Optional[bytes]:
        if self._preview_cache is None:
            return None
        try:
            return self._preview_cache.get_thumbnail_bytes(file_id)
        except Exception as exc:
            logger.error("Error reading raw local thumb %s: %s", file_id, exc)
            return None

    def get_thumbnails(self, file_ids: list) -> Dict[str, str]:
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

    def delete_thumbnails(self, file_ids: list[int]) -> None:
        if not file_ids or self._preview_cache is None:
            return
        try:
            self._preview_cache.delete_thumbnails(list(file_ids))
        except Exception as exc:
            logger.error("Error deleting local thumbs: %s", exc)

    def evict_idle_memory(self, max_idle_seconds: float = 300.0) -> int:
        if self._preview_cache is None:
            return 0
        return self._preview_cache.evict_idle_thumbnail_memory(max_idle_seconds)

    def clear_memory_cache(self) -> None:
        if self._preview_cache is not None:
            self._preview_cache.clear_thumbnail_memory_cache()

    # --- Legacy Folder Sync Markers ---

    def get_folder_thumbs_versions(self, folder_ids: list[int]) -> Dict[int, int]:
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
                    batch = folder_ids[i : i + 900]
                    placeholders = ",".join("?" for _ in batch)
                    rows = self.conn.execute(
                        f"SELECT folder_id, thumbs_db_msg_id FROM folder_thumbs_sync WHERE folder_id IN ({placeholders})",
                        batch,
                    ).fetchall()
                    for fid, mid in rows:
                        versions[int(fid)] = int(mid)
                return versions
            except sqlite3.Error as exc:
                logger.warning("Error reading folder thumbnail sync versions: %s", exc)
                return {}

    def set_folder_thumbs_version(self, folder_id: int, msg_id: int) -> None:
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
            except sqlite3.Error as exc:
                logger.warning("Error saving folder thumbnail sync version: %s", exc)

    # --- Backward Compatibility Methods ---

    def get_folder_thumbnails(self, folder_id: int) -> Dict[str, str]:
        try:
            with self._db_handler.locked_connection() as conn:
                rows = conn.execute("SELECT file_id FROM file_folder_map WHERE folder_id = ?", (folder_id,)).fetchall()
                file_ids = [row["file_id"] for row in rows]
            return self.get_thumbnails(file_ids)
        except Exception as exc:
            logger.error("Fallback get_folder_thumbnails failed: %s", exc)
            return {}

    def has_db(self, folder_id: int) -> bool:
        try:
            with self._db_handler.locked_connection() as conn:
                rows = conn.execute(
                    """
                    SELECT f.id
                    FROM file_folder_map m
                    JOIN files f ON m.file_id = f.id
                    WHERE m.folder_id = ?
                      AND f.has_thumb = 1
                      AND (f.thumb_src_folder_id IS NULL OR f.thumb_src_folder_id = ?)
                    """,
                    (folder_id, folder_id),
                ).fetchall()
                expected_ids = {int(row[0]) for row in rows}
            if not expected_ids:
                return True
            return expected_ids.issubset(self.get_existing_file_ids(list(expected_ids)))
        except Exception as exc:
            logger.debug("ThumbnailManager.has_db check failed for folder %s: %s", folder_id, exc)
            return False

    def load_thumbs_db_from_bytes(self, folder_id: int, db_bytes: bytes) -> None:
        self.import_package_bytes(db_bytes)

    def update_thumbs_db(self, folder_id: int, new_thumbnails: Dict[int, bytes]) -> Optional[bytes]:
        self.save_thumbnails(new_thumbnails)
        return self.get_serialized_db(folder_id)

    def get_serialized_db(self, folder_id: int) -> Optional[bytes]:
        try:
            with self._db_handler.locked_connection() as conn:
                rows = conn.execute(
                    """
                    SELECT file_id FROM file_folder_map WHERE folder_id = ?
                    UNION
                    SELECT id as file_id FROM files WHERE thumb_src_folder_id = ?
                    """,
                    (folder_id, folder_id),
                ).fetchall()
                file_ids = [row["file_id"] for row in rows]
            return self.build_package_bytes(file_ids)
        except Exception as exc:
            logger.error("Fallback get_serialized_db failed: %s", exc)
            return None

    def close(self) -> None:
        with self._lock:
            try:
                conn = self.conn
                if conn is not None:
                    conn.close()
                    self.conn = None
            except Exception as exc:
                logger.error("Error closing thumbnail DB: %s", exc)
        if self._preview_cache is not None:
            try:
                self._preview_cache.close()
            except Exception as exc:
                logger.error("Error closing unified thumbnail cache: %s", exc)

    def reopen(self) -> None:
        with self._lock:
            if not self._shared_preview_cache and getattr(self, "conn", None) is None:
                self._init_local_db()
        if self._preview_cache is not None:
            try:
                self._preview_cache.reopen()
            except Exception as exc:
                logger.error("Error reopening unified thumbnail cache: %s", exc)
