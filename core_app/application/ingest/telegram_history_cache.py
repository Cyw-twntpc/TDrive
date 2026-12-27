"""Encrypted, per-account, bounded local SQLite cache for Telegram browser history."""

import hashlib
import json
import logging
import os
import sqlite3
import threading
import time
import zlib
from pathlib import Path
from typing import Any, Dict, Optional

from core_app.core import crypto_handler, utils

logger = logging.getLogger(__name__)


class TelegramHistoryCache:
    """Bounded LRU SQLite cache storing compressed AES-256-GCM Telegram dialog/topic/message pages."""

    MAX_TOTAL_BYTES = 64 * 1024 * 1024
    MAX_ENTRIES = 500
    SCHEMA_VERSION = 1

    def __init__(self, db_path: Optional[str | Path] = None):
        self._explicit_db_path = Path(db_path) if db_path is not None else None
        self._lock = threading.RLock()
        self._conn: Optional[sqlite3.Connection] = None

    @property
    def db_path(self) -> Path:
        """Resolve the cache database path dynamically when no explicit path is pinned."""
        if self._explicit_db_path is not None:
            return self._explicit_db_path
        return utils.get_user_data_dir() / "tg_history_cache.db"

    @staticmethod
    def _account_tag(api_id: Any) -> str:
        """Hash api_id into an opaque account tag so raw IDs are never stored on disk."""
        return hashlib.sha256(f"tdrive-tg-cache-v1:{api_id}".encode("utf-8")).hexdigest()

    @staticmethod
    def _derive_key(api_id: Any) -> bytes:
        return crypto_handler._get_encryption_key(str(api_id))

    @staticmethod
    def _escape_like_prefix(prefix: str) -> str:
        return prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"

    def _unlink_corrupt_files(self, path: Path) -> None:
        for suffix in ("", "-wal", "-shm"):
            target = Path(f"{path}{suffix}")
            try:
                if target.exists():
                    target.unlink()
            except OSError as exc:
                logger.debug("Failed removing corrupt Telegram cache file %s: %s", target, exc)

    def _ensure_conn(self) -> sqlite3.Connection:
        if self._conn is not None:
            return self._conn
        path = self.db_path
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            conn = self._open_and_init(path)
        except sqlite3.DatabaseError as exc:
            logger.warning("Telegram history cache DB corrupt (%s); recreating.", exc)
            self._unlink_corrupt_files(path)
            conn = self._open_and_init(path)
        self._conn = conn
        return conn

    @staticmethod
    def _open_and_init(path: Path) -> sqlite3.Connection:
        conn = sqlite3.connect(str(path), check_same_thread=False)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS tg_cache_entries (
                    account_tag TEXT NOT NULL,
                    scope TEXT NOT NULL,
                    cache_key TEXT NOT NULL,
                    payload BLOB NOT NULL,
                    stored_size INTEGER NOT NULL,
                    updated_at REAL NOT NULL,
                    last_accessed_at REAL NOT NULL,
                    PRIMARY KEY (account_tag, scope, cache_key)
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_tg_cache_lru ON tg_cache_entries(last_accessed_at)"
            )
            conn.commit()
            return conn
        except Exception:
            conn.close()
            raise

    def _recover_from_db_error(self, exc: sqlite3.DatabaseError) -> None:
        logger.warning("Telegram history cache SQLite error (%s); resetting DB.", exc)
        path = self.db_path
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception as close_exc:
                logger.debug("Error closing corrupt Telegram history cache: %s", close_exc)
            self._conn = None
        self._unlink_corrupt_files(path)

    def _evict_if_needed(self, conn: sqlite3.Connection) -> None:
        row = conn.execute("SELECT COUNT(*), COALESCE(SUM(stored_size), 0) FROM tg_cache_entries").fetchone()
        count, total_bytes = int(row[0] or 0), int(row[1] or 0)
        if count <= self.MAX_ENTRIES and total_bytes <= self.MAX_TOTAL_BYTES:
            return
        candidates = conn.execute(
            """
            SELECT account_tag, scope, cache_key, stored_size
            FROM tg_cache_entries
            ORDER BY last_accessed_at ASC
            """
        ).fetchall()
        to_delete = []
        for account_tag, scope, cache_key, stored_size in candidates:
            if count <= self.MAX_ENTRIES and total_bytes <= self.MAX_TOTAL_BYTES:
                break
            to_delete.append((account_tag, scope, cache_key))
            count -= 1
            total_bytes -= int(stored_size or 0)
        if to_delete:
            conn.executemany(
                "DELETE FROM tg_cache_entries WHERE account_tag = ? AND scope = ? AND cache_key = ?",
                to_delete,
            )

    def get(self, api_id: Any, scope: str, cache_key: str) -> Optional[tuple[Dict[str, Any], float]]:
        """Decrypt and return (payload, age_seconds), updating LRU access time."""
        if not api_id:
            return None
        tag = self._account_tag(api_id)
        now = time.time()
        with self._lock:
            try:
                conn = self._ensure_conn()
                row = conn.execute(
                    """
                    SELECT payload, updated_at
                    FROM tg_cache_entries
                    WHERE account_tag = ? AND scope = ? AND cache_key = ?
                    """,
                    (tag, scope, cache_key),
                ).fetchone()
                if row is None:
                    return None
                blob, updated_at = row[0], float(row[1] or now)
                conn.execute(
                    """
                    UPDATE tg_cache_entries
                    SET last_accessed_at = ?
                    WHERE account_tag = ? AND scope = ? AND cache_key = ?
                    """,
                    (now, tag, scope, cache_key),
                )
                conn.commit()
            except sqlite3.DatabaseError as exc:
                self._recover_from_db_error(exc)
                return None

            try:
                key = self._derive_key(api_id)
                compressed = crypto_handler.decrypt(blob, key)
                raw_json = zlib.decompress(compressed)
                payload = json.loads(raw_json.decode("utf-8"))
                if not isinstance(payload, dict):
                    raise ValueError("Cached payload is not a JSON object")
                return payload, max(0.0, now - updated_at)
            except Exception as exc:
                logger.debug("Deleting corrupt Telegram cache entry (%s/%s): %s", scope, cache_key, exc)
                try:
                    conn = self._ensure_conn()
                    conn.execute(
                        "DELETE FROM tg_cache_entries WHERE account_tag = ? AND scope = ? AND cache_key = ?",
                        (tag, scope, cache_key),
                    )
                    conn.commit()
                except sqlite3.DatabaseError as del_exc:
                    self._recover_from_db_error(del_exc)
                return None

    def put(self, api_id: Any, scope: str, cache_key: str, payload: Dict[str, Any]) -> None:
        """Compress, encrypt, and upsert a cache entry while enforcing LRU entry/byte limits."""
        if not api_id:
            return
        try:
            raw_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            compressed = zlib.compress(raw_bytes, level=6)
            blob = crypto_handler.encrypt(compressed, self._derive_key(api_id))
        except Exception as exc:
            logger.warning("Failed encrypting Telegram history cache entry (%s): %s", scope, exc)
            return

        stored_size = len(blob)
        if stored_size > self.MAX_TOTAL_BYTES:
            logger.warning(
                "Skipping oversized Telegram history cache entry (%s): %d bytes exceeds limit.",
                scope,
                stored_size,
            )
            return

        tag = self._account_tag(api_id)
        now = time.time()
        with self._lock:
            try:
                conn = self._ensure_conn()
                conn.execute(
                    """
                    INSERT INTO tg_cache_entries
                        (account_tag, scope, cache_key, payload, stored_size, updated_at, last_accessed_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(account_tag, scope, cache_key) DO UPDATE SET
                        payload = excluded.payload,
                        stored_size = excluded.stored_size,
                        updated_at = excluded.updated_at,
                        last_accessed_at = excluded.last_accessed_at
                    """,
                    (tag, scope, cache_key, blob, stored_size, now, now),
                )
                self._evict_if_needed(conn)
                conn.commit()
            except sqlite3.DatabaseError as exc:
                self._recover_from_db_error(exc)

    def invalidate(
        self,
        api_id: Any = None,
        scope: Optional[str] = None,
        key_prefix: Optional[str] = None,
    ) -> int:
        """Delete cache entries matching optional account, scope, and key prefix filters."""
        clauses = []
        params: list[Any] = []
        if api_id:
            clauses.append("account_tag = ?")
            params.append(self._account_tag(api_id))
        if scope is not None:
            clauses.append("scope = ?")
            params.append(scope)
        if key_prefix is not None:
            clauses.append("cache_key LIKE ? ESCAPE '\\'")
            params.append(self._escape_like_prefix(key_prefix))
        where_sql = f" WHERE {' AND '.join(clauses)}" if clauses else ""

        with self._lock:
            if self._conn is None and not self.db_path.exists():
                return 0
            try:
                conn = self._ensure_conn()
                cur = conn.execute(f"DELETE FROM tg_cache_entries{where_sql}", params)
                deleted = int(cur.rowcount or 0)
                conn.commit()
                return deleted
            except sqlite3.DatabaseError as exc:
                self._recover_from_db_error(exc)
                return 0

    def clear_all(self) -> Dict[str, int]:
        """Remove all cached Telegram history rows and reclaim disk space best-effort."""
        with self._lock:
            if self._conn is None and not self.db_path.exists():
                return {"cleared_entries": 0, "freed_bytes": 0}
            try:
                conn = self._ensure_conn()
                row = conn.execute(
                    "SELECT COUNT(*), COALESCE(SUM(stored_size), 0) FROM tg_cache_entries"
                ).fetchone()
                cleared_entries = int(row[0] or 0)
                freed_bytes = int(row[1] or 0)
                conn.execute("DELETE FROM tg_cache_entries")
                conn.commit()
                try:
                    conn.execute("VACUUM")
                except sqlite3.DatabaseError as vac_exc:
                    logger.debug("VACUUM skipped on Telegram history cache: %s", vac_exc)
                return {"cleared_entries": cleared_entries, "freed_bytes": freed_bytes}
            except sqlite3.DatabaseError as exc:
                self._recover_from_db_error(exc)
                return {"cleared_entries": 0, "freed_bytes": 0}

    def quick_check(self) -> tuple[bool, str]:
        """Run SQLite PRAGMA quick_check without creating a DB file that does not exist yet."""
        with self._lock:
            try:
                if self._conn is None and not self.db_path.exists():
                    return True, "ok"
                conn = self._ensure_conn()
                row = conn.execute("PRAGMA quick_check").fetchone()
                detail = str(row[0]) if row and row[0] is not None else ""
                return (detail.lower() == "ok", detail or "empty")
            except sqlite3.DatabaseError as exc:
                return False, str(exc)

    def quarantine_and_rebuild(self) -> bool:
        """Close the cache, move corrupt DB files to .corrupt.<ts>, and recreate an empty schema."""
        with self._lock:
            path = self.db_path
            if str(path) == ":memory:":
                return False
            had_files = any(Path(f"{path}{suffix}").exists() for suffix in ("", "-wal", "-shm"))
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception as exc:
                    logger.debug("Error closing Telegram history cache during quarantine: %s", exc)
                self._conn = None
            if not had_files:
                return False
            timestamp = int(time.time())
            for suffix in ("", "-wal", "-shm"):
                src = Path(f"{path}{suffix}")
                if not src.exists():
                    continue
                dst = Path(f"{path}.corrupt.{timestamp}{suffix}")
                try:
                    os.replace(src, dst)
                except OSError as exc:
                    logger.warning("Failed quarantining Telegram cache file %s: %s", src, exc)
                    try:
                        src.unlink()
                    except OSError:
                        pass
            path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = self._open_and_init(path)
            try:
                from core_app.core.logger_config import get_health_logger

                get_health_logger().warning(
                    "event=tg_history_cache_quarantined path=%s backup_suffix=.corrupt.%s",
                    str(path),
                    timestamp,
                )
            except Exception:
                pass
            return True

    def get_total_size(self) -> int:
        """Return the on-disk cache database size in bytes (including WAL if present)."""
        total = 0
        base = self.db_path
        for suffix in ("", "-wal", "-shm"):
            target = Path(f"{base}{suffix}")
            try:
                if target.is_file():
                    total += int(os.path.getsize(target))
            except OSError:
                continue
        return total

    def close(self) -> None:
        """Close the SQLite connection so Windows file handles are released cleanly."""
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception as exc:
                    logger.debug("Error closing Telegram history cache DB: %s", exc)
                self._conn = None
