"""End-to-end integration test for TDrive Test Mode login bypass, seeding, transfer, share, and restart."""

import asyncio
from pathlib import Path

import pytest

from core_app.application.auth.auth_service import AuthService
from core_app.application.file_system.thumbnail.manager import ThumbnailManager
from core_app.application.ingest.forward_ingest_service import ForwardIngestService
from core_app.application.ingest.telegram_browser_service import TelegramBrowserService
from core_app.application.share.share_service import ShareService
from core_app.core.shared_state import SharedState
from core_app.core.test_mode import (
    TestModeRuntime,
    activate_test_mode,
    deactivate_test_mode,
    parse_test_mode_args,
)
from core_app.infrastructure.database.forward_db.forward_database import ForwardDatabaseConnection
from core_app.infrastructure.database.main_db.database import DatabaseConnection
from core_app.infrastructure.database.share_db.share_database import ShareDatabaseConnection
from core_app.infrastructure.telegram.bot_manager import BotManager
from core_app.infrastructure.telegram.forward_metadata_manager import ForwardMetadataManager
from core_app.infrastructure.telegram.metadata_manager import MetadataManager
from core_app.infrastructure.telegram.mock_backend import DEMO_CHANNEL_ID
from core_app.infrastructure.telegram.share_metadata_manager import ShareMetadataManager


def _reset_singletons() -> None:
    for cls in (DatabaseConnection, ShareDatabaseConnection, ForwardDatabaseConnection):
        inst = getattr(cls, "_instance", None)
        if inst is not None:
            try:
                inst.close()
            except Exception:
                pass
            cls._instance = None


def _isolate_wal_paths(main_db, share_db, forward_db, user_data_dir: Path) -> None:
    """Bind DB WAL loggers to the per-test sandbox so prior tests' WAL files never leak in."""
    user_data_dir.mkdir(parents=True, exist_ok=True)
    main_db.transaction_logger.log_path = str(user_data_dir / "pending_ops.bin")
    share_db.transaction_logger.log_path = str(user_data_dir / "share_pending_ops.bin")
    forward_db.transaction_logger.log_path = str(user_data_dir / "forward_pending_ops.bin")


