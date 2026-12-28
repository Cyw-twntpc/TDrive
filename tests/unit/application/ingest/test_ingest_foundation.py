"""Phase 1 unit tests: schema migration, forward_db, ForwardMetadataManager, transfer_db ingest_history, settings, and errors."""

import gzip
import sqlite3
from unittest.mock import AsyncMock, MagicMock

import pytest

from core_app.core import crypto_handler, utils
from core_app.core.errors import ErrorCode
from core_app.core.settings_manager import SettingsManager
from core_app.core.shared_state import SharedState
from core_app.infrastructure.database.forward_db import ForwardRepository
from core_app.infrastructure.database.transfer_db.queue_repository import QueueRepository
from core_app.infrastructure.telegram.forward_metadata_manager import (
    FORWARD_SNAPSHOT_TAG,
    ForwardMetadataManager,
)
from core_app.migrations import migrate_forward_db, migrate_main_db


class TestMainDbForwardKeyMigration:
    def test_fresh_main_db_has_forward_key_column_and_index(self, in_memory_db):
        conn = in_memory_db.main_db._get_conn()
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(files)").fetchall()}
        assert "forward_key" in cols
        assert "forward_ref_id" not in cols

        indexes = {row["name"] for row in conn.execute("PRAGMA index_list(files)").fetchall()}
        assert "idx_files_forward_key" in indexes

    def test_v2_files_table_without_forward_key_migrates_idempotently(self):
        conn = sqlite3.connect(":memory:")
        try:
            conn.execute(
                """
                CREATE TABLE files (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    hash TEXT UNIQUE NOT NULL,
                    size REAL NOT NULL,
                    preview_msg_id INTEGER,
                    preview_hash TEXT,
                    map_msg_id INTEGER,
                    has_thumb BOOLEAN DEFAULT 0,
                    thumb_src_folder_id INTEGER DEFAULT NULL
                )
                """
            )
            conn.execute(
                "INSERT INTO files (hash, size, map_msg_id) VALUES (?, ?, ?)",
                ("a" * 64, 123.0, 99),
            )
            applied_first = migrate_main_db(conn.cursor())
            assert "main_add_files_forward_key" in applied_first

            cols = {row[1] for row in conn.execute("PRAGMA table_info(files)").fetchall()}
            assert "forward_key" in cols
            row = conn.execute("SELECT hash, forward_key FROM files").fetchone()
            assert row[0] == "a" * 64
            assert row[1] is None

            # Idempotent second pass
            applied_second = migrate_main_db(conn.cursor())
            assert "main_add_files_forward_key" in applied_second
        finally:
            conn.close()

    def test_migrate_forward_db_hook_is_callable(self):
        conn = sqlite3.connect(":memory:")
        try:
            assert migrate_forward_db(conn.cursor()) == []
        finally:
            conn.close()


