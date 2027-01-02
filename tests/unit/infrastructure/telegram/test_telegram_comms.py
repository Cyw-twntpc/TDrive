"""
Unit tests for permanent mute enforcement, message count lookup,
dialog scanning, and automatic group rotation in telegram_comms.py.
"""

import logging
import pytest
from unittest.mock import MagicMock, AsyncMock, patch

from telethon.tl.functions.account import UpdateNotifySettingsRequest
from telethon.tl.types import InputNotifyPeer, InputPeerNotifySettings

from core_app.core.shared_state import SharedState
from core_app.infrastructure.telegram import telegram_comms


# ──────────────────────────────────────────────────────────────────────────────
# _ensure_permanently_muted
# ──────────────────────────────────────────────────────────────────────────────


class TestEnsurePermanentlyMuted:
    @pytest.mark.asyncio
    async def test_ensure_permanently_muted_success(self):
        client = AsyncMock()
        mock_input_peer = MagicMock()
        client.get_input_entity = AsyncMock(return_value=mock_input_peer)

        shared_state = SharedState()
        shared_state.client = client
        await telegram_comms._ensure_permanently_muted(shared_state, -100123456789)

        client.get_input_entity.assert_called_once_with(-100123456789)
        assert client.call_count == 1
        request = client.call_args[0][0]
        assert isinstance(request, UpdateNotifySettingsRequest)
        assert isinstance(request.peer, InputNotifyPeer)
        assert request.peer.peer == mock_input_peer
        assert isinstance(request.settings, InputPeerNotifySettings)
        assert request.settings.mute_until == 2147483647

    @pytest.mark.asyncio
    async def test_ensure_permanently_muted_exception_logged(self, caplog):
        client = AsyncMock()
        client.get_input_entity = AsyncMock(side_effect=RuntimeError("RPC failure"))

        shared_state = SharedState()
        shared_state.client = client
        with caplog.at_level(logging.WARNING):
            await telegram_comms._ensure_permanently_muted(shared_state, -100123456789)
        assert "Failed to permanently mute notifications" in caplog.text
        assert "RPC failure" in caplog.text


# ──────────────────────────────────────────────────────────────────────────────
# get_group_message_count
# ──────────────────────────────────────────────────────────────────────────────


class TestGetGroupMessageCount:
    @pytest.mark.asyncio
    async def test_get_group_message_count_success(self):
        client = AsyncMock()
        mock_res = MagicMock()
        mock_res.total = 42500
        client.get_messages = AsyncMock(return_value=mock_res)

        count = await telegram_comms.get_group_message_count(client, -100123456789)
        assert count == 42500
        client.get_messages.assert_called_once_with(-100123456789, limit=0)

    @pytest.mark.asyncio
    async def test_get_group_message_count_none_result(self):
        client = AsyncMock()
        client.get_messages = AsyncMock(return_value=None)

        count = await telegram_comms.get_group_message_count(client, -100123456789)
        assert count == 0

    @pytest.mark.asyncio
    async def test_get_group_message_count_exception_returns_zero(self):
        client = AsyncMock()
        client.get_messages = AsyncMock(side_effect=RuntimeError("Connection lost"))

        count = await telegram_comms.get_group_message_count(client, -100123456789)
        assert count == 0


# ──────────────────────────────────────────────────────────────────────────────
# get_all_tdrive_groups
# ──────────────────────────────────────────────────────────────────────────────


class TestGetAllTDriveGroups:
    @pytest.mark.asyncio
    async def test_get_all_tdrive_groups_scanning_and_sorting(self):
        client = AsyncMock()

        d1 = MagicMock()
        d1.name = "TDrive_2"
        d1.id = -100222

        d2 = MagicMock()
        d2.name = "TDrive"
        d2.id = -100111

        d3 = MagicMock()
        d3.name = "Unrelated Channel"
        d3.id = -100999

        d4 = MagicMock()
        d4.name = "TDrive 5"
        d4.id = -100555

        client.get_dialogs = AsyncMock(return_value=[d1, d2, d3, d4])

        shared_state = SharedState()
        shared_state.client = client
        groups = await telegram_comms.get_all_tdrive_groups(shared_state)
        assert len(groups) == 3
        # Must be sorted by group_index ascending: 1 ("TDrive"), 2 ("TDrive_2"), 5 ("TDrive 5")
        assert groups[0] == (1, -100111, "TDrive")
        assert groups[1] == (2, -100222, "TDrive_2")
        assert groups[2] == (5, -100555, "TDrive 5")

    @pytest.mark.asyncio
    async def test_get_all_tdrive_groups_exception_returns_empty_list(self):
        client = AsyncMock()
        client.get_dialogs = AsyncMock(side_effect=RuntimeError("Dialog fetch failed"))

        shared_state = SharedState()
        shared_state.client = client
        groups = await telegram_comms.get_all_tdrive_groups(shared_state)
        assert groups == []


# ──────────────────────────────────────────────────────────────────────────────
# rotate_storage_group & check_and_rotate_group_if_needed
# ──────────────────────────────────────────────────────────────────────────────


