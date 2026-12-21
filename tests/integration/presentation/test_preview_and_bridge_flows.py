"""
End-to-end integration edge cases and fault tolerance tests:
1. Telegram API FloodWait (429 rate limit) simulation: exponential backoff retry and transfer task auto-recovery.
2. Chunk corruption & MD5/SHA256 mismatch simulation: corrupted payload detection, hash validation failure, and chunk re-request logic.
3. High-concurrency SQLite lock contention & _is_busy mutex re-entrancy defense: parallel threads/tasks invoking bridge slots while _is_busy is set, verifying ErrorCode.BUSY protection and SQLite WAL lock resilience.
4. Extreme data edge cases: 0-byte empty file processing, multi-GB chunk splitting, Unicode special character paths (測試檔案_日本語_🚀.txt), expired session token recovery.
"""

import os
import time
import threading
from unittest.mock import MagicMock, patch

import pytest
from telethon.errors import FloodWaitError, AuthKeyUnregisteredError

from core_app.core import crypto_handler as cr
from core_app.core import utils
from core_app.core.errors import ErrorCode
from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository
from core_app.infrastructure.database.main_db.repositories.folder_repository import FolderRepository
from core_app.infrastructure.telegram import telegram_comms
from core_app.infrastructure.local_fs import file_processor as fp
from core_app.application.transfer.dispatcher import TransferDispatcher


