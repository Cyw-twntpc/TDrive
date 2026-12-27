"""
Unit tests for telegram_comms download/upload functions:
- download_data_as_bytes: success, null messages, count mismatch, empty media, decryption
- download_single_chunk: success, retry on failure
- upload_data_as_file: chunked upload, progress callback, exception propagation
"""

import asyncio
from types import SimpleNamespace

import pytest
from unittest.mock import MagicMock, AsyncMock, patch

from core_app.core import crypto_handler as cr
from core_app.infrastructure.telegram import telegram_comms


TEST_HASH = "a" * 32 + "b" * 32  # 64-char hash for generate_key


def _make_encrypted_chunk(data: bytes, hash_str: str) -> bytes:
    key = cr.generate_key(hash_str[:32], hash_str[-32:])
    return cr.encrypt(data, key)


# ──────────────────────────────────────────────────────────────────────────────
# download_data_as_bytes
# ──────────────────────────────────────────────────────────────────────────────


class TestDownloadDataAsBytes:
    @pytest.mark.asyncio
    async def test_single_chunk_success(self):
        original = b"hello world"
        encrypted = _make_encrypted_chunk(original, TEST_HASH)

        msg = AsyncMock()
        msg.download_media = AsyncMock(return_value=encrypted)

        client = AsyncMock()
        client.get_messages = AsyncMock(return_value=[msg])

        result = await telegram_comms.download_data_as_bytes(client, 10001, [9001], TEST_HASH)
        assert result == original

    @pytest.mark.asyncio
    async def test_multi_chunk_success(self):
        chunk1 = b"first part "
        chunk2 = b"second part"
        enc1 = _make_encrypted_chunk(chunk1, TEST_HASH)
        enc2 = _make_encrypted_chunk(chunk2, TEST_HASH)

        msg1 = AsyncMock()
        msg1.download_media = AsyncMock(return_value=enc1)
        msg2 = AsyncMock()
        msg2.download_media = AsyncMock(return_value=enc2)

        client = AsyncMock()
        client.get_messages = AsyncMock(return_value=[msg1, msg2])

        result = await telegram_comms.download_data_as_bytes(client, 10001, [9001, 9002], TEST_HASH)
        assert result == chunk1 + chunk2

    @pytest.mark.asyncio
    async def test_no_messages_returns_none(self):
        client = AsyncMock()
        client.get_messages = AsyncMock(return_value=[])

        result = await telegram_comms.download_data_as_bytes(client, 10001, [9999], TEST_HASH)
        assert result is None

    @pytest.mark.asyncio
    async def test_count_mismatch_returns_none(self):
        msg = AsyncMock()
        msg.download_media = AsyncMock(return_value=b"data")
        client = AsyncMock()
        client.get_messages = AsyncMock(return_value=[msg])

        result = await telegram_comms.download_data_as_bytes(client, 10001, [9001, 9002, 9003], TEST_HASH)
        assert result is None

    @pytest.mark.asyncio
    async def test_empty_media_returns_none(self):
        original = b"remaining data"
        encrypted = _make_encrypted_chunk(original, TEST_HASH)

        msg_empty = AsyncMock()
        msg_empty.download_media = AsyncMock(return_value=None)
        msg_ok = AsyncMock()
        msg_ok.download_media = AsyncMock(return_value=encrypted)

        client = AsyncMock()
        client.get_messages = AsyncMock(return_value=[msg_empty, msg_ok])

        result = await telegram_comms.download_data_as_bytes(client, 10001, [9001, 9002], TEST_HASH)
        assert result is None

    @pytest.mark.asyncio
    async def test_decryption_error_returns_none(self):
        msg = AsyncMock()
        msg.download_media = AsyncMock(return_value=b"corrupt_garbage_data")

        client = AsyncMock()
        client.get_messages = AsyncMock(return_value=[msg])

        result = await telegram_comms.download_data_as_bytes(client, 10001, [9001], TEST_HASH)
        assert result is None


# ──────────────────────────────────────────────────────────────────────────────
# download_single_chunk
# ──────────────────────────────────────────────────────────────────────────────


