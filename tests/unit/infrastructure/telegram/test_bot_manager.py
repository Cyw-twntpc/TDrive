"""
Unit tests for BotManager multi-group bot provisioning and promotion.
"""

import asyncio
import pytest
from unittest.mock import AsyncMock, MagicMock, patch, call

from core_app.core.shared_state import SharedState
from core_app.infrastructure.telegram.bot_manager import BotManager
from telethon.errors.rpcerrorlist import FloodWaitError, UserAlreadyParticipantError
from telethon.tl.functions.channels import InviteToChannelRequest, EditAdminRequest


class TestBotManagerMultiGroup:
    def test_get_target_group_ids(self, in_memory_db):
        """Verify _get_target_group_ids aggregates IDs from shared_state and storage_groups table."""
        main_db = in_memory_db["main_db"]
        bot_mgr = BotManager(main_db)

        # Populate storage_groups table in DB
        conn = main_db._get_conn()
        cursor = conn.cursor()
        cursor.execute(
            "INSERT INTO storage_groups (group_index, telegram_group_id, group_name, created_at, msg_count, is_active) VALUES (?, ?, ?, ?, ?, ?)",
            (1, -100111, "TDrive_1", "2026-07-24 12:00:00", 0, 1),
        )
        cursor.execute(
            "INSERT INTO storage_groups (group_index, telegram_group_id, group_name, created_at, msg_count, is_active) VALUES (?, ?, ?, ?, ?, ?)",
            (2, -100222, "TDrive_2", "2026-07-24 12:05:00", 0, 0),
        )
        conn.commit()

        shared_state = SharedState()
        shared_state.group_id_map = {1: -100111, 2: -100222, 3: -100333}
        shared_state.group_id = -100111

        target_ids = bot_mgr._get_target_group_ids(shared_state)
        assert set(target_ids) == {-100111, -100222, -100333}

    @pytest.mark.asyncio
    async def test_invite_and_promote_bot_multi_group(self, in_memory_db):
        """Verify _invite_and_promote_bot invites and promotes worker bot across all storage groups."""
        main_db = in_memory_db["main_db"]
        bot_mgr = BotManager(main_db)

        shared_state = SharedState()
        shared_state.group_id_map = {1: -100111, 2: -100222}

        mock_client = AsyncMock()
        mock_client.get_input_entity = AsyncMock(return_value="mock_bot_entity")
        shared_state.client = mock_client

        success = await bot_mgr._invite_and_promote_bot(shared_state, "tdrive_worker_1_bot")

        assert success is True
        # Verify get_input_entity called with username
        mock_client.get_input_entity.assert_called_with("tdrive_worker_1_bot")

        # Verify client RPC calls (InviteToChannelRequest & EditAdminRequest) were executed for both groups
        call_args_list = mock_client.call_args_list
        # Each group should get an invite call and an edit admin call (total 4 RPC calls)
        channels_targeted = set()
        for call_item in call_args_list:
            req = call_item.args[0]
            if isinstance(req, (InviteToChannelRequest, EditAdminRequest)):
                channels_targeted.add(req.channel)

        assert channels_targeted == {-100111, -100222}

    def test_bot_manager_crud(self, in_memory_db):
        """Verify worker_bots DB table CRUD operations."""
        main_db = in_memory_db["main_db"]
        bot_mgr = BotManager(main_db)

        assert bot_mgr.get_all_bots() == []
        assert bot_mgr.add_bot(12345, "token_12345", "test_bot") is True

        bots = bot_mgr.get_all_bots()
        assert len(bots) == 1
        assert bots[0]["username"] == "test_bot"

        assert bot_mgr.mark_bot_joined(12345) is True
        bots = bot_mgr.get_all_bots()
        assert bots[0]["group_joined"] == 1

        assert bot_mgr.remove_bot(12345) is True
        assert bot_mgr.get_all_bots() == []

    @pytest.mark.asyncio
    async def test_init_saved_bots_sets_worker_name_preventing_duplicate_recovery(self, in_memory_db):
        """Verify init_saved_bots sets tdrive_worker_name so recover_lost_bots does not duplicate clients."""
        main_db = in_memory_db["main_db"]
        bot_mgr = BotManager(main_db)
        bot_mgr.add_bot(1001, "1001:token_abc", "worker_1_bot")
        bot_mgr.mark_bot_joined(1001)

        state = SharedState()
        state.api_id = 12345
        state.api_hash = "hash123"
        state.client = AsyncMock()
        state.client.is_connected = MagicMock(return_value=True)
        state.clients_pool = []

        mock_bot_client = AsyncMock()
        mock_bot_client.start = AsyncMock()
        mock_bot_client.is_user_authorized = AsyncMock(return_value=True)
        mock_bot_client.is_connected = MagicMock(return_value=True)
        mock_me = MagicMock()
        mock_me.username = "worker_1_bot"
        mock_bot_client.get_me = AsyncMock(return_value=mock_me)

        with patch("core_app.infrastructure.telegram.bot_manager.TelegramClient", return_value=mock_bot_client):
            await bot_mgr.init_saved_bots(state)

        assert len(state.clients_pool) == 1
        assert getattr(state.clients_pool[0], "tdrive_worker_name", None) == "worker_1_bot"

        with (
            patch.object(
                bot_mgr,
                "_query_mybots_list",
                AsyncMock(return_value=(1, [{"username": "worker_1_bot", "callback_data": b"cb"}])),
            ),
            patch.object(bot_mgr, "_boot_and_invite_bot", AsyncMock()) as mock_boot,
        ):
            await bot_mgr.recover_lost_bots(state)

        mock_boot.assert_not_awaited()
        assert len(state.clients_pool) == 1

    @pytest.mark.asyncio
    async def test_invite_and_promote_bot_to_group_single_target(self, in_memory_db):
        """Verify invite_and_promote_bot_to_group invites and promotes to the specified group only."""
        main_db = in_memory_db["main_db"]
        bot_mgr = BotManager(main_db)

        shared_state = SharedState()
        mock_client = AsyncMock()
        mock_client.get_input_entity = AsyncMock(return_value="mock_bot_entity")
        shared_state.client = mock_client

        ok = await bot_mgr.invite_and_promote_bot_to_group(shared_state, "tdrive_worker_1_bot", -100777)
        assert ok is True

        channels_targeted = {
            c.args[0].channel
            for c in mock_client.call_args_list
            if isinstance(c.args[0], (InviteToChannelRequest, EditAdminRequest))
        }
        assert channels_targeted == {-100777}

    @pytest.mark.asyncio
    async def test_init_saved_bots_disconnects_skipped_bots(self, in_memory_db):
        """Regression test: bots skipped due to group_joined=0 or unauthorized must be disconnected."""
        main_db = in_memory_db["main_db"]
        bot_mgr = BotManager(main_db)
        bot_mgr.add_bot(2001, "2001:token_unjoined", "unjoined_bot")

        state = SharedState()
        state.api_id = 12345
        state.api_hash = "hash123"
        state.clients_pool = []

        mock_bot_client = AsyncMock()
        mock_bot_client.start = AsyncMock()
        mock_bot_client.is_user_authorized = AsyncMock(return_value=True)
        mock_bot_client.is_connected = MagicMock(return_value=True)
        mock_bot_client.disconnect = AsyncMock()

        with patch("core_app.infrastructure.telegram.bot_manager.TelegramClient", return_value=mock_bot_client):
            await bot_mgr.init_saved_bots(state)

        assert state.clients_pool == []
        mock_bot_client.disconnect.assert_awaited_once()


