"""
Core test infrastructure and shared pytest fixtures for TDrive.
"""

import os
import sys
import time
import socket
import asyncio
import hashlib
import zipfile
import tempfile
import shutil
import warnings
import logging
from unittest.mock import MagicMock, AsyncMock

import pytest
import psutil
import aiohttp
from telethon import TelegramClient

# Ensure project root is in sys.path
PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core_app.infrastructure.database.main_db.database import DatabaseConnection
from core_app.infrastructure.database.forward_db.forward_database import ForwardDatabaseConnection
from core_app.infrastructure.database.share_db.share_database import ShareDatabaseConnection
from core_app.infrastructure.database.transfer_db.transfer_database import TransferDatabaseConnection

logger = logging.getLogger(__name__)


# --- Helper Functions for Backup & Restore Guard ---


def _compute_manifest(file_dir: str) -> dict[str, str]:
    """Computes SHA-256 hash manifest for all files in file_dir."""
    manifest = {}
    if not os.path.exists(file_dir):
        return manifest
    for root, _, filenames in os.walk(file_dir):
        for fname in filenames:
            full_path = os.path.join(root, fname)
            rel_path = os.path.relpath(full_path, file_dir).replace("\\", "/")
            try:
                h = hashlib.sha256()
                with open(full_path, "rb") as f:
                    while chunk := f.read(8192):
                        h.update(chunk)
                manifest[rel_path] = h.hexdigest()
            except Exception as e:
                logger.error(f"Failed to calculate hash for {full_path}: {e}")
    return manifest


def _create_zip_backup(file_dir: str, zip_path: str):
    """Creates a ZIP archive of the file_dir directory."""
    if not os.path.exists(file_dir):
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            pass
        return
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for root, _, filenames in os.walk(file_dir):
            for fname in filenames:
                full_path = os.path.join(root, fname)
                rel_path = os.path.relpath(full_path, file_dir).replace("\\", "/")
                zf.write(full_path, rel_path)


def _restore_from_zip_backup(file_dir: str, zip_path: str):
    """
    Restores the file_dir directory from the ZIP archive backup safely.
    Uses temp extract & sync strategy to prevent Windows file locking issues on active SQLite -shm/-wal files.
    """
    if not os.path.exists(zip_path) or not zipfile.is_zipfile(zip_path):
        return

    temp_extract_dir = tempfile.mkdtemp(prefix="tdrive_restore_")
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            zf.extractall(temp_extract_dir)

        # Sync files from temp_extract_dir back to file_dir
        for root, _, filenames in os.walk(temp_extract_dir):
            for fname in filenames:
                src_path = os.path.join(root, fname)
                rel_path = os.path.relpath(src_path, temp_extract_dir)
                dest_path = os.path.join(file_dir, rel_path)
                os.makedirs(os.path.dirname(dest_path), exist_ok=True)
                try:
                    shutil.copy2(src_path, dest_path)
                    try:
                        os.chmod(dest_path, 0o666)
                    except Exception:
                        pass
                except Exception as e:
                    logger.warning(f"Could not overwrite locked file {dest_path}: {e}")

        # Remove files created during tests that were not present in backup
        for root, dirs, filenames in os.walk(file_dir, topdown=False):
            for fname in filenames:
                full_path = os.path.join(root, fname)
                rel_path = os.path.relpath(full_path, file_dir)
                if not os.path.exists(os.path.join(temp_extract_dir, rel_path)):
                    try:
                        os.remove(full_path)
                    except Exception as e:
                        logger.warning(f"Could not remove added file {full_path}: {e}")
            for dname in dirs:
                full_dir = os.path.join(root, dname)
                rel_dir = os.path.relpath(full_dir, file_dir)
                if not os.path.exists(os.path.join(temp_extract_dir, rel_dir)):
                    try:
                        os.rmdir(full_dir)
                    except Exception:
                        pass
    finally:
        shutil.rmtree(temp_extract_dir, ignore_errors=True)


# --- Autouse Session Fixtures ---


