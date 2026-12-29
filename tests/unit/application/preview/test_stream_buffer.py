"""
Unit tests for StreamBuffer:
- _get_chunk_map: success, no metadata_manager, no client, empty chunks
- _get_chunk: cache hit, download and cache, active download dedup, chunk not in map
- _add_to_cache: LRU eviction
- read: zero length, offset past end, seek detection
"""

import asyncio
import time
from types import SimpleNamespace

import pytest
from unittest.mock import MagicMock, AsyncMock, patch

from core_app.application.preview.buffer import StreamBuffer
from core_app.core import crypto_handler as cr
from core_app.core.utils import encode_global_msg_id


def _g(raw_id: int, group_index: int = 1) -> int:
    return encode_global_msg_id(group_index, raw_id)


@pytest.fixture
def mock_shared_state():
    state = MagicMock()
    state.client = AsyncMock()
    state.client.is_connected = MagicMock(return_value=True)
    state.client_hub = None
    state.group_id = 10001
    state.api_id = 12345
    state.metadata_manager = AsyncMock()
    return state


@pytest.fixture
def buffer(mock_shared_state):
    return StreamBuffer(shared_state=mock_shared_state, cache_size_mb=1)


# ──────────────────────────────────────────────────────────────────────────────
# _get_chunk_map
# ──────────────────────────────────────────────────────────────────────────────


class TestGetChunkMap:
    @pytest.mark.asyncio
    async def test_success(self, buffer, mock_shared_state):
        mock_shared_state.metadata_manager.get_file_chunks = AsyncMock(
            return_value=[[1, _g(9001), "hash1"], [2, _g(9002), "hash2"]]
        )
        result = await buffer._get_chunk_map(42)
        assert result == {1: _g(9001), 2: _g(9002)}

    @pytest.mark.asyncio
    async def test_no_metadata_manager(self, mock_shared_state):
        mock_shared_state.metadata_manager = None
        buf = StreamBuffer(shared_state=mock_shared_state, cache_size_mb=1)
        result = await buf._get_chunk_map(42)
        assert result == {}

    @pytest.mark.asyncio
    async def test_no_client(self, mock_shared_state):
        mock_shared_state.client = None
        buf = StreamBuffer(shared_state=mock_shared_state, cache_size_mb=1)
        result = await buf._get_chunk_map(42)
        assert result == {}

    @pytest.mark.asyncio
    async def test_empty_chunks(self, buffer, mock_shared_state):
        mock_shared_state.metadata_manager.get_file_chunks = AsyncMock(return_value=[])
        result = await buffer._get_chunk_map(42)
        assert result == {}


# ──────────────────────────────────────────────────────────────────────────────
# _get_chunk
# ──────────────────────────────────────────────────────────────────────────────


class TestGetChunk:
    @pytest.mark.asyncio
    async def test_cache_hit(self, buffer):
        buffer._cache[(10, 0)] = b"cached_data"
        result = await buffer._get_chunk(10, 0, "hash", {1: _g(9001)})
        assert result == b"cached_data"

    @pytest.mark.asyncio
    async def test_download_and_cache(self, buffer, mock_shared_state):
        decrypted = b"fresh_downloaded"
        with patch("core_app.infrastructure.media_metadata_adapter.telegram_comms") as mock_comms:
            mock_comms.download_data_as_bytes = AsyncMock(return_value=decrypted)
            result = await buffer._get_chunk(10, 0, "hash", {1: _g(9001)})
        assert result == decrypted
        assert (10, 0) in buffer._cache

    @pytest.mark.asyncio
    async def test_chunk_not_in_map_raises(self, buffer):
        with pytest.raises(KeyError):
            await buffer._get_chunk(10, 0, "hash", {})

    @pytest.mark.asyncio
    async def test_download_failure_propagates(self, buffer, mock_shared_state):
        with patch("core_app.infrastructure.media_metadata_adapter.telegram_comms") as mock_comms:
            mock_comms.download_data_as_bytes = AsyncMock(return_value=None)
            with pytest.raises(IOError):
                await buffer._get_chunk(10, 0, "hash", {1: _g(9001)})


# ──────────────────────────────────────────────────────────────────────────────
# _add_to_cache
# ──────────────────────────────────────────────────────────────────────────────


class TestAddToCache:
    @pytest.mark.asyncio
    async def test_lru_eviction(self, buffer):
        buffer.cache_capacity = 100
        await buffer._add_to_cache((1, 0), b"a" * 60)
        await buffer._add_to_cache((2, 0), b"b" * 60)
        assert (1, 0) not in buffer._cache
        assert (2, 0) in buffer._cache

    @pytest.mark.asyncio
    async def test_add_to_cache_tracks_size(self, buffer):
        await buffer._add_to_cache((1, 0), b"hello")
        assert buffer.current_cache_size == 5

    @pytest.mark.asyncio
    async def test_overwrite_same_key_does_not_double_count_size(self, buffer):
        await buffer._add_to_cache((1, 0), b"a" * 100)
        assert buffer.current_cache_size == 100
        await buffer._add_to_cache((1, 0), b"b" * 150)
        assert buffer.current_cache_size == 150

    @pytest.mark.asyncio
    async def test_invalidate_file_and_clear_reset_cache_and_readaheads(self, buffer):
        await buffer._add_to_cache((1, 0), b"a" * 40)
        await buffer._add_to_cache((1, 1), b"b" * 30)
        await buffer._add_to_cache((2, 0), b"c" * 20)

        async def hang():
            await asyncio.sleep(10)

        t1 = asyncio.create_task(hang())
        t2 = asyncio.create_task(hang())
        buffer._active_readaheads[(1, 2)] = t1
        buffer._active_readaheads[(2, 1)] = t2

        buffer.invalidate_file(1)
        await asyncio.sleep(0)
        assert (1, 0) not in buffer._cache and (1, 1) not in buffer._cache
        assert (2, 0) in buffer._cache
        assert buffer.current_cache_size == 20
        assert t1.cancelled() or t1.cancelling() or t1.done()

        buffer.clear()
        await asyncio.sleep(0)
        assert len(buffer._cache) == 0
        assert buffer.current_cache_size == 0
        assert t2.cancelled() or t2.cancelling() or t2.done()

    @pytest.mark.asyncio
    async def test_disk_chunk_cache_zero_reencryption_corrupt_fallback_and_idle_eviction(
        self, mock_shared_state, tmp_path
    ):
        import time
        from core_app.application.file_system.preview_cache_manager import PreviewCacheManager
        from core_app.core import crypto_handler as cr

        pcm = PreviewCacheManager(db_path=str(tmp_path / "previews.db"))
        try:
            buf = StreamBuffer(shared_state=mock_shared_state, cache_size_mb=1, preview_cache=pcm)
            file_hash = "f" * 64
            plaintext = b"stream_audio_payload_12345"
            key = cr.generate_key(file_hash[:32], file_hash[-32:])
            raw_ciphertext = cr.encrypt(plaintext, key)
            chunk_map = {1: _g(9100)}

            with patch("core_app.infrastructure.media_metadata_adapter.telegram_comms") as mock_comms:
                mock_comms.download_encrypted_chunk = AsyncMock(return_value=raw_ciphertext)
                res1 = await buf._get_chunk(42, 0, file_hash, chunk_map, category="audio_chunk")
                assert res1 == plaintext
                assert mock_comms.download_encrypted_chunk.call_count == 1

                # Verify raw Telegram ciphertext was persisted verbatim (zero re-encryption)
                blob_path = pcm._blob_dir + "/audio_chunk/chunk_42_0.enc"
                with open(blob_path, "rb") as f:
                    assert f.read() == raw_ciphertext

                # Clear Tier 1 memory cache; next _get_chunk must hit Tier 2 disk cache
                buf.clear()
                res2 = await buf._get_chunk(42, 0, file_hash, chunk_map, category="audio_chunk")
                assert res2 == plaintext
                assert mock_comms.download_encrypted_chunk.call_count == 1

                # Corrupt disk blob -> auto-evicts corrupt file and re-downloads from Telegram
                buf.clear()
                with open(blob_path, "wb") as f:
                    f.write(b"corrupt")
                res3 = await buf._get_chunk(42, 0, file_hash, chunk_map, category="audio_chunk")
                assert res3 == plaintext
                assert mock_comms.download_encrypted_chunk.call_count == 2

            # Idle eviction drops stale entries while retaining fresh chunks
            await buf._add_to_cache((42, 1), b"fresh_chunk")
            buf._cache_timestamps[(42, 0)] = time.monotonic() - 400.0
            assert buf.evict_idle(max_idle_seconds=300.0) == 1
            assert (42, 0) not in buf._cache
            assert (42, 1) in buf._cache
            assert buf.current_cache_size == len(b"fresh_chunk")
        finally:
            pcm.close()


