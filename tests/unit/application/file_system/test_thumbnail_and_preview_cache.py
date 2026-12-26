"""
Unit tests for ThumbnailManager, PreviewCacheManager, image/video generators, and document/text/video viewers.
Tests local caching, CRUD, cloud package import/export, LRU threshold eviction, and viewer behaviors.
"""

import pytest
import os
import tempfile
import asyncio
from unittest.mock import MagicMock, AsyncMock, patch

from core_app.application.file_system.thumbnail.manager import ThumbnailManager
from core_app.application.file_system.thumbnail.image_generator import ImageThumbnailGenerator
from core_app.application.file_system.thumbnail.video_generator import VideoThumbnailGenerator
from core_app.application.file_system.preview_cache_manager import PreviewCacheManager, MAX_CACHE_SIZE
from core_app.application.preview.image.viewer import ImagePreviewer, LRUCache
from core_app.application.preview.text.viewer import TextPreviewer
from core_app.application.preview.video.player import VideoStreamer
from core_app.application.preview.buffer import StreamBuffer


@pytest.fixture
def temp_thumb_manager():
    temp_dir = tempfile.mkdtemp(prefix="test_thumb_")
    db_path = os.path.join(temp_dir, "local_thumbs.db")
    tm = ThumbnailManager(db_path=db_path)
    yield tm
    tm.close()


@pytest.fixture
def temp_preview_cache(tmp_path):
    pcm = PreviewCacheManager(db_path=str(tmp_path / "local_previews.db"))
    yield pcm
    pcm.close()


def test_thumbnail_manager_crud_and_package(temp_thumb_manager):
    tm = temp_thumb_manager

    sample_data = {101: b"fake_png_data_101", 102: b"fake_png_data_102"}
    tm.save_thumbnails(sample_data)

    thumbs = tm.get_thumbnails([101, 102])
    assert "101" in thumbs
    assert "102" in thumbs

    pkg_bytes = tm.build_package_bytes([101, 102])
    assert pkg_bytes is not None

    temp_dir2 = tempfile.mkdtemp(prefix="test_thumb_import_")
    db_path2 = os.path.join(temp_dir2, "local_thumbs_2.db")
    tm2 = ThumbnailManager(db_path=db_path2)
    try:
        tm2.import_package_bytes(pkg_bytes)
        thumbs2 = tm2.get_thumbnails([101, 102])
        assert "101" in thumbs2
        assert "102" in thumbs2
    finally:
        tm2.close()

    f_thumbs = tm.get_folder_thumbnails(1)
    assert isinstance(f_thumbs, dict)

    ser_db = tm.get_serialized_db(1)
    assert ser_db is None or isinstance(ser_db, bytes)


def test_preview_cache_manager(temp_preview_cache):
    pcm = temp_preview_cache

    assert pcm.put(content_id=1, data=b"hello preview", content_type="text", source_hash="hash1", orig_size=13) is True
    entry = pcm.get(1, expected_hash="hash1")
    assert entry is not None
    assert entry["content_type"] == "text"
    assert entry["data"] == b"hello preview"
    assert entry["access_count"] == 1
    assert pcm.get_total_size() > 0

    pcm.evict(incoming_size=MAX_CACHE_SIZE + 100)
    assert pcm.get_total_size() == 0


def test_image_and_video_generators(tmp_path):
    assert ImageThumbnailGenerator.generate(str(tmp_path / "non_existent.jpg")) is None
    assert VideoThumbnailGenerator.generate(str(tmp_path / "non_existent.mp4")) is None


def test_image_previewer_lru():
    previewer = ImagePreviewer()
    previewer.cache_preview(1, b"preview_bytes_1")
    cached = previewer.get_cached_preview(1)
    assert cached is not None

    cache = LRUCache(capacity_mb=1)
    cache.put(10, b"a" * 500000)
    cache.put(20, b"b" * 600000)
    assert cache.get(10) is None
    assert cache.get(20) is not None


