"""
Unit tests for FileService folder, file, trash, and preview workflows.
Tests all public methods, edge cases, error conditions, and lifecycle cleanup.
"""

import pytest
import asyncio
from unittest.mock import MagicMock, AsyncMock, patch

from core_app.application.file_system.file_service import FileService
from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository
from core_app.infrastructure.database.main_db.repositories.folder_repository import FolderRepository
from core_app.infrastructure.database.main_db.repositories.trash_repository import TrashRepository
from core_app.core import errors


@pytest.fixture
def file_service_fixture(web_bridge):
    """Provides FileService instance from web_bridge fixture."""
    service = web_bridge.service._file_service
    yield service
    if hasattr(service, "defrag_worker") and service.defrag_worker:
        service.defrag_worker.stop()


@pytest.mark.asyncio
async def test_file_service_get_folder_contents(file_service_fixture, in_memory_db):
    folder_repo = FolderRepository(in_memory_db.main_db)
    parent_id = folder_repo.add_folder(None, "RootTest")
    folder_repo.add_folder(parent_id, "ChildFolder")

    contents = await file_service_fixture.get_folder_contents(parent_id)
    assert contents["success"] is True
    assert any(f["name"] == "ChildFolder" for f in contents["folders"])


@pytest.mark.asyncio
async def test_file_service_get_folder_contents_not_found(file_service_fixture):
    res = await file_service_fixture.get_folder_contents(99999)
    assert res["success"] is False
    assert res["error_code"] == errors.ErrorCode.PATH_NOT_FOUND


@pytest.mark.asyncio
async def test_file_service_get_folder_contents_recursive(file_service_fixture, in_memory_db):
    folder_repo = FolderRepository(in_memory_db.main_db)
    p_id = folder_repo.add_folder(None, "RecRoot")
    folder_repo.add_folder(p_id, "Sub1")

    res = await file_service_fixture.get_folder_contents_recursive(p_id)
    assert res["folder_name"] == "RecRoot"
    assert len(res["items"]) > 0
    assert any(item["name"] == "Sub1" for item in res["items"])


@pytest.mark.asyncio
async def test_file_service_rename_item(file_service_fixture, in_memory_db):
    folder_repo = FolderRepository(in_memory_db.main_db)
    fid = folder_repo.add_folder(None, "OriginalName")

    # Rename folder
    res = await file_service_fixture.rename_item(fid, "NewName", "folder")
    assert res["success"] is True

    # Rename non-existent item returns internal error
    res_err = await file_service_fixture.rename_item(99999, "Failed", "folder")
    assert res_err["success"] is False


@pytest.mark.asyncio
async def test_file_service_create_folder(file_service_fixture, in_memory_db):
    folder_repo = FolderRepository(in_memory_db.main_db)
    root_id = folder_repo.add_folder(None, "CreateRoot")

    res = await file_service_fixture.create_folder(root_id, "NewSubFolder")
    assert res["success"] is True


@pytest.mark.asyncio
async def test_file_service_delete_and_restore_items(file_service_fixture, in_memory_db):
    folder_repo = FolderRepository(in_memory_db.main_db)
    root_id = folder_repo.add_folder(None, "DelRoot")
    sub_id = folder_repo.add_folder(root_id, "SubToDel")

    # Soft delete item
    items = [{"id": sub_id, "type": "folder"}]
    del_res = await file_service_fixture.delete_items(items)
    assert del_res["success"] is True

    # Restore item
    rest_res = await file_service_fixture.restore_items(items)
    assert rest_res["success"] is True


@pytest.mark.asyncio
async def test_file_service_move_items(file_service_fixture, in_memory_db):
    folder_repo = FolderRepository(in_memory_db.main_db)
    f1 = folder_repo.add_folder(None, "FolderSrc")
    f2 = folder_repo.add_folder(None, "FolderDst")
    sub = folder_repo.add_folder(f1, "ItemToMove")

    items = [{"id": sub, "type": "folder"}]
    move_res = await file_service_fixture.move_items(items, f2)
    assert move_res["success"] is True


