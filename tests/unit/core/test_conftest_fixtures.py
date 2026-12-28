"""
Tests for conftest.py fixtures and test infrastructure.
"""

import os
import socket
import pytest
import aiohttp
from PySide6.QtWidgets import QApplication

from tests.conftest import _compute_manifest


def test_backup_and_restore_guard_manifest_and_readonly_warning(tmp_path, monkeypatch):
    """Verify _compute_manifest and read-only backup_and_restore_guard warn without overwriting files."""
    import tests.conftest as conftest_module

    file_dir = tmp_path / "file"
    file_dir.mkdir()
    target = file_dir / "test.txt"
    target.write_text("hello world", encoding="utf-8")

    manifest = _compute_manifest(str(file_dir))
    assert "test.txt" in manifest
    assert len(manifest["test.txt"]) == 64  # SHA-256 hex digest length

    monkeypatch.setattr(conftest_module, "PROJECT_ROOT", str(tmp_path))
    gen = conftest_module.backup_and_restore_guard.__wrapped__()
    next(gen)

    # Simulate unexpected mutation during a test run
    target.write_text("modified content", encoding="utf-8")
    added = file_dir / "new.txt"
    added.write_text("new file", encoding="utf-8")

    with pytest.warns(UserWarning, match=r"\[backup_and_restore_guard\] Mismatch detected"):
        next(gen, None)

    # Read-only guard must never overwrite or delete live files
    assert target.read_text(encoding="utf-8") == "modified content"
    assert added.exists()


