"""
Exhaustive unit tests for TDrive application layer:
- auth/ (auth_service.py, session_manager.py)
- file_system/ (preview_cache_manager.py, defrag_worker.py)
- sync/ (sync_manager.py)
- transfer/ (transfer_service.py, transfer_controller.py)
"""

import os
import asyncio
import pytest
from unittest.mock import MagicMock, AsyncMock, patch

from core_app.application.auth.auth_service import AuthService
from core_app.application.auth.session_manager import SessionManager
from core_app.application.file_system.preview_cache_manager import PreviewCacheManager
from core_app.application.sync.sync_manager import SyncManager
from core_app.application.transfer.transfer_controller import TransferController

from core_app.core.shared_state import SharedState


class TestSessionManager:
    def test_get_session_path(self):
        path = SessionManager.get_session_path(123456)
        assert path.endswith("user_123456.session.enc")

    def test_save_and_load_session(self, tmp_path):
        api_id = 998877
        enc_path = tmp_path / f"user_{api_id}.session.enc"

        mock_session = MagicMock()
        mock_session.save = MagicMock(return_value="valid_mock_session_str")

        with (
            patch.object(SessionManager, "get_session_path", return_value=str(enc_path)),
            patch("core_app.application.auth.session_manager.StringSession") as mock_string_session_cls,
        ):
            mock_session_inst = MagicMock()
            mock_session_inst.save = MagicMock(return_value="valid_mock_session_str")
            mock_string_session_cls.return_value = mock_session_inst

            SessionManager.save_session(mock_session, api_id)
            assert os.path.exists(enc_path)

            loaded_session = SessionManager.load_session(api_id)
            assert loaded_session is not None
            assert loaded_session.save() == "valid_mock_session_str"

    def test_load_non_existent_session(self, tmp_path):
        with patch.object(SessionManager, "get_session_path", return_value=str(tmp_path / "non_existent.enc")):
            loaded = SessionManager.load_session(999)
            assert loaded is not None


class TestAuthService:
    @pytest.mark.asyncio
    async def test_check_startup_login_no_credentials(self, tmp_path):
        state = SharedState()
        auth = AuthService(state)
        with patch("os.path.exists", return_value=False):
            res = await auth.check_startup_login()
            assert res == {"logged_in": False}

    @pytest.mark.asyncio
    async def test_verify_api_credentials_success(self, mock_telethon_client):
        state = SharedState()
        auth = AuthService(state)

        mock_new_client = AsyncMock()
        mock_new_client.connect = AsyncMock()

        with patch("core_app.application.auth.auth_service.TelegramClient", return_value=mock_new_client):
            res = await auth.verify_api_credentials(12345, "hash123")
            assert res == {"success": True, "authorized": False}
            assert state.api_id == 12345
            assert state.api_hash == "hash123"

    @pytest.mark.asyncio
    async def test_send_code_request(self, mock_telethon_client):
        state = SharedState()
        state.client = mock_telethon_client
        auth = AuthService(state)

        mock_sent_code = MagicMock()
        mock_sent_code.phone_code_hash = "code_hash_123"
        mock_telethon_client.send_code_request = AsyncMock(return_value=mock_sent_code)

        res = await auth.send_code_request("+123456789")
        assert res == {"success": True}
        assert state.phone == "+123456789"
        assert state.phone_code_hash == "code_hash_123"

    @pytest.mark.asyncio
    async def test_submit_verification_code(self, mock_telethon_client, tmp_path):
        state = SharedState()
        state.client = mock_telethon_client
        state.api_id = 12345
        state.api_hash = "hash123"
        auth = AuthService(state)

        mock_telethon_client.sign_in = AsyncMock()

        with patch("builtins.open", patch("os.makedirs")):
            res = await auth.submit_verification_code("12345")
            assert res == {"success": True}
            assert state.is_logged_in is True

    @pytest.mark.asyncio
    async def test_perform_logout(self, mock_telethon_client):
        state = SharedState()
        state.client = mock_telethon_client
        state.is_logged_in = True
        state.api_id = 12345
        auth = AuthService(state)

        res = await auth.perform_logout()
        assert res == {"success": True}
        assert state.client is None
        assert state.is_logged_in is False


class TestSyncManager:
    def test_sync_manager_debounce_and_threshold(self):
        sm = SyncManager()
        loop = asyncio.new_event_loop()

        callback_called = False

        async def dummy_callback():
            nonlocal callback_called
            callback_called = True

        sm.set_callback(dummy_callback, loop)

        # Test adding score below threshold triggers timer
        sm.add_change(5)
        assert sm._score == 5

        # Test threshold trigger
        sm.add_change(20)
        # Score resets to 0 when sync triggered
        assert sm._score == 0

        sm.stop()
        loop.close()

    def test_sync_manager_busy_counter(self):
        sm = SyncManager()
        sm.set_busy(True)
        assert sm._busy_count == 1

        sm.set_busy(True)
        assert sm._busy_count == 2

        sm.set_busy(False)
        assert sm._busy_count == 1

        sm.set_busy(False)
        assert sm._busy_count == 0


class TestPreviewCacheManager:
    def test_preview_cache_manager_crud(self, tmp_path):
        db_path = str(tmp_path / "local_previews.db")
        pcm = PreviewCacheManager(db_path=db_path)
        raw_data = b"Hello, preview data content"

        pcm.put(content_id=1, data=raw_data, content_type="text", source_hash="hash_1", orig_size=len(raw_data))

        cached = pcm.get(1, expected_hash="hash_1")
        assert cached is not None
        assert cached["content_type"] == "text"
        assert cached["data"] == raw_data

        # Non existent key
        assert pcm.get(999) is None

        # Delete entry
        pcm.delete(1)
        assert pcm.get(1) is None


class TestTransferServiceAndController:
    def test_transfer_controller_basics(self, in_memory_db):
        ctrl = TransferController()

        ctrl.reset_zombie_tasks()
        incomplete = ctrl.get_incomplete_transfers()
        assert "uploads" in incomplete
        assert "downloads" in incomplete

    def test_transfer_service_concurrency_limit(self, web_bridge):
        service = web_bridge.service
        ts = service._transfer_service

        assert ts.concurrency_limit == 3
        ts.set_concurrency_limit(5)
        assert ts.concurrency_limit == 5

        config = ts.get_transfer_config()
        assert config["concurrencyLimit"] == 5
        assert config["chunkSize"] == 1024 * 1024 * 8
