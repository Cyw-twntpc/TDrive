"""Unit tests for BotFatherClient token parsing, /mybots navigation, and /newbot provisioning."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from core_app.core.shared_state import SharedState
from core_app.infrastructure.telegram.botfather_client import BotFatherClient

_VALID_TOKEN_1 = "1234567890:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"
_VALID_TOKEN_2 = "987654321:0123456789abcdefghijklmnopqrstuvwxyz"


def _make_markup(rows):
    return SimpleNamespace(
        rows=[SimpleNamespace(buttons=[SimpleNamespace(text=text, data=data) for text, data in row]) for row in rows]
    )


def _make_msg(msg_id=1, text="", rows=None):
    return SimpleNamespace(
        id=msg_id,
        text=text,
        reply_markup=_make_markup(rows) if rows is not None else None,
    )


class _FakeConversation:
    def __init__(self, responses):
        self.sent = []
        self._responses = list(responses)

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def send_message(self, text):
        self.sent.append(text)

    async def get_response(self):
        return self._responses.pop(0)


class TestBotFatherTokenHelpers:
    def test_extract_token_valid_and_invalid(self):
        assert BotFatherClient.extract_token(f"Use this token: {_VALID_TOKEN_1}\nKeep safe") == _VALID_TOKEN_1
        assert BotFatherClient.extract_token(_VALID_TOKEN_2) == _VALID_TOKEN_2
        assert BotFatherClient.extract_token(None) is None
        assert BotFatherClient.extract_token("") is None
        assert BotFatherClient.extract_token("123:short") is None
        assert BotFatherClient.extract_token("no token here") is None

    def test_redact_tokens_masks_all_tokens(self):
        assert BotFatherClient._redact_tokens(None) == ""
        assert BotFatherClient._redact_tokens("") == ""
        text = f"first={_VALID_TOKEN_1} second={_VALID_TOKEN_2}"
        redacted = BotFatherClient._redact_tokens(text)
        assert _VALID_TOKEN_1 not in redacted
        assert _VALID_TOKEN_2 not in redacted
        assert redacted.count("[REDACTED_TOKEN]") == 2

    def test_find_button_data(self):
        assert BotFatherClient._find_button_data(None, lambda _t: True) is None
        assert BotFatherClient._find_button_data(_make_msg(rows=None), lambda _t: True) is None
        msg = _make_msg(rows=[[("NoData", None), ("API Token", b"tok_cb")]])
        assert BotFatherClient._find_button_data(msg, lambda t: t == "API Token") == b"tok_cb"
        assert BotFatherClient._find_button_data(msg, lambda t: t == "Missing") is None


class TestBotFatherMyBotsNavigation:
    @pytest.mark.asyncio
    async def test_query_mybots_list_parses_caches_and_invalidates(self):
        bf = BotFatherClient()
        state = SharedState()
        client = AsyncMock()
        client.get_messages = AsyncMock(
            return_value=[
                _make_msg(
                    msg_id=10,
                    rows=[[("@alpha_bot", b"a"), ("@beta_bot", b"b"), ("URLOnly", None)]],
                )
            ]
        )
        state.client = client

        with patch("core_app.infrastructure.telegram.botfather_client.asyncio.sleep", new_callable=AsyncMock):
            mid1, bots1 = await bf.query_mybots_list(state)
            assert mid1 == 10
            assert bots1 == [
                {"username": "alpha_bot", "callback_data": b"a"},
                {"username": "beta_bot", "callback_data": b"b"},
            ]
            assert client.send_message.await_count == 1

            # Second call hits cache
            mid2, bots2 = await bf.query_mybots_list(state)
            assert (mid2, bots2) == (mid1, bots1)
            assert client.send_message.await_count == 1

            # Invalidating forces fresh request
            bf.invalidate_mybots_cache()
            await bf.query_mybots_list(state)
            assert client.send_message.await_count == 2

    @pytest.mark.asyncio
    async def test_query_mybots_list_empty_or_no_markup(self):
        bf = BotFatherClient()
        state = SharedState()
        client = AsyncMock()
        client.get_messages = AsyncMock(return_value=[_make_msg(msg_id=1, rows=None)])
        state.client = client

        with patch("core_app.infrastructure.telegram.botfather_client.asyncio.sleep", new_callable=AsyncMock):
            assert await bf.query_mybots_list(state) == (None, [])

        client.get_messages = AsyncMock(return_value=[])
        with patch("core_app.infrastructure.telegram.botfather_client.asyncio.sleep", new_callable=AsyncMock):
            assert await bf.query_mybots_list(state) == (None, [])

    @pytest.mark.asyncio
    async def test_query_mybots_list_propagates_telegram_error(self):
        bf = BotFatherClient()
        state = SharedState()
        client = AsyncMock()
        client.send_message = AsyncMock(side_effect=RuntimeError("rpc error"))
        state.client = client

        with pytest.raises(RuntimeError, match="rpc error"):
            await bf.query_mybots_list(state)

    @pytest.mark.asyncio
    async def test_click_bot_button(self):
        bf = BotFatherClient()
        state = SharedState()
        client = AsyncMock()
        state.client = client

        with patch("core_app.infrastructure.telegram.botfather_client.asyncio.sleep", new_callable=AsyncMock):
            client.get_messages = AsyncMock(return_value=[_make_msg(msg_id=22, rows=[[("API Token", b"t")]])])
            assert await bf.click_bot_button(state, 10, b"cb") == 22

            client.get_messages = AsyncMock(return_value=[_make_msg(msg_id=23, rows=None)])
            assert await bf.click_bot_button(state, 10, b"cb") is None

            client.get_messages = AsyncMock(return_value=[])
            assert await bf.click_bot_button(state, 10, b"cb") is None

    @pytest.mark.asyncio
    async def test_get_token_and_navigate_back_paths(self, caplog):
        bf = BotFatherClient()
        state = SharedState()
        client = AsyncMock()
        state.client = client

        token_msg = _make_msg(
            msg_id=31,
            text=f"Here is your token:\n{_VALID_TOKEN_1}",
            rows=[[("« Back to Bot", b"back_bot")]],
        )
        options_msg = _make_msg(
            msg_id=30,
            rows=[[("API Token", b"api_tok"), ("« Back to Bot List", b"back_list")]],
        )
        list_msg = _make_msg(msg_id=99, rows=[[("@alpha_bot", b"a")]])
        client.get_messages = AsyncMock(side_effect=[[options_msg], [token_msg], [options_msg], [list_msg]])

        with patch("core_app.infrastructure.telegram.botfather_client.asyncio.sleep", new_callable=AsyncMock):
            token, new_bf_id = await bf.get_token_and_navigate_back(state, 30)
        assert token == _VALID_TOKEN_1
        assert new_bf_id == 99

        # Missing markup
        client.get_messages = AsyncMock(return_value=[_make_msg(rows=None)])
        assert await bf.get_token_and_navigate_back(state, 30) == (None, None)

        # Missing 'API Token' button
        client.get_messages = AsyncMock(return_value=[_make_msg(rows=[[("Other", b"x")]])])
        assert await bf.get_token_and_navigate_back(state, 30) == (None, None)

        # Unparseable token text logs warning and navigates back
        bad_token_msg = _make_msg(msg_id=32, text="No valid token", rows=[[("« Back to Bot", b"back_bot")]])
        client.get_messages = AsyncMock(side_effect=[[options_msg], [bad_token_msg], [options_msg], [list_msg]])
        with (
            caplog.at_level("WARNING"),
            patch("core_app.infrastructure.telegram.botfather_client.asyncio.sleep", new_callable=AsyncMock),
        ):
            tok, bf_id = await bf.get_token_and_navigate_back(state, 30)
        assert tok is None
        assert bf_id == 99
        assert "Could not parse token" in caplog.text

    @pytest.mark.asyncio
    async def test_revoke_token_and_navigate_back_paths(self, caplog):
        bf = BotFatherClient()
        bf._cached_mybots = (1, [{"username": "old", "callback_data": b"o"}])
        state = SharedState()
        client = AsyncMock()
        state.client = client

        lvl2 = _make_msg(msg_id=40, rows=[[("Revoke current token", b"rev")]])
        confirm = _make_msg(msg_id=41, rows=[[("Yes, revoke it", b"yes")]])
        replaced = _make_msg(
            msg_id=42,
            text=f"New token: {_VALID_TOKEN_2}",
            rows=[[("« Back to Bot", b"back_bot")]],
        )
        options = _make_msg(msg_id=43, rows=[[("« Back to Bot List", b"back_list")]])
        list_msg = _make_msg(msg_id=88, rows=[[("@alpha_bot", b"a")]])

        client.get_messages = AsyncMock(side_effect=[[lvl2], [confirm], [replaced], [options], [list_msg]])
        with patch("core_app.infrastructure.telegram.botfather_client.asyncio.sleep", new_callable=AsyncMock):
            new_tok, bf_id = await bf.revoke_token_and_navigate_back(state, 40)
        assert new_tok == _VALID_TOKEN_2
        assert bf_id == 88
        assert bf._cached_mybots is None

        # Without confirmation button and unparseable replacement token
        no_confirm = _make_msg(msg_id=50, rows=[[("Cancel", b"cancel")]])
        bad_replaced = _make_msg(msg_id=51, text="Unexpected", rows=[])
        client.get_messages = AsyncMock(side_effect=[[lvl2], [no_confirm], [bad_replaced], [], []])
        with (
            caplog.at_level("WARNING"),
            patch("core_app.infrastructure.telegram.botfather_client.asyncio.sleep", new_callable=AsyncMock),
        ):
            new_tok2, bf_id2 = await bf.revoke_token_and_navigate_back(state, 40)
        assert new_tok2 is None
        assert bf_id2 is None
        assert "Could not parse new token" in caplog.text

        # Missing markup / missing Revoke button
        client.get_messages = AsyncMock(return_value=[_make_msg(rows=None)])
        assert await bf.revoke_token_and_navigate_back(state, 40) == (None, None)

        client.get_messages = AsyncMock(return_value=[_make_msg(rows=[[("API Token", b"t")]])])
        assert await bf.revoke_token_and_navigate_back(state, 40) == (None, None)


class TestBotFatherCreateNewBot:
    @pytest.mark.asyncio
    async def test_create_new_bot_success(self):
        bf = BotFatherClient()
        state = SharedState()
        conv = _FakeConversation(
            [
                SimpleNamespace(text="Alright, a new bot. How are we going to call it?"),
                SimpleNamespace(text="Good. Now let's choose a username for your bot."),
                SimpleNamespace(text=f"Done! Congratulations. Use this token: {_VALID_TOKEN_1}"),
            ]
        )
        state.client = MagicMock(conversation=MagicMock(return_value=conv))

        res = await bf.create_new_bot(state)
        assert res["status"] == "created"
        assert res["bot_id"] == 1234567890
        assert res["token"] == _VALID_TOKEN_1
        assert res["username"].endswith("_bot")

    @pytest.mark.asyncio
    async def test_create_new_bot_username_taken_retries(self):
        bf = BotFatherClient()
        state = SharedState()
        conv = _FakeConversation(
            [
                SimpleNamespace(text="How are we going to call it?"),
                SimpleNamespace(text="Now let's choose a username."),
                SimpleNamespace(text="Sorry, this username is already taken."),
                SimpleNamespace(text=f"Done! Token: {_VALID_TOKEN_2}"),
            ]
        )
        state.client = MagicMock(conversation=MagicMock(return_value=conv))

        res = await bf.create_new_bot(state)
        assert res["status"] == "created"
        assert res["token"] == _VALID_TOKEN_2
        assert len(conv.sent) == 4

    @pytest.mark.asyncio
    async def test_create_new_bot_rate_limited_and_limit_reached(self):
        bf = BotFatherClient()
        state = SharedState()

        conv_rl = _FakeConversation([SimpleNamespace(text="Sorry, too many attempts. Please try again in 42 seconds.")])
        state.client = MagicMock(conversation=MagicMock(return_value=conv_rl))
        assert await bf.create_new_bot(state) == {"status": "rate_limited", "wait_seconds": 42}

        conv_rl_default = _FakeConversation([SimpleNamespace(text="Sorry, too many attempts.")])
        state.client = MagicMock(conversation=MagicMock(return_value=conv_rl_default))
        assert await bf.create_new_bot(state) == {"status": "rate_limited", "wait_seconds": 10}

        conv_limit = _FakeConversation([SimpleNamespace(text="You can't create more than 20 bots.")])
        state.client = MagicMock(conversation=MagicMock(return_value=conv_limit))
        assert await bf.create_new_bot(state) == {"status": "limit_reached"}

    @pytest.mark.asyncio
    async def test_create_new_bot_unexpected_and_invalid_token_retry(self):
        bf = BotFatherClient()
        state = SharedState()

        conv_bad_name = _FakeConversation(
            [
                SimpleNamespace(text="How are we going to call it?"),
                SimpleNamespace(text="Invalid name."),
            ]
        )
        state.client = MagicMock(conversation=MagicMock(return_value=conv_bad_name))
        assert await bf.create_new_bot(state) == {"status": "retry"}

        conv_no_done = _FakeConversation(
            [
                SimpleNamespace(text="How are we going to call it?"),
                SimpleNamespace(text="choose a username"),
                SimpleNamespace(text="Invalid username."),
            ]
        )
        state.client = MagicMock(conversation=MagicMock(return_value=conv_no_done))
        assert await bf.create_new_bot(state) == {"status": "retry"}

        conv_no_tok = _FakeConversation(
            [
                SimpleNamespace(text="How are we going to call it?"),
                SimpleNamespace(text="choose a username"),
                SimpleNamespace(text="Done! Missing token text."),
            ]
        )
        state.client = MagicMock(conversation=MagicMock(return_value=conv_no_tok))
        assert await bf.create_new_bot(state) == {"status": "retry"}