@pytest.fixture(scope="session", autouse=True)
def isolated_user_data_paths():
    """
    Autouse pytest session fixture for zero leaky paths mocking (Milestone M3).
    Monkeypatches all production component default paths and constants to point
    to an isolated temporary directory.
    """
    temp_dir = tempfile.TemporaryDirectory(prefix="tdrive_isolated_user_data_")
    temp_user_data_dir = os.path.join(temp_dir.name, "user_data")
    temp_log_dir = os.path.join(temp_dir.name, "logs")
    os.makedirs(temp_user_data_dir, exist_ok=True)
    os.makedirs(temp_log_dir, exist_ok=True)

    mp = pytest.MonkeyPatch()

    # 1. TransactionLogger & DatabaseConnection / ShareDatabaseConnection / ForwardDatabaseConnection Singletons
    from pathlib import Path
    from core_app.core import utils as core_utils
    from core_app.infrastructure.database.main_db.transaction_logger import TransactionLogger
    from core_app.infrastructure.database.main_db.database import DatabaseConnection

    mp.setattr(core_utils, "get_user_data_dir", lambda: Path(temp_user_data_dir))
    mp.setattr(core_utils, "get_logs_dir", lambda: Path(temp_log_dir))
    os.makedirs(os.path.join(temp_user_data_dir, "browser_profile"), exist_ok=True)
    os.makedirs(os.path.join(temp_user_data_dir, "ingest_temp"), exist_ok=True)

    orig_tx_init = TransactionLogger.__init__

    def patched_tx_init(self, log_path="./file/user_data/pending_ops.bin"):
        if log_path in (
            "./file/user_data/pending_ops.bin",
            "file/user_data/pending_ops.bin",
            os.path.abspath("./file/user_data/pending_ops.bin"),
        ):
            log_path = os.path.join(temp_user_data_dir, "pending_ops.bin")
        elif log_path in (
            "./file/user_data/share_pending_ops.bin",
            "file/user_data/share_pending_ops.bin",
            os.path.abspath("./file/user_data/share_pending_ops.bin"),
        ):
            log_path = os.path.join(temp_user_data_dir, "share_pending_ops.bin")
        elif log_path in (
            "./file/user_data/forward_pending_ops.bin",
            "file/user_data/forward_pending_ops.bin",
            os.path.abspath("./file/user_data/forward_pending_ops.bin"),
        ):
            log_path = os.path.join(temp_user_data_dir, "forward_pending_ops.bin")
        orig_tx_init(self, log_path=log_path)

    mp.setattr(TransactionLogger, "__init__", patched_tx_init)

    if DatabaseConnection._instance and getattr(DatabaseConnection._instance, "transaction_logger", None):
        DatabaseConnection._instance.transaction_logger.log_path = os.path.join(temp_user_data_dir, "pending_ops.bin")
        os.makedirs(os.path.dirname(DatabaseConnection._instance.transaction_logger.log_path), exist_ok=True)
    if ShareDatabaseConnection._instance and getattr(ShareDatabaseConnection._instance, "transaction_logger", None):
        ShareDatabaseConnection._instance.transaction_logger.log_path = os.path.join(
            temp_user_data_dir, "share_pending_ops.bin"
        )
        os.makedirs(os.path.dirname(ShareDatabaseConnection._instance.transaction_logger.log_path), exist_ok=True)
    if ForwardDatabaseConnection._instance and getattr(ForwardDatabaseConnection._instance, "transaction_logger", None):
        ForwardDatabaseConnection._instance.transaction_logger.log_path = os.path.join(
            temp_user_data_dir, "forward_pending_ops.bin"
        )
        os.makedirs(os.path.dirname(ForwardDatabaseConnection._instance.transaction_logger.log_path), exist_ok=True)

    # 2. ThumbnailManager
    from core_app.application.file_system.thumbnail.manager import ThumbnailManager

    orig_thumb_init = ThumbnailManager.__init__

    def patched_thumb_init(self, db_path="./file/user_data/local_thumbs.db"):
        if db_path in (
            "./file/user_data/local_thumbs.db",
            "file/user_data/local_thumbs.db",
            os.path.abspath("./file/user_data/local_thumbs.db"),
        ):
            db_path = os.path.join(temp_user_data_dir, "local_thumbs.db")
        orig_thumb_init(self, db_path=db_path)

    mp.setattr(ThumbnailManager, "__init__", patched_thumb_init)

    # 3. PreviewCacheManager
    from core_app.application.file_system.preview_cache_manager import PreviewCacheManager
    import core_app.application.file_system.preview_cache_manager as preview_mod

    orig_preview_init = PreviewCacheManager.__init__

    def patched_preview_init(self, db_path=None, *args, **kwargs):
        if db_path is None or db_path in (
            "./file/user_data/local_previews.db",
            "file/user_data/local_previews.db",
            os.path.abspath("./file/user_data/local_previews.db"),
            preview_mod.DB_PATH,
        ):
            db_path = os.path.join(temp_user_data_dir, "local_previews.db")
        orig_preview_init(self, db_path=db_path, *args, **kwargs)

    mp.setattr(PreviewCacheManager, "__init__", patched_preview_init)

    # 4. TransferDatabaseConnection
    from core_app.infrastructure.database.transfer_db.transfer_database import TransferDatabaseConnection

    orig_transfer_db_init = TransferDatabaseConnection.__init__

    def patched_transfer_db_init(self, db_path="./file/user_data/transfer_history.db"):
        if db_path in (
            "./file/user_data/transfer_history.db",
            "file/user_data/transfer_history.db",
            os.path.abspath("./file/user_data/transfer_history.db"),
        ):
            db_path = os.path.join(temp_user_data_dir, "transfer_history.db")
        orig_transfer_db_init(self, db_path=db_path)

    mp.setattr(TransferDatabaseConnection, "__init__", patched_transfer_db_init)

    # 5. SettingsManager
    from core_app.core.settings_manager import SettingsManager

    orig_settings_init = SettingsManager.__init__

    def patched_settings_init(self, settings_dir="file/user_data", settings_filename="settings.json"):
        if settings_dir in (
            "file/user_data",
            "./file/user_data",
            os.path.abspath("file/user_data"),
            os.path.abspath("./file/user_data"),
        ):
            settings_dir = temp_user_data_dir
        orig_settings_init(self, settings_dir=settings_dir, settings_filename=settings_filename)

    mp.setattr(SettingsManager, "__init__", patched_settings_init)

    # 5b. PlaylistManager
    from core_app.application.preview.audio.playlist_manager import PlaylistManager

    orig_playlist_init = PlaylistManager.__init__

    def patched_playlist_init(self, storage_dir="file/user_data", filename="playlists.json", db_handler=None, **kwargs):
        if storage_dir in (
            "file/user_data",
            "./file/user_data",
            os.path.abspath("file/user_data"),
            os.path.abspath("./file/user_data"),
        ):
            storage_dir = temp_user_data_dir
        orig_playlist_init(self, storage_dir=storage_dir, filename=filename, db_handler=db_handler, **kwargs)

    mp.setattr(PlaylistManager, "__init__", patched_playlist_init)

    # 6. SessionManager
    from core_app.application.auth.session_manager import SessionManager

    def patched_get_session_path(api_id: int) -> str:
        return os.path.join(temp_user_data_dir, f"user_{api_id}.session.enc")

    mp.setattr(SessionManager, "get_session_path", staticmethod(patched_get_session_path))

    # 7. logger_config.LOG_DIR (and api_bridge.LOG_DIR re-export)
    from core_app.core import logger_config

    mp.setattr(logger_config, "LOG_DIR", temp_log_dir)
    mp.setattr(logger_config, "_ACTIVE_DEBUG_LOG_PATH", None)
    try:
        from core_app.presentation.web_bridge import api_bridge as _api_bridge_mod

        mp.setattr(_api_bridge_mod, "LOG_DIR", temp_log_dir)
    except ImportError:
        pass
    # 7b. Isolate UpdateManager default updates directory
    from core_app.application.system.update_manager import UpdateManager

    temp_updates_dir = os.path.join(temp_dir.name, "updates")
    os.makedirs(temp_updates_dir, exist_ok=True)
    orig_update_init = UpdateManager.__init__

    def patched_update_init(self, *args, updates_dir=None, **kwargs):
        if updates_dir is None:
            updates_dir = temp_updates_dir
        orig_update_init(self, *args, updates_dir=updates_dir, **kwargs)

    mp.setattr(UpdateManager, "__init__", patched_update_init)
    # 7c. Isolate Windows auto-start/GPU-preference registry, relaunch & OS power execution-state calls during tests
    try:
        from core_app.application.system import autostart_manager, graphics_mode_manager, power_manager

        if hasattr(autostart_manager, "set_autostart_enabled"):
            autostart_manager._orig_set_autostart_enabled = autostart_manager.set_autostart_enabled
            mp.setattr(autostart_manager, "set_autostart_enabled", lambda *args, **kwargs: True)
        if hasattr(autostart_manager, "is_autostart_enabled"):
            autostart_manager._orig_is_autostart_enabled = autostart_manager.is_autostart_enabled
            mp.setattr(autostart_manager, "is_autostart_enabled", lambda *args, **kwargs: False)
        if hasattr(graphics_mode_manager, "apply_windows_gpu_preference"):
            graphics_mode_manager._orig_apply_windows_gpu_preference = (
                graphics_mode_manager.apply_windows_gpu_preference
            )
            mp.setattr(graphics_mode_manager, "apply_windows_gpu_preference", lambda *args, **kwargs: True)
        if hasattr(graphics_mode_manager, "relaunch_application"):
            graphics_mode_manager._orig_relaunch_application = graphics_mode_manager.relaunch_application
            mp.setattr(graphics_mode_manager, "relaunch_application", lambda *args, **kwargs: True)
        if hasattr(power_manager, "_set_thread_execution_state"):
            power_manager._orig_set_thread_execution_state = power_manager._set_thread_execution_state
            mp.setattr(power_manager, "_set_thread_execution_state", lambda *args, **kwargs: True)
    except Exception as exc:
        logger.debug("Skipping Windows-specific autostart/graphics/power patch on %s: %s", sys.platform, exc)

    # 8. Patch shutil.rmtree for ./file/user_data to protect real file/user_data directory during logout tests
    orig_rmtree = shutil.rmtree

    def patched_rmtree(path, *args, **kwargs):
        norm_path = os.path.abspath(path)
        real_user_data_abs = os.path.abspath("./file/user_data")
        if norm_path == real_user_data_abs or norm_path.rstrip("/\\") == real_user_data_abs.rstrip("/\\"):
            return orig_rmtree(temp_user_data_dir, *args, **kwargs)
        return orig_rmtree(path, *args, **kwargs)

    mp.setattr(shutil, "rmtree", patched_rmtree)

    # 9. Provide an in-memory keyring backend on headless non-Windows CI runners
    # so crypto_handler._get_pepper() never fails with NoKeyringError.
    if sys.platform != "win32":
        import keyring
        import keyring.errors

        mem_keyring: dict[tuple[str, str], str] = {}

        def _fake_get_password(service_name, username):
            return mem_keyring.get((service_name, username))

        def _fake_set_password(service_name, username, password):
            mem_keyring[(service_name, username)] = password

        def _fake_delete_password(service_name, username):
            if (service_name, username) not in mem_keyring:
                raise keyring.errors.PasswordDeleteError(f"Missing keyring entry: {service_name}/{username}")
            del mem_keyring[(service_name, username)]

        mp.setattr(keyring, "get_password", _fake_get_password)
        mp.setattr(keyring, "set_password", _fake_set_password)
        mp.setattr(keyring, "delete_password", _fake_delete_password)

    yield temp_user_data_dir

    mp.undo()
    try:
        temp_dir.cleanup()
    except Exception:
        shutil.rmtree(temp_dir.name, ignore_errors=True)