# ──────────────────────────────────────────────────────────────────────────────
# read
# ──────────────────────────────────────────────────────────────────────────────


class TestReadStreamBuffer:
    @pytest.mark.asyncio
    async def test_zero_length_returns_empty(self, buffer):
        result = await buffer.read(1, 0, 0, 100, "hash")
        assert result == b""

    @pytest.mark.asyncio
    async def test_offset_past_end_returns_empty(self, buffer):
        result = await buffer.read(1, 200, 10, 100, "hash")
        assert result == b""

    @pytest.mark.asyncio
    async def test_read_single_cached_chunk(self, buffer, mock_shared_state):
        {1: _g(9001)}
        buffer._cache[(1, 0)] = b"full_chunk_data_here"
        buffer.chunk_size = 8 * 1024 * 1024

        mock_shared_state.metadata_manager.get_file_chunks = AsyncMock(return_value=[[1, _g(9001), "h"]])
        result = await buffer.read(1, 0, 20, 100, "hash")
        assert result == b"full_chunk_data_here"[:20]

    @pytest.mark.asyncio
    async def test_read_empty_chunk_map_raises(self, buffer, mock_shared_state):
        mock_shared_state.metadata_manager.get_file_chunks = AsyncMock(return_value=[])
        with pytest.raises(KeyError):
            await buffer.read(1, 0, 10, 100, "hash")


# ──────────────────────────────────────────────────────────────────────────────
# P0 Seek Detection & Download Deduplication Tests
# ──────────────────────────────────────────────────────────────────────────────


