"""Encrypted file-backed preview blob store with head-chunk quota and category LRU eviction."""

import gzip
import hashlib
import logging
import os
import shutil
import sqlite3
import threading
from typing import Callable, Mapping, Optional

from core_app.core import crypto_handler
from core_app.migrations import decrypt_with_migrations

logger = logging.getLogger(__name__)

_DEFAULT_MAX_TOTAL_CACHE_SIZE = 3 * 1024 * 1024 * 1024  # 3 GB reference baseline
HEAD_CHUNK_QUOTA_RATIO = 0.40

_CONTENT_TYPE_TO_CATEGORY = {
    "video_chunk": "video_chunk",
    "audio_chunk": "audio_chunk",
    "document_preview": "document",
    "document_full": "document",
    "image_preview": "image",
    "video_preview": "image",
    "text": "text",
}


def category_for_content_type(content_type: str) -> str:
    return _CONTENT_TYPE_TO_CATEGORY.get(content_type, "document")


def hash_digest(source_hash: str) -> str:
    """Compute a one-way digest for SQLite metadata so raw file hashes are never persisted."""
    return hashlib.sha256(f"tdrive-cache-v2:{source_hash}".encode("utf-8")).hexdigest()


def derive_key(source_hash: str) -> bytes:
    """Derive the AES-256-GCM key matching Telegram chunk encryption."""
    return crypto_handler.generate_key(source_hash[:32], source_hash[-32:])


