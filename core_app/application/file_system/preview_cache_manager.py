"""Thin facade coordinating PreviewBlobStore, ThumbnailCacheStore, and chunk_map_cache."""

import json
import logging
import os
import shutil
import sqlite3
import threading
import time
import zlib
from typing import Callable, Mapping, Optional, Sequence
from urllib.parse import quote

from core_app.application.file_system.preview_blob_store import (
    HEAD_CHUNK_QUOTA_RATIO,
    PreviewBlobStore,
    category_for_content_type as _category_for_content_type,
    derive_key as _derive_key,
    hash_digest as _hash_digest,
)
from core_app.application.file_system.thumbnail.cache_store import ThumbnailCacheStore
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
_CHUNK_MAP_CACHE_LIMIT = 512
DEFAULT_THUMBNAIL_DISK_QUOTA_BYTES = 200 * 1024 * 1024  # 200 MB independent thumbnail quota
DEFAULT_THUMBNAIL_MEMORY_LRU_BYTES = 50 * 1024 * 1024   # 50 MB in-memory thumbnail LRU

CATEGORY_QUOTAS: dict[str, int] = {
    "video_chunk": 1536 * 1024 * 1024,  # 1.5 GB
    "audio_chunk": 800 * 1024 * 1024,   # 800 MB
    "document": 500 * 1024 * 1024,      # 500 MB
    "image": 300 * 1024 * 1024,         # 300 MB
    "text": 200 * 1024 * 1024,          # 200 MB
}

__all__ = [
    "DB_PATH",
    "get_default_db_path",
    "MAX_TOTAL_CACHE_SIZE",
    "MAX_CACHE_SIZE",
    "MIN_FREE_DISK_BYTES",
    "MIN_CACHE_LIMIT_GB",
    "MAX_CACHE_LIMIT_GB",
    "HEAD_CHUNK_QUOTA_RATIO",
    "DEFAULT_THUMBNAIL_DISK_QUOTA_BYTES",
    "DEFAULT_THUMBNAIL_MEMORY_LRU_BYTES",
    "CATEGORY_QUOTAS",
    "PreviewCacheManager",
    "_category_for_content_type",
    "_hash_digest",
    "_derive_key",
]


