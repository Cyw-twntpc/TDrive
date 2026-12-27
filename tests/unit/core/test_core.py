"""
Exhaustive unit tests for TDrive core modules:
- crypto_handler.py
- errors.py
- settings_manager.py
- shared_state.py
- logger_config.py
- utils.py
"""

import os
import json
import logging
import asyncio
import pytest
from unittest.mock import MagicMock, AsyncMock, patch

from core_app.core.crypto_handler import (
    generate_key_from_api_id,
    _get_encryption_key,
    encrypt_secure_data,
    decrypt_secure_data,
    hash_data,
    hash_bytes,
    generate_key,
    encrypt,
    decrypt,
)
from core_app.core.errors import (
    TDriveError,
    PathNotFoundError,
    ItemAlreadyExistsError,
    InvalidNameError,
    InvalidOperationError,
    ErrorCode,
)
from core_app.core.settings_manager import SettingsManager
from core_app.core.shared_state import SharedState
from core_app.core.logger_config import JSONFormatter, OneTimeFilter, setup_logging
from core_app.core.utils import check_path_exists, ensure_extracted, ensure_client_connected


class TestCryptoHandler:
    def test_generate_key_from_api_id(self):
        key1 = generate_key_from_api_id("123456")
        key2 = generate_key_from_api_id("123456")
        key3 = generate_key_from_api_id("654321")
        assert len(key1) == 32
        assert key1 == key2
        assert key1 != key3

    def test_generate_key(self):
        key1 = generate_key("password123", "salt_val")
        key2 = generate_key("password123", "salt_val")
        key3 = generate_key("password123", "different_salt")
        assert len(key1) == 32
        assert key1 == key2
        assert key1 != key3

    def test_encrypt_decrypt_bytes_roundtrip(self):
        key = generate_key("my_secret_pass", "salt")
        plaintext = b"Hello, TDrive Crypto!"
        encrypted = encrypt(plaintext, key)
        assert encrypted != plaintext
        decrypted = decrypt(encrypted, key)
        assert decrypted == plaintext

    def test_decrypt_invalid_ciphertext_raises_valueerror(self):
        key = generate_key("my_secret_pass", "salt")
        plaintext = b"Test payload"
        encrypted = encrypt(plaintext, key)

        # Corrupt the payload ciphertext
        corrupted = encrypted[:-2] + b"XX"
        with pytest.raises(ValueError, match="Decryption failed"):
            decrypt(corrupted, key)

    def test_encrypt_decrypt_secure_data_roundtrip(self):
        api_id = "998877"
        data = {"api_id": 998877, "api_hash": "abc123hash", "phone": "+123456789"}
        encrypted_str = encrypt_secure_data(data, api_id)
        assert isinstance(encrypted_str, str)

        decrypted = decrypt_secure_data(encrypted_str, api_id)
        assert decrypted == data

    def test_decrypt_secure_data_corrupted_payload_returns_none(self):
        api_id = "998877"
        data = {"secret": "value"}
        encrypted_str = encrypt_secure_data(data, api_id)

        # Invalid base64 or corrupted content
        assert decrypt_secure_data("invalid_base64_???", api_id) is None
        assert decrypt_secure_data(encrypted_str[:-4] + "AAAA", api_id) is None

    def test_decrypt_secure_data_wrong_api_id_returns_none(self):
        api_id = "998877"
        wrong_api_id = "112233"
        data = {"key": "value"}
        encrypted_str = encrypt_secure_data(data, api_id)

        decrypted = decrypt_secure_data(encrypted_str, wrong_api_id)
        assert decrypted is None

    def test_hash_bytes_and_hash_data(self, tmp_path):
        sample_bytes = b"TDrive test file content 12345"
        expected_hash = hash_bytes(sample_bytes)
        assert len(expected_hash) == 64

        file_path = tmp_path / "sample.txt"
        file_path.write_bytes(sample_bytes)

        file_hash = hash_data(str(file_path))
        assert file_hash == expected_hash

    def test_get_encryption_key_hardware_id_fallback(self):
        ring = {}

        def fake_get(service, key):
            return ring.get((service, key))

        def fake_set(service, key, val):
            ring[(service, key)] = val

        with (
            patch("machineid.id", side_effect=Exception("Hardware ID unavailable")),
            patch("keyring.get_password", side_effect=fake_get),
            patch("keyring.set_password", side_effect=fake_set),
        ):
            key1 = _get_encryption_key("12345")
            key2 = _get_encryption_key("12345")
            assert len(key1) == 32
            assert key1 == key2
            assert ("TDrive", "crypto_fallback_hwid") in ring

            payload = {"api_id": 12345, "api_hash": "hash_xyz"}
            token = encrypt_secure_data(payload, "12345")
            assert decrypt_secure_data(token, "12345") == payload

    def test_hash_data_multi_mb_file(self, tmp_path):
        payload = b"ABCD1234" * (200 * 1024)  # ~1.6 MB (> 1 MB buffer)
        file_path = tmp_path / "large.bin"
        file_path.write_bytes(payload)
        assert hash_data(str(file_path)) == hash_bytes(payload)