@pytest.mark.asyncio
async def test_file_service_delete_permanently_and_empty_trash(file_service_fixture, in_memory_db):
    folder_repo = FolderRepository(in_memory_db.main_db)
    root_id = folder_repo.add_folder(None, "TrashRoot")
    sub_id = folder_repo.add_folder(root_id, "SubTrash")

    items = [{"id": sub_id, "type": "folder"}]
    await file_service_fixture.delete_items(items)

    file_service_fixture.shared_state.metadata_manager = AsyncMock()
    file_service_fixture.shared_state.metadata_manager.handle_deletion = AsyncMock()

    perm_res = await file_service_fixture.delete_items_permanently(items)
    assert perm_res["success"] is True

    empty_res = await file_service_fixture.empty_trash()
    assert empty_res["success"] is True


@pytest.mark.asyncio
async def test_file_service_preview_methods(file_service_fixture, in_memory_db):
    with (
        patch(
            "core_app.application.preview.document.viewer.DocumentPreviewer.get_preview",
            new=AsyncMock(return_value={"success": True, "base64_data": "abc"}),
        ),
        patch(
            "core_app.application.preview.document.viewer.DocumentPreviewer.load_full",
            new=AsyncMock(return_value={"success": True, "base64_data": "def"}),
        ),
        patch.object(
            file_service_fixture.text_previewer,
            "get_preview",
            new=AsyncMock(return_value={"content": "hello", "total_pages": 1}),
        ),
        patch.object(
            file_service_fixture.text_previewer,
            "get_text_page",
            new=AsyncMock(return_value={"content": "hello", "page_index": 0}),
        ),
        patch.object(
            file_service_fixture,
            "_get_file_info",
            new=AsyncMock(return_value={"content_id": 1, "size": 100, "file_hash": "h", "name": "test.txt"}),
        ),
    ):
        res_preview_file = await file_service_fixture.get_preview_file(1)
        assert res_preview_file["success"] is True

        res_load_doc = await file_service_fixture.load_full_document(1)
        assert res_load_doc["success"] is True

        res_text = await file_service_fixture.get_preview_text(1)
        assert res_text["content"] == "hello"

        res_page = await file_service_fixture.get_text_page(1, 0)
        assert res_page["content"] == "hello"


@pytest.mark.asyncio
async def test_file_service_get_extended_details_and_play_video(web_bridge, file_service_fixture):
    details = await file_service_fixture.get_file_extended_details(99999)
    assert details["success"] is False

    service = web_bridge.service
    service.vendor_manager.is_installed = MagicMock(return_value=True)
    service.video_player = AsyncMock()
    service.video_player.runner = True
    service.video_player.get_stream_url = MagicMock(return_value="http://127.0.0.1:8080/stream/1")
    service.video_player.cancel_streams = MagicMock(return_value=0)
    service.video_player.seed_file_info = MagicMock()

    conn = service.db_handler._get_conn()
    conn.execute("INSERT OR REPLACE INTO folders (id, parent_id, name) VALUES (1, NULL, 'Test')")
    conn.execute("INSERT OR REPLACE INTO files (id, hash, size) VALUES (1, 'hash1', 100)")
    conn.execute("INSERT OR REPLACE INTO file_folder_map (id, folder_id, file_id, name) VALUES (1, 1, 1, 'sample.mp4')")
    conn.commit()

    pv_res = await service.play_video(1)
    assert pv_res["success"] is True
    assert pv_res["stream_url"] == "http://127.0.0.1:8080/stream/1"
    assert pv_res["file_name"] == "sample.mp4"