class TestStreamBufferSeekAndDeduplication:
    @pytest.mark.asyncio
    async def test_seek_jump_cancels_old_readahead(self, buffer, mock_shared_state):
        file_id = 99
        buffer.chunk_size = 100
        mock_shared_state.metadata_manager.get_file_chunks = AsyncMock(
            return_value=[[i + 1, _g(9000 + i), f"h_{i}"] for i in range(15)]
        )

        # Mock readahead task to hang
        async def dummy_coro():
            await asyncio.sleep(10)

        mock_task = asyncio.create_task(dummy_coro())
        buffer._active_readaheads[(file_id, 1)] = mock_task
        buffer._last_chunk_requested[file_id] = 0

        buffer._cache[(file_id, 10)] = b"x" * 100

        # Jump from chunk 0 to chunk 10 (>1 chunk jump)
        await buffer.read(file_id=file_id, offset=1000, length=10, file_size=1500, file_hash="hash")
        await asyncio.sleep(0)

        # Verify old readahead task was cancelled
        assert mock_task.cancelled() or mock_task.cancelling() or mock_task.done()

    @pytest.mark.asyncio
    async def test_concurrent_downloads_deduplicated(self, buffer, mock_shared_state):
        file_id = 55
        chunk_idx = 0
        chunk_map = {1: _g(8888)}
        expected_data = b"dedup_chunk_payload"

        async def delayed_download(*args, **kwargs):
            await asyncio.sleep(0.05)
            return expected_data

        with patch("core_app.infrastructure.media_metadata_adapter.telegram_comms") as mock_comms:
            mock_comms.download_data_as_bytes = AsyncMock(side_effect=delayed_download)

            task1 = asyncio.create_task(buffer._get_chunk(file_id, chunk_idx, "hash", chunk_map))
            task2 = asyncio.create_task(buffer._get_chunk(file_id, chunk_idx, "hash", chunk_map))

            res1, res2 = await asyncio.gather(task1, task2)
            assert res1 == expected_data
            assert res2 == expected_data
            assert mock_comms.download_data_as_bytes.call_count == 1

    @pytest.mark.asyncio
    async def test_download_failure_clears_active_downloads(self, buffer, mock_shared_state):
        file_id = 77
        chunk_idx = 0
        chunk_map = {1: _g(9999)}

        with patch("core_app.infrastructure.media_metadata_adapter.telegram_comms") as mock_comms:
            mock_comms.download_data_as_bytes = AsyncMock(side_effect=RuntimeError("Network error"))

            with pytest.raises(RuntimeError):
                await buffer._get_chunk(file_id, chunk_idx, "hash", chunk_map)

            lock_key = f"{file_id}_{chunk_idx}"
            assert lock_key not in buffer._active_downloads

    @pytest.mark.asyncio
    async def test_chunk_map_cached_across_reads_and_cleared_on_invalidate(self, buffer, mock_shared_state):
        file_id = 88
        buffer.chunk_size = 100
        buffer._cache[(file_id, 0)] = b"x" * 100
        mock_shared_state.metadata_manager.get_file_chunks = AsyncMock(
            return_value=[[1, _g(9001), "h1"], [2, _g(9002), "h2"]]
        )

        # Cache-first reads must not fetch the chunk map on RAM hits.
        await buffer.read(file_id=file_id, offset=0, length=10, file_size=200, file_hash="hash")
        await buffer.read(file_id=file_id, offset=10, length=10, file_size=200, file_hash="hash")
        assert mock_shared_state.metadata_manager.get_file_chunks.await_count == 0
        assert len(buffer._active_readaheads) == 0

        async def fake_get_chunk(*args, **kwargs):
            return b"y" * 100

        # A cache miss fetches the map once and later cache hits reuse the cached map.
        buffer._cache.pop((file_id, 0))
        with patch.object(buffer, "_get_chunk", side_effect=fake_get_chunk):
            await buffer.read(file_id=file_id, offset=0, length=10, file_size=200, file_hash="hash", readahead=False)
            await buffer.read(file_id=file_id, offset=10, length=10, file_size=200, file_hash="hash", readahead=False)
        assert mock_shared_state.metadata_manager.get_file_chunks.await_count == 1
        assert file_id in buffer._chunk_map_cache

        buffer.invalidate_file(file_id)
        assert file_id not in buffer._chunk_map_cache
        with patch.object(buffer, "_get_chunk", side_effect=fake_get_chunk):
            await buffer.read(file_id=file_id, offset=20, length=10, file_size=200, file_hash="hash", readahead=False)
        assert mock_shared_state.metadata_manager.get_file_chunks.await_count == 2

    @pytest.mark.asyncio
    async def test_get_chunk_prefers_worker_bot_and_fails_over_to_main(self, buffer, mock_shared_state):
        bot1 = AsyncMock()
        bot1.is_connected = MagicMock(return_value=True)
        bot1.tdrive_worker_name = "bot1"
        bot1.tdrive_worker_id = 7001
        mock_shared_state.clients_pool = [bot1]
        mock_shared_state.get_telegram_group_id = lambda _idx: 10001
        buffer._cache_msg_sender(10001, 9123, 7001, is_bot_sender=True)

        seen_clients = []

        async def fake_dl(client, target_gid, ids, file_hash):
            seen_clients.append(client)
            if client is bot1:
                raise OSError("bot1 failed")
            return b"main_fallback_bytes"

        with patch(
            "core_app.infrastructure.media_metadata_adapter.telegram_comms.download_data_as_bytes", side_effect=fake_dl
        ):
            res = await buffer._get_chunk(12, 0, "hash", {1: _g(9123)})

        assert res == b"main_fallback_bytes"
        assert seen_clients == [bot1, mock_shared_state.client]

    @pytest.mark.asyncio
    async def test_trailer_probe_preserves_readahead_and_last_chunk(self, buffer, mock_shared_state):
        file_id = 199
        buffer.chunk_size = 100
        mock_shared_state.metadata_manager.get_file_chunks = AsyncMock(
            return_value=[[i + 1, _g(9200 + i), f"h_{i}"] for i in range(15)]
        )

        async def dummy_coro():
            await asyncio.sleep(10)

        mock_task = asyncio.create_task(dummy_coro())
        buffer._active_readaheads[(file_id, 1)] = mock_task
        buffer._last_chunk_requested[file_id] = 0
        buffer._cache[(file_id, 14)] = b"z" * 100

        try:
            data = await buffer.read(file_id=file_id, offset=1450, length=20, file_size=1500, file_hash="hash")
            await asyncio.sleep(0)
            assert data == b"z" * 20
            assert not mock_task.cancelled() and not mock_task.done()
            assert buffer._last_chunk_requested[file_id] == 0
        finally:
            mock_task.cancel()
            await asyncio.gather(mock_task, return_exceptions=True)

    @pytest.mark.asyncio
    async def test_read_with_readahead_false_skips_background_readahead(self, buffer, mock_shared_state):
        file_id = 101
        buffer.chunk_size = 100
        buffer._cache[(file_id, 0)] = b"a" * 100
        mock_shared_state.metadata_manager.get_file_chunks = AsyncMock(
            return_value=[[i + 1, _g(9300 + i), f"h_{i}"] for i in range(3)]
        )

        res = await buffer.read(file_id=file_id, offset=0, length=20, file_size=300, file_hash="hash", readahead=False)
        assert res == b"a" * 20
        assert len(buffer._active_readaheads) == 0

    @pytest.mark.asyncio
    async def test_read_with_realtime_demand_false_skips_demand_controller(self, buffer, mock_shared_state):
        import contextlib

        demand_reasons = []

        class _DemandStub:
            def demand(self, reason):
                demand_reasons.append(reason)
                return contextlib.nullcontext()

        mock_shared_state.client.is_connected = MagicMock(return_value=True)
        mock_shared_state.clients_pool = []
        mock_shared_state.bot_cooldown_until = {}
        mock_shared_state.realtime_demand_controller = _DemandStub()
        buffer.chunk_size = 100
        mock_shared_state.metadata_manager.get_file_chunks = AsyncMock(
            return_value=[[1, _g(9350), "h_0"], [2, _g(9351), "h_1"]]
        )
        # Ensure _preview_cache is non-None to confirm progressive video_chunk eligibility is preserved.
        buffer._preview_cache = MagicMock()
        buffer._preview_cache.get_chunk = MagicMock(return_value=None)
        buffer._preview_cache.put_chunk = MagicMock()
        port = buffer._get_metadata_port()

        with (
            patch.object(port, "supports_progressive_download", return_value=True),
            patch.object(
                port,
                "download_chunk_progressive",
                new=AsyncMock(return_value=(b"enc", b"p" * 100)),
            ) as mock_prog,
            patch.object(port, "derive_chunk_key", return_value=b"k" * 32),
        ):
            data_bg = await buffer.read(
                file_id=201,
                offset=0,
                length=10,
                file_size=200,
                file_hash="hash",
                category="video_chunk",
                readahead=False,
                realtime_demand=False,
            )
            assert data_bg == b"p" * 10
            assert demand_reasons == []
            assert len(buffer._active_readaheads) == 0
            mock_prog.assert_awaited_once()

            data_fg = await buffer.read(
                file_id=202,
                offset=0,
                length=10,
                file_size=200,
                file_hash="hash",
                category="video_chunk",
                readahead=False,
            )
            assert data_fg == b"p" * 10
            assert demand_reasons == ["stream_chunk"]

    @pytest.mark.asyncio
    async def test_read_forwarded_with_realtime_demand_false_skips_demand_controller(self, buffer, mock_shared_state):
        import contextlib

        demand_reasons = []

        class _DemandStub:
            def demand(self, reason):
                demand_reasons.append(reason)
                return contextlib.nullcontext()

        mock_shared_state.client.is_connected = MagicMock(return_value=True)
        mock_shared_state.clients_pool = []
        mock_shared_state.bot_cooldown_until = {}
        mock_shared_state.realtime_demand_controller = _DemandStub()

        async def _fake_iter_download(*_args, **_kwargs):
            yield b"z" * 64

        mock_msg = MagicMock()
        mock_msg.media = object()
        mock_shared_state.client.get_messages = AsyncMock(return_value=mock_msg)
        mock_shared_state.client.iter_download = MagicMock(side_effect=_fake_iter_download)
        port = buffer._get_metadata_port()

        with patch.object(
            port,
            "get_forwarded_media_by_key",
            return_value={"telegram_channel_id": -1009, "forward_msg_id": 55},
        ):
            bg = await buffer.read(
                file_id=301,
                offset=0,
                length=16,
                file_size=64,
                file_hash="",
                readahead=False,
                forward_key="fwd_key_1",
                realtime_demand=False,
            )
            assert bg == b"z" * 16
            assert demand_reasons == []

            fg = await buffer.read(
                file_id=301,
                offset=0,
                length=16,
                file_size=64,
                file_hash="",
                readahead=False,
                forward_key="fwd_key_1",
            )
            assert fg == b"z" * 16
            assert demand_reasons == ["stream_forwarded_chunk"]

    @pytest.mark.asyncio
    async def test_prewarm_stream_fetches_head_and_tail_chunks_for_mp4(self, buffer, mock_shared_state):
        buffer.chunk_size = 100
        mock_shared_state.metadata_manager.get_file_chunks = AsyncMock(
            return_value=[[i + 1, _g(9400 + i), f"h_{i}"] for i in range(4)]
        )
        fetched_chunks = []

        async def fake_get_chunk(file_id, chunk_idx, file_hash, chunk_map, category="video_chunk", **_kwargs):
            fetched_chunks.append((file_id, chunk_idx, category))
            return b"x" * 100

        with patch.object(buffer, "_get_chunk", side_effect=fake_get_chunk):
            await buffer.prewarm_stream(1, 350, "h_mp4", file_name="clip.mp4", category="video_chunk")
            await buffer.prewarm_stream(2, 350, "h_m4a", file_name="song.m4a", category="audio_chunk")
            await buffer.prewarm_stream(3, 350, "h_mkv", file_name="movie.mkv", category="video_chunk")
            await buffer.prewarm_stream(4, 350, "h_mp3", file_name="track.mp3", category="audio_chunk")

        assert [c for c in fetched_chunks if c[0] == 1] == [(1, 0, "video_chunk"), (1, 3, "video_chunk")]
        assert [c for c in fetched_chunks if c[0] == 2] == [(2, 0, "audio_chunk"), (2, 3, "audio_chunk")]
        assert [c for c in fetched_chunks if c[0] == 3] == [(3, 0, "video_chunk")]
        assert [c for c in fetched_chunks if c[0] == 4] == [(4, 0, "audio_chunk")]

    @pytest.mark.asyncio
    async def test_select_stream_clients_skips_cooled_down_bot_and_failover_marks_cooldown(
        self, mock_shared_state, tmp_path
    ):
        from telethon.errors import FloodWaitError
        from core_app.application.file_system.preview_cache_manager import PreviewCacheManager
        from core_app.core import crypto_handler as cr

        pcm = PreviewCacheManager(db_path=str(tmp_path / "previews.db"))
        try:
            buf = StreamBuffer(shared_state=mock_shared_state, cache_size_mb=1, preview_cache=pcm)
            bot1 = AsyncMock()
            bot1.is_connected = MagicMock(return_value=True)
            bot1.tdrive_worker_name = "bot1"
            bot1.tdrive_worker_id = 7001
            bot2 = AsyncMock()
            bot2.is_connected = MagicMock(return_value=True)
            bot2.tdrive_worker_name = "bot2"
            bot2.tdrive_worker_id = 7002
            mock_shared_state.clients_pool = [bot1, bot2]
            mock_shared_state.bot_cooldown_until = {}
            mock_shared_state.get_telegram_group_id = lambda _idx: 10001
            buf._cache_msg_sender(10001, 9500, 7001, is_bot_sender=True)

            file_hash = "e" * 64
            plaintext = b"fast_failover_payload"
            ciphertext = cr.encrypt(plaintext, cr.generate_key(file_hash[:32], file_hash[-32:]))
            seen = []

            async def fake_enc_dl(client, group_id, raw_msg_id):
                seen.append(client)
                if client is bot1:
                    raise FloodWaitError(request=None, capture=25)
                return ciphertext

            with patch(
                "core_app.infrastructure.media_metadata_adapter.telegram_comms.download_encrypted_chunk",
                side_effect=fake_enc_dl,
            ):
                res = await buf._get_chunk(50, 0, file_hash, {1: _g(9500)})

            assert res == plaintext
            assert seen == [bot1, mock_shared_state.client]
            assert id(bot1) in mock_shared_state.bot_cooldown_until
            assert buf._select_stream_clients_for_chunk(10001, 9500) == [
                mock_shared_state.client,
                bot1,
            ]
        finally:
            pcm.close()

    @pytest.mark.asyncio
    async def test_cancel_readaheads_and_clear_resolves_active_downloads(self, buffer):
        """cancel_readaheads cancels targeted tasks without evicting cache; clear fails active download futures."""
        await buffer._add_to_cache((1, 0), b"keep_me")

        async def hang():
            await asyncio.sleep(10)

        t1 = asyncio.create_task(hang())
        t2 = asyncio.create_task(hang())
        buffer._active_readaheads[(1, 1)] = t1
        buffer._active_readaheads[(2, 1)] = t2

        buffer.cancel_readaheads(1)
        await asyncio.sleep(0)
        assert t1.cancelled() or t1.done()
        assert not t2.done()
        assert (1, 0) in buffer._cache

        loop = asyncio.get_running_loop()
        pending_fut = loop.create_future()
        buffer._active_downloads["1_2"] = pending_fut

        buffer.clear()
        await asyncio.sleep(0)
        assert t2.cancelled() or t2.done()
        assert pending_fut.done()
        assert isinstance(pending_fut.exception(), RuntimeError)
        assert len(buffer._active_downloads) == 0


