import gzip
import hashlib
import logging
import os
import shutil
import sqlite3
import threading
import time
from typing import Callable, Mapping, Optional

from core_app.core import crypto_handler
from core_app.core.settings_manager import SettingsManager
from core_app.migrations import decrypt_with_migrations

logger = logging.getLogger(__name__)

DB_PATH = "./file/user_data/local_previews.db"
_DEFAULT_MAX_TOTAL_CACHE_SIZE = 3 * 1024 * 1024 * 1024  # 3 GB global cap
MAX_TOTAL_CACHE_SIZE = _DEFAULT_MAX_TOTAL_CACHE_SIZE
MAX_CACHE_SIZE = MAX_TOTAL_CACHE_SIZE
MIN_FREE_DISK_BYTES = 512 * 1024 * 1024  # 512 MB disk reserve watermark
MIN_CACHE_LIMIT_GB = 1
MAX_CACHE_LIMIT_GB = 10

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
        db_path: str = DB_PATH,
        *,
        max_total_cache_bytes: Optional[int] = None,
        category_quotas: Optional[dict[str, int]] = None,
        min_free_disk_bytes: Optional[int] = None,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
    ):
        if db_path in (
            "./file/user_data/local_previews.db",
            "file/user_data/local_previews.db",
            os.path.abspath("./file/user_data/local_previews.db"),
            os.path.abspath("file/user_data/local_previews.db"),
        ):
            db_path = os.path.join(SettingsManager().settings_dir, "local_previews.db")
        self._db_path = db_path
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

    def _init_db(self) -> None:
        with self._lock:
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
            conn.commit()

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

    def _evict_for_write(
        self,
        conn: sqlite3.Connection,
        incoming_size: int,
        category: str,
        exclude_key: str,
    ) -> bool:
        """Enforce per-category quota, global cap, and disk free-space watermark using LRU read order."""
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

        # Step A: Enforce per-category quota (least-recently-read first in batches)
        cat_total = conn.execute(
            "SELECT COALESCE(SUM(stored_size), 0) FROM preview_cache WHERE category = ? AND cache_key != ?",
            (category, exclude_key),
        ).fetchone()[0]
        cat_target = cat_cap - incoming_size
        while cat_total > cat_target:
            rows = conn.execute(
                """SELECT cache_key, rel_path, stored_size
                   FROM preview_cache
                   WHERE category = ? AND cache_key != ?
                   ORDER BY last_accessed_at ASC, access_count ASC, created_at ASC
                   LIMIT 16""",
                (category, exclude_key),
            ).fetchall()
            if not rows:
                break
            to_delete = []
            for row in rows:
                to_delete.append(row)
                cat_total -= row["stored_size"]
                if cat_total <= cat_target:
                    break
            self._delete_rows_and_blobs(conn, to_delete)

        # Step B: Enforce global total cap across all categories
        global_total = conn.execute(
            "SELECT COALESCE(SUM(stored_size), 0) FROM preview_cache WHERE cache_key != ?",
            (exclude_key,),
        ).fetchone()[0]
        global_target = total_cap - incoming_size
        while global_total > global_target:
            rows = conn.execute(
                """SELECT cache_key, rel_path, stored_size
                   FROM preview_cache
                   WHERE cache_key != ?
                   ORDER BY last_accessed_at ASC, access_count ASC, created_at ASC
                   LIMIT 16""",
                (exclude_key,),
            ).fetchall()
            if not rows:
                break
            to_delete = []
            for row in rows:
                to_delete.append(row)
                global_total -= row["stored_size"]
                if global_total <= global_target:
                    break
            self._delete_rows_and_blobs(conn, to_delete)

        # Step C: Disk free-space guard (fail-open if disk stays below reserve watermark)
        while True:
            try:
                free_bytes = shutil.disk_usage(self._blob_dir).free
            except OSError:
                break
            if free_bytes - incoming_size >= self._min_free_disk_bytes:
                break
            rows = conn.execute(
                """SELECT cache_key, rel_path, stored_size
                   FROM preview_cache
                   WHERE cache_key != ?
                   ORDER BY last_accessed_at ASC, access_count ASC, created_at ASC
                   LIMIT 16""",
                (exclude_key,),
            ).fetchall()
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
            self._mutation_epoch += 1
            if deleted > 0:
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
            self._cleanup_orphan_blobs(conn)
            if cleared_entries > 0:
                conn.execute("PRAGMA incremental_vacuum(64)")
            conn.commit()
            return {"cleared_entries": cleared_entries, "freed_bytes": freed_bytes}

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
            target = total_cap - incoming_size
            evicted = 0
            while total > target:
                rows = conn.execute(
                    """SELECT cache_key, rel_path, stored_size
                       FROM preview_cache
                       ORDER BY last_accessed_at ASC, access_count ASC, created_at ASC
                       LIMIT 16"""
                ).fetchall()
                if not rows:
                    break
                to_delete = []
                for row in rows:
                    to_delete.append(row)
                    total -= row["stored_size"]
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
                    self._conn.commit()
                    self._conn.close()
                except sqlite3.Error as exc:
                    logger.debug("Error closing preview cache connection: %s", exc)
                finally:
                    self._conn = None

    def reopen(self) -> None:
        """Re-initialize cache directory and SQLite schema if previously closed (e.g. re-login)."""
        with self._lock:
            if not self._closed:
                return
            os.makedirs(os.path.dirname(os.path.abspath(self._db_path)), exist_ok=True)
            os.makedirs(self._blob_dir, exist_ok=True)
            self._closed = False
        self._init_db()
