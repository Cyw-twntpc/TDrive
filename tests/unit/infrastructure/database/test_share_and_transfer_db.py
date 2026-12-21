"""
Extended unit tests for TrashRepository and MetadataManager gaps:
- TrashRepository: get_expired_items, empty_trash
- MetadataManager: get_file_chunks, handle_deletion
"""

import time
import pytest
from unittest.mock import AsyncMock, patch

from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository
from core_app.infrastructure.database.main_db.repositories.folder_repository import FolderRepository
from core_app.infrastructure.database.main_db.repositories.trash_repository import TrashRepository
from core_app.infrastructure.telegram.metadata_manager import MetadataManager
from core_app.core import utils
from core_app.core.shared_state import SharedState


@pytest.fixture
def trash_repo(in_memory_db):
    return TrashRepository(db_connection=in_memory_db.main_db)


@pytest.fixture
def folder_repo(in_memory_db):
    return FolderRepository(db_connection=in_memory_db.main_db)


@pytest.fixture
def file_repo(in_memory_db):
    return FileRepository(db_connection=in_memory_db.main_db)


@pytest.fixture
def metadata_mgr(in_memory_db):
    state = SharedState()
    return MetadataManager(db_handler=in_memory_db.main_db, shared_state=state)


# ──────────────────────────────────────────────────────────────────────────────
# TrashRepository — get_expired_items
# ──────────────────────────────────────────────────────────────────────────────


class TestTrashGetExpired:
    def test_no_expired_items(self, trash_repo):
        result = trash_repo.get_expired_items()
        assert result == []

    def test_expired_item_returned(self, trash_repo, folder_repo, file_repo, in_memory_db):
        tree = folder_repo.get_folder_tree()
        root_id = tree[0]["id"]

        file_id, ui_id = file_repo.add_file(
            folder_id=root_id, name="old_file.txt", modif_date_ts=time.time(), file_hash="hash_old", size=100
        )
        trash_repo.soft_delete_item(ui_id, "file")

        cutoff = time.time() - (TrashRepository.TRASH_RETENTION_DAYS * 86400) - 1
        conn = in_memory_db.main_db._get_conn()
        conn.execute("UPDATE trash_metadata SET trashed_date = ? WHERE item_id = ?", (cutoff, ui_id))
        conn.commit()

        expired = trash_repo.get_expired_items()
        assert len(expired) == 1
        assert expired[0]["id"] == ui_id
        assert expired[0]["type"] == "file"

    def test_mixed_fresh_and_expired(self, trash_repo, folder_repo, file_repo, in_memory_db):
        tree = folder_repo.get_folder_tree()
        root_id = tree[0]["id"]

        _, ui_fresh = file_repo.add_file(
            folder_id=root_id, name="fresh.txt", modif_date_ts=time.time(), file_hash="h_fresh", size=50
        )
        _, ui_old = file_repo.add_file(
            folder_id=root_id, name="old.txt", modif_date_ts=time.time(), file_hash="h_old", size=50
        )
        trash_repo.soft_delete_item(ui_fresh, "file")
        trash_repo.soft_delete_item(ui_old, "file")

        cutoff = time.time() - (TrashRepository.TRASH_RETENTION_DAYS * 86400) - 1
        conn = in_memory_db.main_db._get_conn()
        conn.execute("UPDATE trash_metadata SET trashed_date = ? WHERE item_id = ?", (cutoff, ui_old))
        conn.commit()

        expired = trash_repo.get_expired_items()
        assert len(expired) == 1
        assert expired[0]["id"] == ui_old


# ──────────────────────────────────────────────────────────────────────────────
# TrashRepository — empty_trash
# ──────────────────────────────────────────────────────────────────────────────


class TestTrashEmptyTrash:
    def test_empty_trash_on_empty_recycle_bin(self, trash_repo):
        results = trash_repo.empty_trash()
        assert results == []

    def test_empty_trash_removes_files_and_folders(self, trash_repo, folder_repo, file_repo, in_memory_db):
        tree = folder_repo.get_folder_tree()
        root_id = tree[0]["id"]

        fid = folder_repo.add_folder(root_id, "to_trash_folder")
        _, f_ui = file_repo.add_file(
            folder_id=root_id, name="to_trash_file.txt", modif_date_ts=time.time(), file_hash="h_trash", size=200
        )
        trash_repo.soft_delete_item(fid, "folder")
        trash_repo.soft_delete_item(f_ui, "file")

        trashed = trash_repo.get_trashed_items()
        assert len(trashed["folders"]) >= 1
        assert len(trashed["files"]) >= 1

        results = trash_repo.empty_trash()
        assert isinstance(results, list)

        after = trash_repo.get_trashed_items()
        assert len(after["folders"]) == 0
        assert len(after["files"]) == 0

    def test_empty_trash_returns_deletion_results(self, trash_repo, folder_repo, file_repo, in_memory_db):
        tree = folder_repo.get_folder_tree()
        root_id = tree[0]["id"]

        _, ui = file_repo.add_file(
            folder_id=root_id, name="result_test.txt", modif_date_ts=time.time(), file_hash="h_result", size=100
        )
        trash_repo.soft_delete_item(ui, "file")
        results = trash_repo.empty_trash()
        assert len(results) >= 1
        assert any(r.get("file_id") is not None or r.get("orphan") is not None for r in results)


