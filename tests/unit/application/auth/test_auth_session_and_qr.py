"""
Extended unit tests for AuthService gaps:
- start_qr_login
- submit_password
- reset_client_for_new_login_method
- initialize_drive
- get_user_info
- get_user_avatar
"""

import asyncio
import pytest
from unittest.mock import MagicMock, AsyncMock, patch, mock_open

from core_app.core.shared_state import SharedState
from core_app.application.auth.auth_service import AuthService
from core_app.core.errors import ErrorCode


@pytest.fixture
def shared_state():
    s = SharedState()
    s.api_id = 12345
    s.api_hash = "test_hash_value"
    s.is_logged_in = False
    s.connection_emitter = MagicMock()
    return s


@pytest.fixture
def auth_service(shared_state):
    return AuthService(shared_state=shared_state)


# ──────────────────────────────────────────────────────────────────────────────
# start_qr_login
# ──────────────────────────────────────────────────────────────────────────────


class TestStartQRLogin:
    @pytest.mark.asyncio
    async def test_no_client_returns_error(self, auth_service, shared_state):
        shared_state.client = None
        result = await auth_service.start_qr_login(MagicMock())
        assert result["success"] is False
        assert result["error_code"] == ErrorCode.CLIENT_NOT_CONNECTED

    @pytest.mark.asyncio
    async def test_disconnected_client_returns_error(self, auth_service, shared_state):
        mock_client = MagicMock()
        mock_client.is_connected.return_value = False
        shared_state.client = mock_client
        result = await auth_service.start_qr_login(MagicMock())
        assert result["success"] is False
        assert result["error_code"] == ErrorCode.CLIENT_NOT_CONNECTED

    @pytest.mark.asyncio
    async def test_valid_qr_returns_base64(self, auth_service, shared_state):
        mock_client = AsyncMock()
        mock_client.is_connected = MagicMock(return_value=True)
        mock_qr = AsyncMock()
        mock_qr.url = "https://t.me/login?hash=abc123"
        mock_client.qr_login.return_value = mock_qr
        shared_state.client = mock_client
        shared_state.create_background_task = MagicMock(side_effect=lambda coro: coro.close())

        result = await auth_service.start_qr_login(MagicMock())
        assert result["success"] is True
        assert result["qr_url"].startswith("data:image/png;base64,")

    @pytest.mark.asyncio
    async def test_api_id_invalid_returns_error(self, auth_service, shared_state):
        from telethon.errors import ApiIdInvalidError

        mock_client = AsyncMock()
        mock_client.is_connected = MagicMock(return_value=True)
        mock_client.qr_login.side_effect = ApiIdInvalidError(request=MagicMock())
        shared_state.client = mock_client

        result = await auth_service.start_qr_login(MagicMock())
        assert result["success"] is False
        assert result["error_code"] == ErrorCode.INVALID_API_CREDENTIALS

    @pytest.mark.asyncio
    async def test_general_exception_returns_qr_failed(self, auth_service, shared_state):
        mock_client = AsyncMock()
        mock_client.is_connected = MagicMock(return_value=True)
        mock_client.qr_login.side_effect = RuntimeError("network error")
        shared_state.client = mock_client

        result = await auth_service.start_qr_login(MagicMock())
        assert result["success"] is False
        assert result["error_code"] == ErrorCode.QR_GENERATION_FAILED


# ──────────────────────────────────────────────────────────────────────────────
# submit_password
# ──────────────────────────────────────────────────────────────────────────────


class TestSubmitPassword:
    @pytest.mark.asyncio
    async def test_no_client_returns_error(self, auth_service, shared_state):
        shared_state.client = None
        result = await auth_service.submit_password("secret123")
        assert result["success"] is False
        assert result["error_code"] == ErrorCode.CLIENT_NOT_CONNECTED

    @pytest.mark.asyncio
    async def test_valid_password_succeeds(self, auth_service, shared_state):
        mock_client = AsyncMock()
        shared_state.client = mock_client
        with patch.object(auth_service, "_save_api_credentials"):
            result = await auth_service.submit_password("correct_password")
        assert result["success"] is True
        assert shared_state.is_logged_in is True

    @pytest.mark.asyncio
    async def test_invalid_password_returns_error(self, auth_service, shared_state):
        from telethon.errors import PasswordHashInvalidError

        mock_client = AsyncMock()
        mock_client.sign_in.side_effect = PasswordHashInvalidError(request=MagicMock())
        shared_state.client = mock_client
        result = await auth_service.submit_password("wrong_password")
        assert result["success"] is False
        assert result["error_code"] == ErrorCode.INVALID_PASSWORD