class TestStreamBufferPrewarmPrefetchAndChunkConsume:
    @staticmethod
    def _make_state(client, chunks):
        return SimpleNamespace(
            client=client,
            group_id=10001,
            api_id=12345,
            metadata_manager=SimpleNamespace(get_file_chunks=AsyncMock(return_value=chunks)),
            get_telegram_group_id=lambda _g_idx: 10001,
        )

    @pytest.mark.asyncio
    async def test_prewarm_batches_get_messages_and_chunks_consume_prefetched_msgs(self):
        client = MagicMock()
        client.is_connected.return_value = True
        client.tdrive_worker_name = "main"
        msg0 = SimpleNamespace(id=9400)
        msg3 = SimpleNamespace(id=9403)
        client.get_messages = AsyncMock(return_value=[msg0, msg3])
        chunks = [[i + 1, _g(9400 + i), f"h_{i}"] for i in range(4)]
        state = self._make_state(client, chunks)
        preview_cache = MagicMock()
        preview_cache.get_chunk.return_value = None
        preview_cache.put_chunk.return_value = None
        buf = StreamBuffer(shared_state=state, cache_size_mb=1, preview_cache=preview_cache)
        buf.chunk_size = 100

        file_hash = "b" * 64
        key = cr.generate_key(file_hash[:32], file_hash[-32:])
        plain0, plain3 = b"chunk-zero-data", b"chunk-three-data"
        cipher_by_raw = {9400: cr.encrypt(plain0, key), 9403: cr.encrypt(plain3, key)}
        download_calls = []

        async def fake_download(client_arg, gid, raw_id, **kwargs):
            download_calls.append((client_arg, gid, raw_id, kwargs))
            return cipher_by_raw[raw_id]

        with patch(
            "core_app.infrastructure.media_metadata_adapter.telegram_comms.download_encrypted_chunk",
            side_effect=fake_download,
        ):
            await buf.prewarm_stream(1, 350, file_hash, file_name="clip.mp4", category="video_chunk")

        client.get_messages.assert_awaited_once_with(10001, ids=[9400, 9403])
        by_raw = {call[2]: call for call in download_calls}
        assert by_raw[9400][3] == {"prefetched_msg": msg0}
        assert by_raw[9403][3] == {"prefetched_msg": msg3}
        assert buf._cache[(1, 0)] == plain0
        assert buf._cache[(1, 3)] == plain3
        assert len(buf._prefetched_msgs) == 0
        preview_cache.put_chunk.assert_any_call(1, 0, cipher_by_raw[9400], "video_chunk", file_hash, len(plain0))
        preview_cache.put_chunk.assert_any_call(1, 3, cipher_by_raw[9403], "video_chunk", file_hash, len(plain3))

    @pytest.mark.asyncio
    async def test_prefetch_expiry_skips_prefetched_msg_and_lru_cap_and_clear(self):
        client = MagicMock()
        client.is_connected.return_value = True
        client.tdrive_worker_name = "main"
        msg = SimpleNamespace(id=9500)
        chunks = [[i + 1, _g(9400 + i), f"h_{i}"] for i in range(4)]
        state = self._make_state(client, chunks)
        preview_cache = MagicMock()
        preview_cache.get_chunk.return_value = None
        preview_cache.put_chunk.return_value = None
        buf = StreamBuffer(shared_state=state, cache_size_mb=1, preview_cache=preview_cache)
        buf.chunk_size = 100
        file_hash = "c" * 64
        key = cr.generate_key(file_hash[:32], file_hash[-32:])
        cipher = cr.encrypt(b"expired_prefetch_payload", key)

        stale_key = (id(client), 10001, 9500)
        buf._prefetched_msgs[stale_key] = (time.monotonic() - buf._prefetched_msgs_ttl - 1.0, msg)
        calls = []

        async def fake_download(*args, **kwargs):
            calls.append((args, kwargs))
            return cipher

        with patch(
            "core_app.infrastructure.media_metadata_adapter.telegram_comms.download_encrypted_chunk",
            side_effect=fake_download,
        ):
            data = await buf._get_chunk(2, 0, file_hash, {1: _g(9500)})
        assert data == b"expired_prefetch_payload"
        assert stale_key not in buf._prefetched_msgs
        assert calls and calls[0][1] == {}

        # Cap at 64 entries: pre-fill 64 stale entries then prefetch two new ones.
        now = time.monotonic()
        buf._prefetched_msgs.clear()
        for i in range(64):
            buf._prefetched_msgs[(id(client), 10001, i)] = (now, object())
        msg0, msg3 = SimpleNamespace(id=9400), SimpleNamespace(id=9403)
        client.get_messages = AsyncMock(return_value=[msg0, msg3])
        with patch.object(buf, "_get_chunk", AsyncMock(return_value=b"x")):
            await buf.prewarm_stream(3, 350, file_hash, file_name="clip.mp4", category="video_chunk")
        assert len(buf._prefetched_msgs) == buf._prefetched_msgs_max == 64
        assert (id(client), 10001, 9400) in buf._prefetched_msgs
        assert (id(client), 10001, 9403) in buf._prefetched_msgs
        assert (id(client), 10001, 0) not in buf._prefetched_msgs
        assert (id(client), 10001, 1) not in buf._prefetched_msgs

        buf.clear()
        assert len(buf._prefetched_msgs) == 0

    @pytest.mark.asyncio
    async def test_prewarm_early_returns_and_single_chunk_skips_get_messages(self):
        client = MagicMock()
        client.is_connected.return_value = True
        client.tdrive_worker_name = "main"
        client.get_messages = AsyncMock()
        chunks = [[i + 1, _g(9400 + i), f"h_{i}"] for i in range(4)]
        state = self._make_state(client, chunks)
        buf = StreamBuffer(shared_state=state, cache_size_mb=1)
        buf.chunk_size = 100

        await buf.prewarm_stream(1, 0, "h", file_name="clip.mp4")
        state.metadata_manager.get_file_chunks.assert_not_awaited()

        state.metadata_manager.get_file_chunks = AsyncMock(return_value=[])
        await buf.prewarm_stream(1, 350, "h", file_name="clip.mp4")

        state.metadata_manager.get_file_chunks = AsyncMock(return_value=chunks)
        fetched = []

        async def fake_get_chunk(file_id, chunk_idx, *args, **kwargs):
            fetched.append((file_id, chunk_idx))
            return b"x"

        # Non-trailer extension only fetches chunk 0 and never issues batched get_messages.
        with patch.object(buf, "_get_chunk", side_effect=fake_get_chunk):
            await buf.prewarm_stream(4, 350, "h", file_name="track.mp3", category="audio_chunk")
        assert fetched == [(4, 0)]
        client.get_messages.assert_not_awaited()

        # Unknown group id in global message skips prefetch group without error.
        state.get_telegram_group_id = lambda _g_idx: None
        fetched.clear()
        with patch.object(buf, "_get_chunk", side_effect=fake_get_chunk):
            await buf.prewarm_stream(5, 350, "h", file_name="clip.mp4", category="video_chunk")
        assert fetched == [(5, 0), (5, 3)]
        client.get_messages.assert_not_awaited()


