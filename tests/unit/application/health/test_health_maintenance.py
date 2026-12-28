"""Unit tests for the independent health maintenance subsystem, leases, Pack GC, and salvage."""

import asyncio
import io
import sqlite3
import time
from unittest.mock import AsyncMock, MagicMock, patch

from PIL import Image
import pytest

from core_app.application.file_system.preview_cache_manager import PreviewCacheManager
from core_app.application.file_system.thumbnail.pack_publisher import ThumbnailPackPublisher
from core_app.application.health import (
    HealthClientLeaseManager,
    HealthMaintenanceService,
    HealthStateStore,
    local_db_repair,
    media_repair_executor,
    pack_gc_executor,
)
from core_app.application.transfer.dispatcher import TransferDispatcher
from core_app.core import logger_config, utils
from core_app.core.shared_state import SharedState
from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository
from core_app.infrastructure.database.main_db.repositories.trash_repository import TrashRepository
from core_app.infrastructure.database.transfer_db.transfer_database import TransferDatabaseConnection


def _webp_bytes(color=(25, 160, 210)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (48, 36), color).save(buf, format="WEBP", quality=75, method=4)
    return buf.getvalue()


def _legacy_thumbs_sqlite(entries: dict[int, bytes]) -> bytes:
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE thumbnails (file_id INTEGER PRIMARY KEY, thumb_data BLOB)")
    for fid, blob in entries.items():
        conn.execute("INSERT INTO thumbnails (file_id, thumb_data) VALUES (?, ?)", (fid, blob))
    conn.commit()
    raw = conn.serialize()
    conn.close()
    return raw


def _make_state(pool=None, main_client=None) -> SharedState:
    state = SharedState(loop=asyncio.get_running_loop())
    state.api_id = 12345
    state.group_id = -100111
    state.telegram_groups = {1: -100111}
    state.current_group_index = 1
    state.current_group_msg_count = 0
    state.client = main_client if main_client is not None else MagicMock(is_connected=lambda: True)
    state.clients_pool = list(pool or [])
    return state


def test_state_store_atomic_persistence_backoff_and_corrupt_reset(tmp_path):
    state_path = tmp_path / "health_state.json"
    store = HealthStateStore(state_path=state_path)
    store.set_cursor("missing_thumb_file_id", 42)
    store.record_transient_failure("thumbnail", "h_t", "timeout", 1000.0)
    assert store.is_item_skipped("thumbnail", "h_t", 1100.0) is True
    assert store.is_item_skipped("thumbnail", "h_t", 1700.0) is False

    store.record_transient_failure("thumbnail", "h_t", "timeout", 1700.0)
    store.record_transient_failure("thumbnail", "h_t", "timeout", 5400.0)
    store.record_transient_failure("thumbnail", "h_t", "timeout", 30000.0)
    assert store.is_item_skipped("thumbnail", "h_t", 999999.0) is True  # quarantined

    store.record_non_media("thumbnail", "h_fake", "plain_text", 1000.0)
    assert store.is_item_skipped("thumbnail", "h_fake", 999999.0) is True
    assert store.is_item_skipped("thumbnail", "h_new_hash", 1000.0) is False
    store.save_atomic()

    reloaded = HealthStateStore(state_path=state_path)
    assert reloaded.get_cursor("missing_thumb_file_id") == 42
    assert reloaded.is_item_skipped("thumbnail", "h_fake", 999999.0) is True

    # Corrupt JSON resets cleanly and quarantines the broken file.
    state_path.write_text("{broken json", encoding="utf-8")
    recovered = HealthStateStore(state_path=state_path)
    assert recovered.get_cursor("missing_thumb_file_id") == 0
    assert any(".corrupt." in p.name for p in tmp_path.iterdir())


@pytest.mark.asyncio
async def test_client_lease_reserves_two_workers_and_dispatcher_excludes_them():
    bot1 = MagicMock(name="bot1", is_connected=lambda: True)
    bot2 = MagicMock(name="bot2", is_connected=lambda: True)
    bot3 = MagicMock(name="bot3", is_connected=lambda: True)
    main = MagicMock(name="main", is_connected=lambda: True)
    state = _make_state(pool=[bot1, bot2, bot3], main_client=main)
    lease = HealthClientLeaseManager(state, max_reserved_workers=2)
    state.health_client_lease = lease

    async with lease.acquire_repair_lease(need_main_account=True, max_workers=2) as clients:
        assert clients == [bot1, bot2, main]
        assert lease.is_client_reserved(bot1) is True
        assert lease.is_client_reserved(bot2) is True
        assert lease.is_client_reserved(main) is True
        assert lease.is_client_reserved(bot3) is False

        failover = TransferDispatcher._select_failover_clients(state, start_index=0)
        assert failover == [bot3]

    assert lease.has_active_reservations() is False
    after = TransferDispatcher._select_failover_clients(state, start_index=0)
    assert len(after) == 3