@pytest.fixture(scope="session", autouse=True)
def backup_and_restore_guard():
    """
    Autouse pytest session fixture for backup and restore guard.
    - Pre-test: Creates a ZIP backup of d:\\python_project\\TDrive\\file and records SHA-256 hash manifest.
    - Post-test: Re-computes SHA-256 hash manifest. If any mismatch or modification is detected,
      automatically extracts the ZIP backup to restore file/ to initial exact state, and emits warning.
    """
    file_dir = os.path.join(PROJECT_ROOT, "file")

    # 1. Pre-test SHA-256 manifest (skip ZIP backup on clean CI checkouts without file/)
    file_existed = os.path.exists(file_dir)
    pre_manifest = _compute_manifest(file_dir) if file_existed else {}

    # 2. Create ZIP backup in a temporary file only when file/ exists
    temp_dir = None
    backup_zip_path = None
    if file_existed:
        temp_dir = tempfile.mkdtemp(prefix="tdrive_file_guard_")
        backup_zip_path = os.path.join(temp_dir, "file_backup.zip")
        _create_zip_backup(file_dir, backup_zip_path)

    yield

    # 3. Post-test SHA-256 manifest check
    post_manifest = _compute_manifest(file_dir)

    # 4. Mismatch detection
    modified_files = []
    for rel_path, post_hash in post_manifest.items():
        if rel_path not in pre_manifest:
            modified_files.append(f"added: {rel_path}")
        elif pre_manifest[rel_path] != post_hash:
            modified_files.append(f"modified: {rel_path}")

    for rel_path in pre_manifest:
        if rel_path not in post_manifest:
            modified_files.append(f"deleted: {rel_path}")

    if modified_files:
        msg = (
            f"[backup_and_restore_guard] Mismatch detected in 'file/' directory post-test execution!\n"
            f"List of modified/added/deleted files: {modified_files}\n"
            f"Restoring 'file/' directory from ZIP backup..."
        )
        warnings.warn(msg, UserWarning)
        logger.warning(msg)

        if backup_zip_path:
            _restore_from_zip_backup(file_dir, backup_zip_path)
        elif os.path.exists(file_dir):
            shutil.rmtree(file_dir, ignore_errors=True)

    # Cleanup temp backup directory
    if temp_dir:
        try:
            shutil.rmtree(temp_dir, ignore_errors=True)
        except Exception as e:
            logger.error(f"Failed to remove temp backup directory {temp_dir}: {e}")