@pytest.mark.asyncio
async def test_text_previewer_and_buffer(web_bridge):
    shared_state = web_bridge.shared_state
    mock_download = AsyncMock(return_value=b"line 1\nline 2\nline 3\n")
    preview_cache = PreviewCacheManager(db_path=os.path.join(tempfile.mkdtemp(), "p.db"))

    tp = TextPreviewer(preview_cache, mock_download)

    file_info = {"content_id": 100, "size": 20, "file_hash": "abc", "name": "sample.py"}

    res = await tp.get_preview(file_info)
    assert res["language"] == "python"
    assert "line 1" in res["content"]

    page_res = await tp.get_text_page(0, file_info)
    assert "content" in page_res

    buf = StreamBuffer(shared_state, cache_size_mb=16)
    shared_state.group_id_map = {1: -100999}
    shared_state.active_group_index = 1
    from core_app.core.utils import encode_global_msg_id

    with (
        patch.object(buf, "_get_chunk_map", new=AsyncMock(return_value={1: encode_global_msg_id(1, 101)})),
        patch(
            "core_app.infrastructure.telegram.telegram_comms.download_data_as_bytes",
            new=AsyncMock(return_value=b"stream_chunk_bytes"),
        ),
    ):
        read_bytes = await buf.read(file_id=1, offset=0, length=12, file_size=100, file_hash="h")
        assert len(read_bytes) > 0


@pytest.mark.asyncio
async def test_video_streamer_lifecycle(in_memory_db):
    buf = MagicMock()
    streamer = VideoStreamer(buf, in_memory_db.main_db)

    assert streamer.runner is None
    await streamer.start()
    assert streamer.runner is not None
    assert streamer.port is not None

    url = streamer.get_stream_url(1)
    assert "http://127.0.0.1" in url

    await streamer.stop()


def test_preview_cache_manager_eviction_hash_raw_and_delete_many(tmp_path):
    import core_app.application.file_system.preview_cache_manager as pcm_mod

    # Arrange
    now_mono = [100.0]
    now_wall = [1_700_000_000.0]
    pcm = PreviewCacheManager(
        db_path=str(tmp_path / "cap_1000.db"),
        max_total_cache_bytes=1000,
        clock=lambda: now_mono[0],
        wall_clock=lambda: now_wall[0],
    )
    try:
        # Act & Assert: replacing an existing entry excludes its old size so item 2 survives
        assert pcm.put(1, b"a" * 600, "image_preview", "h1_secret_hash", 600, compress=False) is True
        assert pcm.put(2, b"b" * 300, "image_preview", "h2_secret_hash", 300, compress=False) is True
        assert pcm.put(1, b"c" * 600, "image_preview", "h1_secret_hash", 600, compress=False) is True
        assert pcm.get(1, expected_hash="h1_secret_hash")["data"] == b"c" * 600
        assert pcm.get(2, expected_hash="h2_secret_hash")["data"] == b"b" * 300
        assert pcm.get_total_size() == 956  # (600+28) + (300+28)

        # Plaintext source_hash must never be stored in SQLite index
        conn = pcm._get_conn()
        try:
            stored_digest = conn.execute(
                "SELECT source_hash_digest FROM preview_cache WHERE cache_key = 'file:1'"
            ).fetchone()[0]
        finally:
            conn.close()
        assert stored_digest != "h1_secret_hash"
        assert "h1_secret_hash" not in stored_digest

        # Oversized payload (> cap) must be skipped without wiping valid cache entries
        assert pcm.put(99, b"x" * 1200, "image_preview", "h99", 1200, compress=False) is False
        assert pcm.get(99, expected_hash="h99") is None
        assert pcm.get(1, expected_hash="h1_secret_hash") is not None
        assert pcm.get(2, expected_hash="h2_secret_hash") is not None

        # expected_types & expected_hash validation
        assert pcm.get(1, expected_hash="h1_secret_hash", expected_types=("document_preview",)) is None
        assert pcm.get(1, expected_hash="wrong_hash") is None
        assert pcm.get(1, expected_hash="h1_secret_hash") is None  # Stale hash entry was invalidated

        pcm.delete_many([1, 2])
        assert pcm.get_total_size() == 0
    finally:
        pcm.close()

    # Arrange: deterministic fake clock proves read-tracking LRU priority without time.sleep
    lru_pcm = PreviewCacheManager(
        db_path=str(tmp_path / "cap_220.db"),
        max_total_cache_bytes=220,
        clock=lambda: now_mono[0],
        wall_clock=lambda: now_wall[0],
    )
    try:
        assert lru_pcm.put(10, b"a" * 60, "image_preview", "h10", 60, compress=False) is True
        now_mono[0] += 1.0
        now_wall[0] += 1.0
        assert lru_pcm.put(11, b"b" * 60, "image_preview", "h11", 60, compress=False) is True
        now_mono[0] += 1.0
        now_wall[0] += 1.0
        assert lru_pcm.get(10, expected_hash="h10") is not None
        stats10 = lru_pcm.get_read_stats("file:10")
        assert stats10 is not None and stats10["access_count"] == 1

        # Act: adding item 12 (88B) pushes total over 220B -> 11 (unread) is evicted while 10 survives
        assert lru_pcm.put(12, b"c" * 60, "image_preview", "h12", 60, compress=False) is True

        # Assert
        assert lru_pcm.get(11, expected_hash="h11") is None
        assert lru_pcm.get(10, expected_hash="h10") is not None
        assert lru_pcm.get(12, expected_hash="h12") is not None

        lru_pcm.delete_many([10, 12])
        assert lru_pcm.get_total_size() == 0
    finally:
        lru_pcm.close()
    assert pcm_mod is not None