class TestErrors:
    def test_tdrive_error_hierarchy(self):
        assert issubclass(PathNotFoundError, TDriveError)
        assert issubclass(ItemAlreadyExistsError, TDriveError)
        assert issubclass(InvalidNameError, TDriveError)
        assert issubclass(InvalidOperationError, TDriveError)

        err = PathNotFoundError("Path missing")
        assert str(err) == "Path missing"

    def test_error_code_constants(self):
        assert ErrorCode.PATH_NOT_FOUND == "PATH_NOT_FOUND"
        assert ErrorCode.ITEM_ALREADY_EXISTS == "ITEM_ALREADY_EXISTS"
        assert ErrorCode.INVALID_OPERATION == "INVALID_OPERATION"
        assert ErrorCode.DB_READ_FAILED == "DB_READ_FAILED"
        assert ErrorCode.CONNECTION_FAILED == "CONNECTION_FAILED"
        assert ErrorCode.INTERNAL_ERROR == "INTERNAL_ERROR"
        assert ErrorCode.BUSY == "BUSY"
        assert ErrorCode.CANCELLED == "CANCELLED"
        assert ErrorCode.INVALID_API_CREDENTIALS == "INVALID_API_CREDENTIALS"


class TestSettingsManager:
    def test_default_settings(self, tmp_path):
        mgr = SettingsManager(settings_dir=str(tmp_path), settings_filename="settings.json")
        assert mgr.get("language") == "en-US"
        assert mgr.get("languageExplicit") is False
        assert mgr.get("theme") == "light"
        assert mgr.get("useDefaultDownloadPath") is False
        assert mgr.get("maxConcurrentTransfers") == 3

    def test_get_all_and_get(self, tmp_path):
        mgr = SettingsManager(settings_dir=str(tmp_path), settings_filename="settings.json")
        all_settings = mgr.get_all()
        assert "language" in all_settings
        assert mgr.get("theme") == "light"
        assert mgr.get("non_existent_key", "default_val") == "default_val"

    def test_set_and_save(self, tmp_path):
        mgr = SettingsManager(settings_dir=str(tmp_path), settings_filename="settings.json")
        mgr.set("theme", "dark")
        mgr.set("language", "en-US")

        # Verify file content updated
        mgr_reloaded = SettingsManager(settings_dir=str(tmp_path), settings_filename="settings.json")
        assert mgr_reloaded.get("theme") == "dark"
        assert mgr_reloaded.get("language") == "en-US"

    def test_restore_defaults(self, tmp_path):
        mgr = SettingsManager(settings_dir=str(tmp_path), settings_filename="settings.json")
        mgr.set("theme", "dark")
        assert mgr.get("theme") == "dark"

        mgr.restore_defaults()
        assert mgr.get("theme") == "light"

    def test_corrupted_settings_file_recovery(self, tmp_path):
        settings_file = tmp_path / "settings.json"
        settings_file.write_text("{ invalid json content ... ", encoding="utf-8")

        mgr = SettingsManager(settings_dir=str(tmp_path), settings_filename="settings.json")
        all_settings = mgr.get_all()
        assert all_settings == SettingsManager.DEFAULT_SETTINGS


class TestSharedState:
    def test_shared_state_initialization(self):
        state = SharedState()
        assert state.client is None
        assert state.clients_pool == []
        assert state.is_logged_in is False
        assert isinstance(state.active_tasks, dict)
        assert isinstance(state.background_tasks, set)

    @pytest.mark.asyncio
    async def test_create_background_task(self):
        state = SharedState()
        state.loop = asyncio.get_running_loop()

        task_executed = False

        async def sample_coro():
            nonlocal task_executed
            await asyncio.sleep(0.01)
            task_executed = True

        task = state.create_background_task(sample_coro())
        assert task in state.background_tasks
        await task
        assert task_executed is True
        assert task not in state.background_tasks

    @pytest.mark.asyncio
    async def test_create_background_task_exception_discards_from_set(self):
        state = SharedState()

        async def failing_coro():
            await asyncio.sleep(0.01)
            raise RuntimeError("Task failure")

        task = state.create_background_task(failing_coro())
        assert task in state.background_tasks
        with pytest.raises(RuntimeError, match="Task failure"):
            await task
        assert task not in state.background_tasks