@pytest.fixture(autouse=True)
def _cleanup_test_log_file_handlers():
    """Close and detach any root FileHandler added during a test to prevent handle leaks."""
    import logging
    from core_app.core import logger_config

    root_logger = logging.getLogger()
    existing_handlers = set(root_logger.handlers)
    yield
    for handler in list(root_logger.handlers):
        if handler not in existing_handlers and isinstance(handler, logging.FileHandler):
            removed_path = getattr(handler, "baseFilename", None)
            root_logger.removeHandler(handler)
            try:
                handler.close()
            except Exception:
                pass
            if removed_path and logger_config._ACTIVE_DEBUG_LOG_PATH:
                try:
                    if os.path.normcase(os.path.abspath(logger_config._ACTIVE_DEBUG_LOG_PATH)) == os.path.normcase(
                        os.path.abspath(removed_path)
                    ):
                        logger_config._ACTIVE_DEBUG_LOG_PATH = None
                except OSError:
                    logger_config._ACTIVE_DEBUG_LOG_PATH = None


@pytest.fixture(autouse=True)
def _reset_isolated_settings_file(isolated_user_data_paths):
    """Ensure settings.json mutations never leak between tests under randomized ordering."""
    settings_path = os.path.join(isolated_user_data_paths, "settings.json")
    if os.path.exists(settings_path):
        try:
            os.remove(settings_path)
        except OSError:
            pass
    yield
    if os.path.exists(settings_path):
        try:
            os.remove(settings_path)
        except OSError:
            pass


