"""
Unit tests for AuthService initialize_drive multi-group initialization and storage_groups DB population.
"""

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from core_app.core.shared_state import SharedState
from core_app.application.auth.auth_service import AuthService


class TestAuthServiceMultiGroupInit:
    @pytest.mark.asyncio
    async def test_initialize_drive_multi_group(self, in_memory_db):
        """Verify initialize_drive scans multi-groups, mutes notifications, populates storage_groups, and triggers snapshot restore."""
        main_db = in_memory_db["main_db"]
        shared_state = SharedState()
        shared_state.api_id = 999888
        shared_state.api_hash = "fake_hash"

        mock_client = AsyncMock()
        mock_client.is_connected = MagicMock(return_value=True)

        auth_service = AuthService(shared_state)

        discovered_groups = [(1, -100111, "TDrive"), (2, -100222, "TDrive_2")]

        mock_mute = AsyncMock()
        mock_init_db = AsyncMock(return_value=True)

        with (
            patch("core_app.core.utils.ensure_client_connected", AsyncMock(return_value=mock_client)),
            patch(
                "core_app.infrastructure.telegram.telegram_comms.get_all_tdrive_groups",
                AsyncMock(return_value=discovered_groups),
            ),
            patch("core_app.infrastructure.telegram.telegram_comms._ensure_permanently_muted", mock_mute),
            patch("core_app.infrastructure.telegram.metadata_manager.MetadataManager.initialize_db", mock_init_db),
        ):
            res = await auth_service.initialize_drive()

        assert res.get("success") is True

        # 1. Verify _ensure_permanently_muted called on both groups
        assert mock_mute.call_count == 2
        mock_mute.assert_any_call(shared_state, -100111)
        mock_mute.assert_any_call(shared_state, -100222)

        # 2. Verify SQLite storage_groups table populated correctly
        conn = main_db._get_conn()
        cursor = conn.cursor()
        cursor.execute("SELECT group_index, telegram_group_id, is_active FROM storage_groups ORDER BY group_index")
        rows = cursor.fetchall()
        assert len(rows) == 2
        assert rows[0]["group_index"] == 1 and rows[0]["telegram_group_id"] == -100111 and rows[0]["is_active"] == 0
        assert rows[1]["group_index"] == 2 and rows[1]["telegram_group_id"] == -100222 and rows[1]["is_active"] == 1

        # 3. Verify shared_state mappings and active group index
        assert shared_state.group_id_map == {1: -100111, 2: -100222}
        assert shared_state.active_group_index == 2
        assert shared_state.group_id == -100222

        # 4. Verify metadata_manager.initialize_db called with group IDs
        assert mock_init_db.called
        init_db_args = mock_init_db.call_args
        assert init_db_args.kwargs.get("group_id") == [-100111, -100222]

    @pytest.mark.asyncio
    async def test_initialize_drive_populates_msg_count_and_preserves_storage_groups(self, in_memory_db):
        """Verify initialize_drive queries real message count and upserts storage_groups after snapshot restore."""
        main_db = in_memory_db["main_db"]
        shared_state = SharedState()
        shared_state.api_id = 999888
        shared_state.api_hash = "fake_hash"

        mock_client = AsyncMock()
        mock_client.is_connected = MagicMock(return_value=True)
        auth_service = AuthService(shared_state)

        discovered_groups = [(1, -100111, "TDrive"), (2, -100222, "TDrive_2")]

        with (
            patch("core_app.core.utils.ensure_client_connected", AsyncMock(return_value=mock_client)),
            patch(
                "core_app.infrastructure.telegram.telegram_comms.get_all_tdrive_groups",
                AsyncMock(return_value=discovered_groups),
            ),
            patch("core_app.infrastructure.telegram.telegram_comms._ensure_permanently_muted", AsyncMock()),
            patch(
                "core_app.infrastructure.telegram.telegram_comms.get_group_message_count", AsyncMock(return_value=4321)
            ),
            patch(
                "core_app.infrastructure.telegram.metadata_manager.MetadataManager.initialize_db",
                AsyncMock(return_value=True),
            ),
        ):
            res = await auth_service.initialize_drive()

        assert res.get("success") is True
        assert shared_state.current_group_msg_count == 4321

        cursor = main_db._get_conn().cursor()
        cursor.execute("SELECT group_index, msg_count, is_active FROM storage_groups ORDER BY group_index")
        rows = cursor.fetchall()
        assert len(rows) == 2
        assert rows[1]["group_index"] == 2
        assert rows[1]["msg_count"] == 4321
        assert rows[1]["is_active"] == 1

    @pytest.mark.asyncio
    async def test_perform_logout_disconnects_worker_bots_and_resets_group_state(self):
        """Verify perform_logout disconnects all pool bots and clears multi-group state."""
        shared_state = SharedState()
        shared_state.client = AsyncMock()
        shared_state.client.is_connected = MagicMock(return_value=True)
        shared_state.api_id = 12345
        shared_state.api_hash = "hash"
        shared_state.is_logged_in = True
        shared_state.group_id = -100222
        shared_state.group_id_map = {1: -100111, 2: -100222}
        shared_state.active_group_index = 2
        shared_state.current_group_msg_count = 500

        bot1 = AsyncMock()
        bot1.is_connected = MagicMock(return_value=True)
        bot2 = AsyncMock()
        bot2.is_connected = MagicMock(return_value=False)
        shared_state.clients_pool = [bot1, bot2]

        auth_service = AuthService(shared_state)
        res = await auth_service.perform_logout()

        assert res == {"success": True}
        bot1.disconnect.assert_awaited_once()
        bot2.disconnect.assert_not_awaited()
        assert shared_state.clients_pool == []
        assert shared_state.group_id is None
        assert shared_state.group_id_map == {}
        assert shared_state.active_group_index == 1
        assert shared_state.current_group_msg_count == 0