# ──────────────────────────────────────────────────────────────────────────────
# reset_client_for_new_login_method
# ──────────────────────────────────────────────────────────────────────────────


class TestResetClientForNewLogin:
    @pytest.mark.asyncio
    async def test_missing_credentials_returns_error(self, auth_service, shared_state):
        shared_state.api_id = None
        shared_state.api_hash = None
        result = await auth_service.reset_client_for_new_login_method()
        assert result["success"] is False

    @pytest.mark.asyncio
    async def test_disconnects_old_client_then_creates_new(self, auth_service, shared_state):
        mock_old_client = AsyncMock()
        mock_old_client.is_connected = MagicMock(return_value=True)
        shared_state.client = mock_old_client

        with (
            patch("core_app.application.auth.auth_service.TelegramClient") as MockClient,
            patch("core_app.application.auth.auth_service.StringSession"),
        ):
            mock_new_client = AsyncMock()
            MockClient.return_value = mock_new_client
            result = await auth_service.reset_client_for_new_login_method()
        assert result["success"] is True
        mock_old_client.disconnect.assert_awaited_once()
        assert shared_state.client is mock_new_client

    @pytest.mark.asyncio
    async def test_verify_api_credentials_disconnects_previous_client(self, auth_service, shared_state):
        """Regression test: verifying credentials again disconnects any previously connected client."""
        mock_old_client = AsyncMock()
        mock_old_client.is_connected = MagicMock(return_value=True)
        shared_state.client = mock_old_client

        mock_new_client = AsyncMock()
        mock_new_client.connect = AsyncMock()

        with (
            patch("core_app.application.auth.auth_service.TelegramClient", return_value=mock_new_client),
            patch("core_app.application.auth.auth_service.StringSession"),
        ):
            result = await auth_service.verify_api_credentials(99999, "new_hash")

        assert result == {"success": True, "authorized": False}
        mock_old_client.disconnect.assert_awaited_once()
        assert shared_state.client is mock_new_client

    @pytest.mark.asyncio
    async def test_exception_returns_failure(self, auth_service, shared_state):
        with (
            patch("core_app.application.auth.auth_service.TelegramClient", side_effect=RuntimeError("fail")),
            patch("core_app.application.auth.auth_service.StringSession"),
        ):
            result = await auth_service.reset_client_for_new_login_method()
        assert result["success"] is False

    @pytest.mark.asyncio
    async def test_start_qr_login_waits_for_inflight_reset(self, auth_service, shared_state):
        """Regression: concurrent start_qr_login must wait for reset connect instead of seeing disconnected client."""
        old_client = AsyncMock()
        old_client.is_connected = MagicMock(return_value=True)
        shared_state.client = old_client

        connect_started = asyncio.Event()
        allow_connect_finish = asyncio.Event()

        new_client = AsyncMock()
        new_client.is_connected = MagicMock(return_value=True)
        mock_qr = AsyncMock()
        mock_qr.url = "https://t.me/login?token=reentered_qr"
        new_client.qr_login = AsyncMock(return_value=mock_qr)

        async def delayed_connect():
            connect_started.set()
            await allow_connect_finish.wait()

        new_client.connect = AsyncMock(side_effect=delayed_connect)
        shared_state.create_background_task = MagicMock(side_effect=lambda coro: coro.close())

        with (
            patch("core_app.application.auth.auth_service.TelegramClient", return_value=new_client),
            patch("core_app.application.auth.auth_service.StringSession"),
        ):
            reset_task = asyncio.create_task(auth_service.reset_client_for_new_login_method())
            await connect_started.wait()

            # Old client is already disconnected/cleared while new_client is still connecting.
            qr_task = asyncio.create_task(auth_service.start_qr_login(MagicMock()))
            await asyncio.sleep(0)
            assert not qr_task.done()

            allow_connect_finish.set()
            reset_res, qr_res = await asyncio.gather(reset_task, qr_task)

        assert reset_res == {"success": True}
        assert qr_res["success"] is True
        assert qr_res["qr_url"].startswith("data:image/png;base64,")
        new_client.qr_login.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_reset_cancels_active_qr_wait_without_failed_event(self, auth_service, shared_state):
        """Regression: resetting client cancels active _wait_for_qr_login without emitting stale failed event."""
        shared_state.loop = asyncio.get_running_loop()
        wait_started = asyncio.Event()
        wait_cancelled = asyncio.Event()

        async def blocking_wait():
            wait_started.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                wait_cancelled.set()
                raise

        mock_client = AsyncMock()
        mock_client.is_connected = MagicMock(return_value=True)
        mock_qr = MagicMock()
        mock_qr.wait = blocking_wait
        mock_client.qr_login = AsyncMock(return_value=mock_qr)
        shared_state.client = mock_client

        events = []
        qr_res = await auth_service.start_qr_login(events.append)
        assert qr_res["success"] is True
        await wait_started.wait()

        new_client = AsyncMock()
        new_client.is_connected = MagicMock(return_value=True)
        with (
            patch("core_app.application.auth.auth_service.TelegramClient", return_value=new_client),
            patch("core_app.application.auth.auth_service.StringSession"),
        ):
            reset_res = await auth_service.reset_client_for_new_login_method()

        assert reset_res == {"success": True}
        assert wait_cancelled.is_set()
        assert events == []

    @pytest.mark.asyncio
    async def test_second_start_qr_login_cancels_previous_wait_task(self, auth_service, shared_state):
        """Regression: refreshing QR code cancels the previous wait task so it never emits a stale timeout."""
        shared_state.loop = asyncio.get_running_loop()
        first_started = asyncio.Event()
        first_cancelled = asyncio.Event()
        second_started = asyncio.Event()

        async def first_wait():
            first_started.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                first_cancelled.set()
                raise

        async def second_wait():
            second_started.set()
            await asyncio.sleep(0)

        qr_1 = MagicMock()
        qr_1.url = "https://t.me/login?token=qr_1"
        qr_1.wait = first_wait

        qr_2 = MagicMock()
        qr_2.url = "https://t.me/login?token=qr_2"
        qr_2.wait = second_wait

        mock_client = AsyncMock()
        mock_client.is_connected = MagicMock(return_value=True)
        mock_client.qr_login = AsyncMock(side_effect=[qr_1, qr_2])
        shared_state.client = mock_client

        events = []
        with patch.object(auth_service, "_save_api_credentials"):
            res_1 = await auth_service.start_qr_login(events.append)
            assert res_1["success"] is True
            await first_started.wait()

            res_2 = await auth_service.start_qr_login(events.append)
            assert res_2["success"] is True
            await second_started.wait()
            if auth_service._qr_wait_task is not None:
                await auth_service._qr_wait_task

        assert first_cancelled.is_set()
        assert all(ev.get("status") != "failed" for ev in events)

    @pytest.mark.asyncio
    async def test_send_code_request_waits_for_inflight_reset(self, auth_service, shared_state):
        """Regression: send_code_request waits for an in-flight reset and uses the new connected client."""
        old_client = AsyncMock()
        old_client.is_connected = MagicMock(return_value=True)
        shared_state.client = old_client

        connect_started = asyncio.Event()
        allow_connect_finish = asyncio.Event()

        new_client = AsyncMock()
        new_client.is_connected = MagicMock(return_value=True)
        sent_code = MagicMock()
        sent_code.phone_code_hash = "hash_after_reset"
        new_client.send_code_request = AsyncMock(return_value=sent_code)

        async def delayed_connect():
            connect_started.set()
            await allow_connect_finish.wait()

        new_client.connect = AsyncMock(side_effect=delayed_connect)

        with (
            patch("core_app.application.auth.auth_service.TelegramClient", return_value=new_client),
            patch("core_app.application.auth.auth_service.StringSession"),
        ):
            reset_task = asyncio.create_task(auth_service.reset_client_for_new_login_method())
            await connect_started.wait()

            code_task = asyncio.create_task(auth_service.send_code_request("+886912345678"))
            await asyncio.sleep(0)
            assert not code_task.done()

            allow_connect_finish.set()
            reset_res, code_res = await asyncio.gather(reset_task, code_task)

        assert reset_res == {"success": True}
        assert code_res == {"success": True}
        new_client.send_code_request.assert_awaited_once_with("+886912345678")