class TestStreamBufferSenderMetadataRouting:
    @staticmethod
    def _make_state(main_client, bots):
        return SimpleNamespace(
            client=main_client,
            clients_pool=bots,
            bot_cooldown_until={},
            get_telegram_group_id=lambda _g_idx: 10001,
        )

    @staticmethod
    def _make_bot(worker_id, name):
        bot = MagicMock()
        bot.is_connected.return_value = True
        bot.tdrive_worker_id = worker_id
        bot.tdrive_worker_name = name
        return bot

    @pytest.mark.asyncio
    async def test_probe_batches_sender_metadata_and_routes_to_owner_bot(self):
        main_client = MagicMock()
        main_client.is_connected.return_value = True
        main_client._self_id = 500
        bot1 = self._make_bot(7001, "bot1")
        bot2 = self._make_bot(7002, "bot2")
        state = self._make_state(main_client, [bot1, bot2])

        msgs = [
            SimpleNamespace(id=9701, sender_id=7001, sender=SimpleNamespace(bot=True)),
            SimpleNamespace(id=9702, sender_id=99999, sender=SimpleNamespace(bot=True)),
            SimpleNamespace(id=9703, sender_id=7002, sender=SimpleNamespace(bot=True)),
        ]
        main_client.get_messages = AsyncMock(return_value=msgs)
        buf = StreamBuffer(shared_state=state, cache_size_mb=1)
        # Use a non-zero chunk so the probe/routing assertions are independent of the chunk-0 cold-start path.
        chunk_map = {1: _g(9600), 2: _g(9701), 3: _g(9702), 4: _g(9703)}
        download_mock = AsyncMock(return_value=b"owner-bot-chunk")

        with patch(
            "core_app.infrastructure.media_metadata_adapter.telegram_comms.download_data_as_bytes",
            download_mock,
        ):
            result = await buf._download_chunk_from_candidates(1, 1, "hash", chunk_map, "video_chunk")

        assert result == b"owner-bot-chunk"
        main_client.get_messages.assert_awaited_once_with(10001, ids=[9701, 9702, 9703])
        assert buf._msg_sender_cache[(10001, 9701)] == (7001, True)
        assert buf._msg_sender_cache[(10001, 9702)] == (99999, True)
        assert buf._msg_sender_cache[(10001, 9703)] == (7002, True)
        download_mock.assert_awaited_once_with(bot1, 10001, [9701], "hash")
        assert all(call.args[0] is not bot2 for call in download_mock.await_args_list)

    @pytest.mark.asyncio
    async def test_offline_bot_routes_to_main_and_reuses_prefetched_message(self):
        main_client = MagicMock()
        main_client.is_connected.return_value = True
        main_client._self_id = 500
        bot1 = self._make_bot(7001, "bot1")
        state = self._make_state(main_client, [bot1])

        offline_msg = SimpleNamespace(id=9801, sender_id=99999, sender=SimpleNamespace(bot=True))
        main_client.get_messages = AsyncMock(return_value=[offline_msg])
        preview_cache = MagicMock()
        preview_cache.put_chunk = MagicMock(return_value=None)
        buf = StreamBuffer(shared_state=state, cache_size_mb=1, preview_cache=preview_cache)
        chunk_map = {1: _g(9801)}
        download_mock = AsyncMock(return_value=b"encrypted-bytes")
        decrypt_mock = MagicMock(return_value=b"decrypted-offline-chunk")

        with (
            patch(
                "core_app.infrastructure.media_metadata_adapter.telegram_comms.download_encrypted_chunk",
                download_mock,
            ),
            patch(
                "core_app.infrastructure.media_metadata_adapter.decrypt_with_migrations",
                decrypt_mock,
            ),
        ):
            result = await buf._download_chunk_from_candidates(2, 0, "hash", chunk_map, "video_chunk")

        assert result == b"decrypted-offline-chunk"
        assert buf._msg_sender_cache[(10001, 9801)] == (99999, True)
        download_mock.assert_awaited_once_with(main_client, 10001, 9801, prefetched_msg=offline_msg)
        assert (id(main_client), 10001, 9801) not in buf._prefetched_msgs
        preview_cache.put_chunk.assert_called_once()

    @pytest.mark.asyncio
    async def test_clear_clears_sender_cache(self, buffer):
        buffer._cache_msg_sender(10001, 9701, 7001)
        assert (10001, 9701) in buffer._msg_sender_cache
        buffer.clear()
        assert len(buffer._msg_sender_cache) == 0

    @pytest.mark.asyncio
    async def test_sender_probe_exception_degrades_to_select_stream_clients(self):
        main_client = MagicMock()
        main_client.is_connected.return_value = True
        main_client._self_id = 500
        main_client.get_messages = AsyncMock(side_effect=RuntimeError("probe unavailable"))
        bot1 = self._make_bot(7001, "bot1")
        bot2 = self._make_bot(7002, "bot2")
        state = self._make_state(main_client, [bot1, bot2])
        buf = StreamBuffer(shared_state=state, cache_size_mb=1)
        buf._select_stream_clients = MagicMock(return_value=[bot2])
        download_mock = AsyncMock(return_value=b"fallback-chunk")

        with patch(
            "core_app.infrastructure.media_metadata_adapter.telegram_comms.download_data_as_bytes",
            download_mock,
        ):
            result = await buf._download_chunk_from_candidates(3, 0, "hash", {1: _g(9901)}, "video_chunk")

        assert result == b"fallback-chunk"
        # Unknown sender after failed probe routes directly to main_client (no read round-robin).
        buf._select_stream_clients.assert_not_called()
        assert (10001, 9901) not in buf._msg_sender_cache
        download_mock.assert_awaited_once_with(main_client, 10001, [9901], "hash")

    @pytest.mark.asyncio
    async def test_chunk_zero_cold_start_reuses_main_prefetched_msg_without_second_probe(self):
        main_client = MagicMock()
        main_client.is_connected.return_value = True
        main_client._self_id = 500
        bot1 = self._make_bot(7001, "bot1")
        msg = SimpleNamespace(id=9701, sender_id=7001, sender=SimpleNamespace(bot=True))
        main_client.get_messages = AsyncMock(return_value=[msg])
        state = self._make_state(main_client, [bot1])
        buf = StreamBuffer(shared_state=state, cache_size_mb=1)
        download_mock = AsyncMock(return_value=b"main-first-chunk")

        with patch(
            "core_app.infrastructure.media_metadata_adapter.telegram_comms.download_data_as_bytes",
            download_mock,
        ):
            result = await buf._download_chunk_from_candidates(1, 0, "hash", {1: _g(9701)}, "video_chunk")

        assert result == b"main-first-chunk"
        # Sender probing already fetched the message; chunk 0 must reuse it via main_client.
        main_client.get_messages.assert_awaited_once_with(10001, ids=[9701])
        download_mock.assert_awaited_once_with(main_client, 10001, [9701], "hash")
        assert (10001, 9701) in buf._msg_sender_cache

    @pytest.mark.asyncio
    async def test_warm_sender_hints_skip_sender_probe(self):
        main_client = MagicMock()
        main_client.is_connected.return_value = True
        main_client._self_id = 500
        main_client.get_messages = AsyncMock(side_effect=AssertionError("probe should be skipped"))
        bot1 = self._make_bot(7001, "bot1")
        metadata_manager = SimpleNamespace(
            get_file_chunks=AsyncMock(return_value=[[2, _g(9701), "hash"]]),
            get_file_map_msg_id=MagicMock(return_value=777),
        )
        state = SimpleNamespace(
            client=main_client,
            clients_pool=[bot1],
            bot_cooldown_until={},
            get_telegram_group_id=lambda _g_idx: 10001,
            metadata_manager=metadata_manager,
            api_id=12345,
        )
        preview_cache = MagicMock()
        preview_cache.get_chunk_map.return_value = (
            {2: _g(9701)},
            {"10001:9701": [7001, True]},
        )
        buf = StreamBuffer(shared_state=state, cache_size_mb=1, preview_cache=preview_cache)

        chunk_map = await buf._get_chunk_map(42)
        assert chunk_map == {2: _g(9701)}
        assert buf._msg_sender_cache[(10001, 9701)] == (7001, True)

        # Drop disk cache usage so routing relies purely on the hydrated sender hint.
        buf._preview_cache = None
        download_mock = AsyncMock(return_value=b"routed-by-hint")
        with patch(
            "core_app.infrastructure.media_metadata_adapter.telegram_comms.download_data_as_bytes",
            download_mock,
        ):
            result = await buf._download_chunk_from_candidates(42, 1, "hash", chunk_map, "video_chunk")

        assert result == b"routed-by-hint"
        main_client.get_messages.assert_not_awaited()
        download_mock.assert_awaited_once_with(bot1, 10001, [9701], "hash")