def test_preview_cache_separate_quotas_corrupt_chunk_and_disk_fail_open(tmp_path, monkeypatch):
    import core_app.application.file_system.preview_cache_manager as pcm_mod
    from core_app.core import crypto_handler as cr

    # Arrange: DI-injected quotas, caps, and deterministic clock (zero module-global mutation)
    now_mono = [200.0]
    now_wall = [1_700_001_000.0]
    pcm = PreviewCacheManager(
        db_path=str(tmp_path / "quotas.db"),
        max_total_cache_bytes=500,
        category_quotas={"video_chunk": 200, "audio_chunk": 200, "image": 500},
        clock=lambda: now_mono[0],
        wall_clock=lambda: now_wall[0],
    )
    try:
        h_audio = "a" * 64
        h_video = "b" * 64
        audio_enc = cr.encrypt(b"audio_payload_1", pcm_mod._derive_key(h_audio))
        video_enc1 = cr.encrypt(b"v" * 90, pcm_mod._derive_key(h_video))
        video_enc2 = cr.encrypt(b"w" * 90, pcm_mod._derive_key(h_video))

        # Act & Assert: video_chunk quota evicts only video chunk 0 while preserving audio_chunk
        assert pcm.put_chunk(101, 0, audio_enc, "audio_chunk", h_audio, 15) is True
        assert pcm.put_chunk(201, 0, video_enc1, "video_chunk", h_video, 90) is True
        now_mono[0] += 1.0
        now_wall[0] += 1.0
        assert pcm.put_chunk(201, 1, video_enc2, "video_chunk", h_video, 90) is True
        assert pcm.get_chunk(201, 0, h_video) is None
        assert pcm.get_chunk(201, 1, h_video) == b"w" * 90
        assert pcm.get_chunk(101, 0, h_audio) == b"audio_payload_1"

        # Tampered/corrupt chunk file triggers InvalidTag -> auto-removes row & blob and returns None
        corrupt_enc = cr.encrypt(b"tamper_target", pcm_mod._derive_key(h_audio))
        assert pcm.put_chunk(102, 0, corrupt_enc, "audio_chunk", h_audio, 13) is True
        blob_path = os.path.join(pcm._blob_dir, "audio_chunk", "chunk_102_0.enc")
        with open(blob_path, "wb") as f:
            f.write(b"corrupted_bytes_not_valid_gcm")
        assert pcm.get_chunk(102, 0, h_audio) is None
        assert not os.path.exists(blob_path)
        assert pcm.get_read_stats("chunk:102:0") is None

        # Global cap cross-category eviction via injected cap
        pcm._max_total_cache_bytes = 210
        h_img = "c" * 64
        assert pcm.put(301, b"img_bytes_" * 8, "image_preview", h_img, 80, compress=False) is True
        assert pcm.get_total_size() <= 210

        # Low free disk space below injected min_free_disk_bytes fails open cleanly
        low_disk_pcm = PreviewCacheManager(
            db_path=str(tmp_path / "low_disk.db"),
            min_free_disk_bytes=10**15,
        )
        try:
            assert low_disk_pcm.put_chunk(103, 0, audio_enc, "audio_chunk", h_audio, 15) is False
        finally:
            low_disk_pcm.close()

        # OSError(ENOSPC) during blob write also fails open
        monkeypatch.setattr(pcm, "_write_blob_atomic", MagicMock(side_effect=OSError("No space left on device")))
        assert pcm.put(401, b"hello", "image_preview", h_img, 5, compress=False) is False
    finally:
        pcm.close()