class TestLoggerConfig:
    def test_json_formatter(self):
        formatter = JSONFormatter()
        record = logging.LogRecord(
            name="test_logger",
            level=logging.INFO,
            pathname="test.py",
            lineno=10,
            msg="Test log message %s",
            args=("arg1",),
            exc_info=None,
        )
        output = formatter.format(record)
        parsed = json.loads(output)
        assert parsed["name"] == "test_logger"
        assert parsed["level"] == "INFO"
        assert parsed["message"] == "Test log message arg1"
        assert "timestamp" in parsed

    def test_json_formatter_with_exception(self):
        formatter = JSONFormatter()
        try:
            raise ValueError("Test error for formatting")
        except ValueError:
            import sys

            exc_info = sys.exc_info()

        record = logging.LogRecord(
            name="test_logger",
            level=logging.ERROR,
            pathname="test.py",
            lineno=20,
            msg="An error occurred",
            args=(),
            exc_info=exc_info,
        )
        output = formatter.format(record)
        parsed = json.loads(output)
        assert "exception" in parsed
        assert "ValueError: Test error for formatting" in parsed["exception"]

    def test_one_time_filter(self):
        log_filter = OneTimeFilter()
        rec_pypdf1 = logging.LogRecord("pypdf._reader", logging.WARNING, "f.py", 1, "msg1", (), None)
        rec_pypdf2 = logging.LogRecord("pypdf._reader", logging.WARNING, "f.py", 2, "msg2", (), None)
        rec_other = logging.LogRecord("other_module", logging.WARNING, "f.py", 3, "msg3", (), None)

        # First warning from pypdf should pass
        assert log_filter.filter(rec_pypdf1) is True
        # Second warning from same pypdf module should be suppressed
        assert log_filter.filter(rec_pypdf2) is False
        # Unfiltered logger should pass
        assert log_filter.filter(rec_other) is True

    def test_setup_logging(self, tmp_path):
        from core_app.core import logger_config

        log_dir = str(tmp_path / "log")
        root_logger = logging.getLogger()
        prev_handlers = set(root_logger.handlers)
        prev_active_path = logger_config._ACTIVE_DEBUG_LOG_PATH
        try:
            with patch("core_app.core.logger_config.LOG_DIR", log_dir):
                setup_logging()
                assert os.path.exists(log_dir)
                files = os.listdir(log_dir)
                assert any(f.startswith("tdrive_") and f.endswith(".json.log") for f in files)
        finally:
            for handler in list(root_logger.handlers):
                if handler not in prev_handlers:
                    root_logger.removeHandler(handler)
                    if isinstance(handler, logging.FileHandler):
                        handler.close()
            logger_config._ACTIVE_DEBUG_LOG_PATH = prev_active_path