class TestForwardDatabaseAndRepository:
    def test_channel_registration_rotation_and_media_dedup(self, in_memory_db):
        fwd_db = in_memory_db.forward_db
        repo = ForwardRepository(fwd_db)

        assert repo.get_active_channel() is None
        idx1 = repo.register_channel(-1009001, "TDrive_Forward_Vault_1_1")
        assert idx1 == 1
        active = repo.get_active_channel()
        assert active is not None
        assert active["telegram_channel_id"] == -1009001
        assert active["is_active"] is True

        forward_key = repo.add_forwarded_media(
            channel_index=idx1,
            forward_msg_id=501,
            src_chat_id=-100555,
            src_msg_id=42,
            media_type="video",
            file_size=1048576,
            tg_file_unique_id="AgAD_unique_1",
            mime_type="video/mp4",
            duration_sec=12.5,
            width=1920,
            height=1080,
        )
        assert isinstance(forward_key, str) and len(forward_key) == 64
        assert repo.get_channel_by_index(idx1)["msg_count"] == 1

        by_uid = repo.find_by_unique_id("AgAD_unique_1")
        assert by_uid is not None
        assert by_uid["telegram_channel_id"] == -1009001
        assert by_uid["forward_msg_id"] == 501
        assert by_uid["forward_key"] == forward_key

        by_src = repo.find_by_source(-100555, 42)
        assert by_src is not None
        assert by_src["forward_key"] == forward_key

        # Rotate to a second forward channel
        idx2 = repo.rotate_active_channel(-1009002, "TDrive_Forward_Vault_1_2")
        assert idx2 == 2
        assert repo.get_channel_by_index(idx1)["is_active"] is False
        assert repo.get_active_channel()["channel_index"] == 2
        assert repo.get_all_channel_ids() == {-1009001, -1009002}

        # Delete media decrements msg_count
        deleted = repo.delete_media_by_key(forward_key)
        assert deleted is not None
        assert deleted["forward_msg_id"] == 501
        assert repo.get_media_by_key(forward_key) is None
        assert repo.get_channel_by_index(idx1)["msg_count"] == 0
        assert fwd_db.run_integrity_check() is True

    def test_batch_write_rollback_reverts_forward_mutations(self, in_memory_db):
        fwd_db = in_memory_db.forward_db
        repo = ForwardRepository(fwd_db)
        idx1 = repo.register_channel(-1009100, "TDrive_Forward_Vault_test_1")

        with pytest.raises(RuntimeError):
            with fwd_db.batch_write():
                repo.add_forwarded_media(
                    channel_index=idx1,
                    forward_msg_id=888,
                    src_chat_id=-100111,
                    src_msg_id=7,
                    media_type="document",
                    file_size=4096,
                    tg_file_unique_id="rollback_uid",
                )
                raise RuntimeError("boom")

        assert repo.find_by_unique_id("rollback_uid") is None
        assert repo.get_channel_by_index(idx1)["msg_count"] == 0

    @pytest.mark.asyncio
    async def test_forward_metadata_manager_snapshot_roundtrip(self, in_memory_db):
        fwd_db = in_memory_db.forward_db
        repo = ForwardRepository(fwd_db)
        state = SharedState()
        state.api_id = 778899
        state.group_id = -100777
        state.is_logged_in = True

        mgr = ForwardMetadataManager(fwd_db, state)
        idx = repo.register_channel(-1009200, "TDrive_Forward_Vault_778899_1")
        forward_key = repo.add_forwarded_media(
            channel_index=idx,
            forward_msg_id=321,
            src_chat_id=-100444,
            src_msg_id=19,
            media_type="audio",
            file_size=204800,
            tg_file_unique_id="snap_uid_1",
        )

        uploaded_blobs = []

        async def fake_send_file(gid, file=None, caption=None):
            uploaded_blobs.append((gid, caption, file.read()))
            return MagicMock(id=999)

        client = MagicMock()
        client.send_file = AsyncMock(side_effect=fake_send_file)
        client.get_messages = AsyncMock(return_value=[])
        client.delete_messages = AsyncMock()

        ok = await mgr.sync_db_to_cloud(client, state.group_id, state.api_id)
        assert ok is True
        assert len(uploaded_blobs) == 1
        assert uploaded_blobs[0][1].startswith(FORWARD_SNAPSHOT_TAG)

        # Reset DB and restore from the uploaded snapshot
        fwd_db.reset_in_memory_db()
        assert repo.get_active_channel() is None

        snap_msg = MagicMock(id=999)
        snap_msg.download_media = AsyncMock(return_value=uploaded_blobs[0][2])
        restored = await mgr._restore_db_from_snapshot(snap_msg, state.group_id, state.api_id, fwd_db._get_conn())
        assert restored is True
        restored_item = repo.get_media_by_key(forward_key)
        assert restored_item is not None
        assert restored_item["tg_file_unique_id"] == "snap_uid_1"
        assert restored_item["telegram_channel_id"] == -1009200

        # Also verify SQL dump fallback path
        key = crypto_handler.generate_key_from_api_id(str(state.api_id))
        sql_dump = (
            "INSERT INTO forward_channels VALUES (1, -1009300, 'Vault1', 1000.0, 1, 1);\n"
            "INSERT INTO forwarded_media VALUES (5, 'sql_fwd_key_1', 1, 700, -1001, 2, 'sql_uid', 'photo', 'image/jpeg', 0, 100, 100, 5000, 1000.0);"
        )
        sql_snap = crypto_handler.encrypt(gzip.compress(sql_dump.encode("utf-8")), key)
        sql_msg = MagicMock(id=1000)
        sql_msg.download_media = AsyncMock(return_value=sql_snap)
        assert await mgr._restore_db_from_snapshot(sql_msg, state.group_id, state.api_id, fwd_db._get_conn()) is True
        assert repo.find_by_unique_id("sql_uid")["forward_msg_id"] == 700


