"""
Extended end-to-end integration tests for multi-step flows:
1. Trash empty flow: soft_delete → get_trashed → empty_trash → verify empty
2. Expired cleanup flow: soft_delete → age items → get_expired_items → verify list
3. Metadata upload → get_file_chunks round-trip
4. Metadata handle_deletion orchestration: orphan detection → cloud deletion
5. Auth QR login flow: connect → start_qr_login → callback
6. Auth password login flow: connect → submit_password → is_logged_in
7. Auth reset flow: connect → reset_client → verify new client
8. Trash restoration flow: soft_delete → restore → verify file back in parent
"""

import time
import pytest
from unittest.mock import MagicMock, AsyncMock, patch

from core_app.core import utils
from core_app.core.shared_state import SharedState
from core_app.core.errors import ErrorCode
from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository
from core_app.infrastructure.database.main_db.repositories.folder_repository import FolderRepository
from core_app.infrastructure.database.main_db.repositories.trash_repository import TrashRepository
from core_app.infrastructure.telegram.metadata_manager import MetadataManager
from core_app.application.auth.auth_service import AuthService


@pytest.fixture
def repos(in_memory_db):
    main_db = in_memory_db.main_db
    return {
        "file_repo": FileRepository(main_db),
        "folder_repo": FolderRepository(main_db),
        "trash_repo": TrashRepository(main_db),
    }


@pytest.fixture
def metadata_mgr(in_memory_db):
    state = SharedState()
    return MetadataManager(db_handler=in_memory_db.main_db, shared_state=state)


@pytest.fixture
def auth_service():
    state = SharedState()
    state.api_id = 12345
    state.api_hash = "test_hash"
    state.connection_emitter = MagicMock()
    return AuthService(shared_state=state)


class TestTrashEmptyFlow:
    def test_full_trash_empty_lifecycle(self, repos, in_memory_db):
        file_repo = repos["file_repo"]
        folder_repo = repos["folder_repo"]
        trash_repo = repos["trash_repo"]

        tree = folder_repo.get_folder_tree()
        root_id = tree[0]["id"]

        fid = folder_repo.add_folder(root_id, "trash_lifecycle_folder")
        _, f_ui = file_repo.add_file(
            folder_id=root_id,
            name="trash_lifecycle_file.txt",
            modif_date_ts=time.time(),
            file_hash="h_lifecycle",
            size=500,
        )

        trash_repo.soft_delete_item(fid, "folder")
        trash_repo.soft_delete_item(f_ui, "file")

        trashed = trash_repo.get_trashed_items()
        assert len(trashed["folders"]) >= 1
        assert len(trashed["files"]) >= 1

        results = trash_repo.empty_trash()
        assert isinstance(results, list)
        assert len(results) >= 1

        after = trash_repo.get_trashed_items()
        assert len(after["folders"]) == 0
        assert len(after["files"]) == 0


class TestExpiredCleanupFlow:
    def test_expired_items_detected_after_aging(self, repos, in_memory_db):
        file_repo = repos["file_repo"]
        folder_repo = repos["folder_repo"]
        trash_repo = repos["trash_repo"]

        tree = folder_repo.get_folder_tree()
        root_id = tree[0]["id"]

        _, f_ui = file_repo.add_file(
            folder_id=root_id, name="expire_test.txt", modif_date_ts=time.time(), file_hash="h_expire", size=100
        )
        trash_repo.soft_delete_item(f_ui, "file")

        cutoff = time.time() - (TrashRepository.TRASH_RETENTION_DAYS * 86400) - 1
        conn = in_memory_db.main_db._get_conn()
        conn.execute("UPDATE trash_metadata SET trashed_date = ? WHERE item_id = ?", (cutoff, f_ui))
        conn.commit()

        expired = trash_repo.get_expired_items()
        assert len(expired) == 1
        assert expired[0]["id"] == f_ui
        assert expired[0]["type"] == "file"

        results = trash_repo.empty_trash()
        assert len(results) >= 1

        after = trash_repo.get_trashed_items()
        assert len(after["files"]) == 0


class TestMetadataUploadChunkRoundTrip:
    @pytest.mark.asyncio
    async def test_save_map_and_get_chunks(self, metadata_mgr, repos, in_memory_db):
        metadata_mgr.shared_state.group_id = 10001
        metadata_mgr.shared_state.group_id_map = {1: 10001}
        file_repo = repos["file_repo"]
        tree = FolderRepository(db_connection=in_memory_db.main_db).get_folder_tree()
        root_id = tree[0]["id"]

        file_id, _ = file_repo.add_file(
            folder_id=root_id, name="chunk_rt.txt", modif_date_ts=time.time(), file_hash="h_chunk_rt", size=200
        )
        map_packed_id = utils.encode_global_msg_id(1, 7001)
        file_repo.update_file_map_msg_id(file_id, map_packed_id)

        c1 = utils.encode_global_msg_id(1, 3001)
        c2 = utils.encode_global_msg_id(1, 3002)
        c3 = utils.encode_global_msg_id(1, 3003)
        chunks_data = [
            [1, c1, "chunk_hash_1"],
            [2, c2, "chunk_hash_2"],
            [3, c3, "chunk_hash_3"],
        ]
        mock_map_data = {str(file_id): {"c": chunks_data, "m": {}}}

        client = AsyncMock()
        with patch.object(metadata_mgr, "fetch_map_file", new_callable=AsyncMock, return_value=mock_map_data):
            chunks = await metadata_mgr.get_file_chunks(client, 123, file_id)
            assert len(chunks) == 3
            assert chunks[0] == [1, c1, "chunk_hash_1"]
            assert chunks[2] == [3, c3, "chunk_hash_3"]


