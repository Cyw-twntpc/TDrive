"""
Unit tests for telegram_comms download/upload functions:
- download_data_as_bytes: success, null messages, count mismatch, empty media, decryption
- download_single_chunk: success, retry on failure
- upload_data_as_file: chunked upload, progress callback, exception propagation
"""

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