class PreviewCacheManager:
    """SQLite-indexed facade delegating encrypted blob and thumbnail caches to specialized stores."""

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
            db_path = DB_PATH if DB_PATH else get_default_db_path()
        self._db_path = str(db_path)
        self._blob_dir = os.path.join(
            os.path.dirname(os.path.abspath(self._db_path)), "preview_cache_blobs"
        )
        self._lock = threading.Lock()
        self._closed = False
        self._conn: Optional[sqlite3.Connection] = None
        self._clock: Callable[[], float] = clock
        self._wall_clock: Callable[[], float] = wall_clock
        self._category_quotas: dict[str, int] = dict(
            CATEGORY_QUOTAS if category_quotas is None else category_quotas
        )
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

        self._blob_store = PreviewBlobStore(
            self,
            lock=self._lock,
            ensure_conn=self._ensure_conn,
            is_closed=lambda: self._closed,
            blob_dir=self._blob_dir,
            resolve_total_cap=self._resolve_total_cap,
            category_quotas=self._category_quotas,
            min_free_disk_bytes=self._min_free_disk_bytes,
            clock=self._clock,
            wall_clock=self._wall_clock,
        )
        self._thumb_store = ThumbnailCacheStore(
            lock=self._lock,
            ensure_conn=self._ensure_conn,
            is_closed=lambda: self._closed,
            blob_dir=self._blob_dir,
            min_free_disk_bytes=self._min_free_disk_bytes,
            disk_quota_bytes=(
                DEFAULT_THUMBNAIL_DISK_QUOTA_BYTES
                if thumbnail_disk_quota_bytes is None
                else max(0, int(thumbnail_disk_quota_bytes))
            ),
            memory_lru_bytes=(
                DEFAULT_THUMBNAIL_MEMORY_LRU_BYTES
                if thumbnail_memory_lru_bytes is None
                else max(0, int(thumbnail_memory_lru_bytes))
            ),
            clock=self._clock,
            wall_clock=self._wall_clock,
        )

        os.makedirs(os.path.dirname(os.path.abspath(self._db_path)), exist_ok=True)
        os.makedirs(self._blob_dir, exist_ok=True)
        self._init_db()

    # --- Test & caller compatibility properties ---

    @property
    def _thumb_mem_lru(self):
        return self._thumb_store.mem_lru

    @property
    def _thumbnail_disk_quota_bytes(self) -> int:
        return self._thumb_store.disk_quota_bytes

    @_thumbnail_disk_quota_bytes.setter
    def _thumbnail_disk_quota_bytes(self, value: int) -> None:
        self._thumb_store.disk_quota_bytes = max(0, int(value))

    @property
    def _thumbnail_memory_lru_bytes(self) -> int:
        return self._thumb_store.memory_lru_bytes

    @_thumbnail_memory_lru_bytes.setter
    def _thumbnail_memory_lru_bytes(self, value: int) -> None:
        self._thumb_store.memory_lru_bytes = max(0, int(value))

    @property
    def _in_flight_paths(self) -> set[str]:
        return self._blob_store.in_flight_paths

    @property
    def _pending_touches(self) -> dict[str, tuple[float, int]]:
        return self._blob_store.pending_touches

    @property
    def _mutation_epoch(self) -> int:
        return self._blob_store.mutation_epoch

    @_mutation_epoch.setter
    def _mutation_epoch(self, value: int) -> None:
        self._blob_store.mutation_epoch = int(value)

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

    @staticmethod
    def _safe_unlink(path: str) -> None:
        PreviewBlobStore.safe_unlink(path)

    def _write_blob_atomic(self, abs_path: str, payload: bytes, tmp_path: Optional[str] = None) -> None:
        self._blob_store.write_blob_atomic(abs_path, payload, tmp_path=tmp_path)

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
            cols = {row[1] for row in conn.execute("PRAGMA table_info(preview_cache)").fetchall()}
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
        conn.execute("CREATE INDEX IF NOT EXISTS idx_preview_cache_content ON preview_cache(content_id)")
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
        conn.execute("CREATE INDEX IF NOT EXISTS idx_chunk_map_cache_lru ON chunk_map_cache(updated_at ASC)")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS thumbnail_cache (
                content_id INTEGER PRIMARY KEY,
                thumb_data BLOB NOT NULL,
                byte_size INTEGER NOT NULL,
                pack_msg_id INTEGER DEFAULT NULL,
                last_accessed_at REAL NOT NULL
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_thumbnail_cache_lru ON thumbnail_cache(last_accessed_at ASC)")
        conn.commit()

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
        self._blob_store.pending_touches.clear()
        self._thumb_store.pending_touches.clear()
        self._thumb_store.clear_memory_locked()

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

        if quarantined_path and os.path.isfile(quarantined_path):
            self._salvage_from_quarantined_db_locked(conn, quarantined_path, stats)

        self._blob_store.cleanup_orphan_blobs_locked(conn)
        conn.commit()
        return stats

    def _salvage_from_quarantined_db_locked(
        self, conn: sqlite3.Connection, quarantined_path: str, stats: dict[str, int]
    ) -> None:
        src_conn: Optional[sqlite3.Connection] = None
        uri_path = quote(os.path.abspath(quarantined_path).replace("\\", "/"), safe="/:")
        try:
            src_conn = sqlite3.connect(f"file:{uri_path}?mode=ro&immutable=1", uri=True)
            try:
                thumb_ids = [
                    int(r[0]) for r in src_conn.execute("SELECT content_id FROM thumbnail_cache").fetchall()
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
                    conn.execute(
                        "INSERT OR IGNORE INTO thumbnail_cache "
                        "(content_id, thumb_data, byte_size, pack_msg_id, last_accessed_at) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (cid, sqlite3.Binary(blob), int(row[1] or len(blob)), row[2], float(row[3] or 0.0)),
                    )
                    stats["thumbnails_salvaged"] += 1
                except (sqlite3.DatabaseError, TypeError, ValueError):
                    continue

            try:
                map_ids = [
                    int(r[0]) for r in src_conn.execute("SELECT map_msg_id FROM chunk_map_cache").fetchall()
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

    # --- Preview blob delegation ---

    def cleanup_orphan_blobs(self) -> None:
        self._blob_store.cleanup_orphan_blobs()

    def prune_missing_blobs(self) -> int:
        return self._blob_store.prune_missing_blobs()

    def put(self, content_id: int, data: bytes, content_type: str, source_hash: str, orig_size: int, last_chunk=None, compress: Optional[bool] = None) -> bool:
        return self._blob_store.put(content_id, data, content_type, source_hash, orig_size, last_chunk=last_chunk, compress=compress)

    def put_chunk(self, content_id: int, chunk_index: int, encrypted_data: bytes, category: str, source_hash: str, orig_size: int) -> bool:
        return self._blob_store.put_chunk(content_id, chunk_index, encrypted_data, category, source_hash, orig_size)

    def get(self, content_id: int, expected_hash: Optional[str] = None, expected_types=None) -> Optional[dict]:
        return self._blob_store.get(content_id, expected_hash=expected_hash, expected_types=expected_types)

    def get_chunk(self, content_id: int, chunk_index: int, expected_hash: str) -> Optional[bytes]:
        return self._blob_store.get_chunk(content_id, chunk_index, expected_hash)

    def get_chunk_slice(self, content_id: int, chunk_index: int, expected_hash: str, subblock_start: int, subblock_end: int) -> Optional[bytes]:
        return self._blob_store.get_chunk_slice(content_id, chunk_index, expected_hash, subblock_start, subblock_end)

    def evict(self, incoming_size: int) -> None:
        self._blob_store.evict(incoming_size)

    # --- chunk_map_cache ---

    @staticmethod
    def _normalize_sender_hints(raw_hints) -> dict[str, tuple[Optional[int], bool]]:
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
        return map_data, PreviewCacheManager._normalize_sender_hints(decoded.get("s"))

    def put_chunk_map(self, map_msg_id: int, api_id: int, map_data: dict, sender_hints: Optional[dict[str, tuple[Optional[int], bool]]] = None) -> bool:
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
            encrypted = crypto_handler.encrypt(
                zlib.compress(raw_json), crypto_handler.generate_key_from_api_id(str(api_id))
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

    def get_chunk_map(self, map_msg_id: int, api_id: int) -> Optional[tuple[dict, dict[str, tuple[Optional[int], bool]]]]:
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
            conn.execute("UPDATE chunk_map_cache SET updated_at = ? WHERE map_msg_id = ?", (now, int(map_msg_id)))
            conn.commit()
        return map_data, sender_hints

    def update_chunk_map_senders(self, map_msg_id: int, api_id: int, sender_hints: dict[str, tuple[Optional[int], bool]]) -> None:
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

    # --- Unified thumbnail cache delegation ---

    def get_thumbnail_bytes(self, content_id: int) -> Optional[bytes]:
        return self._thumb_store.get_thumbnail_bytes(content_id)

    def get_thumbnails_batch(self, content_ids: Sequence[int]) -> dict[int, bytes]:
        return self._thumb_store.get_thumbnails_batch(content_ids)

    def get_existing_thumbnail_ids(self, content_ids: Sequence[int]) -> set[int]:
        return self._thumb_store.get_existing_thumbnail_ids(content_ids)

    def get_thumbnail_pack_ids(self, content_ids: Sequence[int]) -> dict[int, Optional[int]]:
        return self._thumb_store.get_thumbnail_pack_ids(content_ids)

    def put_thumbnail(self, content_id: int, thumb_bytes: bytes, *, pack_msg_id: Optional[int] = None) -> bool:
        return self._thumb_store.put_thumbnail(content_id, thumb_bytes, pack_msg_id=pack_msg_id)

    def put_thumbnails_batch(self, items: Mapping[int, bytes], *, pack_msg_id: Optional[int] = None) -> int:
        return self._thumb_store.put_thumbnails_batch(items, pack_msg_id=pack_msg_id)

    def delete_thumbnails(self, content_ids: Sequence[int]) -> int:
        return self._thumb_store.delete_thumbnails(content_ids)

    def evict_idle_thumbnail_memory(self, max_idle_seconds: float = 300.0) -> int:
        return self._thumb_store.evict_idle_memory(max_idle_seconds=max_idle_seconds)

    def clear_thumbnail_memory_cache(self) -> None:
        self._thumb_store.clear_memory_cache()

    def get_thumbnail_cache_stats(self) -> dict[str, int]:
        return self._thumb_store.get_stats()

    # --- Cross-table operations & lifecycle ---

    def delete(self, content_id: int) -> None:
        self.delete_many([content_id])

    def delete_many(self, content_ids: list[int]) -> None:
        if not content_ids:
            return
        with self._lock:
            if self._closed:
                return
            conn = self._ensure_conn()
            deleted = 0
            for i in range(0, len(content_ids), 900):
                batch = content_ids[i : i + 900]
                placeholders = ",".join("?" for _ in batch)
                rows = conn.execute(
                    f"SELECT cache_key, rel_path FROM preview_cache WHERE content_id IN ({placeholders})",
                    batch,
                ).fetchall()
                for row in rows:
                    self._blob_store.pending_touches.pop(row["cache_key"], None)
                    self._safe_unlink(self._blob_store.abs_blob_path(row["rel_path"]))
                cur = conn.execute(f"DELETE FROM preview_cache WHERE content_id IN ({placeholders})", batch)
                deleted += cur.rowcount or 0
            thumb_deleted = 0
            for cid in content_ids:
                self._thumb_store.pending_touches.pop(cid, None)
                self._thumb_store.mem_delete_locked(cid)
            for i in range(0, len(content_ids), 900):
                batch = content_ids[i : i + 900]
                placeholders = ",".join("?" for _ in batch)
                cur = conn.execute(f"DELETE FROM thumbnail_cache WHERE content_id IN ({placeholders})", batch)
                thumb_deleted += cur.rowcount or 0
            self._blob_store.mutation_epoch += 1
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
        with self._lock:
            if self._closed:
                return {"cleared_entries": 0, "freed_bytes": 0}
            conn = self._ensure_conn()
            self._blob_store.mutation_epoch += 1
            self._blob_store.pending_touches.clear()
            rows = conn.execute("SELECT cache_key, rel_path, stored_size FROM preview_cache").fetchall()
            cleared_entries = len(rows)
            freed_bytes = sum(int(row["stored_size"] or 0) for row in rows)
            for row in rows:
                self._blob_store.delete_row_and_blob(conn, row)
            conn.execute("DELETE FROM chunk_map_cache")
            thumb_rows = conn.execute("SELECT COUNT(*), COALESCE(SUM(byte_size), 0) FROM thumbnail_cache").fetchone()
            thumb_entries = int(thumb_rows[0] or 0)
            thumb_bytes = int(thumb_rows[1] or 0)
            conn.execute("DELETE FROM thumbnail_cache")
            self._thumb_store.pending_touches.clear()
            self._thumb_store.clear_memory_locked()
            self._blob_store.cleanup_orphan_blobs_locked(conn)
            if cleared_entries > 0 or thumb_entries > 0:
                conn.execute("PRAGMA incremental_vacuum(64)")
            conn.commit()
            return {"cleared_entries": cleared_entries + thumb_entries, "freed_bytes": freed_bytes + thumb_bytes}

    def get_read_stats(self, cache_key: str) -> Optional[dict]:
        with self._lock:
            if self._closed:
                return None
            conn = self._ensure_conn()
            self._blob_store.flush_pending_touches_locked(conn)
            conn.commit()
            row = conn.execute(
                "SELECT cache_key, category, stored_size, created_at, last_accessed_at, access_count "
                "FROM preview_cache WHERE cache_key = ?",
                (cache_key,),
            ).fetchone()
            return dict(row) if row else None

    def close(self) -> None:
        with self._lock:
            self._closed = True
            if self._conn is not None:
                try:
                    self._blob_store.flush_pending_touches_locked(self._conn)
                    self._thumb_store.flush_touches_locked(self._conn)
                    self._conn.commit()
                    self._conn.close()
                except sqlite3.Error as exc:
                    logger.debug("Error closing preview cache connection: %s", exc)
                finally:
                    self._conn = None
            self._thumb_store.pending_touches.clear()
            self._thumb_store.clear_memory_locked()

    def reopen(self) -> None:
        with self._lock:
            if not self._closed:
                return
            os.makedirs(os.path.dirname(os.path.abspath(self._db_path)), exist_ok=True)
            os.makedirs(self._blob_dir, exist_ok=True)
            self._closed = False
        self._init_db()