# ──────────────────────────────────────────────────────────────────────────────
# initialize_drive
# ──────────────────────────────────────────────────────────────────────────────


class TestInitializeDrive:
    @pytest.mark.asyncio
    async def test_no_client_returns_error(self, auth_service, shared_state):
        shared_state.client = None
        with patch("core_app.application.auth.auth_service.utils") as mock_utils:
            mock_utils.ensure_client_connected = AsyncMock(return_value=None)
            result = await auth_service.initialize_drive()
        assert result["success"] is False

    @pytest.mark.asyncio
    async def test_successful_initialization(self, auth_service, shared_state):
        mock_client = AsyncMock()
        mock_client.is_connected = MagicMock(return_value=True)
        mock_client.get_messages = AsyncMock(return_value=[])

        async def _empty_iter(*args, **kwargs):
            if False:
                yield

        mock_client.iter_messages = MagicMock(side_effect=_empty_iter)
        shared_state.client = mock_client

        with (
            patch("core_app.application.auth.auth_service.telegram_comms") as mock_comms,
            patch("core_app.application.auth.auth_service.utils") as mock_utils,
        ):
            mock_utils.ensure_client_connected = AsyncMock(return_value=mock_client)
            mock_comms.get_group_id = AsyncMock(return_value=-100123456)
            result = await auth_service.initialize_drive()
        assert result["success"] is True
        assert shared_state.group_id == -100123456

    @pytest.mark.asyncio
    async def test_timeout_returns_error(self, auth_service, shared_state):
        # Arrange: inject short timeout so we never block 45 real seconds in unit tests
        auth_service._init_timeout = 0.05
        mock_client = AsyncMock()
        mock_client.is_connected = MagicMock(return_value=True)
        shared_state.client = mock_client

        async def slow_get_group_id(*a, **kw):
            await asyncio.sleep(5)

        # Act
        with (
            patch("core_app.application.auth.auth_service.telegram_comms") as mock_comms,
            patch("core_app.application.auth.auth_service.utils") as mock_utils,
        ):
            mock_utils.ensure_client_connected = AsyncMock(return_value=mock_client)
            mock_comms.get_group_id = slow_get_group_id
            result = await auth_service.initialize_drive()

        # Assert
        assert result["success"] is False
        assert result["error_code"] == ErrorCode.DRIVE_INITIALIZATION_TIMEOUT


