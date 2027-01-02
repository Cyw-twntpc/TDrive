"""Unit tests for core_app/infrastructure/telegram/client_hub/operations.py."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from core_app.infrastructure.telegram.client_hub.operations import (
    MessageNotVisibleError,
    _normalize_msg_list,
    execute_client_op,
    get_client_label,
    open_client_stream,
)
from core_app.infrastructure.telegram.client_hub.request import (
    ClientOp,
    ClientPayload,
    ClientRequest,
    ClientRouting,
    ClientTarget,
)
from core_app.infrastructure.telegram.client_hub.sender_cache import SenderMetadataCache


def _make_req(
    op: ClientOp,
    *,
    target: ClientTarget | None = None,
    payload: ClientPayload | None = None,
    allow_main_fallback: bool = True,
) -> ClientRequest:
    return ClientRequest(
        source="test",
        op=op,
        target=target or ClientTarget(),
        routing=ClientRouting(allow_main_fallback=allow_main_fallback),
        payload=payload or ClientPayload(),
    )


def _make_msg(msg_id: int = 10, *, size: int | None = None, media: object | None = None, dl_bytes: bytes | None = None):
    msg = SimpleNamespace(
        id=msg_id,
        sender_id=999,
        file=SimpleNamespace(size=size) if size is not None else None,
        media=media,
    )
    if dl_bytes is not None:
        msg.download_media = AsyncMock(return_value=dl_bytes)
    return msg


class TestOperationHelpers:
    """Tests for client label and message list normalization helpers."""

    def test_get_client_label(self):
        assert get_client_label(None) == "None"
        assert get_client_label(SimpleNamespace(tdrive_worker_name="Worker_1")) == "Worker_1"
        assert get_client_label(SimpleNamespace()) == "Main_Account"

    def test_normalize_msg_list(self):
        assert _normalize_msg_list(None) == []
        assert _normalize_msg_list([1, None, 2]) == [1, 2]
        assert _normalize_msg_list((3, None)) == [3]
        assert _normalize_msg_list("single") == ["single"]


@pytest.mark.asyncio
class TestExecuteClientOpReadPaths:
    """Tests for read-plane ClientOp dispatch in execute_client_op."""

    async def test_get_messages_missing_peer_or_id(self):
        cache = SenderMetadataCache()
        client = AsyncMock()
        assert (
            await execute_client_op(
                client,
                _make_req(ClientOp.GET_MESSAGES),
                is_main=True,
                group_id=None,
                raw_msg_id=10,
                sender_cache=cache,
            )
            is None
        )
        assert (
            await execute_client_op(
                client,
                _make_req(ClientOp.GET_MESSAGES),
                is_main=True,
                group_id=-1001,
                raw_msg_id=None,
                sender_cache=cache,
            )
            is None
        )

    async def test_get_messages_found_and_empty_fallback(self):
        cache = SenderMetadataCache()
        msg = _make_msg(10)
        client = AsyncMock()
        client.get_messages = AsyncMock(return_value=[msg])
        res = await execute_client_op(
            client,
            _make_req(ClientOp.GET_MESSAGES),
            is_main=False,
            group_id=-1001,
            raw_msg_id=10,
            sender_cache=cache,
        )
        assert res is msg

        client.get_messages = AsyncMock(return_value=[])
        res_main = await execute_client_op(
            client,
            _make_req(ClientOp.GET_MESSAGES),
            is_main=True,
            group_id=-1001,
            raw_msg_id=10,
            sender_cache=cache,
        )
        assert res_main is None

        with pytest.raises(MessageNotVisibleError):
            await execute_client_op(
                client,
                _make_req(ClientOp.GET_MESSAGES, allow_main_fallback=True),
                is_main=False,
                group_id=-1001,
                raw_msg_id=10,
                sender_cache=cache,
            )

    async def test_get_messages_batch_full_partial_and_empty(self):
        cache = SenderMetadataCache()
        client = AsyncMock()
        assert (
            await execute_client_op(
                client,
                _make_req(ClientOp.GET_MESSAGES_BATCH),
                is_main=True,
                group_id=-1001,
                raw_msg_id=None,
                sender_cache=cache,
            )
            == {}
        )

        m1 = _make_msg(1)
        m2 = _make_msg(2)
        client.get_messages = AsyncMock(return_value=[m1, m2])
        req = _make_req(ClientOp.GET_MESSAGES_BATCH, target=ClientTarget(batch_targets=[1, 2]))
        res = await execute_client_op(client, req, is_main=False, group_id=-1001, raw_msg_id=None, sender_cache=cache)
        assert res == {1: m1, 2: m2}

        client.get_messages = AsyncMock(return_value=[m1])
        with pytest.raises(MessageNotVisibleError):
            await execute_client_op(client, req, is_main=False, group_id=-1001, raw_msg_id=None, sender_cache=cache)

        res_main = await execute_client_op(
            client, req, is_main=True, group_id=-1001, raw_msg_id=None, sender_cache=cache
        )
        assert res_main == {1: m1}

    async def test_download_bytes_decrypt_chunk_paths(self):
        cache = SenderMetadataCache()
        client = AsyncMock()
        req = _make_req(
            ClientOp.DOWNLOAD_BYTES,
            target=ClientTarget(batch_targets=[5]),
            payload=ClientPayload(encrypt_mode="decrypt_chunk", crypto_hash="abc", max_bytes=4),
        )
        with patch(
            "core_app.infrastructure.telegram.client_hub.operations.telegram_comms.download_data_as_bytes",
            new_callable=AsyncMock,
            return_value=b"1234",
        ):
            assert (
                await execute_client_op(client, req, is_main=True, group_id=-1001, raw_msg_id=None, sender_cache=cache)
                == b"1234"
            )

        with patch(
            "core_app.infrastructure.telegram.client_hub.operations.telegram_comms.download_data_as_bytes",
            new_callable=AsyncMock,
            return_value=b"123456",
        ):
            assert (
                await execute_client_op(client, req, is_main=True, group_id=-1001, raw_msg_id=None, sender_cache=cache)
                is None
            )

        with patch(
            "core_app.infrastructure.telegram.client_hub.operations.telegram_comms.download_data_as_bytes",
            new_callable=AsyncMock,
            return_value=None,
        ):
            assert (
                await execute_client_op(client, req, is_main=True, group_id=-1001, raw_msg_id=None, sender_cache=cache)
                is None
            )
            with pytest.raises(MessageNotVisibleError):
                await execute_client_op(client, req, is_main=False, group_id=-1001, raw_msg_id=None, sender_cache=cache)

    async def test_download_bytes_raw_paths(self):
        cache = SenderMetadataCache()
        client = AsyncMock()

        # No peer or no ids
        assert (
            await execute_client_op(
                client,
                _make_req(ClientOp.DOWNLOAD_BYTES),
                is_main=True,
                group_id=None,
                raw_msg_id=1,
                sender_cache=cache,
            )
            is None
        )
        assert (
            await execute_client_op(
                client,
                _make_req(ClientOp.DOWNLOAD_BYTES),
                is_main=True,
                group_id=-1001,
                raw_msg_id=None,
                sender_cache=cache,
            )
            is None
        )

        # Empty message -> worker fallback
        client.get_messages = AsyncMock(return_value=[])
        req = _make_req(ClientOp.DOWNLOAD_BYTES, payload=ClientPayload(max_bytes=5, thumb=-1))
        with pytest.raises(MessageNotVisibleError):
            await execute_client_op(client, req, is_main=False, group_id=-1001, raw_msg_id=7, sender_cache=cache)
        assert (
            await execute_client_op(client, req, is_main=True, group_id=-1001, raw_msg_id=7, sender_cache=cache) is None
        )

        # File metadata size exceeds max_bytes
        client.get_messages = AsyncMock(return_value=[_make_msg(7, size=100)])
        assert (
            await execute_client_op(client, req, is_main=True, group_id=-1001, raw_msg_id=7, sender_cache=cache) is None
        )

        # Download via msg.download_media (ok / too big / empty)
        client.get_messages = AsyncMock(return_value=[_make_msg(7, size=3, dl_bytes=b"abc")])
        assert (
            await execute_client_op(client, req, is_main=True, group_id=-1001, raw_msg_id=7, sender_cache=cache)
            == b"abc"
        )
        client.get_messages = AsyncMock(return_value=[_make_msg(7, dl_bytes=b"abcdef")])
        assert (
            await execute_client_op(client, req, is_main=True, group_id=-1001, raw_msg_id=7, sender_cache=cache) is None
        )
        client.get_messages = AsyncMock(return_value=[_make_msg(7, dl_bytes=b"")])
        assert (
            await execute_client_op(client, req, is_main=True, group_id=-1001, raw_msg_id=7, sender_cache=cache) is None
        )

        # Fallback to client.download_media when msg lacks callable download_media
        client.get_messages = AsyncMock(return_value=[_make_msg(7, size=2)])
        client.download_media = AsyncMock(return_value=bytearray(b"ok"))
        assert (
            await execute_client_op(client, req, is_main=True, group_id=-1001, raw_msg_id=7, sender_cache=cache)
            == b"ok"
        )
        client.download_media.assert_awaited_once()

    async def test_download_map_and_batch_paths(self):
        cache = SenderMetadataCache()
        client = AsyncMock()
        req = _make_req(ClientOp.DOWNLOAD_MAP, target=ClientTarget(global_msg_id=(1 << 32) | 5))

        assert await execute_client_op(client, req, is_main=True, group_id=None, raw_msg_id=5, sender_cache=cache) == {}

        client.get_messages = AsyncMock(return_value=[])
        assert (
            await execute_client_op(client, req, is_main=True, group_id=-1001, raw_msg_id=5, sender_cache=cache) == {}
        )
        with pytest.raises(MessageNotVisibleError):
            await execute_client_op(client, req, is_main=False, group_id=-1001, raw_msg_id=5, sender_cache=cache)

        msg = _make_msg(5)
        client.get_messages = AsyncMock(return_value=[msg])
        assert (
            await execute_client_op(client, req, is_main=True, group_id=-1001, raw_msg_id=5, sender_cache=cache) is msg
        )

        meta_mgr = MagicMock()
        meta_mgr._decode_map_message = AsyncMock(return_value={"parts": [1]})
        with patch("core_app.core.crypto_handler.generate_key_from_api_id", return_value=b"k" * 32):
            decoded = await execute_client_op(
                client,
                req,
                is_main=True,
                group_id=-1001,
                raw_msg_id=5,
                sender_cache=cache,
                metadata_manager=meta_mgr,
                api_id=12345,
            )
        assert decoded == {"parts": [1]}

        # DOWNLOAD_MAP_BATCH
        empty_batch = _make_req(ClientOp.DOWNLOAD_MAP_BATCH)
        assert (
            await execute_client_op(
                client, empty_batch, is_main=True, group_id=-1001, raw_msg_id=None, sender_cache=cache
            )
            == {}
        )
        batch_req = _make_req(ClientOp.DOWNLOAD_MAP_BATCH, target=ClientTarget(batch_targets=[5, 6]))
        client.get_messages = AsyncMock(return_value=[msg])
        with pytest.raises(MessageNotVisibleError):
            await execute_client_op(
                client, batch_req, is_main=False, group_id=-1001, raw_msg_id=None, sender_cache=cache
            )
        found = await execute_client_op(
            client, batch_req, is_main=True, group_id=-1001, raw_msg_id=None, sender_cache=cache
        )
        assert found == {5: msg}


@pytest.mark.asyncio
class TestExecuteClientOpWriteControlAndStream:
    """Tests for upload, delete, control ops, and open_client_stream."""

    async def test_upload_chunk_and_bytes(self):
        cache = SenderMetadataCache()
        client = AsyncMock()
        sent_msg = _make_msg(20)

        with pytest.raises(ValueError, match="UPLOAD_CHUNK"):
            await execute_client_op(
                client,
                _make_req(ClientOp.UPLOAD_CHUNK),
                is_main=True,
                group_id=None,
                raw_msg_id=None,
                sender_cache=cache,
            )

        with patch(
            "core_app.infrastructure.telegram.client_hub.operations.telegram_comms.upload_single_chunk",
            new_callable=AsyncMock,
            return_value=sent_msg,
        ) as mock_upload:
            res = await execute_client_op(
                client,
                _make_req(ClientOp.UPLOAD_CHUNK, payload=ClientPayload(data=b"chunk")),
                is_main=True,
                group_id=-1001,
                raw_msg_id=None,
                sender_cache=cache,
            )
        assert res is sent_msg
        mock_upload.assert_awaited_once()

        with pytest.raises(ValueError, match="UPLOAD_BYTES"):
            await execute_client_op(
                client,
                _make_req(ClientOp.UPLOAD_BYTES),
                is_main=True,
                group_id=-1001,
                raw_msg_id=None,
                sender_cache=cache,
            )

        client.send_file = AsyncMock(return_value=sent_msg)
        res_bytes = await execute_client_op(
            client,
            _make_req(
                ClientOp.UPLOAD_BYTES,
                payload=ClientPayload(data=b"blob", filename="a.bin", force_document=False),
            ),
            is_main=True,
            group_id=-1001,
            raw_msg_id=None,
            sender_cache=cache,
        )
        assert res_bytes is sent_msg
        client.send_file.assert_awaited_once()

    async def test_delete_send_count_forward_join_and_unknown(self):
        cache = SenderMetadataCache()
        client = AsyncMock()

        assert (
            await execute_client_op(
                client,
                _make_req(ClientOp.DELETE_MESSAGES),
                is_main=True,
                group_id=-1001,
                raw_msg_id=None,
                sender_cache=cache,
            )
            == 0
        )
        with patch(
            "core_app.infrastructure.telegram.client_hub.operations.telegram_comms.delete_messages_batched",
            new_callable=AsyncMock,
        ) as mock_del:
            deleted = await execute_client_op(
                client,
                _make_req(ClientOp.DELETE_MESSAGES, target=ClientTarget(batch_targets=[1, 2, 3])),
                is_main=True,
                group_id=-1001,
                raw_msg_id=None,
                sender_cache=cache,
            )
        assert deleted == 3
        mock_del.assert_awaited_once_with(client, -1001, [1, 2, 3])

        # SEND_TEXT
        with pytest.raises(ValueError, match="SEND_TEXT"):
            await execute_client_op(
                client,
                _make_req(ClientOp.SEND_TEXT),
                is_main=True,
                group_id=-1001,
                raw_msg_id=None,
                sender_cache=cache,
            )
        sent = _make_msg(30)
        client.send_message = AsyncMock(return_value=sent)
        assert (
            await execute_client_op(
                client,
                _make_req(ClientOp.SEND_TEXT, payload=ClientPayload(text="hi")),
                is_main=True,
                group_id=-1001,
                raw_msg_id=None,
                sender_cache=cache,
            )
            is sent
        )

        # GET_GROUP_MSG_COUNT
        with pytest.raises(ValueError, match="GET_GROUP_MSG_COUNT"):
            await execute_client_op(
                client,
                _make_req(ClientOp.GET_GROUP_MSG_COUNT),
                is_main=True,
                group_id=None,
                raw_msg_id=None,
                sender_cache=cache,
            )
        with patch(
            "core_app.infrastructure.telegram.client_hub.operations.telegram_comms.get_group_message_count",
            new_callable=AsyncMock,
            return_value=42,
        ):
            assert (
                await execute_client_op(
                    client,
                    _make_req(ClientOp.GET_GROUP_MSG_COUNT),
                    is_main=True,
                    group_id=-1001,
                    raw_msg_id=None,
                    sender_cache=cache,
                )
                == 42
            )

        # FORWARD_BATCH
        with pytest.raises(NotImplementedError):
            await execute_client_op(
                client,
                _make_req(ClientOp.FORWARD_BATCH),
                is_main=True,
                group_id=-1001,
                raw_msg_id=None,
                sender_cache=cache,
            )

        # JOIN_CHANNEL
        with pytest.raises(ValueError, match="JOIN_CHANNEL"):
            await execute_client_op(
                client,
                _make_req(ClientOp.JOIN_CHANNEL),
                is_main=True,
                group_id=None,
                raw_msg_id=None,
                sender_cache=cache,
            )
        with patch(
            "core_app.infrastructure.telegram.client_hub.operations.telegram_comms.join_relay_channel",
            new_callable=AsyncMock,
            return_value="joined",
        ):
            assert (
                await execute_client_op(
                    client,
                    _make_req(ClientOp.JOIN_CHANNEL, target=ClientTarget(invite_hash="hash123")),
                    is_main=True,
                    group_id=None,
                    raw_msg_id=None,
                    sender_cache=cache,
                )
                == "joined"
            )

        # Unsupported op
        bad_req = _make_req(ClientOp.OPEN_STREAM)
        with pytest.raises(ValueError, match="Unsupported ClientOp"):
            await execute_client_op(client, bad_req, is_main=True, group_id=-1001, raw_msg_id=1, sender_cache=cache)

    async def test_open_client_stream_paths(self):
        cache = SenderMetadataCache()
        client = AsyncMock()
        req = _make_req(
            ClientOp.OPEN_STREAM,
            payload=ClientPayload(stream_offset=64, stream_limit=128, request_size=32),
        )

        with pytest.raises(ValueError, match="OPEN_STREAM"):
            await open_client_stream(client, req, is_main=True, group_id=None, raw_msg_id=1, sender_cache=cache)

        client.get_messages = AsyncMock(return_value=[])
        with pytest.raises(MessageNotVisibleError):
            await open_client_stream(client, req, is_main=False, group_id=-1001, raw_msg_id=1, sender_cache=cache)
        assert (
            await open_client_stream(client, req, is_main=True, group_id=-1001, raw_msg_id=1, sender_cache=cache)
            is None
        )

        client.get_messages = AsyncMock(return_value=[_make_msg(1, media=None)])
        assert (
            await open_client_stream(client, req, is_main=True, group_id=-1001, raw_msg_id=1, sender_cache=cache)
            is None
        )

        media = object()
        sentinel_stream = object()
        client.get_messages = AsyncMock(return_value=[_make_msg(1, media=media)])
        client.iter_download = MagicMock(return_value=sentinel_stream)
        stream = await open_client_stream(client, req, is_main=True, group_id=-1001, raw_msg_id=1, sender_cache=cache)
        assert stream is sentinel_stream
        client.iter_download.assert_called_once_with(media, offset=64, limit=128, request_size=32)