@pytest.mark.asyncio
async def test_pack_gc_empty_delete_and_compaction_sync_before_delete(in_memory_db, tmp_path):
    main_db = in_memory_db.main_db
    state = _make_state()
    state.metadata_manager = MagicMock()
    events = []

    async def _sync_db(*_args, **_kwargs):
        events.append("cloud_sync")
        return True

    state.metadata_manager.sync_db_to_cloud = AsyncMock(side_effect=_sync_db)
    preview_cache = PreviewCacheManager(db_path=str(tmp_path / "gc_previews.db"), min_free_disk_bytes=0)
    publisher = ThumbnailPackPublisher(main_db, preview_cache, state)
    file_repo = FileRepository(main_db)
    trash_repo = TrashRepository(main_db)

    try:
        # Pack A: 1 file -> deleted -> 0% live (immediate empty delete, zero download).
        fid_a, map_a = file_repo.add_file(1, "a.jpg", 1.0, file_hash="ha", size=100, has_thumb=True)
        # Pack B: 3 files, delete 2 -> >50% dead (compacted, cloud sync BEFORE old delete).
        fid_b1, _ = file_repo.add_file(1, "b1.jpg", 1.0, file_hash="hb1", size=100, has_thumb=True)
        fid_b2, map_b2 = file_repo.add_file(1, "b2.jpg", 1.0, file_hash="hb2", size=100, has_thumb=True)
        fid_b3, map_b3 = file_repo.add_file(1, "b3.jpg", 1.0, file_hash="hb3", size=100, has_thumb=True)
        # Pack C: 2 files, delete 0 -> 0% dead (untouched).
        fid_c1, _ = file_repo.add_file(1, "c1.jpg", 1.0, file_hash="hc1", size=100, has_thumb=True)

        blob = _webp_bytes()
        pack_a = utils.encode_global_msg_id(1, 501)
        pack_b = utils.encode_global_msg_id(1, 502)
        pack_c = utils.encode_global_msg_id(1, 503)
        file_repo.register_thumb_pack(pack_a, "hash_a", 1, len(blob) + 28, {fid_a: (28, len(blob))})
        file_repo.register_thumb_pack(
            pack_b,
            "hash_b",
            3,
            3 * len(blob) + 60,
            {fid_b1: (60, len(blob)), fid_b2: (60 + len(blob), len(blob)), fid_b3: (60 + 2 * len(blob), len(blob))},
        )
        file_repo.register_thumb_pack(pack_c, "hash_c", 1, len(blob) + 28, {fid_c1: (28, len(blob))})
        preview_cache.put_thumbnails_batch({fid_a: blob, fid_b1: blob, fid_b2: blob, fid_b3: blob, fid_c1: blob})

        res_a = trash_repo.remove_file(map_a)
        assert res_a["affected_thumb_pack_ids"] == [pack_a]
        assert pack_a not in res_a["msg_ids_to_delete"]
        trash_repo.remove_file(map_b2)
        trash_repo.remove_file(map_b3)

        async def _fake_delete(_client, _gid, raw_ids):
            events.append(("delete", list(raw_ids)))
            return len(raw_ids)

        with (
            patch(
                "core_app.infrastructure.telegram.telegram_comms.upload_data_as_file",
                new=AsyncMock(return_value=[(1, 900)]),
            ),
            patch(
                "core_app.infrastructure.telegram.telegram_comms.check_and_rotate_group_if_needed",
                new=AsyncMock(),
            ),
            patch(
                "core_app.infrastructure.telegram.telegram_comms.delete_messages_batched",
                new=AsyncMock(side_effect=_fake_delete),
            ),
        ):
            stats = await pack_gc_executor.compact_or_delete_packs(
                main_db,
                preview_cache,
                publisher,
                state,
                [state.client],
                [pack_a, pack_b, pack_c],
                logger_config.get_health_logger(),
            )

        assert stats["deleted_empty"] == 1
        assert stats["compacted"] == 1
        assert stats["skipped"] == 1
        # Verify cloud_sync happened strictly before deleting compacted pack 502.
        sync_idx = events.index("cloud_sync")
        del_b_idx = next(i for i, e in enumerate(events) if isinstance(e, tuple) and 502 in e[1])
        assert sync_idx < del_b_idx

        remaining = file_repo.get_thumb_pack_info([pack_a, pack_b, pack_c, utils.encode_global_msg_id(1, 900)])
        assert pack_a not in remaining
        assert pack_b not in remaining
        assert pack_c in remaining
        assert utils.encode_global_msg_id(1, 900) in remaining
    finally:
        preview_cache.close()