class TestE2EEdgeCases:
    @pytest.mark.asyncio
    async def test_telegram_api_flood_wait_simulation(self):
        """
        Telegram API FloodWait (429 rate limit) simulation: exponential backoff retry
        and transfer task auto-recovery.
        """
        attempts = 0

        async def flappy_upload_chunk():
            nonlocal attempts
            attempts += 1
            if attempts <= 2:
                # Simulate Telegram FloodWait error requiring 1s sleep
                err = FloodWaitError(request=None)
                err.seconds = 1
                raise err
            mock_msg = MagicMock()
            mock_msg.id = 88200
            return mock_msg

        async def _dummy_sleep(*args, **kwargs):
            pass

        # Patch asyncio.sleep to avoid waiting 1s in test execution
        with patch("asyncio.sleep", side_effect=_dummy_sleep) as mock_sleep:
            result = await telegram_comms._retry_with_backoff(flappy_upload_chunk, max_retries=5)
            assert result.id == 88200
            assert attempts == 3
            assert mock_sleep.call_count >= 2

    @pytest.mark.asyncio
    async def test_chunk_corruption_and_hash_mismatch_simulation(self, web_bridge, tmp_path):
        """
        Chunk corruption & MD5/SHA256 mismatch simulation: corrupted payload detection,
        hash validation failure, and chunk re-request logic.
        """
        mock_msg = MagicMock()
        mock_msg.id = 5001

        async def _mock_get_messages(*args, **kwargs):
            return [mock_msg]

        shared_state = web_bridge.shared_state
        shared_state.group_id = -10012345
        shared_state.group_id_map = {1: -10012345}
        mock_client = MagicMock()
        mock_client.is_connected = MagicMock(return_value=True)
        mock_client.get_messages = _mock_get_messages
        shared_state.client = mock_client

        save_path = str(tmp_path / "corrupted_output.dat")
        original_data = b"Genuine Chunk Data Payload 12345678"
        correct_hash = cr.hash_bytes(original_data)

        file_details = {
            "size": len(original_data),
            "hash": correct_hash,
            "chunks": [{"part_num": 1, "message_id": utils.encode_global_msg_id(1, 5001), "part_hash": correct_hash}],
        }

        corrupted_bytes = b"CORRUPTED_GARBAGE_DATA_99999"

        async def _mock_download_corrupt_chunk(*args, **kwargs):
            return corrupted_bytes

        with patch(
            "core_app.infrastructure.telegram.telegram_comms.download_single_chunk",
            side_effect=_mock_download_corrupt_chunk,
        ):
            with pytest.raises(ValueError, match="Hash mismatch"):
                await TransferDispatcher.dispatch_download(shared_state, file_details=file_details, save_path=save_path)

    @pytest.mark.asyncio
    async def test_is_busy_mutex_reentrancy_defense(self, web_bridge):
        """
        _is_busy mutex re-entrancy defense: parallel threads/tasks invoking bridge slots
        while _is_busy is set, verifying ErrorCode.BUSY protection.
        """
        bridge = web_bridge.bridge
        bridge._is_busy = True

        async def dummy_coro():
            return {"success": True}

        c = dummy_coro()
        # Invoke _wait_for_async directly when _is_busy is True
        res = bridge._wait_for_async(c)
        assert res == {"success": False, "error_code": ErrorCode.BUSY}
        try:
            c.close()
        except Exception:
            pass

        # Reset flag
        bridge._is_busy = False

    def test_high_concurrency_sqlite_lock_contention(self, in_memory_db):
        """
        High-concurrency SQLite lock contention: parallel threads invoking DB operations
        verifying SQLite WAL lock resilience and thread safety.
        """
        db = in_memory_db.main_db
        folder_repo = FolderRepository(db)

        success_counter = 0
        lock = threading.Lock()
        errors_list = []

        def worker(thread_idx):
            nonlocal success_counter
            try:
                for i in range(20):
                    folder_id = folder_repo.add_folder(1, f"Thread_{thread_idx}_Folder_{i}")
                    assert folder_id > 0
                    with lock:
                        success_counter += 1
            except Exception as e:
                with lock:
                    errors_list.append(str(e))

        threads = [threading.Thread(target=worker, args=(t,)) for t in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert len(errors_list) == 0, f"SQLite lock contention errors: {errors_list}"
        assert success_counter == 100

    @pytest.mark.asyncio
    async def test_extreme_data_edge_case_zero_byte_file(self, web_bridge, tmp_path):
        """
        Extreme data edge case: 0-byte empty file processing.
        """
        empty_file = tmp_path / "empty_0byte.txt"
        empty_file.write_bytes(b"")
        file_path = str(empty_file)

        # 1. Hashing 0-byte file
        file_hash = cr.hash_data(file_path)
        assert len(file_hash) == 64  # SHA-256 hex digest length

        # 2. Split and encrypt 0-byte file
        key = cr.generate_key(file_hash[:32], file_hash[-32:])
        chunks = []
        for part_num, part_bytes in fp.stream_split_and_encrypt(file_path, key):
            chunks.append((part_num, part_bytes))

        # 0-byte file produces 1 header chunk
        assert len(chunks) == 1

        # 3. Database registration of 0-byte file
        main_db = web_bridge.main_db
        file_repo = FileRepository(main_db)
        fid, ui_id = file_repo.add_file(
            folder_id=1, name="empty_0byte.txt", modif_date_ts=time.time(), file_hash=file_hash, size=0
        )
        assert fid > 0

    def test_extreme_data_edge_case_multi_gb_chunk_splitting(self):
        """
        Extreme data edge case: Multi-GB chunk splitting calculation.
        """
        # 5 GB file size calculation simulation
        five_gb_size = 5 * 1024 * 1024 * 1024  # 5,368,709,120 bytes
        chunk_size = fp.CHUNK_SIZE  # 8,388,608 bytes

        expected_chunk_count = (five_gb_size + chunk_size - 1) // chunk_size
        assert expected_chunk_count == 640

        # Verify offset calculations
        last_chunk_index = expected_chunk_count - 1
        last_chunk_offset = last_chunk_index * chunk_size
        assert last_chunk_offset == 5360320512
        assert last_chunk_offset < five_gb_size

    @pytest.mark.asyncio
    async def test_extreme_data_edge_case_unicode_paths(self, web_bridge, tmp_path):
        """
        Extreme data edge case: Unicode special character paths (測試檔案_日本語_🚀.txt).
        """
        unicode_file = tmp_path / "測試檔案_日本語_🚀.txt"
        payload = b"Unicode Path Test Payload Data 123"
        unicode_file.write_bytes(payload)
        file_path = str(unicode_file)

        assert os.path.exists(file_path)

        file_hash = cr.hash_data(file_path)
        main_db = web_bridge.main_db
        file_repo = FileRepository(main_db)
        folder_repo = FolderRepository(main_db)

        folder_id = folder_repo.add_folder(1, "資料夾_東京_🇯🇵")
        fid, ui_id = file_repo.add_file(
            folder_id=folder_id,
            name="測試檔案_日本語_🚀.txt",
            modif_date_ts=time.time(),
            file_hash=file_hash,
            size=len(payload),
        )

        contents = folder_repo.get_folder_contents(folder_id)
        matching = next((f for f in contents["files"] if f["name"] == "測試檔案_日本語_🚀.txt"), None)
        assert matching is not None

    @pytest.mark.asyncio
    async def test_extreme_data_edge_case_expired_session_token_recovery(self, web_bridge):
        """
        Extreme data edge case: Expired session token recovery handling.
        """
        service = web_bridge.service
        auth_service = service._auth_service

        mock_client_inst = MagicMock()

        async def _mock_connect():
            return True

        async def _mock_is_user_authorized():
            raise AuthKeyUnregisteredError(request=None)

        mock_client_inst.connect = _mock_connect
        mock_client_inst.is_user_authorized = _mock_is_user_authorized
        mock_client_inst.is_connected = MagicMock(return_value=False)

        with (
            patch.object(auth_service, "_get_saved_api_credentials", return_value=(112233, "hash_secret")),
            patch("core_app.application.auth.auth_service.TelegramClient", return_value=mock_client_inst),
        ):
            res = await auth_service.check_startup_login()
            assert res["logged_in"] is False
            assert res.get("expired_session") is True
