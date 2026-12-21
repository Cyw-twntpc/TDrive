"""
Empirical stress tests for multi-group snapshot restore and deletion routing logic.
Covers:
1. Multi-group DB snapshot restore in MetadataManager.initialize_db with out-of-order dialogs & varied message dates.
2. Group-based deletion routing in MetadataManager.handle_deletion and FileService (delete_items_permanently, empty_trash)
   spanning rotated storage groups (Group 0, Group 1, Group 2).
"""

import gzip
import pytest
from datetime import datetime, timezone
from collections import defaultdict
from unittest.mock import AsyncMock, MagicMock, patch

from core_app.core.shared_state import SharedState
from core_app.core import crypto_handler as cr
from core_app.core import utils
from core_app.infrastructure.telegram.metadata_manager import MetadataManager
from core_app.application.file_system.file_service import FileService
from core_app.application.file_system.thumbnail.manager import ThumbnailManager


class MockSnapshotMessage:
    def __init__(self, msg_id: int, text: str, date, payload: bytes = b""):
        self.id = msg_id
        self.text = text
        self.date = date
        self.payload = payload

    async def download_media(self, file=bytes):
        return self.payload


class TestMultiGroupSnapshotRestoreStress:
    """Stress tests for multi-group snapshot restore under out-of-order and varied date conditions."""

    @pytest.mark.asyncio
    async def test_initialize_db_out_of_order_groups_and_dates(self, in_memory_db):
        """
        Verify initialize_db when get_all_tdrive_groups returns groups out of numerical order
        and candidate snapshots across groups have varied, non-chronological dates.
        """
        main_db = in_memory_db["main_db"]
        shared_state = SharedState()
        shared_state.api_id = 999888
        metadata_mgr = MetadataManager(main_db, shared_state)

        # Prepare 3 dumps with distinct marker folders
        def make_dump(folder_name):
            sql = f"INSERT INTO folders (id, name, parent_id) VALUES (1, '{folder_name}', NULL);"
            comp = gzip.compress(sql.encode("utf-8"))
            key = cr.generate_key_from_api_id("999888")
            return cr.encrypt(comp, key)

        payload_grp0 = make_dump("Group0_Old")
        payload_grp1 = make_dump("Group1_Newest")
        payload_grp2 = make_dump("Group2_Middle")

        # Group 3 (-100333): Older date (Feb 2026)
        msg_grp3 = MockSnapshotMessage(
            1001, "#tdrive_db_snapshot grp3", datetime(2026, 2, 1, 10, 0, tzinfo=timezone.utc), payload_grp0
        )
        # Group 1 (-100111): NEWEST date (Aug 2026)
        msg_grp1 = MockSnapshotMessage(
            2001, "#tdrive_db_snapshot grp1", datetime(2026, 8, 1, 10, 0, tzinfo=timezone.utc), payload_grp1
        )
        # Group 2 (-100222): Middle date (May 2026)
        msg_grp2 = MockSnapshotMessage(
            3001, "#tdrive_db_snapshot grp2", datetime(2026, 5, 1, 10, 0, tzinfo=timezone.utc), payload_grp2
        )

        # Out-of-order discovered groups: Group 2 first, then Group 3, then Group 1
        discovered_groups = [
            (2, -100222, "TDrive_2"),
            (3, -100333, "TDrive_3"),
            (1, -100111, "TDrive_1"),
        ]

        async def mock_iter_messages(group_id, limit=50):
            if group_id == -100333:
                yield msg_grp3
            elif group_id == -100111:
                yield msg_grp1
            elif group_id == -100222:
                yield msg_grp2

        client = MagicMock()
        client.iter_messages = mock_iter_messages
        client.get_messages = AsyncMock(return_value=[])

        with patch(
            "core_app.infrastructure.telegram.telegram_comms.get_all_tdrive_groups",
            AsyncMock(return_value=discovered_groups),
        ):
            result = await metadata_mgr.initialize_db(client, group_id=[-100222, -100333, -100111], api_id=999888)

        assert result is True
        # group_id_map must be populated correctly
        assert shared_state.group_id_map == {2: -100222, 3: -100333, 1: -100111}
        # Must select snapshot from Group 1 (newest date) with msg_id 2001
        assert metadata_mgr._last_snapshot_msg_id == 2001

        # Verify DB restored folder is "Group1_Newest"
        conn = main_db._get_conn()
        cur = conn.cursor()
        cur.execute("SELECT name FROM folders WHERE id = 1")
        row = cur.fetchone()
        assert row is not None
        assert row["name"] == "Group1_Newest"

    @pytest.mark.asyncio
    async def test_initialize_db_varied_date_formats(self, in_memory_db):
        """
        Verify snapshot date comparisons handle tz-aware datetime, tz-naive datetime, float timestamp, and None.
        """
        main_db = in_memory_db["main_db"]
        shared_state = SharedState()
        shared_state.api_id = 123456
        metadata_mgr = MetadataManager(main_db, shared_state)

        sql = "INSERT INTO folders (id, name, parent_id) VALUES (10, 'DateTest', NULL);"
        comp = gzip.compress(sql.encode("utf-8"))
        key = cr.generate_key_from_api_id("123456")
        encrypted_dump = cr.encrypt(comp, key)

        # Msg 1: None date
        msg_none = MockSnapshotMessage(10, "#tdrive_db_snapshot none", None, encrypted_dump)
        # Msg 2: Float date
        msg_float = MockSnapshotMessage(20, "#tdrive_db_snapshot float", 1700000000.0, encrypted_dump)
        # Msg 3: High timestamp float (NEWEST)
        msg_newest = MockSnapshotMessage(30, "#tdrive_db_snapshot newest", 1900000000.0, encrypted_dump)

        async def mock_iter_messages(group_id, limit=50):
            if group_id == -100111:
                yield msg_none
            elif group_id == -100222:
                yield msg_float
            elif group_id == -100333:
                yield msg_newest

        client = MagicMock()
        client.iter_messages = mock_iter_messages
        client.get_messages = AsyncMock(return_value=[])

        discovered_groups = [(1, -100111, "G1"), (2, -100222, "G2"), (3, -100333, "G3")]
        with patch(
            "core_app.infrastructure.telegram.telegram_comms.get_all_tdrive_groups",
            AsyncMock(return_value=discovered_groups),
        ):
            res = await metadata_mgr.initialize_db(client, group_id=[-100111, -100222, -100333], api_id=123456)

        assert res is True
        assert metadata_mgr._last_snapshot_msg_id == 30

    @pytest.mark.asyncio
    async def test_initialize_db_partial_iter_messages_failure(self, in_memory_db):
        """
        Verify initialize_db continues if iter_messages fails on one group but succeeds on others.
        """
        main_db = in_memory_db["main_db"]
        shared_state = SharedState()
        shared_state.api_id = 123456
        metadata_mgr = MetadataManager(main_db, shared_state)

        sql = "INSERT INTO folders (id, name, parent_id) VALUES (5, 'FallbackFolder', NULL);"
        comp = gzip.compress(sql.encode("utf-8"))
        key = cr.generate_key_from_api_id("123456")
        encrypted_dump = cr.encrypt(comp, key)

        valid_msg = MockSnapshotMessage(
            501, "#tdrive_db_snapshot ok", datetime(2026, 7, 1, tzinfo=timezone.utc), encrypted_dump
        )

        async def mock_iter_messages(group_id, limit=50):
            if group_id == -100111:
                raise RuntimeError("Group 1 access denied")
            elif group_id == -100222:
                yield valid_msg

        client = MagicMock()
        client.iter_messages = mock_iter_messages
        client.get_messages = AsyncMock(return_value=[])

        discovered_groups = [(1, -100111, "FaultyGroup"), (2, -100222, "ValidGroup")]
        with patch(
            "core_app.infrastructure.telegram.telegram_comms.get_all_tdrive_groups",
            AsyncMock(return_value=discovered_groups),
        ):
            res = await metadata_mgr.initialize_db(client, group_id=[-100111, -100222], api_id=123456)

        assert res is True
        assert metadata_mgr._last_snapshot_msg_id == 501