@pytest.mark.asyncio
async def test_legacy_folder_thumbs_migration_and_cleanup(in_memory_db, tmp_path):
    main_db = in_memory_db.main_db
    state = _make_state()
    call_order: list[str] = []

    async def _fake_sync(*_args, **_kwargs):
        call_order.append("sync")
        return True

    state.metadata_manager = MagicMock()
    state.metadata_manager.sync_db_to_cloud = AsyncMock(side_effect=_fake_sync)
    preview_cache = PreviewCacheManager(db_path=str(tmp_path / "mig_previews.db"), min_free_disk_bytes=0)
    publisher = ThumbnailPackPublisher(main_db, preview_cache, state)
    file_repo = FileRepository(main_db)
    legacy_pkg_msg_id = utils.encode_global_msg_id(1, 300)

    try:
        fid, map_id = file_repo.add_file(1, "old.jpg", 1.0, file_hash="h_old", size=500, has_thumb=True)
        with main_db.transaction() as conn:
            conn.execute(
                "UPDATE folders SET thumbs_db_msg_id = ?, thumbs_db_hash = 'lhash' WHERE id = 1",
                (legacy_pkg_msg_id,),
            )

        buf = io.BytesIO()
        Image.new("RGB", (32, 32), (255, 0, 0)).save(buf, format="JPEG", quality=80)
        legacy_sqlite_bytes = _legacy_thumbs_sqlite({fid: buf.getvalue()})

        async def _fake_delete(client, group_id, msg_ids):
            call_order.append("delete")
            return len(msg_ids)

        with (
            patch(
                "core_app.infrastructure.telegram.telegram_comms.download_data_as_bytes",
                new=AsyncMock(return_value=legacy_sqlite_bytes),
            ),
            patch(
                "core_app.infrastructure.telegram.telegram_comms.upload_data_as_file",
                new=AsyncMock(return_value=[(1, 888)]),
            ),
            patch(
                "core_app.infrastructure.telegram.telegram_comms.check_and_rotate_group_if_needed",
                new=AsyncMock(),
            ),
            patch(
                "core_app.infrastructure.telegram.telegram_comms.delete_messages_batched",
                new=AsyncMock(side_effect=_fake_delete),
            ) as mock_del,
        ):
            stats = await media_repair_executor.migrate_legacy_folder_thumbs_batch(
                main_db,
                preview_cache,
                publisher,
                state,
                [state.client],
                [{"file_id": fid, "map_id": map_id, "folder_id": 1, "hash": "h_old", "thumb_src_folder_id": None}],
                HealthStateStore(tmp_path / "hs.json"),
                logger_config.get_health_logger(),
            )

        assert stats["migrated"] == 1
        assert stats["cleaned_folders"] == 1
        assert call_order == ["sync", "delete"]
        mock_del.assert_awaited_once_with(state.client, -100111, [300])
        cached = preview_cache.get_thumbnail_bytes(fid)
        assert cached is not None and cached[:4] == b"RIFF" and cached[8:12] == b"WEBP"

        # If cloud DB sync fails, old legacy folder thumbs message must NOT be deleted.
        fid2, map_id2 = file_repo.add_file(1, "old2.jpg", 1.0, file_hash="h_old2", size=500, has_thumb=True)
        legacy_pkg_msg_id2 = utils.encode_global_msg_id(1, 301)
        with main_db.transaction() as conn:
            conn.execute(
                "UPDATE folders SET thumbs_db_msg_id = ?, thumbs_db_hash = 'lhash2' WHERE id = 1",
                (legacy_pkg_msg_id2,),
            )
        state.metadata_manager.sync_db_to_cloud = AsyncMock(return_value=False)
        legacy_sqlite_bytes2 = _legacy_thumbs_sqlite({fid2: buf.getvalue()})
        with (
            patch(
                "core_app.infrastructure.telegram.telegram_comms.download_data_as_bytes",
                new=AsyncMock(return_value=legacy_sqlite_bytes2),
            ),
            patch(
                "core_app.infrastructure.telegram.telegram_comms.upload_data_as_file",
                new=AsyncMock(return_value=[(1, 889)]),
            ),
            patch(
                "core_app.infrastructure.telegram.telegram_comms.check_and_rotate_group_if_needed",
                new=AsyncMock(),
            ),
            patch(
                "core_app.infrastructure.telegram.telegram_comms.delete_messages_batched",
                new=AsyncMock(return_value=1),
            ) as mock_del_unsynced,
        ):
            stats2 = await media_repair_executor.migrate_legacy_folder_thumbs_batch(
                main_db,
                preview_cache,
                publisher,
                state,
                [state.client],
                [{"file_id": fid2, "map_id": map_id2, "folder_id": 1, "hash": "h_old2", "thumb_src_folder_id": None}],
                HealthStateStore(tmp_path / "hs2.json"),
                logger_config.get_health_logger(),
            )
        assert stats2["migrated"] == 1
        assert stats2["cleaned_folders"] == 0
        mock_del_unsynced.assert_not_awaited()
    finally:
        preview_cache.close()


@pytest.mark.asyncio
async def test_disguised_extension_marked_non_media_without_retry(in_memory_db, tmp_path):
    main_db = in_memory_db.main_db
    state = _make_state()
    state.metadata_manager = MagicMock()
    state.metadata_manager.get_file_chunks = AsyncMock(return_value=[(1, utils.encode_global_msg_id(1, 70), "h_fake")])
    preview_cache = PreviewCacheManager(db_path=str(tmp_path / "nm_previews.db"), min_free_disk_bytes=0)
    publisher = ThumbnailPackPublisher(main_db, preview_cache, state)
    store = HealthStateStore(tmp_path / "nm_state.json")
    file_repo = FileRepository(main_db)

    try:
        fid, map_id = file_repo.add_file(1, "fake.jpg", 1.0, file_hash="h_fake", size=32, has_thumb=False)
        row = {"file_id": fid, "map_id": map_id, "folder_id": 1, "name": "fake.jpg", "size": 32, "hash": "h_fake"}
        with patch(
            "core_app.infrastructure.telegram.telegram_comms.download_data_as_bytes",
            new=AsyncMock(return_value=b"this is actually plain text"),
        ):
            first = await media_repair_executor.repair_missing_thumbnails_batch(
                main_db,
                preview_cache,
                publisher,
                None,
                None,
                state,
                [state.client],
                [row],
                store,
                logger_config.get_health_logger(),
            )
            second = await media_repair_executor.repair_missing_thumbnails_batch(
                main_db,
                preview_cache,
                publisher,
                None,
                None,
                state,
                [state.client],
                [row],
                store,
                logger_config.get_health_logger(),
            )
        assert first["non_media"] == 1
        assert second["skipped"] == 1
        assert store.is_item_skipped("thumbnail", "h_fake", time.time() + 999999) is True
    finally:
        preview_cache.close()


@pytest.mark.asyncio
async def test_reactive_repair_single_flight_deduplication(in_memory_db, tmp_path):
    state = _make_state()
    preview_cache = PreviewCacheManager(db_path=str(tmp_path / "sf_previews.db"), min_free_disk_bytes=0)
    publisher = ThumbnailPackPublisher(in_memory_db.main_db, preview_cache, state)
    store = HealthStateStore(tmp_path / "sf_state.json")
    svc = HealthMaintenanceService(
        state, in_memory_db.main_db, preview_cache, None, None, publisher, None, None, None, state_store=store
    )
    calls = 0

    async def _slow_exec(kind, target_id, reason):
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.05)
        return {"success": True, "kind": kind, "target": target_id, "reason": reason}

    svc._execute_reactive_repair = _slow_exec  # type: ignore[method-assign]
    svc.start()
    try:
        r1, r2 = await asyncio.gather(
            svc.request_reactive_repair("thumbnail", 123, reason="a"),
            svc.request_reactive_repair("thumbnail", 123, reason="b"),
        )
        assert r1["success"] is True and r2["success"] is True
        assert calls == 1
    finally:
        await svc.stop()
        preview_cache.close()