class TestUtils:
    def test_check_path_exists(self, tmp_path):
        existing_file = tmp_path / "exist.txt"
        existing_file.write_text("hello")
        non_existent = tmp_path / "missing.txt"

        assert check_path_exists(str(existing_file)) is True
        assert check_path_exists(str(non_existent)) is False

    def test_ensure_extracted(self, tmp_path):
        with patch("core_app.core.utils.VENDOR_DIR", str(tmp_path)), patch("core_app.core.utils._extracted_cache", {}):
            extracted_dir = tmp_path / "vlc"
            extracted_dir.mkdir()
            res = ensure_extracted("vlc")
            assert res == str(extracted_dir)

    @pytest.mark.asyncio
    async def test_ensure_client_connected_already_connected(self):
        state = SharedState()
        mock_client = MagicMock()
        mock_client.is_connected = MagicMock(return_value=True)
        state.client = mock_client

        client = await ensure_client_connected(state)
        assert client == mock_client

    @pytest.mark.asyncio
    async def test_ensure_client_connected_missing_credentials(self):
        state = SharedState()
        state.client = None
        state.api_id = None
        state.api_hash = None
        emitter = MagicMock()
        state.connection_emitter = emitter

        client = await ensure_client_connected(state)
        assert client is None
        emitter.assert_called_with("restored")

    @pytest.mark.asyncio
    async def test_ensure_client_connected_reconnect_success(self):
        state = SharedState()
        old_client = AsyncMock()
        old_client.is_connected = MagicMock(return_value=False)
        state.client = old_client
        state.api_id = 12345
        state.api_hash = "hash123"
        emitter = MagicMock()
        state.connection_emitter = emitter

        mock_new_client = AsyncMock()
        mock_new_client.is_connected = MagicMock(return_value=True)
        mock_new_client.connect = AsyncMock(return_value=True)
        mock_new_client.is_user_authorized = AsyncMock(return_value=True)

        with patch("core_app.core.utils.TelegramClient", return_value=mock_new_client):
            res = await ensure_client_connected(state)
            assert res == mock_new_client
            assert state.client == mock_new_client
            old_client.disconnect.assert_called_once()
            emitter.assert_called_with("restored")

    @pytest.mark.asyncio
    async def test_ensure_client_connected_loads_encrypted_session(self):
        state = SharedState()
        state.client = None
        state.api_id = 54321
        state.api_hash = "hash54321"
        state.connection_emitter = MagicMock()

        mock_session = MagicMock()
        mock_new_client = AsyncMock()
        mock_new_client.connect = AsyncMock(return_value=True)
        mock_new_client.is_user_authorized = AsyncMock(return_value=True)

        with (
            patch(
                "core_app.application.auth.session_manager.SessionManager.load_session", return_value=mock_session
            ) as mock_load,
            patch("core_app.core.utils.TelegramClient", return_value=mock_new_client) as mock_client_cls,
        ):
            res = await ensure_client_connected(state)

        assert res is mock_new_client
        mock_load.assert_called_once_with(54321)
        mock_client_cls.assert_called_once_with(mock_session, 54321, "hash54321")

    @pytest.mark.asyncio
    async def test_ensure_client_connected_exponential_backoff_and_cancel_restores_ui(self):
        state = SharedState()
        state.client = None
        state.api_id = 12345
        state.api_hash = "hash123"
        emitter = MagicMock()
        state.connection_emitter = emitter

        mock_new_client = AsyncMock()
        mock_new_client.connect = AsyncMock(side_effect=OSError("network unreachable"))
        mock_new_client.disconnect = AsyncMock()

        delays = []

        async def fake_sleep(delay):
            delays.append(delay)
            if len(delays) >= 5:
                raise asyncio.CancelledError()

        with (
            patch("core_app.application.auth.session_manager.SessionManager.load_session", return_value=MagicMock()),
            patch("core_app.core.utils.TelegramClient", return_value=mock_new_client),
            patch("core_app.core.utils.asyncio.sleep", side_effect=fake_sleep),
        ):
            with pytest.raises(asyncio.CancelledError):
                await ensure_client_connected(state)

        assert delays == [5, 10, 20, 30, 30]
        assert emitter.call_args_list[0][0] == ("lost",)
        assert emitter.call_args_list[-1][0] == ("restored",)

    def test_is_client_disconnected_handles_real_states_and_mocks(self):
        from core_app.core.utils import is_client_disconnected

        assert is_client_disconnected(None) is True

        disc_client = MagicMock()
        disc_client.is_connected = MagicMock(return_value=False)
        assert is_client_disconnected(disc_client) is True

        conn_client = MagicMock()
        conn_client.is_connected = MagicMock(return_value=True)
        assert is_client_disconnected(conn_client) is False

        # Unconfigured MagicMock / AsyncMock test doubles must not falsely trip disconnect guards.
        assert is_client_disconnected(MagicMock()) is False
        assert is_client_disconnected(AsyncMock()) is False

    @pytest.mark.asyncio
    async def test_safe_disconnect_client_cancels_inflight_mtprotosender_reconnect(self, caplog):
        import collections
        import logging
        from telethon.network.mtprotosender import MTProtoSender
        from core_app.core.utils import safe_disconnect_client

        sender = MTProtoSender(
            auth_key=None,
            loggers=collections.defaultdict(logging.getLogger),
            retries=5,
            delay=0.05,
            auto_reconnect=True,
        )
        reconnect_entered = asyncio.Event()

        class FakeConnection:
            async def disconnect(self):
                reconnect_entered.set()
                # Hold open slightly so safe_disconnect_client races with _reconnect()
                await asyncio.sleep(0.05)

            async def connect(self, timeout=None):
                raise AssertionError("_connection.connect should never run after safe_disconnect_client")

        sender._connection = FakeConnection()
        sender._user_connected = True

        # Trigger Telethon's untracked background _reconnect() task exactly as _recv_loop does
        sender._start_reconnect(ConnectionResetError("peer reset"))
        await asyncio.wait_for(reconnect_entered.wait(), timeout=1.0)

        fake_client = MagicMock()
        fake_client._sender = sender
        fake_client._borrowed_senders = {}
        fake_client.disconnect = AsyncMock(side_effect=sender.disconnect)

        with caplog.at_level(logging.ERROR, logger="telethon.network.mtprotosender"):
            await safe_disconnect_client(fake_client, timeout=2.0)
            await asyncio.sleep(0.08)

        fake_client.disconnect.assert_awaited_once()
        assert sender._auto_reconnect is False
        assert sender._user_connected is False
        assert sender._connection is None
        assert not any(
            "NoneType" in r.getMessage() or "Unexpected exception reconnecting" in r.getMessage()
            for r in caplog.records
        )

    @pytest.mark.asyncio
    async def test_ensure_client_connected_flushes_pending_db_syncs_after_reconnect(self):
        state = SharedState()
        old_client = AsyncMock()
        old_client.is_connected = MagicMock(return_value=False)
        state.client = old_client
        state.api_id = 12345
        state.api_hash = "hash123"
        state.connection_emitter = MagicMock()

        main_sync = MagicMock()
        main_sync.flush_pending = MagicMock(return_value=True)
        share_sync = MagicMock()
        share_sync.flush_pending = MagicMock(return_value=False)
        fwd_sync = MagicMock()
        fwd_sync.flush_pending = MagicMock(return_value=True)

        state.metadata_manager = MagicMock(db=MagicMock(sync_manager=main_sync))
        state.share_metadata_manager = MagicMock(db=MagicMock(sync_manager=share_sync))
        state.forward_metadata_manager = MagicMock(db=MagicMock(sync_manager=fwd_sync))

        mock_new_client = AsyncMock()
        mock_new_client.is_connected = MagicMock(return_value=True)
        mock_new_client.connect = AsyncMock(return_value=True)
        mock_new_client.is_user_authorized = AsyncMock(return_value=True)

        with patch("core_app.core.utils.TelegramClient", return_value=mock_new_client):
            res = await ensure_client_connected(state)

        assert res is mock_new_client
        main_sync.flush_pending.assert_called_once()
        share_sync.flush_pending.assert_called_once()
        fwd_sync.flush_pending.assert_called_once()