class TestStreamBufferProgressiveAndMoovPrewarm:
    @pytest.mark.asyncio
    async def test_progressive_subblock_zero_returns_before_full_chunk_completes(self):
        main_client = MagicMock()
        main_client.is_connected.return_value = True
        main_client._self_id = 500
        metadata_manager = SimpleNamespace(get_file_chunks=AsyncMock(return_value=[[1, _g(9701), "h"]]))
        state = SimpleNamespace(
            client=main_client,
            clients_pool=[],
            bot_cooldown_until={},
            get_telegram_group_id=lambda _g_idx: 10001,
            metadata_manager=metadata_manager,
            api_id=12345,
        )
        preview_cache = MagicMock()
        preview_cache.get_chunk.return_value = None
        preview_cache.get_chunk_slice.return_value = None
        preview_cache.put_chunk.return_value = None
        buf = StreamBuffer(shared_state=state, cache_size_mb=16, preview_cache=preview_cache)
        buf.chunk_size = 8 * 1024 * 1024
        file_hash = "f" * 64
        first_subblock = b"A" * cr.SUBBLOCK_PLAINTEXT_SIZE
        full_plaintext = first_subblock + b"B" * (buf.chunk_size - len(first_subblock))
        release = asyncio.Event()
        full_completed = {"value": False}

        async def fake_progressive(client, gid, raw_id, key, *, prefetched_msg=None, on_subblock=None, file_hash=None):
            if on_subblock is not None:
                on_subblock(0, first_subblock)
            await release.wait()
            full_completed["value"] = True
            return b"encrypted-full-chunk", full_plaintext

        with patch(
            "core_app.infrastructure.media_metadata_adapter.telegram_comms.download_chunk_progressive",
            side_effect=fake_progressive,
        ):
            data = await asyncio.wait_for(
                buf.read(
                    file_id=5,
                    offset=0,
                    length=64,
                    file_size=buf.chunk_size,
                    file_hash=file_hash,
                    readahead=False,
                ),
                timeout=2.0,
            )
            assert data == b"A" * 64
            assert full_completed["value"] is False

            release.set()
            for _ in range(100):
                if (5, 0) in buf._cache:
                    break
                await asyncio.sleep(0.01)

        assert full_completed["value"] is True
        assert buf._cache[(5, 0)] == full_plaintext
        preview_cache.put_chunk.assert_called_once()

    @pytest.mark.asyncio
    async def test_prewarm_stream_skips_tail_for_faststart_and_fetches_for_moov_after_mdat(self):
        def box(box_type: str, payload: bytes) -> bytes:
            return (8 + len(payload)).to_bytes(4, "big") + box_type.encode("ascii") + payload

        faststart_bytes = box("ftyp", b"isom") + box("moov", b"m") + box("mdat", b"d" * 16)
        moov_after_mdat_bytes = box("ftyp", b"isom") + box("mdat", b"d" * 16) + box("moov", b"m")
        client = MagicMock()
        client.is_connected.return_value = True
        client.get_messages = AsyncMock(return_value=[])
        chunks = [[i + 1, _g(9400 + i), f"h_{i}"] for i in range(4)]
        state = SimpleNamespace(
            client=client,
            clients_pool=[],
            bot_cooldown_until={},
            get_telegram_group_id=lambda _g_idx: 10001,
            metadata_manager=SimpleNamespace(get_file_chunks=AsyncMock(return_value=chunks)),
            api_id=12345,
        )
        buf = StreamBuffer(shared_state=state, cache_size_mb=1)
        buf.chunk_size = 100

        fetched_fast: list[int] = []

        async def fake_fast_chunk(file_id, chunk_idx, *args, **kwargs):
            fetched_fast.append(chunk_idx)
            return faststart_bytes if chunk_idx == 0 else b"T" * 100

        with patch.object(buf, "_get_chunk", side_effect=fake_fast_chunk):
            await buf.prewarm_stream(1, 350, "h_fast", file_name="fast.mp4", category="video_chunk")
        assert fetched_fast == [0]

        fetched_slow: list[int] = []

        async def fake_slow_chunk(file_id, chunk_idx, *args, **kwargs):
            fetched_slow.append(chunk_idx)
            return moov_after_mdat_bytes if chunk_idx == 0 else b"T" * 100

        with patch.object(buf, "_get_chunk", side_effect=fake_slow_chunk):
            await buf.prewarm_stream(2, 350, "h_slow", file_name="slow.mp4", category="video_chunk")
        assert fetched_slow == [0, 3]