def test_thumbnail_manager_disk_space_guard_fail_open(tmp_path, monkeypatch):
    import core_app.application.file_system.thumbnail.manager as tm_mod

    tm = ThumbnailManager(db_path=str(tmp_path / "thumbs.db"))
    try:
        monkeypatch.setattr(
            tm_mod.shutil,
            "disk_usage",
            lambda _path: type("DiskUsage", (), {"total": 10**9, "used": 10**9 - 1024, "free": 1024})(),
        )
        # Should fail-open without raising when disk is full and DB is empty
        tm.save_thumbnails({1: b"thumb_data"})
        assert tm.get_thumbnails([1]) == {}
    finally:
        tm.close()


def test_memory_caches_idle_eviction(web_bridge):
    import time

    # ImagePreviewer idle eviction
    ip = ImagePreviewer()
    ip.cache_preview(1, b"old_img")
    ip._preview_cache._timestamps[1] = time.monotonic() - 400.0
    ip.cache_preview(2, b"fresh_img")
    assert ip.evict_idle(max_idle_seconds=300.0) == 1
    assert ip.get_cached_preview(1) is None
    assert ip.get_cached_preview(2) is not None

    # TextPreviewer idle eviction
    tp = TextPreviewer(preview_cache=None, download_full_file=AsyncMock())
    tp._add_to_memory_cache(1, b"old_text", "h1")
    tp._memory_timestamps[1] = time.monotonic() - 400.0
    tp._add_to_memory_cache(2, b"fresh_text", "h2")
    assert tp.evict_idle(max_idle_seconds=300.0) == 1
    assert 1 not in tp._memory_cache
    assert 2 in tp._memory_cache

    # Service-level idle sweep evicts across FileService & StreamBuffer
    svc = web_bridge.service
    svc._file_service.previewer.cache_preview(10, b"old_svc_img")
    svc._file_service.previewer._preview_cache._timestamps[10] = time.monotonic() - 400.0
    svc.buffer._cache[(10, 0)] = b"old_chunk"
    svc.buffer._cache_timestamps[(10, 0)] = time.monotonic() - 400.0
    svc.buffer.current_cache_size = len(b"old_chunk")

    evicted_total = svc.evict_idle_memory_caches(max_idle_seconds=300.0)
    assert evicted_total == 2
    assert svc._file_service.previewer.get_cached_preview(10) is None
    assert (10, 0) not in svc.buffer._cache
    assert svc.buffer.current_cache_size == 0


