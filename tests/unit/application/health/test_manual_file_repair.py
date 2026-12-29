"""Targeted unit tests for date sorting timestamps, thumbnail sync hardening, and manual file repair."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from core_app.application.file_system.preview_service import PreviewService
from core_app.application.health.maintenance_service import HealthMaintenanceService
from core_app.infrastructure.database.main_db.database import DatabaseConnection
from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository
from core_app.infrastructure.database.main_db.repositories.folder_repository import FolderRepository
from core_app.infrastructure.database.main_db.repositories.health_query_repository import HealthQueryRepository
from core_app.infrastructure.telegram.metadata_manager import MetadataManager
from core_app.presentation.web_bridge.bridge_mixins.files_mixin import FilesBridgeMixin


def test_metadata_manager_allows_thumb_packs_table():
    assert "thumb_packs" in MetadataManager.ALLOWED_TABLES


def test_folder_and_search_return_modif_date_ts():
    DatabaseConnection._instance = None
    db = DatabaseConnection(":memory:")
    try:
        folder_repo = FolderRepository(db)
        file_repo = FileRepository(db)
        with db.locked_connection() as conn:
            root_id = conn.execute("SELECT id FROM folders WHERE parent_id IS NULL AND name = 'TDrive'").fetchone()[0]
        folder_id = folder_repo.add_folder(root_id, "Sub")
        file_repo.add_file(folder_id, "a.txt", file_hash="h_a", size=12, modif_date_ts=1735413840.5)

        contents = folder_repo.get_folder_contents(folder_id)
        assert len(contents["files"]) == 1
        assert contents["files"][0]["modif_date_ts"] == pytest.approx(1735413840.5)

        root_contents = folder_repo.get_folder_contents(root_id)
        sub_row = next(f for f in root_contents["folders"] if f["id"] == folder_id)
        assert isinstance(sub_row["modif_date_ts"], float)
        assert sub_row["modif_date_ts"] > 0

        batches = []
        file_repo.search_db_items("a.txt", root_id, lambda b: batches.append(b))
        found_files = [f for b in batches for f in b.get("files", [])]
        assert found_files
        assert found_files[0]["modif_date_ts"] == pytest.approx(1735413840.5)
    finally:
        DatabaseConnection._instance = None


@pytest.mark.asyncio
async def test_refresh_video_thumbnail_requests_cloud_db_sync(monkeypatch):
    fake_thumb = b"RIFF\x24\x00\x00\x00WEBPVP8 " + b"\x00" * 24
    monkeypatch.setattr(
        "core_app.application.file_system.preview_service.VideoThumbnailGenerator.generate_at_ratio",
        lambda _url, _ratio: fake_thumb,
    )
    port = SimpleNamespace(
        get_refresh_video_info=lambda _mid: {
            "content_id": 10,
            "folder_id": 2,
            "thumb_src_folder_id": None,
            "name": "clip.mp4",
            "size": 1024,
            "has_thumb": 1,
            "in_shared_zone": False,
        },
        ensure_client_connected=AsyncMock(return_value=object()),
        mark_file_has_thumb=MagicMock(),
    )
    thumb_mgr = SimpleNamespace(
        get_thumbnail_bytes=lambda _cid: b"old",
        save_thumbnails=MagicMock(),
        delete_thumbnails=MagicMock(),
    )
    pack_pub = SimpleNamespace(
        publish_thumbnails=AsyncMock(return_value={10: 999}),
    )
    svc = PreviewService(
        shared_state=SimpleNamespace(metadata_manager=MagicMock(), group_id=123),
        thumb_manager=thumb_mgr,
        preview_cache=MagicMock(),
        metadata_port=port,
        pack_publisher=pack_pub,
    )
    res = await svc.refresh_video_thumbnail(55, "http://127.0.0.1:9999/stream/55?token=abc")
    assert res["success"] is True
    assert pack_pub.publish_thumbnails.await_count == 1
    assert pack_pub.publish_thumbnails.await_args.kwargs.get("sync_cloud_db") is True


@pytest.mark.asyncio
async def test_prepare_folder_thumbnails_redownloads_stale_pack_msg_id():
    rows = [
        {"map_id": 5, "file_id": 10, "has_thumb": 1, "thumb_src_folder_id": None, "thumb_pack_msg_id": 200},
    ]
    port = SimpleNamespace(
        get_folder_files_for_thumbnails=lambda _fid, only_with_thumb=False: rows,
    )
    thumb_mgr = SimpleNamespace(
        get_existing_file_ids=lambda _fids: {10},
        get_thumbnail_pack_ids=lambda _fids: {10: 100},  # stale local pack_msg_id
    )
    svc = PreviewService(
        shared_state=SimpleNamespace(),
        thumb_manager=thumb_mgr,
        preview_cache=MagicMock(),
        metadata_port=port,
    )
    svc._download_missing_thumb_packs = AsyncMock(return_value={10})
    result = await svc.prepare_folder_thumbnail_map_ids(1)
    assert result == {5: 10}
    svc._download_missing_thumb_packs.assert_awaited_once()
    called_rows, called_missing = svc._download_missing_thumb_packs.await_args.args
    assert called_missing == {10}
    assert called_rows == rows


def test_query_active_files_by_map_ids_preserves_order_and_excludes_trash_and_shared():
    DatabaseConnection._instance = None
    db = DatabaseConnection(":memory:")
    try:
        folder_repo = FolderRepository(db)
        file_repo = FileRepository(db)
        with db.locked_connection() as conn:
            root_id = conn.execute("SELECT id FROM folders WHERE parent_id IS NULL AND name = 'TDrive'").fetchone()[0]
        shared_root_id = folder_repo.get_shared_root_id()
        _, m1 = file_repo.add_file(root_id, "one.txt", file_hash="h1", size=10, modif_date_ts=1.0)
        _, m2 = file_repo.add_file(root_id, "two.txt", file_hash="h2", size=20, modif_date_ts=2.0)
        _, m_shared = file_repo.add_file(shared_root_id, "shared.txt", file_hash="h3", size=30, modif_date_ts=3.0)

        hq = HealthQueryRepository(db, file_repo=file_repo)
        res = hq.query_active_files_by_map_ids([m2, m_shared, m1, m2])
        assert [r["map_id"] for r in res] == [m2, m1]
    finally:
        DatabaseConnection._instance = None


@pytest.mark.asyncio
async def test_inspect_and_repair_targets_ignores_folders_and_repairs_missing_thumb(monkeypatch):
    DatabaseConnection._instance = None
    db = DatabaseConnection(":memory:")
    try:
        file_repo = FileRepository(db)
        with db.locked_connection() as conn:
            root_id = conn.execute("SELECT id FROM folders WHERE parent_id IS NULL AND name = 'TDrive'").fetchone()[0]
        fid_ok, mid_ok = file_repo.add_file(
            root_id,
            "ok.txt",
            file_hash="h_ok",
            size=50,
            modif_date_ts=1.0,
            map_msg_id=101,
            map_sender_id=9001,
        )
        fid_img, mid_img = file_repo.add_file(
            root_id,
            "pic.jpg",
            file_hash="h_pic",
            size=100,
            modif_date_ts=2.0,
            map_msg_id=102,
            map_sender_id=9001,
            has_thumb=False,
        )

        fake_client = SimpleNamespace(is_connected=lambda: True)
        mm = SimpleNamespace(get_file_chunks=AsyncMock(return_value=[[0, 1, "h"]]))
        monkeypatch.setattr(
            "core_app.application.health.maintenance_service.media_repair_executor.repair_missing_thumbnails_batch",
            AsyncMock(return_value={"repaired": 1, "non_media": 0, "failed": 0, "skipped": 0}),
        )
        monkeypatch.setattr(
            "core_app.application.health.maintenance_service.sync_cloud_db_confirmed",
            AsyncMock(return_value=True),
        )
        events = []
        service = HealthMaintenanceService(
            shared_state=SimpleNamespace(client=fake_client, api_id=1, group_id=2),
            main_db=db,
            preview_cache=SimpleNamespace(get_thumbnail_bytes=lambda _cid: None),
            transfer_db=None,
            tg_history_cache=None,
            pack_publisher=MagicMock(),
            metadata_manager=mm,
            stream_buffer=None,
            video_player=None,
            state_store=MagicMock(),
        )
        summary = await service.inspect_and_repair_targets(
            [
                {"id": root_id, "type": "folder"},
                {"id": mid_ok, "type": "file"},
                {"id": mid_img, "type": "file"},
            ],
            progress_cb=events.append,
        )
        assert summary["success"] is True
        assert summary["total"] == 2
        assert summary["healthy"] == 1
        assert summary["repaired"] == 1
        assert summary["failed"] == 0
        assert any(e["stage"] == "scanning" for e in events)
        assert any(e["stage"] == "done" for e in events)
    finally:
        DatabaseConnection._instance = None


def test_bridge_repair_files_async_rejects_folder_only_payload():
    emitted = []

    class _FakeBridge(FilesBridgeMixin):
        def __init__(self):
            self._service = MagicMock()
            self._active_bg_tasks = {}
            self._detached = False
            self.queryResultReady = SimpleNamespace(emit=emitted.append)
            self.file_repair_progress_updated = SimpleNamespace(emit=MagicMock())
            self._run_background_task = MagicMock()
            self._fire_and_forget = MagicMock()

        @staticmethod
        def _parse_json_list(raw):
            import json

            return json.loads(raw)

    b = _FakeBridge()
    b.repair_files_async('[{"id": 1, "type": "folder"}]', "req-1")
    assert len(emitted) == 1
    assert emitted[0]["request_id"] == "req-1"
    assert emitted[0]["data"]["success"] is False
    b._run_background_task.assert_not_called()


def test_schema_v8_migration_idempotent_and_file_repo_map_sender_id():
    import sqlite3

    from core_app.migrations.schema_migrations import migrate_main_db

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    try:
        conn.execute(
            """
            CREATE TABLE files (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                hash TEXT UNIQUE NOT NULL,
                size REAL NOT NULL,
                map_msg_id INTEGER,
                forward_key TEXT DEFAULT NULL
            )
            """
        )
        applied_first = migrate_main_db(conn.cursor())
        assert "main_add_files_map_sender_id" in applied_first
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(files)").fetchall()}
        assert "map_sender_id" in cols
        indexes = {row["name"] for row in conn.execute("PRAGMA index_list(files)").fetchall()}
        assert "idx_files_missing_map_sender" in indexes

        # Second invocation must be completely idempotent (no duplicate column or index error).
        applied_second = migrate_main_db(conn.cursor())
        assert "main_add_files_map_sender_id" in applied_second
        cols_after = {row["name"] for row in conn.execute("PRAGMA table_info(files)").fetchall()}
        assert cols_after == cols
    finally:
        conn.close()

    DatabaseConnection._instance = None
    db = DatabaseConnection(":memory:")
    try:
        file_repo = FileRepository(db)
        with db.locked_connection() as db_conn:
            root_id = db_conn.execute("SELECT id FROM folders WHERE parent_id IS NULL AND name = 'TDrive'").fetchone()[
                0
            ]
        fid, _ = file_repo.add_file(
            root_id,
            "sender.bin",
            file_hash="h_sender",
            size=42,
            modif_date_ts=1.0,
            map_msg_id=500,
        )
        assert file_repo.get_file_map_info(fid) == (500, None)
        file_repo.update_file_map_sender_id(fid, 7001)
        assert file_repo.get_file_map_info(fid) == (500, 7001)
        # Replacing map_msg_id without specifying map_sender_id clears stale sender ID.
        file_repo.update_file_map_msg_id(fid, 501)
        assert file_repo.get_file_map_info(fid) == (501, None)
        file_repo.update_file_map_msg_id(fid, 502, map_sender_id=7002)
        assert file_repo.get_file_map_info(fid) == (502, 7002)

        # Verify map_sender_id is trailing so legacy positional SQL dump restores never shift columns.
        from core_app.infrastructure.telegram.metadata_manager import MetadataManager

        with db.locked_connection() as db_conn:
            cols_ordered = [row["name"] for row in db_conn.execute("PRAGMA table_info(files)").fetchall()]
            assert cols_ordered.index("map_sender_id") > cols_ordered.index("thumb_length")
            MetadataManager._execute_snapshot_insert(
                db_conn,
                "files",
                "INSERT INTO files VALUES(99, 'legacy_pos_hash', 256.0, NULL, NULL, NULL, NULL, NULL, 777, 1, 1, NULL, NULL, NULL)",
            )
            restored = db_conn.execute(
                "SELECT map_msg_id, thumb_src_folder_id, has_thumb, map_sender_id FROM files WHERE id = 99"
            ).fetchone()
            assert tuple(restored) == (777, 1, 1, None)
    finally:
        DatabaseConnection._instance = None


@pytest.mark.asyncio
async def test_map_sender_repair_case_a_db_only_backfill():
    from core_app.application.health import map_sender_repair_executor
    from core_app.core import utils

    DatabaseConnection._instance = None
    db = DatabaseConnection(":memory:")
    try:
        file_repo = FileRepository(db)
        with db.locked_connection() as conn:
            root_id = conn.execute("SELECT id FROM folders WHERE parent_id IS NULL AND name = 'TDrive'").fetchone()[0]
        chunk_gmid = utils.encode_global_msg_id(1, 300)
        old_map_gmid = utils.encode_global_msg_id(1, 400)
        fid, _ = file_repo.add_file(
            root_id,
            "complete.bin",
            file_hash="h_comp",
            size=100,
            modif_date_ts=1.0,
            map_msg_id=old_map_gmid,
        )
        map_msg = SimpleNamespace(id=400, sender_id=7001)
        main = SimpleNamespace(
            _self_id=9001,
            is_connected=lambda: True,
            get_messages=AsyncMock(return_value=[map_msg]),
        )
        shared_state = SimpleNamespace(
            client=main,
            clients_pool=[],
            api_id=12345,
            group_id=-1001,
            get_telegram_group_id=lambda _idx: -1001,
        )
        mm = SimpleNamespace(
            _decode_map_message=AsyncMock(
                return_value={
                    str(fid): {
                        "c": [[1, chunk_gmid, "ch1"]],
                        "m": {},
                        "s": {str(chunk_gmid): 7002},
                    }
                }
            ),
            _hydrate_map_chunk_senders=MagicMock(),
            save_map_file_with_sender=AsyncMock(),
        )
        stats = await map_sender_repair_executor.repair_map_sender_metadata_batch(
            db,
            mm,
            shared_state,
            [main],
            [{"file_id": fid, "map_msg_id": old_map_gmid, "map_sender_id": None}],
            MagicMock(),
            None,
        )
        assert stats["backfilled_db_only"] == 1
        assert stats["reuploaded"] == 0
        mm.save_map_file_with_sender.assert_not_awaited()
        mm._hydrate_map_chunk_senders.assert_called_once()
        assert file_repo.get_file_map_info(fid) == (old_map_gmid, 7001)
    finally:
        DatabaseConnection._instance = None


@pytest.mark.asyncio
async def test_map_sender_repair_case_b_reupload_sync_defer_and_optimistic_rollback(monkeypatch):
    from core_app.application.health import map_sender_repair_executor
    from core_app.application.health.state_store import HealthStateStore
    from core_app.core import utils
    from core_app.infrastructure.telegram.client_hub import ClientCancelledError

    DatabaseConnection._instance = None
    db = DatabaseConnection(":memory:")
    try:
        file_repo = FileRepository(db)
        with db.locked_connection() as conn:
            root_id = conn.execute("SELECT id FROM folders WHERE parent_id IS NULL AND name = 'TDrive'").fetchone()[0]
        chunk_gmid = utils.encode_global_msg_id(1, 301)
        old_map_gmid = utils.encode_global_msg_id(1, 401)
        new_map_gmid = utils.encode_global_msg_id(1, 501)
        fid, _ = file_repo.add_file(
            root_id,
            "legacy.bin",
            file_hash="h_leg",
            size=100,
            modif_date_ts=1.0,
            map_msg_id=old_map_gmid,
        )

        map_msg = SimpleNamespace(id=401, sender_id=9001)
        chunk_msg = SimpleNamespace(id=301, sender_id=7002)

        async def _fake_get_messages(_gid, ids=None):
            res = []
            for mid in ids or ():
                if mid == 401:
                    res.append(map_msg)
                elif mid == 301:
                    res.append(chunk_msg)
            return res

        main = SimpleNamespace(
            _self_id=9001,
            is_connected=lambda: True,
            get_messages=AsyncMock(side_effect=_fake_get_messages),
        )
        shared_state = SimpleNamespace(
            client=main,
            clients_pool=[],
            api_id=12345,
            group_id=-1001,
            current_group_msg_count=0,
            get_telegram_group_id=lambda _idx: -1001,
        )
        saved_payloads = []

        async def _fake_save(_client, _gid, _api, data):
            saved_payloads.append(data)
            return new_map_gmid, 7001

        mm = SimpleNamespace(
            _decode_map_message=AsyncMock(return_value={str(fid): {"c": [[1, chunk_gmid, "ch1"]], "m": {}}}),
            save_map_file_with_sender=AsyncMock(side_effect=_fake_save),
            _map_cache={old_map_gmid: {}},
        )
        deferred_store = MagicMock()
        delete_mock = AsyncMock(return_value=1)
        monkeypatch.setattr(
            "core_app.application.health._common.sync_cloud_db_confirmed",
            AsyncMock(return_value=False),
        )
        monkeypatch.setattr(
            "core_app.application.health._common.delete_global_messages_best_effort",
            delete_mock,
        )
        monkeypatch.setattr(
            "core_app.application.health.map_sender_repair_executor.delete_global_messages_best_effort",
            delete_mock,
        )
        monkeypatch.setattr(
            "core_app.application.health.map_sender_repair_executor.telegram_comms.check_and_rotate_group_if_needed",
            AsyncMock(),
        )

        # 1. When cloud sync fails, old Map is deferred instead of deleted immediately.
        stats = await map_sender_repair_executor.repair_map_sender_metadata_batch(
            db,
            mm,
            shared_state,
            [main],
            [{"file_id": fid, "map_msg_id": old_map_gmid, "map_sender_id": None}],
            deferred_store,
            None,
        )
        assert stats["reuploaded"] == 1
        assert saved_payloads[0][str(fid)]["s"] == {str(chunk_gmid): 7002}
        assert file_repo.get_file_map_info(fid) == (new_map_gmid, 7001)
        deferred_store.enqueue_deferred_msg_deletes.assert_called_once_with([old_map_gmid])
        delete_mock.assert_not_awaited()

        # 2. Optimistic concurrency conflict rolls back newly uploaded Map.
        concurrent_map_gmid = utils.encode_global_msg_id(1, 999)
        file_repo.update_file_map_msg_id(fid, old_map_gmid, map_sender_id=None)

        async def _save_with_conflict(_client, _gid, _api, _data):
            file_repo.update_file_map_msg_id(fid, concurrent_map_gmid, map_sender_id=7003)
            return utils.encode_global_msg_id(1, 502), 7001

        mm.save_map_file_with_sender = AsyncMock(side_effect=_save_with_conflict)
        stats_conflict = await map_sender_repair_executor.repair_map_sender_metadata_batch(
            db,
            mm,
            shared_state,
            [main],
            [{"file_id": fid, "map_msg_id": old_map_gmid, "map_sender_id": None}],
            HealthStateStore(state_path=":memory:"),
            None,
        )
        assert stats_conflict["skipped"] == 1
        assert file_repo.get_file_map_info(fid) == (concurrent_map_gmid, 7003)
        delete_mock.assert_awaited_once()

        # 3. ClientCancelledError propagates without being swallowed.
        mm._decode_map_message = AsyncMock(side_effect=ClientCancelledError("abort"))
        with pytest.raises(ClientCancelledError):
            await map_sender_repair_executor.repair_map_sender_metadata_batch(
                db,
                mm,
                shared_state,
                [main],
                [{"file_id": fid, "map_msg_id": old_map_gmid, "map_sender_id": None}],
                deferred_store,
                None,
            )
    finally:
        DatabaseConnection._instance = None