class TestBotManagerLifecycleAndRecovery:
    def test_update_token_and_cache_property(self, in_memory_db):
        bot_mgr = BotManager(in_memory_db["main_db"])
        bot_mgr.add_bot(501, "501:old_tok", "upd_bot")
        assert bot_mgr.update_bot_token(501, "501:new_tok") is True
        assert bot_mgr.get_all_bots()[0]["token"] == "501:new_tok"

        bot_mgr._cached_mybots = (77, [{"username": "x", "callback_data": b"x"}])
        assert bot_mgr._cached_mybots[0] == 77
        bot_mgr._invalidate_mybots_cache()
        assert bot_mgr._cached_mybots is None

    @pytest.mark.asyncio
    async def test_safe_disconnect_handles_all_states(self):
        await BotManager._safe_disconnect(None)

        disc_client = MagicMock()
        disc_client.is_connected.return_value = False
        disc_client.disconnect = AsyncMock()
        await BotManager._safe_disconnect(disc_client)
        disc_client.disconnect.assert_not_awaited()

        conn_client = MagicMock()
        conn_client.is_connected.return_value = True
        conn_client.disconnect = AsyncMock()
        await BotManager._safe_disconnect(conn_client)
        conn_client.disconnect.assert_awaited_once()

        err_client = MagicMock()
        err_client.is_connected.return_value = True
        err_client.disconnect = AsyncMock(side_effect=RuntimeError("boom"))
        await BotManager._safe_disconnect(err_client)

    @pytest.mark.asyncio
    async def test_start_worker_client_edge_cases(self):
        bot_mgr = BotManager(MagicMock())
        state = SharedState()
        state.api_id = 1
        state.api_hash = "h"
        state.clients_pool = []

        # Unauthorized
        c_unauth = AsyncMock()
        c_unauth.start = AsyncMock()
        c_unauth.is_user_authorized = AsyncMock(return_value=False)
        c_unauth.is_connected = MagicMock(return_value=True)
        with patch("core_app.infrastructure.telegram.bot_manager.TelegramClient", return_value=c_unauth):
            assert await bot_mgr._start_worker_client(state, "u1", "t1") == (False, False)
        c_unauth.disconnect.assert_awaited_once()

        # require_get_me=True success
        c_ok = AsyncMock()
        c_ok.start = AsyncMock()
        c_ok.is_user_authorized = AsyncMock(return_value=True)
        c_ok.is_connected = MagicMock(return_value=True)
        c_ok.get_me = AsyncMock(return_value=MagicMock(username="ok_bot"))
        with patch("core_app.infrastructure.telegram.bot_manager.TelegramClient", return_value=c_ok):
            assert await bot_mgr._start_worker_client(state, "ok_bot", "t_ok", require_get_me=True) == (True, False)
        c_ok.get_me.assert_awaited_once()

        # Timeout
        c_to = AsyncMock()
        c_to.start = AsyncMock(side_effect=asyncio.TimeoutError())
        c_to.is_connected = MagicMock(return_value=True)
        with patch("core_app.infrastructure.telegram.bot_manager.TelegramClient", return_value=c_to):
            assert await bot_mgr._start_worker_client(state, "to_bot", "t_to") == (False, False)
        c_to.disconnect.assert_awaited_once()

        # CancelledError re-raises and disconnects
        c_cancel = AsyncMock()
        c_cancel.start = AsyncMock(side_effect=asyncio.CancelledError())
        c_cancel.is_connected = MagicMock(return_value=True)
        with patch("core_app.infrastructure.telegram.bot_manager.TelegramClient", return_value=c_cancel):
            with pytest.raises(asyncio.CancelledError):
                await bot_mgr._start_worker_client(state, "can_bot", "t_can")
        c_cancel.disconnect.assert_awaited_once()

        # Expired token exception
        c_exp = AsyncMock()
        c_exp.start = AsyncMock(side_effect=RuntimeError("Access token expired"))
        c_exp.is_connected = MagicMock(return_value=True)
        with patch("core_app.infrastructure.telegram.bot_manager.TelegramClient", return_value=c_exp):
            assert await bot_mgr._start_worker_client(state, "exp_bot", "t_exp") == (False, True)

        # Generic exception
        c_err = AsyncMock()
        c_err.start = AsyncMock(side_effect=RuntimeError("network down"))
        c_err.is_connected = MagicMock(return_value=True)
        with patch("core_app.infrastructure.telegram.bot_manager.TelegramClient", return_value=c_err):
            assert await bot_mgr._start_worker_client(state, "err_bot", "t_err") == (False, False)

    @pytest.mark.asyncio
    async def test_refresh_and_retry_expired_bot_paths(self, in_memory_db):
        bot_mgr = BotManager(in_memory_db["main_db"])
        bot_mgr.add_bot(700, "700:expired", "exp_bot")
        bot_mgr.mark_bot_joined(700)
        state = SharedState()

        # Not found even after cache invalidation
        with patch.object(bot_mgr, "_query_mybots_list", AsyncMock(return_value=(1, []))):
            assert await bot_mgr._refresh_and_retry_expired_bot(state, 700, "exp_bot", 1) is False

        # Cache miss -> invalidates -> finds -> click fails
        with (
            patch.object(
                bot_mgr,
                "_query_mybots_list",
                AsyncMock(side_effect=[(1, []), (2, [{"username": "exp_bot", "callback_data": b"cb"}])]),
            ),
            patch.object(bot_mgr, "_click_bot_button", AsyncMock(return_value=None)),
        ):
            assert await bot_mgr._refresh_and_retry_expired_bot(state, 700, "exp_bot", 1) is False

        # Token fetch fails
        with (
            patch.object(
                bot_mgr,
                "_query_mybots_list",
                AsyncMock(return_value=(2, [{"username": "exp_bot", "callback_data": b"cb"}])),
            ),
            patch.object(bot_mgr, "_click_bot_button", AsyncMock(return_value=10)),
            patch.object(bot_mgr, "_get_token_and_navigate_back", AsyncMock(return_value=(None, 2))),
        ):
            assert await bot_mgr._refresh_and_retry_expired_bot(state, 700, "exp_bot", 1) is False

        # Happy path updates DB token and retries start
        with (
            patch.object(
                bot_mgr,
                "_query_mybots_list",
                AsyncMock(return_value=(2, [{"username": "exp_bot", "callback_data": b"cb"}])),
            ),
            patch.object(bot_mgr, "_click_bot_button", AsyncMock(return_value=10)),
            patch.object(bot_mgr, "_get_token_and_navigate_back", AsyncMock(return_value=("700:fresh", 2))),
            patch.object(bot_mgr, "_start_worker_client", AsyncMock(return_value=(True, False))),
        ):
            assert await bot_mgr._refresh_and_retry_expired_bot(state, 700, "exp_bot", 1) is True
        assert bot_mgr.get_all_bots()[0]["token"] == "700:fresh"

    @pytest.mark.asyncio
    async def test_init_saved_bots_empty_and_concurrent_mixed_results(self, in_memory_db):
        bot_mgr = BotManager(in_memory_db["main_db"])
        state = SharedState()
        state.clients_pool = []

        # Empty DB returns early
        await bot_mgr.init_saved_bots(state)

        bot_mgr.add_bot(1, "1:ok", "ok_bot")
        bot_mgr.mark_bot_joined(1)
        bot_mgr.add_bot(2, "2:fail", "fail_bot")
        bot_mgr.mark_bot_joined(2)
        bot_mgr.add_bot(3, "3:exp", "exp_bot")
        bot_mgr.mark_bot_joined(3)

        async def _fake_start(_ss, username, _tok, **_kw):
            if username == "ok_bot":
                return True, False
            if username == "fail_bot":
                return False, False
            return False, True

        with (
            patch.object(bot_mgr, "_start_worker_client", side_effect=_fake_start),
            patch.object(bot_mgr, "_refresh_and_retry_expired_bot", AsyncMock(return_value=True)) as refresh_mock,
        ):
            await bot_mgr.init_saved_bots(state)
        refresh_mock.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_recover_lost_bots_all_branches(self, in_memory_db):
        main_db = in_memory_db["main_db"]
        bot_mgr = BotManager(main_db)
        state = SharedState()
        state.clients_pool = []

        # Disconnected main client early return
        state.client = MagicMock(is_connected=MagicMock(return_value=False))
        await bot_mgr.recover_lost_bots(state)

        # Already at target_count early return
        state.client = MagicMock(is_connected=MagicMock(return_value=True))
        state.clients_pool = [MagicMock(is_connected=MagicMock(return_value=True)) for _ in range(5)]
        await bot_mgr.recover_lost_bots(state, target_count=5)

        # Empty mybots early return
        state.clients_pool = []
        with patch.object(bot_mgr, "_query_mybots_list", AsyncMock(return_value=(None, []))):
            await bot_mgr.recover_lost_bots(state)

        # Full sync: delete missing, recover new (valid + malformed), skip in-pool, refresh stale
        bot_mgr.add_bot(10, "10:del", "deleted_bot")
        bot_mgr.add_bot(11, "11:keep", "active_bot")
        bot_mgr.add_bot(12, "12:old", "stale_bot")
        active_client = MagicMock(is_connected=MagicMock(return_value=True), tdrive_worker_name="active_bot")
        state.clients_pool = [active_client]

        bf_bots = [
            {"username": "active_bot", "callback_data": b"a"},
            {"username": "stale_bot", "callback_data": b"s"},
            {"username": "new_bot", "callback_data": b"n"},
            {"username": "bad_tok_bot", "callback_data": b"b"},
        ]

        async def _fake_get_token(_ss, opt_id):
            mapping = {
                101: ("123456789:new_valid_secret", 99),
                102: ("not-a-valid-token", 99),
                103: ("12:updated_secret", 99),
            }
            return mapping.get(opt_id, (None, 99))

        async def _fake_click(_ss, _mid, cb):
            return {b"n": 101, b"b": 102, b"s": 103}.get(cb)

        sync_mock = MagicMock()
        main_db.sync_manager = sync_mock

        with (
            patch.object(bot_mgr, "_query_mybots_list", AsyncMock(return_value=(1, bf_bots))),
            patch.object(bot_mgr, "_click_bot_button", side_effect=_fake_click),
            patch.object(bot_mgr, "_get_token_and_navigate_back", side_effect=_fake_get_token),
            patch.object(bot_mgr, "_boot_and_invite_bot", AsyncMock(return_value=True)) as boot_mock,
        ):
            await bot_mgr.recover_lost_bots(state)

        remaining = {b["username"]: b for b in bot_mgr.get_all_bots()}
        assert "deleted_bot" not in remaining
        assert "new_bot" in remaining
        assert "bad_tok_bot" not in remaining
        assert remaining["stale_bot"]["token"] == "12:updated_secret"
        assert boot_mock.await_count == 2
        sync_mock.set_busy.assert_any_call(True)
        assert sync_mock.set_busy.call_args_list[-1] == call(False)

    @pytest.mark.asyncio
    async def test_boot_and_invite_bot_error_paths(self, in_memory_db):
        bot_mgr = BotManager(in_memory_db["main_db"])
        bot_mgr.add_bot(801, "801:tok", "hot_bot")
        state = SharedState()
        state.api_id = 1
        state.api_hash = "h"
        state.clients_pool = []

        # Success marks joined & appends to pool
        c_ok = AsyncMock()
        c_ok.start = AsyncMock()
        c_ok.is_connected = MagicMock(return_value=True)
        with (
            patch("core_app.infrastructure.telegram.bot_manager.TelegramClient", return_value=c_ok),
            patch.object(bot_mgr, "_invite_and_promote_bot", AsyncMock(return_value=True)),
        ):
            assert await bot_mgr._boot_and_invite_bot(state, "hot_bot", "801:tok") is True
        assert bot_mgr.get_all_bots()[0]["group_joined"] == 1
        assert c_ok in state.clients_pool

        # Invite False disconnects
        c_inv = AsyncMock()
        c_inv.start = AsyncMock()
        c_inv.is_connected = MagicMock(return_value=True)
        with (
            patch("core_app.infrastructure.telegram.bot_manager.TelegramClient", return_value=c_inv),
            patch.object(bot_mgr, "_invite_and_promote_bot", AsyncMock(return_value=False)),
        ):
            assert await bot_mgr._boot_and_invite_bot(state, "hot_bot", "801:tok") is False
        c_inv.disconnect.assert_awaited_once()

        # Timeout
        c_to = AsyncMock()
        c_to.start = AsyncMock(side_effect=asyncio.TimeoutError())
        c_to.is_connected = MagicMock(return_value=True)
        with patch("core_app.infrastructure.telegram.bot_manager.TelegramClient", return_value=c_to):
            assert await bot_mgr._boot_and_invite_bot(state, "hot_bot", "801:tok") is False

        # CancelledError
        c_can = AsyncMock()
        c_can.start = AsyncMock(side_effect=asyncio.CancelledError())
        c_can.is_connected = MagicMock(return_value=True)
        with patch("core_app.infrastructure.telegram.bot_manager.TelegramClient", return_value=c_can):
            with pytest.raises(asyncio.CancelledError):
                await bot_mgr._boot_and_invite_bot(state, "hot_bot", "801:tok")

        # Generic error
        c_err = AsyncMock()
        c_err.start = AsyncMock(side_effect=RuntimeError("boom"))
        c_err.is_connected = MagicMock(return_value=True)
        with patch("core_app.infrastructure.telegram.bot_manager.TelegramClient", return_value=c_err):
            assert await bot_mgr._boot_and_invite_bot(state, "hot_bot", "801:tok") is False

    @pytest.mark.asyncio
    async def test_provision_missing_bots_all_statuses(self, in_memory_db):
        main_db = in_memory_db["main_db"]
        bot_mgr = BotManager(main_db)
        sync_mock = MagicMock()
        main_db.sync_manager = sync_mock
        state = SharedState()
        state.connection_emitter = MagicMock()

        # Full pool early return
        await bot_mgr.provision_missing_bots(state, target_count=0)

        # Disconnected main client early return
        state.client = MagicMock(is_connected=MagicMock(return_value=False))
        await bot_mgr.provision_missing_bots(state, target_count=1)

        # rate_limited -> retry -> created(invite ok) -> created(invite fail) -> limit_reached
        state.client = MagicMock(is_connected=MagicMock(return_value=True))
        outcomes = [
            {"status": "rate_limited", "wait_seconds": 1},
            {"status": "retry"},
            {"status": "created", "bot_id": 901, "token": "901:t1", "username": "p1_bot"},
            {"status": "created", "bot_id": 902, "token": "902:t2", "username": "p2_bot"},
            {"status": "limit_reached"},
        ]
        with (
            patch("core_app.infrastructure.telegram.bot_manager.asyncio.sleep", new_callable=AsyncMock),
            patch.object(bot_mgr._botfather, "create_new_bot", AsyncMock(side_effect=outcomes)),
            patch.object(bot_mgr, "_invite_and_promote_bot", AsyncMock(side_effect=[True, False])),
            patch.object(bot_mgr, "_start_worker_client", AsyncMock(return_value=(True, False))) as start_mock,
        ):
            await bot_mgr.provision_missing_bots(state, target_count=5)

        state.connection_emitter.assert_called_once_with("bot_limit_reached")
        start_mock.assert_awaited_once()
        bots = {b["bot_id"]: b for b in bot_mgr.get_all_bots()}
        assert bots[901]["group_joined"] == 1
        assert bots[902]["group_joined"] == 0
        assert sync_mock.set_busy.call_args_list[-1] == call(False)

        # TimeoutError breaks loop
        with patch.object(bot_mgr._botfather, "create_new_bot", AsyncMock(side_effect=asyncio.TimeoutError())):
            await bot_mgr.provision_missing_bots(state, target_count=5)

    @pytest.mark.asyncio
    async def test_invite_and_promote_error_and_floodwait_paths(self, in_memory_db):
        bot_mgr = BotManager(in_memory_db["main_db"])
        state = SharedState()

        # No target groups / no client / entity failure
        assert await bot_mgr._invite_and_promote_bot(state, "b") is False
        state.group_id = -1001
        state.client = None
        assert await bot_mgr._invite_and_promote_bot(state, "b") is False
        assert await bot_mgr.invite_and_promote_bot_to_group(state, "b", -1001) is False

        client = AsyncMock()
        client.get_input_entity = AsyncMock(side_effect=RuntimeError("no entity"))
        state.client = client
        assert await bot_mgr._invite_and_promote_bot(state, "b") is False
        assert await bot_mgr.invite_and_promote_bot_to_group(state, "b", -1001) is False

        # UserAlreadyParticipantError continues to promote; FloodWait retries and succeeds
        fw = FloodWaitError(request=None, capture=1)
        client.side_effect = [UserAlreadyParticipantError(request=None), fw, None]
        with patch("core_app.infrastructure.telegram.bot_manager.asyncio.sleep", new_callable=AsyncMock):
            assert await bot_mgr._invite_and_promote_in_group(client, "ent", "b", -1001) is True

        # Invite generic error + promote generic error returns False
        client.side_effect = [RuntimeError("inv fail"), RuntimeError("prom fail")]
        assert await bot_mgr._invite_and_promote_in_group(client, "ent", "b", -1001) is False


