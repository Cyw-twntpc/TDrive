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
from core_app.core import crypto_handler as cr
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

    def test_chunk_lru_prioritizes_head_chunks_until_head_quota(self, tmp_path):
        clock = {"t": 0.0}

        def wall_clock():
            clock["t"] += 1.0
            return clock["t"]

        pcm = PreviewCacheManager(
            db_path=str(tmp_path / "previews.db"),
            max_total_cache_bytes=10_000,
            category_quotas={"video_chunk": 1000},
            min_free_disk_bytes=0,
            clock=lambda: clock["t"],
            wall_clock=wall_clock,
        )
        try:
            data = b"x" * 100
            key = cr.generate_key("h" * 32, "h" * 32)
            # 128-byte encrypted chunk size; 40% of 1000-byte quota is 400 bytes.
            assert pcm.put_chunk(1, 0, cr.encrypt(data, key), "video_chunk", "h" * 64, len(data))
            for idx in range(2, 8):
                assert pcm.put_chunk(
                    idx, 1, cr.encrypt(data, key), "video_chunk", "h" * 64, len(data)
                )

            # Adding one more non-head chunk spills quota; oldest non-head (content 2) is evicted before head (content 1).
            assert pcm.put_chunk(8, 1, cr.encrypt(data, key), "video_chunk", "h" * 64, len(data))
            assert pcm.get_chunk(1, 0, "h" * 64) == data
            assert pcm.get_chunk(2, 1, "h" * 64) is None
            assert pcm.get_chunk(8, 1, "h" * 64) == data

            # Once head chunks exceed the 40% head quota, oldest head chunks become evictable too.
            for content_id in range(10, 18):
                assert pcm.put_chunk(
                    content_id, 0, cr.encrypt(data, key), "video_chunk", "h" * 64, len(data)
                )
            assert pcm.get_chunk(1, 0, "h" * 64) is None
            assert pcm.get_chunk(17, 0, "h" * 64) == data
        finally:
            pcm.close()

    def test_get_chunk_slice_reads_only_requested_subblocks(self, tmp_path):
        pcm = PreviewCacheManager(db_path=str(tmp_path / "previews.db"), min_free_disk_bytes=0)
        try:
            file_hash = "a" * 64
            key = cr.generate_key(file_hash[:32], file_hash[-32:])
            plaintext = b"P" * cr.SUBBLOCK_PLAINTEXT_SIZE + b"Q" * 1234
            encrypted = cr.encrypt_subblocked(plaintext, key)
            assert pcm.put_chunk(7, 0, encrypted, "video_chunk", file_hash, len(plaintext))

            assert pcm.get_chunk_slice(7, 0, file_hash, 0, 0) == plaintext[: cr.SUBBLOCK_PLAINTEXT_SIZE]
            assert pcm.get_chunk_slice(7, 0, file_hash, 1, 1) == plaintext[cr.SUBBLOCK_PLAINTEXT_SIZE:]
            assert pcm.get_chunk_slice(7, 0, "b" * 64, 0, 0) is None

            legacy_payload = b"legacy-chunk"
            assert pcm.put_chunk(8, 0, cr.encrypt(legacy_payload, key), "video_chunk", file_hash, len(legacy_payload))
            assert pcm.get_chunk_slice(8, 0, file_hash, 0, 0) is None
            assert pcm.get_chunk(8, 0, file_hash) == legacy_payload
        finally:
            pcm.close()

    def test_chunk_map_cache_encrypts_isolates_senders_and_clears(self, tmp_path):
        import sqlite3

        pcm = PreviewCacheManager(db_path=str(tmp_path / "previews.db"), min_free_disk_bytes=0)
        try:
            # JSON object keys round-trip as strings, matching cloud map wire format.
            map_data = {"1": 1001, "2": 2002}
            hints = {"10001:9701": (7001, True)}
            assert pcm.put_chunk_map(55, 111, map_data, hints) is True

            loaded = pcm.get_chunk_map(55, 111)
            assert loaded is not None
            assert loaded[0] == map_data
            assert loaded[1] == hints

            # Wrong api_id must not decrypt the entry and removes the stale row.
            assert pcm.get_chunk_map(55, 222) is None
            assert pcm.get_chunk_map(55, 111) is None

            assert pcm.put_chunk_map(56, 111, map_data, hints) is True
            pcm.update_chunk_map_senders(56, 111, {"10001:9801": (7002, False)})
            merged = pcm.get_chunk_map(56, 111)
            assert merged is not None
            assert merged[1] == {"10001:9701": (7001, True), "10001:9801": (7002, False)}

            # Corrupt ciphertext fails open and removes the row.
            conn = sqlite3.connect(str(tmp_path / "previews.db"))
            conn.execute("UPDATE chunk_map_cache SET payload = ? WHERE map_msg_id = ?", (sqlite3.Binary(b"bad"), 56))
            conn.commit()
            conn.close()
            assert pcm.get_chunk_map(56, 111) is None
            assert pcm.put_chunk_map(57, 111, map_data) is True

            cleared = pcm.clear_all()
            assert cleared["cleared_entries"] >= 0
            assert pcm.get_chunk_map(57, 111) is None
        finally:
            pcm.close()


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