@pytest.fixture(scope="session", autouse=True)
def strict_network_guard():
    """
    Autouse pytest session fixture for strict network mocking.
    Blocks/mocks all outgoing network sockets (socket.socket, aiohttp.ClientSession, Telethon TelegramClient.connect)
    so 100% of external network calls are blocked/mocked.
    """
    orig_connect = socket.socket.connect

    def guarded_connect(self, address):
        host = address[0] if isinstance(address, tuple) and len(address) > 0 else str(address)
        # Allow loopback for internal IPC/asyncio events on Windows, block external network
        if host in ("127.0.0.1", "localhost", "::1"):
            return orig_connect(self, address)
        raise RuntimeError(f"StrictNetworkGuard: Blocked outgoing network connection to {address}")

    socket.socket.connect = guarded_connect

    # Mock aiohttp.ClientSession._request (allow loopback for local test servers, block all external hosts)
    from urllib.parse import urlparse as _guard_urlparse

    orig_request = aiohttp.ClientSession._request

    async def guarded_aiohttp_request(self, method, url, *args, **kwargs):
        parsed_host = (_guard_urlparse(str(url)).hostname or "").lower()
        if parsed_host in ("127.0.0.1", "localhost", "::1"):
            return await orig_request(self, method, url, *args, **kwargs)
        raise RuntimeError(f"StrictNetworkGuard: Blocked outgoing aiohttp {method} request to {url}")

    aiohttp.ClientSession._request = guarded_aiohttp_request

    # Mock Telethon TelegramClient.connect & is_user_authorized
    orig_telethon_connect = getattr(TelegramClient, "connect", None)

    async def mock_telethon_connect(self):
        self._connected = True
        return True

    async def mock_telethon_is_user_authorized(self):
        return True

    TelegramClient.connect = mock_telethon_connect
    TelegramClient.is_user_authorized = mock_telethon_is_user_authorized

    yield

    # Teardown
    socket.socket.connect = orig_connect
    aiohttp.ClientSession._request = orig_request
    if orig_telethon_connect:
        TelegramClient.connect = orig_telethon_connect