class TestBotManagerWorkerIdTagging:
    """Tests for parsing bot IDs from tokens and tagging worker clients."""

    def test_parse_bot_id_from_token_valid_and_malformed(self):
        """_parse_bot_id_from_token extracts positive numeric prefixes and rejects malformed tokens."""
        assert BotManager._parse_bot_id_from_token("7837032305:ABC_secret") == 7837032305
        assert BotManager._parse_bot_id_from_token("42:token:with:colons") == 42
        assert BotManager._parse_bot_id_from_token("") is None
        assert BotManager._parse_bot_id_from_token(None) is None
        assert BotManager._parse_bot_id_from_token("not-a-number:secret") is None
        assert BotManager._parse_bot_id_from_token("0:secret") is None
        assert BotManager._parse_bot_id_from_token("-5:secret") is None
        assert BotManager._parse_bot_id_from_token("12345") is None
        assert BotManager._parse_bot_id_from_token(":without-prefix") is None

    @pytest.mark.asyncio
    async def test_start_worker_client_attaches_worker_id(self, in_memory_db):
        """_start_worker_client tags the pooled client with tdrive_worker_id from the token."""
        bot_mgr = BotManager(in_memory_db["main_db"])
        state = SharedState()
        state.api_id = 12345
        state.api_hash = "hash123"
        state.clients_pool = []

        bot_client = AsyncMock()
        bot_client.start = AsyncMock()
        bot_client.is_user_authorized = AsyncMock(return_value=True)
        bot_client.is_connected = MagicMock(return_value=True)

        with patch("core_app.infrastructure.telegram.bot_manager.TelegramClient", return_value=bot_client):
            added, expired = await bot_mgr._start_worker_client(
                state, "worker_bot", "777001:secret-token", group_joined=1
            )

        assert (added, expired) == (True, False)
        assert state.clients_pool == [bot_client]
        assert bot_client.tdrive_worker_name == "worker_bot"
        assert bot_client.tdrive_worker_id == 777001

    @pytest.mark.asyncio
    async def test_start_worker_client_malformed_token_sets_none_worker_id(self, in_memory_db):
        """Malformed tokens leave tdrive_worker_id as None instead of raising."""
        bot_mgr = BotManager(in_memory_db["main_db"])
        state = SharedState()
        state.api_id = 12345
        state.api_hash = "hash123"
        state.clients_pool = []

        bot_client = AsyncMock()
        bot_client.start = AsyncMock()
        bot_client.is_user_authorized = AsyncMock(return_value=True)
        bot_client.is_connected = MagicMock(return_value=True)

        with patch("core_app.infrastructure.telegram.bot_manager.TelegramClient", return_value=bot_client):
            added, expired = await bot_mgr._start_worker_client(
                state, "legacy_bot", "malformed-token", group_joined=1
            )

        assert (added, expired) == (True, False)
        assert bot_client.tdrive_worker_name == "legacy_bot"
        assert bot_client.tdrive_worker_id is None

    @pytest.mark.asyncio
    async def test_boot_and_invite_bot_attaches_worker_id(self, in_memory_db):
        """_boot_and_invite_bot attaches tdrive_worker_id before inviting and pooling the client."""
        bot_mgr = BotManager(in_memory_db["main_db"])
        bot_mgr.add_bot(888002, "888002:secret", "boot_bot")
        state = SharedState()
        state.api_id = 12345
        state.api_hash = "hash123"
        state.clients_pool = []
        state.connection_emitter = MagicMock()

        bot_client = AsyncMock()
        bot_client.start = AsyncMock()
        bot_client.is_connected = MagicMock(return_value=True)

        with (
            patch("core_app.infrastructure.telegram.bot_manager.TelegramClient", return_value=bot_client),
            patch.object(bot_mgr, "_invite_and_promote_bot", AsyncMock(return_value=True)),
        ):
            result = await bot_mgr._boot_and_invite_bot(state, "boot_bot", "888002:secret")

        assert result is True
        assert state.clients_pool == [bot_client]
        assert bot_client.tdrive_worker_name == "boot_bot"
        assert bot_client.tdrive_worker_id == 888002
