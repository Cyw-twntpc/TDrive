"""Unit tests for unified thumbnail caching and corruption recovery inside PreviewCacheManager."""

import io
import sqlite3

from PIL import Image

from core_app.application.file_system.preview_cache_manager import PreviewCacheManager
from core_app.application.file_system.thumbnail.manager import ThumbnailManager
from core_app.migrations import migrate_local_thumbs_db_to_preview_cache


def _webp_blob(color=(30, 140, 220)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (64, 48), color).save(buf, format="WEBP", quality=75, method=4)
    return buf.getvalue()


def test_thumbnail_cache_crud_and_memory_lru_eviction(tmp_path):
    blob_a = _webp_blob((10, 20, 30))
    blob_b = _webp_blob((40, 50, 60))
    blob_c = _webp_blob((70, 80, 90))
    mem_cap = max(len(blob_a), len(blob_b), len(blob_c)) * 2

    cache = PreviewCacheManager(
        db_path=str(tmp_path / "local_previews.db"),
        thumbnail_disk_quota_bytes=10 * 1024 * 1024,
        thumbnail_memory_lru_bytes=mem_cap,
        min_free_disk_bytes=0,
    )
    try:
        assert cache.put_thumbnail(1, b"") is False
        assert cache.put_thumbnail(1, blob_a, pack_msg_id=1001) is True
        assert cache.put_thumbnail(2, blob_b, pack_msg_id=1001) is True
        # Promote 1 so 2 is LRU in memory.
        assert cache.get_thumbnail_bytes(1) == blob_a
        assert cache.put_thumbnail(3, blob_c, pack_msg_id=1002) is True

        stats = cache.get_thumbnail_cache_stats()
        assert stats["disk_entries"] == 3
        assert stats["memory_bytes"] <= mem_cap
        assert 1 in cache._thumb_mem_lru
        assert 2 not in cache._thumb_mem_lru

        # Evicted from RAM, still served cleanly from SQLite.
        assert cache.get_thumbnail_bytes(2) == blob_b
        assert cache.get_existing_thumbnail_ids([1, 2, 3, 4]) == {1, 2, 3}
        assert cache.get_thumbnails_batch([1, 3, 99]) == {1: blob_a, 3: blob_c}

        assert cache.delete_thumbnails([2]) == 1
        assert cache.get_thumbnail_bytes(2) is None
    finally:
        cache.close()


def test_independent_disk_quotas_isolate_thumbnails_from_video_chunks(tmp_path):
    thumb = _webp_blob((200, 100, 50))
    thumb_cap = len(thumb) * 2
    cache = PreviewCacheManager(
        db_path=str(tmp_path / "isolated_previews.db"),
        max_total_cache_bytes=1024,
        category_quotas={"video_chunk": 1024, "audio_chunk": 1024, "document": 1024, "image": 1024, "text": 1024},
        thumbnail_disk_quota_bytes=thumb_cap,
        min_free_disk_bytes=0,
    )
    try:
        assert cache.put_thumbnail(10, thumb) is True
        # Filling preview_cache past global cap must NEVER evict thumbnail_cache.
        cache.put(900, b"v" * 900, "video_chunk", "h_v1", 900, 0, False)
        cache.put(901, b"w" * 900, "video_chunk", "h_v2", 900, 0, False)
        assert cache.get_thumbnail_bytes(10) == thumb

        # Filling thumbnail_cache past its own 2-item cap evicts only the oldest thumbnail.
        assert cache.put_thumbnail(11, thumb) is True
        assert cache.put_thumbnail(12, thumb) is True
        assert cache.get_thumbnail_bytes(10) is None
        assert cache.get_existing_thumbnail_ids([11, 12]) == {11, 12}

        cleared = cache.clear_all()
        assert cleared["cleared_entries"] >= 2
        assert cache.get_thumbnail_cache_stats()["disk_entries"] == 0
    finally:
        cache.close()


def test_delete_many_removes_thumbnails_and_memory(tmp_path):
    thumb = _webp_blob()
    cache = PreviewCacheManager(
        db_path=str(tmp_path / "del_previews.db"),
        min_free_disk_bytes=0,
    )
    try:
        cache.put_thumbnail(42, thumb)
        cache.delete_many([42])
        assert cache.get_thumbnail_bytes(42) is None
        assert cache.get_thumbnail_cache_stats()["memory_entries"] == 0
    finally:
        cache.close()


def test_quick_check_and_quarantine_and_rebuild_salvages_rows(tmp_path):
    db_path = tmp_path / "salvage_previews.db"
    thumb = _webp_blob((80, 90, 100))
    cache = PreviewCacheManager(db_path=str(db_path), min_free_disk_bytes=0)
    try:
        assert cache.quick_check()[0] is True
        assert cache.put_thumbnail(7, thumb, pack_msg_id=500) is True
        assert cache.put_chunk_map(5001, 12345, {"1": [[1, 10, "h"]]}, {"1": (None, False)}) is True

        stats = cache.quarantine_and_rebuild()
        assert stats["thumbnails_salvaged"] == 1
        assert stats["chunk_maps_salvaged"] == 1
        assert cache.get_thumbnail_bytes(7) == thumb
        assert cache.get_chunk_map(5001, 12345) is not None
        assert any(".corrupt." in p.name for p in tmp_path.iterdir())
    finally:
        cache.close()


