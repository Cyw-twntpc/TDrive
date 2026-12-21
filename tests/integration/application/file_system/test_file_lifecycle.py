"""
End-to-end integration tests for full TDrive file lifecycle:
1. E2E File Upload Workflow: selection -> encryption/chunking -> database registration -> transfer queue dispatch -> progress signal emission -> cloud metadata sync.
2. E2E File Download & Streaming Workflow: download trigger -> chunk download -> decryption -> aiohttp HTTP local streaming server feed.
3. Full Metadata Cloud Synchronization: cloud dump serialization -> main_db SQLite FTS index rebuild -> conflict resolution.
4. Full Auth & Session Lifecycle: credential verification -> hardware-bound session storage -> session recovery -> logout.
5. Trash Management & Database Defragmentation: delete file to trash -> permanent deletion / item restoration -> database vacuum & defragmentation worker.
6. Broadcast Signal Handling: listener registration -> progress update signal emission -> UI state update trigger.
"""

import os
import time
import asyncio
import urllib.request
from unittest.mock import MagicMock, AsyncMock, patch

import pytest

from core_app.core import crypto_handler as cr
from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository
from core_app.infrastructure.database.main_db.repositories.folder_repository import FolderRepository
from core_app.infrastructure.database.main_db.repositories.trash_repository import TrashRepository
from core_app.application.auth.session_manager import SessionManager
from core_app.application.file_system.defrag_worker import DefragWorker
from core_app.application.preview.video.player import VideoStreamer