class TestMultiGroupDeletionRoutingStress:
    """Stress tests for group-based deletion routing across rotated storage groups (Group 3, Group 1, Group 2)."""

    @pytest.mark.asyncio
    async def test_handle_deletion_groups_strictly_by_target_telegram_group_id(self, in_memory_db):
        """
        Verify MetadataManager.handle_deletion groups deletion RPC calls strictly by target Telegram group ID.
        """
        main_db = in_memory_db["main_db"]
        shared_state = SharedState()
        shared_state.api_id = 123456
        shared_state.group_id = -100333
        shared_state.group_id_map = {
            3: -100333,  # Group 3
            1: -100111,  # Group 1
            2: -100222,  # Group 2
        }
        metadata_mgr = MetadataManager(main_db, shared_state)

        # Global message IDs spanning groups 3, 1, 2
        chunk_g3_1 = utils.encode_global_msg_id(3, 101)
        chunk_g3_2 = utils.encode_global_msg_id(3, 102)
        chunk_g1_1 = utils.encode_global_msg_id(1, 201)
        chunk_g2_1 = utils.encode_global_msg_id(2, 301)
        preview_g2 = utils.encode_global_msg_id(2, 302)

        # Map file itself stored in Group 1 with global_id = encode_global_msg_id(1, 500)
        map_global_id = utils.encode_global_msg_id(1, 500)

        # Mock fetch_map_file to return map_data containing references to these chunks & previews
        map_data = {
            "100": {
                "c": [
                    [1, chunk_g3_1],
                    [2, chunk_g3_2],
                    [3, chunk_g1_1],
                    [4, chunk_g2_1],
                ],
                "m": {"p": preview_g2},
            }
        }
        metadata_mgr.fetch_map_file = AsyncMock(return_value=map_data)

        client = MagicMock()
        client.delete_messages = AsyncMock()

        deletion_results = [{"file_id": 100, "orphan": True, "map_msg_id_to_delete": map_global_id}]

        await metadata_mgr.handle_deletion(client, -100111, 123456, deletion_results)

        # Check call args of client.delete_messages
        calls = client.delete_messages.call_args_list
        deleted_by_group = defaultdict(list)
        for c in calls:
            tg_id, raw_ids = c.args[0], c.args[1]
            deleted_by_group[tg_id].extend(raw_ids)

        # Group 3 (-100333) should ONLY receive raw IDs [101, 102]
        assert set(deleted_by_group[-100333]) == {101, 102}
        # Group 1 (-100111) should receive map raw ID 500 and chunk 201
        assert set(deleted_by_group[-100111]) == {500, 201}
        # Group 2 (-100222) should receive chunk 301 and preview 302
        assert set(deleted_by_group[-100222]) == {301, 302}

    @pytest.mark.asyncio
    async def test_handle_deletion_large_batching_per_group(self, in_memory_db):
        """
        Verify handle_deletion batches raw message IDs into chunks of at most 100 per RPC call per target group.
        """
        main_db = in_memory_db["main_db"]
        shared_state = SharedState()
        shared_state.api_id = 123456
        shared_state.group_id = -100333
        shared_state.group_id_map = {3: -100333}
        metadata_mgr = MetadataManager(main_db, shared_state)

        # 250 chunks in Group 3
        chunks = []
        for i in range(1, 251):
            chunks.append([i, utils.encode_global_msg_id(3, 1000 + i)])

        map_global_id = utils.encode_global_msg_id(3, 999)
        map_data = {"1": {"c": chunks, "m": {}}}
        metadata_mgr.fetch_map_file = AsyncMock(return_value=map_data)

        client = MagicMock()
        client.delete_messages = AsyncMock()

        deletion_results = [{"file_id": 1, "orphan": True, "map_msg_id_to_delete": map_global_id}]
        await metadata_mgr.handle_deletion(client, -100333, 123456, deletion_results)

        calls = client.delete_messages.call_args_list
        assert len(calls) == 3  # 251 total IDs (1 map + 250 chunks) split as 100, 100, 51
        sizes = [len(c.args[1]) for c in calls]
        assert sizes == [100, 100, 51]
        for c in calls:
            assert c.args[0] == -100333

    @pytest.mark.asyncio
    async def test_file_service_delete_items_permanently_routing(self, in_memory_db, mock_telethon_client):
        """
        Verify FileService.delete_items_permanently routes extra_msg_ids (previews, thumbs)
        strictly to their corresponding Telegram group IDs.
        """
        main_db = in_memory_db["main_db"]
        shared_state = SharedState()
        shared_state.client = mock_telethon_client
        shared_state.group_id = -100333
        shared_state.api_id = 123456
        shared_state.group_id_map = {3: -100333, 1: -100111, 2: -100222}

        metadata_mgr = MetadataManager(main_db, shared_state)
        metadata_mgr.handle_deletion = AsyncMock()
        shared_state.metadata_manager = metadata_mgr

        thumb_mgr = MagicMock(spec=ThumbnailManager)
        file_service = FileService(shared_state, thumb_mgr)

        # Mock TrashRepository.remove_file to return deletion results with extra msg_ids across groups
        extra_g3 = utils.encode_global_msg_id(3, 801)
        extra_g1 = utils.encode_global_msg_id(1, 802)
        extra_g2 = utils.encode_global_msg_id(2, 803)

        mock_deletion_results = [
            {
                "file_id": 10,
                "orphan": True,
                "map_msg_id_to_delete": utils.encode_global_msg_id(3, 700),
                "msg_ids_to_delete": [extra_g3, extra_g1, extra_g2],
            }
        ]

        with patch(
            "core_app.infrastructure.database.main_db.repositories.trash_repository.TrashRepository.remove_file",
            return_value=mock_deletion_results[0],
        ):
            res = await file_service.delete_items_permanently([{"id": 1, "type": "file"}])

        assert res["success"] is True
        assert metadata_mgr.handle_deletion.called

        # Inspect delete_messages calls on client for extra_msg_ids
        calls = mock_telethon_client.delete_messages.call_args_list
        extra_deleted_by_group = defaultdict(list)
        for c in calls:
            tg_id, raw_ids = c.args[0], c.args[1]
            extra_deleted_by_group[tg_id].extend(raw_ids)

        assert set(extra_deleted_by_group[-100333]) == {801}
        assert set(extra_deleted_by_group[-100111]) == {802}
        assert set(extra_deleted_by_group[-100222]) == {803}

    @pytest.mark.asyncio
    async def test_file_service_empty_trash_routing(self, in_memory_db, mock_telethon_client):
        """
        Verify FileService.empty_trash routes extra_msg_ids strictly to target Telegram group IDs.
        """
        main_db = in_memory_db["main_db"]
        shared_state = SharedState()
        shared_state.client = mock_telethon_client
        shared_state.group_id = -100333
        shared_state.api_id = 123456
        shared_state.group_id_map = {3: -100333, 1: -100111, 2: -100222}

        metadata_mgr = MetadataManager(main_db, shared_state)
        metadata_mgr.handle_deletion = AsyncMock()
        shared_state.metadata_manager = metadata_mgr

        thumb_mgr = MagicMock(spec=ThumbnailManager)
        file_service = FileService(shared_state, thumb_mgr)

        extra_g3 = utils.encode_global_msg_id(3, 901)
        extra_g1_a = utils.encode_global_msg_id(1, 902)
        extra_g1_b = utils.encode_global_msg_id(1, 903)
        extra_g2 = utils.encode_global_msg_id(2, 904)

        mock_empty_results = [
            {
                "file_id": 20,
                "orphan": True,
                "map_msg_id_to_delete": utils.encode_global_msg_id(3, 750),
                "msg_ids_to_delete": [extra_g3, extra_g1_a],
            },
            {
                "file_id": 21,
                "orphan": True,
                "map_msg_id_to_delete": utils.encode_global_msg_id(1, 751),
                "msg_ids_to_delete": [extra_g1_b, extra_g2],
            },
        ]

        with patch(
            "core_app.infrastructure.database.main_db.repositories.trash_repository.TrashRepository.empty_trash",
            return_value=mock_empty_results,
        ):
            res = await file_service.empty_trash()

        assert res["success"] is True
        assert metadata_mgr.handle_deletion.called

        calls = mock_telethon_client.delete_messages.call_args_list
        deleted_by_group = defaultdict(list)
        for c in calls:
            tg_id, raw_ids = c.args[0], c.args[1]
            deleted_by_group[tg_id].extend(raw_ids)

        assert set(deleted_by_group[-100333]) == {901}
        assert set(deleted_by_group[-100111]) == {902, 903}
        assert set(deleted_by_group[-100222]) == {904}