class PreviewBlobStore:
    """Manages preview_cache SQLite index, atomic .enc blob writes, and LRU quota eviction."""

    def __init__(
        self,
        manager,
        *,
        lock,
        ensure_conn: Callable[[], sqlite3.Connection],
        is_closed: Callable[[], bool],
        blob_dir: str,
        resolve_total_cap: Callable[[], int],
        category_quotas: dict[str, int],
        min_free_disk_bytes: int,
        clock: Callable[[], float],
        wall_clock: Callable[[], float],
    ):
        self._manager = manager
        self._lock = lock
        self._ensure_conn = ensure_conn
        self._is_closed = is_closed
        self._blob_dir = blob_dir
        self._resolve_total_cap = resolve_total_cap
        self._category_quotas = category_quotas
        self._min_free_disk_bytes = min_free_disk_bytes
        self._clock = clock
        self._wall_clock = wall_clock
        self.pending_touches: dict[str, tuple[float, int]] = {}
        self._last_touch_flush: float = self._clock()
        self.in_flight_paths: set[str] = set()
        self.mutation_epoch: int = 0

    @staticmethod
    def safe_unlink(path: str) -> None:
        try:
            if path and os.path.exists(path):
                os.unlink(path)
        except OSError as exc:
            logger.debug("Failed to unlink cache blob %s: %s", path, exc)

    def abs_blob_path(self, rel_path: str) -> str:
        return os.path.join(self._blob_dir, rel_path)

    def write_blob_atomic(self, abs_path: str, payload: bytes, tmp_path: Optional[str] = None) -> None:
        os.makedirs(os.path.dirname(abs_path), exist_ok=True)
        tmp_path = tmp_path or f"{abs_path}.{threading.get_ident()}.tmp"
        try:
            with open(tmp_path, "wb") as f:
                f.write(payload)
            os.replace(tmp_path, abs_path)
        except OSError:
            self.safe_unlink(tmp_path)
            raise

    def flush_pending_touches_locked(self, conn: sqlite3.Connection) -> None:
        """Persist buffered read timestamps and access counts (caller must hold self._lock)."""
        if not self.pending_touches:
            return
        rows = [(ts, delta, key) for key, (ts, delta) in self.pending_touches.items()]
        conn.executemany(
            "UPDATE preview_cache SET last_accessed_at = ?, access_count = access_count + ? WHERE cache_key = ?",
            rows,
        )
        self.pending_touches.clear()
        self._last_touch_flush = self._clock()

    def cleanup_orphan_blobs_locked(self, conn: sqlite3.Connection) -> None:
        """Remove orphan .tmp or unindexed .enc files left behind by interrupted writes."""
        try:
            referenced = {
                os.path.normpath(self.abs_blob_path(row[0]))
                for row in conn.execute("SELECT rel_path FROM preview_cache").fetchall()
            }
            for root, _, filenames in os.walk(self._blob_dir):
                for fname in filenames:
                    full_path = os.path.normpath(os.path.join(root, fname))
                    if full_path in self.in_flight_paths:
                        continue
                    if fname.endswith(".tmp") or full_path not in referenced:
                        self.safe_unlink(full_path)
        except OSError as exc:
            logger.debug("Orphan cache blob cleanup skipped: %s", exc)

    def cleanup_orphan_blobs(self) -> None:
        """Scan blob directory and delete unindexed or leftover .tmp files."""
        with self._lock:
            if self._is_closed():
                return
            conn = self._ensure_conn()
            referenced = {
                os.path.normpath(self.abs_blob_path(row[0]))
                for row in conn.execute("SELECT rel_path FROM preview_cache").fetchall()
            }
            in_flight = set(self.in_flight_paths)
        try:
            for root, _, filenames in os.walk(self._blob_dir):
                for fname in filenames:
                    full_path = os.path.normpath(os.path.join(root, fname))
                    if full_path in in_flight:
                        continue
                    if fname.endswith(".tmp") or full_path not in referenced:
                        self.safe_unlink(full_path)
        except OSError as exc:
            logger.debug("Orphan cache blob cleanup skipped: %s", exc)

    def prune_missing_blobs(self) -> int:
        """Remove preview_cache rows whose indexed encrypted blob file is missing on disk."""
        with self._lock:
            if self._is_closed():
                return 0
            try:
                conn = self._ensure_conn()
                rows = conn.execute("SELECT cache_key, rel_path FROM preview_cache").fetchall()
            except sqlite3.Error as exc:
                logger.warning("Preview cache missing-blob scan failed: %s", exc)
                return 0
            removed = 0
            for row in rows:
                rel_path = str(row["rel_path"] or "")
                if not rel_path:
                    continue
                abs_path = self.abs_blob_path(rel_path)
                if abs_path in self.in_flight_paths or os.path.isfile(abs_path):
                    continue
                self.pending_touches.pop(row["cache_key"], None)
                conn.execute("DELETE FROM preview_cache WHERE cache_key = ?", (row["cache_key"],))
                removed += 1
            if removed > 0:
                self.mutation_epoch += 1
                try:
                    conn.execute("PRAGMA incremental_vacuum(32)")
                except sqlite3.Error:
                    pass
            conn.commit()
            return removed

    def delete_row_and_blob(self, conn: sqlite3.Connection, row: Mapping[str, object] | sqlite3.Row) -> None:
        conn.execute("DELETE FROM preview_cache WHERE cache_key = ?", (row["cache_key"],))
        self.safe_unlink(self.abs_blob_path(str(row["rel_path"])))

    def delete_rows_and_blobs(self, conn: sqlite3.Connection, rows) -> None:
        if not rows:
            return
        keys = []
        for row in rows:
            key = row["cache_key"]
            keys.append(key)
            self.pending_touches.pop(key, None)
            self.safe_unlink(self.abs_blob_path(row["rel_path"]))
        placeholders = ",".join("?" for _ in keys)
        conn.execute(f"DELETE FROM preview_cache WHERE cache_key IN ({placeholders})", keys)

    @staticmethod
    def fetch_eviction_rows(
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

    def evict_for_write(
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

        self.flush_pending_touches_locked(conn)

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
                rows = self.fetch_eviction_rows(
                    conn, "category = ? AND cache_key != ?", (category, exclude_key), non_head_only=True
                )
            if not rows:
                rows = self.fetch_eviction_rows(
                    conn, "category = ? AND cache_key != ?", (category, exclude_key), non_head_only=False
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
            self.delete_rows_and_blobs(conn, to_delete)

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
                rows = self.fetch_eviction_rows(
                    conn, "cache_key != ?", (exclude_key,), non_head_only=True
                )
            if not rows:
                rows = self.fetch_eviction_rows(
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
            self.delete_rows_and_blobs(conn, to_delete)

        while True:
            try:
                free_bytes = shutil.disk_usage(self._blob_dir).free
            except OSError:
                break
            if free_bytes - incoming_size >= self._min_free_disk_bytes:
                break
            rows = self.fetch_eviction_rows(
                conn, "cache_key != ?", (exclude_key,), non_head_only=True
            )
            if not rows:
                rows = self.fetch_eviction_rows(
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
            self.delete_rows_and_blobs(conn, rows)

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
        category = category_for_content_type(content_type)
        use_gzip = (category == "text") if compress is None else bool(compress)
        raw_payload = gzip.compress(data) if use_gzip else data
        if source_hash:
            stored_payload = crypto_handler.encrypt(raw_payload, derive_key(source_hash))
            is_encrypted = 1
        else:
            stored_payload = raw_payload
            is_encrypted = 0

        cache_key = f"file:{content_id}"
        rel_path = os.path.join(category, f"file_{content_id}.enc")
        abs_path = self.abs_blob_path(rel_path)
        tmp_path = f"{abs_path}.{threading.get_ident()}.tmp"
        norm_abs = os.path.normpath(abs_path)
        norm_tmp = os.path.normpath(tmp_path)
        digest = hash_digest(source_hash) if source_hash else ""
        now = self._wall_clock()
        registered = False
        write_epoch = 0

        try:
            with self._lock:
                if self._is_closed():
                    return False
                conn = self._ensure_conn()
                try:
                    if not self.evict_for_write(conn, len(stored_payload), category, cache_key):
                        conn.commit()
                        return False
                    old_row = conn.execute(
                        "SELECT rel_path FROM preview_cache WHERE cache_key = ?", (cache_key,)
                    ).fetchone()
                    conn.commit()
                    write_epoch = self.mutation_epoch
                    self.in_flight_paths.add(norm_abs)
                    self.in_flight_paths.add(norm_tmp)
                    registered = True
                except (OSError, sqlite3.OperationalError) as exc:
                    logger.warning("Preview disk cache prepare skipped (fail-open) for %s: %s", cache_key, exc)
                    try:
                        conn.rollback()
                    except sqlite3.Error as rb_exc:
                        logger.debug("Preview cache rollback skipped for %s: %s", cache_key, rb_exc)
                    return False

            # Route through facade method so monkeypatches on manager._write_blob_atomic remain effective.
            try:
                self._manager._write_blob_atomic(abs_path, stored_payload, tmp_path=tmp_path)
            except OSError as exc:
                logger.warning("Preview disk cache write skipped (fail-open) for %s: %s", cache_key, exc)
                self.safe_unlink(abs_path)
                return False

            with self._lock:
                if self._is_closed() or self.mutation_epoch != write_epoch:
                    self.safe_unlink(abs_path)
                    return False
                conn = self._ensure_conn()
                try:
                    if not self.evict_for_write(conn, len(stored_payload), category, cache_key):
                        conn.commit()
                        self.safe_unlink(abs_path)
                        return False
                    if old_row and os.path.normpath(old_row["rel_path"]) != os.path.normpath(rel_path):
                        self.safe_unlink(self.abs_blob_path(old_row["rel_path"]))
                    self.pending_touches.pop(cache_key, None)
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
                    self.safe_unlink(abs_path)
                    return False
        finally:
            if registered:
                with self._lock:
                    self.in_flight_paths.discard(norm_abs)
                    self.in_flight_paths.discard(norm_tmp)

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
        abs_path = self.abs_blob_path(rel_path)
        tmp_path = f"{abs_path}.{threading.get_ident()}.tmp"
        norm_abs = os.path.normpath(abs_path)
        norm_tmp = os.path.normpath(tmp_path)
        digest = hash_digest(source_hash) if source_hash else ""
        now = self._wall_clock()
        registered = False
        write_epoch = 0

        try:
            with self._lock:
                if self._is_closed():
                    return False
                conn = self._ensure_conn()
                try:
                    if not self.evict_for_write(conn, len(encrypted_data), category, cache_key):
                        conn.commit()
                        return False
                    conn.commit()
                    write_epoch = self.mutation_epoch
                    self.in_flight_paths.add(norm_abs)
                    self.in_flight_paths.add(norm_tmp)
                    registered = True
                except (OSError, sqlite3.OperationalError) as exc:
                    logger.warning("Chunk disk cache prepare skipped (fail-open) for %s: %s", cache_key, exc)
                    try:
                        conn.rollback()
                    except sqlite3.Error as rb_exc:
                        logger.debug("Preview cache rollback skipped for %s: %s", cache_key, rb_exc)
                    return False

            try:
                self._manager._write_blob_atomic(abs_path, encrypted_data, tmp_path=tmp_path)
            except OSError as exc:
                logger.warning("Chunk disk cache write skipped (fail-open) for %s: %s", cache_key, exc)
                self.safe_unlink(abs_path)
                return False

            with self._lock:
                if self._is_closed() or self.mutation_epoch != write_epoch:
                    self.safe_unlink(abs_path)
                    return False
                conn = self._ensure_conn()
                try:
                    if not self.evict_for_write(conn, len(encrypted_data), category, cache_key):
                        conn.commit()
                        self.safe_unlink(abs_path)
                        return False
                    self.pending_touches.pop(cache_key, None)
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
                    self.safe_unlink(abs_path)
                    return False
        finally:
            if registered:
                with self._lock:
                    self.in_flight_paths.discard(norm_abs)
                    self.in_flight_paths.discard(norm_tmp)

    def get(
        self,
        content_id: int,
        expected_hash: Optional[str] = None,
        expected_types=None,
    ) -> Optional[dict]:
        """Fetch, verify, decrypt, and record read stats for a whole-file preview entry."""
        cache_key = f"file:{content_id}"
        with self._lock:
            if self._is_closed():
                return None
            conn = self._ensure_conn()
            row = conn.execute(
                "SELECT * FROM preview_cache WHERE cache_key = ?", (cache_key,)
            ).fetchone()
            if not row:
                return None
            if expected_types is not None and row["content_type"] not in expected_types:
                return None
            if expected_hash and row["source_hash_digest"] != hash_digest(expected_hash):
                self.delete_row_and_blob(conn, row)
                conn.commit()
                return None
            row_dict = dict(row)
            abs_path = self.abs_blob_path(row_dict["rel_path"])
            if not os.path.exists(abs_path):
                self.delete_row_and_blob(conn, row)
                conn.commit()
                return None

        try:
            with open(abs_path, "rb") as f:
                raw_bytes = f.read()
            if expected_hash:
                payload = (
                    decrypt_with_migrations(
                        raw_bytes,
                        derive_key(expected_hash),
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
                if not self._is_closed():
                    conn = self._ensure_conn()
                    cur_row = conn.execute(
                        "SELECT cache_key, rel_path, source_hash_digest FROM preview_cache WHERE cache_key = ?",
                        (cache_key,),
                    ).fetchone()
                    if cur_row and cur_row["source_hash_digest"] == row_dict["source_hash_digest"]:
                        self.delete_row_and_blob(conn, cur_row)
                        conn.commit()
            return None

        now = self._wall_clock()
        with self._lock:
            if self._is_closed():
                return None
            prev_delta = self.pending_touches.get(cache_key, (0.0, 0))[1]
            new_delta = prev_delta + 1
            self.pending_touches[cache_key] = (now, new_delta)
            if len(self.pending_touches) >= 32 or (self._clock() - self._last_touch_flush) >= 15.0:
                conn = self._ensure_conn()
                self.flush_pending_touches_locked(conn)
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
        expected_digest = hash_digest(expected_hash)
        with self._lock:
            if self._is_closed():
                return None
            conn = self._ensure_conn()
            row = conn.execute(
                "SELECT rel_path, source_hash_digest, is_encrypted FROM preview_cache WHERE cache_key = ?",
                (cache_key,),
            ).fetchone()
            if not row:
                return None
            if row["source_hash_digest"] != expected_digest:
                self.delete_row_and_blob(conn, {"cache_key": cache_key, "rel_path": row["rel_path"]})
                conn.commit()
                return None
            rel_path = row["rel_path"]
            is_encrypted = row["is_encrypted"]
            abs_path = self.abs_blob_path(rel_path)
            if not os.path.exists(abs_path):
                self.delete_row_and_blob(conn, {"cache_key": cache_key, "rel_path": rel_path})
                conn.commit()
                return None

        try:
            with open(abs_path, "rb") as f:
                encrypted_bytes = f.read()
            plaintext = (
                decrypt_with_migrations(
                    encrypted_bytes,
                    derive_key(expected_hash),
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
                if not self._is_closed():
                    conn = self._ensure_conn()
                    cur_row = conn.execute(
                        "SELECT cache_key, rel_path, source_hash_digest FROM preview_cache WHERE cache_key = ?",
                        (cache_key,),
                    ).fetchone()
                    if cur_row and cur_row["source_hash_digest"] == expected_digest:
                        self.delete_row_and_blob(conn, cur_row)
                        conn.commit()
            return None

        now = self._wall_clock()
        with self._lock:
            if self._is_closed():
                return None
            prev_delta = self.pending_touches.get(cache_key, (0.0, 0))[1]
            self.pending_touches[cache_key] = (now, prev_delta + 1)
            if len(self.pending_touches) >= 32 or (self._clock() - self._last_touch_flush) >= 15.0:
                conn = self._ensure_conn()
                self.flush_pending_touches_locked(conn)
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
        expected_digest = hash_digest(expected_hash)
        with self._lock:
            if self._is_closed():
                return None
            conn = self._ensure_conn()
            row = conn.execute(
                "SELECT rel_path, source_hash_digest, is_encrypted FROM preview_cache WHERE cache_key = ?",
                (cache_key,),
            ).fetchone()
            if not row:
                return None
            if row["source_hash_digest"] != expected_digest:
                self.delete_row_and_blob(conn, {"cache_key": cache_key, "rel_path": row["rel_path"]})
                conn.commit()
                return None
            rel_path = row["rel_path"]
            is_encrypted = bool(row["is_encrypted"])
            abs_path = self.abs_blob_path(rel_path)
            if not os.path.exists(abs_path):
                self.delete_row_and_blob(conn, {"cache_key": cache_key, "rel_path": rel_path})
                conn.commit()
                return None

        if not is_encrypted:
            return None

        key = derive_key(expected_hash)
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
                if not self._is_closed():
                    conn = self._ensure_conn()
                    cur_row = conn.execute(
                        "SELECT cache_key, rel_path, source_hash_digest FROM preview_cache WHERE cache_key = ?",
                        (cache_key,),
                    ).fetchone()
                    if cur_row and cur_row["source_hash_digest"] == expected_digest:
                        self.delete_row_and_blob(conn, cur_row)
                        conn.commit()
            return None

        now = self._wall_clock()
        with self._lock:
            if self._is_closed():
                return None
            prev_delta = self.pending_touches.get(cache_key, (0.0, 0))[1]
            self.pending_touches[cache_key] = (now, prev_delta + 1)
            if len(self.pending_touches) >= 32 or (self._clock() - self._last_touch_flush) >= 15.0:
                conn = self._ensure_conn()
                self.flush_pending_touches_locked(conn)
                conn.commit()
        return b"".join(pieces)

    def evict(self, incoming_size: int) -> None:
        """Evict least-recently-read entries until total + incoming <= global cap."""
        with self._lock:
            if self._is_closed():
                return
            conn = self._ensure_conn()
            self.flush_pending_touches_locked(conn)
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
                    rows = self.fetch_eviction_rows(conn, "1 = 1", (), non_head_only=True)
                if not rows:
                    rows = self.fetch_eviction_rows(conn, "1 = 1", (), non_head_only=False)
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
                self.delete_rows_and_blobs(conn, to_delete)
            if evicted > 0:
                conn.execute("PRAGMA incremental_vacuum(32)")
            conn.commit()