# --- Shared Pytest Fixtures ---


@pytest.fixture
def mock_telethon_client():
    """
    Async mock fixture for Telethon TelegramClient with send_file, download_media,
    upload_file, iter_messages, get_dialogs, connect, disconnect, is_user_authorized.
    """
    client = AsyncMock(spec=TelegramClient)
    client.session = MagicMock()
    client.session.auth_key = MagicMock()
    client.session.auth_key.key = b"mock_key_12345678901234567890123456789012"
    client.session.save = MagicMock(return_value="mock_session_string")
    client.is_connected = MagicMock(return_value=True)
    client.connect = AsyncMock(return_value=True)
    client.disconnect = AsyncMock(return_value=True)
    client.is_user_authorized = AsyncMock(return_value=True)

    mock_send_file_res = MagicMock()
    mock_send_file_res.id = 12345
    mock_send_file_res.size = 1024
    client.send_file = AsyncMock(return_value=mock_send_file_res)

    client.download_media = AsyncMock(return_value="/tmp/mock_file.dat")

    mock_upload_file_res = MagicMock()
    mock_upload_file_res.id = 67890
    mock_upload_file_res.name = "mock_upload"
    client.upload_file = AsyncMock(return_value=mock_upload_file_res)

    async def async_iter_messages(*args, **kwargs):
        mock_msg = MagicMock()
        mock_msg.id = 1
        mock_msg.text = "mock message"
        yield mock_msg

    client.iter_messages = MagicMock(side_effect=async_iter_messages)
    client.get_dialogs = AsyncMock(return_value=[MagicMock(id=1, name="Test Group")])

    return client


class InMemoryDBContainer(dict):
    """Container dictionary supporting attribute access for in_memory_db fixture."""

    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc


@pytest.fixture
def in_memory_db():
    """
    Isolated SQLite :memory: / temporary database manager fixture for main_db, share_db, and transfer_db.
    Resets Singleton state for DatabaseConnection and ShareDatabaseConnection to ensure complete test isolation.
    """
    DatabaseConnection._instance = None
    ShareDatabaseConnection._instance = None
    ForwardDatabaseConnection._instance = None
    main_db = DatabaseConnection(db_path=":memory:")
    share_db = ShareDatabaseConnection(db_path=":memory:")
    forward_db = ForwardDatabaseConnection(db_path=":memory:")

    temp_dir = tempfile.mkdtemp(prefix="tdrive_transfer_db_")
    temp_db_path = os.path.join(temp_dir, "transfer_history.db")
    transfer_db = TransferDatabaseConnection(db_path=temp_db_path)

    container = InMemoryDBContainer(
        {
            "main_db": main_db,
            "share_db": share_db,
            "forward_db": forward_db,
            "transfer_db": transfer_db,
        }
    )

    yield container

    try:
        if hasattr(main_db, "sync_manager") and main_db.sync_manager:
            main_db.sync_manager.stop()
        main_db.close()
    except Exception:
        pass
    try:
        if hasattr(share_db, "sync_manager") and share_db.sync_manager:
            share_db.sync_manager.stop()
        share_db.close()
    except Exception:
        pass
    try:
        if hasattr(forward_db, "sync_manager") and forward_db.sync_manager:
            forward_db.sync_manager.stop()
        forward_db.close()
    except Exception:
        pass
    DatabaseConnection._instance = None
    ShareDatabaseConnection._instance = None
    ForwardDatabaseConnection._instance = None

    try:
        shutil.rmtree(temp_dir, ignore_errors=True)
    except Exception:
        pass