class TestAuthServiceIpCountryDetection:
    def test_extract_country_code_validation(self):
        """Verify _extract_country_code accepts valid ISO-2 codes and rejects invalid inputs."""
        from core_app.application.auth.auth_service import _extract_country_code

        assert _extract_country_code({"country": " tw "}, "country") == "TW"
        assert _extract_country_code({"country_code": "jp"}, "country_code") == "JP"
        assert _extract_country_code({"country": "Taiwan"}, "country") is None
        assert _extract_country_code({"country": "12"}, "country") is None
        assert _extract_country_code({"country": None}, "country") is None
        assert _extract_country_code(["TW"], "country") is None

    @pytest.mark.asyncio
    async def test_detect_country_by_ip_success_and_cache(self):
        """Verify detect_country_by_ip caches a valid ISO country code from the primary provider."""
        auth_service = AuthService(SharedState())
        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.json = AsyncMock(return_value={"country": "JP"})

        mock_get_cm = AsyncMock()
        mock_get_cm.__aenter__ = AsyncMock(return_value=mock_resp)
        mock_get_cm.__aexit__ = AsyncMock(return_value=False)

        mock_session = MagicMock()
        mock_session.get = MagicMock(return_value=mock_get_cm)
        mock_session_cm = AsyncMock()
        mock_session_cm.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session_cm.__aexit__ = AsyncMock(return_value=False)

        with patch(
            "core_app.application.auth.auth_service.aiohttp.ClientSession", return_value=mock_session_cm
        ) as mock_cls:
            res1 = await auth_service.detect_country_by_ip()
            res2 = await auth_service.detect_country_by_ip()

        assert res1 == {"success": True, "country_code": "JP"}
        assert res2 == {"success": True, "country_code": "JP"}
        mock_cls.assert_called_once()
        mock_session.get.assert_called_once()

    @pytest.mark.asyncio
    async def test_detect_country_by_ip_fallback_and_offline_graceful(self):
        """Verify fallback across providers and graceful failure when offline."""
        auth_service = AuthService(SharedState())

        bad_resp = MagicMock()
        bad_resp.status = 503
        good_resp = MagicMock()
        good_resp.status = 200
        good_resp.json = AsyncMock(return_value={"country_code": "TW"})

        bad_cm = AsyncMock()
        bad_cm.__aenter__ = AsyncMock(return_value=bad_resp)
        bad_cm.__aexit__ = AsyncMock(return_value=False)
        good_cm = AsyncMock()
        good_cm.__aenter__ = AsyncMock(return_value=good_resp)
        good_cm.__aexit__ = AsyncMock(return_value=False)

        mock_session = MagicMock()
        mock_session.get = MagicMock(side_effect=[bad_cm, good_cm])
        mock_session_cm = AsyncMock()
        mock_session_cm.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session_cm.__aexit__ = AsyncMock(return_value=False)

        with patch("core_app.application.auth.auth_service.aiohttp.ClientSession", return_value=mock_session_cm):
            res = await auth_service.detect_country_by_ip()

        assert res == {"success": True, "country_code": "TW"}
        assert mock_session.get.call_count == 2

        # Offline / strict_network_guard blocks outgoing requests cleanly
        offline_service = AuthService(SharedState())
        offline_res = await offline_service.detect_country_by_ip()
        assert offline_res == {"success": False, "country_code": ""}