def test_transfer_db_quarantine_and_salvage_fk_safe(tmp_path):
    db_path = tmp_path / "transfer_history.db"
    tdb = TransferDatabaseConnection(str(db_path))
    with tdb.locked_connection() as conn:
        conn.execute(
            "INSERT INTO main_tasks (task_id, type, status, created_at, updated_at) VALUES ('t1', 'upload', 'transferring', 1.0, 1.0)"
        )
        conn.execute(
            "INSERT INTO sub_tasks (sub_task_id, main_task_id, status, local_path) VALUES ('s1', 't1', 'queued', 'a.bin')"
        )
        conn.execute(
            "INSERT INTO task_progress (sub_task_id, part_num, message_id, part_hash) VALUES ('s1', 1, 10, 'p1')"
        )
        conn.execute(
            "INSERT INTO task_thumbnails (task_id, target_folder_id, file_id, thumbnail_blob) VALUES ('t1', 1, 9, X'0102')"
        )
        conn.commit()

    assert tdb.quick_check()[0] is True
    stats = tdb.quarantine_and_salvage()
    assert stats["main_tasks_salvaged"] == 1
    assert stats["sub_tasks_salvaged"] == 1
    assert stats["task_progress_salvaged"] == 1
    assert stats["task_thumbnails_salvaged"] == 1

    with tdb.locked_connection() as conn:
        m_status = conn.execute("SELECT status FROM main_tasks WHERE task_id = 't1'").fetchone()[0]
        s_status = conn.execute("SELECT status FROM sub_tasks WHERE sub_task_id = 's1'").fetchone()[0]
    assert m_status == "paused"
    assert s_status == "paused"
    TransferDatabaseConnection.close_all()


def test_health_logger_isolated_from_main_log_cleanup(tmp_path, monkeypatch):
    monkeypatch.setattr(logger_config, "LOG_DIR", str(tmp_path))
    logger_config.reset_health_logger()
    try:
        hlog = logger_config.get_health_logger()
        hlog.info('{"event":"test_entry"}')
        health_file = tmp_path / logger_config.HEALTH_LOG_FILENAME
        assert health_file.is_file()
        assert "test_entry" in health_file.read_text(encoding="utf-8")

        # Create 6 old main logs and ensure setup_logging cleanup does not touch health.json.log.
        for i in range(6):
            (tmp_path / f"tdrive_2026010{i}_000000.json.log").write_text("old", encoding="utf-8")
        logger_config.setup_logging()
        assert health_file.is_file()
    finally:
        logger_config.reset_health_logger()


@pytest.mark.asyncio
async def test_legacy_folder_thumbs_missing_entry_collects_fallback_rows(in_memory_db, tmp_path):
    main_db = in_memory_db.main_db
    state = _make_state()
    preview_cache = PreviewCacheManager(db_path=str(tmp_path / "fb_previews.db"), min_free_disk_bytes=0)
    publisher = ThumbnailPackPublisher(main_db, preview_cache, state)
    file_repo = FileRepository(main_db)

    try:
        fid, map_id = file_repo.add_file(1, "broken_legacy.jpg", 1.0, file_hash="h_bl", size=500, has_thumb=True)
        fallback_rows: list[dict] = []
        row = {"file_id": fid, "map_id": map_id, "folder_id": 1, "hash": "h_bl", "thumb_src_folder_id": None}
        stats = await media_repair_executor.migrate_legacy_folder_thumbs_batch(
            main_db,
            preview_cache,
            publisher,
            state,
            [state.client],
            [row],
            HealthStateStore(tmp_path / "hs_fb.json"),
            logger_config.get_health_logger(),
            fallback_rows=fallback_rows,
        )
        assert stats["migrated"] == 0
        assert stats["failed"] == 0
        assert [r["file_id"] for r in fallback_rows] == [fid]
    finally:
        preview_cache.close()


@pytest.mark.asyncio
async def test_pack_gc_requeues_overflow_compaction_candidates(in_memory_db, tmp_path):
    main_db = in_memory_db.main_db
    state = _make_state()
    state.metadata_manager = MagicMock()
    state.metadata_manager.sync_db_to_cloud = AsyncMock(return_value=True)
    preview_cache = PreviewCacheManager(db_path=str(tmp_path / "gc_ov_previews.db"), min_free_disk_bytes=0)
    publisher = ThumbnailPackPublisher(main_db, preview_cache, state)
    file_repo = FileRepository(main_db)

    try:
        pack_ids: list[int] = []
        for idx in range(3):
            fid, _ = file_repo.add_file(1, f"p{idx}.jpg", 1.0, file_hash=f"hp{idx}", size=500, has_thumb=True)
            msg_id = utils.encode_global_msg_id(1, 700 + idx)
            file_repo.register_thumb_pack(msg_id, f"hash_{idx}", 10, 10000, {fid: (12, 100)})
            preview_cache.put_thumbnail(fid, _webp_bytes((idx * 40, 100, 150)))
            pack_ids.append(msg_id)

        deferred: list[int] = []
        with (
            patch(
                "core_app.infrastructure.telegram.telegram_comms.upload_data_as_file",
                new=AsyncMock(return_value=[(1, 950)]),
            ),
            patch(
                "core_app.infrastructure.telegram.telegram_comms.check_and_rotate_group_if_needed",
                new=AsyncMock(),
            ),
            patch(
                "core_app.infrastructure.telegram.telegram_comms.delete_messages_batched",
                new=AsyncMock(return_value=2),
            ),
        ):
            stats = await pack_gc_executor.compact_or_delete_packs(
                main_db,
                preview_cache,
                publisher,
                state,
                [state.client],
                pack_ids,
                logger_config.get_health_logger(),
                max_compactions=2,
                deferred_pack_ids=deferred,
            )
        assert stats["compacted"] == 2
        assert deferred == [pack_ids[2]]
    finally:
        preview_cache.close()