class TestRotateStorageGroup:
    @pytest.mark.asyncio
    async def test_rotate_storage_group_flow(self, in_memory_db):
        main_db = in_memory_db["main_db"]
        shared_state = SharedState()
        shared_state.group_id = -100111111
        shared_state.active_group_index = 1
        shared_state.group_id_map = {1: -100111111}
        shared_state.current_group_msg_count = 995001

        # Seed group 1 in DB
        conn = main_db._get_conn()
        cursor = conn.cursor()
        cursor.execute(
            "INSERT INTO storage_groups (group_index, telegram_group_id, group_name, created_at, msg_count, is_active) VALUES (?, ?, ?, ?, ?, ?)",
            (1, -100111111, "TDrive", "2026-07-24 00:00:00", 995001, 1),
        )
        conn.commit()

        client = AsyncMock()
        # Existing dialogs return group 1 ("TDrive")
        d1 = MagicMock()
        d1.name = "TDrive"
        d1.id = -100111111
        client.get_dialogs = AsyncMock(return_value=[d1])

        # Mock channel creation
        mock_channel = MagicMock()
        mock_channel.id = 222222
        mock_result = MagicMock()
        mock_result.chats = [mock_channel]
        client.return_value = mock_result
        client.get_input_entity = AsyncMock(return_value=MagicMock())
        client.get_entity = AsyncMock(return_value=MagicMock())

        shared_state.client = client
        new_index, new_group_id = await telegram_comms.rotate_storage_group(shared_state, db_connection=main_db)

        assert new_index == 2
        assert new_group_id == -100222222

        # Verify shared_state updated
        assert shared_state.active_group_index == 2
        assert shared_state.group_id_map[2] == -100222222
        assert shared_state.current_group_msg_count == 0
        assert shared_state.group_id == -100222222

        # Verify DB updated
        cursor.execute("SELECT group_index, is_active FROM storage_groups WHERE group_index = 1")
        row1 = cursor.fetchone()
        assert row1["is_active"] == 0

        cursor.execute(
            "SELECT group_index, telegram_group_id, group_name, is_active, msg_count FROM storage_groups WHERE group_index = 2"
        )
        row2 = cursor.fetchone()
        assert row2 is not None
        assert row2["telegram_group_id"] == -100222222
        assert row2["group_name"] == "TDrive_2"
        assert row2["is_active"] == 1
        assert row2["msg_count"] == 0
        client.get_dialogs.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_check_and_rotate_group_if_needed_below_threshold(self):
        shared_state = SharedState()
        shared_state.client = AsyncMock()
        shared_state.current_group_msg_count = 500
        shared_state.max_group_messages = 995000

        res = await telegram_comms.check_and_rotate_group_if_needed(shared_state)
        assert res is None

    @pytest.mark.asyncio
    async def test_check_and_rotate_group_if_needed_at_or_above_threshold(self):
        shared_state = SharedState()
        shared_state.client = AsyncMock()
        shared_state.current_group_msg_count = 995000
        shared_state.max_group_messages = 995000

        with patch(
            "core_app.infrastructure.telegram.telegram_comms.rotate_storage_group", new_callable=AsyncMock
        ) as mock_rotate:
            mock_rotate.return_value = (2, -100222)
            res = await telegram_comms.check_and_rotate_group_if_needed(shared_state)
            assert res == (2, -100222)
            mock_rotate.assert_called_once_with(shared_state, db_connection=None)

    @pytest.mark.asyncio
    async def test_rotate_storage_group_invites_existing_worker_bots(self, in_memory_db):
        """Verify rotate_storage_group invites and promotes all existing worker bots to the new group."""
        main_db = in_memory_db["main_db"]
        from core_app.infrastructure.telegram.bot_manager import BotManager

        BotManager(main_db).add_bot(2001, "2001:tok", "db_worker_bot")

        shared_state = SharedState()
        shared_state.group_id = -100111111
        shared_state.active_group_index = 1
        shared_state.group_id_map = {1: -100111111}

        pool_bot = MagicMock()
        pool_bot.tdrive_worker_name = "pool_worker_bot"
        shared_state.clients_pool = [pool_bot]

        client = AsyncMock()
        d1 = MagicMock()
        d1.name = "TDrive"
        d1.id = -100111111
        client.get_dialogs = AsyncMock(return_value=[d1])

        mock_channel = MagicMock()
        mock_channel.id = 333333
        mock_result = MagicMock()
        mock_result.chats = [mock_channel]
        client.return_value = mock_result
        client.get_input_entity = AsyncMock(return_value=MagicMock())
        client.get_entity = AsyncMock(return_value=MagicMock())
        shared_state.client = client

        with patch(
            "core_app.infrastructure.telegram.bot_manager.BotManager.invite_and_promote_bot_to_group",
            new_callable=AsyncMock,
            return_value=True,
        ) as mock_inv:
            new_idx, new_gid = await telegram_comms.rotate_storage_group(shared_state, db_connection=main_db)

        assert (new_idx, new_gid) == (2, -100333333)
        called = {(c.args[1], c.args[2]) for c in mock_inv.call_args_list}
        assert called == {("db_worker_bot", -100333333), ("pool_worker_bot", -100333333)}