class TestLocalizationHelper:
    def test_get_localized_text_respects_language_and_fallback(self):
        from core_app.core.settings_manager import SettingsManager, get_localized_text

        sm = SettingsManager()
        try:
            sm.set("language", "en-US")
            assert get_localized_text("main.loading", "fallback") == "Loading..."
            assert get_localized_text("native.initializing", "fallback") == "Initializing..."

            sm.set("language", "zh-TW")
            assert get_localized_text("main.loading", "fallback") == "載入中..."
            assert get_localized_text("native.initializing", "fallback") == "正在初始化..."
            assert get_localized_text("nonexistent.missing_key", "safe_default") == "safe_default"

            # Verify newly wired native & error keys and cache invalidation across language switches
            sm.set("language", "en-US")
            assert get_localized_text("native.video_back", "fallback") == "Back"
            assert get_localized_text("native.video_volume", "fallback").format(value=42) == "Volume: 42%"
            assert (
                get_localized_text("errors.ITEM_ALREADY_IN_TRASH", "fallback") == "Item is already in the Recycle Bin."
            )
            assert (
                get_localized_text("errors.INVALID_FILE_NAME", "fallback").format(name="bad?")
                == "File name 'bad?' contains invalid characters."
            )

            sm.set("language", "zh-TW")
            assert get_localized_text("native.video_back", "fallback") == "返回"
            assert get_localized_text("native.video_volume", "fallback").format(value=42) == "音量: 42%"
            assert get_localized_text("errors.ITEM_ALREADY_IN_TRASH", "fallback") == "項目已在回收桶中。"
            assert (
                get_localized_text("errors.INVALID_FILE_NAME", "fallback").format(name="bad?")
                == "檔案名稱 'bad?' 包含無效字元。"
            )
        finally:
            sm.restore_defaults()

    def test_wired_backend_and_native_dialogs_respect_language(self, in_memory_db):
        from unittest.mock import patch
        from PySide6.QtWidgets import QFileDialog
        from core_app.core import errors
        from core_app.core.settings_manager import SettingsManager
        from core_app.infrastructure.database.main_db.repositories.base_repository import BaseRepository
        from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository
        from core_app.infrastructure.database.main_db.repositories.folder_repository import FolderRepository
        from core_app.presentation.native_ui import gui_utils

        sm = SettingsManager()
        base_repo = BaseRepository(in_memory_db.main_db)
        file_repo = FileRepository(in_memory_db.main_db)
        folder_repo = FolderRepository(in_memory_db.main_db)

        try:
            sm.set("language", "en-US")
            ts_en = base_repo._format_timestamp(1700000000)
            assert ("AM" in ts_en) or ("PM" in ts_en)

            with pytest.raises(errors.InvalidNameError, match="File name 'bad/name' contains invalid characters."):
                file_repo.add_file(1, "bad/name", 1.0, file_hash="h", size=1)
            with pytest.raises(errors.InvalidNameError, match="Folder name 'bad\\|dir' contains invalid characters."):
                folder_repo.add_folder(1, "bad|dir")

            with (
                patch.object(QFileDialog, "getOpenFileName", return_value=("", "")) as mock_open,
                patch.object(QFileDialog, "getExistingDirectory", return_value="") as mock_dir,
            ):
                gui_utils.core_select_files(multiple=False)
                gui_utils.core_select_directory()
                assert mock_open.call_args[0][1] == "Select Files"
                assert mock_dir.call_args[0][1] == "Select Folder"

            sm.set("language", "zh-TW")
            ts_zh = base_repo._format_timestamp(1700000000)
            assert ("上午" in ts_zh) or ("下午" in ts_zh)

            with pytest.raises(errors.InvalidNameError, match="檔案名稱 'bad/name' 包含無效字元。"):
                file_repo.add_file(1, "bad/name", 1.0, file_hash="h", size=1)

            with (
                patch.object(QFileDialog, "getOpenFileName", return_value=("", "")) as mock_open,
                patch.object(QFileDialog, "getExistingDirectory", return_value="") as mock_dir,
            ):
                gui_utils.core_select_files(multiple=False)
                gui_utils.core_select_directory()
                assert mock_open.call_args[0][1] == "選擇檔案"
                assert mock_dir.call_args[0][1] == "選擇資料夾"
        finally:
            sm.restore_defaults()