def test_thumbnail_manager_lru_eviction_delete_and_thread_safety(tmp_path):
    import concurrent.futures
    import time

    tm = ThumbnailManager(db_path=str(tmp_path / "thumbs.db"))
    tm._max_cache_bytes = 100
    try:
        tm.save_thumbnails({1: b"a" * 60})
        time.sleep(0.02)
        tm.save_thumbnails({2: b"b" * 60})
        # Total 120 > 100: oldest thumbnail (1) should be evicted while 2 stays
        assert tm.get_thumbnails([1]) == {}
        assert "2" in tm.get_thumbnails([2])

        tm.delete_thumbnails([2])
        assert tm.get_thumbnails([2]) == {}

        def _worker(idx: int):
            tm.save_thumbnails({100 + idx: f"thumb_{idx}".encode()})
            return tm.get_thumbnails([100 + idx])

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(_worker, range(8)))
        assert all(len(r) == 1 for r in results)
    finally:
        tm.close()


@pytest.mark.asyncio
async def test_file_service_preview_two_tier_dedup_and_invalidation(web_bridge, tmp_path):
    from core_app.core.utils import encode_global_msg_id
    from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository
    from core_app.infrastructure.database.main_db.repositories.trash_repository import TrashRepository

    fs = web_bridge.service._file_service
    fs.preview_cache = PreviewCacheManager(db_path=str(tmp_path / "previews.db"))
    fs.text_previewer._preview_cache = fs.preview_cache
    fs.thumb_manager = ThumbnailManager(db_path=str(tmp_path / "thumbs.db"))

    conn = web_bridge.main_db._get_conn()
    root_id = conn.execute("SELECT id FROM folders WHERE parent_id IS NULL AND name='TDrive'").fetchone()["id"]
    file_repo = FileRepository(web_bridge.main_db)
    content_id, map_id = file_repo.add_file(root_id, "photo.png", 1700000000.0, file_hash="hash_photo", size=1024)
    preview_msg_id = encode_global_msg_id(1, 555)
    file_repo.update_file_preview_info(content_id, preview_msg_id, "prev_hash")

    web_bridge.shared_state.client = MagicMock()
    web_bridge.shared_state.client.is_connected.return_value = True
    web_bridge.shared_state.client.delete_messages = AsyncMock()
    web_bridge.shared_state.group_id_map = {1: -100123}
    web_bridge.shared_state.metadata_manager.handle_deletion = AsyncMock()

    async def slow_download(*args, **kwargs):
        await asyncio.sleep(0.02)
        return b"png_preview_payload"

    with patch(
        "core_app.infrastructure.telegram.telegram_comms.download_data_as_bytes", side_effect=slow_download
    ) as mock_dl:
        res1, res2 = await asyncio.gather(fs.get_preview(map_id), fs.get_preview(map_id))
        assert res1["success"] is True and res2["success"] is True
        assert res1["preview"] == res2["preview"]
        assert mock_dl.call_count == 1

        # Clear Tier 1 memory cache; next get_preview must hit Tier 2 SQLite cache without downloading
        fs.previewer.clear_cache()
        res3 = await fs.get_preview(map_id)
        assert res3["success"] is True
        assert res3["preview"] == res1["preview"]
        assert mock_dl.call_count == 1
        assert fs.previewer.get_cached_preview(content_id) is not None

    # Populate thumbnail, text memory cache, stream buffer, and disk media chunk, then delete permanently
    fs.thumb_manager.save_thumbnails({content_id: b"thumb_bytes"})
    fs.text_previewer._add_to_memory_cache(content_id, b"text_bytes", "hash_photo")
    from core_app.core import crypto_handler as cr

    enc_chunk = cr.encrypt(b"chunk_bytes", cr.generate_key("hash_photo"[:32], "hash_photo"[-32:]))
    fs.preview_cache.put_chunk(content_id, 0, enc_chunk, "audio_chunk", "hash_photo", 11)
    if fs.buffer:
        await fs.buffer._add_to_cache((content_id, 0), b"chunk_bytes")

    TrashRepository(web_bridge.main_db).soft_delete_item(map_id, "file")
    del_res = await fs.delete_items_permanently([{"id": map_id, "type": "file"}])
    assert del_res["success"] is True

    assert fs.previewer.get_cached_preview(content_id) is None
    assert content_id not in fs.text_previewer._memory_cache
    assert fs.preview_cache.get(content_id, expected_hash="hash_photo") is None
    assert fs.preview_cache.get_chunk(content_id, 0, "hash_photo") is None
    assert fs.thumb_manager.get_thumbnails([content_id]) == {}
    if fs.buffer:
        assert (content_id, 0) not in fs.buffer._cache
    fs.thumb_manager.close()
    fs.preview_cache.close()