class TestMetadataHandleDeletionOrchestration:
    @pytest.mark.asyncio
    async def test_non_orphan_no_cloud_calls(self, metadata_mgr):
        client = AsyncMock()
        deletion_results = [{"orphan": False, "file_id": 1}]
        await metadata_mgr.handle_deletion(client, 10001, 123, deletion_results)
        client.delete_messages.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_orphan_triggers_full_deletion(self, metadata_mgr):
        metadata_mgr.shared_state.group_id = 10001
        metadata_mgr.shared_state.group_id_map = {1: 10001}
        client = AsyncMock()
        c1 = utils.encode_global_msg_id(1, 4001)
        c2 = utils.encode_global_msg_id(1, 4002)
        prev = utils.encode_global_msg_id(1, 5001)
        map_del = utils.encode_global_msg_id(1, 6001)
        mock_map_data = {"500": {"c": [[1, c1, "hash_a"], [2, c2, "hash_b"]], "m": {"p": prev}}}
        deletion_results = [{"orphan": True, "file_id": 500, "map_msg_id_to_delete": map_del, "msg_ids_to_delete": []}]
        with patch.object(metadata_mgr, "fetch_map_file", new_callable=AsyncMock, return_value=mock_map_data):
            await metadata_mgr.handle_deletion(client, 10001, 123, deletion_results)
            client.delete_messages.assert_awaited_once()
            deleted_ids = client.delete_messages.call_args[0][1]
            assert 6001 in deleted_ids
            assert 4001 in deleted_ids
            assert 4002 in deleted_ids
            assert 5001 in deleted_ids


class TestAuthQRLoginFlow:
    @pytest.mark.asyncio
    async def test_full_qr_login_flow(self, auth_service):
        mock_client = AsyncMock()
        mock_client.is_connected = MagicMock(return_value=True)

        mock_qr = AsyncMock()
        mock_qr.url = "https://t.me/login?token=qr_test_123"
        mock_client.qr_login.return_value = mock_qr
        auth_service.shared_state.client = mock_client
        auth_service.shared_state.create_background_task = MagicMock(side_effect=lambda coro: coro.close())

        event_log = []

        def on_event(data):
            event_log.append(data)

        result = await auth_service.start_qr_login(on_event)
        assert result["success"] is True
        assert "data:image/png;base64," in result["qr_url"]
        auth_service.shared_state.create_background_task.assert_called_once()


class TestAuthPasswordLoginFlow:
    @pytest.mark.asyncio
    async def test_password_login_sets_logged_in(self, auth_service):
        mock_client = AsyncMock()
        auth_service.shared_state.client = mock_client

        with patch.object(auth_service, "_save_api_credentials"):
            result = await auth_service.submit_password("my2fa_password")
        assert result["success"] is True
        assert auth_service.shared_state.is_logged_in is True

    @pytest.mark.asyncio
    async def test_password_login_with_invalid_password(self, auth_service):
        from telethon.errors import PasswordHashInvalidError

        mock_client = AsyncMock()
        mock_client.sign_in.side_effect = PasswordHashInvalidError(request=MagicMock())
        auth_service.shared_state.client = mock_client

        result = await auth_service.submit_password("wrong")
        assert result["success"] is False
        assert result["error_code"] == ErrorCode.INVALID_PASSWORD
        assert auth_service.shared_state.is_logged_in is False


class TestAuthResetFlow:
    @pytest.mark.asyncio
    async def test_reset_creates_new_client(self, auth_service):
        old_client = AsyncMock()
        old_client.is_connected = MagicMock(return_value=True)
        auth_service.shared_state.client = old_client

        with (
            patch("core_app.application.auth.auth_service.TelegramClient") as MockTC,
            patch("core_app.application.auth.auth_service.StringSession"),
        ):
            new_client = AsyncMock()
            MockTC.return_value = new_client
            result = await auth_service.reset_client_for_new_login_method()

        assert result["success"] is True
        old_client.disconnect.assert_awaited_once()
        assert auth_service.shared_state.client is new_client


class TestTrashRestorationFlow:
    def test_soft_delete_then_restore(self, repos, in_memory_db):
        file_repo = repos["file_repo"]
        folder_repo = repos["folder_repo"]
        trash_repo = repos["trash_repo"]

        tree = folder_repo.get_folder_tree()
        root_id = tree[0]["id"]

        _, f_ui = file_repo.add_file(
            folder_id=root_id, name="restore_test.txt", modif_date_ts=time.time(), file_hash="h_restore", size=75
        )

        trash_repo.soft_delete_item(f_ui, "file")
        trashed = trash_repo.get_trashed_items()
        assert any(f["id"] == f_ui for f in trashed["files"])

        trash_repo.restore_item(f_ui, "file")

        after = trash_repo.get_trashed_items()
        assert not any(f["id"] == f_ui for f in after["files"])

        contents = folder_repo.get_folder_contents(root_id)
        names = [f["name"] for f in contents["files"]]
        assert "restore_test.txt" in names