@pytest.mark.asyncio
async def test_test_mode_full_lifecycle(tmp_path: Path):
    spec = parse_test_mode_args(["--test-mode", "--test-data-dir", str(tmp_path / "sandbox")], tmp_path, env={})
    assert spec is not None
    runtime = TestModeRuntime(spec)
    runtime.config_path.write_text('{"transfer": {"rpc_latency_ms": 0, "worker_bot_count": 2}}', encoding="utf-8")
    runtime = TestModeRuntime(spec)

    activate_test_mode(runtime)
    _reset_singletons()
    try:
        loop = asyncio.get_running_loop()
        shared_state = SharedState(loop=loop)
        main_db = DatabaseConnection(db_path=":memory:")
        share_db = ShareDatabaseConnection(db_path=":memory:")
        forward_db = ForwardDatabaseConnection(db_path=":memory:")
        _isolate_wal_paths(main_db, share_db, forward_db, runtime.user_data_dir)
        meta_mgr = MetadataManager(main_db, shared_state)
        share_meta_mgr = ShareMetadataManager(share_db, shared_state)
        fwd_meta_mgr = ForwardMetadataManager(forward_db, shared_state)
        shared_state.metadata_manager = meta_mgr
        shared_state.share_metadata_manager = share_meta_mgr
        shared_state.forward_metadata_manager = fwd_meta_mgr
        thumb_mgr = ThumbnailManager(db_path=str(runtime.user_data_dir / "local_thumbs.db"))
        shared_state.thumb_manager = thumb_mgr

        # 1. Bypass login + auto-seed Drive & Telegram Browser
        auth = AuthService(shared_state)
        login_res = await auth.check_startup_login()
        assert login_res["logged_in"] is True
        assert shared_state.is_logged_in is True
        assert shared_state.group_id is not None

        # 2. Worker bots synced without @BotFather
        bot_mgr = BotManager(main_db)
        await bot_mgr.init_saved_bots(shared_state)
        assert len(shared_state.clients_pool) == 2

        with main_db.locked_connection() as conn:
            folder_names = {r["name"] for r in conn.execute("SELECT name FROM folders").fetchall()}
            file_names = {r["name"] for r in conn.execute("SELECT name FROM file_folder_map").fetchall()}
            root_id = int(
                conn.execute("SELECT id FROM folders WHERE parent_id IS NULL AND name = 'TDrive'").fetchone()["id"]
            )
        assert {"Documents", "Photos", "Audio"}.issubset(folder_names)
        assert "QuickStart.txt" in file_names
        assert "sunset_gradient.png" in file_names
        assert "sample_melody.wav" in file_names

        # 3. Telegram Browser hides internal storage channels and lists demo channel
        tg_browser = TelegramBrowserService(shared_state, main_db=main_db, forward_db=forward_db)
        dialogs = await tg_browser.list_dialogs(shared_state.client)
        dialog_ids = {d["id"] for d in dialogs}
        assert DEMO_CHANNEL_ID in dialog_ids
        assert shared_state.group_id not in dialog_ids
        assert shared_state.relay_channel_id not in dialog_ids

        # 4. Zero-copy forward ingest from demo channel
        fwd_service = ForwardIngestService(
            shared_state, main_db=main_db, forward_db=forward_db, thumb_manager=thumb_mgr
        )
        fwd_res = await fwd_service.ingest_telegram_message(shared_state.client, DEMO_CHANNEL_ID, 1, root_id)
        assert fwd_res.get("success") is True

        # 5. Share create -> preview -> import roundtrip
        share_svc = ShareService(shared_state, main_db, share_db, share_meta_mgr, thumb_mgr)
        with main_db.locked_connection() as conn:
            qs_row = conn.execute("SELECT id FROM file_folder_map WHERE name = 'QuickStart.txt'").fetchone()
        created = await share_svc.create_share([{"id": int(qs_row["id"]), "type": "file"}])
        assert created.get("success") is True
        share_record = created["share"]
        share_link = share_record["share_token"]
        assert isinstance(share_link, str) and share_link.startswith("tdrive://s/")
        preview = await share_svc.preview_share(share_link)
        assert preview.get("success") is True
        imported = await share_svc.import_share(share_link)
        assert imported.get("success") is True

        # 6. Sync cloud snapshot and restart with fresh in-memory DBs
        assert await meta_mgr.sync_db_to_cloud(shared_state.client, shared_state.group_id, shared_state.api_id) is True
        thumb_mgr.close()
        _reset_singletons()
        runtime.close()

        shared_state2 = SharedState(loop=loop)
        main_db2 = DatabaseConnection(db_path=":memory:")
        share_db2 = ShareDatabaseConnection(db_path=":memory:")
        forward_db2 = ForwardDatabaseConnection(db_path=":memory:")
        _isolate_wal_paths(main_db2, share_db2, forward_db2, runtime.user_data_dir)
        meta_mgr2 = MetadataManager(main_db2, shared_state2)
        shared_state2.metadata_manager = meta_mgr2
        shared_state2.share_metadata_manager = ShareMetadataManager(share_db2, shared_state2)
        shared_state2.forward_metadata_manager = ForwardMetadataManager(forward_db2, shared_state2)
        login_res2 = await AuthService(shared_state2).check_startup_login()
        assert login_res2["logged_in"] is True
        with main_db2.locked_connection() as conn:
            restored_files = {r["name"] for r in conn.execute("SELECT name FROM file_folder_map").fetchall()}
        assert "QuickStart.txt" in restored_files
        assert "demo_banner.png" in restored_files
    finally:
        deactivate_test_mode()
        _reset_singletons()
        runtime.close()
