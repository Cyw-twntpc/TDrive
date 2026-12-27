import gzip
import hashlib
import json
import logging
import os
import shutil
import sqlite3
import threading
import time
import zlib
from collections import OrderedDict
from typing import Callable, Mapping, Optional, Sequence
from urllib.parse import quote

from core_app.core import crypto_handler
from core_app.core.settings_manager import SettingsManager
from core_app.core.utils import get_user_data_dir
from core_app.migrations import decrypt_with_migrations

logger = logging.getLogger(__name__)

DB_PATH: Optional[str] = None


def get_default_db_path() -> str:
    """Return the default preview cache database path resolved lazily from runtime user_data."""
    return str(get_user_data_dir() / "local_previews.db")


_DEFAULT_MAX_TOTAL_CACHE_SIZE = 3 * 1024 * 1024 * 1024  # 3 GB global cap
MAX_TOTAL_CACHE_SIZE = _DEFAULT_MAX_TOTAL_CACHE_SIZE
MAX_CACHE_SIZE = MAX_TOTAL_CACHE_SIZE
MIN_FREE_DISK_BYTES = 512 * 1024 * 1024  # 512 MB disk reserve watermark
MIN_CACHE_LIMIT_GB = 1
MAX_CACHE_LIMIT_GB = 10
# Reserve up to 40% of the per-category/global disk quota for head chunks (chunk 0).
HEAD_CHUNK_QUOTA_RATIO = 0.40
_CHUNK_MAP_CACHE_LIMIT = 512
DEFAULT_THUMBNAIL_DISK_QUOTA_BYTES = 200 * 1024 * 1024  # 200 MB independent thumbnail quota
DEFAULT_THUMBNAIL_MEMORY_LRU_BYTES = 50 * 1024 * 1024   # 50 MB in-memory thumbnail LRU
_THUMBNAIL_TOUCH_FLUSH_HITS = 50
_THUMBNAIL_TOUCH_FLUSH_SECONDS = 30.0

CATEGORY_QUOTAS: dict[str, int] = {
    "video_chunk": 1536 * 1024 * 1024,  # 1.5 GB
    "audio_chunk": 800 * 1024 * 1024,   # 800 MB
    "document": 500 * 1024 * 1024,      # 500 MB
    "image": 300 * 1024 * 1024,         # 300 MB
    "text": 200 * 1024 * 1024,          # 200 MB
}

_CONTENT_TYPE_TO_CATEGORY = {
    "video_chunk": "video_chunk",
    "audio_chunk": "audio_chunk",
    "document_preview": "document",
    "document_full": "document",
    "image_preview": "image",
    "video_preview": "image",
    "text": "text",
}


def _category_for_content_type(content_type: str) -> str:
    return _CONTENT_TYPE_TO_CATEGORY.get(content_type, "document")


def _hash_digest(source_hash: str) -> str:
    """Compute a one-way digest for SQLite metadata so raw file hashes are never persisted."""
    return hashlib.sha256(f"tdrive-cache-v2:{source_hash}".encode("utf-8")).hexdigest()


def _derive_key(source_hash: str) -> bytes:
    """Derive the AES-256-GCM key matching Telegram chunk encryption."""
    return crypto_handler.generate_key(source_hash[:32], source_hash[-32:])


