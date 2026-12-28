"""Unit contract tests for TelegramMediaProxyHandler caching, token guards, and inflight dedup."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from core_app.application.preview.video.tg_media_proxy import TelegramMediaProxyHandler


def _make_streamer(*, token: str = "valid-token", client=None, closing: bool = False):
    active_tasks: set[asyncio.Task] = set()
    buf = SimpleNamespace(shared_state=SimpleNamespace(client=client, realtime_demand_controller=None))
    return SimpleNamespace(
        session_token=token,
        _closing=closing,
        buffer=buf,
        _TG_THUMB_TIMEOUT_SEC=5.0,
        _TG_THUMB_NEG_TTL_SEC=300.0,
        _TG_THUMB_NEG_MAX_ENTRIES=8,
        _detect_image_mime=lambda _b: "image/jpeg",
        _get_active_request_tasks=lambda: active_tasks,
        _is_request_closing=lambda _req: False,
        _consume_future_exception=lambda _fut: None,
    )


@pytest.mark.unit
class TestTelegramMediaProxyHandler:
    """Verify /tg_thumb token validation, positive/negative RAM caches, inflight dedup, and cleanup."""

    def test_positive_and_negative_thumb_caches_and_cancel_clear(self):
        handler = TelegramMediaProxyHandler(_make_streamer())
        handler._TG_THUMB_MAX_ENTRIES = 2

        handler._put_cached_tg_thumb(1, 10, b"img-10")
        handler._put_cached_tg_thumb(1, 11, b"img-11")
        handler._put_cached_tg_thumb(1, 12, b"img-12")
        assert handler._get_cached_tg_thumb(1, 10) is None
        assert handler._get_cached_tg_thumb(1, 12) == b"img-12"

        handler.put_thumb_neg_cache(1, 99)
        assert handler.is_thumb_neg_cached(1, 99) is True

        # Positive insert clears any stale negative entry for the same key
        handler._put_cached_tg_thumb(1, 99, b"img-99")
        assert handler.is_thumb_neg_cached(1, 99) is False

        handler.cancel_and_clear()
        assert handler.thumb_cache_bytes == 0
        assert len(handler.thumb_cache) == 0
        assert len(handler.thumb_neg_cache) == 0

    @pytest.mark.asyncio
    async def test_handle_tg_thumb_rejects_bad_token_closing_and_invalid_ids(self):
        client = SimpleNamespace(is_connected=lambda: True)
        handler = TelegramMediaProxyHandler(_make_streamer(client=client))

        req_bad_tok = SimpleNamespace(query={"token": "nope"}, match_info={"chat_id": "1", "msg_id": "2"})
        assert (await handler.handle_tg_thumb(req_bad_tok)).status == 403

        req_bad_id = SimpleNamespace(query={"token": "valid-token"}, match_info={"chat_id": "abc", "msg_id": "2"})
        assert (await handler.handle_tg_thumb(req_bad_id)).status == 400

        closing_handler = TelegramMediaProxyHandler(_make_streamer(client=client, closing=True))
        req_ok = SimpleNamespace(query={"token": "valid-token"}, match_info={"chat_id": "1", "msg_id": "2"})
        assert (await closing_handler.handle_tg_thumb(req_ok)).status == 503

        disconnected_handler = TelegramMediaProxyHandler(_make_streamer(client=None))
        assert (await disconnected_handler.handle_tg_thumb(req_ok)).status == 503

    @pytest.mark.asyncio
    async def test_handle_tg_thumb_deduplicates_concurrent_inflight_requests(self):
        gate = asyncio.Event()
        calls = 0

        async def _get_messages(_chat_id, ids=None):
            nonlocal calls
            calls += 1
            await gate.wait()
            return [SimpleNamespace(id=ids, photo=True)]

        client = SimpleNamespace(
            is_connected=lambda: True,
            get_messages=AsyncMock(side_effect=_get_messages),
            download_media=AsyncMock(return_value=b"\xff\xd8\xff\xe0jpeg-bytes"),
        )
        handler = TelegramMediaProxyHandler(_make_streamer(client=client))
        req = SimpleNamespace(query={"token": "valid-token"}, match_info={"chat_id": "100", "msg_id": "200"})

        t1 = asyncio.create_task(handler.handle_tg_thumb(req))
        t2 = asyncio.create_task(handler.handle_tg_thumb(req))
        await asyncio.sleep(0.02)
        gate.set()

        r1, r2 = await asyncio.gather(t1, t2)
        assert r1.status == 200
        assert r2.status == 200
        assert r1.body == b"\xff\xd8\xff\xe0jpeg-bytes"
        assert r2.body == b"\xff\xd8\xff\xe0jpeg-bytes"
        # Concurrent requests for the same (chat_id, msg_id) must share one upstream RPC
        assert calls == 1

    @pytest.mark.asyncio
    async def test_handle_tg_thumb_negative_caches_missing_message(self):
        client = SimpleNamespace(
            is_connected=lambda: True,
            get_messages=AsyncMock(return_value=[None]),
            download_media=AsyncMock(return_value=None),
        )
        handler = TelegramMediaProxyHandler(_make_streamer(client=client))
        req = SimpleNamespace(query={"token": "valid-token"}, match_info={"chat_id": "55", "msg_id": "66"})

        r1 = await handler.handle_tg_thumb(req)
        assert r1.status == 404
        assert handler.is_thumb_neg_cached(55, 66) is True

        # Second request must short-circuit via negative cache without calling Telegram again
        r2 = await handler.handle_tg_thumb(req)
        assert r2.status == 404
        assert client.get_messages.await_count == 1
