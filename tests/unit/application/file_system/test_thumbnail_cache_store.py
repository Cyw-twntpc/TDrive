"""Direct unit contract tests for ThumbnailCacheStore memory LRU, batch eviction, and touch flushing."""

from __future__ import annotations

import io
import sqlite3
import threading
import time

import pytest
from PIL import Image

from core_app.application.file_system.thumbnail.cache_store import ThumbnailCacheStore


def _webp_blob(color=(12, 99, 200)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (64, 48), color).save(buf, format="WEBP", quality=75, method=4)
    return buf.getvalue()


def _make_store(tmp_path, *, disk_quota_bytes: int = 10 * 1024 * 1024, memory_lru_bytes: int = 1024 * 1024):
    db_path = tmp_path / "thumb_store.db"
    conn = sqlite3.connect(str(db_path), check_same_thread=False)
    conn.execute(
        """
        CREATE TABLE thumbnail_cache (
            content_id INTEGER PRIMARY KEY,
            thumb_data BLOB NOT NULL,
            byte_size INTEGER NOT NULL,
            pack_msg_id INTEGER DEFAULT NULL,
            last_accessed_at REAL NOT NULL
        )
        """
    )
    conn.commit()
    lock = threading.RLock()
    store = ThumbnailCacheStore(
        lock=lock,
        ensure_conn=lambda: conn,
        is_closed=lambda: False,
        blob_dir=str(tmp_path),
        min_free_disk_bytes=0,
        disk_quota_bytes=disk_quota_bytes,
        memory_lru_bytes=memory_lru_bytes,
        clock=time.monotonic,
        wall_clock=time.time,
    )
    return store, conn


@pytest.mark.unit
class TestThumbnailCacheStore:
    """Verify ThumbnailCacheStore batch eviction, touch debouncing, and LRU invariants directly."""

    def test_put_batch_evicts_once_and_get_batch_flushes_once(self, tmp_path, monkeypatch):
        blob = _webp_blob()
        store, conn = _make_store(tmp_path)
        try:
            evict_calls = 0
            orig_evict = store.evict_for_incoming_locked

            def _counting_evict(*args, **kwargs):
                nonlocal evict_calls
                evict_calls += 1
                return orig_evict(*args, **kwargs)

            monkeypatch.setattr(store, "evict_for_incoming_locked", _counting_evict)
            assert store.put_thumbnails_batch({i: blob for i in range(1, 81)}) == 80
            assert evict_calls == 1

            flush_calls = 0
            orig_flush = store.flush_touches_locked

            def _counting_flush(*args, **kwargs):
                nonlocal flush_calls
                flush_calls += 1
                return orig_flush(*args, **kwargs)

            monkeypatch.setattr(store, "flush_touches_locked", _counting_flush)
            fetched = store.get_thumbnails_batch(list(range(1, 81)))
            assert len(fetched) == 80
            assert flush_calls == 1
            assert store.pending_touches == {}
        finally:
            conn.close()

    def test_mem_lru_evicts_oldest_entry_on_capacity(self, tmp_path):
        blob_a = _webp_blob((10, 20, 30))
        blob_b = _webp_blob((40, 50, 60))
        blob_c = _webp_blob((70, 80, 90))
        mem_cap = max(len(blob_a), len(blob_b), len(blob_c)) * 2
        store, conn = _make_store(tmp_path, memory_lru_bytes=mem_cap)
        try:
            store.mem_put_locked(1, blob_a)
            store.mem_put_locked(2, blob_b)
            # Promote 1 so 2 becomes least-recently-used
            assert store.mem_get_locked(1) == blob_a
            store.mem_put_locked(3, blob_c)

            assert store.mem_bytes <= mem_cap
            assert store.mem_get_locked(1) == blob_a
            assert store.mem_get_locked(2) is None
            assert store.mem_get_locked(3) == blob_c
        finally:
            conn.close()