class PreviewCacheManager:
    """SQLite-indexed, encrypted file-backed LRU cache with per-category quotas and read tracking."""

    def __init__(
        self,
        db_path: Optional[str] = None,
        *,
        max_total_cache_bytes: Optional[int] = None,
        category_quotas: Optional[dict[str, int]] = None,
        min_free_disk_bytes: Optional[int] = None,
        thumbnail_disk_quota_bytes: Optional[int] = None,
        thumbnail_memory_lru_bytes: Optional[int] = None,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
    ):
        if db_path is None or db_path in (
            "./file/user_data/local_previews.db",
            "file/user_data/local_previews.db",
            os.path.abspath("./file/user_data/local_previews.db"),
            os.path.abspath("file/user_data/local_previews.db"),
        ):
            if DB_PATH:
                db_path = DB_PATH
            else:
                db_path = get_default_db_path()
        self._db_path = str(db_path)
        self._blob_dir = os.path.join(
            os.path.dirname(os.path.abspath(self._db_path)), "preview_cache_blobs"
        )
        self._lock = threading.Lock()
        self._closed = False
        self._conn: Optional[sqlite3.Connection] = None
        self._clock: Callable[[], float] = clock
        self._wall_clock: Callable[[], float] = wall_clock
        self._pending_touches: dict[str, tuple[float, int]] = {}
        self._last_touch_flush: float = self._clock()
        self._in_flight_paths: set[str] = set()
        self._mutation_epoch: int = 0
        self._category_quotas: dict[str, int] = dict(CATEGORY_QUOTAS if category_quotas is None else category_quotas)
        self._min_free_disk_bytes: int = (
            MIN_FREE_DISK_BYTES if min_free_disk_bytes is None else max(0, int(min_free_disk_bytes))
        )
        self._thumbnail_disk_quota_bytes: int = (
            DEFAULT_THUMBNAIL_DISK_QUOTA_BYTES
            if thumbnail_disk_quota_bytes is None
            else max(0, int(thumbnail_disk_quota_bytes))
        )
        self._thumb_mem_cap_bytes: int = (
            DEFAULT_THUMBNAIL_MEMORY_LRU_BYTES
            if thumbnail_memory_lru_bytes is None
            else max(0, int(thumbnail_memory_lru_bytes))
        )
        self._thumb_mem_lru: OrderedDict[int, tuple[bytes, float]] = OrderedDict()
        self._thumb_mem_bytes: int = 0
        self._pending_thumb_touches: dict[int, float] = {}
        self._last_thumb_touch_flush: float = self._clock()
        if max_total_cache_bytes is not None:
            self._max_total_cache_bytes = max(0, int(max_total_cache_bytes))
        else:
            try:
                limit_gb = int(SettingsManager().get("previewCacheLimitGb", 3) or 3)
            except (TypeError, ValueError):
                limit_gb = 3
            limit_gb = max(MIN_CACHE_LIMIT_GB, min(MAX_CACHE_LIMIT_GB, limit_gb))
            self._max_total_cache_bytes = limit_gb * 1024 * 1024 * 1024
        os.makedirs(os.path.dirname(os.path.abspath(self._db_path)), exist_ok=True)
        os.makedirs(self._blob_dir, exist_ok=True)
        self._init_db()

    def _resolve_total_cap(self) -> int:
        """Return active instance global cache cap in bytes."""
        return self._max_total_cache_bytes

    def set_max_cache_size_gb(self, limit_gb: int) -> int:
        """Update global cache cap (1-10 GB) and evict excess entries if current cache exceeds it."""
        try:
            parsed = int(limit_gb)
        except (TypeError, ValueError):
            parsed = 3
        clamped = max(MIN_CACHE_LIMIT_GB, min(MAX_CACHE_LIMIT_GB, parsed))
        self._max_total_cache_bytes = clamped * 1024 * 1024 * 1024
        self.evict(0)
        return clamped

    def _get_conn(self) -> sqlite3.Connection:
        """Open a standalone SQLite connection (used directly by diagnostics/tests)."""
        conn = sqlite3.connect(self._db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    def _ensure_conn(self) -> sqlite3.Connection:
        """Return the persistent thread-safe connection (caller must hold self._lock)."""
        if self._conn is None:
            conn = sqlite3.connect(self._db_path, timeout=10, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA auto_vacuum = INCREMENTAL")
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
            conn.execute("PRAGMA busy_timeout = 10000")
            self._conn = conn
        return self._conn

    def _flush_pending_touches_locked(self, conn: sqlite3.Connection) -> None:
        """Persist buffered read timestamps and access counts (caller must hold self._lock)."""
        if not self._pending_touches:
            return
        rows = [(ts, delta, key) for key, (ts, delta) in self._pending_touches.items()]
        conn.executemany(
            "UPDATE preview_cache SET last_accessed_at = ?, access_count = access_count + ? WHERE cache_key = ?",
            rows,
        )
        self._pending_touches.clear()
        self._last_touch_flush = self._clock()

    @staticmethod
    def _safe_unlink(path: str) -> None:
        try:
            if path and os.path.exists(path):
                os.unlink(path)
        except OSError as exc:
            logger.debug("Failed to unlink cache blob %s: %s", path, exc)

    def _abs_blob_path(self, rel_path: str) -> str:
        return os.path.join(self._blob_dir, rel_path)

    def _write_blob_atomic(self, abs_path: str, payload: bytes, tmp_path: Optional[str] = None) -> None:
        os.makedirs(os.path.dirname(abs_path), exist_ok=True)
        tmp_path = tmp_path or f"{abs_path}.{threading.get_ident()}.tmp"
        try:
            with open(tmp_path, "wb") as f:
                f.write(payload)
            os.replace(tmp_path, abs_path)
        except OSError:
            self._safe_unlink(tmp_path)
            raise

    def _cleanup_orphan_blobs(self, conn: sqlite3.Connection) -> None:
        """Remove orphan .tmp or unindexed .enc files left behind by interrupted writes."""
        try:
            referenced = {
                os.path.normpath(self._abs_blob_path(row[0]))
                for row in conn.execute("SELECT rel_path FROM preview_cache").fetchall()
            }
            for root, _, filenames in os.walk(self._blob_dir):
                for fname in filenames:
                    full_path = os.path.normpath(os.path.join(root, fname))
                    if full_path in self._in_flight_paths:
                        continue
                    if fname.endswith(".tmp") or full_path not in referenced:
                        self._safe_unlink(full_path)
        except OSError as exc:
            logger.debug("Orphan cache blob cleanup skipped: %s", exc)

    def cleanup_orphan_blobs(self) -> None:
        """Scan blob directory and delete unindexed or leftover .tmp files asynchronously."""
        with self._lock:
            if self._closed:
                return
            conn = self._ensure_conn()
            referenced = {
                os.path.normpath(self._abs_blob_path(row[0]))
                for row in conn.execute("SELECT rel_path FROM preview_cache").fetchall()
            }
            in_flight = set(self._in_flight_paths)
        try:
            for root, _, filenames in os.walk(self._blob_dir):
                for fname in filenames:
                    full_path = os.path.normpath(os.path.join(root, fname))
                    if full_path in in_flight:
                        continue
                    if fname.endswith(".tmp") or full_path not in referenced:
                        self._safe_unlink(full_path)
        except OSError as exc:
            logger.debug("Orphan cache blob cleanup skipped: %s", exc)

    def prune_missing_blobs(self) -> int:
        """Remove preview_cache rows whose indexed encrypted blob file is missing on disk."""
        with self._lock:
            if self._closed:
                return 0
            try:
                conn = self._ensure_conn()
                rows = conn.execute(
                    "SELECT cache_key, rel_path FROM preview_cache"
                ).fetchall()
            except sqlite3.Error as exc:
                logger.warning("Preview cache missing-blob scan failed: %s", exc)
                return 0
            removed = 0
            for row in rows:
                rel_path = str(row["rel_path"] or "")
                if not rel_path:
                    continue
                abs_path = self._abs_blob_path(rel_path)
                if abs_path in self._in_flight_paths:
                    continue
                if os.path.isfile(abs_path):
                    continue
                self._pending_touches.pop(row["cache_key"], None)
                conn.execute(
                    "DELETE FROM preview_cache WHERE cache_key = ?",
                    (row["cache_key"],),
                )
                removed += 1
            if removed > 0:
                self._mutation_epoch += 1
                try:
                    conn.execute("PRAGMA incremental_vacuum(32)")
                except sqlite3.Error:
                    pass
            conn.commit()
            return removed

    @staticmethod
    def _is_corruption_error(exc: BaseException) -> bool:
        """Return True when a sqlite3.DatabaseError indicates a corrupt database file."""
        if not isinstance(exc, sqlite3.DatabaseError):
            return False
        msg = str(exc).lower()
        return any(token in msg for token in ("malformed", "not a database", "corrupt"))

    def _init_db(self) -> None:
        with self._lock:
            try:
                self._init_schema_locked()
            except sqlite3.DatabaseError as exc:
                if not self._is_corruption_error(exc):
                    raise
                logger.warning(
                    "Preview cache DB '%s' is corrupted (%s); quarantining and rebuilding.",
                    self._db_path,
                    exc,
                )
                self._quarantine_and_rebuild_locked()

    def _init_schema_locked(self) -> None:
        """Create/upgrade all preview cache tables on the active SQLite connection (caller holds lock)."""
        conn = self._ensure_conn()
        existing = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='preview_cache'"
        ).fetchone()
        if existing is not None:
            cols = {
                row[1]
                for row in conn.execute("PRAGMA table_info(preview_cache)").fetchall()
            }
            if "cache_key" not in cols or "access_count" not in cols:
                conn.execute("DROP TABLE IF EXISTS preview_cache")
                shutil.rmtree(self._blob_dir, ignore_errors=True)
                os.makedirs(self._blob_dir, exist_ok=True)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS preview_cache (
                cache_key TEXT PRIMARY KEY,
                content_id INTEGER NOT NULL,
                chunk_index INTEGER NOT NULL DEFAULT -1,
                category TEXT NOT NULL,
                content_type TEXT NOT NULL,
                source_hash_digest TEXT NOT NULL,
                rel_path TEXT NOT NULL,
                stored_size INTEGER NOT NULL,
                orig_size INTEGER NOT NULL,
                is_compressed INTEGER NOT NULL DEFAULT 0,
                is_encrypted INTEGER NOT NULL DEFAULT 1,
                created_at REAL NOT NULL,
                last_accessed_at REAL NOT NULL,
                access_count INTEGER NOT NULL DEFAULT 0
            )
        """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_preview_cache_cat_lru_v2 "
            "ON preview_cache(category, last_accessed_at ASC, access_count ASC, created_at ASC)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_preview_cache_global_lru_v2 "
            "ON preview_cache(last_accessed_at ASC, access_count ASC, created_at ASC)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_preview_cache_content "
            "ON preview_cache(content_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_preview_cache_cat_tier_lru "
            "ON preview_cache(category, chunk_index, last_accessed_at ASC, access_count ASC, created_at ASC)"
        )
        conn.execute("""
            CREATE TABLE IF NOT EXISTS chunk_map_cache (
                map_msg_id INTEGER PRIMARY KEY,
                api_id_digest TEXT NOT NULL,
                payload BLOB NOT NULL,
                updated_at REAL NOT NULL
            )
        """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_chunk_map_cache_lru "
            "ON chunk_map_cache(updated_at ASC)"
        )
        conn.execute("""
            CREATE TABLE IF NOT EXISTS thumbnail_cache (
                content_id INTEGER PRIMARY KEY,
                thumb_data BLOB NOT NULL,
                byte_size INTEGER NOT NULL,
                pack_msg_id INTEGER DEFAULT NULL,
                last_accessed_at REAL NOT NULL
            )
        """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_thumbnail_cache_lru "
            "ON thumbnail_cache(last_accessed_at ASC)"
        )
        conn.commit()

    def _clear_thumb_memory_locked(self) -> None:
        """Clear the in-memory thumbnail LRU (caller holds lock)."""
        self._thumb_mem_lru.clear()
        self._thumb_mem_bytes = 0

    def quick_check(self) -> tuple[bool, str]:
        """Run SQLite PRAGMA quick_check on the preview cache database under lock."""
        with self._lock:
            if self._closed:
                return False, "closed"
            try:
                conn = self._ensure_conn()
                row = conn.execute("PRAGMA quick_check").fetchone()
                result = str(row[0]) if row else ""
                return (result.lower() == "ok", result or "empty")
            except sqlite3.DatabaseError as exc:
                return False, str(exc)

    def quarantine_and_rebuild(self) -> dict[str, int]:
        """Quarantine a corrupt preview cache DB, rebuild schema, and salvage readable rows."""
        with self._lock:
            return self._quarantine_and_rebuild_locked()

    def _quarantine_and_rebuild_locked(self) -> dict[str, int]:
        """Internal quarantine/rebuild implementation (caller holds lock)."""
        stats = {"thumbnails_salvaged": 0, "chunk_maps_salvaged": 0}
        if self._conn is not None:
            try:
                self._conn.close()
            except sqlite3.Error as exc:
                logger.debug("Ignored error closing corrupt preview cache DB: %s", exc)
            self._conn = None
        self._pending_touches.clear()
        self._pending_thumb_touches.clear()
        self._clear_thumb_memory_locked()

        quarantined_path: Optional[str] = None
        if self._db_path != ":memory:":
            timestamp = int(time.time())
            for suffix in ("", "-wal", "-shm"):
                src = f"{self._db_path}{suffix}"
                if not os.path.exists(src):
                    continue
                dst = f"{self._db_path}.corrupt.{timestamp}{suffix}"
                try:
                    os.replace(src, dst)
                    if suffix == "":
                        quarantined_path = dst
                except OSError as exc:
                    logger.warning("Failed to quarantine %s (%s); removing instead.", src, exc)
                    self._safe_unlink(src)

        os.makedirs(os.path.dirname(os.path.abspath(self._db_path)), exist_ok=True)
        os.makedirs(self._blob_dir, exist_ok=True)
        self._init_schema_locked()
        conn = self._ensure_conn()

        src_conn: Optional[sqlite3.Connection] = None
        if quarantined_path and os.path.isfile(quarantined_path):
            uri_path = quote(os.path.abspath(quarantined_path).replace("\\", "/"), safe="/:")
            try:
                src_conn = sqlite3.connect(f"file:{uri_path}?mode=ro&immutable=1", uri=True)
                try:
                    thumb_ids = [
                        int(row[0])
                        for row in src_conn.execute(
                            "SELECT content_id FROM thumbnail_cache"
                        ).fetchall()
                    ]
                except sqlite3.DatabaseError:
                    thumb_ids = []
                for cid in thumb_ids:
                    try:
                        row = src_conn.execute(
                            "SELECT thumb_data, byte_size, pack_msg_id, last_accessed_at "
                            "FROM thumbnail_cache WHERE content_id = ?",
                            (cid,),
                        ).fetchone()
                        if not row or not row[0]:
                            continue
                        blob = bytes(row[0])
                        byte_size = int(row[1] or len(blob))
                        conn.execute(
                            "INSERT OR IGNORE INTO thumbnail_cache "
                            "(content_id, thumb_data, byte_size, pack_msg_id, last_accessed_at) "
                            "VALUES (?, ?, ?, ?, ?)",
                            (cid, sqlite3.Binary(blob), byte_size, row[2], float(row[3] or 0.0)),
                        )
                        stats["thumbnails_salvaged"] += 1
                    except (sqlite3.DatabaseError, TypeError, ValueError):
                        continue

                try:
                    map_ids = [
                        int(row[0])
                        for row in src_conn.execute("SELECT map_msg_id FROM chunk_map_cache").fetchall()
                    ]
                except sqlite3.DatabaseError:
                    map_ids = []
                for map_id in map_ids:
                    try:
                        row = src_conn.execute(
                            "SELECT api_id_digest, payload, updated_at FROM chunk_map_cache WHERE map_msg_id = ?",
                            (map_id,),
                        ).fetchone()
                        if not row or not row[1]:
                            continue
                        conn.execute(
                            "INSERT OR IGNORE INTO chunk_map_cache "
                            "(map_msg_id, api_id_digest, payload, updated_at) VALUES (?, ?, ?, ?)",
                            (map_id, row[0], sqlite3.Binary(bytes(row[1])), float(row[2] or 0.0)),
                        )
                        stats["chunk_maps_salvaged"] += 1
                    except (sqlite3.DatabaseError, TypeError, ValueError):
                        continue
            except sqlite3.DatabaseError as exc:
                logger.warning("Failed opening quarantined preview cache backup '%s': %s", quarantined_path, exc)
            finally:
                if src_conn is not None:
                    try:
                        src_conn.close()
                    except sqlite3.Error:
                        pass
            try:
                os.replace(quarantined_path, f"{quarantined_path}.recovered")
            except OSError as exc:
                logger.debug("Could not mark corrupt preview cache backup as recovered: %s", exc)

        self._cleanup_orphan_blobs(conn)
        conn.commit()
        return stats

    def _delete_row_and_blob(self, conn: sqlite3.Connection, row: Mapping[str, object] | sqlite3.Row) -> None:
        conn.execute("DELETE FROM preview_cache WHERE cache_key = ?", (row["cache_key"],))
        self._safe_unlink(self._abs_blob_path(str(row["rel_path"])))

    def _delete_rows_and_blobs(self, conn: sqlite3.Connection, rows) -> None:
        if not rows:
            return
        keys = []
        for row in rows:
            key = row["cache_key"]
            keys.append(key)
            self._pending_touches.pop(key, None)
            self._safe_unlink(self._abs_blob_path(row["rel_path"]))
        placeholders = ",".join("?" for _ in keys)
        conn.execute(f"DELETE FROM preview_cache WHERE cache_key IN ({placeholders})", keys)

    @staticmethod
    def _fetch_eviction_rows(
        conn: sqlite3.Connection,
        where_sql: str,
        params: tuple,
        *,
        non_head_only: bool,
    ):
        """Select one LRU eviction batch, optionally restricting to chunk_index != 0."""
        extra = " AND chunk_index != 0" if non_head_only else ""
        return conn.execute(
            f"""SELECT cache_key, rel_path, stored_size, chunk_index
                FROM preview_cache
                WHERE {where_sql}{extra}
                ORDER BY last_accessed_at ASC, access_count ASC, created_at ASC
                LIMIT 16""",
            params,
        ).fetchall()

    def _evict_for_write(
        self,
        conn: sqlite3.Connection,
        incoming_size: int,
        category: str,
        exclude_key: str,
    ) -> bool:
        """Enforce per-category quota, global cap, and disk free-space watermark with head-chunk priority."""
        total_cap = self._resolve_total_cap()
        base_cat_cap = self._category_quotas.get(category, total_cap)
        if total_cap > _DEFAULT_MAX_TOTAL_CACHE_SIZE:
            scaled_cat_cap = int(base_cat_cap * (total_cap / _DEFAULT_MAX_TOTAL_CACHE_SIZE))
            cat_cap = min(scaled_cat_cap, total_cap)
        else:
            cat_cap = min(base_cat_cap, total_cap)
        if incoming_size > cat_cap or incoming_size > total_cap:
            logger.debug(
                "Skipping cache write for %s (%d bytes): exceeds category (%d) or total (%d) cap",
                exclude_key,
                incoming_size,
                cat_cap,
                total_cap,
            )
            return False

        self._flush_pending_touches_locked(conn)

        # Step A: Enforce per-category quota, preferring non-head chunks while head chunks fit quota.
        cat_total = conn.execute(
            "SELECT COALESCE(SUM(stored_size), 0) FROM preview_cache WHERE category = ? AND cache_key != ?",
            (category, exclude_key),
        ).fetchone()[0]
        cat_head_total = conn.execute(
            "SELECT COALESCE(SUM(stored_size), 0) FROM preview_cache "
            "WHERE category = ? AND chunk_index = 0 AND cache_key != ?",
            (category, exclude_key),
        ).fetchone()[0]
        cat_head_cap = int(cat_cap * HEAD_CHUNK_QUOTA_RATIO)
        cat_target = cat_cap - incoming_size
        while cat_total > cat_target:
            rows = []
            if cat_head_total <= cat_head_cap:
                rows = self._fetch_eviction_rows(
                    conn,
                    "category = ? AND cache_key != ?",
                    (category, exclude_key),
                    non_head_only=True,
                )
            if not rows:
                rows = self._fetch_eviction_rows(
                    conn,
                    "category = ? AND cache_key != ?",
                    (category, exclude_key),
                    non_head_only=False,
                )
            if not rows:
                break
            to_delete = []
            for row in rows:
                to_delete.append(row)
                row_size = int(row["stored_size"] or 0)
                cat_total -= row_size
                if int(row["chunk_index"]) == 0:
                    cat_head_total -= row_size
                if cat_total <= cat_target:
                    break
            self._delete_rows_and_blobs(conn, to_delete)

        # Step B: Enforce global total cap across all categories with the same head preference.
        global_total = conn.execute(
            "SELECT COALESCE(SUM(stored_size), 0) FROM preview_cache WHERE cache_key != ?",
            (exclude_key,),
        ).fetchone()[0]
        global_head_total = conn.execute(
            "SELECT COALESCE(SUM(stored_size), 0) FROM preview_cache "
            "WHERE chunk_index = 0 AND cache_key != ?",
            (exclude_key,),
        ).fetchone()[0]
        global_head_cap = int(total_cap * HEAD_CHUNK_QUOTA_RATIO)
        global_target = total_cap - incoming_size
        while global_total > global_target:
            rows = []
            if global_head_total <= global_head_cap:
                rows = self._fetch_eviction_rows(
                    conn, "cache_key != ?", (exclude_key,), non_head_only=True
                )
            if not rows:
                rows = self._fetch_eviction_rows(
                    conn, "cache_key != ?", (exclude_key,), non_head_only=False
                )
            if not rows:
                break
            to_delete = []
            for row in rows:
                to_delete.append(row)
                row_size = int(row["stored_size"] or 0)
                global_total -= row_size
                if int(row["chunk_index"]) == 0:
                    global_head_total -= row_size
                if global_total <= global_target:
                    break
            self._delete_rows_and_blobs(conn, to_delete)

        # Step C: Disk free-space guard always wins over head retention (fail-open if still low).
        while True:
            try:
                free_bytes = shutil.disk_usage(self._blob_dir).free
            except OSError:
                break
            if free_bytes - incoming_size >= self._min_free_disk_bytes:
                break
            rows = self._fetch_eviction_rows(
                conn, "cache_key != ?", (exclude_key,), non_head_only=True
            )
            if not rows:
                rows = self._fetch_eviction_rows(
                    conn, "cache_key != ?", (exclude_key,), non_head_only=False
                )
            if not rows:
                logger.warning(
                    "Low disk space (%d free bytes < %d reserve); skipping disk cache write for %s",
                    free_bytes,
                    self._min_free_disk_bytes,
                    exclude_key,
                )
                return False
            self._delete_rows_and_blobs(conn, rows)

        return True

    def put(
        self,
        content_id: int,
        data: bytes,
        content_type: str,
        source_hash: str,
        orig_size: int,
        last_chunk=None,
        compress: Optional[bool] = None,
    ) -> bool:
        """Encrypt (and optionally gzip) a whole-file preview payload and store it on disk."""
        del last_chunk
        category = _category_for_content_type(content_type)
        use_gzip = (category == "text") if compress is None else bool(compress)
        raw_payload = gzip.compress(data) if use_gzip else data
        if source_hash:
            stored_payload = crypto_handler.encrypt(raw_payload, _derive_key(source_hash))
            is_encrypted = 1
        else:
            stored_payload = raw_payload
            is_encrypted = 0

        cache_key = f"file:{content_id}"
        rel_path = os.path.join(category, f"file_{content_id}.enc")
        abs_path = self._abs_blob_path(rel_path)
        tmp_path = f"{abs_path}.{threading.get_ident()}.tmp"
        norm_abs = os.path.normpath(abs_path)
        norm_tmp = os.path.normpath(tmp_path)
        digest = _hash_digest(source_hash) if source_hash else ""
        now = self._wall_clock()
        registered = False
        write_epoch = 0

        try:
            with self._lock:
                if self._closed:
                    return False
                conn = self._ensure_conn()
                try:
                    if not self._evict_for_write(conn, len(stored_payload), category, cache_key):
                        conn.commit()
                        return False
                    old_row = conn.execute(
                        "SELECT rel_path FROM preview_cache WHERE cache_key = ?", (cache_key,)
                    ).fetchone()
                    conn.commit()
                    write_epoch = self._mutation_epoch
                    self._in_flight_paths.add(norm_abs)
                    self._in_flight_paths.add(norm_tmp)
                    registered = True
                except (OSError, sqlite3.OperationalError) as exc:
                    logger.warning("Preview disk cache prepare skipped (fail-open) for %s: %s", cache_key, exc)
                    try:
                        conn.rollback()
                    except sqlite3.Error as rb_exc:
                        logger.debug("Preview cache rollback skipped for %s: %s", cache_key, rb_exc)
                    return False

            # Perform blocking disk write outside SQLite lock
            try:
                self._write_blob_atomic(abs_path, stored_payload, tmp_path=tmp_path)
            except OSError as exc:
                logger.warning("Preview disk cache write skipped (fail-open) for %s: %s", cache_key, exc)
                self._safe_unlink(abs_path)
                return False

            with self._lock:
                if self._closed or self._mutation_epoch != write_epoch:
                    self._safe_unlink(abs_path)
                    return False
                conn = self._ensure_conn()
                try:
                    # Re-enforce quotas under commit lock to close TOCTOU cap overshoot across concurrent writers.
                    if not self._evict_for_write(conn, len(stored_payload), category, cache_key):
                        conn.commit()
                        self._safe_unlink(abs_path)
                        return False
                    if old_row and os.path.normpath(old_row["rel_path"]) != os.path.normpath(rel_path):
                        self._safe_unlink(self._abs_blob_path(old_row["rel_path"]))
                    self._pending_touches.pop(cache_key, None)
                    conn.execute(
                        """INSERT OR REPLACE INTO preview_cache
                           (cache_key, content_id, chunk_index, category, content_type,
                            source_hash_digest, rel_path, stored_size, orig_size,
                            is_compressed, is_encrypted, created_at, last_accessed_at, access_count)
                           VALUES (?, ?, -1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)""",
                        (
                            cache_key,
                            content_id,
                            category,
                            content_type,
                            digest,
                            rel_path,
                            len(stored_payload),
                            int(orig_size),
                            1 if use_gzip else 0,
                            is_encrypted,
                            now,
                            now,
                        ),
                    )
                    conn.commit()
                    return True
                except (OSError, sqlite3.OperationalError) as exc:
                    logger.warning("Preview disk cache metadata commit failed for %s: %s", cache_key, exc)
                    try:
                        conn.rollback()
                    except sqlite3.Error as rb_exc:
                        logger.debug("Preview cache rollback skipped for %s: %s", cache_key, rb_exc)
                    self._safe_unlink(abs_path)
                    return False
        finally:
            if registered:
                with self._lock:
                    self._in_flight_paths.discard(norm_abs)
                    self._in_flight_paths.discard(norm_tmp)

    def put_chunk(
        self,
        content_id: int,
        chunk_index: int,
        encrypted_data: bytes,
        category: str,
        source_hash: str,
        orig_size: int,
    ) -> bool:
        """Persist raw Telegram AES-256-GCM ciphertext for a media chunk without re-encrypting."""
        if category not in ("video_chunk", "audio_chunk"):
            raise ValueError(f"Unsupported chunk cache category: {category}")
        if not encrypted_data:
            return False

        cache_key = f"chunk:{content_id}:{chunk_index}"
        rel_path = os.path.join(category, f"chunk_{content_id}_{chunk_index}.enc")
        abs_path = self._abs_blob_path(rel_path)
        tmp_path = f"{abs_path}.{threading.get_ident()}.tmp"
        norm_abs = os.path.normpath(abs_path)
        norm_tmp = os.path.normpath(tmp_path)
        digest = _hash_digest(source_hash) if source_hash else ""
        now = self._wall_clock()
        registered = False
        write_epoch = 0

        try:
            with self._lock:
                if self._closed:
                    return False
                conn = self._ensure_conn()
                try:
                    if not self._evict_for_write(conn, len(encrypted_data), category, cache_key):
                        conn.commit()
                        return False
                    conn.commit()
                    write_epoch = self._mutation_epoch
                    self._in_flight_paths.add(norm_abs)
                    self._in_flight_paths.add(norm_tmp)
                    registered = True
                except (OSError, sqlite3.OperationalError) as exc:
                    logger.warning("Chunk disk cache prepare skipped (fail-open) for %s: %s", cache_key, exc)
                    try:
                        conn.rollback()
                    except sqlite3.Error as rb_exc:
                        logger.debug("Preview cache rollback skipped for %s: %s", cache_key, rb_exc)
                    return False

            try:
                self._write_blob_atomic(abs_path, encrypted_data, tmp_path=tmp_path)
            except OSError as exc:
                logger.warning("Chunk disk cache write skipped (fail-open) for %s: %s", cache_key, exc)
                self._safe_unlink(abs_path)
                return False

            with self._lock:
                if self._closed or self._mutation_epoch != write_epoch:
                    self._safe_unlink(abs_path)
                    return False
                conn = self._ensure_conn()
                try:
                    # Re-enforce quotas under commit lock to close TOCTOU cap overshoot across concurrent writers.
                    if not self._evict_for_write(conn, len(encrypted_data), category, cache_key):
                        conn.commit()
                        self._safe_unlink(abs_path)
                        return False
                    self._pending_touches.pop(cache_key, None)
                    conn.execute(
                        """INSERT OR REPLACE INTO preview_cache
                           (cache_key, content_id, chunk_index, category, content_type,
                            source_hash_digest, rel_path, stored_size, orig_size,
                            is_compressed, is_encrypted, created_at, last_accessed_at, access_count)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 1, ?, ?, 0)""",
                        (
                            cache_key,
                            content_id,
                            int(chunk_index),
                            category,
                            category,
                            digest,
                            rel_path,
                            len(encrypted_data),
                            int(orig_size),
                            now,
                            now,
                        ),
                    )
                    conn.commit()
                    return True
                except (OSError, sqlite3.OperationalError) as exc:
                    logger.warning("Chunk disk cache metadata commit failed for %s: %s", cache_key, exc)
                    try:
                        conn.rollback()
                    except sqlite3.Error as rb_exc:
                        logger.debug("Preview cache rollback skipped for %s: %s", cache_key, rb_exc)
                    self._safe_unlink(abs_path)
                    return False
        finally:
            if registered:
                with self._lock:
                    self._in_flight_paths.discard(norm_abs)
                    self._in_flight_paths.discard(norm_tmp)

    def get(
        self,
        content_id: int,
        expected_hash: Optional[str] = None,
        expected_types=None,
    ) -> Optional[dict]:
        """Fetch, verify, decrypt, and record read stats for a whole-file preview entry."""
        cache_key = f"file:{content_id}"
        with self._lock:
            if self._closed:
                return None
            conn = self._ensure_conn()
            row = conn.execute(
                "SELECT * FROM preview_cache WHERE cache_key = ?", (cache_key,)
            ).fetchone()
            if not row:
                return None
            if expected_types is not None and row["content_type"] not in expected_types:
                return None
            if expected_hash and row["source_hash_digest"] != _hash_digest(expected_hash):
                self._delete_row_and_blob(conn, row)
                conn.commit()
                return None
            row_dict = dict(row)
            abs_path = self._abs_blob_path(row_dict["rel_path"])
            if not os.path.exists(abs_path):
                self._delete_row_and_blob(conn, row)
                conn.commit()
                return None

        # Read and decrypt outside SQLite lock
        try:
            with open(abs_path, "rb") as f:
                raw_bytes = f.read()
            if expected_hash:
                payload = (
                    decrypt_with_migrations(
                        raw_bytes,
                        _derive_key(expected_hash),
                        "file_chunk",
                        expected_hash[:32],
                        expected_hash[-32:],
                    )
                    if row_dict["is_encrypted"]
                    else raw_bytes
                )
                data = gzip.decompress(payload) if row_dict["is_compressed"] else payload
                decoded = True
            else:
                data = raw_bytes
                decoded = not bool(row_dict["is_encrypted"]) and not bool(row_dict["is_compressed"])
        except (ValueError, OSError, gzip.BadGzipFile, EOFError) as exc:
            logger.warning("Corrupt preview cache blob removed for %s: %s", cache_key, exc)
            with self._lock:
                if not self._closed:
                    conn = self._ensure_conn()
                    cur_row = conn.execute(
                        "SELECT cache_key, rel_path, source_hash_digest FROM preview_cache WHERE cache_key = ?",
                        (cache_key,),
                    ).fetchone()
                    if cur_row and cur_row["source_hash_digest"] == row_dict["source_hash_digest"]:
                        self._delete_row_and_blob(conn, cur_row)
                        conn.commit()
            return None

        now = self._wall_clock()
        with self._lock:
            if self._closed:
                return None
            prev_delta = self._pending_touches.get(cache_key, (0.0, 0))[1]
            new_delta = prev_delta + 1
            self._pending_touches[cache_key] = (now, new_delta)
            if len(self._pending_touches) >= 32 or (self._clock() - self._last_touch_flush) >= 15.0:
                conn = self._ensure_conn()
                self._flush_pending_touches_locked(conn)
                conn.commit()

        row_dict["last_accessed_at"] = now
        row_dict["access_count"] = int(row_dict["access_count"]) + new_delta
        row_dict["data"] = data
        row_dict["decoded"] = decoded
        row_dict["compressed_size"] = row_dict["stored_size"]
        return row_dict

    def get_chunk(self, content_id: int, chunk_index: int, expected_hash: str) -> Optional[bytes]:
        """Fetch, decrypt, and record read stats for a cached media chunk."""
        if not expected_hash:
            return None
        cache_key = f"chunk:{content_id}:{chunk_index}"
        expected_digest = _hash_digest(expected_hash)
        with self._lock:
            if self._closed:
                return None
            conn = self._ensure_conn()
            row = conn.execute(
                "SELECT rel_path, source_hash_digest, is_encrypted FROM preview_cache WHERE cache_key = ?",
                (cache_key,),
            ).fetchone()
            if not row:
                return None
            if row["source_hash_digest"] != expected_digest:
                self._delete_row_and_blob(conn, {"cache_key": cache_key, "rel_path": row["rel_path"]})
                conn.commit()
                return None
            rel_path = row["rel_path"]
            is_encrypted = row["is_encrypted"]
            abs_path = self._abs_blob_path(rel_path)
            if not os.path.exists(abs_path):
                self._delete_row_and_blob(conn, {"cache_key": cache_key, "rel_path": rel_path})
                conn.commit()
                return None

        try:
            with open(abs_path, "rb") as f:
                encrypted_bytes = f.read()
            plaintext = (
                decrypt_with_migrations(
                    encrypted_bytes,
                    _derive_key(expected_hash),
                    "file_chunk",
                    expected_hash[:32],
                    expected_hash[-32:],
                )
                if is_encrypted
                else encrypted_bytes
            )
        except (ValueError, OSError) as exc:
            logger.warning("Corrupt chunk cache blob removed for %s: %s", cache_key, exc)
            with self._lock:
                if not self._closed:
                    conn = self._ensure_conn()
                    cur_row = conn.execute(
                        "SELECT cache_key, rel_path, source_hash_digest FROM preview_cache WHERE cache_key = ?",
                        (cache_key,),
                    ).fetchone()
                    if cur_row and cur_row["source_hash_digest"] == expected_digest:
                        self._delete_row_and_blob(conn, cur_row)
                        conn.commit()
            return None

        now = self._wall_clock()
        with self._lock:
            if self._closed:
                return None
            prev_delta = self._pending_touches.get(cache_key, (0.0, 0))[1]
            self._pending_touches[cache_key] = (now, prev_delta + 1)
            if len(self._pending_touches) >= 32 or (self._clock() - self._last_touch_flush) >= 15.0:
                conn = self._ensure_conn()
                self._flush_pending_touches_locked(conn)
                conn.commit()
        return plaintext

    def get_chunk_slice(
        self,
        content_id: int,
        chunk_index: int,
        expected_hash: str,
        subblock_start: int,
        subblock_end: int,
    ) -> Optional[bytes]:
        """Decrypt only the inclusive sub-block range [subblock_start, subblock_end] of a cached video chunk."""
        if not expected_hash or not isinstance(subblock_start, int) or not isinstance(subblock_end, int):
            return None
        if isinstance(subblock_start, bool) or isinstance(subblock_end, bool):
            return None
        cache_key = f"chunk:{content_id}:{chunk_index}"
        expected_digest = _hash_digest(expected_hash)
        with self._lock:
            if self._closed:
                return None
            conn = self._ensure_conn()
            row = conn.execute(
                "SELECT rel_path, source_hash_digest, is_encrypted FROM preview_cache WHERE cache_key = ?",
                (cache_key,),
            ).fetchone()
            if not row:
                return None
            if row["source_hash_digest"] != expected_digest:
                self._delete_row_and_blob(conn, {"cache_key": cache_key, "rel_path": row["rel_path"]})
                conn.commit()
                return None
            rel_path = row["rel_path"]
            is_encrypted = bool(row["is_encrypted"])
            abs_path = self._abs_blob_path(rel_path)
            if not os.path.exists(abs_path):
                self._delete_row_and_blob(conn, {"cache_key": cache_key, "rel_path": rel_path})
                conn.commit()
                return None

        if not is_encrypted:
            return None

        key = _derive_key(expected_hash)
        try:
            with open(abs_path, "rb") as f:
                header = f.read(crypto_handler.SUBBLOCK_HEADER_SIZE)
                if not crypto_handler.is_subblocked_payload(header):
                    return None
                _version, block_size, plaintext_total_size = crypto_handler.parse_subblocked_header(header)
                num_blocks = (
                    (plaintext_total_size + block_size - 1) // block_size
                    if plaintext_total_size > 0
                    else 0
                )
                if subblock_start < 0 or subblock_end < subblock_start or subblock_end >= num_blocks:
                    return None
                pieces = []
                for subblock_idx in range(subblock_start, subblock_end + 1):
                    plain_offset = subblock_idx * block_size
                    expected_plain_len = min(block_size, plaintext_total_size - plain_offset)
                    frame_len = expected_plain_len + crypto_handler.SUBBLOCK_OVERHEAD
                    frame_offset = (
                        crypto_handler.SUBBLOCK_HEADER_SIZE
                        + subblock_idx * (block_size + crypto_handler.SUBBLOCK_OVERHEAD)
                    )
                    f.seek(frame_offset)
                    frame = f.read(frame_len)
                    if len(frame) != frame_len:
                        raise ValueError("Truncated sub-block frame in cached chunk.")
                    pieces.append(
                        crypto_handler.decrypt_subblock_frame_bytes(
                            frame, key, subblock_idx, expected_plain_len
                        )
                    )
        except (ValueError, OSError) as exc:
            logger.warning("Corrupt sub-block chunk cache blob removed for %s: %s", cache_key, exc)
            with self._lock:
                if not self._closed:
                    conn = self._ensure_conn()
                    cur_row = conn.execute(
                        "SELECT cache_key, rel_path, source_hash_digest FROM preview_cache WHERE cache_key = ?",
                        (cache_key,),
                    ).fetchone()
                    if cur_row and cur_row["source_hash_digest"] == expected_digest:
                        self._delete_row_and_blob(conn, cur_row)
                        conn.commit()
            return None

        now = self._wall_clock()
        with self._lock:
            if self._closed:
                return None
            prev_delta = self._pending_touches.get(cache_key, (0.0, 0))[1]
            self._pending_touches[cache_key] = (now, prev_delta + 1)
            if len(self._pending_touches) >= 32 or (self._clock() - self._last_touch_flush) >= 15.0:
                conn = self._ensure_conn()
                self._flush_pending_touches_locked(conn)
                conn.commit()
        return b"".join(pieces)

    @staticmethod
    def _normalize_sender_hints(raw_hints) -> dict[str, tuple[Optional[int], bool]]:
        """Normalize persisted JSON sender hints into {key: (sender_id, is_bot)} tuples."""
        if not isinstance(raw_hints, Mapping):
            return {}
        normalized: dict[str, tuple[Optional[int], bool]] = {}
        for key, value in raw_hints.items():
            if not isinstance(key, str) or not isinstance(value, (list, tuple)) or len(value) < 2:
                continue
            sender = value[0]
            if isinstance(sender, bool) or not isinstance(sender, int):
                sender = None
            normalized[key] = (sender, bool(value[1]))
        return normalized

    @staticmethod
    def _decode_chunk_map_payload(encrypted_payload: bytes, api_id: int | str) -> tuple[dict, dict]:
        """Decrypt, decompress, and parse one encrypted local chunk-map cache payload."""
        api_id_str = str(api_id)
        decrypted = decrypt_with_migrations(
            encrypted_payload,
            crypto_handler.generate_key_from_api_id(api_id_str),
            "cloud_db",
            api_id_str,
        )
        decoded = json.loads(zlib.decompress(decrypted).decode("utf-8"))
        if not isinstance(decoded, dict):
            raise ValueError("Chunk map cache payload must be a JSON object.")
        map_data = decoded.get("m")
        if not isinstance(map_data, dict):
            raise ValueError("Chunk map cache payload missing map object.")
        sender_hints = PreviewCacheManager._normalize_sender_hints(decoded.get("s"))
        return map_data, sender_hints

    def put_chunk_map(
        self,
        map_msg_id: int,
        api_id: int,
        map_data: dict,
        sender_hints: Optional[dict[str, tuple[Optional[int], bool]]] = None,
    ) -> bool:
        """Persist an encrypted local copy of one cloud map file plus sender routing hints."""
        if not isinstance(map_data, dict):
            return False
        serialized_hints: dict[str, list] = {}
        if isinstance(sender_hints, Mapping):
            for key, value in sender_hints.items():
                if not isinstance(value, (list, tuple)) or len(value) < 2:
                    continue
                sender = value[0]
                if isinstance(sender, bool) or not isinstance(sender, int):
                    sender = None
                serialized_hints[str(key)] = [sender, bool(value[1])]
        try:
            raw_json = json.dumps({"m": map_data, "s": serialized_hints}, separators=(",", ":")).encode("utf-8")
            compressed = zlib.compress(raw_json)
            encrypted = crypto_handler.encrypt(
                compressed, crypto_handler.generate_key_from_api_id(str(api_id))
            )
        except (TypeError, ValueError) as exc:
            logger.debug("Chunk map cache encoding skipped for %s: %s", map_msg_id, exc)
            return False

        api_digest = _hash_digest(f"api:{api_id}")
        now = self._wall_clock()
        with self._lock:
            if self._closed:
                return False
            conn = self._ensure_conn()
            try:
                conn.execute(
                    """INSERT INTO chunk_map_cache (map_msg_id, api_id_digest, payload, updated_at)
                       VALUES (?, ?, ?, ?)
                       ON CONFLICT(map_msg_id) DO UPDATE SET
                           api_id_digest = excluded.api_id_digest,
                           payload = excluded.payload,
                           updated_at = excluded.updated_at""",
                    (int(map_msg_id), api_digest, sqlite3.Binary(encrypted), now),
                )
                count = conn.execute("SELECT COUNT(*) FROM chunk_map_cache").fetchone()[0]
                overflow = int(count or 0) - _CHUNK_MAP_CACHE_LIMIT
                if overflow > 0:
                    conn.execute(
                        """DELETE FROM chunk_map_cache WHERE map_msg_id IN (
                               SELECT map_msg_id FROM chunk_map_cache
                               ORDER BY updated_at ASC, map_msg_id ASC LIMIT ?
                           )""",
                        (overflow,),
                    )
                conn.commit()
                return True
            except sqlite3.Error as exc:
                logger.debug("Chunk map cache write skipped for %s: %s", map_msg_id, exc)
                try:
                    conn.rollback()
                except sqlite3.Error:
                    pass
                return False

    def get_chunk_map(
        self, map_msg_id: int, api_id: int
    ) -> Optional[tuple[dict, dict[str, tuple[Optional[int], bool]]]]:
        """Return a cached decrypted map file and sender hints, or delete stale/corrupt rows."""
        expected_digest = _hash_digest(f"api:{api_id}")
        with self._lock:
            if self._closed:
                return None
            conn = self._ensure_conn()
            row = conn.execute(
                "SELECT api_id_digest, payload FROM chunk_map_cache WHERE map_msg_id = ?",
                (int(map_msg_id),),
            ).fetchone()
            if not row:
                return None
            if row["api_id_digest"] != expected_digest:
                conn.execute("DELETE FROM chunk_map_cache WHERE map_msg_id = ?", (int(map_msg_id),))
                conn.commit()
                return None
            payload = bytes(row["payload"])

        try:
            map_data, sender_hints = self._decode_chunk_map_payload(payload, api_id)
        except (ValueError, TypeError, zlib.error, UnicodeDecodeError) as exc:
            logger.warning("Corrupt local chunk map cache removed for %s: %s", map_msg_id, exc)
            with self._lock:
                if not self._closed:
                    conn = self._ensure_conn()
                    conn.execute(
                        "DELETE FROM chunk_map_cache WHERE map_msg_id = ? AND api_id_digest = ?",
                        (int(map_msg_id), expected_digest),
                    )
                    conn.commit()
            return None

        now = self._wall_clock()
        with self._lock:
            if self._closed:
                return None
            conn = self._ensure_conn()
            conn.execute(
                "UPDATE chunk_map_cache SET updated_at = ? WHERE map_msg_id = ?",
                (now, int(map_msg_id)),
            )
            conn.commit()
        return map_data, sender_hints

    def update_chunk_map_senders(
        self,
        map_msg_id: int,
        api_id: int,
        sender_hints: dict[str, tuple[Optional[int], bool]],
    ) -> None:
        """Merge newly discovered sender routing hints into an existing cached map entry."""
        if not sender_hints:
            return
        expected_digest = _hash_digest(f"api:{api_id}")
        with self._lock:
            if self._closed:
                return
            conn = self._ensure_conn()
            row = conn.execute(
                "SELECT api_id_digest, payload FROM chunk_map_cache WHERE map_msg_id = ?",
                (int(map_msg_id),),
            ).fetchone()
            if not row:
                return
            if row["api_id_digest"] != expected_digest:
                conn.execute("DELETE FROM chunk_map_cache WHERE map_msg_id = ?", (int(map_msg_id),))
                conn.commit()
                return
            payload = bytes(row["payload"])
        try:
            map_data, existing_hints = self._decode_chunk_map_payload(payload, api_id)
        except (ValueError, TypeError, zlib.error, UnicodeDecodeError) as exc:
            logger.warning("Corrupt local chunk map cache removed for %s: %s", map_msg_id, exc)
            with self._lock:
                if not self._closed:
                    conn = self._ensure_conn()
                    conn.execute(
                        "DELETE FROM chunk_map_cache WHERE map_msg_id = ? AND api_id_digest = ?",
                        (int(map_msg_id), expected_digest),
                    )
                    conn.commit()
            return
        merged = dict(existing_hints)
        merged.update(sender_hints)
        self.put_chunk_map(map_msg_id, api_id, map_data, merged)

    # --- Unified thumbnail cache (SQLite BLOB table + independent memory/disk quotas) ---

    def _flush_thumb_touches_locked(self, conn: sqlite3.Connection) -> None:
        """Persist buffered thumbnail access timestamps (caller must hold self._lock)."""
        if not self._pending_thumb_touches:
            return
        rows = [(ts, cid) for cid, ts in self._pending_thumb_touches.items()]
        conn.executemany(
            "UPDATE thumbnail_cache SET last_accessed_at = ? WHERE content_id = ?",
            rows,
        )
        self._pending_thumb_touches.clear()
        self._last_thumb_touch_flush = self._clock()

    def _thumb_mem_get_locked(self, content_id: int) -> Optional[bytes]:
        """Read one thumbnail from the in-memory LRU and promote it (caller holds lock)."""
        entry = self._thumb_mem_lru.get(content_id)
        if entry is None:
            return None
        data, _ts = entry
        self._thumb_mem_lru.move_to_end(content_id)
        self._thumb_mem_lru[content_id] = (data, self._clock())
        return data

    def _thumb_mem_put_locked(self, content_id: int, data: bytes) -> None:
        """Insert/replace one thumbnail in the bounded in-memory LRU (caller holds lock)."""
        if content_id in self._thumb_mem_lru:
            old_data, _ = self._thumb_mem_lru.pop(content_id)
            self._thumb_mem_bytes = max(0, self._thumb_mem_bytes - len(old_data))
        if self._thumb_mem_cap_bytes <= 0 or len(data) > self._thumb_mem_cap_bytes:
            return
        self._thumb_mem_lru[content_id] = (data, self._clock())
        self._thumb_mem_bytes += len(data)
        while self._thumb_mem_bytes > self._thumb_mem_cap_bytes and self._thumb_mem_lru:
            _evicted_id, (evicted_data, _) = self._thumb_mem_lru.popitem(last=False)
            self._thumb_mem_bytes = max(0, self._thumb_mem_bytes - len(evicted_data))

    def _thumb_mem_delete_locked(self, content_id: int) -> None:
        """Remove one thumbnail from the in-memory LRU (caller holds lock)."""
        old = self._thumb_mem_lru.pop(content_id, None)
        if old is not None:
            self._thumb_mem_bytes = max(0, self._thumb_mem_bytes - len(old[0]))

    def _record_thumb_touch_locked(self, conn: sqlite3.Connection, content_id: int) -> None:
        """Debounce and flush thumbnail last_accessed_at updates (caller holds lock)."""
        self._pending_thumb_touches[content_id] = self._wall_clock()
        if (
            len(self._pending_thumb_touches) >= _THUMBNAIL_TOUCH_FLUSH_HITS
            or (self._clock() - self._last_thumb_touch_flush) >= _THUMBNAIL_TOUCH_FLUSH_SECONDS
        ):
            self._flush_thumb_touches_locked(conn)
            conn.commit()

    def _get_thumbnail_locked(self, conn: sqlite3.Connection, content_id: int) -> Optional[bytes]:
        """Serve one thumbnail from memory LRU or SQLite, promoting it on hit (caller holds lock)."""
        cached = self._thumb_mem_get_locked(content_id)
        if cached is not None:
            self._record_thumb_touch_locked(conn, content_id)
            return cached
        row = conn.execute(
            "SELECT thumb_data FROM thumbnail_cache WHERE content_id = ?",
            (content_id,),
        ).fetchone()
        if not row or not row[0]:
            return None
        blob = bytes(row[0])
        self._thumb_mem_put_locked(content_id, blob)
        self._record_thumb_touch_locked(conn, content_id)
        return blob

    def get_thumbnail_bytes(self, content_id: int) -> Optional[bytes]:
        """Return raw thumbnail bytes for one content_id, or None when absent."""
        with self._lock:
            if self._closed:
                return None
            try:
                conn = self._ensure_conn()
                return self._get_thumbnail_locked(conn, int(content_id))
            except sqlite3.Error as exc:
                logger.warning("Thumbnail cache read failed for %s: %s", content_id, exc)
                return None

    def get_thumbnails_batch(self, content_ids: Sequence[int]) -> dict[int, bytes]:
        """Return available raw thumbnail bytes for the requested content_ids."""
        if not content_ids:
            return {}
        result: dict[int, bytes] = {}
        with self._lock:
            if self._closed:
                return {}
            try:
                conn = self._ensure_conn()
                missing: list[int] = []
                seen: set[int] = set()
                for raw_id in content_ids:
                    cid = int(raw_id)
                    if cid in seen:
                        continue
                    seen.add(cid)
                    cached = self._thumb_mem_get_locked(cid)
                    if cached is not None:
                        result[cid] = cached
                        self._record_thumb_touch_locked(conn, cid)
                    else:
                        missing.append(cid)
                for i in range(0, len(missing), 900):
                    batch = missing[i:i + 900]
                    placeholders = ",".join("?" for _ in batch)
                    rows = conn.execute(
                        f"SELECT content_id, thumb_data FROM thumbnail_cache WHERE content_id IN ({placeholders})",
                        batch,
                    ).fetchall()
                    for row in rows:
                        blob = bytes(row[1]) if row[1] else b""
                        if not blob:
                            continue
                        cid = int(row[0])
                        result[cid] = blob
                        self._thumb_mem_put_locked(cid, blob)
                        self._record_thumb_touch_locked(conn, cid)
                return result
            except sqlite3.Error as exc:
                logger.warning("Batch thumbnail cache read failed: %s", exc)
                return result

    def get_existing_thumbnail_ids(self, content_ids: Sequence[int]) -> set[int]:
        """Return the subset of content_ids currently stored in thumbnail_cache."""
        if not content_ids:
            return set()
        requested = {int(cid) for cid in content_ids}
        found: set[int] = set()
        with self._lock:
            if self._closed:
                return set()
            try:
                conn = self._ensure_conn()
                for cid in requested:
                    if cid in self._thumb_mem_lru:
                        found.add(cid)
                remaining = sorted(requested - found)
                for i in range(0, len(remaining), 900):
                    batch = remaining[i:i + 900]
                    placeholders = ",".join("?" for _ in batch)
                    rows = conn.execute(
                        f"SELECT content_id FROM thumbnail_cache WHERE content_id IN ({placeholders})",
                        batch,
                    ).fetchall()
                    found.update(int(row[0]) for row in rows)
                return found
            except sqlite3.Error as exc:
                logger.warning("Existing thumbnail ID lookup failed: %s", exc)
                return found

    def _evict_thumbnails_for_incoming_locked(
        self, conn: sqlite3.Connection, incoming_size: int, exclude_content_id: int
    ) -> bool:
        """Enforce independent thumbnail quota and disk reserve (never touches preview_cache)."""
        quota = self._thumbnail_disk_quota_bytes
        if quota <= 0 or incoming_size > quota:
            return False
        self._flush_thumb_touches_locked(conn)
        total = int(
            conn.execute(
                "SELECT COALESCE(SUM(byte_size), 0) FROM thumbnail_cache WHERE content_id != ?",
                (exclude_content_id,),
            ).fetchone()[0]
            or 0
        )
        while total + incoming_size > quota:
            rows = conn.execute(
                "SELECT content_id, byte_size FROM thumbnail_cache "
                "WHERE content_id != ? ORDER BY last_accessed_at ASC LIMIT 50",
                (exclude_content_id,),
            ).fetchall()
            if not rows:
                return False
            for row in rows:
                evict_id = int(row[0])
                evict_size = int(row[1] or 0)
                conn.execute("DELETE FROM thumbnail_cache WHERE content_id = ?", (evict_id,))
                self._pending_thumb_touches.pop(evict_id, None)
                self._thumb_mem_delete_locked(evict_id)
                total = max(0, total - evict_size)
                if total + incoming_size <= quota:
                    break

        while True:
            try:
                free_bytes = shutil.disk_usage(self._blob_dir).free
            except OSError:
                break
            if free_bytes - incoming_size >= self._min_free_disk_bytes:
                break
            rows = conn.execute(
                "SELECT content_id, byte_size FROM thumbnail_cache "
                "WHERE content_id != ? ORDER BY last_accessed_at ASC LIMIT 50",
                (exclude_content_id,),
            ).fetchall()
            if not rows:
                logger.warning(
                    "Low disk space (%d free bytes < %d reserve); skipping thumbnail cache write for %s.",
                    free_bytes,
                    self._min_free_disk_bytes,
                    exclude_content_id,
                )
                return False
            for row in rows:
                evict_id = int(row[0])
                conn.execute("DELETE FROM thumbnail_cache WHERE content_id = ?", (evict_id,))
                self._pending_thumb_touches.pop(evict_id, None)
                self._thumb_mem_delete_locked(evict_id)
        return True

    def _put_thumbnail_locked(
        self, conn: sqlite3.Connection, content_id: int, thumb_bytes: bytes, pack_msg_id: Optional[int]
    ) -> bool:
        """Upsert one thumbnail into thumbnail_cache and memory LRU (caller holds lock)."""
        if not thumb_bytes or len(thumb_bytes) == 0:
            return False
        blob = bytes(thumb_bytes)
        if not self._evict_thumbnails_for_incoming_locked(conn, len(blob), content_id):
            return False
        now = self._wall_clock()
        conn.execute(
            """INSERT INTO thumbnail_cache
               (content_id, thumb_data, byte_size, pack_msg_id, last_accessed_at)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(content_id) DO UPDATE SET
                   thumb_data = excluded.thumb_data,
                   byte_size = excluded.byte_size,
                   pack_msg_id = excluded.pack_msg_id,
                   last_accessed_at = excluded.last_accessed_at""",
            (content_id, sqlite3.Binary(blob), len(blob), pack_msg_id, now),
        )
        self._pending_thumb_touches.pop(content_id, None)
        self._thumb_mem_put_locked(content_id, blob)
        return True

    def put_thumbnail(
        self, content_id: int, thumb_bytes: bytes, *, pack_msg_id: Optional[int] = None
    ) -> bool:
        """Store one thumbnail blob (rejecting empty blobs) under the independent quota."""
        if not thumb_bytes:
            return False
        with self._lock:
            if self._closed:
                return False
            try:
                cid = int(content_id)
            except (TypeError, ValueError):
                return False
            conn = self._ensure_conn()
            try:
                saved = self._put_thumbnail_locked(conn, cid, thumb_bytes, pack_msg_id)
                conn.commit()
                return saved
            except sqlite3.Error as exc:
                logger.warning("Thumbnail cache write failed for %s: %s", content_id, exc)
                try:
                    conn.rollback()
                except sqlite3.Error:
                    pass
                return False

    def put_thumbnails_batch(
        self, items: Mapping[int, bytes], *, pack_msg_id: Optional[int] = None
    ) -> int:
        """Store multiple thumbnail blobs in one transaction and return persisted count."""
        if not items:
            return 0
        saved_count = 0
        with self._lock:
            if self._closed:
                return 0
            conn = self._ensure_conn()
            try:
                for raw_id, blob in items.items():
                    try:
                        cid = int(raw_id)
                    except (TypeError, ValueError):
                        continue
                    if self._put_thumbnail_locked(conn, cid, blob, pack_msg_id):
                        saved_count += 1
                conn.commit()
                return saved_count
            except sqlite3.Error as exc:
                logger.warning("Batch thumbnail cache write failed: %s", exc)
                try:
                    conn.rollback()
                except sqlite3.Error:
                    pass
                return 0

    def delete_thumbnails(self, content_ids: Sequence[int]) -> int:
        """Delete thumbnail_cache rows (and memory entries) for the given content_ids."""
        if not content_ids:
            return 0
        ids = [int(cid) for cid in content_ids]
        with self._lock:
            if self._closed:
                return 0
            conn = self._ensure_conn()
            deleted = 0
            for cid in ids:
                self._pending_thumb_touches.pop(cid, None)
                self._thumb_mem_delete_locked(cid)
            for i in range(0, len(ids), 900):
                batch = ids[i:i + 900]
                placeholders = ",".join("?" for _ in batch)
                cur = conn.execute(
                    f"DELETE FROM thumbnail_cache WHERE content_id IN ({placeholders})", batch
                )
                deleted += cur.rowcount or 0
            if deleted > 0:
                conn.execute("PRAGMA incremental_vacuum(32)")
            conn.commit()
            return deleted

    def evict_idle_thumbnail_memory(self, max_idle_seconds: float = 300.0) -> int:
        """Drop in-memory thumbnails not read within max_idle_seconds."""
        with self._lock:
            if self._closed:
                return 0
            now = self._clock()
            stale_ids = [
                cid for cid, (_data, ts) in self._thumb_mem_lru.items()
                if (now - ts) >= max_idle_seconds
            ]
            for cid in stale_ids:
                self._thumb_mem_delete_locked(cid)
            return len(stale_ids)

    def clear_thumbnail_memory_cache(self) -> None:
        """Release all in-memory thumbnail bytes without touching SQLite rows."""
        with self._lock:
            self._clear_thumb_memory_locked()
            self._pending_thumb_touches.clear()

    def get_thumbnail_cache_stats(self) -> dict[str, int]:
        """Return disk/memory usage counters for the thumbnail cache."""
        with self._lock:
            disk_entries = 0
            disk_bytes = 0
            if not self._closed:
                try:
                    conn = self._ensure_conn()
                    row = conn.execute(
                        "SELECT COUNT(*), COALESCE(SUM(byte_size), 0) FROM thumbnail_cache"
                    ).fetchone()
                    disk_entries = int(row[0] or 0)
                    disk_bytes = int(row[1] or 0)
                except sqlite3.Error as exc:
                    logger.debug("Thumbnail cache stats query failed: %s", exc)
            return {
                "disk_entries": disk_entries,
                "disk_bytes": disk_bytes,
                "disk_quota_bytes": self._thumbnail_disk_quota_bytes,
                "memory_entries": len(self._thumb_mem_lru),
                "memory_bytes": self._thumb_mem_bytes,
                "memory_cap_bytes": self._thumb_mem_cap_bytes,
            }

    def delete(self, content_id: int) -> None:
        """Delete whole-file and chunk cache entries associated with content_id."""
        self.delete_many([content_id])

    def delete_many(self, content_ids: list[int]) -> None:
        """Delete all cache entries and blob files for the given content IDs."""
        if not content_ids:
            return
        with self._lock:
            if self._closed:
                return
            conn = self._ensure_conn()
            deleted = 0
            for i in range(0, len(content_ids), 900):
                batch = content_ids[i:i + 900]
                placeholders = ",".join("?" for _ in batch)
                rows = conn.execute(
                    f"SELECT cache_key, rel_path FROM preview_cache WHERE content_id IN ({placeholders})",
                    batch,
                ).fetchall()
                for row in rows:
                    self._pending_touches.pop(row["cache_key"], None)
                    self._safe_unlink(self._abs_blob_path(row["rel_path"]))
                cur = conn.execute(
                    f"DELETE FROM preview_cache WHERE content_id IN ({placeholders})",
                    batch,
                )
                deleted += cur.rowcount or 0
            # Remove matching thumbnails from both SQLite and the in-memory LRU.
            thumb_deleted = 0
            for cid in content_ids:
                self._pending_thumb_touches.pop(cid, None)
                self._thumb_mem_delete_locked(cid)
            for i in range(0, len(content_ids), 900):
                batch = content_ids[i:i + 900]
                placeholders = ",".join("?" for _ in batch)
                cur = conn.execute(
                    f"DELETE FROM thumbnail_cache WHERE content_id IN ({placeholders})",
                    batch,
                )
                thumb_deleted += cur.rowcount or 0
            self._mutation_epoch += 1
            if deleted > 0 or thumb_deleted > 0:
                conn.execute("PRAGMA incremental_vacuum(32)")
            conn.commit()

    def get_total_size(self, category: Optional[str] = None) -> int:
        with self._lock:
            if self._closed:
                return 0
            conn = self._ensure_conn()
            if category:
                cur = conn.execute(
                    "SELECT COALESCE(SUM(stored_size), 0) FROM preview_cache WHERE category = ?",
                    (category,),
                )
            else:
                cur = conn.execute("SELECT COALESCE(SUM(stored_size), 0) FROM preview_cache")
            return cur.fetchone()[0]

    def clear_all(self) -> dict[str, int]:
        """Remove all cached preview entries and encrypted blobs from disk and database."""
        with self._lock:
            if self._closed:
                return {"cleared_entries": 0, "freed_bytes": 0}
            conn = self._ensure_conn()
            self._mutation_epoch += 1
            self._pending_touches.clear()
            rows = conn.execute(
                "SELECT cache_key, rel_path, stored_size FROM preview_cache"
            ).fetchall()
            cleared_entries = len(rows)
            freed_bytes = sum(int(row["stored_size"] or 0) for row in rows)
            for row in rows:
                self._delete_row_and_blob(conn, row)
            conn.execute("DELETE FROM chunk_map_cache")
            thumb_rows = conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(byte_size), 0) FROM thumbnail_cache"
            ).fetchone()
            thumb_entries = int(thumb_rows[0] or 0)
            thumb_bytes = int(thumb_rows[1] or 0)
            conn.execute("DELETE FROM thumbnail_cache")
            self._pending_thumb_touches.clear()
            self._clear_thumb_memory_locked()
            self._cleanup_orphan_blobs(conn)
            if cleared_entries > 0 or thumb_entries > 0:
                conn.execute("PRAGMA incremental_vacuum(64)")
            conn.commit()
            return {
                "cleared_entries": cleared_entries + thumb_entries,
                "freed_bytes": freed_bytes + thumb_bytes,
            }

    def get_read_stats(self, cache_key: str) -> Optional[dict]:
        """Return read tracking metadata for a cache key."""
        with self._lock:
            if self._closed:
                return None
            conn = self._ensure_conn()
            self._flush_pending_touches_locked(conn)
            conn.commit()
            row = conn.execute(
                "SELECT cache_key, category, stored_size, created_at, last_accessed_at, access_count "
                "FROM preview_cache WHERE cache_key = ?",
                (cache_key,),
            ).fetchone()
            return dict(row) if row else None

    def evict(self, incoming_size: int) -> None:
        """Evict least-recently-read entries until total + incoming <= global cap."""
        with self._lock:
            if self._closed:
                return
            conn = self._ensure_conn()
            self._flush_pending_touches_locked(conn)
            total_cap = self._resolve_total_cap()
            total = conn.execute("SELECT COALESCE(SUM(stored_size), 0) FROM preview_cache").fetchone()[0]
            head_total = conn.execute(
                "SELECT COALESCE(SUM(stored_size), 0) FROM preview_cache WHERE chunk_index = 0"
            ).fetchone()[0]
            head_cap = int(total_cap * HEAD_CHUNK_QUOTA_RATIO)
            target = total_cap - incoming_size
            evicted = 0
            while total > target:
                rows = []
                if head_total <= head_cap:
                    rows = self._fetch_eviction_rows(
                        conn, "1 = 1", (), non_head_only=True
                    )
                if not rows:
                    rows = self._fetch_eviction_rows(
                        conn, "1 = 1", (), non_head_only=False
                    )
                if not rows:
                    break
                to_delete = []
                for row in rows:
                    to_delete.append(row)
                    row_size = int(row["stored_size"] or 0)
                    total -= row_size
                    if int(row["chunk_index"]) == 0:
                        head_total -= row_size
                    evicted += 1
                    if total <= target:
                        break
                self._delete_rows_and_blobs(conn, to_delete)
            if evicted > 0:
                conn.execute("PRAGMA incremental_vacuum(32)")
            conn.commit()

    def close(self) -> None:
        """Flush buffered read stats and close the SQLite connection safely under lock."""
        with self._lock:
            self._closed = True
            if self._conn is not None:
                try:
                    self._flush_pending_touches_locked(self._conn)
                    self._flush_thumb_touches_locked(self._conn)
                    self._conn.commit()
                    self._conn.close()
                except sqlite3.Error as exc:
                    logger.debug("Error closing preview cache connection: %s", exc)
                finally:
                    self._conn = None
            self._pending_thumb_touches.clear()
            self._clear_thumb_memory_locked()

    def reopen(self) -> None:
        """Re-initialize cache directory and SQLite schema if previously closed (e.g. re-login)."""
        with self._lock:
            if not self._closed:
                return
            os.makedirs(os.path.dirname(os.path.abspath(self._db_path)), exist_ok=True)
            os.makedirs(self._blob_dir, exist_ok=True)
            self._closed = False
        self._init_db()