@pytest.mark.asyncio
async def test_stream_buffer_uses_injected_metadata_port_for_read_and_read_forwarded():
    fake_port = MagicMock()
    client = MagicMock()
    client.is_connected.return_value = True
    client.get_messages = AsyncMock(return_value=SimpleNamespace(media=object()))

    async def _fake_iter_download(*_args, **_kwargs):
        yield b"abcdef"

    client.iter_download = _fake_iter_download

    fake_port.ensure_client_connected = AsyncMock(return_value=client)
    fake_port.set_chunk_retry_policy.return_value = "tok"
    fake_port.reset_chunk_retry_policy.return_value = None
    fake_port.supports_progressive_download.return_value = False
    fake_port.download_data_as_bytes = AsyncMock(return_value=b"0123456789")
    fake_port.get_forwarded_media_by_key.return_value = {
        "telegram_channel_id": -100123,
        "forward_msg_id": 42,
    }

    state = SimpleNamespace(
        client=client,
        clients_pool=[],
        bot_cooldown_until={},
        get_telegram_group_id=lambda _g_idx: 10001,
        metadata_manager=SimpleNamespace(get_file_chunks=AsyncMock(return_value=[[1, _g(500), "h0"]])),
        api_id=12345,
    )
    buf = StreamBuffer(shared_state=state, cache_size_mb=1, metadata_port=fake_port)
    buf.chunk_size = 10

    data = await buf.read(99, 0, 5, 10, "h0")
    assert data == b"01234"
    fake_port.ensure_client_connected.assert_awaited_once()
    fake_port.download_data_as_bytes.assert_awaited_once()
    fake_port.set_chunk_retry_policy.assert_called_once()
    fake_port.reset_chunk_retry_policy.assert_called_once_with("tok")

    fwd = await buf.read_forwarded("fwd_key_1", 0, 4, 6)
    assert fwd == b"abcd"
    fake_port.get_forwarded_media_by_key.assert_called_once_with("fwd_key_1")


class TestHealthLeaseOwnerBotRoutingAndMissingFallback:
    @staticmethod
    def _make_bot(worker_id: int, name: str):
        bot = MagicMock(name=name)
        bot.is_connected.return_value = True
        bot.tdrive_worker_id = worker_id
        bot.tdrive_worker_name = name
        return bot

    def test_sender_cache_routing_owner_cooldown_and_unknown_bot(self):
        main = MagicMock(name="main")
        main.is_connected.return_value = True
        main._self_id = 500
        bot1 = self._make_bot(7001, "bot1")
        bot2 = self._make_bot(7002, "bot2")
        bot3 = self._make_bot(7003, "bot3")
        state = SimpleNamespace(
            client=main,
            clients_pool=[bot1, bot2, bot3],
            bot_cooldown_until={},
            get_telegram_group_id=lambda _g_idx: 10001,
        )
        buf = StreamBuffer(shared_state=state, cache_size_mb=1)

        # Chunk owned by a connected worker bot routes directly to that owner before main.
        buf._cache_msg_sender(10001, 101, 7002, is_bot_sender=True)
        assert buf._select_stream_clients_for_chunk(10001, 101) == [bot2, main]

        # Cooled-down owner bot puts main first, then owner bot.
        state.bot_cooldown_until[id(bot2)] = 9e18
        assert buf._select_stream_clients_for_chunk(10001, 101) == [main, bot2]
        state.bot_cooldown_until.clear()

        # Unknown/offline bot sender routes directly to main.
        buf._cache_msg_sender(10001, 103, 99999, is_bot_sender=True)
        assert buf._select_stream_clients_for_chunk(10001, 103) == [main]

        # Main-account messages route directly to main (no read round-robin).
        buf._cache_msg_sender(10001, 104, 500, is_bot_sender=False)
        assert buf._select_stream_clients_for_chunk(10001, 104) == [main]

    @pytest.mark.asyncio
    async def test_progressive_missing_message_skips_duplicate_encrypted_get_messages(self, caplog):
        from core_app.infrastructure.media_metadata_adapter import DefaultMediaChunkMetadataAdapter

        adapter = DefaultMediaChunkMetadataAdapter()
        bot = self._make_bot(7001, "tdrive_worker_test_bot")
        bot.get_messages = AsyncMock(return_value=[None])

        token = adapter.set_chunk_retry_policy((1, 0.0))
        try:
            with caplog.at_level("WARNING", logger="core_app.infrastructure.telegram.telegram_comms"):
                prog_enc, prog_plain = await adapter.download_chunk_progressive(bot, -100123, 53039, b"k" * 32)
                enc = await adapter.download_encrypted_chunk(bot, -100123, 53039)
        finally:
            adapter.reset_chunk_retry_policy(token)

        assert (prog_enc, prog_plain) == (None, None)
        assert enc is None
        assert bot.get_messages.await_count == 1
        assert "client=tdrive_worker_test_bot" in caplog.text

    @pytest.mark.asyncio
    async def test_progressive_non_missing_fallback_still_calls_encrypted_download(self):
        from core_app.infrastructure.media_metadata_adapter import DefaultMediaChunkMetadataAdapter

        adapter = DefaultMediaChunkMetadataAdapter()
        bot = self._make_bot(7001, "tdrive_worker_test_bot")
        msg = SimpleNamespace(
            file=SimpleNamespace(size=10),
            media=SimpleNamespace(document=SimpleNamespace(size=10)),
            download_media=AsyncMock(return_value=b"0123456789"),
        )
        bot.get_messages = AsyncMock(return_value=[msg])
        bot.iter_download = None  # Trigger non-missing (None, None) return from progressive path.

        token = adapter.set_chunk_retry_policy((1, 0.0))
        try:
            prog_enc, prog_plain = await adapter.download_chunk_progressive(bot, -100123, 53040, b"k" * 32)
            enc = await adapter.download_encrypted_chunk(bot, -100123, 53040)
        finally:
            adapter.reset_chunk_retry_policy(token)

        assert (prog_enc, prog_plain) == (None, None)
        assert enc == b"0123456789"
        assert bot.get_messages.await_count == 2