class TestDownloadSingleChunk:
    @pytest.mark.asyncio
    async def test_success(self):
        msg = MagicMock()
        client = AsyncMock()
        client.download_media = AsyncMock(return_value=b"chunk_data")

        result = await telegram_comms.download_single_chunk(client, msg)
        assert result == b"chunk_data"

    @pytest.mark.asyncio
    async def test_retry_on_failure(self):
        msg = MagicMock()
        client = AsyncMock()
        call_count = 0

        async def flaky_download(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise OSError("network error")
            return b"recovered"

        client.download_media = flaky_download

        with patch("core_app.infrastructure.telegram.telegram_comms.asyncio.sleep", new=AsyncMock()):
            result = await telegram_comms.download_single_chunk(client, msg)
        assert result == b"recovered"
        assert call_count == 2


# ──────────────────────────────────────────────────────────────────────────────
# upload_data_as_file
# ──────────────────────────────────────────────────────────────────────────────


class TestUploadDataAsFile:
    @pytest.mark.asyncio
    async def test_single_chunk_upload(self):
        data = b"small data"
        client = AsyncMock()
        mock_msg = MagicMock()
        mock_msg.id = 5001
        client.send_file = AsyncMock(return_value=mock_msg)

        result = await telegram_comms.upload_data_as_file(client, 10001, data, TEST_HASH)
        assert len(result) == 1
        assert result[0][0] == 1
        assert result[0][1] == 5001
        assert isinstance(result[0][2], str)

    @pytest.mark.asyncio
    async def test_progress_callback_invoked(self):
        data = b"progress test data"
        client = AsyncMock()
        mock_msg = MagicMock()
        mock_msg.id = 5002
        client.send_file = AsyncMock(return_value=mock_msg)

        progress_calls = []

        def track_progress(uploaded, total):
            progress_calls.append((uploaded, total))

        await telegram_comms.upload_data_as_file(client, 10001, data, TEST_HASH, progress_callback=track_progress)
        assert len(progress_calls) >= 1

    @pytest.mark.asyncio
    async def test_upload_exception_propagates(self):
        data = b"will fail"
        client = AsyncMock()
        client.send_file = AsyncMock(side_effect=RuntimeError("send failed"))

        with pytest.raises(RuntimeError, match="send failed"):
            await telegram_comms.upload_data_as_file(client, 10001, data, TEST_HASH)

    @pytest.mark.asyncio
    async def test_upload_returns_correct_part_numbers(self):
        from core_app.infrastructure.local_fs import file_processor as fp

        big_data = b"x" * (fp.CHUNK_SIZE + 100)
        client = AsyncMock()
        mock_msg = MagicMock()
        mock_msg.id = 6001
        client.send_file = AsyncMock(return_value=mock_msg)

        result = await telegram_comms.upload_data_as_file(client, 10001, big_data, TEST_HASH)
        assert len(result) == 2
        assert result[0][0] == 1
        assert result[1][0] == 2


# ──────────────────────────────────────────────────────────────────────────────
# P0 Exponential Backoff & Retry Unit Tests
# ──────────────────────────────────────────────────────────────────────────────


class TestTelegramCommsBackoffAndRetries:
    @pytest.mark.asyncio
    async def test_retry_with_backoff_flood_wait_error(self):
        from telethon.errors import FloodWaitError

        call_count = 0

        async def func_with_flood_wait():
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                err = FloodWaitError(request=None)
                err.seconds = 0.01
                raise err
            return "recovered_from_floodwait"

        res = await telegram_comms._retry_with_backoff(func_with_flood_wait, max_retries=3, base_delay=0.01)
        assert res == "recovered_from_floodwait"
        assert call_count == 2

    @pytest.mark.asyncio
    async def test_retry_with_backoff_max_retries_exceeded(self):
        async def always_failing():
            raise OSError("Persistent connection failure")

        with pytest.raises(OSError, match="Persistent connection failure"):
            await telegram_comms._retry_with_backoff(always_failing, max_retries=2, base_delay=0.01)

    @pytest.mark.asyncio
    async def test_retry_with_backoff_non_retriable_error(self):
        call_count = 0

        async def non_retriable_fn():
            nonlocal call_count
            call_count += 1
            raise KeyError("Non-retriable key error")

        with pytest.raises(KeyError, match="Non-retriable key error"):
            await telegram_comms._retry_with_backoff(non_retriable_fn, max_retries=5, base_delay=0.01)

        assert call_count == 1

    @pytest.mark.asyncio
    async def test_retry_with_backoff_aborts_when_flood_wait_exceeds_cap(self):
        from telethon.errors import FloodWaitError

        async def long_flood():
            err = FloodWaitError(request=None)
            err.seconds = 300
            raise err

        with pytest.raises(FloodWaitError):
            await telegram_comms._retry_with_backoff(long_flood, max_retries=3, base_delay=0.01, max_flood_wait=60)

    @pytest.mark.asyncio
    async def test_retry_with_backoff_retries_telethon_rpc_server_errors(self):
        from telethon.errors import ServerError

        calls = 0

        async def transient_rpc():
            nonlocal calls
            calls += 1
            if calls == 1:
                raise ServerError(request=None, message="INTERNAL_SERVER_ERROR")
            return "rpc_ok"

        res = await telegram_comms._retry_with_backoff(transient_rpc, max_retries=2, base_delay=0.01)
        assert res == "rpc_ok"
        assert calls == 2

    @pytest.mark.asyncio
    async def test_retry_with_backoff_retries_file_part_missing_error(self, caplog):
        import logging
        from telethon.errors import BadRequestError, FilePartMissingError

        assert FilePartMissingError in telegram_comms.RETRIABLE_EXCEPTIONS
        assert BadRequestError not in telegram_comms.RETRIABLE_EXCEPTIONS

        # Recovery path logs WARNING, not ERROR.
        calls = 0

        async def transient_part_missing():
            nonlocal calls
            calls += 1
            if calls == 1:
                raise FilePartMissingError(request=None, capture=35)
            return "part_ok"

        with caplog.at_level(logging.WARNING, logger=telegram_comms.__name__):
            res = await telegram_comms._retry_with_backoff(transient_part_missing, max_retries=2, base_delay=0.01)

        assert res == "part_ok"
        assert calls == 2
        assert any(r.levelno == logging.WARNING and "Part 35" in r.message for r in caplog.records)
        assert not any(r.levelno >= logging.ERROR for r in caplog.records)

        # Exhaustion path raises after max_retries.
        exhaust_calls = 0

        async def persistent_part_missing():
            nonlocal exhaust_calls
            exhaust_calls += 1
            raise FilePartMissingError(request=None, capture=35)

        with pytest.raises(FilePartMissingError):
            await telegram_comms._retry_with_backoff(persistent_part_missing, max_retries=2, base_delay=0.01)
        assert exhaust_calls == 3

        # Unrelated BadRequestError stays non-retriable.
        bad_calls = 0

        async def non_retriable_bad_request():
            nonlocal bad_calls
            bad_calls += 1
            raise BadRequestError(request=None, message="SOME_OTHER_BAD_REQUEST")

        with pytest.raises(BadRequestError):
            await telegram_comms._retry_with_backoff(non_retriable_bad_request, max_retries=2, base_delay=0.01)
        assert bad_calls == 1

    @pytest.mark.asyncio
    async def test_retry_with_backoff_aborts_immediately_on_disconnected_client_error(self):
        attempts = 0

        async def send_while_disconnected():
            nonlocal attempts
            attempts += 1
            raise ConnectionError("Cannot send requests while disconnected")

        with pytest.raises(ConnectionError, match="Cannot send requests while disconnected"):
            await telegram_comms._retry_with_backoff(send_while_disconnected, max_retries=5, base_delay=0.01)
        assert attempts == 1

    @pytest.mark.asyncio
    async def test_upload_data_as_file_progress_monotonic_across_chunks(self):
        from core_app.infrastructure.local_fs import file_processor as fp

        big_data = b"y" * (fp.CHUNK_SIZE + 50)
        total = len(big_data)

        client = AsyncMock()

        async def fake_send_file(gid, file=None, force_document=True, progress_callback=None):
            if progress_callback:
                progress_callback(10, len(file.getvalue()))
            m = MagicMock()
            m.id = 7001
            return m

        client.send_file = AsyncMock(side_effect=fake_send_file)
        progress_points = []
        await telegram_comms.upload_data_as_file(
            client, 10001, big_data, TEST_HASH, progress_callback=lambda cur, tot: progress_points.append((cur, tot))
        )

        currents = [p[0] for p in progress_points]
        assert currents == sorted(currents)
        assert currents[-1] == total

    @pytest.mark.asyncio
    async def test_download_encrypted_chunk_retries_transient_os_error(self):
        msg = MagicMock()
        attempts = 0

        async def flaky_dl(*args, **kwargs):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise OSError("transient disconnect")
            return b"ciphertext_ok"

        msg.download_media = flaky_dl
        client = AsyncMock()
        client.get_messages = AsyncMock(return_value=[msg])

        with patch("core_app.infrastructure.telegram.telegram_comms.asyncio.sleep", new=AsyncMock()):
            res = await telegram_comms.download_encrypted_chunk(client, 10001, 888)
        assert res == b"ciphertext_ok"
        assert attempts == 2


class _FakeSliceStream:
    """Async iterator returning a ranged slice of data with optional failure/blocking."""

    def __init__(
        self,
        data: bytes,
        offset: int,
        limit: int,
        chunk_size: int = 256 * 1024,
        on_started=None,
        fail_exc=None,
        all_started_event=None,
        wait_event=None,
    ):
        self._buf = memoryview(data)[offset : offset + limit]
        self._pos = 0
        self._chunk_size = chunk_size
        self._on_started = on_started
        self._fail_exc = fail_exc
        self._all_started_event = all_started_event
        self._wait_event = wait_event
        self._started = False
        self.closed = False

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._started:
            self._started = True
            if self._on_started is not None:
                self._on_started()
            if self._fail_exc is not None:
                if self._all_started_event is not None:
                    await self._all_started_event.wait()
                raise self._fail_exc
            if self._wait_event is not None:
                await self._wait_event.wait()
        if self._pos >= len(self._buf):
            raise StopAsyncIteration
        end = min(len(self._buf), self._pos + self._chunk_size)
        chunk = bytes(self._buf[self._pos : end])
        self._pos = end
        return chunk

    async def aclose(self):
        self.closed = True


class _FakeMediaClient:
    """Fake Telethon client exposing ranged iter_download streams over in-memory data."""

    def __init__(
        self,
        data: bytes,
        expected_slices: int = 4,
        fail_offset=None,
        fail_exc=None,
        wait_all: bool = False,
    ):
        self.data = data
        self.calls = []
        self.streams = []
        self.expected_slices = expected_slices
        self.started_count = 0
        self.all_started = asyncio.Event()
        self.release = asyncio.Event()
        self.fail_offset = fail_offset
        self.fail_exc = fail_exc
        self.wait_all = wait_all

    def _on_started(self):
        self.started_count += 1
        if self.started_count >= self.expected_slices:
            self.all_started.set()

    def iter_download(self, media, offset=0, request_size=None, limit=None):
        self.calls.append({"media": media, "offset": offset, "request_size": request_size, "limit": limit})
        fail_exc = self.fail_exc if self.fail_offset is not None and offset == self.fail_offset else None
        wait_event = None
        if fail_exc is None:
            if self.wait_all or self.fail_offset is not None:
                wait_event = self.release
        stream = _FakeSliceStream(
            self.data,
            offset,
            limit or 0,
            on_started=self._on_started,
            fail_exc=fail_exc,
            all_started_event=self.all_started,
            wait_event=wait_event,
        )
        self.streams.append(stream)
        return stream


class TestParallelRangedDownload:
    @pytest.mark.asyncio
    async def test_download_media_parallel_reassembles_contiguous_slices_and_clamps_workers(self):
        size = 4 * 1024 * 1024
        base = bytes(range(256))
        data = (base * ((size // len(base)) + 1))[:size]
        client = _FakeMediaClient(data, expected_slices=4)
        media = object()

        result = await telegram_comms._download_media_parallel(
            client, SimpleNamespace(media=media), size, parallel_workers=10
        )

        assert result == data
        assert len(client.calls) == 4
        part_size = 512 * 1024
        assert [c["offset"] for c in client.calls] == [0, 1024 * 1024, 2 * 1024 * 1024, 3 * 1024 * 1024]
        assert all(c["limit"] == 1024 * 1024 for c in client.calls)
        assert all(c["request_size"] == part_size for c in client.calls)
        assert all(c["media"] is media for c in client.calls)
        assert all(stream.closed for stream in client.streams)

    @pytest.mark.asyncio
    async def test_download_media_parallel_skips_small_or_single_worker_or_missing_media(self):
        client = _FakeMediaClient(b"x" * 1024)
        msg = SimpleNamespace(media=object())

        assert await telegram_comms._download_media_parallel(client, msg, 1024 * 1024, parallel_workers=4) is None
        assert await telegram_comms._download_media_parallel(client, msg, 4 * 1024 * 1024, parallel_workers=1) is None
        no_media_client = _FakeMediaClient(b"x" * (3 * 1024 * 1024))
        assert (
            await telegram_comms._download_media_parallel(
                no_media_client, SimpleNamespace(media=None), 3 * 1024 * 1024, parallel_workers=4
            )
            is None
        )
        assert client.calls == []
        assert no_media_client.calls == []

    @pytest.mark.asyncio
    async def test_download_media_parallel_short_read_and_slice_exception_fall_back_to_none(self):
        # Data shorter than requested slices triggers IOError short-read fallback.
        short_client = _FakeMediaClient(b"only_a_few_bytes", expected_slices=2)
        res = await asyncio.wait_for(
            telegram_comms._download_media_parallel(
                short_client, SimpleNamespace(media=object()), 2 * 1024 * 1024, parallel_workers=2
            ),
            timeout=2.0,
        )
        assert res is None
        assert all(stream.closed for stream in short_client.streams)

        size = 2 * 1024 * 1024
        client = _FakeMediaClient(
            b"z" * size,
            expected_slices=4,
            fail_offset=0,
            fail_exc=RuntimeError("slice boom"),
        )
        res2 = await asyncio.wait_for(
            telegram_comms._download_media_parallel(client, SimpleNamespace(media=object()), size, parallel_workers=4),
            timeout=2.0,
        )
        assert res2 is None
        assert client.started_count == 4
        assert all(stream.closed for stream in client.streams)

    @pytest.mark.asyncio
    async def test_download_media_parallel_floodwait_policy_and_cancellation(self):
        from telethon.errors import FloodWaitError

        size = 2 * 1024 * 1024
        media = object()

        no_policy_client = _FakeMediaClient(
            b"z" * size,
            expected_slices=4,
            fail_offset=0,
            fail_exc=FloodWaitError(request=None, capture=5),
        )
        res = await asyncio.wait_for(
            telegram_comms._download_media_parallel(
                no_policy_client, SimpleNamespace(media=media), size, parallel_workers=4, retry_kwargs=None
            ),
            timeout=2.0,
        )
        assert res is None
        assert all(stream.closed for stream in no_policy_client.streams)

        policy_client = _FakeMediaClient(
            b"z" * size,
            expected_slices=4,
            fail_offset=0,
            fail_exc=FloodWaitError(request=None, capture=5),
        )
        with pytest.raises(FloodWaitError):
            await asyncio.wait_for(
                telegram_comms._download_media_parallel(
                    policy_client,
                    SimpleNamespace(media=media),
                    size,
                    parallel_workers=4,
                    retry_kwargs={"max_retries": 1, "max_flood_wait": 0.0},
                ),
                timeout=2.0,
            )
        assert all(stream.closed for stream in policy_client.streams)

        cancel_client = _FakeMediaClient(b"z" * size, expected_slices=2, wait_all=True)
        task = asyncio.create_task(
            telegram_comms._download_media_parallel(
                cancel_client, SimpleNamespace(media=media), size, parallel_workers=2
            )
        )
        await asyncio.wait_for(cancel_client.all_started.wait(), timeout=1.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert all(stream.closed for stream in cancel_client.streams)
        assert all(stream.closed for stream in cancel_client.streams)


class TestDownloadEncryptedChunkOptimizations:
    @pytest.mark.asyncio
    async def test_prefetched_msg_skips_get_messages(self):
        msg = SimpleNamespace(
            file=SimpleNamespace(size=128),
            media=SimpleNamespace(),
            download_media=AsyncMock(return_value=b"prefetched_bytes"),
        )
        client = MagicMock()
        client.get_messages = AsyncMock()

        res = await telegram_comms.download_encrypted_chunk(client, 10001, 777, prefetched_msg=msg)

        assert res == b"prefetched_bytes"
        client.get_messages.assert_not_awaited()
        msg.download_media.assert_awaited_once_with(file=bytes)

    @pytest.mark.asyncio
    async def test_parallel_path_used_for_large_int_size_and_falls_back_to_sequential(self):
        size = 3 * 1024 * 1024
        msg = SimpleNamespace(
            file=SimpleNamespace(size=size),
            media=SimpleNamespace(),
            download_media=AsyncMock(return_value=b"sequential_bytes"),
        )
        client = MagicMock()
        client.get_messages = AsyncMock(return_value=[msg])
        client.iter_download = MagicMock()

        with patch.object(
            telegram_comms, "_download_media_parallel", new=AsyncMock(return_value=b"parallel_bytes")
        ) as mock_parallel:
            res = await telegram_comms.download_encrypted_chunk(client, 10001, 12)
        assert res == b"parallel_bytes"
        mock_parallel.assert_awaited_once_with(client, msg, size, parallel_workers=4, retry_kwargs={})
        msg.download_media.assert_not_awaited()

        with patch.object(telegram_comms, "_download_media_parallel", new=AsyncMock(return_value=None)):
            res2 = await telegram_comms.download_encrypted_chunk(client, 10001, 12)
        assert res2 == b"sequential_bytes"
        msg.download_media.assert_awaited_once_with(file=bytes)

        # Bool size, small size, and parallel_workers=1 skip parallel slice download.
        for bad_size, workers in ((True, 4), (size, 1), (1024, 4)):
            msg_bad = SimpleNamespace(
                file=SimpleNamespace(size=bad_size),
                media=SimpleNamespace(),
                download_media=AsyncMock(return_value=b"seq_small"),
            )
            client.get_messages = AsyncMock(return_value=[msg_bad])
            with patch.object(telegram_comms, "_download_media_parallel", new=AsyncMock()) as mock_p:
                out = await telegram_comms.download_encrypted_chunk(client, 10001, 12, parallel_workers=workers)
            assert out == b"seq_small"
            mock_p.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_chunk_retry_policy_kwargs_floodwait_and_cancellation(self):
        from telethon.errors import FloodWaitError

        size = 3 * 1024 * 1024
        msg = SimpleNamespace(
            file=SimpleNamespace(size=size),
            media=SimpleNamespace(),
            download_media=AsyncMock(return_value=b"seq"),
        )
        client = MagicMock()
        client.get_messages = AsyncMock(return_value=[msg])
        client.iter_download = MagicMock()

        token = telegram_comms._CHUNK_RETRY_POLICY.set((1, 0.0))
        try:
            with patch.object(
                telegram_comms, "_download_media_parallel", new=AsyncMock(return_value=b"par")
            ) as mock_parallel:
                assert await telegram_comms.download_encrypted_chunk(client, 10001, 3) == b"par"
            assert mock_parallel.await_args.kwargs["retry_kwargs"] == {"max_retries": 1, "max_flood_wait": 0.0}
        finally:
            telegram_comms._CHUNK_RETRY_POLICY.reset(token)

        fw = FloodWaitError(request=None, capture=1)
        with patch.object(telegram_comms, "_retry_with_backoff", new=AsyncMock(side_effect=fw)):
            assert await telegram_comms.download_encrypted_chunk(client, 10001, 3) is None

        token = telegram_comms._CHUNK_RETRY_POLICY.set((1, 0.0))
        try:
            with patch.object(telegram_comms, "_retry_with_backoff", new=AsyncMock(side_effect=fw)):
                with pytest.raises(FloodWaitError):
                    await telegram_comms.download_encrypted_chunk(client, 10001, 3)
        finally:
            telegram_comms._CHUNK_RETRY_POLICY.reset(token)

        with patch.object(telegram_comms, "_retry_with_backoff", new=AsyncMock(side_effect=asyncio.CancelledError())):
            with pytest.raises(asyncio.CancelledError):
                await telegram_comms.download_encrypted_chunk(client, 10001, 3)