@pytest.mark.asyncio
async def test_pack_publisher_flush_buffer_reschedules_on_pending_failure(in_memory_db, tmp_path):
    main_db = in_memory_db.main_db
    state = _make_state()
    preview_cache = PreviewCacheManager(db_path=str(tmp_path / "buf_previews.db"), min_free_disk_bytes=0)
    publisher = ThumbnailPackPublisher(main_db, preview_cache, state)
    webp = _webp_bytes((20, 40, 60))

    try:
        with patch(
            "core_app.infrastructure.telegram.telegram_comms.upload_data_as_file",
            new=AsyncMock(side_effect=ConnectionError("offline")),
        ):
            await publisher.enqueue_buffered_thumbnail(42, webp, flush_delay_sec=60.0)
            persisted = await publisher.flush_buffer(state.client, retry_delay_sec=60.0)
            assert persisted == {}
            assert publisher._flush_timer is not None and not publisher._flush_timer.done()
            assert 42 in publisher._buffer

        publisher.stop()
        assert publisher._flush_timer is None
        with patch(
            "core_app.infrastructure.telegram.telegram_comms.upload_data_as_file",
            new=AsyncMock(side_effect=ConnectionError("offline")),
        ):
            await publisher.flush_buffer(state.client, retry_delay_sec=60.0)
            assert publisher._flush_timer is None
    finally:
        publisher.stop()
        preview_cache.close()


def test_transfer_db_locked_connection_refreshes_stale_instance(tmp_path):
    db_path = tmp_path / "shared_transfer.db"
    tdb1 = TransferDatabaseConnection(str(db_path))
    tdb2 = TransferDatabaseConnection(str(db_path))
    old_conn = tdb2._conn

    tdb1.quarantine_and_salvage()
    with tdb2.locked_connection() as conn:
        assert conn is not old_conn
        assert conn is tdb1._conn
        assert conn.execute("SELECT 1").fetchone()[0] == 1
    TransferDatabaseConnection.close_all()


@pytest.mark.asyncio
async def test_preview_service_schedules_repair_on_missing_pack_metadata():
    from core_app.application.file_system.preview_service import PreviewService

    svc = PreviewService.__new__(PreviewService)
    svc.shared_state = _make_state()
    svc.preview_cache = None
    svc.thumb_manager = MagicMock()
    svc.pack_publisher = None
    svc.health_service = MagicMock()
    svc.health_service.request_reactive_repair = AsyncMock(return_value={"success": True})

    port = MagicMock()
    port.get_thumb_packs = MagicMock(return_value=[])
    svc._metadata_port = port

    missing_mid = utils.encode_global_msg_id(1, 555)
    hydrated = await svc._download_missing_thumb_packs(
        [{"file_id": 10, "thumb_pack_msg_id": missing_mid}],
        {10},
    )
    assert hydrated == set()
    await asyncio.sleep(0)
    svc.health_service.request_reactive_repair.assert_awaited_once_with(
        "thumb_pack", missing_mid, reason="pack_metadata_missing"
    )


@pytest.mark.asyncio
async def test_preview_service_validates_pack_off_event_loop_and_repairs_missing_entry():
    """Pack decode+validation runs off the loop and missing/corrupt entries trigger thumbnail repair."""
    import io
    import threading
    from unittest.mock import call

    from PIL import Image

    from core_app.application.file_system.preview_service import PreviewService
    from core_app.application.file_system.thumbnail import pack_codec

    svc = PreviewService.__new__(PreviewService)
    svc.shared_state = _make_state()
    svc.preview_cache = MagicMock()
    svc.preview_cache.put_thumbnails_batch = MagicMock(return_value=1)
    svc.thumb_manager = MagicMock()
    svc.pack_publisher = None
    svc.health_service = MagicMock()
    svc.health_service.request_reactive_repair = AsyncMock(return_value={"success": True})

    buf = io.BytesIO()
    Image.new("RGB", (16, 16), (20, 120, 200)).save(buf, format="WEBP", quality=75)
    valid_webp = buf.getvalue()
    built = pack_codec.encode_pack({10: valid_webp, 11: b"corrupt-not-webp"})

    pack_mid = utils.encode_global_msg_id(1, 556)
    port = MagicMock()
    port.get_thumb_packs = MagicMock(return_value=[{"msg_id": pack_mid, "pack_hash": built.pack_hash}])
    port.ensure_client_connected = AsyncMock(return_value=svc.shared_state.client)
    port.download_data_as_bytes = AsyncMock(return_value=built.payload)
    svc._metadata_port = port

    loop_thread_id = threading.get_ident()
    validator_threads: list[int] = []
    orig_validate = pack_codec.validate_thumbnail_bytes

    def _spy_validate(blob):
        validator_threads.append(threading.get_ident())
        return orig_validate(blob)

    with patch.object(pack_codec, "validate_thumbnail_bytes", side_effect=_spy_validate):
        hydrated = await svc._download_missing_thumb_packs(
            [
                {"file_id": 10, "thumb_pack_msg_id": pack_mid},
                {"file_id": 11, "thumb_pack_msg_id": pack_mid},
                {"file_id": 12, "thumb_pack_msg_id": pack_mid},
            ],
            {10, 11, 12},
        )
    await asyncio.sleep(0)

    assert hydrated == {10}
    assert validator_threads
    assert all(tid != loop_thread_id for tid in validator_threads)
    svc.preview_cache.put_thumbnails_batch.assert_called_once_with({10: valid_webp}, pack_msg_id=pack_mid)
    svc.health_service.request_reactive_repair.assert_has_awaits(
        [
            call("thumbnail", 11, reason="missing_entry_in_valid_pack"),
            call("thumbnail", 12, reason="missing_entry_in_valid_pack"),
        ],
        any_order=False,
    )