def test_thumbnail_manager_get_existing_file_ids_ignores_empty_blobs(tmp_path):
    tm = ThumbnailManager(db_path=str(tmp_path / "thumbs.db"))
    try:
        tm.save_thumbnails({1: b"", 2: b"valid_jpeg_bytes"})
        existing = tm.get_existing_file_ids([1, 2, 3])
        assert existing == {2}
    finally:
        tm.close()


def test_folder_thumbs_sync_version_roundtrip(tmp_path):
    db_path = str(tmp_path / "thumbs_sync.db")
    tm = ThumbnailManager(db_path=db_path)
    try:
        assert tm.get_folder_thumbs_versions([]) == {}
        assert tm.get_folder_thumbs_versions([1, 2]) == {}

        tm.set_folder_thumbs_version(1, 111)
        tm.set_folder_thumbs_version(2, 222)
        tm.set_folder_thumbs_version(1, 333)
        tm.set_folder_thumbs_version(3, 0)
        assert tm.get_folder_thumbs_versions([1, 2, 3, 999]) == {1: 333, 2: 222}

        # More than 900 folder IDs must be queried in chunked batches.
        bulk_ids = list(range(1000, 1905))
        for fid in bulk_ids:
            tm.set_folder_thumbs_version(fid, fid * 10)
        versions = tm.get_folder_thumbs_versions([2] + bulk_ids)
        assert versions[2] == 222
        assert versions[1904] == 19040
        assert all(versions[fid] == fid * 10 for fid in bulk_ids)
    finally:
        tm.close()

    # Closed connections are safe no-ops; persisted versions survive reopen.
    assert tm.get_folder_thumbs_versions([1, 2]) == {}
    tm.set_folder_thumbs_version(4, 444)

    reopened = ThumbnailManager(db_path=db_path)
    try:
        assert reopened.get_folder_thumbs_versions([1, 2, 4]) == {1: 333, 2: 222}
        assert reopened.get_folder_thumbs_versions([1000, 1904]) == {1000: 10000, 1904: 19040}
    finally:
        reopened.close()