@pytest.fixture(scope="session")
def qapp():
    """
    PySide6 QApplication fixture (lazy import keeps pure-Python unit runs Qt-free).
    """
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    yield app


class WebBridgeContainer(dict):
    """Container dictionary supporting attribute access for web_bridge fixture."""

    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc


@pytest.fixture
def web_bridge(qapp, mock_telethon_client, in_memory_db):
    """
    AppService (TDriveService) and ApiBridge (Bridge) fixture bound to SharedState.
    """
    from core_app.presentation.web_bridge.app_service import TDriveService
    from core_app.presentation.web_bridge.api_bridge import Bridge

    try:
        loop = asyncio.get_running_loop()
        created_loop = False
    except RuntimeError:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        created_loop = True

    service = TDriveService(loop=loop)
    if hasattr(service, "_transfer_service") and getattr(service._transfer_service, "controller", None) is not None:
        service._transfer_service.controller.transfer_db = in_memory_db.transfer_db
        if hasattr(service._transfer_service.controller, "queue_repo"):
            service._transfer_service.controller.queue_repo.db = in_memory_db.transfer_db
        if hasattr(service._transfer_service.controller, "history_repo"):
            service._transfer_service.controller.history_repo.db = in_memory_db.transfer_db
        if hasattr(service._transfer_service.controller, "artifact_repo"):
            service._transfer_service.controller.artifact_repo.db = in_memory_db.transfer_db
    service._shared_state.client = mock_telethon_client
    service._shared_state.is_logged_in = True

    bridge = Bridge(tdrive_service=service, loop=loop)

    container = WebBridgeContainer(
        {
            "service": service,
            "bridge": bridge,
            "shared_state": service._shared_state,
            "main_db": in_memory_db.main_db,
            "transfer_db": in_memory_db.transfer_db,
        }
    )

    yield container

    try:
        defrag_tasks = []
        if hasattr(service, "_file_service") and getattr(service._file_service, "defrag_worker", None):
            dw = service._file_service.defrag_worker
            for t in (getattr(dw, "worker_task", None), getattr(dw, "timer_task", None)):
                if t is not None and not isinstance(t, MagicMock):
                    defrag_tasks.append(t)
            dw.stop()
        if hasattr(in_memory_db, "main_db") and getattr(in_memory_db.main_db, "sync_manager", None):
            in_memory_db.main_db.sync_manager.stop()
        if hasattr(service, "share_db_handler") and getattr(service.share_db_handler, "sync_manager", None):
            service.share_db_handler.sync_manager.stop()
        if hasattr(service, "db_handler") and getattr(service.db_handler, "sync_manager", None):
            service.db_handler.sync_manager.stop()
        if service._shared_state and getattr(service._shared_state, "db_upload_timer", None):
            service._shared_state.db_upload_timer.cancel()
            service._shared_state.db_upload_timer = None
        if hasattr(service, "_transfer_service"):
            service._transfer_service.shutdown()
        if service._shared_state:
            bg_tasks = list(getattr(service._shared_state, "background_tasks", []))
            act_tasks = list(getattr(service._shared_state, "active_tasks", {}).values())
            tasks_to_cancel = defrag_tasks + bg_tasks + act_tasks
            for task in tasks_to_cancel:
                if not task.done():
                    task.cancel()
                    inner = getattr(task, "_inner_coro", None)
                    if inner and hasattr(inner, "close"):
                        try:
                            import inspect

                            if inspect.iscoroutine(inner) and inspect.getcoroutinestate(inner) == inspect.CORO_CREATED:
                                inner.close()
                        except Exception:
                            pass
            if tasks_to_cancel:

                async def _drain():
                    await asyncio.gather(*tasks_to_cancel, return_exceptions=True)

                if loop.is_running():
                    try:
                        fut = asyncio.run_coroutine_threadsafe(_drain(), loop)
                        fut.result(timeout=1.0)
                    except Exception:
                        pass
                else:
                    try:
                        loop.run_until_complete(_drain())
                    except Exception:
                        pass
        if hasattr(service, "thumb_manager") and hasattr(service.thumb_manager, "close"):
            service.thumb_manager.close()
        if loop.is_running():
            try:
                fut = asyncio.run_coroutine_threadsafe(service.close(), loop)
                fut.result(timeout=1.0)
            except Exception:
                pass
        else:
            try:
                loop.run_until_complete(service.close())
            except Exception:
                pass
        if created_loop and not loop.is_closed():
            try:
                loop.close()
            except Exception:
                pass
        ShareDatabaseConnection._instance = None
        ForwardDatabaseConnection._instance = None
    except Exception:
        pass