@pytest.mark.asyncio
async def test_pack_gc_empty_pack_defers_when_cloud_sync_fails(in_memory_db, tmp_path):
    main_db = in_memory_db.main_db
    state = _make_state()
    state.metadata_manager = MagicMock()
    state.metadata_manager.sync_db_to_cloud = AsyncMock(return_value=False)
    preview_cache = PreviewCacheManager(db_path=str(tmp_path / "gc_emp_previews.db"), min_free_disk_bytes=0)
    publisher = ThumbnailPackPublisher(main_db, preview_cache, state)
    file_repo = FileRepository(main_db)

    try:
        pack_empty = utils.encode_global_msg_id(1, 610)
        file_repo.register_thumb_pack(pack_empty, "he", 1, 100, {})
        deferred: list[int] = []
        with patch(
            "core_app.infrastructure.telegram.telegram_comms.delete_messages_batched",
            new=AsyncMock(return_value=1),
        ) as mock_del:
            stats = await pack_gc_executor.compact_or_delete_packs(
                main_db,
                preview_cache,
                publisher,
                state,
                [state.client],
                [pack_empty],
                logger_config.get_health_logger(),
                deferred_pack_ids=deferred,
            )
        assert stats["deleted_empty"] == 0
        assert stats["failed"] == 1
        assert deferred == [pack_empty]
        mock_del.assert_not_awaited()
        assert pack_empty in file_repo.get_thumb_pack_info([pack_empty])
    finally:
        preview_cache.close()


@pytest.mark.asyncio
async def test_video_preview_defers_old_msg_delete_until_cloud_sync(in_memory_db, tmp_path):
    main_db = in_memory_db.main_db
    state = _make_state()
    state.metadata_manager = MagicMock()
    state.metadata_manager.sync_db_to_cloud = AsyncMock(return_value=False)
    preview_cache = PreviewCacheManager(db_path=str(tmp_path / "vp_previews.db"), min_free_disk_bytes=0)
    publisher = ThumbnailPackPublisher(main_db, preview_cache, state)
    store = HealthStateStore(tmp_path / "vp_state.json")
    file_repo = FileRepository(main_db)
    old_preview_id = utils.encode_global_msg_id(1, 411)
    video_player = MagicMock(runner=object(), port=12345, get_stream_url=lambda _mid: "http://127.0.0.1:12345/stream/1")
    webp = _webp_bytes((10, 20, 30))

    try:
        fid, map_id = file_repo.add_file(
            1, "clip.mp4", 1.0, file_hash="h_vp", size=4096, preview_msg_id=old_preview_id, preview_ver=1
        )
        row = {
            "file_id": fid,
            "map_id": map_id,
            "folder_id": 1,
            "name": "clip.mp4",
            "size": 4096,
            "hash": "h_vp",
            "forward_key": None,
            "preview_msg_id": old_preview_id,
            "preview_ver": 1,
        }
        with (
            patch(
                "core_app.application.file_system.thumbnail.video_generator.VideoThumbnailGenerator.generate_with_preview",
                return_value=(webp, webp),
            ),
            patch(
                "core_app.infrastructure.telegram.telegram_comms.upload_data_as_file",
                new=AsyncMock(return_value=[(1, 912)]),
            ),
            patch(
                "core_app.infrastructure.telegram.telegram_comms.check_and_rotate_group_if_needed",
                new=AsyncMock(),
            ),
            patch(
                "core_app.infrastructure.telegram.telegram_comms.delete_messages_batched",
                new=AsyncMock(return_value=1),
            ) as mock_del,
        ):
            stats = await media_repair_executor.repair_video_previews_batch(
                main_db,
                preview_cache,
                publisher,
                None,
                video_player,
                state,
                [state.client],
                [row],
                store,
                logger_config.get_health_logger(),
            )
            assert stats["repaired"] == 1
            mock_del.assert_not_awaited()
            assert store.get_pending_deferred_msg_deletes() == [old_preview_id]

            # Once cloud sync succeeds, flush_pending_deferred_msg_deletes deletes and clears it.
            state.metadata_manager.sync_db_to_cloud = AsyncMock(return_value=True)
            flushed = await pack_gc_executor.flush_pending_deferred_msg_deletes(
                state, [state.client], store, logger_config.get_health_logger()
            )
            assert flushed == 1
            mock_del.assert_awaited_once_with(state.client, -100111, [411])
            assert store.get_pending_deferred_msg_deletes() == []
    finally:
        preview_cache.close()


@pytest.mark.asyncio
async def test_legacy_migration_persists_deferred_delete_on_sync_failure(in_memory_db, tmp_path):
    main_db = in_memory_db.main_db
    state = _make_state()
    state.metadata_manager = MagicMock()
    state.metadata_manager.sync_db_to_cloud = AsyncMock(return_value=False)
    preview_cache = PreviewCacheManager(db_path=str(tmp_path / "ld_previews.db"), min_free_disk_bytes=0)
    publisher = ThumbnailPackPublisher(main_db, preview_cache, state)
    store = HealthStateStore(tmp_path / "ld_state.json")
    file_repo = FileRepository(main_db)
    legacy_pkg_msg_id = utils.encode_global_msg_id(1, 333)

    try:
        fid, map_id = file_repo.add_file(1, "old_sync.jpg", 1.0, file_hash="h_os", size=500, has_thumb=True)
        with main_db.transaction() as conn:
            conn.execute(
                "UPDATE folders SET thumbs_db_msg_id = ?, thumbs_db_hash = 'lhash' WHERE id = 1",
                (legacy_pkg_msg_id,),
            )
        preview_cache.put_thumbnail(fid, _webp_bytes((90, 90, 90)))
        with (
            patch(
                "core_app.infrastructure.telegram.telegram_comms.upload_data_as_file",
                new=AsyncMock(return_value=[(1, 933)]),
            ),
            patch(
                "core_app.infrastructure.telegram.telegram_comms.check_and_rotate_group_if_needed",
                new=AsyncMock(),
            ),
            patch(
                "core_app.infrastructure.telegram.telegram_comms.delete_messages_batched",
                new=AsyncMock(return_value=1),
            ) as mock_del,
        ):
            stats = await media_repair_executor.migrate_legacy_folder_thumbs_batch(
                main_db,
                preview_cache,
                publisher,
                state,
                [state.client],
                [{"file_id": fid, "map_id": map_id, "folder_id": 1, "hash": "h_os", "thumb_src_folder_id": None}],
                store,
                logger_config.get_health_logger(),
            )
        assert stats["migrated"] == 1
        assert stats["cleaned_folders"] == 0
        mock_del.assert_not_awaited()
        assert store.get_pending_deferred_msg_deletes() == [legacy_pkg_msg_id]
    finally:
        preview_cache.close()