def test_thumbnail_manager_recovers_from_corrupt_db(tmp_path):
    import sqlite3

    db_path = tmp_path / "local_thumbs.db"
    wal_path = tmp_path / "local_thumbs.db-wal"
    shm_path = tmp_path / "local_thumbs.db-shm"
    db_path.write_bytes(b"corrupt non-sqlite payload" * 16)
    wal_path.write_bytes(b"stale wal")
    shm_path.write_bytes(b"stale shm")

    tm = ThumbnailManager(db_path=str(db_path))
    try:
        # Corrupt file was quarantined and replaced with a healthy DB.
        corrupt_files = sorted(p.name for p in tmp_path.glob("local_thumbs.db.corrupt.*"))
        assert len(corrupt_files) >= 1
        tm.save_thumbnails({1: b"ok"})
        assert "1" in tm.get_thumbnails([1])
    finally:
        tm.close()

    # Simulated mid-init 'database disk image is malformed' error quarantines DB + WAL/SHM sidecars.
    db_path2 = tmp_path / "malformed_thumbs.db"
    wal_path2 = tmp_path / "malformed_thumbs.db-wal"
    shm_path2 = tmp_path / "malformed_thumbs.db-shm"
    calls = {"count": 0}
    orig_open = ThumbnailManager._open_and_init_db_locked

    def flaky_open(self):
        calls["count"] += 1
        if calls["count"] == 1:
            self.conn = sqlite3.connect(self.db_path, check_same_thread=False)
            wal_path2.write_bytes(b"stale wal")
            shm_path2.write_bytes(b"stale shm")
            raise sqlite3.DatabaseError("database disk image is malformed")
        return orig_open(self)

    with patch.object(ThumbnailManager, "_open_and_init_db_locked", flaky_open):
        tm2 = ThumbnailManager(db_path=str(db_path2))
        try:
            assert calls["count"] == 2
            quarantined2 = sorted(p.name for p in tmp_path.glob("malformed_thumbs.db.corrupt.*"))
            assert len(quarantined2) == 3
            assert any(name.endswith("-wal") for name in quarantined2)
            assert any(name.endswith("-shm") for name in quarantined2)
            tm2.save_thumbnails({2: b"rebuilt"})
            assert "2" in tm2.get_thumbnails([2])
        finally:
            tm2.close()

    # Non-corruption sqlite3.DatabaseError must still propagate instead of wiping data.
    db_path3 = tmp_path / "other_error.db"
    with patch.object(
        ThumbnailManager,
        "_open_and_init_db_locked",
        side_effect=sqlite3.DatabaseError("disk I/O error"),
    ):
        with pytest.raises(sqlite3.DatabaseError, match="disk I/O error"):
            ThumbnailManager(db_path=str(db_path3))


def test_thumbnail_manager_salvages_intact_rows_from_corrupt_backup(tmp_path):
    import sqlite3

    db_path = tmp_path / "local_thumbs.db"
    backup_path = tmp_path / "local_thumbs.db.corrupt.1700000000"

    # Build a valid backup DB with two thumbnails and one folder sync row.
    src_conn = sqlite3.connect(str(backup_path))
    src_conn.execute("CREATE TABLE local_thumbs (file_id INTEGER PRIMARY KEY, thumb_data BLOB, last_accessed_at REAL)")
    src_conn.execute(
        "CREATE TABLE folder_thumbs_sync (folder_id INTEGER PRIMARY KEY, thumbs_db_msg_id INTEGER NOT NULL)"
    )
    src_conn.execute("INSERT INTO local_thumbs VALUES (10, ?, 2460000.0)", (b"thumb_10",))
    src_conn.execute("INSERT INTO local_thumbs VALUES (20, ?, 2460001.0)", (b"thumb_20",))
    src_conn.execute("INSERT INTO folder_thumbs_sync VALUES (7, 4295000007)")
    src_conn.commit()
    src_conn.close()

    # Fresh empty local_thumbs.db beside an unrecovered .corrupt.<ts> backup should salvage and mark .recovered.
    tm = ThumbnailManager(db_path=str(db_path))
    try:
        thumbs = tm.get_thumbnails([10, 20])
        assert set(thumbs.keys()) == {"10", "20"}
        assert tm.get_folder_thumbs_versions([7]) == {7: 4295000007}
        assert not backup_path.exists()
        assert (tmp_path / "local_thumbs.db.corrupt.1700000000.recovered").exists()
    finally:
        tm.close()

    # Second startup must not re-run salvage once backup is marked .recovered.
    with patch.object(ThumbnailManager, "_salvage_from_corrupt_db_locked") as mock_salvage:
        tm_again = ThumbnailManager(db_path=str(db_path))
        try:
            mock_salvage.assert_not_called()
            assert set(tm_again.get_thumbnails([10, 20]).keys()) == {"10", "20"}
        finally:
            tm_again.close()