# ──────────────────────────────────────────────────────────────────────────────
# get_user_info
# ──────────────────────────────────────────────────────────────────────────────


class TestGetUserInfo:
    @pytest.mark.asyncio
    async def test_no_client_returns_error(self, auth_service, shared_state):
        shared_state.client = None
        result = await auth_service.get_user_info()
        assert result["success"] is False

    @pytest.mark.asyncio
    async def test_success(self, auth_service, shared_state):
        mock_client = AsyncMock()
        mock_client.is_connected = MagicMock(return_value=True)
        mock_me = MagicMock()
        mock_me.first_name = "John"
        mock_me.last_name = "Doe"
        mock_me.phone = "1234567890"
        mock_me.username = "johndoe"
        mock_client.get_me.return_value = mock_me
        shared_state.client = mock_client

        with patch("core_app.application.auth.auth_service.utils") as mock_utils:
            mock_utils.ensure_client_connected = AsyncMock(return_value=mock_client)
            result = await auth_service.get_user_info()
        assert result["success"] is True
        assert result["name"] == "John Doe"
        assert result["phone"] == "+1234567890"
        assert result["username"] == "johndoe"


# ──────────────────────────────────────────────────────────────────────────────
# get_user_avatar
# ──────────────────────────────────────────────────────────────────────────────


class TestGetUserAvatar:
    @pytest.mark.asyncio
    async def test_no_client_returns_error(self, auth_service, shared_state):
        shared_state.client = None
        result = await auth_service.get_user_avatar()
        assert result["success"] is False

    @pytest.mark.asyncio
    async def test_no_avatar_returns_not_found(self, auth_service, shared_state):
        mock_client = AsyncMock()
        mock_client.is_connected = MagicMock(return_value=True)
        mock_client.download_profile_photo.return_value = None
        shared_state.client = mock_client

        with patch("core_app.application.auth.auth_service.utils") as mock_utils:
            mock_utils.ensure_client_connected = AsyncMock(return_value=mock_client)
            result = await auth_service.get_user_avatar()
        assert result["success"] is False
        assert result["error_code"] == ErrorCode.AVATAR_NOT_FOUND

    @pytest.mark.asyncio
    async def test_avatar_downloaded_and_encoded(self, auth_service, shared_state):
        mock_client = AsyncMock()
        mock_client.is_connected = MagicMock(return_value=True)
        mock_client.download_profile_photo.return_value = "/tmp/avatar.jpg"
        shared_state.client = mock_client

        fake_data = b"\x89PNG fake image bytes"
        with (
            patch("core_app.application.auth.auth_service.utils") as mock_utils,
            patch("builtins.open", mock_open(read_data=fake_data)),
            patch("os.remove"),
        ):
            mock_utils.ensure_client_connected = AsyncMock(return_value=mock_client)
            result = await auth_service.get_user_avatar()
        assert result["success"] is True
        assert result["avatar_base64"].startswith("data:image/jpeg;base64,")
