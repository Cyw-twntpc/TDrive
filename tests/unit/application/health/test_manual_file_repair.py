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
            root_id, "ok.txt", file_hash="h_ok", size=50, modif_date_ts=1.0, map_msg_id=101
        )
        fid_img, mid_img = file_repo.add_file(
            root_id, "pic.jpg", file_hash="h_pic", size=100, modif_date_ts=2.0, map_msg_id=102, has_thumb=False
        )

        class _FakeLease:
            def __init__(self, client):
                self._client = client

            def acquire_repair_lease(self, **_kwargs):
                client = self._client

                class _CM:
                    async def __aenter__(self):
                        return [client]

                    async def __aexit__(self, *_args):
                        return False

                return _CM()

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
            lease_manager=_FakeLease(fake_client),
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
