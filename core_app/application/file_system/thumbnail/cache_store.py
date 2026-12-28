"""Unified thumbnail BLOB cache store with bounded memory LRU and independent disk quota."""

import logging
import shutil
import sqlite3
from collections import OrderedDict
from typing import Callable, Mapping, Optional, Sequence

logger = logging.getLogger(__name__)

_THUMBNAIL_TOUCH_FLUSH_HITS = 50
_THUMBNAIL_TOUCH_FLUSH_SECONDS = 30.0


class ThumbnailCacheStore:
    """Encapsulates thumbnail_cache SQLite reads/writes, memory LRU, and touch debouncing."""

    def __init__(
        self,
        *,
        lock,
        ensure_conn: Callable[[], sqlite3.Connection],
        is_closed: Callable[[], bool],
        blob_dir: str,
        min_free_disk_bytes: int,
        disk_quota_bytes: int,
        memory_lru_bytes: int,
        clock: Callable[[], float],
        wall_clock: Callable[[], float],
    ):
        self._lock = lock
        self._ensure_conn = ensure_conn
        self._is_closed = is_closed
        self._blob_dir = blob_dir
        self._min_free_disk_bytes = min_free_disk_bytes
        self.disk_quota_bytes = max(0, int(disk_quota_bytes))
        self.memory_lru_bytes = max(0, int(memory_lru_bytes))
        self._clock = clock
        self._wall_clock = wall_clock
        self.mem_lru: OrderedDict[int, tuple[bytes, float]] = OrderedDict()
        self.mem_bytes: int = 0
        self.pending_touches: dict[int, float] = {}
        self._last_touch_flush: float = self._clock()

    def flush_touches_locked(self, conn: sqlite3.Connection) -> None:
        """Persist buffered thumbnail access timestamps (caller must hold self._lock)."""
        if not self.pending_touches:
            return
        rows = [(ts, cid) for cid, ts in self.pending_touches.items()]
        conn.executemany(
            "UPDATE thumbnail_cache SET last_accessed_at = ? WHERE content_id = ?",
            rows,
        )
        self.pending_touches.clear()
        self._last_touch_flush = self._clock()

    def mem_get_locked(self, content_id: int) -> Optional[bytes]:
        """Read one thumbnail from the in-memory LRU and promote it (caller holds lock)."""
        entry = self.mem_lru.get(content_id)
        if entry is None:
            return None
        data, _ts = entry
        self.mem_lru.move_to_end(content_id)
        self.mem_lru[content_id] = (data, self._clock())
        return data

    def mem_put_locked(self, content_id: int, data: bytes) -> None:
        """Insert/replace one thumbnail in the bounded in-memory LRU (caller holds lock)."""
        if content_id in self.mem_lru:
            old_data, _ = self.mem_lru.pop(content_id)
            self.mem_bytes = max(0, self.mem_bytes - len(old_data))
        if self.memory_lru_bytes <= 0 or len(data) > self.memory_lru_bytes:
            return
        self.mem_lru[content_id] = (data, self._clock())
        self.mem_bytes += len(data)
        while self.mem_bytes > self.memory_lru_bytes and self.mem_lru:
            _evicted_id, (evicted_data, _) = self.mem_lru.popitem(last=False)
            self.mem_bytes = max(0, self.mem_bytes - len(evicted_data))

    def mem_delete_locked(self, content_id: int) -> None:
        """Remove one thumbnail from the in-memory LRU (caller holds lock)."""
        old = self.mem_lru.pop(content_id, None)
        if old is not None:
            self.mem_bytes = max(0, self.mem_bytes - len(old[0]))

    def clear_memory_locked(self) -> None:
        """Clear the in-memory thumbnail LRU (caller holds lock)."""
        self.mem_lru.clear()
        self.mem_bytes = 0

    def _maybe_flush_touches_locked(self, conn: sqlite3.Connection) -> None:
        """Flush buffered access timestamps once hit or interval threshold is reached (caller holds lock)."""
        if not self.pending_touches:
            return
        if (
            len(self.pending_touches) >= _THUMBNAIL_TOUCH_FLUSH_HITS
            or (self._clock() - self._last_touch_flush) >= _THUMBNAIL_TOUCH_FLUSH_SECONDS
        ):
            self.flush_touches_locked(conn)
            conn.commit()

    def record_touch_locked(self, conn: sqlite3.Connection, content_id: int) -> None:
        """Debounce and flush thumbnail last_accessed_at updates (caller holds lock)."""
        self.pending_touches[content_id] = self._wall_clock()
        self._maybe_flush_touches_locked(conn)

    def get_thumbnail_locked(self, conn: sqlite3.Connection, content_id: int) -> Optional[bytes]:
        """Serve one thumbnail from memory LRU or SQLite, promoting it on hit (caller holds lock)."""
        cached = self.mem_get_locked(content_id)
        if cached is not None:
            self.record_touch_locked(conn, content_id)
            return cached
        row = conn.execute(
            "SELECT thumb_data FROM thumbnail_cache WHERE content_id = ?",
            (content_id,),
        ).fetchone()
        if not row or not row[0]:
            return None
        blob = bytes(row[0])
        self.mem_put_locked(content_id, blob)
        self.record_touch_locked(conn, content_id)
        return blob

    def get_thumbnail_bytes(self, content_id: int) -> Optional[bytes]:
        """Return raw thumbnail bytes for one content_id, or None when absent."""
        with self._lock:
            if self._is_closed():
                return None
            try:
                conn = self._ensure_conn()
                return self.get_thumbnail_locked(conn, int(content_id))
            except sqlite3.Error as exc:
                logger.warning("Thumbnail cache read failed for %s: %s", content_id, exc)
                return None

    def get_thumbnails_batch(self, content_ids: Sequence[int]) -> dict[int, bytes]:
        """Return available raw thumbnail bytes for the requested content_ids."""
        if not content_ids:
            return {}
        result: dict[int, bytes] = {}
        with self._lock:
            if self._is_closed():
                return {}
            try:
                conn = self._ensure_conn()
                now = self._wall_clock()
                missing: list[int] = []
                seen: set[int] = set()
                for raw_id in content_ids:
                    cid = int(raw_id)
                    if cid in seen:
                        continue
                    seen.add(cid)
                    cached = self.mem_get_locked(cid)
                    if cached is not None:
                        result[cid] = cached
                        self.pending_touches[cid] = now
                    else:
                        missing.append(cid)
                for i in range(0, len(missing), 900):
                    batch = missing[i : i + 900]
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
                        self.mem_put_locked(cid, blob)
                        self.pending_touches[cid] = now
                self._maybe_flush_touches_locked(conn)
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
            if self._is_closed():
                return set()
            try:
                conn = self._ensure_conn()
                for cid in requested:
                    if cid in self.mem_lru:
                        found.add(cid)
                remaining = sorted(requested - found)
                for i in range(0, len(remaining), 900):
                    batch = remaining[i : i + 900]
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

    def get_thumbnail_pack_ids(self, content_ids: Sequence[int]) -> dict[int, Optional[int]]:
        """Return {content_id: pack_msg_id} for cached thumbnail entries."""
        if not content_ids:
            return {}
        requested = sorted({int(cid) for cid in content_ids})
        pack_ids: dict[int, Optional[int]] = {}
        with self._lock:
            if self._is_closed():
                return {}
            try:
                conn = self._ensure_conn()
                for i in range(0, len(requested), 900):
                    batch = requested[i : i + 900]
                    placeholders = ",".join("?" for _ in batch)
                    rows = conn.execute(
                        f"SELECT content_id, pack_msg_id FROM thumbnail_cache WHERE content_id IN ({placeholders})",
                        batch,
                    ).fetchall()
                    for row in rows:
                        pack_ids[int(row[0])] = int(row[1]) if row[1] is not None else None
                return pack_ids
            except sqlite3.Error as exc:
                logger.warning("Thumbnail pack ID lookup failed: %s", exc)
                return pack_ids

    @staticmethod
    def _build_exclude_clause(exclude_ids: Sequence[int]) -> tuple[str, tuple[int, ...]]:
        """Build a SQL WHERE clause excluding one or more content IDs safely."""
        unique = tuple(sorted({int(cid) for cid in exclude_ids}))
        if not unique:
            return "", ()
        if len(unique) == 1:
            return "WHERE content_id != ?", unique
        if len(unique) > 900:
            # Guard against SQLite's parameter limit on unusually large batches.
            return "", ()
        placeholders = ",".join("?" for _ in unique)
        return f"WHERE content_id NOT IN ({placeholders})", unique

    def evict_for_incoming_locked(
        self,
        conn: sqlite3.Connection,
        incoming_size: int,
        exclude_content_id: Optional[int] = None,
        *,
        exclude_content_ids: Optional[Sequence[int]] = None,
    ) -> bool:
        """Enforce independent thumbnail quota and disk reserve (never touches preview_cache)."""
        quota = self.disk_quota_bytes
        if quota <= 0 or incoming_size > quota:
            return False
        raw_excludes: list[int] = []
        if exclude_content_ids is not None:
            raw_excludes.extend(int(cid) for cid in exclude_content_ids)
        elif exclude_content_id is not None:
            raw_excludes.append(int(exclude_content_id))
        exclude_set = set(raw_excludes)
        exclude_where, exclude_params = self._build_exclude_clause(raw_excludes)

        def _fetch_eviction_candidates() -> list[sqlite3.Row]:
            if len(exclude_set) > 900:
                rows = conn.execute(
                    "SELECT content_id, byte_size FROM thumbnail_cache ORDER BY last_accessed_at ASC LIMIT 200"
                ).fetchall()
                return [row for row in rows if int(row[0]) not in exclude_set][:50]
            return conn.execute(
                f"SELECT content_id, byte_size FROM thumbnail_cache "
                f"{exclude_where} ORDER BY last_accessed_at ASC LIMIT 50",
                exclude_params,
            ).fetchall()

        self.flush_touches_locked(conn)
        if len(exclude_set) > 900:
            rows_sum = conn.execute("SELECT content_id, byte_size FROM thumbnail_cache").fetchall()
            total = sum(int(r[1] or 0) for r in rows_sum if int(r[0]) not in exclude_set)
        else:
            total = int(
                conn.execute(
                    f"SELECT COALESCE(SUM(byte_size), 0) FROM thumbnail_cache {exclude_where}",
                    exclude_params,
                ).fetchone()[0]
                or 0
            )
        while total + incoming_size > quota:
            rows = _fetch_eviction_candidates()
            if not rows:
                return False
            evicted_ids: list[int] = []
            for row in rows:
                evict_id = int(row[0])
                evict_size = int(row[1] or 0)
                evicted_ids.append(evict_id)
                self.pending_touches.pop(evict_id, None)
                self.mem_delete_locked(evict_id)
                total = max(0, total - evict_size)
                if total + incoming_size <= quota:
                    break
            if evicted_ids:
                placeholders = ",".join("?" for _ in evicted_ids)
                conn.execute(
                    f"DELETE FROM thumbnail_cache WHERE content_id IN ({placeholders})",
                    evicted_ids,
                )

        try:
            free_bytes = shutil.disk_usage(self._blob_dir).free
        except OSError:
            return True

        prev_free_bytes = free_bytes
        no_gain_rounds = 0
        while free_bytes - incoming_size < self._min_free_disk_bytes:
            rows = _fetch_eviction_candidates()
            if not rows:
                logger.warning(
                    "Low disk space (%d free bytes < %d reserve); skipping thumbnail cache write.",
                    free_bytes,
                    self._min_free_disk_bytes,
                )
                return False
            evicted_ids = [int(row[0]) for row in rows]
            placeholders = ",".join("?" for _ in evicted_ids)
            conn.execute(
                f"DELETE FROM thumbnail_cache WHERE content_id IN ({placeholders})",
                evicted_ids,
            )
            for evict_id in evicted_ids:
                self.pending_touches.pop(evict_id, None)
                self.mem_delete_locked(evict_id)
            conn.commit()
            conn.execute("PRAGMA incremental_vacuum(64)")

            try:
                free_bytes = shutil.disk_usage(self._blob_dir).free
            except OSError:
                break
            if free_bytes - incoming_size >= self._min_free_disk_bytes:
                break
            if free_bytes <= prev_free_bytes:
                no_gain_rounds += 1
                if no_gain_rounds >= 2:
                    logger.warning(
                        "Low disk space (%d free bytes < %d reserve) did not improve after %d eviction rounds; "
                        "aborting write.",
                        free_bytes,
                        self._min_free_disk_bytes,
                        no_gain_rounds,
                    )
                    return False
            else:
                no_gain_rounds = 0
                prev_free_bytes = free_bytes
        return True

    def put_thumbnail_locked(
        self, conn: sqlite3.Connection, content_id: int, thumb_bytes: bytes, pack_msg_id: Optional[int]
    ) -> bool:
        """Upsert one thumbnail into thumbnail_cache and memory LRU (caller holds lock)."""
        if not thumb_bytes:
            return False
        blob = bytes(thumb_bytes)
        if not self.evict_for_incoming_locked(conn, len(blob), content_id):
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
        self.pending_touches.pop(content_id, None)
        self.mem_put_locked(content_id, blob)
        return True

    def put_thumbnail(
        self, content_id: int, thumb_bytes: bytes, *, pack_msg_id: Optional[int] = None
    ) -> bool:
        """Store one thumbnail blob (rejecting empty blobs) under the independent quota."""
        if not thumb_bytes:
            return False
        with self._lock:
            if self._is_closed():
                return False
            try:
                cid = int(content_id)
            except (TypeError, ValueError):
                return False
            conn = self._ensure_conn()
            try:
                saved = self.put_thumbnail_locked(conn, cid, thumb_bytes, pack_msg_id)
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
        """Store multiple thumbnail blobs using a single eviction pass and executemany upsert."""
        if not items:
            return 0
        normalized: dict[int, bytes] = {}
        for raw_id, blob in items.items():
            if not blob:
                continue
            try:
                cid = int(raw_id)
            except (TypeError, ValueError):
                continue
            normalized[cid] = bytes(blob)
        if not normalized:
            return 0

        with self._lock:
            if self._is_closed():
                return 0
            quota = self.disk_quota_bytes
            if quota <= 0:
                return 0
            # Keep newest/tail entries that fit inside the configured quota.
            kept_rev: list[tuple[int, bytes]] = []
            batch_total_bytes = 0
            for cid, blob in reversed(list(normalized.items())):
                blob_len = len(blob)
                if blob_len > quota:
                    continue
                if batch_total_bytes + blob_len > quota:
                    break
                kept_rev.append((cid, blob))
                batch_total_bytes += blob_len
            if not kept_rev:
                return 0
            kept = list(reversed(kept_rev))
            batch_ids = [cid for cid, _blob in kept]

            conn = self._ensure_conn()
            try:
                if not self.evict_for_incoming_locked(
                    conn, batch_total_bytes, exclude_content_ids=batch_ids
                ):
                    return 0
                now = self._wall_clock()
                rows = [
                    (cid, sqlite3.Binary(blob), len(blob), pack_msg_id, now)
                    for cid, blob in kept
                ]
                conn.executemany(
                    """INSERT INTO thumbnail_cache
                       (content_id, thumb_data, byte_size, pack_msg_id, last_accessed_at)
                       VALUES (?, ?, ?, ?, ?)
                       ON CONFLICT(content_id) DO UPDATE SET
                           thumb_data = excluded.thumb_data,
                           byte_size = excluded.byte_size,
                           pack_msg_id = excluded.pack_msg_id,
                           last_accessed_at = excluded.last_accessed_at""",
                    rows,
                )
                conn.commit()
                for cid, blob in kept:
                    self.pending_touches.pop(cid, None)
                    self.mem_put_locked(cid, blob)
                return len(kept)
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
            if self._is_closed():
                return 0
            conn = self._ensure_conn()
            deleted = 0
            for cid in ids:
                self.pending_touches.pop(cid, None)
                self.mem_delete_locked(cid)
            for i in range(0, len(ids), 900):
                batch = ids[i : i + 900]
                placeholders = ",".join("?" for _ in batch)
                cur = conn.execute(
                    f"DELETE FROM thumbnail_cache WHERE content_id IN ({placeholders})", batch
                )
                deleted += cur.rowcount or 0
            if deleted > 0:
                conn.execute("PRAGMA incremental_vacuum(32)")
            conn.commit()
            return deleted

    def evict_idle_memory(self, max_idle_seconds: float = 300.0) -> int:
        """Drop in-memory thumbnails not read within max_idle_seconds."""
        with self._lock:
            if self._is_closed():
                return 0
            now = self._clock()
            stale_ids = [
                cid for cid, (_data, ts) in self.mem_lru.items() if (now - ts) >= max_idle_seconds
            ]
            for cid in stale_ids:
                self.mem_delete_locked(cid)
            return len(stale_ids)

    def clear_memory_cache(self) -> None:
        """Release all in-memory thumbnail bytes without touching SQLite rows."""
        with self._lock:
            self.clear_memory_locked()
            self.pending_touches.clear()

    def get_stats(self) -> dict[str, int]:
        """Return disk/memory usage counters for the thumbnail cache."""
        with self._lock:
            disk_entries = 0
            disk_bytes = 0
            if not self._is_closed():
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
                "disk_quota_bytes": self.disk_quota_bytes,
                "memory_entries": len(self.mem_lru),
                "memory_bytes": self.mem_bytes,
                "memory_cap_bytes": self.memory_lru_bytes,
            }