def test_strict_network_guard_socket():
    """Verify strict_network_guard blocks non-loopback socket connections."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        with pytest.raises(RuntimeError, match="StrictNetworkGuard: Blocked outgoing network connection"):
            s.connect(("8.8.8.8", 53))


@pytest.mark.asyncio
async def test_strict_network_guard_aiohttp():
    """Verify strict_network_guard blocks aiohttp requests."""
    async with aiohttp.ClientSession() as session:
        with pytest.raises(RuntimeError, match="StrictNetworkGuard: Blocked outgoing aiohttp"):
            await session.get("https://example.com")


@pytest.mark.asyncio
async def test_mock_telethon_client_fixture(mock_telethon_client):
    """Verify mock_telethon_client methods and responses."""
    assert mock_telethon_client.is_connected() is True
    assert await mock_telethon_client.connect() is True
    assert await mock_telethon_client.is_user_authorized() is True

    res_send = await mock_telethon_client.send_file(123, "test.dat")
    assert res_send.id == 12345

    res_down = await mock_telethon_client.download_media(123)
    assert res_down == "/tmp/mock_file.dat"

    res_up = await mock_telethon_client.upload_file("test.dat")
    assert res_up.name == "mock_upload"

    dialogs = await mock_telethon_client.get_dialogs()
    assert len(dialogs) == 1

    messages = []
    async for msg in mock_telethon_client.iter_messages():
        messages.append(msg)
    assert len(messages) == 1
    assert messages[0].text == "mock message"


def test_in_memory_db_fixture(in_memory_db):
    """Verify in_memory_db fixture provides isolated main_db and transfer_db."""
    main_db = in_memory_db.main_db
    transfer_db = in_memory_db.transfer_db

    assert main_db.db_path == ":memory:"
    assert main_db.run_integrity_check() is True

    # Test main_db root folders initialized
    conn = main_db._get_conn()
    cursor = conn.cursor()
    cursor.execute("SELECT name FROM folders WHERE parent_id IS NULL")
    rows = [r[0] for r in cursor.fetchall()]
    assert "TDrive" in rows
    assert "Recycle Bin" in rows

    # Test transfer_db connection
    t_conn = transfer_db._get_conn()
    t_cursor = t_conn.cursor()
    t_cursor.execute("SELECT name FROM sqlite_master WHERE type='table'")
    tables = [r[0] for r in t_cursor.fetchall()]
    assert "main_tasks" in tables
    assert "sub_tasks" in tables
    t_conn.close()


def test_qapp_fixture(qapp):
    """Verify qapp fixture returns QApplication instance."""
    assert isinstance(qapp, QApplication)
    assert QApplication.instance() is qapp


def test_web_bridge_fixture(web_bridge):
    """Verify web_bridge fixture binds TDriveService, ApiBridge, and SharedState."""
    assert web_bridge.service is not None
    assert web_bridge.bridge is not None
    assert web_bridge.shared_state is not None
    assert web_bridge.shared_state.is_logged_in is True
    assert web_bridge.shared_state.client is not None

    # Test bridge slot call
    os_sep = web_bridge.bridge.get_os_sep()
    assert os_sep == os.sep


def test_performance_tracker_fixture(performance_tracker):
    """Verify performance_tracker tracks execution metrics."""
    # Do a small amount of work
    x = [i * i for i in range(100000)]
    assert len(x) == 100000

    metrics = performance_tracker.stop()
    assert "execution_time_ms" in metrics
    assert "peak_memory_mb" in metrics
    assert "cpu_utilization" in metrics
    assert metrics["execution_time_ms"] >= 0.0
    assert metrics["peak_memory_mb"] > 0.0


def test_isolated_user_data_paths_fixture(isolated_user_data_paths):
    """Verify isolated_user_data_paths fixture redirects default paths to temp directory."""
    from core_app.infrastructure.database.main_db.transaction_logger import TransactionLogger
    from core_app.application.file_system.thumbnail.manager import ThumbnailManager
    from core_app.application.file_system.preview_cache_manager import PreviewCacheManager
    from core_app.infrastructure.database.transfer_db.transfer_database import TransferDatabaseConnection
    from core_app.core.settings_manager import SettingsManager
    from core_app.application.auth.session_manager import SessionManager

    tx = TransactionLogger()
    assert tx.log_path.startswith(isolated_user_data_paths)

    thumb = ThumbnailManager()
    assert thumb.db_path.startswith(isolated_user_data_paths)
    thumb.close()

    preview = PreviewCacheManager()
    assert preview._db_path.startswith(isolated_user_data_paths)

    transfer = TransferDatabaseConnection()
    assert transfer.db_path.startswith(isolated_user_data_paths)

    settings = SettingsManager()
    assert settings.settings_dir.startswith(isolated_user_data_paths)

    session_path = SessionManager.get_session_path(123456)
    assert session_path.startswith(isolated_user_data_paths)

    assert os.path.exists(isolated_user_data_paths)


def test_log_dir_isolation_and_handler_cleanup(web_bridge, monkeypatch):
    """Ensure logger_config.LOG_DIR and system_mixin.LOG_DIR are isolated and setup_logging leaks no FileHandler."""
    import logging
    from core_app.core import logger_config
    from core_app.presentation.web_bridge.bridge_mixins import system_mixin

    real_file_log = os.path.normcase(os.path.abspath("./file/log"))
    real_file_logs = os.path.normcase(os.path.abspath("./file/logs"))
    lc_abs = os.path.normcase(os.path.abspath(logger_config.LOG_DIR))
    sm_abs = os.path.normcase(os.path.abspath(system_mixin.LOG_DIR))

    assert lc_abs != real_file_log and lc_abs != real_file_logs
    assert sm_abs != real_file_log and sm_abs != real_file_logs
    assert lc_abs == sm_abs

    opened = []
    fallback_opened = []
    if hasattr(os, "startfile"):
        monkeypatch.setattr(os, "startfile", lambda path: opened.append(os.path.abspath(path)))

    assert web_bridge.bridge.open_logs_folder() is True
    if hasattr(os, "startfile"):
        assert opened == [os.path.abspath(logger_config.LOG_DIR)]

    # Explicitly exercise the non-startfile fallback via reveal_in_explorer.
    with monkeypatch.context() as fallback_ctx:
        fallback_ctx.delattr(os, "startfile", raising=False)
        fallback_ctx.setattr(
            system_mixin,
            "reveal_in_explorer",
            lambda path: fallback_opened.append(os.path.abspath(path)) or True,
        )
        assert web_bridge.bridge.open_logs_folder() is True
    assert fallback_opened == [os.path.abspath(logger_config.LOG_DIR)]

    # Drive the real teardown generator to verify FileHandler cleanup and stream closure.
    import tests.conftest as conftest_module

    root_logger = logging.getLogger()
    baseline_handlers = set(root_logger.handlers)
    before_count = sum(1 for h in root_logger.handlers if isinstance(h, logging.FileHandler))
    gen = conftest_module._cleanup_test_log_file_handlers.__wrapped__()
    next(gen)
    added_file_handlers = []
    try:
        logger_config.setup_logging()
        added_file_handlers = [
            h for h in root_logger.handlers if h not in baseline_handlers and isinstance(h, logging.FileHandler)
        ]
        assert len(added_file_handlers) >= 1
        for handler in added_file_handlers:
            log_path = os.path.normcase(os.path.abspath(handler.baseFilename))
            assert log_path != real_file_log and log_path != real_file_logs
    finally:
        next(gen, None)
        for handler in list(root_logger.handlers):
            if handler not in baseline_handlers and not isinstance(handler, logging.FileHandler):
                root_logger.removeHandler(handler)
    after_count = sum(1 for h in root_logger.handlers if isinstance(h, logging.FileHandler))
    assert after_count == before_count
    for handler in added_file_handlers:
        stream = getattr(handler, "stream", None)
        assert stream is None or stream.closed