class TestAuthServiceP2EdgeCases:
    @pytest.mark.asyncio
    async def test_check_startup_login_retries_transient_network_error(self):
        """P2 3.2: check_startup_login retries brief network errors before falling back to expired_session."""
        auth = AuthService(SharedState())
        fake_client = MagicMock()
        fake_client.connect = AsyncMock(side_effect=[ConnectionError("net down"), None])
        fake_client.is_user_authorized = AsyncMock(return_value=True)
        fake_client.is_connected.return_value = True

        with (
            patch.object(auth, "_get_saved_api_credentials", return_value=(12345, "hash123")),
            patch("core_app.application.auth.auth_service.SessionManager.load_session", return_value="sess"),
            patch("core_app.application.auth.auth_service.TelegramClient", return_value=fake_client),
            patch.object(auth, "initialize_drive", AsyncMock(return_value={"success": True})),
            patch("core_app.application.auth.auth_service.asyncio.sleep", AsyncMock()),
        ):
            res = await auth.check_startup_login()

        assert res == {"logged_in": True}
        assert fake_client.connect.await_count == 2

    @pytest.mark.asyncio
    async def test_auth_error_mappings_for_api_expired_code_and_flood_wait(self):
        """P2 3.2: Map ApiIdInvalidError, PhoneCodeExpiredError, and FloodWaitError explicitly."""
        from telethon.errors import ApiIdInvalidError, FloodWaitError, PhoneCodeExpiredError
        from core_app.core.errors import ErrorCode

        state = SharedState()
        state.phone = "+886912345678"
        state.phone_code_hash = "h"
        fake_client = MagicMock()
        state.client = fake_client
        auth = AuthService(state)

        fake_client.send_code_request = AsyncMock(side_effect=ApiIdInvalidError(request=None))
        assert (await auth.send_code_request("+886912345678"))["error_code"] == ErrorCode.INVALID_API_CREDENTIALS

        fake_client.send_code_request = AsyncMock(side_effect=FloodWaitError(request=None, capture=15))
        assert (await auth.send_code_request("+886912345678"))["error_code"] == ErrorCode.FLOOD_WAIT_ERROR

        fake_client.sign_in = AsyncMock(side_effect=PhoneCodeExpiredError(request=None))
        assert (await auth.submit_verification_code("12345"))["error_code"] == ErrorCode.INVALID_VERIFICATION_CODE

        fake_client.sign_in = AsyncMock(side_effect=FloodWaitError(request=None, capture=10))
        assert (await auth.submit_verification_code("12345"))["error_code"] == ErrorCode.FLOOD_WAIT_ERROR
        assert (await auth.submit_password("  pw with spaces  "))["error_code"] == ErrorCode.FLOOD_WAIT_ERROR