def test_folder_tree_and_repository_operations(file_service_fixture, in_memory_db):
    folder_repo = FolderRepository(in_memory_db.main_db)
    trash_repo = TrashRepository(in_memory_db.main_db)
    root_id = folder_repo.add_folder(None, "FS_Root")
    f_id = folder_repo.add_folder(root_id, "FS_Child")
    assert f_id is not None

    tree = file_service_fixture.get_folder_tree_data()
    assert isinstance(tree, list)
    assert any(item["name"] == "FS_Child" for item in tree)

    children = folder_repo.get_folder_contents(root_id)
    assert children["success"] is True
    assert any(f["name"] == "FS_Child" for f in children["folders"])

    folder_repo.rename_folder(f_id, "FS_Child_Renamed")
    children_after_rename = folder_repo.get_folder_contents(root_id)
    assert any(f["name"] == "FS_Child_Renamed" for f in children_after_rename["folders"])

    dst_root = folder_repo.add_folder(None, "FS_DstRoot")
    folder_repo.move_folder(f_id, dst_root)
    children_dst = folder_repo.get_folder_contents(dst_root)
    assert any(f["name"] == "FS_Child_Renamed" for f in children_dst["folders"])

    trash_repo.soft_delete_item(f_id, "folder")


@pytest.mark.asyncio
async def test_bulk_delete_batches_fsync_and_sync_manager(file_service_fixture, in_memory_db):
    """Deleting 210 files must coalesce WAL fsyncs and SyncManager triggers to once per batch."""
    main_db = in_memory_db.main_db
    folder_repo = FolderRepository(main_db)
    file_repo = FileRepository(main_db)

    root_id = folder_repo.add_folder(None, "BulkDeleteRoot")
    items = []
    with main_db.batch_write():
        for i in range(210):
            _, map_id = file_repo.add_file(
                folder_id=root_id,
                name=f"track_{i:03d}.mp3",
                modif_date_ts=1700000000.0 + i,
                file_hash=f"bulk_hash_{i}",
                size=1024,
                map_msg_id=1000 + i,
            )
            items.append({"id": map_id, "type": "file"})

    fsync_calls = 0
    orig_fsync = __import__("os").fsync

    def counting_fsync(fd):
        nonlocal fsync_calls
        fsync_calls += 1
        return orig_fsync(fd)

    with (
        patch("core_app.infrastructure.database.main_db.transaction_logger.os.fsync", side_effect=counting_fsync),
        patch.object(main_db.sync_manager, "add_change", wraps=main_db.sync_manager.add_change) as spy_add_change,
    ):
        res = await file_service_fixture.delete_items(items)

    assert res["success"] is True
    assert fsync_calls == 1
    assert spy_add_change.call_count == 1
    contents = folder_repo.get_folder_contents(root_id)
    assert contents["files"] == []


def test_restore_file_falls_back_to_root_when_original_parent_is_trashed(in_memory_db):
    """P0 1.6: Restoring a file whose original parent folder is in Recycle Bin must fall back to root TDrive."""
    main_db = in_memory_db.main_db
    folder_repo = FolderRepository(main_db)
    file_repo = FileRepository(main_db)
    trash_repo = TrashRepository(main_db)

    root_id = next(f["id"] for f in folder_repo.get_folder_tree() if f["parent_id"] is None and f["name"] == "TDrive")
    parent_id = folder_repo.add_folder(root_id, "FolderWillBeTrashed")
    _, file_map_id = file_repo.add_file(
        folder_id=parent_id,
        name="orphan_victim.txt",
        modif_date_ts=1700000000.0,
        file_hash="hash_orphan_victim",
        size=128,
    )

    trash_repo.soft_delete_item(file_map_id, "file")
    trash_repo.soft_delete_item(parent_id, "folder")

    restored_name = trash_repo.restore_item(file_map_id, "file")
    assert restored_name == "orphan_victim.txt"

    root_contents = folder_repo.get_folder_contents(root_id)
    assert any(f["id"] == file_map_id and f["name"] == "orphan_victim.txt" for f in root_contents["files"])
    trashed_parent_contents = folder_repo.get_folder_contents(parent_id)
    assert all(f["id"] != file_map_id for f in trashed_parent_contents["files"])