class TestPackagingAndResourcePaths:
    def test_get_resource_path_source_and_frozen_meipass(self, tmp_path, monkeypatch):
        import sys
        from pathlib import Path
        from core_app.core.utils import get_resource_path

        # Unfrozen source resolution points to workspace web assets
        monkeypatch.setattr(sys, "frozen", False, raising=False)
        monkeypatch.delattr(sys, "_MEIPASS", raising=False)
        source_index = get_resource_path("web/index.html")
        assert isinstance(source_index, Path)
        assert source_index.exists()

        # Frozen PyInstaller _MEIPASS resolution points inside temporary bundle root
        bundle_web = tmp_path / "web"
        bundle_web.mkdir()
        bundle_index = bundle_web / "index.html"
        bundle_index.write_text("<html></html>", encoding="utf-8")
        monkeypatch.setattr(sys, "frozen", True, raising=False)
        monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
        assert get_resource_path("web/index.html") == bundle_index

    def test_packaging_manifests_valid(self):
        import ast
        import tomllib
        from pathlib import Path
        from core_app.core.utils import get_resource_path

        root = Path(get_resource_path("."))
        pyproject_data = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
        deps = " ".join(pyproject_data["project"]["dependencies"])
        for pkg in ("PySide6", "Telethon", "qasync", "cryptography", "pyinstaller"):
            assert pkg in deps
        assert (root / "uv.lock").is_file()

        spec_text = (root / "TDrive.spec").read_text(encoding="utf-8")
        ast.parse(spec_text)
        assert "'main.py'" in spec_text
        assert "('web', 'web')" in spec_text
        assert "core_app" in spec_text

    def test_generate_key_from_api_id_is_cached_and_deterministic(self):
        generate_key_from_api_id.cache_clear()
        k1 = generate_key_from_api_id("987654321")
        k2 = generate_key_from_api_id("987654321")
        k3 = generate_key_from_api_id("123456789")

        info = generate_key_from_api_id.cache_info()
        assert k1 == k2
        assert len(k1) == 32
        assert k1 != k3
        assert info.hits >= 1
        assert info.misses >= 2