@pytest.mark.asyncio
async def test_flush_buffer_preserves_mid_upload_overwrite_and_syncs_on_stop(in_memory_db, tmp_path):
    main_db = in_memory_db.main_db
    state = _make_state()
    state.metadata_manager = MagicMock()
    state.metadata_manager.sync_db_to_cloud = AsyncMock(return_value=True)
    preview_cache = PreviewCacheManager(db_path=str(tmp_path / "ov_previews.db"), min_free_disk_bytes=0)
    publisher = ThumbnailPackPublisher(main_db, preview_cache, state)
    webp_v1 = _webp_bytes((10, 10, 10))
    webp_v2 = _webp_bytes((220, 220, 220))
    upload_started = asyncio.Event()
    allow_upload_finish = asyncio.Event()

    async def _slow_upload(*_args, **_kwargs):
        upload_started.set()
        await allow_upload_finish.wait()
        return [(1, 801)]

    try:
        await publisher.enqueue_buffered_thumbnail(77, webp_v1, flush_delay_sec=60.0)
        with (
            patch("core_app.infrastructure.telegram.telegram_comms.upload_data_as_file", side_effect=_slow_upload),
            patch("core_app.infrastructure.telegram.telegram_comms.check_and_rotate_group_if_needed", new=AsyncMock()),
        ):
            flush_task = asyncio.create_task(publisher.flush_buffer(state.client, retry_delay_sec=60.0))
            await upload_started.wait()
            # Overwrite same file_id while v1 upload is in flight.
            await publisher.enqueue_buffered_thumbnail(77, webp_v2, flush_delay_sec=60.0)
            allow_upload_finish.set()
            await flush_task

        assert publisher._buffer.get(77) == webp_v2

        # Stopping HealthMaintenanceService flushes remaining buffer with sync_cloud_db=True.
        store = HealthStateStore(tmp_path / "stop_state.json")
        svc = HealthMaintenanceService(
            state, main_db, preview_cache, None, None, publisher, state.metadata_manager, None, None, state_store=store
        )
        svc.start()
        with (
            patch(
                "core_app.infrastructure.telegram.telegram_comms.upload_data_as_file",
                new=AsyncMock(return_value=[(1, 802)]),
            ),
            patch("core_app.infrastructure.telegram.telegram_comms.check_and_rotate_group_if_needed", new=AsyncMock()),
        ):
            await svc.stop()
        assert 77 not in publisher._buffer
        state.metadata_manager.sync_db_to_cloud.assert_awaited_once()
    finally:
        publisher.stop()
        preview_cache.close()


@pytest.mark.asyncio
async def test_l2_slice_avoids_double_video_stream_and_skip_starvation(in_memory_db, tmp_path):
    main_db = in_memory_db.main_db
    state = _make_state()
    preview_cache = PreviewCacheManager(db_path=str(tmp_path / "l2_previews.db"), min_free_disk_bytes=0)
    publisher = ThumbnailPackPublisher(main_db, preview_cache, state)
    store = HealthStateStore(tmp_path / "l2_state.json")
    file_repo = FileRepository(main_db)
    video_player = MagicMock(runner=object(), port=12345)

    try:
        # 52 quarantined images should NOT starve image #53 in the same priority folder.
        now = time.time()
        for i in range(52):
            fid, _ = file_repo.add_file(1, f"bad_{i}.jpg", 1.0, file_hash=f"h_bad_{i}", size=500, has_thumb=False)
            store.record_non_media("thumbnail", f"h_bad_{i}", "fake", now)
        good_img_id, _ = file_repo.add_file(1, "good.jpg", 1.0, file_hash="h_good", size=500, has_thumb=False)
        # Video missing both cover and preview should ONLY run in Step 3, not Step 2.
        vid_id, _ = file_repo.add_file(1, "movie.mp4", 1.0, file_hash="h_vid", size=5000, has_thumb=False)
        # Non-media archive must be filtered out by SQL.
        file_repo.add_file(1, "archive.zip", 1.0, file_hash="h_zip", size=5000, has_thumb=False)

        svc = HealthMaintenanceService(
            state, main_db, preview_cache, None, None, publisher, None, None, video_player, state_store=store
        )
        seen_thumb_ids: list[int] = []
        seen_video_ids: list[int] = []

        async def _fake_repair_thumbs(*args, **_kwargs):
            seen_thumb_ids.extend(int(r["file_id"]) for r in args[7])
            return {"repaired": len(args[7]), "non_media": 0, "failed": 0, "skipped": 0}

        async def _fake_repair_videos(*args, **_kwargs):
            seen_video_ids.extend(int(r["file_id"]) for r in args[7])
            return {"repaired": len(args[7]), "non_media": 0, "failed": 0, "skipped": 0}

        with (
            patch.object(media_repair_executor, "repair_missing_thumbnails_batch", side_effect=_fake_repair_thumbs),
            patch.object(media_repair_executor, "repair_video_previews_batch", side_effect=_fake_repair_videos),
        ):
            await svc._run_l2_media_slice(folder_id=1)

        assert seen_thumb_ids == [good_img_id]
        assert seen_video_ids == [vid_id]
    finally:
        preview_cache.close()