def test_p1_trashed_items_blocked_from_rename_move_and_same_second_delete_unique(in_memory_db):
    """P1 2.7: Trashed items cannot be moved/renamed and same-second duplicate trash deletions stay unique."""
    from core_app.core.errors import InvalidOperationError

    main_db = in_memory_db.main_db
    folder_repo = FolderRepository(main_db)
    file_repo = FileRepository(main_db)
    trash_repo = TrashRepository(main_db)

    root_id = next(f["id"] for f in folder_repo.get_folder_tree() if f["parent_id"] is None and f["name"] == "TDrive")
    dest_id = folder_repo.add_folder(root_id, "Dest")
    sub_id = folder_repo.add_folder(root_id, "SubToTrash")
    _, m1 = file_repo.add_file(root_id, "dup.txt", 1700000000.0, file_hash="h_d1", size=10)
    trash_repo.soft_delete_item(m1, "file")
    _, m2 = file_repo.add_file(root_id, "dup.txt", 1700000000.0, file_hash="h_d2", size=10)
    trash_repo.soft_delete_item(m2, "file")
    trash_repo.soft_delete_item(sub_id, "folder")

    with pytest.raises(InvalidOperationError):
        file_repo.rename_file(m1, "renamed_in_trash.txt")
    with pytest.raises(InvalidOperationError):
        file_repo.move_file(m1, dest_id)
    with pytest.raises(InvalidOperationError):
        folder_repo.rename_folder(sub_id, "renamed_folder")
    with pytest.raises(InvalidOperationError):
        folder_repo.move_folder(sub_id, dest_id)


