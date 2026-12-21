"""Phase 2 integration tests: ForwardIngestService, ref-counted Trash deletion, direct download/stream, TG proxy, Share v2, and TelegramBrowserService."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from PySide6.QtCore import QUrl
from telethon import errors as telethon_errors

from core_app.application.file_system.trash_service import TrashService
from core_app.application.ingest import ForwardIngestService, TelegramBrowserService
from core_app.application.preview.buffer import StreamBuffer
from core_app.application.preview.video.player import VideoStreamer
from core_app.application.share.share_service import ShareService
from core_app.application.transfer.strategies.download_strategy import DownloadStrategy
from core_app.core import share_crypto
from core_app.core.errors import ErrorCode
from core_app.core.shared_state import SharedState
from core_app.infrastructure.database.forward_db import ForwardRepository
from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository
from core_app.infrastructure.database.main_db.repositories.folder_repository import FolderRepository
from core_app.infrastructure.database.main_db.repositories.trash_repository import TrashRepository
from core_app.infrastructure.database.transfer_db.queue_repository import QueueRepository
from core_app.infrastructure.telegram.share_metadata_manager import ShareMetadataManager
from core_app.presentation.native_ui.windows.main_window import LocalMediaRequestInterceptor


def _make_tg_video_msg(
    msg_id: int, doc_id: int = 1001, size: int = 1024, name: str = "clip.mp4", noforwards: bool = False
):
    file_obj = SimpleNamespace(
        name=name,
        mime_type="video/mp4",
        size=size,
        duration=15.0,
        width=1280,
        height=720,
        ext=".mp4",
    )
    doc = SimpleNamespace(id=doc_id, dc_id=5, size=size, mime_type="video/mp4")
    return SimpleNamespace(
        id=msg_id,
        file=file_obj,
        document=doc,
        video=doc,
        audio=None,
        voice=None,
        photo=None,
        media=doc,
        noforwards=noforwards,
        message=f"caption {msg_id}",
        date=1700000000.0 + msg_id,
        chat=SimpleNamespace(id=-100500, noforwards=noforwards),
    )


class TestForwardIngestAndRefCountedTrash:
    @pytest.mark.asyncio
    async def test_forward_ingest_dedup_rotation_and_noforwards_fallback(self, in_memory_db):
        main_db = in_memory_db.main_db
        fwd_db = in_memory_db.forward_db
        state = SharedState()
        state.api_id = 12345
        state.group_id = -100111
        state.active_group_index = 1
        state.group_id_map = {1: -100111}

        root_id = (
            main_db._get_conn()
            .execute("SELECT id FROM folders WHERE parent_id IS NULL AND name = 'TDrive'")
            .fetchone()["id"]
        )
        sub_id = FolderRepository(main_db).add_folder(root_id, "Inbox")

        created_channels = []
        next_chan_raw_id = [990001]
        next_fwd_msg_id = [500]

        async def fake_rpc(req):
            if type(req).__name__ == "CreateChannelRequest":
                rid = next_chan_raw_id[0]
                next_chan_raw_id[0] += 1
                created_channels.append(req.title)
                return SimpleNamespace(chats=[SimpleNamespace(id=rid)])
            return SimpleNamespace()

        src_msg_1 = _make_tg_video_msg(10, doc_id=7001, size=2048, name="movie.mp4")
        src_msg_2 = _make_tg_video_msg(11, doc_id=7001, size=2048, name="movie_dup.mp4")
        src_msg_3 = _make_tg_video_msg(12, doc_id=7002, size=4096, name="second.mp4")
        src_msg_restricted = _make_tg_video_msg(13, doc_id=7003, size=1024, name="secret.mp4", noforwards=True)

        msg_lookup = {10: src_msg_1, 11: src_msg_2, 12: src_msg_3, 13: src_msg_restricted}

        client = MagicMock()
        client.is_connected = MagicMock(return_value=True)
        client.side_effect = fake_rpc
        client.get_messages = AsyncMock(side_effect=lambda chat_id, ids=None: msg_lookup.get(ids))

        async def fake_forward(to_peer, msgs, from_peer=None, drop_author=True, silent=True):
            mid = next_fwd_msg_id[0]
            next_fwd_msg_id[0] += 1
            return [SimpleNamespace(id=mid)] if isinstance(msgs, list) else SimpleNamespace(id=mid)

        client.forward_messages = AsyncMock(side_effect=fake_forward)
        state.client = client

        # Rotation limit = 1 so second unique forward creates channel #2.
        svc = ForwardIngestService(state, main_db=main_db, forward_db=fwd_db, rotation_limit=1)

        res1 = await svc.ingest_telegram_message(client, -100500, 10, root_id)
        assert res1["success"] is True
        assert res1["deduplicated"] is False
        assert client.forward_messages.call_count == 1

        # Second message with same tg_file_unique_id deduplicates without extra forward RPC
        res2 = await svc.ingest_telegram_message(client, -100500, 11, sub_id)
        assert res2["success"] is True
        assert res2["deduplicated"] is True
        assert res2["forward_key"] == res1["forward_key"]
        assert client.forward_messages.call_count == 1

        # Folder listing exposes forward_key for the lightweight UI badge
        root_listing = FolderRepository(main_db).get_folder_contents(root_id)
        assert any(f["id"] == res1["map_id"] and f["forward_key"] == res1["forward_key"] for f in root_listing["files"])

        # Third unique file triggers channel rotation because rotation_limit=1
        res3 = await svc.ingest_telegram_message(client, -100500, 12, root_id)
        assert res3["success"] is True
        assert len(created_channels) == 2
        assert created_channels == ["TDrive_Forward_Vault_12345_1", "TDrive_Forward_Vault_12345_2"]

        # Restricted message invokes fallback callback
        fallback_cb = AsyncMock(return_value={"success": True, "fallback_used": True})
        res4 = await svc.ingest_telegram_message(client, -100500, 13, root_id, fallback_encrypt_cb=fallback_cb)
        assert res4 == {"success": True, "fallback_used": True}
        fallback_cb.assert_awaited_once()

        # ChatForwardsRestrictedError on forward_messages also triggers fallback
        src_msg_err = _make_tg_video_msg(14, doc_id=7004, size=1024, name="err.mp4", noforwards=False)
        msg_lookup[14] = src_msg_err
        client.forward_messages = AsyncMock(side_effect=telethon_errors.ChatForwardsRestrictedError(request=None))
        res5 = await svc.ingest_telegram_message(client, -100500, 14, root_id, fallback_encrypt_cb=fallback_cb)
        assert res5 == {"success": True, "fallback_used": True}

    @pytest.mark.asyncio
    async def test_ref_counted_permanent_deletion_preserves_shared_forward_until_last_ref(self, in_memory_db):
        main_db = in_memory_db.main_db
        fwd_db = in_memory_db.forward_db
        fwd_repo = ForwardRepository(fwd_db)
        file_repo = FileRepository(main_db)
        folder_repo = FolderRepository(main_db)

        root_id = (
            main_db._get_conn()
            .execute("SELECT id FROM folders WHERE parent_id IS NULL AND name = 'TDrive'")
            .fetchone()["id"]
        )
        sub_id = folder_repo.add_folder(root_id, "Sub")

        ch_idx = fwd_repo.register_channel(-1009901, "TDrive_Forward_Vault_1_1")
        fwd_key = fwd_repo.add_forwarded_media(
            channel_index=ch_idx,
            forward_msg_id=880,
            src_chat_id=-100500,
            src_msg_id=20,
            media_type="video",
            file_size=1000,
            tg_file_unique_id="ref_uid_1",
        )

        # Two separate files rows pointing to the same forward_key
        _f1, map1 = file_repo.add_file(
            root_id, "copy1.mp4", 100.0, file_hash="1" * 64, size=1000.0, forward_key=fwd_key
        )
        _f2, map2 = file_repo.add_file(sub_id, "copy2.mp4", 100.0, file_hash="2" * 64, size=1000.0, forward_key=fwd_key)

        state = SharedState()
        state.api_id = 1
        state.group_id = -100111
        state.client = MagicMock(is_connected=MagicMock(return_value=True))
        state.client.delete_messages = AsyncMock()
        state.metadata_manager = MagicMock()
        state.metadata_manager.handle_deletion = AsyncMock()

        trash_svc = TrashService(state, MagicMock(), AsyncMock())

        # Delete first copy -> forward_key is still referenced by copy2.mp4, so forward message MUST remain
        res1 = await trash_svc.delete_items_permanently([{"id": map1, "type": "file"}])
        assert res1["success"] is True
        assert fwd_repo.get_media_by_key(fwd_key) is not None
        state.client.delete_messages.assert_not_called()

        # Delete folder containing second copy -> last ref removed, so forward message & forward_db row MUST be purged
        res2 = await trash_svc.delete_items_permanently([{"id": sub_id, "type": "folder"}])
        assert res2["success"] is True
        assert fwd_repo.get_media_by_key(fwd_key) is None
        state.client.delete_messages.assert_awaited_once_with(-1009901, [880])


class TestForwardedDownloadStreamAndProxy:
    @pytest.mark.asyncio
    async def test_download_strategy_and_stream_buffer_handle_forwarded_files(self, in_memory_db, tmp_path):
        main_db = in_memory_db.main_db
        fwd_db = in_memory_db.forward_db
        tdb = in_memory_db.transfer_db
        fwd_repo = ForwardRepository(fwd_db)
        file_repo = FileRepository(main_db)

        root_id = (
            main_db._get_conn()
            .execute("SELECT id FROM folders WHERE parent_id IS NULL AND name = 'TDrive'")
            .fetchone()["id"]
        )
        payload = b"0123456789ABCDEF" * 64  # 1024 bytes

        ch_idx = fwd_repo.register_channel(-1009905, "TDrive_Forward_Vault_1_1")
        fwd_key = fwd_repo.add_forwarded_media(
            channel_index=ch_idx,
            forward_msg_id=404,
            src_chat_id=-100500,
            src_msg_id=9,
            media_type="video",
            file_size=len(payload),
            tg_file_unique_id="dl_uid_1",
        )
        file_id, map_id = file_repo.add_file(
            root_id, "forwarded.mp4", 100.0, file_hash="3" * 64, size=float(len(payload)), forward_key=fwd_key
        )

        msg_obj = _make_tg_video_msg(404, doc_id=9001, size=len(payload), name="forwarded.mp4")

        async def fake_iter_download(media, offset=0, request_size=65536):
            pos = int(offset)
            while pos < len(payload):
                yield payload[pos : pos + 256]
                pos += 256

        client = MagicMock()
        client.is_connected = MagicMock(return_value=True)
        client.get_messages = AsyncMock(return_value=msg_obj)
        client.iter_download = MagicMock(side_effect=fake_iter_download)

        state = SharedState()
        state.api_id = 1
        state.group_id = -100111
        state.client = client

        # 1. StreamBuffer reads byte range directly from forward channel
        buf = StreamBuffer(state)
        sliced = await buf.read(file_id, 10, 20, len(payload), "3" * 64, forward_key=fwd_key)
        assert sliced == payload[10:30]

        # 2. DownloadStrategy downloads chunk-less forwarded file without calling metadata_manager.get_file_chunks
        queue_repo = QueueRepository(tdb)
        controller = MagicMock()
        controller.queue_repo = queue_repo
        controller.add_download_task_async = AsyncMock()
        controller.mark_sub_task_completed_async = AsyncMock()
        controller.mark_sub_task_failed_async = AsyncMock()
        controller.mark_failed_async = AsyncMock()
        controller.update_transferred_bytes = AsyncMock()

        mm = MagicMock()
        mm.get_file_chunks = AsyncMock(side_effect=AssertionError("Should not look up encrypted chunks"))

        ctx = SimpleNamespace(
            shared_state=state,
            file_repo=file_repo,
            folder_repo=FolderRepository(main_db),
            metadata_manager=mm,
            controller=controller,
            watcher=MagicMock(),
            _semaphore=asyncio.Semaphore(2),
            _active_sub_tasks={"dl_1": set()},
            _cancelled_task_ids=set(),
        )
        queue_repo.create_main_task(
            {
                "task_id": "dl_1",
                "type": "download",
                "is_folder": False,
                "status": "queued",
                "total_size": len(payload),
                "created_at": 1.0,
                "updated_at": 1.0,
                "local_path": str(tmp_path / "forwarded.mp4"),
                "remote_id": map_id,
            }
        )
        ds = DownloadStrategy(ctx)
        await ds.download_items(
            [{"task_id": "dl_1", "db_id": map_id, "type": "file", "name": "forwarded.mp4"}],
            str(tmp_path),
            MagicMock(),
        )
        assert (tmp_path / "forwarded.mp4").read_bytes() == payload

    @pytest.mark.asyncio
    async def test_video_streamer_tg_thumb_and_tg_preview_and_interceptor_allowlist(self, in_memory_db):
        payload = b"ABCDEFGHIJKLMNOPQRSTUVWXYZ012345" * 16  # 512 bytes
        thumb_bytes = b"\xff\xd8\xff\xe0JPEGDATA"
        msg_obj = _make_tg_video_msg(55, doc_id=9555, size=len(payload), name="preview.mp4")

        async def fake_iter_download(media, offset=0, request_size=65536):
            pos = int(offset)
            while pos < len(payload):
                yield payload[pos : pos + 128]
                pos += 128

        client = MagicMock()
        client.is_connected = MagicMock(return_value=True)
        client.get_messages = AsyncMock(return_value=msg_obj)
        client.download_media = AsyncMock(return_value=thumb_bytes)
        client.iter_download = MagicMock(side_effect=fake_iter_download)

        state = SharedState()
        state.client = client
        buf = StreamBuffer(state)
        streamer = VideoStreamer(buf, in_memory_db.main_db)

        await streamer.start()
        try:
            service_stub = SimpleNamespace(video_player=streamer)
            interceptor = LocalMediaRequestInterceptor(service_stub)
            assert interceptor.is_url_allowed(QUrl(streamer.get_tg_thumb_url(-100500, 55))) is True
            assert interceptor.is_url_allowed(QUrl(streamer.get_tg_preview_url(-100500, 55))) is True
            assert interceptor.is_url_allowed(QUrl(streamer.get_tg_avatar_url(-100500))) is True
            assert interceptor.is_url_allowed(QUrl(f"http://127.0.0.1:{streamer.port}/evil/path")) is False

            async with aiohttp.ClientSession() as session:
                # 403 on bad token
                async with session.get(f"http://127.0.0.1:{streamer.port}/tg_preview/-100500/55?token=bad") as resp:
                    assert resp.status == 403

                # Thumbnail fetch
                async with session.get(streamer.get_tg_thumb_url(-100500, 55)) as resp:
                    assert resp.status == 200
                    assert await resp.read() == thumb_bytes

                # Range 206 stream
                async with session.get(
                    streamer.get_tg_preview_url(-100500, 55),
                    headers={"Range": "bytes=10-49"},
                ) as resp:
                    assert resp.status == 206
                    assert resp.headers["Content-Range"] == f"bytes 10-49/{len(payload)}"
                    assert await resp.read() == payload[10:50]
        finally:
            await streamer.stop()


class TestSharePackageV2AndTelegramBrowser:
    @pytest.mark.asyncio
    async def test_share_package_v2_roundtrip_and_unsupported_version_rejection(self, in_memory_db):
        main_db = in_memory_db.main_db
        share_db = in_memory_db.share_db
        fwd_db = in_memory_db.forward_db
        fwd_repo = ForwardRepository(fwd_db)
        file_repo = FileRepository(main_db)

        root_id = (
            main_db._get_conn()
            .execute("SELECT id FROM folders WHERE parent_id IS NULL AND name = 'TDrive'")
            .fetchone()["id"]
        )
        ch_idx = fwd_repo.register_channel(-1009910, "TDrive_Forward_Vault_1_1")
        fwd_key = fwd_repo.add_forwarded_media(
            channel_index=ch_idx,
            forward_msg_id=777,
            src_chat_id=-100500,
            src_msg_id=88,
            media_type="video",
            file_size=2048,
            tg_file_unique_id="share_v2_uid",
        )
        _fid, map_id = file_repo.add_file(
            root_id, "shared_fwd.mp4", 100.0, file_hash="4" * 64, size=2048.0, forward_key=fwd_key
        )

        relay_storage: dict[int, bytes] = {}
        next_relay_id = [300]

        client = MagicMock()
        client.is_connected = MagicMock(return_value=True)
        client.get_me = AsyncMock(return_value=SimpleNamespace(first_name="Alice", last_name=""))
        client.download_profile_photo = AsyncMock(return_value=None)
        client.get_dialogs = AsyncMock(return_value=[])
        client.delete_messages = AsyncMock()

        async def fake_forward_messages(to_peer, msgs, from_peer=None, drop_author=True, silent=True):
            mid = next_relay_id[0]
            next_relay_id[0] += 1
            return [SimpleNamespace(id=mid)] if isinstance(msgs, list) else SimpleNamespace(id=mid)

        client.forward_messages = AsyncMock(side_effect=fake_forward_messages)

        async def fake_send_file(peer, file=None, force_document=True):
            mid = next_relay_id[0]
            next_relay_id[0] += 1
            relay_storage[mid] = file.read()
            return SimpleNamespace(id=mid)

        client.send_file = AsyncMock(side_effect=fake_send_file)

        def fake_get_messages(peer, ids=None):
            if isinstance(ids, list):
                out = []
                for mid in ids:
                    blob = relay_storage.get(mid, b"")
                    m = MagicMock(id=mid)
                    m.download_media = AsyncMock(return_value=blob)
                    out.append(m)
                return out
            return MagicMock(id=ids)

        client.get_messages = AsyncMock(side_effect=fake_get_messages)

        state = SharedState()
        state.api_id = 1
        state.group_id = -100111
        state.relay_channel_id = -100888
        state.relay_invite_hash = "INVITEHASH12345"
        state.client = client
        state.metadata_manager = MagicMock()

        share_svc = ShareService(
            state,
            main_db,
            share_db,
            ShareMetadataManager(share_db, state),
            MagicMock(),
        )
        created = await share_svc.create_share([{"id": map_id, "type": "file"}])
        assert created["success"] is True
        share_link = created["share"]["share_token"]

        # Verify encrypted payload has v == 2
        parsed = share_crypto.decode_share_link(share_link)
        pkg_dict = share_crypto.decrypt_share_package(relay_storage[parsed["pkg_msg_id"]], parsed["pkg_key"])
        assert pkg_dict["v"] == 2
        assert pkg_dict["files"]["4" * 64]["is_forwarded_native"] is True

        # Reject future package version >= 99 cleanly
        future_pkg = dict(pkg_dict, v=99)
        future_blob = share_crypto.encrypt_share_package(future_pkg, parsed["pkg_key"])
        relay_storage[999] = future_blob
        bad_link = share_crypto.encode_share_link("OTHERHASH999", 999, parsed["pkg_key_b64"])
        share_svc._resolve_relay_peer = AsyncMock(return_value=(-100888, False))
        rejected = await share_svc.preview_share(bad_link)
        assert rejected["success"] is False
        assert rejected["error_code"] == ErrorCode.SHARE_UNSUPPORTED_VERSION

        # Simulate recipient import: wipe main_db & forward_db records and import the v2 package
        main_db._get_conn().execute("DELETE FROM file_folder_map WHERE id = ?", (map_id,))
        main_db._get_conn().execute("DELETE FROM files WHERE hash = ?", ("4" * 64,))
        fwd_db.reset_in_memory_db()
        client.side_effect = AsyncMock(return_value=SimpleNamespace(chats=[SimpleNamespace(id=777001)]))

        imported = await share_svc.import_share(share_link)
        assert imported["success"] is True
        assert imported["file_count"] == 1
        rec_fid = file_repo.find_file_by_hash("4" * 64)
        assert rec_fid is not None
        fwd_row = (
            main_db._get_conn().execute("SELECT forward_key, map_msg_id FROM files WHERE id = ?", (rec_fid,)).fetchone()
        )
        assert fwd_row["forward_key"] is not None
        assert fwd_row["map_msg_id"] is None

    @pytest.mark.asyncio
    async def test_telegram_browser_hides_internal_channels_parses_links_and_resolves_source(self, in_memory_db):
        main_db = in_memory_db.main_db
        fwd_db = in_memory_db.forward_db
        ForwardRepository(fwd_db).register_channel(-1009991, "TDrive_Forward_Vault_1_1")
        ch_idx = 1
        fwd_key = ForwardRepository(fwd_db).add_forwarded_media(
            channel_index=ch_idx,
            forward_msg_id=120,
            src_chat_id=-100555,
            src_msg_id=77,
            media_type="video",
            file_size=512,
        )
        root_id = (
            main_db._get_conn()
            .execute("SELECT id FROM folders WHERE parent_id IS NULL AND name = 'TDrive'")
            .fetchone()["id"]
        )
        _fid, map_id = FileRepository(main_db).add_file(
            root_id, "jump.mp4", 100.0, file_hash="5" * 64, size=512.0, forward_key=fwd_key
        )

        state = SharedState()
        state.group_id = -100111
        state.relay_channel_id = -100888
        state.group_id_map = {1: -100111}

        dialogs = [
            SimpleNamespace(
                id=-100111, name="TDrive Storage", is_channel=True, is_group=True, entity=SimpleNamespace()
            ),
            SimpleNamespace(
                id=-100888, name="TDrive_Share_Relay", is_channel=True, is_group=False, entity=SimpleNamespace()
            ),
            SimpleNamespace(
                id=-1009991, name="TDrive_Forward_Vault_1_1", is_channel=True, is_group=False, entity=SimpleNamespace()
            ),
            SimpleNamespace(
                id=-100555,
                name="Public Media",
                is_channel=True,
                is_group=False,
                unread_count=2,
                entity=SimpleNamespace(username="pubmedia", forum=False, noforwards=False),
            ),
            SimpleNamespace(
                id=-100666,
                name="Forum Group",
                is_channel=True,
                is_group=True,
                unread_count=0,
                entity=SimpleNamespace(forum=True, noforwards=False),
            ),
        ]
        client = MagicMock()
        client.iter_dialogs = MagicMock(return_value=dialogs)

        svc = TelegramBrowserService(state, main_db=main_db, forward_db=fwd_db)
        visible = await svc.list_dialogs(client)
        assert [d["id"] for d in visible] == [-100555, -100666]
        assert visible[1]["is_forum"] is True

        assert svc.resolve_tg_link("https://t.me/c/123456/99") == {
            "chat_id": -100123456,
            "username": None,
            "topic_id": None,
            "msg_id": 99,
        }
        assert svc.resolve_tg_link("https://t.me/c/123456/5/99") == {
            "chat_id": -100123456,
            "username": None,
            "topic_id": 5,
            "msg_id": 99,
        }
        assert svc.resolve_tg_link("https://t.me/pubmedia/42") == {
            "chat_id": None,
            "username": "pubmedia",
            "topic_id": None,
            "msg_id": 42,
        }
        assert svc.resolve_tg_link("https://t.me/pubforum/15/42") == {
            "chat_id": None,
            "username": "pubforum",
            "topic_id": 15,
            "msg_id": 42,
        }
        assert svc.resolve_tg_link("https://t.me/s/pubmedia/42") == {
            "chat_id": None,
            "username": "pubmedia",
            "topic_id": None,
            "msg_id": 42,
        }
        assert svc.resolve_tg_link("tg://resolve?domain=pubmedia&post=42") == {
            "chat_id": None,
            "username": "pubmedia",
            "topic_id": None,
            "msg_id": 42,
        }

        src = svc.get_original_source_for_file(map_id)
        assert src == {
            "forward_key": fwd_key,
            "src_chat_id": -100555,
            "src_msg_id": 77,
            "media_type": "video",
            "channel_index": 1,
        }

    @pytest.mark.asyncio
    async def test_empty_trash_cleans_orphan_forward_keys_and_reset_isolates_accounts(self, in_memory_db):
        main_db = in_memory_db.main_db
        fwd_db = in_memory_db.forward_db
        fwd_repo = ForwardRepository(fwd_db)
        file_repo = FileRepository(main_db)
        TrashRepository(main_db)

        fwd_repo.register_channel(-1007771, "TDrive_Forward_Vault_1_1")
        fwd_key = fwd_repo.add_forwarded_media(
            channel_index=1,
            forward_msg_id=888,
            src_chat_id=-100333,
            src_msg_id=99,
            tg_file_unique_id="uniq_empty_trash",
            media_type="video",
            file_size=4096,
        )
        root_id = (
            main_db._get_conn()
            .execute("SELECT id FROM folders WHERE parent_id IS NULL AND name = 'TDrive'")
            .fetchone()["id"]
        )
        fid, map_id = file_repo.add_file(
            root_id, "trash_fwd.mp4", 100.0, file_hash="9" * 64, size=4096.0, forward_key=fwd_key
        )

        mock_client = MagicMock(is_connected=MagicMock(return_value=True))
        mock_client.delete_messages = AsyncMock()
        state = SharedState()
        state.api_id = 1
        state.group_id = -100111
        state.client = mock_client
        state.metadata_manager = MagicMock()
        state.metadata_manager.handle_deletion = AsyncMock()
        ts = TrashService(state, MagicMock(), AsyncMock())

        del_res = await ts.delete_items([{"id": map_id, "type": "file"}])
        assert del_res["success"] is True

        res = await ts.empty_trash()
        assert res["success"] is True
        assert fwd_repo.get_media_by_key(fwd_key) is None
        mock_client.delete_messages.assert_awaited_once_with(-1007771, [888])

        # Re-populate a forward record and confirm reset_in_memory_db clears everything for account isolation
        ch2 = fwd_repo.register_channel(-1007772, "TDrive_Forward_Vault_1_2")
        key2 = fwd_repo.add_forwarded_media(
            channel_index=ch2,
            forward_msg_id=999,
            src_chat_id=-100444,
            src_msg_id=101,
            tg_file_unique_id="uniq_isolation",
            media_type="document",
            file_size=1024,
        )
        assert fwd_repo.get_media_by_key(key2) is not None
        fwd_db.reset_in_memory_db()
        assert fwd_repo.get_media_by_key(key2) is None
        assert fwd_repo.get_channel_by_index(ch2) is None