@pytest.mark.asyncio
async def test_client_lease_reserve_floor_and_stream_buffer_routing():
    from core_app.application.preview.buffer import StreamBuffer

    bot1 = MagicMock(name="bot1", is_connected=lambda: True)
    bot2 = MagicMock(name="bot2", is_connected=lambda: True)
    main = MagicMock(name="main", is_connected=lambda: True)

    # 2 bots: leaves bot2 unreserved for normal transfers while health leases bot1 + main.
    state2 = _make_state(pool=[bot1, bot2], main_client=main)
    lease2 = HealthClientLeaseManager(state2, max_reserved_workers=2)
    state2.health_client_lease = lease2
    async with lease2.acquire_repair_lease(need_main_account=True, max_workers=2) as clients2:
        assert clients2 == [bot1, main]
        assert lease2.is_client_reserved(bot1) is True
        assert lease2.is_client_reserved(bot2) is False
        assert TransferDispatcher._select_failover_clients(state2, start_index=0) == [bot2]
        buf = StreamBuffer(state2)
        assert buf._select_stream_clients(use_health_lease=True) == [bot1, main]
        assert buf._select_stream_clients(use_health_lease=False)[0] is bot2

    # 1 bot: reserves bot1 only, leaving main unreserved for normal transfers.
    state1 = _make_state(pool=[bot1], main_client=main)
    lease1 = HealthClientLeaseManager(state1, max_reserved_workers=2)
    async with lease1.acquire_repair_lease(need_main_account=True, max_workers=2) as clients1:
        assert clients1 == [bot1, main]
        assert lease1.is_client_reserved(bot1) is True
        assert lease1.is_client_reserved(main) is False

    # 0 bots: yields main without exclusively locking it.
    state0 = _make_state(pool=[], main_client=main)
    lease0 = HealthClientLeaseManager(state0, max_reserved_workers=2)
    async with lease0.acquire_repair_lease(need_main_account=True, max_workers=2) as clients0:
        assert clients0 == [main]
        assert lease0.has_active_reservations() is False


def test_queue_dedup_and_coalesced_l2_folder(in_memory_db, tmp_path):
    state = SharedState()
    store = HealthStateStore(tmp_path / "dedup_state.json")
    svc = HealthMaintenanceService(
        state, in_memory_db.main_db, None, None, None, None, None, None, None, state_store=store
    )
    svc._enqueue(1, "pack_gc")
    svc._enqueue(1, "pack_gc")
    svc._enqueue(2, "l1_local_dbs")
    svc._enqueue(2, "l1_local_dbs")
    svc._enqueue(3, "l2_folder", 10)
    svc._enqueue(3, "l2_folder", 20)
    assert len(svc._queue) == 3
    assert svc._pending_priority_folder_id == 20


@pytest.mark.asyncio
async def test_prune_orphan_health_issues(in_memory_db, tmp_path):
    main_db = in_memory_db.main_db
    file_repo = FileRepository(main_db)
    store = HealthStateStore(tmp_path / "prune_state.json")
    now = time.time()
    store.record_non_media("thumbnail", "h_deleted", "fake", now)
    store.record_non_media("thumbnail", "h_live", "fake", now)

    # Empty DB must never wipe valid entries.
    assert await local_db_repair.prune_orphan_health_issues(main_db, store, logger_config.get_health_logger()) == 0
    assert store.is_item_skipped("thumbnail", "h_deleted", now) is True

    file_repo.add_file(1, "live.jpg", 1.0, file_hash="h_live", size=100, has_thumb=False)
    removed = await local_db_repair.prune_orphan_health_issues(main_db, store, logger_config.get_health_logger())
    assert removed == 1
    assert store.is_item_skipped("thumbnail", "h_deleted", now) is False
    assert store.is_item_skipped("thumbnail", "h_live", now) is True


@pytest.mark.asyncio
async def test_repair_missing_thumbnails_batches_chunk_lookups(in_memory_db, tmp_path):
    main_db = in_memory_db.main_db
    state = _make_state()
    preview_cache = PreviewCacheManager(db_path=str(tmp_path / "batch_previews.db"), min_free_disk_bytes=0)
    publisher = ThumbnailPackPublisher(main_db, preview_cache, state)
    store = HealthStateStore(tmp_path / "batch_state.json")
    file_repo = FileRepository(main_db)
    img_bytes = _webp_bytes((15, 25, 35))

    try:
        fid1, map1 = file_repo.add_file(1, "a.png", 1.0, file_hash="ha_batch", size=len(img_bytes), has_thumb=False)
        fid2, map2 = file_repo.add_file(1, "b.jpg", 1.0, file_hash="hb_batch", size=len(img_bytes), has_thumb=False)
        c1 = utils.encode_global_msg_id(1, 501)
        c2 = utils.encode_global_msg_id(1, 502)

        mm = MagicMock()
        mm.get_files_chunks_batch = AsyncMock(
            return_value={
                fid1: [[1, c1, "ha_batch"]],
                fid2: [[1, c2, "hb_batch"]],
            }
        )
        mm.get_file_chunks = AsyncMock()
        state.metadata_manager = mm

        rows = [
            {
                "file_id": fid1,
                "map_id": map1,
                "folder_id": 1,
                "name": "a.png",
                "size": len(img_bytes),
                "hash": "ha_batch",
                "forward_key": None,
            },
            {
                "file_id": fid2,
                "map_id": map2,
                "folder_id": 1,
                "name": "b.jpg",
                "size": len(img_bytes),
                "hash": "hb_batch",
                "forward_key": None,
            },
        ]
        with (
            patch.object(media_repair_executor, "download_global_payload", AsyncMock(return_value=img_bytes)),
            patch(
                "core_app.infrastructure.telegram.telegram_comms.upload_data_as_file",
                AsyncMock(return_value=[(1, 955)]),
            ),
            patch(
                "core_app.infrastructure.telegram.telegram_comms.check_and_rotate_group_if_needed",
                AsyncMock(),
            ),
        ):
            stats = await media_repair_executor.repair_missing_thumbnails_batch(
                main_db,
                preview_cache,
                publisher,
                None,
                None,
                state,
                [state.client],
                rows,
                store,
                logger_config.get_health_logger(),
            )
        assert stats["repaired"] == 2
        mm.get_files_chunks_batch.assert_awaited_once_with(state.client, state.api_id, [fid1, fid2])
        mm.get_file_chunks.assert_not_awaited()
    finally:
        preview_cache.close()