class TestAuthServiceLogoutHardening:
    @pytest.mark.asyncio
    async def test_perform_logout_calls_log_out_and_disconnects_on_failure(self):
        """perform_logout() should call client.log_out() and still disconnect if log_out raises."""
        state = SharedState()
        state.api_id = 12345
        state.api_hash = "hash"
        state.is_logged_in = True

        client = AsyncMock()
        client.is_connected = MagicMock(return_value=True)
        client.log_out = AsyncMock(side_effect=RuntimeError("rpc error"))
        client.disconnect = AsyncMock()
        state.client = client

        auth = AuthService(state)
        with patch.object(auth, "_cleanup_local_user_data", return_value=(True, [])):
            res = await auth.perform_logout()

        assert res == {"success": True}
        client.log_out.assert_awaited_once()
        client.disconnect.assert_awaited_once()
        assert state.client is None
        assert state.is_logged_in is False

    def test_cleanup_local_user_data_retries_and_checks_sensitive_files(self, tmp_path):
        """_cleanup_local_user_data retries transient errors, ignores non-sensitive locks, and fails on locked auth files."""
        import os

        auth = AuthService(SharedState())

        # 1. Transient failure succeeds on retry
        target_ok = tmp_path / "ud_ok"
        target_ok.mkdir()
        (target_ok / "info.json").write_text("{}", encoding="utf-8")

        attempts = {"n": 0}
        real_rmtree = __import__("shutil").rmtree

        def flaky_rmtree(path, *args, **kwargs):
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise PermissionError("transient lock")
            return real_rmtree(path, *args, **kwargs)

        with (
            patch("core_app.application.auth.auth_service.shutil.rmtree", side_effect=flaky_rmtree),
            patch("core_app.application.auth.auth_service.time.sleep"),
        ):
            ok, failed = auth._cleanup_local_user_data(str(target_ok))

        assert ok is True
        assert failed == []
        assert not target_ok.exists()

        # 2. Locked non-sensitive cache file allows logout to succeed after deleting sensitive files
        target_partial = tmp_path / "ud_partial"
        target_partial.mkdir()
        (target_partial / "info.json").write_text("{}", encoding="utf-8")
        locked_blob = str(target_partial / "preview_cache_blobs" / "chunk.enc")

        def partial_rmtree(path, *args, **kwargs):
            onexc = kwargs.get("onexc")
            if onexc is None:
                raise PermissionError("locked blob")
            os.remove(target_partial / "info.json")
            onexc(os.unlink, locked_blob, PermissionError("locked blob"))

        with (
            patch("core_app.application.auth.auth_service.shutil.rmtree", side_effect=partial_rmtree),
            patch("core_app.application.auth.auth_service.time.sleep"),
        ):
            ok, failed = auth._cleanup_local_user_data(str(target_partial))

        assert ok is True
        assert failed == [locked_blob]
        assert not (target_partial / "info.json").exists()

        # 3. Locked sensitive file (info.json / .session.enc) returns failure
        target_sens = tmp_path / "ud_sens"
        target_sens.mkdir()
        locked_session = str(target_sens / "user_123.session.enc")

        def sensitive_fail_rmtree(path, *args, **kwargs):
            onexc = kwargs.get("onexc")
            if onexc is None:
                raise PermissionError("locked session")
            onexc(os.unlink, locked_session, PermissionError("locked session"))

        with (
            patch("core_app.application.auth.auth_service.shutil.rmtree", side_effect=sensitive_fail_rmtree),
            patch("core_app.application.auth.auth_service.time.sleep"),
        ):
            ok, failed = auth._cleanup_local_user_data(str(target_sens))

        assert ok is False
        assert failed == [locked_session]

    @pytest.mark.asyncio
    async def test_perform_logout_returns_error_when_sensitive_cleanup_fails(self):
        """perform_logout() must report failure if sensitive credential/session files remain on disk."""
        from core_app.core.errors import ErrorCode

        state = SharedState()
        state.is_logged_in = False
        auth = AuthService(state)
        with patch.object(auth, "_cleanup_local_user_data", return_value=(False, ["./file/user_data/info.json"])):
            res = await auth.perform_logout()

        assert res == {"success": False, "error_code": ErrorCode.INTERNAL_ERROR}

    @pytest.mark.asyncio
    async def test_check_startup_login_network_error_with_saved_creds_does_not_mark_expired(self):
        """Exhausting startup connect retries with ConnectionError returns network_error, not expired_session."""
        from core_app.core.errors import ErrorCode

        auth = AuthService(SharedState())
        fake_client = MagicMock()
        fake_client.connect = AsyncMock(side_effect=ConnectionError("offline"))
        fake_client.is_connected.return_value = False

        with (
            patch.object(auth, "_get_saved_api_credentials", return_value=(12345, "hash123")),
            patch("core_app.application.auth.auth_service.SessionManager.load_session", return_value="sess"),
            patch("core_app.application.auth.auth_service.TelegramClient", return_value=fake_client),
            patch("core_app.application.auth.auth_service.asyncio.sleep", AsyncMock()),
        ):
            res = await auth.check_startup_login()

        assert res == {"logged_in": False, "network_error": True, "error_code": ErrorCode.CONNECTION_FAILED}
        assert "expired_session" not in res
        assert fake_client.connect.await_count == 3

    @pytest.mark.asyncio
    async def test_check_startup_login_no_creds_and_os_offline_returns_network_error(self):
        """When OS reports no network and no credentials exist, startup returns network_error."""
        from core_app.core.errors import ErrorCode

        auth = AuthService(SharedState())
        with (
            patch.object(auth, "_get_saved_api_credentials", return_value=(None, None)),
            patch("core_app.application.auth.auth_service.utils.has_network_connectivity", return_value=False),
        ):
            res = await auth.check_startup_login()

        assert res == {"logged_in": False, "network_error": True, "error_code": ErrorCode.CONNECTION_FAILED}
