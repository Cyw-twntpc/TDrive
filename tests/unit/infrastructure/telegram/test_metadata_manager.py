"""
Unit tests for MetadataManager multi-group DB snapshot restore and group_id_map population.
"""

import asyncio
import pytest
import gzip
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

from core_app.core.shared_state import SharedState
from core_app.core import crypto_handler as cr
from core_app.infrastructure.telegram.metadata_manager import MetadataManager


class DummyMessage:
    def __init__(self, msg_id: int, text: str, date: datetime, payload: bytes = b""):
        self.id = msg_id
        self.text = text
        self.date = date
        self.payload = payload

    async def download_media(self, file=bytes):
        return self.payload


class TestMetadataManagerMultiGroup:
    @pytest.mark.asyncio
    async def test_initialize_db_selects_latest_snapshot_across_groups(self, in_memory_db):
        """Verify initialize_db searches all storage groups and picks the globally latest snapshot."""
        main_db = in_memory_db["main_db"]
        shared_state = SharedState()
        shared_state.api_id = 123456
        metadata_mgr = MetadataManager(main_db, shared_state)

        # Prepare dummy encrypted dump
        sql_dump = "INSERT INTO folders (id, name, parent_id) VALUES (1, 'TestFolder', NULL);"
        compressed_dump = gzip.compress(sql_dump.encode("utf-8"))
        key = cr.generate_key_from_api_id("123456")
        encrypted_dump = cr.encrypt(compressed_dump, key)

        # Group 1 snapshot (older: 2026-01-01)
        older_date = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
        older_msg = DummyMessage(101, "#tdrive_db_snapshot older", older_date, payload=encrypted_dump)

        # Group 2 snapshot (newer: 2026-06-01)
        newer_date = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
        newer_msg = DummyMessage(202, "#tdrive_db_snapshot newer", newer_date, payload=encrypted_dump)

        # Mock client iter_messages per group
        async def mock_iter_messages(group_id, limit=50):
            if group_id == -100111:
                yield older_msg
            elif group_id == -100222:
                yield newer_msg

        client = MagicMock()
        client.iter_messages = mock_iter_messages
        client.get_messages = AsyncMock(return_value=[])

        # Mock get_all_tdrive_groups
        discovered_groups = [(1, -100111, "TDrive"), (2, -100222, "TDrive_2")]
        with patch(
            "core_app.infrastructure.telegram.telegram_comms.get_all_tdrive_groups",
            AsyncMock(return_value=discovered_groups),
        ):
            result = await metadata_mgr.initialize_db(client, group_id=[-100111, -100222], api_id=123456)

        assert result is True
        # Verify group_id_map was populated
        assert shared_state.group_id_map == {1: -100111, 2: -100222}
        # Verify the latest snapshot message ID was recorded
        assert metadata_mgr._last_snapshot_msg_id == 202

        # Verify DB restored folder
        conn = main_db._get_conn()
        cursor = conn.cursor()
        cursor.execute("SELECT name FROM folders WHERE id = 1")
        row = cursor.fetchone()
        assert row is not None
        assert row["name"] == "TestFolder"

    @pytest.mark.asyncio
    async def test_initialize_db_no_snapshot_fallback(self, in_memory_db):
        """Verify initialize_db handles case where no snapshots exist across any storage group."""
        main_db = in_memory_db["main_db"]
        shared_state = SharedState()
        shared_state.api_id = 123456
        metadata_mgr = MetadataManager(main_db, shared_state)

        async def mock_iter_messages(group_id, limit=50):
            return
            yield

        client = MagicMock()
        client.iter_messages = mock_iter_messages
        client.get_messages = AsyncMock(return_value=[])

        discovered_groups = [(1, -100111, "TDrive")]
        with patch(
            "core_app.infrastructure.telegram.telegram_comms.get_all_tdrive_groups",
            AsyncMock(return_value=discovered_groups),
        ):
            result = await metadata_mgr.initialize_db(client, group_id=-100111, api_id=123456)

        assert result is True
        assert shared_state.group_id_map == {1: -100111}

    @pytest.mark.asyncio
    async def test_initialize_db_restores_storage_groups_from_snapshot(self, in_memory_db):
        """Verify storage_groups rows in cloud snapshots are preserved during restore."""
        main_db = in_memory_db["main_db"]
        shared_state = SharedState()
        shared_state.api_id = 123456
        metadata_mgr = MetadataManager(main_db, shared_state)

        sql_dump = (
            "INSERT INTO folders (id, name, parent_id) VALUES (1, 'Root', NULL);\n"
            "INSERT INTO storage_groups (group_index, telegram_group_id, group_name, created_at, msg_count, is_active) "
            "VALUES (1, -100111, 'TDrive', '2026-01-01 00:00:00', 500, 0);\n"
            "INSERT INTO storage_groups (group_index, telegram_group_id, group_name, created_at, msg_count, is_active) "
            "VALUES (2, -100222, 'TDrive_2', '2026-06-01 00:00:00', 42, 1);"
        )
        encrypted_dump = cr.encrypt(gzip.compress(sql_dump.encode("utf-8")), cr.generate_key_from_api_id("123456"))
        snap_msg = DummyMessage(
            303, "#tdrive_db_snapshot", datetime(2026, 6, 1, tzinfo=timezone.utc), payload=encrypted_dump
        )

        async def mock_iter_messages(group_id, limit=50):
            if group_id == -100222:
                yield snap_msg

        client = MagicMock()
        client.iter_messages = mock_iter_messages
        client.get_messages = AsyncMock(return_value=[])

        with patch(
            "core_app.infrastructure.telegram.telegram_comms.get_all_tdrive_groups",
            AsyncMock(return_value=[(1, -100111, "TDrive"), (2, -100222, "TDrive_2")]),
        ):
            res = await metadata_mgr.initialize_db(client, group_id=[-100111, -100222], api_id=123456)

        assert res is True
        assert metadata_mgr._last_snapshot_group_id == -100222
        cursor = main_db._get_conn().cursor()
        cursor.execute("SELECT group_index, telegram_group_id, is_active FROM storage_groups ORDER BY group_index")
        rows = cursor.fetchall()
        assert len(rows) == 2
        assert rows[0]["telegram_group_id"] == -100111
        assert rows[1]["telegram_group_id"] == -100222
        assert rows[1]["is_active"] == 1

    @pytest.mark.asyncio
    async def test_sync_db_to_cloud_deletes_old_snapshot_from_source_group(self, in_memory_db):
        """Two-phase GC keeps previous base on first rotation, then deletes it on next compaction."""
        main_db = in_memory_db["main_db"]
        shared_state = SharedState()
        shared_state.api_id = 123456
        shared_state.loop = asyncio.get_running_loop()
        metadata_mgr = MetadataManager(main_db, shared_state)
        metadata_mgr._base_msg_ref = (-100111, 202)
        metadata_mgr._last_snapshot_msg_id = 202
        metadata_mgr._last_snapshot_group_id = -100111

        msg_ids = iter([50, 60])

        async def _send(*args, **kwargs):
            return MagicMock(id=next(msg_ids))

        client = AsyncMock()
        client.send_file = AsyncMock(side_effect=_send)
        client.get_messages = AsyncMock(return_value=[])
        client.delete_messages = AsyncMock()

        # First rotation to group -100222 keeps (-100111, 202) as cold backup.
        await metadata_mgr.sync_db_to_cloud(client, group_id=-100222, api_id=123456)
        assert metadata_mgr._base_msg_ref == (-100222, 50)
        assert metadata_mgr._prev_base_msg_ref == (-100111, 202)
        client.delete_messages.assert_not_awaited()

        # Second compaction deletes the oldest cold backup (-100111, 202) across groups.
        await metadata_mgr.sync_db_to_cloud(client, group_id=-100222, api_id=123456, force_base=True)
        client.delete_messages.assert_awaited_once_with(-100111, [202])
        assert metadata_mgr._last_snapshot_msg_id == 60
        assert metadata_mgr._last_snapshot_group_id == -100222

    @pytest.mark.asyncio
    async def test_p1_sync_db_to_cloud_drains_sync_pending_and_replay_quarantines_corrupt_wal(
        self, in_memory_db, tmp_path
    ):
        """P1 2.9: sync_db_to_cloud loops if _sync_pending flips during upload, and corrupt WAL is quarantined."""
        from core_app.infrastructure.database.main_db.transaction_logger import TransactionLogger

        main_db = in_memory_db["main_db"]
        main_db.transaction_logger = TransactionLogger(log_path=str(tmp_path / "wal.bin"))
        shared_state = SharedState()
        shared_state.api_id = 123456
        shared_state.loop = asyncio.get_running_loop()
        metadata_mgr = MetadataManager(main_db, shared_state)

        send_count = 0

        async def send_side_effect(*args, **kwargs):
            nonlocal send_count
            send_count += 1
            if send_count == 1:
                main_db._get_conn().execute(
                    "INSERT INTO folders (parent_id, name, total_size, modif_date) VALUES (?, ?, ?, ?)",
                    (1, "ConcurrentWrite", 0, 1.0),
                )
                main_db._get_conn().commit()
                metadata_mgr._sync_pending = True
            return MagicMock(id=500 + send_count)

        client = AsyncMock()
        client.send_file = AsyncMock(side_effect=send_side_effect)
        client.get_messages = AsyncMock(return_value=[])
        client.delete_messages = AsyncMock()

        ok = await metadata_mgr.sync_db_to_cloud(client, group_id=-100111, api_id=123456)
        assert ok is True
        assert send_count == 2
        assert metadata_mgr._sync_pending is False

        # Corrupt WAL replay triggers quarantine and keeps healthy prefix synced via add_change
        main_db.transaction_logger.append(
            "INSERT INTO folders (parent_id, name, total_size, modif_date) VALUES (?, ?, ?, ?)", (1, "WalOK", 0, 1.0)
        )
        with open(main_db.transaction_logger.log_path, "ab") as f:
            f.write(b"\x10\x00\x00\x00badpayload!!")
        with patch.object(main_db.sync_manager, "add_change") as mock_add:
            metadata_mgr._replay_pending_transactions(main_db._get_conn())
        mock_add.assert_called_with(1)
        assert not (tmp_path / "wal.bin").exists()
        assert any(p.name.startswith("wal.bin.corrupt.") for p in tmp_path.iterdir())

    @pytest.mark.asyncio
    async def test_disconnected_client_defers_background_sync_without_wal_rotation_or_error_spam(
        self, in_memory_db, caplog
    ):
        import logging
        from core_app.infrastructure.telegram.share_metadata_manager import ShareMetadataManager
        from core_app.infrastructure.telegram.forward_metadata_manager import ForwardMetadataManager

        main_db = in_memory_db["main_db"]
        share_db = in_memory_db["share_db"]
        fwd_db = in_memory_db["forward_db"]

        shared_state = SharedState(loop=asyncio.get_running_loop())
        shared_state.api_id = 123456
        shared_state.group_id = -100111
        shared_state.is_logged_in = True

        disconnected_client = MagicMock()
        disconnected_client.is_connected = MagicMock(return_value=False)
        disconnected_client.send_file = AsyncMock(
            side_effect=ConnectionError("Cannot send requests while disconnected")
        )
        shared_state.client = disconnected_client

        mm = MetadataManager(main_db, shared_state)
        smm = ShareMetadataManager(share_db, shared_state)
        fmm = ForwardMetadataManager(fwd_db, shared_state)

        epoch_before = main_db._get_conn().execute("PRAGMA user_version").fetchone()[0]
        with caplog.at_level(logging.WARNING):
            # Background triggers return None so SyncManager defers instead of running 5 offline retries.
            assert await mm._trigger_background_sync() is None
            assert await smm._trigger_background_sync() is None
            assert await fmm._trigger_background_sync() is None

            # Direct sync_db_to_cloud short-circuits before WAL rotation / upload and emits WARNING (no ERROR).
            assert await mm.sync_db_to_cloud(disconnected_client, -100111, 123456) is False
            assert await smm.sync_db_to_cloud(disconnected_client, -100111, 123456) is False
            assert await fmm.sync_db_to_cloud(disconnected_client, -100111, 123456) is False

        epoch_after = main_db._get_conn().execute("PRAGMA user_version").fetchone()[0]
        assert epoch_after == epoch_before
        disconnected_client.send_file.assert_not_awaited()
        assert not any(r.levelno >= logging.ERROR for r in caplog.records)

    @pytest.mark.asyncio
    async def test_mid_upload_disconnect_logs_warning_and_defers_retry(self, in_memory_db, caplog):
        import logging

        main_db = in_memory_db["main_db"]
        shared_state = SharedState(loop=asyncio.get_running_loop())
        shared_state.api_id = 123456
        shared_state.group_id = -100111
        shared_state.is_logged_in = True

        state = {"connected": True}
        client = MagicMock()
        client.is_connected = MagicMock(side_effect=lambda: state["connected"])

        async def _drop_during_upload(*args, **kwargs):
            state["connected"] = False
            raise ConnectionError("Cannot send requests while disconnected")

        client.send_file = AsyncMock(side_effect=_drop_during_upload)
        shared_state.client = client

        mm = MetadataManager(main_db, shared_state)
        with caplog.at_level(logging.WARNING, logger="core_app.infrastructure.telegram.metadata_manager"):
            res = await mm._trigger_background_sync()

        assert res is None
        assert any(r.levelno == logging.WARNING and "disconnected" in r.getMessage().lower() for r in caplog.records)
        assert not any(r.levelno >= logging.ERROR for r in caplog.records)