def test_one_time_legacy_local_thumbs_db_migration(tmp_path):
    legacy_path = tmp_path / "local_thumbs.db"
    conn = sqlite3.connect(str(legacy_path))
    conn.execute("CREATE TABLE local_thumbs (file_id INTEGER PRIMARY KEY, thumb_data BLOB, last_accessed_at REAL)")
    blob = _webp_blob((12, 34, 56))
    conn.execute("INSERT INTO local_thumbs (file_id, thumb_data, last_accessed_at) VALUES (101, ?, 1.0)", (blob,))
    conn.execute("INSERT INTO local_thumbs (file_id, thumb_data, last_accessed_at) VALUES (102, X'', 1.0)")
    conn.commit()
    conn.close()

    cache = PreviewCacheManager(db_path=str(tmp_path / "local_previews.db"), min_free_disk_bytes=0)
    try:
        summary = migrate_local_thumbs_db_to_preview_cache(str(legacy_path), cache)
        assert summary["migrated"] == 1
        assert not legacy_path.exists()
        assert any(p.name.startswith("local_thumbs.db.migrated.") for p in tmp_path.iterdir())
        assert cache.get_thumbnail_bytes(101) == blob

        # Calling a second time is a safe no-op.
        assert migrate_local_thumbs_db_to_preview_cache(str(legacy_path), cache)["migrated"] == 0

        # ThumbnailManager facade delegates cleanly to shared PreviewCacheManager.
        mgr = ThumbnailManager(db_path=str(legacy_path), preview_cache=cache)
        assert mgr.get_thumbnail_bytes(101) == blob
    finally:
        cache.close()


def test_legacy_local_thumbs_db_migration_reads_uncheckpointed_wal(tmp_path):
    legacy_path = tmp_path / "local_thumbs_wal.db"
    conn = sqlite3.connect(str(legacy_path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE local_thumbs (file_id INTEGER PRIMARY KEY, thumb_data BLOB, last_accessed_at REAL)")
    blob_wal = _webp_blob((200, 100, 50))
    conn.execute("INSERT INTO local_thumbs (file_id, thumb_data, last_accessed_at) VALUES (202, ?, 1.0)", (blob_wal,))
    conn.commit()
    # Keep connection open so recent write resides in uncheckpointed -wal file.
    cache = PreviewCacheManager(db_path=str(tmp_path / "wal_previews.db"), min_free_disk_bytes=0)
    try:
        # Close after migration check to verify mode=ro sees WAL rows.
        summary = migrate_local_thumbs_db_to_preview_cache(str(legacy_path), cache)
        assert summary["migrated"] == 1
        assert cache.get_thumbnail_bytes(202) == blob_wal
    finally:
        conn.close()
        cache.close()


def test_low_disk_eviction_aborts_after_two_stalled_rounds_preserving_remaining_rows(tmp_path, monkeypatch):
    """Low disk space must abort after two non-improving rounds instead of wiping all thumbnails."""
    from types import SimpleNamespace

    blob = _webp_blob((55, 66, 77))
    cache = PreviewCacheManager(
        db_path=str(tmp_path / "low_disk_previews.db"),
        thumbnail_disk_quota_bytes=10 * 1024 * 1024,
        min_free_disk_bytes=512 * 1024 * 1024,
    )
    try:
        items = {i: blob for i in range(1, 121)}
        monkeypatch.setattr("shutil.disk_usage", lambda _p: SimpleNamespace(free=1024 * 1024 * 1024))
        assert cache.put_thumbnails_batch(items) == 120

        # Simulate un-reclaimable low disk space across consecutive rounds.
        monkeypatch.setattr("shutil.disk_usage", lambda _p: SimpleNamespace(free=1024))
        assert cache.put_thumbnail(999, blob) is False

        stats = cache.get_thumbnail_cache_stats()
        assert stats["disk_entries"] >= 20
        assert cache.get_thumbnail_bytes(999) is None
    finally:
        cache.close()


def test_put_thumbnails_batch_single_eviction_and_get_batch_single_flush(tmp_path, monkeypatch):
    """Batch write must evict once and batch read must flush touches at most once."""
    blob = _webp_blob((12, 99, 200))
    cache = PreviewCacheManager(
        db_path=str(tmp_path / "batch_previews.db"),
        thumbnail_disk_quota_bytes=10 * 1024 * 1024,
        min_free_disk_bytes=0,
    )
    try:
        store = cache._thumb_store
        evict_calls = 0
        orig_evict = store.evict_for_incoming_locked

        def _counting_evict(*args, **kwargs):
            nonlocal evict_calls
            evict_calls += 1
            return orig_evict(*args, **kwargs)

        monkeypatch.setattr(store, "evict_for_incoming_locked", _counting_evict)
        assert cache.put_thumbnails_batch({i: blob for i in range(1, 81)}) == 80
        assert evict_calls == 1

        flush_calls = 0
        orig_flush = store.flush_touches_locked

        def _counting_flush(*args, **kwargs):
            nonlocal flush_calls
            flush_calls += 1
            return orig_flush(*args, **kwargs)

        monkeypatch.setattr(store, "flush_touches_locked", _counting_flush)
        fetched = cache.get_thumbnails_batch(list(range(1, 81)))
        assert len(fetched) == 80
        assert flush_calls == 1
        assert store.pending_touches == {}
    finally:
        cache.close()