class TestStreamBufferMapMetaMoovAndSbParts:
    @staticmethod
    def _make_state(chunks, meta):
        client = MagicMock()
        client.is_connected.return_value = True
        client.get_messages = AsyncMock(return_value=[])
        mm = SimpleNamespace(
            get_file_map_entry=AsyncMock(return_value=(chunks, meta)),
            get_file_chunks=AsyncMock(return_value=chunks),
        )
        return SimpleNamespace(
            client=client,
            clients_pool=[],
            bot_cooldown_until={},
            get_telegram_group_id=lambda _g_idx: 10001,
            metadata_manager=mm,
            api_id=12345,
        )

    @pytest.mark.asyncio
    async def test_prewarm_faststart_and_non_mp4_skip_tail_and_probe(self):
        chunks = [[i + 1, _g(8000 + i), f"h_{i}"] for i in range(4)]
        for moov_val, fname in (("faststart", "clip.mp4"), ("non_mp4", "clip.mkv")):
            state = self._make_state(chunks, {"moov": moov_val, "sb_parts": [1]})
            buf = StreamBuffer(shared_state=state, cache_size_mb=1)
            buf.chunk_size = 100
            fetched: list[int] = []

            async def _fake_get_chunk(_fid, idx, *_args, _fetched=fetched, **_kwargs):
                _fetched.append(idx)
                return b"x" * 100

            with (
                patch.object(buf, "_get_chunk", side_effect=_fake_get_chunk),
                patch.object(buf, "_wait_for_head_probe_bytes", new_callable=AsyncMock) as probe_mock,
            ):
                await buf.prewarm_stream(10, 350, "h", file_name=fname, category="video_chunk")

            assert fetched == [0]
            probe_mock.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_prewarm_moov_after_mdat_starts_head_and_tail_without_probe(self):
        chunks = [[i + 1, _g(8100 + i), f"h_{i}"] for i in range(4)]
        state = self._make_state(chunks, {"moov": "moov_after_mdat", "sb_parts": [1, 4]})
        buf = StreamBuffer(shared_state=state, cache_size_mb=1)
        buf.chunk_size = 100
        fetched: list[int] = []

        async def _fake_get_chunk(_fid, idx, *_args, **_kwargs):
            fetched.append(idx)
            return b"x" * 100

        with (
            patch.object(buf, "_get_chunk", side_effect=_fake_get_chunk),
            patch.object(buf, "_wait_for_head_probe_bytes", new_callable=AsyncMock) as probe_mock,
        ):
            await buf.prewarm_stream(11, 350, "h", file_name="slow.mp4", category="video_chunk")

        assert set(fetched) == {0, 3}
        probe_mock.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_prewarm_unknown_moov_falls_back_to_probe_first(self):
        chunks = [[i + 1, _g(8200 + i), f"h_{i}"] for i in range(4)]
        state = self._make_state(chunks, {"moov": "unknown"})
        buf = StreamBuffer(shared_state=state, cache_size_mb=1)
        buf.chunk_size = 100
        fetched: list[int] = []

        async def _fake_get_chunk(_fid, idx, *_args, **_kwargs):
            fetched.append(idx)
            return b"x" * 100

        with (
            patch.object(buf, "_get_chunk", side_effect=_fake_get_chunk),
            patch.object(buf, "_wait_for_head_probe_bytes", AsyncMock(return_value=b"")) as probe_mock,
        ):
            await buf.prewarm_stream(12, 350, "h", file_name="unk.mp4", category="video_chunk")

        probe_mock.assert_awaited_once()
        assert set(fetched) == {0, 3}

    def test_is_progressive_chunk_target_uses_sb_parts_and_fallback(self):
        preview_cache = MagicMock()
        buf = StreamBuffer(shared_state=MagicMock(), cache_size_mb=1, preview_cache=preview_cache)
        cmap = {1: _g(1), 2: _g(2), 3: _g(3), 4: _g(4)}

        assert buf._is_progressive_chunk_target(1, 0, cmap, "video_chunk", "h", {"sb_parts": [1]}) is True
        assert buf._is_progressive_chunk_target(1, 3, cmap, "video_chunk", "h", {"sb_parts": [1]}) is False
        assert buf._is_progressive_chunk_target(1, 0, cmap, "video_chunk", "h", {"sb_parts": [1, 4]}) is True
        assert buf._is_progressive_chunk_target(1, 3, cmap, "video_chunk", "h", {"sb_parts": [1, 4]}) is True
        assert buf._is_progressive_chunk_target(1, 1, cmap, "video_chunk", "h", {"sb_parts": [1, 4]}) is False

        # Missing or invalid sb_parts falls back to head + tail heuristic.
        for bad_meta in ({}, {"sb_parts": []}, {"sb_parts": ["1", True]}):
            assert buf._is_progressive_chunk_target(1, 0, cmap, "video_chunk", "h", bad_meta) is True
            assert buf._is_progressive_chunk_target(1, 3, cmap, "video_chunk", "h", bad_meta) is True
            assert buf._is_progressive_chunk_target(1, 1, cmap, "video_chunk", "h", bad_meta) is False

    @pytest.mark.asyncio
    async def test_invalidate_file_and_clear_evict_chunk_meta_cache(self):
        chunks = [[1, _g(8300), "h0"]]
        state = self._make_state(chunks, {"moov": "faststart", "sb_parts": [1]})
        buf = StreamBuffer(shared_state=state, cache_size_mb=1)

        cmap, meta = await buf._get_chunk_map_and_meta(77)
        assert cmap == {1: _g(8300)}
        assert meta == {"moov": "faststart", "sb_parts": [1]}
        assert 77 in buf._chunk_meta_cache

        buf.invalidate_file(77)
        assert 77 not in buf._chunk_meta_cache

        await buf._get_chunk_map_and_meta(78)
        assert 78 in buf._chunk_meta_cache
        buf.clear()
        assert len(buf._chunk_meta_cache) == 0