@pytest.mark.asyncio
async def test_p1_trash_service_invalidates_cache_on_tg_error_and_handles_floodwait(in_memory_db):
    """P1 2.7: Cache invalidation still runs on Telegram deletion error and empty_trash catches FloodWaitError."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from telethon import errors as tg_errors
    from core_app.application.file_system.trash_service import TrashService
    from core_app.core.errors import ErrorCode

    main_db = in_memory_db.main_db
    folder_repo = FolderRepository(main_db)
    file_repo = FileRepository(main_db)
    trash_repo = TrashRepository(main_db)
    root_id = next(f["id"] for f in folder_repo.get_folder_tree() if f["parent_id"] is None and f["name"] == "TDrive")
    _, mid = file_repo.add_file(root_id, "perm.txt", 1700000000.0, file_hash="h_perm", size=10, preview_msg_id=999)
    trash_repo.soft_delete_item(mid, "file")

    inv_mock = AsyncMock()
    ss = SimpleNamespace(
        client=SimpleNamespace(delete_messages=AsyncMock(side_effect=RuntimeError("tg fail"))),
        metadata_manager=SimpleNamespace(handle_deletion=AsyncMock()),
        group_id=-1001,
        api_id=123,
        get_telegram_group_id=lambda _idx: -1001,
    )
    svc = TrashService(ss, MagicMock(), inv_mock)
    with patch(
        "core_app.application.file_system.trash_service.utils.ensure_client_connected",
        AsyncMock(return_value=ss.client),
    ):
        res = await svc.delete_items_permanently([{"id": mid, "type": "file"}])
    assert res["success"] is False
    inv_mock.assert_awaited_once()

    flood_err = tg_errors.FloodWaitError(request=None, capture=12)
    ss.metadata_manager.handle_deletion = AsyncMock(side_effect=flood_err)
    with patch(
        "core_app.application.file_system.trash_service.utils.ensure_client_connected",
        AsyncMock(return_value=ss.client),
    ):
        res_empty = await svc.empty_trash()
    assert res_empty["success"] is False
    assert res_empty["error_code"] == ErrorCode.FLOOD_WAIT_ERROR


@pytest.mark.asyncio
async def test_p2_file_service_maps_invalid_name_and_invalid_operation_errors(in_memory_db):
    """P2 3.3: FileService returns INVALID_OPERATION on InvalidNameError/InvalidOperationError instead of INTERNAL_ERROR."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from core_app.core.errors import ErrorCode

    main_db = in_memory_db.main_db
    root_id = next(
        f["id"] for f in FolderRepository(main_db).get_folder_tree() if f["parent_id"] is None and f["name"] == "TDrive"
    )
    with main_db.locked_connection() as conn:
        trash_id = conn.execute("SELECT id FROM folders WHERE name = 'Recycle Bin'").fetchone()["id"]
    _, m_file = FileRepository(main_db).add_file(root_id, "ok.txt", 1700000000.0, file_hash="h_p2_fs", size=10)
    TrashRepository(main_db).soft_delete_item(m_file, "file")

    ss = SimpleNamespace(
        client=MagicMock(),
        group_id=-1001,
        api_id=123,
        loop=asyncio.get_running_loop(),
        is_logged_in=True,
    )
    svc = FileService(ss, MagicMock(), MagicMock())
    try:
        with patch(
            "core_app.application.file_system.file_service.utils.ensure_client_connected",
            AsyncMock(return_value=ss.client),
        ):
            res_bad_dir = await svc.create_folder(root_id, "bad/folder")
            res_trashed_rename = await svc.rename_item(m_file, "new.txt", "file")
            res_bad_name = await svc.rename_item(m_file, "a/b.txt", "file")
            res_missing = await svc.rename_item(999999, "valid.txt", "file")
            res_trashed_move = await svc.move_items([{"id": m_file, "type": "file"}], root_id)
            res_move_into_trash = await svc.move_items([{"id": root_id, "type": "folder"}], trash_id)

        assert res_bad_dir["error_code"] == ErrorCode.INVALID_OPERATION
        assert res_trashed_rename["error_code"] == ErrorCode.INVALID_OPERATION
        assert res_bad_name["error_code"] == ErrorCode.INVALID_OPERATION
        assert res_missing["error_code"] == ErrorCode.PATH_NOT_FOUND
        assert res_trashed_move["error_code"] == ErrorCode.INVALID_OPERATION
        assert res_move_into_trash["error_code"] == ErrorCode.INVALID_OPERATION
    finally:
        svc.defrag_worker.stop()


@pytest.mark.asyncio
async def test_trash_cleanup_expired_works_without_shared_state_loop(in_memory_db):
    """cleanup_expired_trash must use asyncio.to_thread and not require shared_state.loop."""
    from types import SimpleNamespace
    from core_app.application.file_system.trash_service import TrashService

    main_db = in_memory_db.main_db
    folder_repo = FolderRepository(main_db)
    file_repo = FileRepository(main_db)
    trash_repo = TrashRepository(main_db)
    root_id = next(f["id"] for f in folder_repo.get_folder_tree() if f["parent_id"] is None and f["name"] == "TDrive")
    _, file_id = file_repo.add_file(root_id, "expired.txt", 1700000000.0, file_hash="h_expired", size=10)
    trash_repo.soft_delete_item(file_id, "file")
    with main_db.batch_write():
        conn = main_db._get_conn()
        conn.execute(
            "UPDATE trash_metadata SET trashed_date = ? WHERE item_id = ? AND item_type = 'file'",
            (0.0, file_id),
        )

    ss = SimpleNamespace(
        client=SimpleNamespace(is_connected=lambda: True),
        loop=None,
        metadata_manager=SimpleNamespace(handle_deletion=AsyncMock()),
        group_id=-1001,
        api_id=123,
        get_telegram_group_id=lambda _idx: -1001,
    )
    svc = TrashService(ss, MagicMock(), AsyncMock())
    svc.delete_items_permanently = AsyncMock(return_value={"success": True})

    await svc.cleanup_expired_trash()

    svc.delete_items_permanently.assert_awaited_once_with([{"id": file_id, "type": "file"}])
