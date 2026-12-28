"""Unit tests for the persistent MockTelegramStore and MockTelegramClient."""

import io
from pathlib import Path

import pytest
from telethon.errors import FloodWaitError, InviteHashInvalidError
from telethon.tl.functions.channels import CreateChannelRequest
from telethon.tl.functions.messages import (
    CheckChatInviteRequest,
    ExportChatInviteRequest,
    GetForumTopicsRequest,
)
from telethon.tl.types import InputMessagesFilterDocument, InputMessagesFilterPhotos

from core_app.core.test_mode import TestModeConfig, TestNetworkConfig, TestTransferConfig
from core_app.infrastructure.telegram.mock_backend import (
    DEFAULT_RELAY_INVITE_HASH,
    DEMO_CHANNEL_ID,
    DEMO_FORUM_ID,
    MAIN_STORAGE_GROUP_ID,
    RELAY_CHANNEL_ID,
    MockTelegramClient,
    MockTelegramStore,
    ensure_telegram_browser_samples,
)


def _fast_config(**overrides) -> TestModeConfig:
    transfer = TestTransferConfig(rpc_latency_ms=0, progress_chunk_kb=64, worker_bot_count=3)
    return TestModeConfig(transfer=transfer, **overrides)


@pytest.mark.asyncio
class TestMockTelegramBackend:
    async def test_send_download_progress_and_persistence(self, tmp_path: Path):
        cfg = _fast_config()
        store = MockTelegramStore(tmp_path / "mock_tg", cfg)
        client = MockTelegramClient(store, cfg)
        payload = bytes(range(256)) * 600  # ~153 KB
        progress_events: list[tuple[int, int]] = []

        buf = io.BytesIO(payload)
        buf.name = "chunk.bin"
        msg = await client.send_file(
            MAIN_STORAGE_GROUP_ID,
            buf,
            caption="#sample",
            force_document=True,
            progress_callback=lambda cur, tot: progress_events.append((cur, tot)),
        )
        assert msg.id >= 1
        assert progress_events and progress_events[-1] == (len(payload), len(payload))
        store.close()

        # Re-open from disk and verify data survived restart.
        store2 = MockTelegramStore(tmp_path / "mock_tg", cfg)
        client2 = MockTelegramClient(store2, cfg)
        try:
            fetched = await client2.get_messages(MAIN_STORAGE_GROUP_ID, ids=msg.id)
            assert fetched is not None
            assert await fetched.download_media(file=bytes) == payload

            total_res = await client2.get_messages(MAIN_STORAGE_GROUP_ID, limit=0)
            assert total_res.total == 1

            # Ranged iter_download check
            collected = bytearray()
            async for part in client2.iter_download(fetched.media, offset=100, request_size=64 * 1024, limit=5000):
                collected.extend(part)
            assert bytes(collected) == payload[100:5100]
        finally:
            store2.close()

    async def test_zero_copy_forward_and_ref_safe_delete(self, tmp_path: Path):
        cfg = _fast_config()
        store = MockTelegramStore(tmp_path / "mock_tg", cfg)
        client = MockTelegramClient(store, cfg)
        try:
            payload = b"hello zero-copy forward" * 100
            src_msg = await client.send_file(MAIN_STORAGE_GROUP_ID, payload, force_document=True)
            blob_path = store.blobs_dir / src_msg.media.blob_name
            assert blob_path.is_file()

            fwd_list = await client.forward_messages(RELAY_CHANNEL_ID, [src_msg.id], from_peer=MAIN_STORAGE_GROUP_ID)
            assert len(fwd_list) == 1 and fwd_list[0] is not None
            fwd_msg = fwd_list[0]
            assert fwd_msg.media.blob_name == src_msg.media.blob_name

            # Deleting original must keep blob alive because forwarded copy still references it.
            await client.delete_messages(MAIN_STORAGE_GROUP_ID, [src_msg.id])
            assert blob_path.is_file()
            assert await fwd_msg.download_media(file=bytes) == payload

            # Deleting the last reference reclaims the blob file.
            await client.delete_messages(RELAY_CHANNEL_ID, [fwd_msg.id])
            assert not blob_path.exists()
        finally:
            store.close()

    async def test_tl_requests_and_browser_samples(self, tmp_path: Path):
        cfg = _fast_config()
        store = MockTelegramStore(tmp_path / "mock_tg", cfg)
        client = MockTelegramClient(store, cfg)
        try:
            assert ensure_telegram_browser_samples(store, cfg) is True
            assert ensure_telegram_browser_samples(store, cfg) is False

            # Invite lookup + invalid hash error
            check = await client(CheckChatInviteRequest(hash=DEFAULT_RELAY_INVITE_HASH))
            assert type(check).__name__ == "ChatInviteAlready"
            assert check.chat.id == RELAY_CHANNEL_ID

            with pytest.raises(InviteHashInvalidError):
                await client(CheckChatInviteRequest(hash="nonexistent_hash"))

            created = await client(CreateChannelRequest(title="TDrive_2", about="test", megagroup=True))
            new_chan = created.chats[0]
            inv = await client(ExportChatInviteRequest(peer=new_chan))
            assert inv.link.startswith("https://t.me/+")

            # Forum topics & media filters
            topics_res = await client(
                GetForumTopicsRequest(peer=DEMO_FORUM_ID, offset_date=None, offset_id=0, offset_topic=0, limit=10)
            )
            assert len(topics_res.topics) == 2

            photos = [m async for m in client.iter_messages(DEMO_CHANNEL_ID, filter=InputMessagesFilterPhotos())]
            docs = [m async for m in client.iter_messages(DEMO_CHANNEL_ID, filter=InputMessagesFilterDocument())]
            assert len(photos) == 1
            assert len(docs) == 2
        finally:
            store.close()

    async def test_flood_wait_injection(self, tmp_path: Path):
        cfg = _fast_config(
            network=TestNetworkConfig(simulate_flood_wait_every_n_chunks=2, simulate_flood_wait_seconds=3)
        )
        store = MockTelegramStore(tmp_path / "mock_tg", cfg)
        client = MockTelegramClient(store, cfg)
        try:
            await client.send_file(MAIN_STORAGE_GROUP_ID, b"chunk1", force_document=True)
            with pytest.raises(FloodWaitError) as exc_info:
                await client.send_file(MAIN_STORAGE_GROUP_ID, b"chunk2", force_document=True)
            assert exc_info.value.seconds == 3
        finally:
            store.close()