class TestTransferDbIngestAndSettings:
    def test_ingest_history_and_sub_task_details_update(self, in_memory_db):
        tdb = in_memory_db.transfer_db
        repo = QueueRepository(tdb)

        repo.create_main_task(
            {
                "task_id": "ingest_1",
                "type": "web_ingest",
                "is_folder": False,
                "status": "queued",
                "total_size": 4096,
                "created_at": 100.0,
                "updated_at": 100.0,
                "local_path": "stream://ingest_1",
                "remote_id": 1,
            }
        )
        repo.create_sub_tasks_bulk(
            [
                {
                    "sub_task_id": "ingest_1",
                    "main_task_id": "ingest_1",
                    "status": "queued",
                    "local_path": "stream://ingest_1",
                    "remote_id": 1,
                    "total_size": 4096,
                    "file_hash": "b" * 64,
                    "file_details": {"ingest_strategy": "memory_stream", "is_virtual_hash": True},
                }
            ]
        )
        repo.update_sub_task_stage("ingest_1", "fetching")
        repo.update_sub_task_details(
            "ingest_1",
            {
                "ingest_strategy": "memory_stream",
                "is_virtual_hash": True,
                "virtual_hash": "b" * 64,
                "resume_etag": '"etag-1"',
            },
        )

        fetched = repo.get_task("ingest_1")
        assert fetched is not None
        assert fetched["type"] == "web_ingest"
        assert fetched["file_details"]["resume_etag"] == '"etag-1"'

        hist_id = repo.add_ingest_history(
            normalized_url="https://example.com/video.mp4",
            file_hash="b" * 64,
            file_name="video.mp4",
            target_folder_id=1,
        )
        assert hist_id >= 1
        matches = repo.find_ingest_history_by_url("https://example.com/video.mp4")
        assert len(matches) == 1
        assert matches[0]["file_name"] == "video.mp4"

        assert repo.delete_ingest_history_by_hash("b" * 64) == 1
        assert repo.find_ingest_history_by_url("https://example.com/video.mp4") == []

    def test_settings_defaults_errors_and_isolated_user_data_dir(self, tmp_path):
        mgr = SettingsManager(settings_dir=str(tmp_path))
        all_settings = mgr.get_all()
        assert all_settings["ingestTempDir"] == ""
        assert all_settings["lastIngestFolderId"] is None
        assert all_settings["ingestProxy"] == ""
        assert all_settings["clipboardWatchMediaUrls"] is False
        assert all_settings["ytdlpAutoUpdate"] is True
        assert all_settings["defaultIngestSubtitleMode"] == "embed"

        for code_name in (
            "INGEST_PARSE_FAILED",
            "INGEST_DRM_UNSUPPORTED",
            "INGEST_DISK_SPACE_LOW",
            "INGEST_RANGE_UNSUPPORTED",
            "INGEST_FORWARDS_RESTRICTED",
            "INGEST_SOURCE_UNAVAILABLE",
            "SHARE_UNSUPPORTED_VERSION",
        ):
            assert getattr(ErrorCode, code_name) == code_name

        # Verify conftest isolates get_user_data_dir outside repo file/user_data
        user_data_dir = utils.get_user_data_dir()
        assert "tdrive_isolated_user_data_" in str(user_data_dir)