class PerformanceTracker:
    """
    Fixture helper class using psutil to track execution time (ms),
    peak memory consumption (MB), and CPU utilization.
    """

    def __init__(self):
        self.process = psutil.Process()
        self.start_time = None
        self.end_time = None
        self.start_mem_mb = 0.0
        self.end_mem_mb = 0.0
        self.execution_time_ms = 0.0
        self.peak_memory_mb = 0.0
        self.cpu_utilization = 0.0

    def start(self):
        self.start_time = time.perf_counter()
        self.start_mem_mb = self.process.memory_info().rss / (1024 * 1024)
        self.process.cpu_percent(interval=None)

    def stop(self):
        self.end_time = time.perf_counter()
        self.execution_time_ms = (self.end_time - self.start_time) * 1000.0
        mem_info = self.process.memory_info()
        self.end_mem_mb = mem_info.rss / (1024 * 1024)
        self.peak_memory_mb = max(self.start_mem_mb, self.end_mem_mb)
        self.cpu_utilization = self.process.cpu_percent(interval=None)
        return {
            "execution_time_ms": self.execution_time_ms,
            "peak_memory_mb": self.peak_memory_mb,
            "cpu_utilization": self.cpu_utilization,
        }


@pytest.fixture
def performance_tracker():
    """
    Fixture using psutil to track execution time (ms), peak memory consumption (MB),
    and CPU utilization.
    """
    tracker = PerformanceTracker()
    tracker.start()
    yield tracker
    tracker.stop()


# --- Directory & Fixture-Based Automatic Marker Taxonomy ---

_GUI_UNIT_BASENAMES = frozenset(
    {
        "test_windows_and_bridge_slots.py",
        "test_native_ui_and_main_coverage.py",
        "test_single_instance_tray_autostart.py",
        "test_ipc_and_bridge.py",
        "test_service_and_widget_guards.py",
        "test_media_coordinator_and_crypto.py",
        "test_web_browser_workspace.py",
        "test_conftest_fixtures.py",
        "test_storage_integrity_security.py",
        "test_bridge_mixin_error_paths.py",
    }
)

_WINDOWS_ONLY_BASENAMES = frozenset(
    {
        "test_single_instance_tray_autostart.py",
        "test_ipc_and_bridge.py",
        "test_native_ui_and_main_coverage.py",
        "test_windows_and_bridge_slots.py",
    }
)


_FRONTEND_E2E_BASENAMES = frozenset(
    {
        "test_api_service.py",
        "test_qwebchannel_bridge.py",
        "test_onboarding_flow.py",
        "test_security_ui_contracts.py",
    }
)


def pytest_collection_modifyitems(config, items):
    """Auto-apply layer markers based on directory layout and fixture usage."""
    for item in items:
        norm = str(item.fspath).replace("\\", "/")
        basename = os.path.basename(norm)
        if "/tests/frontend/" in norm:
            item.add_marker(pytest.mark.frontend)
            item.add_marker(pytest.mark.gui)
            item.add_marker(pytest.mark.windows_only)
            if basename in _FRONTEND_E2E_BASENAMES:
                item.add_marker(pytest.mark.frontend_e2e)
        elif "/tests/integration/" in norm:
            item.add_marker(pytest.mark.integration)
        elif "/tests/e2e/" in norm:
            item.add_marker(pytest.mark.e2e)
        elif "/tests/property/" in norm:
            item.add_marker(pytest.mark.property)
        elif "/tests/unit/" in norm:
            item.add_marker(pytest.mark.unit)

        if "qapp" in item.fixturenames or "web_bridge" in item.fixturenames or basename in _GUI_UNIT_BASENAMES:
            item.add_marker(pytest.mark.gui)

        if basename in _WINDOWS_ONLY_BASENAMES:
            item.add_marker(pytest.mark.windows_only)