# ──────────────────────────────────────────────────────────────────────────────
# MetadataManager — get_file_chunks
# ──────────────────────────────────────────────────────────────────────────────


class TestMetadataGetFileChunks:
    @pytest.mark.asyncio
    async def test_no_map_msg_id_returns_empty(self, metadata_mgr, file_repo, in_memory_db):
        tree = FolderRepository(db_connection=in_memory_db.main_db).get_folder_tree()
        root_id = tree[0]["id"]
        file_id, _ = file_repo.add_file(
            folder_id=root_id, name="no_map.txt", modif_date_ts=time.time(), file_hash="h_nomap", size=10
        )
        client = AsyncMock()
        chunks = await metadata_mgr.get_file_chunks(client, 123, file_id)
        assert chunks == []

    @pytest.mark.asyncio
    async def test_with_map_msg_id_fetches_chunks(self, metadata_mgr, file_repo, in_memory_db):
        metadata_mgr.shared_state.group_id = 10001
        metadata_mgr.shared_state.group_id_map = {1: 10001}
        tree = FolderRepository(db_connection=in_memory_db.main_db).get_folder_tree()
        root_id = tree[0]["id"]
        file_id, _ = file_repo.add_file(
            folder_id=root_id, name="with_map.txt", modif_date_ts=time.time(), file_hash="h_map", size=100
        )
        map_packed_id = utils.encode_global_msg_id(1, 5001)
        file_repo.update_file_map_msg_id(file_id, map_packed_id)

        mock_map_data = {
            str(file_id): {
                "c": [
                    [1, utils.encode_global_msg_id(1, 1001), "hash1"],
                    [2, utils.encode_global_msg_id(1, 1002), "hash2"],
                ],
                "m": {},
            }
        }
        client = AsyncMock()
        with patch.object(metadata_mgr, "fetch_map_file", new_callable=AsyncMock, return_value=mock_map_data):
            chunks = await metadata_mgr.get_file_chunks(client, 123, file_id)
            assert len(chunks) == 2
            assert chunks[0] == [1, utils.encode_global_msg_id(1, 1001), "hash1"]


# ──────────────────────────────────────────────────────────────────────────────
# MetadataManager — handle_deletion
# ──────────────────────────────────────────────────────────────────────────────


class TestMetadataHandleDeletion:
    @pytest.mark.asyncio
    async def test_non_orphan_skipped(self, metadata_mgr):
        client = AsyncMock()
        deletion_results = [{"orphan": False, "file_id": 1, "map_msg_id_to_delete": None}]
        await metadata_mgr.handle_deletion(client, 10001, 123, deletion_results)
        client.delete_messages.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_orphan_triggers_cloud_deletion(self, metadata_mgr):
        metadata_mgr.shared_state.group_id = 10001
        metadata_mgr.shared_state.group_id_map = {1: 10001}
        client = AsyncMock()
        mock_map_data = {
            "100": {
                "c": [[1, utils.encode_global_msg_id(1, 2001), "h1"], [2, utils.encode_global_msg_id(1, 2002), "h2"]],
                "m": {"p": utils.encode_global_msg_id(1, 3001)},
            }
        }
        map_packed_id = utils.encode_global_msg_id(1, 5001)
        deletion_results = [
            {"orphan": True, "file_id": 100, "map_msg_id_to_delete": map_packed_id, "msg_ids_to_delete": []}
        ]
        with patch.object(metadata_mgr, "fetch_map_file", new_callable=AsyncMock, return_value=mock_map_data):
            await metadata_mgr.handle_deletion(client, 10001, 123, deletion_results)
            client.delete_messages.assert_awaited_once()
            deleted_ids = client.delete_messages.call_args[0][1]
            assert 5001 in deleted_ids
            assert 2001 in deleted_ids
            assert 2002 in deleted_ids
            assert 3001 in deleted_ids
