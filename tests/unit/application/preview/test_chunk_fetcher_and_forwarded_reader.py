"""Unit contract tests for ProgressiveChunkFetcher, ForwardedStreamReader, and DocumentRangeCache."""

from __future__ import annotations

import time
from collections import OrderedDict
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from core_app.application.preview.chunk_fetcher import ProgressiveChunkFetcher, _ProgressiveChunkState
from core_app.application.preview.forwarded_stream_reader import ForwardedStreamReader
from core_app.application.preview.video.doc_preview_cache import DocumentRangeCache


@pytest.mark.unit
class TestProgressiveChunkFetcher:
    """Verify progressive chunk state transitions, sender caching, and cooldown bookkeeping."""

    def test_progressive_chunk_state_subblocks_complete_and_error(self):
        state = _ProgressiveChunkState(file_id=7, chunk_idx=0)
        state.add_subblock(0, b"A" * 512)
        assert state.block_size == 512
        assert state.event.is_set() is True

        state.set_complete(b"A" * 512 + b"B" * 256)
        assert state.full_plaintext == b"A" * 512 + b"B" * 256

        state.set_error(RuntimeError("boom"))
        assert isinstance(state.error, RuntimeError)
        assert state.full_plaintext is None

    def test_sender_cache_lru_and_worker_bot_discovery(self):
        bot_ok = SimpleNamespace(tdrive_worker_id=101, is_connected=lambda: True)
        bot_off = SimpleNamespace(tdrive_worker_id=102, is_connected=lambda: False)
        shared_state = SimpleNamespace(clients_pool=[bot_ok, bot_off], bot_cooldown_until={})
        buf = SimpleNamespace(shared_state=shared_state, _msg_sender_cache_max=2)

        fetcher = ProgressiveChunkFetcher(buf)
        assert fetcher.get_worker_bot_by_id() == {101: bot_ok}
        assert fetcher.extract_positive_int(True) is None
        assert fetcher.extract_positive_int(-5) is None
        assert fetcher.extract_positive_int(42) == 42

        fetcher.cache_msg_sender(1, 10, 101, is_bot_sender=True)
        fetcher.cache_msg_sender(1, 11, 102, is_bot_sender=False)
        fetcher.cache_msg_sender(1, 12, 103, is_bot_sender=True)
        assert list(fetcher.msg_sender_cache.keys()) == [(1, 11), (1, 12)]

        fetcher.mark_client_cooldown(bot_ok, 15.0)
        assert shared_state.bot_cooldown_until[id(bot_ok)] > time.monotonic()

    @pytest.mark.asyncio
    async def test_prefetch_sender_metadata_caches_owner_and_message(self):
        bot = SimpleNamespace(tdrive_worker_id=77, is_connected=lambda: True)
        msg = SimpleNamespace(id=50, sender_id=77, sender=SimpleNamespace(bot=True))
        main_client = SimpleNamespace(
            is_connected=lambda: True,
            get_messages=AsyncMock(return_value=[msg]),
        )
        shared_state = SimpleNamespace(client=main_client, clients_pool=[bot], bot_cooldown_until={})
        buf = SimpleNamespace(
            shared_state=shared_state,
            _prefetched_msgs=OrderedDict(),
            _prefetched_msgs_max=8,
            _sender_probe_batch_size=8,
            _msg_sender_cache_max=16,
        )
        fetcher = ProgressiveChunkFetcher(buf)
        buf._get_msg_sender_cache = lambda: fetcher.msg_sender_cache
        buf._cache_msg_sender = fetcher.cache_msg_sender

        await fetcher.prefetch_sender_metadata(999, [50, 50])
        assert fetcher.msg_sender_cache[(999, 50)] == (77, True)
        assert (id(main_client), 999, 50) in buf._prefetched_msgs