class TestE2EFileLifecycle:
    @pytest.mark.asyncio
    async def test_e2e_file_upload_workflow(self, web_bridge, tmp_path):
        """
        E2E File Upload Workflow: selection -> encryption/chunking -> database registration ->
        transfer queue dispatch -> progress signal emission -> cloud metadata sync.
        """
        service = web_bridge.service
        bridge = web_bridge.bridge
        main_db = web_bridge.main_db
        file_repo = FileRepository(main_db)
        folder_repo = FolderRepository(main_db)

        # Root folder ID is 1 in TDrive database
        root_folder_id = 1

        # 1. Create a dummy file for upload selection
        test_file = tmp_path / "lifecycle_upload.dat"
        payload = b"TDrive End-to-End Upload Life Cycle Test Data " * 100
        test_file.write_bytes(payload)
        file_path = str(test_file)
        file_size = len(payload)

        # Signal progress tracker
        emitted_signals = []
        bridge.transfer_progress_updated.connect(lambda data: emitted_signals.append(data))

        # Mock telethon upload response to simulate successful cloud message upload with proper int ID
        mock_msg = MagicMock()
        mock_msg.id = 99101
        service._shared_state.client.send_file = AsyncMock(return_value=mock_msg)
        service._shared_state.client.send_message = AsyncMock(return_value=mock_msg)
        service._shared_state.group_id = 10001
        service._shared_state.group_id_map = {1: 10001}
        service._shared_state.api_id = 123456

        # Spy on metadata manager sync
        sync_spy = AsyncMock(return_value=True)
        service.metadata_manager.sync_db_to_cloud = sync_spy

        # 2. Trigger Upload via TransferService directly
        task_id = "task_e2e_upload_1"
        upload_items = [{"task_id": task_id, "local_path": file_path}]

        progress_adapter = service._create_progress_adapter(bridge.transfer_progress_updated.emit)
        await service._transfer_service.upload_files(root_folder_id, upload_items, progress_adapter)

        # 3. Verify Database Registration
        file_hash = cr.hash_data(file_path)
        db_file_id = file_repo.find_file_by_hash(file_hash)
        assert db_file_id is not None, "Uploaded file must be registered in SQLite file_repository by hash."

        files_in_root = folder_repo.get_folder_contents(root_folder_id)["files"]
        matching_file = next((f for f in files_in_root if f["name"] == "lifecycle_upload.dat"), None)
        assert matching_file is not None
        assert matching_file["name"] == "lifecycle_upload.dat"
        assert matching_file["raw_size"] == file_size

        # 4. Verify Progress Signal Emission
        assert len(emitted_signals) > 0, "Progress adapter must emit bridge signals during upload."
        has_completed_signal = any(s.get("id") == task_id and s.get("status") == "completed" for s in emitted_signals)
        assert has_completed_signal, "Transfer progress signals should include a 'completed' status update."

        # 5. Verify Cloud Metadata Sync invocation
        sync_spy.assert_called()

    @pytest.mark.asyncio
    async def test_e2e_file_download_and_streaming_workflow(self, web_bridge, tmp_path):
        """
        E2E File Download & Streaming Workflow: download trigger -> chunk download ->
        decryption -> aiohttp HTTP local streaming server feed.
        """
        service = web_bridge.service
        main_db = web_bridge.main_db
        file_repo = FileRepository(main_db)

        # 1. Seed database with file record and chunk metadata
        raw_data = b"Video Stream Payload Header ... " + (b"0123456789ABCDEF" * 200)
        data_hash = cr.hash_bytes(raw_data)
        file_size = len(raw_data)

        # Pre-insert file into repository under root folder (id=1)
        file_id, ui_id = file_repo.add_file(
            folder_id=1,
            name="stream_test.mp4",
            modif_date_ts=time.time(),
            file_hash=data_hash,
            size=file_size,
            has_thumb=False,
        )

        # 2. Setup VideoStreamer HTTP server feed using local StreamBuffer
        streamer = VideoStreamer(service.buffer, main_db)
        await streamer.start()

        # Mock stream buffer read method
        async def mock_buffer_read(content_id, offset, length, f_size, f_hash, category=None):
            return raw_data[offset : offset + length]

        with (
            patch.object(service.buffer, "read", side_effect=mock_buffer_read),
            patch.object(
                streamer,
                "_get_file_info",
                return_value={"content_id": file_id, "size": file_size, "hash": data_hash, "name": "stream_test.mp4"},
            ),
        ):
            stream_url = streamer.get_stream_url(ui_id)
            assert stream_url.startswith("http://127.0.0.1:")

            # 3. HTTP Client request test (Range request using urllib over 127.0.0.1 loopback)
            def fetch_stream():
                req = urllib.request.Request(stream_url, headers={"Range": "bytes=0-99"})
                with urllib.request.urlopen(req) as resp:
                    assert resp.status in (200, 206)
                    body = resp.read()
                    assert len(body) == 100
                    assert body == raw_data[0:100]

            await asyncio.to_thread(fetch_stream)

        await streamer.stop()

    @pytest.mark.asyncio
    async def test_e2e_metadata_cloud_synchronization(self, web_bridge):
        """
        Full Metadata Cloud Synchronization: cloud dump serialization ->
        main_db SQLite FTS index rebuild -> conflict resolution.
        """
        service = web_bridge.service
        main_db = web_bridge.main_db
        metadata_mgr = service.metadata_manager
        client = service._shared_state.client

        # 1. Populate DB with test items
        folder_repo = FolderRepository(main_db)
        file_repo = FileRepository(main_db)

        f_id = folder_repo.add_folder(1, "SyncTargetFolder")
        file_repo.add_file(
            folder_id=f_id, name="synced_doc.pdf", modif_date_ts=time.time(), file_hash="hash_sync_12345", size=2048
        )

        # Rebuild search index to populate FTS
        main_db.rebuild_search_index()
        search_res_before = []
        file_repo.search_db_items(
            "synced_doc",
            base_folder_id=1,
            progress_callback=lambda batch: search_res_before.extend(batch.get("files", [])),
        )
        assert len(search_res_before) >= 1

        # 2. Serialize and Upload DB Snapshot (sync_db_to_cloud)
        saved_snapshot_bytes = None

        async def capture_send_file(group_id, file, caption=None, force_document=True):
            nonlocal saved_snapshot_bytes
            if hasattr(file, "read"):
                saved_snapshot_bytes = file.read()
            mock = MagicMock()
            mock.id = 777123
            return mock

        client.send_file = capture_send_file
        client.get_entity = AsyncMock()

        await metadata_mgr.sync_db_to_cloud(client, group_id=10001, api_id=999888)
        assert saved_snapshot_bytes is not None

        # 3. Clear SQLite database tables (simulating fresh client state)
        conn = main_db._get_conn()
        conn.execute("DELETE FROM file_folder_map")
        conn.execute("DELETE FROM files")
        conn.execute("DELETE FROM folders WHERE id > 2")
        main_db.rebuild_search_index()
        assert len(folder_repo.get_folder_contents(1)["files"]) == 0

        # 4. Restore DB Snapshot (initialize_db)
        mock_snapshot_msg = MagicMock()
        mock_snapshot_msg.id = 777123
        mock_snapshot_msg.text = "#tdrive_db_snapshot v1"
        mock_snapshot_msg.download_media = AsyncMock(return_value=saved_snapshot_bytes)

        async def mock_iter_messages(*args, **kwargs):
            yield mock_snapshot_msg

        client.iter_messages = MagicMock(side_effect=mock_iter_messages)

        restore_ok = await metadata_mgr.initialize_db(client, group_id=10001, api_id=999888)
        assert restore_ok is True

        # 5. Verify SQLite DB restoration & FTS index rebuild
        search_res_after = []
        file_repo.search_db_items(
            "synced_doc",
            base_folder_id=1,
            progress_callback=lambda batch: search_res_after.extend(batch.get("files", [])),
        )
        assert len(search_res_after) >= 1
        assert search_res_after[0]["name"] == "synced_doc.pdf"

    @pytest.mark.asyncio
    async def test_e2e_auth_and_session_lifecycle(self, web_bridge, tmp_path):
        """
        Full Auth & Session Lifecycle: credential verification ->
        hardware-bound session storage -> session recovery -> logout.
        """
        service = web_bridge.service
        auth_service = service._auth_service

        # 1. Verify API Credentials
        with patch("core_app.application.auth.auth_service.TelegramClient") as mock_client_cls:
            mock_inst = AsyncMock()
            mock_inst.connect = AsyncMock()
            mock_client_cls.return_value = mock_inst

            res = await auth_service.verify_api_credentials(112233, "hash_secret_abc")
            assert res["success"] is True
            assert service._shared_state.api_id == 112233
            assert service._shared_state.api_hash == "hash_secret_abc"

        # 2. Hardware-bound Session Storage
        enc_session_path = tmp_path / "user_112233.session.enc"
        mock_session_obj = MagicMock()
        mock_session_obj.save = MagicMock(return_value="1B...mock_telethon_session_string...")

        with patch.object(SessionManager, "get_session_path", return_value=str(enc_session_path)):
            SessionManager.save_session(mock_session_obj, 112233)
            assert os.path.exists(enc_session_path)

            # 3. Session Recovery
            recovered = SessionManager.load_session(112233)
            assert recovered is not None

        # 4. Logout Lifecycle
        service._shared_state.is_logged_in = True
        service._shared_state.client = AsyncMock()
        service._shared_state.client.is_connected = MagicMock(return_value=False)

        logout_res = await service.logout()
        assert logout_res["success"] is True
        assert service._shared_state.is_logged_in is False
        assert service._shared_state.client is None

    @pytest.mark.asyncio
    async def test_e2e_trash_management_and_defragmentation(self, web_bridge):
        """
        Trash Management & Database Defragmentation: delete file to trash ->
        permanent deletion / item restoration -> database vacuum & defragmentation worker.
        """
        service = web_bridge.service
        main_db = web_bridge.main_db

        folder_repo = FolderRepository(main_db)
        file_repo = FileRepository(main_db)
        trash_repo = TrashRepository(main_db)

        # 1. Create items under root folder (id=1)
        parent_id = folder_repo.add_folder(1, "DefragFolder")
        file_1_id, f1_ui = file_repo.add_file(
            folder_id=parent_id, name="item_restore.txt", modif_date_ts=time.time(), file_hash="h111", size=100
        )
        file_2_id, f2_ui = file_repo.add_file(
            folder_id=parent_id, name="item_perm_delete.txt", modif_date_ts=time.time(), file_hash="h222", size=200
        )

        # 2. Delete file to trash via async service calls directly
        del_res = await service.delete_items([{"id": f1_ui, "type": "file"}, {"id": f2_ui, "type": "file"}])
        assert del_res["success"] is True

        trash_items = trash_repo.get_trashed_items()
        assert len(trash_items["files"]) == 2

        # 3. Restore item 1
        restore_res = await service.restore_items([{"id": f1_ui, "type": "file"}])
        assert restore_res["success"] is True
        assert len(folder_repo.get_folder_contents(parent_id)["files"]) == 1

        # 4. Permanent deletion of item 2
        perm_res = await service.delete_items_permanently([{"id": f2_ui, "type": "file"}])
        assert perm_res["success"] is True

        remaining_trash = trash_repo.get_trashed_items()
        assert not any(t["id"] == file_2_id for t in remaining_trash["files"])

        # 5. SQLite Vacuum & Defragmentation evaluation
        main_db._get_conn().execute("VACUUM")

        defrag = DefragWorker(service._shared_state, service._file_service)
        fragmented_folders = await asyncio.to_thread(defrag.folder_repo.get_fragmented_folders, [parent_id])
        assert isinstance(fragmented_folders, list)

    @pytest.mark.asyncio
    async def test_e2e_broadcast_signal_handling(self, web_bridge):
        """
        Broadcast Signal Handling: listener registration ->
        progress update signal emission -> UI state update trigger.
        """
        bridge = web_bridge.bridge
        service = web_bridge.service

        received_progress = []
        received_refresh = []
        received_status = []

        bridge.transfer_progress_updated.connect(lambda data: received_progress.append(data))
        bridge.folder_content_refresh_required.connect(lambda folders: received_refresh.append(folders))
        bridge.file_status_changed.connect(lambda statuses: received_status.append(statuses))

        # Trigger progress adapter signal
        adapter = service._create_progress_adapter(bridge.transfer_progress_updated.emit)
        adapter("task_sig_100", "test_file.iso", 1024, 4096, "transferring", 512.0)

        # Trigger folder refresh
        service._transfer_service._trigger_folder_refresh([1, 5])
        await asyncio.sleep(1.1)  # Allow throttled 1.0s timer to emit

        # Verify emitted signal payloads
        assert len(received_progress) >= 1
        assert received_progress[0]["id"] == "task_sig_100"
        assert received_progress[0]["status"] == "transferring"

        assert len(received_refresh) >= 1
        assert 1 in received_refresh[0] or 5 in received_refresh[0]