class TestReviewFixesRegression:
    def test_cross_db_forward_key_survives_autoincrement_shift(self, in_memory_db):
        from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository

        main_db = in_memory_db.main_db
        fwd_db = in_memory_db.forward_db
        fwd_repo = ForwardRepository(fwd_db)
        file_repo = FileRepository(main_db)

        ch_idx = fwd_repo.register_channel(-1008001, "TDrive_Forward_Vault_1_1")
        orig_key = fwd_repo.add_forwarded_media(
            channel_index=ch_idx,
            forward_msg_id=101,
            src_chat_id=-100555,
            src_msg_id=12,
            media_type="video",
            file_size=2048,
            tg_file_unique_id="immutable_uid_shift",
        )
        orig_row = fwd_repo.get_media_by_key(orig_key)
        assert orig_row is not None and orig_row["id"] == 1

        root_id = (
            main_db._get_conn()
            .execute("SELECT id FROM folders WHERE parent_id IS NULL AND name = 'TDrive'")
            .fetchone()["id"]
        )
        _fid, map_id = file_repo.add_file(
            root_id, "shifted.mp4", 100.0, file_hash="f" * 64, size=2048.0, forward_key=orig_key
        )

        # Reset forward_db independently and insert a decoy row first so real record gets id=2
        fwd_db.reset_in_memory_db()
        ch_idx2 = fwd_repo.register_channel(-1008001, "TDrive_Forward_Vault_1_1")
        fwd_repo.add_forwarded_media(
            channel_index=ch_idx2,
            forward_msg_id=999,
            src_chat_id=-100999,
            src_msg_id=1,
            media_type="document",
            file_size=10,
            tg_file_unique_id="decoy_uid",
        )
        recreated_key = fwd_repo.add_forwarded_media(
            channel_index=ch_idx2,
            forward_msg_id=101,
            src_chat_id=-100555,
            src_msg_id=12,
            media_type="video",
            file_size=2048,
            tg_file_unique_id="immutable_uid_shift",
        )
        assert recreated_key == orig_key
        details = file_repo.get_file_details(map_id)
        resolved = fwd_repo.get_media_by_key(details["forward_key"])
        assert resolved is not None
        assert resolved["id"] == 2
        assert resolved["tg_file_unique_id"] == "immutable_uid_shift"
        assert resolved["forward_msg_id"] == 101

    def test_database_layer_has_no_application_imports(self):
        import ast
        from pathlib import Path

        db_files = [
            Path("core_app/infrastructure/database/main_db/database.py"),
            Path("core_app/infrastructure/database/share_db/share_database.py"),
            Path("core_app/infrastructure/database/forward_db/forward_database.py"),
            Path("core_app/infrastructure/database/in_memory_store.py"),
            Path("core_app/infrastructure/database/sync_port.py"),
        ]
        violations = []
        for path in db_files:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("core_app.application"):
                    violations.append(f"{path}:{node.lineno}: {node.module}")
                elif isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name.startswith("core_app.application"):
                            violations.append(f"{path}:{node.lineno}: {alias.name}")
        assert violations == []

    def test_sync_manager_notifications_run_outside_db_lock(self, in_memory_db):
        import threading

        fwd_db = in_memory_db.forward_db
        fwd_repo = ForwardRepository(fwd_db)
        lock_states = []

        def _check_lock_free(event_name: str):
            acquired_other = []

            def _probe():
                got = fwd_db._db_lock.acquire(blocking=False)
                if got:
                    fwd_db._db_lock.release()
                acquired_other.append(got)

            t = threading.Thread(target=_probe)
            t.start()
            t.join(timeout=2.0)
            lock_states.append((event_name, acquired_other == [True]))

        orig_sm = fwd_db.sync_manager
        probe_sm = MagicMock()
        probe_sm.set_busy.side_effect = lambda busy: _check_lock_free("set_busy_false") if not busy else None
        probe_sm.add_change.side_effect = lambda _delta: _check_lock_free("add_change")
        fwd_db.set_sync_manager(probe_sm)
        try:
            # batch_write path
            fwd_repo.register_channel(-1008123, "TDrive_Forward_Vault_lock_test")
            assert ("add_change", True) in lock_states
            assert ("set_busy_false", True) in lock_states

            # non-batch _execute_write path
            lock_states.clear()
            fwd_repo.increment_msg_count(1, delta=1)
            assert lock_states == [("add_change", True)]
        finally:
            fwd_db.set_sync_manager(orig_sm)

    def test_bridge_mixins_do_not_bypass_service_facade(self):
        from pathlib import Path

        for name in ("files_mixin.py", "transfer_mixin.py"):
            txt = Path("core_app/presentation/web_bridge/bridge_mixins", name).read_text(encoding="utf-8")
            assert "self._service._" not in txt, f"Private service bypass found in {name}"