@pytest.mark.unit
class TestForwardedStreamReader:
    """Verify 4 KB-aligned MTProto slicing and error handling in ForwardedStreamReader."""

    @pytest.mark.asyncio
    async def test_read_forwarded_slices_exact_range_and_caches_message(self):
        payload = bytes(range(256)) * 32  # 8192 bytes

        async def _iter_download(_media, offset=0, request_size=65536):
            yield payload[offset : offset + request_size]

        msg = SimpleNamespace(media=object())
        client = SimpleNamespace(
            get_messages=AsyncMock(return_value=[msg]),
            iter_download=MagicMock(side_effect=_iter_download),
        )
        metadata_port = SimpleNamespace(
            get_forwarded_media_by_key=lambda key: (
                {"telegram_channel_id": 123, "forward_msg_id": 456} if key == "fwd-1" else None
            )
        )
        buf = SimpleNamespace(
            _select_stream_clients=lambda use_health_lease=False: [client],
            _get_metadata_port=lambda: metadata_port,
        )
        reader = ForwardedStreamReader(buf)

        # Unaligned offset 100, length 500 -> aligns down to 0, skips 100 bytes
        chunk = await reader.read_forwarded("fwd-1", 100, 500, len(payload), realtime_demand=False)
        assert chunk == payload[100:600]
        assert client.get_messages.await_count == 1

        # Second read reuses cached Telegram message without extra get_messages RPC
        chunk2 = await reader.read_forwarded("fwd-1", 4096 + 10, 128, len(payload), realtime_demand=False)
        assert chunk2 == payload[4106:4234]
        assert client.get_messages.await_count == 1

        # Out-of-bounds returns empty bytes cleanly
        assert await reader.read_forwarded("fwd-1", len(payload), 10, len(payload), realtime_demand=False) == b""

    @pytest.mark.asyncio
    async def test_read_forwarded_raises_when_disconnected_or_missing_record(self):
        buf = SimpleNamespace(
            _select_stream_clients=lambda use_health_lease=False: [],
            _get_metadata_port=lambda: SimpleNamespace(get_forwarded_media_by_key=lambda _k: None),
        )
        reader = ForwardedStreamReader(buf)
        with pytest.raises(ConnectionError):
            await reader.read_forwarded("fwd-x", 0, 10, 100, realtime_demand=False)


@pytest.mark.unit
class TestDocumentRangeCache:
    """Verify RAM LRU caching, invalidation, CORS preflight, and HTTP Range responses."""

    def test_cache_eviction_and_invalidation(self):
        streamer = SimpleNamespace(session_token="tok-123")
        cache = DocumentRangeCache(streamer)
        cache.MAX_ENTRIES = 2

        cache.cache_doc_bytes(1, False, b"pdf-1")
        cache.cache_doc_bytes(2, False, b"pdf-2")
        cache.cache_doc_bytes(3, False, b"pdf-3")

        assert cache.get_cached_doc_bytes(1, False) is None
        assert cache.get_cached_doc_bytes(2, False) == b"pdf-2"
        assert cache.get_cached_doc_bytes(3, False) == b"pdf-3"

        cache.invalidate(2)
        assert cache.get_cached_doc_bytes(2, False) is None
        cache.invalidate()
        assert cache.cache_bytes == 0

    @pytest.mark.asyncio
    async def test_handle_get_rejects_bad_token_and_serves_206_range(self):
        def _parse_range(header: str, total: int):
            if header == "bytes=0-3":
                return 0, 3, False
            return 0, 0, True

        streamer = SimpleNamespace(
            session_token="secret-token",
            _file_service=object(),
            _parse_range_header=_parse_range,
        )
        cache = DocumentRangeCache(streamer)
        cache.cache_doc_bytes(9, False, b"%PDF-1.7-body")

        bad_req = SimpleNamespace(query={"token": "wrong"}, match_info={"map_id": "9"}, headers={})
        resp_403 = await cache.handle_get(bad_req)
        assert resp_403.status == 403

        range_req = SimpleNamespace(
            query={"token": "secret-token"},
            match_info={"map_id": "9"},
            headers={"Range": "bytes=0-3"},
        )
        resp_206 = await cache.handle_get(range_req)
        assert resp_206.status == 206
        assert resp_206.body == b"%PDF"
        assert resp_206.headers["Content-Range"] == "bytes 0-3/13"

        opt_resp = await cache.handle_options(range_req)
        assert opt_resp.status == 204
