"""Tests for TDrive-to-TDrive encrypted sharing, deduplication, relay ops, and special folder rules."""

import asyncio
import base64
import io
import json
import os
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from PIL import Image
from telethon.tl.functions.channels import CreateChannelRequest, LeaveChannelRequest
from telethon.tl.functions.messages import (
    CheckChatInviteRequest,
    ExportChatInviteRequest,
    GetExportedChatInvitesRequest,
    ImportChatInviteRequest,
)

from core_app.application.auth.auth_service import AuthService
from core_app.application.file_system.thumbnail.manager import ThumbnailManager
from core_app.application.share.share_packager import build_import_folder_name, collect_selection_tree
from core_app.application.share.share_service import ShareService
from core_app.core import crypto_handler, share_crypto
from core_app.core.errors import ErrorCode
from core_app.core.shared_state import SharedState
from core_app.infrastructure.database.main_db.database import (
    DatabaseConnection,
    FOLDER_TYPE_SHARED_IMPORT,
    FOLDER_TYPE_SHARED_ROOT,
    SHARED_ROOT_INTERNAL_NAME,
)
from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository
from core_app.infrastructure.database.main_db.repositories.folder_repository import FolderRepository
from core_app.infrastructure.database.share_db.share_database import ShareDatabaseConnection
from core_app.infrastructure.database.share_db.share_repository import ShareRepository
from core_app.infrastructure.telegram import telegram_comms
from core_app.infrastructure.telegram.metadata_manager import MetadataManager
from core_app.infrastructure.telegram.share_metadata_manager import ShareMetadataManager


def _make_sample_jpeg_bytes() -> bytes:
    img = Image.new("RGB", (96, 64), color=(37, 99, 235))
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


def test_share_crypto_roundtrip_and_tamper_rejection():
    pkg_key, pkg_key_b64 = share_crypto.generate_package_key()
    assert len(pkg_key) == 16

    sample_pkg = {
        "v": 1,
        "sharer": {"name": "Alice", "avatar_b64": None},
        "root_items": [{"type": "file", "name": "demo.txt", "hash": "abc", "size": 42}],
        "files": {"abc": {"size": 42, "chunks": [[1, 101, "ph"]], "meta": {"fmt": "TXT"}}},
    }
    encrypted_pkg = share_crypto.encrypt_share_package(sample_pkg, pkg_key)
    decrypted_pkg = share_crypto.decrypt_share_package(encrypted_pkg, pkg_key)
    assert decrypted_pkg == sample_pkg

    wrong_key, _ = share_crypto.generate_package_key()
    with pytest.raises(ValueError):
        share_crypto.decrypt_share_package(encrypted_pkg, wrong_key)

    # Canonical 16-char Telegram base64url invite hash -> compact binary packing (~63 chars)
    link = share_crypto.encode_share_link("https://t.me/+AbCdEfGhIjKlMnOp", 9988, pkg_key_b64)
    assert link.startswith(share_crypto.SHARE_LINK_PREFIX)
    assert len(link) <= 68
    parsed = share_crypto.decode_share_link(link)
    assert parsed["invite_hash"] == "AbCdEfGhIjKlMnOp"
    assert parsed["pkg_msg_id"] == 9988
    assert parsed["pkg_key"] == pkg_key

    # Non-canonical base64 length invite hash -> lossless ASCII fallback roundtrip
    fallback_link = share_crypto.encode_share_link("https://t.me/+AbCdEf123", 1234567, pkg_key_b64)
    assert fallback_link.startswith(share_crypto.SHARE_LINK_PREFIX)
    parsed_fallback = share_crypto.decode_share_link(fallback_link)
    assert parsed_fallback["invite_hash"] == "AbCdEf123"
    assert parsed_fallback["pkg_msg_id"] == 1234567
    assert parsed_fallback["pkg_key"] == pkg_key

    with pytest.raises(ValueError):
        share_crypto.decode_share_link("https://example.com/bad")
    with pytest.raises(ValueError):
        share_crypto.decode_share_link("tdrive://share/legacy_format")
    with pytest.raises(ValueError):
        share_crypto.decode_share_link(link[:-1] + ("A" if link[-1] != "A" else "B"))


def test_main_db_seeds_shared_root_and_excludes_from_search(in_memory_db):
    folder_repo = FolderRepository(in_memory_db.main_db)
    file_repo = FileRepository(in_memory_db.main_db)

    shared_root_id = folder_repo.get_shared_root_id()
    assert shared_root_id > 0

    with in_memory_db.main_db.locked_connection() as conn:
        row = conn.execute("SELECT name, folder_type FROM folders WHERE id = ?", (shared_root_id,)).fetchone()
    assert row["name"] == SHARED_ROOT_INTERNAL_NAME
    assert row["folder_type"] == FOLDER_TYPE_SHARED_ROOT

    results = []
    file_repo.search_db_items("__TDRIVE", 1, lambda batch: results.append(batch))
    found_folders = [f for b in results for f in b.get("folders", [])]
    assert not any(f["id"] == shared_root_id for f in found_folders)


def test_share_repository_refcount_and_orphan_collection(in_memory_db):
    repo = ShareRepository(in_memory_db.share_db)

    repo.upsert_relay_file(
        "hash_shared", 100, [[1, 501, "p1"], [2, 502, "p2"]], relay_preview_msg_id=503, preview_hash="ph1"
    )
    repo.upsert_relay_file("hash_only_1", 200, [[1, 601, "p3"]], relay_preview_msg_id=None, preview_hash=None)

    s1 = repo.create_share_record(
        share_token="tdrive://s/tok1",
        title="Share 1",
        pkg_msg_id=700,
        relay_channel_id=-100999,
        item_count=2,
        folder_count=0,
        file_count=2,
        total_size=300,
        structure_preview=[],
        file_hashes=["hash_shared", "hash_only_1"],
    )
    s2 = repo.create_share_record(
        share_token="tdrive://s/tok2",
        title="Share 2",
        pkg_msg_id=701,
        relay_channel_id=-100999,
        item_count=1,
        folder_count=0,
        file_count=1,
        total_size=100,
        structure_preview=[],
        file_hashes=["hash_shared"],
    )

    assert len(repo.list_shares()) == 2
    cleanup1 = repo.delete_share_and_collect_orphans(s1["id"])
    assert cleanup1["pkg_msg_id"] == 700
    assert cleanup1["orphan_msg_ids"] == [601]
    assert set(cleanup1["all_msg_ids_to_delete"]) == {700, 601}
    assert "hash_shared" in repo.get_relay_files_by_hashes(["hash_shared"])
    assert "hash_only_1" not in repo.get_relay_files_by_hashes(["hash_only_1"])

    cleanup2 = repo.delete_share_and_collect_orphans(s2["id"])
    assert cleanup2["pkg_msg_id"] == 701
    assert set(cleanup2["orphan_msg_ids"]) == {501, 502, 503}


def test_share_metadata_manager_snapshot_roundtrip(in_memory_db):
    async def _run():
        repo = ShareRepository(in_memory_db.share_db)
        repo.upsert_relay_file("h1", 50, [[1, 10, "p"]])
        repo.create_share_record("tdrive://s/snap", "Snap", 99, -10011, 1, 0, 1, 50, [], ["h1"])

        stored_blobs = []
        mock_client = MagicMock()
        mock_client.is_connected = MagicMock(return_value=True)

        async def _send_file(gid, file, caption=""):
            stored_blobs.append(file.read())
            return SimpleNamespace(id=888, text=caption)

        mock_client.send_file = AsyncMock(side_effect=_send_file)
        mock_client.get_messages = AsyncMock(return_value=[])
        mock_client.delete_messages = AsyncMock(return_value=True)

        ss = SharedState()
        ss.client = mock_client
        ss.api_id = 123456
        ss.group_id = -100123
        ss.is_logged_in = True

        mgr = ShareMetadataManager(in_memory_db.share_db, ss)
        ok = await mgr.sync_db_to_cloud(mock_client, -100123, 123456)
        assert ok is True
        assert len(stored_blobs) == 1

        in_memory_db.share_db.reset_in_memory_db()
        assert repo.list_shares() == []

        snap_msg = MagicMock()
        snap_msg.id = 888
        snap_msg.text = "#tdrive_share_db_snapshot"
        snap_msg.date = 1700000000.0
        snap_msg.download_media = AsyncMock(return_value=stored_blobs[0])

        async def _iter_msgs(*args, **kwargs):
            yield snap_msg

        mock_client.iter_messages = MagicMock(side_effect=_iter_msgs)
        restored = await mgr.initialize_db(mock_client, group_id=[-100123], api_id=123456)
        assert restored is True
        shares = repo.list_shares()
        assert len(shares) == 1
        assert shares[0]["share_token"] == "tdrive://s/snap"

    asyncio.run(_run())


def test_telegram_comms_relay_channel_and_batch_forwarding():
    async def _run():
        client = MagicMock()
        client.get_dialogs = AsyncMock(return_value=[])
        client.get_input_entity = AsyncMock(side_effect=lambda x: x)

        async def _rpc(req):
            if isinstance(req, CreateChannelRequest):
                assert req.broadcast is True
                assert req.megagroup is False
                return SimpleNamespace(chats=[SimpleNamespace(id=555666)])
            if isinstance(req, GetExportedChatInvitesRequest):
                return SimpleNamespace(invites=[])
            if isinstance(req, ExportChatInviteRequest):
                return SimpleNamespace(link="https://t.me/+RelayHash777")
            if isinstance(req, CheckChatInviteRequest):
                return SimpleNamespace(title="TDrive_Share")
            if isinstance(req, ImportChatInviteRequest):
                return SimpleNamespace(chats=[SimpleNamespace(id=555666)])
            if isinstance(req, LeaveChannelRequest):
                return True
            return SimpleNamespace()

        cc = AsyncMock(side_effect=_rpc)
        cc.get_dialogs = AsyncMock(return_value=[])
        cc.get_input_entity = AsyncMock(side_effect=lambda x: x)
        cc.get_entity = AsyncMock(return_value=SimpleNamespace(ttl_period=0))

        next_id = [1000]

        async def _fwd(to_peer, msgs, from_peer=None, drop_author=False, silent=False):
            assert drop_author is True
            out = []
            for _ in msgs:
                next_id[0] += 1
                out.append(SimpleNamespace(id=next_id[0]))
            return out

        cc.forward_messages = AsyncMock(side_effect=_fwd)

        ss = SharedState()
        ss.client = cc
        relay_id = await telegram_comms.get_or_create_relay_channel(ss)
        assert relay_id == -100555666

        link, inv_hash = await telegram_comms.get_or_export_channel_invite(cc, relay_id)
        assert inv_hash == "RelayHash777"

        fwd_ids = await telegram_comms.forward_messages_batched(cc, -1001, relay_id, list(range(1, 206)))
        assert len(fwd_ids) == 205
        assert cc.forward_messages.await_count == 3

        ch, joined = await telegram_comms.join_relay_channel(cc, inv_hash)
        assert joined is True
        await telegram_comms.leave_relay_channel(cc, ch)

    asyncio.run(_run())


def test_share_service_end_to_end_create_dedup_import_and_delete(in_memory_db, tmp_path):
    async def _run():
        # --- Sender Setup ---
        main_db = in_memory_db.main_db
        share_db = in_memory_db.share_db
        folder_repo = FolderRepository(main_db)
        file_repo = FileRepository(main_db)

        sender_state = SharedState()
        sender_state.api_id = 111111
        sender_state.group_id = -1001000
        sender_state.group_id_map = {1: -1001000}
        sender_state.active_group_index = 1
        sender_state.relay_channel_id = -1008888
        sender_state.relay_invite_hash = "SenderRelayHash"
        sender_state.is_logged_in = True

        # Shared mock Telegram message store across sender & receiver
        tg_messages = {}
        msg_seq = [100]

        def _alloc_msg(peer_id, content=None, media_bytes=None, text=None):
            msg_seq[0] += 1
            mid = msg_seq[0]
            msg_obj = MagicMock()
            msg_obj.id = mid
            msg_obj.text = text
            msg_obj.media_bytes = media_bytes
            msg_obj.content = content
            msg_obj.download_media = AsyncMock(return_value=media_bytes)
            tg_messages[(peer_id, mid)] = msg_obj
            return msg_obj

        def _make_tg_client(user_name: str, avatar_bytes: bytes | None, own_relay_id: int):
            class _FakeClient:
                def __init__(self):
                    self.left_channels = []
                    self.forward_calls = []
                    self.deleted_calls = []

                def is_connected(self):
                    return True

                async def get_me(self):
                    return SimpleNamespace(first_name=user_name, last_name="", username=user_name.lower())

                async def download_profile_photo(self, who, file=None):
                    return avatar_bytes

                async def send_message(self, peer_id, text):
                    return _alloc_msg(peer_id, text=text)

                async def send_file(self, peer_id, file=None, caption="", force_document=False):
                    data = file.read() if hasattr(file, "read") else bytes(file)
                    return _alloc_msg(peer_id, media_bytes=data, text=caption)

                async def get_messages(self, peer_id, ids=None, limit=None, search=None):
                    if ids is not None:
                        return [tg_messages.get((peer_id, mid)) for mid in ids]
                    return []

                async def forward_messages(self, to_peer, msgs, from_peer=None, drop_author=False, silent=False):
                    self.forward_calls.append((from_peer, to_peer, list(msgs)))
                    out = []
                    for mid in msgs:
                        src = tg_messages[(from_peer, mid)]
                        out.append(_alloc_msg(to_peer, content=src.content, media_bytes=src.media_bytes, text=src.text))
                    return out

                async def delete_messages(self, peer_id, msg_ids):
                    self.deleted_calls.append((peer_id, list(msg_ids)))
                    for mid in msg_ids:
                        tg_messages.pop((peer_id, mid), None)
                    return True

                async def __call__(self, req):
                    if isinstance(req, CheckChatInviteRequest):
                        if req.hash == "SenderRelayHash" and own_relay_id == -1008888:
                            return SimpleNamespace(chat=-1008888)
                        return SimpleNamespace(title="TDrive_Share")
                    if isinstance(req, ImportChatInviteRequest):
                        return SimpleNamespace(chats=[-1008888])
                    if isinstance(req, LeaveChannelRequest):
                        self.left_channels.append(req.channel)
                        return True
                    return SimpleNamespace()

            return _FakeClient()

        avatar_jpg = _make_sample_jpeg_bytes()
        sender_client = _make_tg_client("Alice", avatar_jpg, -1008888)
        sender_state.client = sender_client

        sender_meta = MetadataManager(main_db, sender_state)
        sender_state.metadata_manager = sender_meta
        sender_share_meta = ShareMetadataManager(share_db, sender_state)
        sender_thumb_mgr = ThumbnailManager(db_path=str(tmp_path / "sender_thumbs.db"))

        # Seed sender files & folders: FolderA -> sub_empty, photo.jpg; and root doc.txt
        root_id = 1
        folder_a = folder_repo.add_folder(root_id, "FolderA")
        folder_repo.add_folder(folder_a, "EmptySub")

        chunk_msg1 = _alloc_msg(-1001000, media_bytes=b"chunk_bytes_1")
        preview_msg1 = _alloc_msg(-1001000, media_bytes=b"preview_bytes_1")
        fid1, ui_id1 = file_repo.add_file(
            folder_a,
            "photo.jpg",
            1700000100.0,
            file_hash="hash_photo_1",
            size=1024,
            preview_msg_id=crypto_handler.hash_bytes and (1 << 32) | preview_msg1.id,
            preview_hash="prev_hash_1",
            has_thumb=True,
        )
        await sender_meta.process_file_transfer(
            sender_client,
            sender_state.api_id,
            folder_a,
            fid1,
            [[1, (1 << 32) | chunk_msg1.id, "part_hash_1"]],
            metadata={"res": "96x64"},
        )
        sender_thumb_mgr.save_thumbnails({fid1: avatar_jpg})

        chunk_msg2 = _alloc_msg(-1001000, media_bytes=b"chunk_bytes_2")
        fid2, ui_id2 = file_repo.add_file(
            root_id,
            "doc.txt",
            1700000200.0,
            file_hash="hash_doc_2",
            size=256,
            has_thumb=False,
        )
        await sender_meta.process_file_transfer(
            sender_client,
            sender_state.api_id,
            root_id,
            fid2,
            [[1, (1 << 32) | chunk_msg2.id, "part_hash_2"]],
            metadata={"w_cnt": "40"},
        )

        sender_share_svc = ShareService(sender_state, main_db, share_db, sender_share_meta, sender_thumb_mgr)

        # 1. Create first share (FolderA + doc.txt)
        res1 = await sender_share_svc.create_share(
            [
                {"id": folder_a, "type": "folder"},
                {"id": ui_id2, "type": "file"},
            ]
        )
        assert res1["success"] is True
        assert res1["dedup_count"] == 0
        assert res1["share"]["folder_count"] == 2  # FolderA + EmptySub
        assert res1["share"]["file_count"] == 2
        share_link_1 = res1["share"]["share_token"]

        # 2. Create second share containing only photo.jpg -> sender-side dedup must skip forwarding!
        fwd_count_before = len(sender_client.forward_calls)
        res2 = await sender_share_svc.create_share([{"id": ui_id1, "type": "file"}])
        assert res2["success"] is True
        assert res2["dedup_count"] == 1
        assert len(sender_client.forward_calls) == fwd_count_before

        # 3. Self-import check: must NOT leave own relay channel
        self_res = await sender_share_svc.import_share(share_link_1)
        assert self_res["success"] is True
        assert sender_client.left_channels == []

        # 4. Receiver import with pre-existing hash_doc_2 -> receiver-side dedup must skip forwarding hash_doc_2!
        DatabaseConnection._instance = None
        from core_app.infrastructure.database.main_db.database import DatabaseConnection as MainDBCls

        recv_db = MainDBCls(db_path=":memory:")
        recv_folder_repo = FolderRepository(recv_db)
        recv_file_repo = FileRepository(recv_db)
        recv_state = SharedState()
        recv_state.api_id = 222222
        recv_state.group_id = -1002000
        recv_state.group_id_map = {1: -1002000}
        recv_state.active_group_index = 1
        recv_state.relay_channel_id = -1009999
        recv_state.relay_invite_hash = "ReceiverRelayHash"
        recv_state.is_logged_in = True

        recv_client = _make_tg_client("Bob", None, -1009999)
        recv_state.client = recv_client
        recv_meta = MetadataManager(recv_db, recv_state)
        recv_state.metadata_manager = recv_meta
        recv_thumb_mgr = ThumbnailManager(db_path=str(tmp_path / "recv_thumbs.db"))

        # Pre-seed hash_doc_2 in receiver DB
        recv_existing_chunk = _alloc_msg(-1002000, media_bytes=b"recv_existing")
        rfid, _ = recv_file_repo.add_file(1, "existing_doc.txt", 1700000000.0, file_hash="hash_doc_2", size=256)
        await recv_meta.process_file_transfer(
            recv_client,
            recv_state.api_id,
            1,
            rfid,
            [[1, (1 << 32) | recv_existing_chunk.id, "part_hash_2"]],
            metadata={},
        )

        recv_share_svc = ShareService(recv_state, recv_db, share_db, sender_share_meta, recv_thumb_mgr)

        # Preview before import: returns sharer profile, dedup estimate, structure tree, and leaves relay channel
        prev_res = await recv_share_svc.preview_share(share_link_1)
        assert prev_res["success"] is True
        assert prev_res["sharer_name"] == "Alice"
        assert prev_res["sharer_avatar"] is not None
        assert prev_res["folder_count"] == 2
        assert prev_res["file_count"] == 2
        assert prev_res["unique_file_count"] == 2
        assert prev_res["dedup_count"] == 1
        assert prev_res["is_self_share"] is False
        assert prev_res["truncated"] is False
        assert [n["name"] for n in prev_res["structure_preview"]] == ["FolderA", "doc.txt"]
        assert -1008888 in recv_client.left_channels
        assert share_link_1 in recv_share_svc._preview_cache

        recv_client.left_channels.clear()
        imp_res = await recv_share_svc.import_share(share_link_1)
        assert imp_res["success"] is True
        assert imp_res["dedup_count"] == 1
        assert imp_res["sharer_name"] == "Alice"
        assert imp_res["sharer_avatar"] is not None
        assert imp_res["folder_count"] == 2
        assert imp_res["file_count"] == 2
        # Joined and then left sender relay channel (for missing chunk photo.jpg), and cleared preview cache
        assert -1008888 in recv_client.left_channels
        assert share_link_1 not in recv_share_svc._preview_cache

        # Verify special folder structure & icon_data on receiver
        shared_root_id = recv_folder_repo.get_shared_root_id()
        root_contents = recv_folder_repo.get_folder_contents(shared_root_id)
        assert len(root_contents["folders"]) == 1
        imp_folder = root_contents["folders"][0]
        assert imp_folder["folder_type"] == FOLDER_TYPE_SHARED_IMPORT
        assert imp_folder["icon_data"] == imp_res["sharer_avatar"]
        assert re.match(r"^\d{4}-\d{2}-\d{2} \d{2}-\d{2}-\d{2}-Alice$", imp_folder["name"])

        imp_contents = recv_folder_repo.get_folder_contents(imp_folder["id"])
        assert [f["name"] for f in imp_contents["folders"]] == ["FolderA"]
        assert [f["name"] for f in imp_contents["files"]] == ["doc.txt"]

        # Verify extended metadata & thumbnail were preserved on receiver for photo.jpg
        folder_a_recv = imp_contents["folders"][0]
        fa_contents = recv_folder_repo.get_folder_contents(folder_a_recv["id"])
        assert [f["name"] for f in fa_contents["folders"]] == ["EmptySub"]
        photo_map_id = fa_contents["files"][0]["id"]
        photo_details = recv_file_repo.get_file_details(photo_map_id)
        recv_map = await recv_meta.fetch_map_file(recv_client, recv_state.api_id, photo_details["map_msg_id"])
        assert recv_map[str(photo_details["file_id"])]["m"] == {"res": "96x64"}
        assert str(photo_details["file_id"]) in recv_thumb_mgr.get_thumbnails([photo_details["file_id"]])

        # 5. Delete share 2 -> deletes its pkg_msg_id only (photo.jpg is still referenced by share 1!)
        del2 = await sender_share_svc.delete_share(res2["share"]["id"])
        assert del2["success"] is True
        assert del2["deleted_messages"] == 1

        # 6. Importing deleted share 2 must fail with SHARE_PACKAGE_NOT_FOUND
        imp_deleted = await recv_share_svc.import_share(res2["share"]["share_token"])
        assert imp_deleted["success"] is False
        assert imp_deleted["error_code"] == ErrorCode.SHARE_PACKAGE_NOT_FOUND

        # Invalid link check
        imp_bad = await recv_share_svc.import_share("tdrive://s/invalid_token")
        assert imp_bad["success"] is False
        assert imp_bad["error_code"] == ErrorCode.SHARE_LINK_INVALID

        recv_thumb_mgr.close()
        sender_thumb_mgr.close()
        recv_db.sync_manager.stop()
        recv_db._connection.close()

    asyncio.run(_run())


def test_auth_initialize_drive_sets_up_relay_channel(in_memory_db):
    async def _run():
        ss = SharedState()
        ss.api_id = 55555
        ss.is_logged_in = True

        mock_client = MagicMock()
        mock_client.is_connected = MagicMock(return_value=True)
        mock_client.get_dialogs = AsyncMock(
            return_value=[
                SimpleNamespace(id=-1001, name="TDrive", is_group=True, is_channel=True),
                SimpleNamespace(id=-100777, name="TDrive_Share", is_group=False, is_channel=True),
            ]
        )
        mock_client.get_entity = AsyncMock(return_value=SimpleNamespace(ttl_period=0))
        mock_client.get_input_entity = AsyncMock(side_effect=lambda x: x)
        mock_client.get_messages = AsyncMock(return_value=SimpleNamespace(total=10))
        mock_client.iter_messages = MagicMock(return_value=[])

        async def _rpc(req):
            if isinstance(req, GetExportedChatInvitesRequest):
                return SimpleNamespace(
                    invites=[
                        SimpleNamespace(
                            link="https://t.me/+InitHash", revoked=False, expire_date=None, usage_limit=None
                        )
                    ]
                )
            return SimpleNamespace()

        ic = AsyncMock(side_effect=_rpc)
        ic.is_connected = MagicMock(return_value=True)
        ic.get_dialogs = AsyncMock(
            return_value=[
                SimpleNamespace(id=-1001, name="TDrive", is_group=True, is_channel=True),
                SimpleNamespace(id=-100777, name="TDrive_Share", is_group=False, is_channel=True),
            ]
        )
        ic.get_entity = AsyncMock(return_value=SimpleNamespace(ttl_period=0))
        ic.get_input_entity = AsyncMock(side_effect=lambda x: x)
        ic.get_messages = AsyncMock(return_value=SimpleNamespace(total=10))
        ic.iter_messages = MagicMock(return_value=[])
        ss.client = ic

        auth = AuthService(ss)
        res = await auth.initialize_drive()
        assert res["success"] is True
        assert ss.relay_channel_id == -100777
        assert ss.relay_invite_hash == "InitHash"
        assert ss.share_metadata_manager is not None

    asyncio.run(_run())


def test_i18n_and_frontend_share_contracts():
    root_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", ".."))
    with open(os.path.join(root_dir, "web", "locales", "zh-TW.json"), "r", encoding="utf-8") as f:
        zh = json.load(f)
    with open(os.path.join(root_dir, "web", "locales", "en-US.json"), "r", encoding="utf-8") as f:
        en = json.load(f)

    assert set(zh["errors"].keys()) == set(en["errors"].keys())
    assert set(zh["share"].keys()) == set(en["share"].keys())
    assert zh["share"]["imported_folder_name"] != en["share"]["imported_folder_name"]

    with open(os.path.join(root_dir, "web", "index.html"), "r", encoding="utf-8") as f:
        html = f.read()
    for token in (
        'id="new-import-share-btn"',
        'id="page-shared"',
        'id="share-create-modal"',
        'id="share-import-modal"',
        "js/modules/share/share_view.js",
        "js/modules/share/share_controller.js",
    ):
        assert token in html
    assert 'data-page="shared"' in html
    assert 'nav-item disabled" data-page="shared"' not in html

    with open(os.path.join(root_dir, "web", "js", "core", "ui_manager.js"), "r", encoding="utf-8") as f:
        ui_js = f.read()
    for fn_name in ("isSharedRoot", "isSharedImport", "isInsideSharedZone", "getFolderDisplayName"):
        assert fn_name in ui_js

    with open(
        os.path.join(root_dir, "web", "js", "modules", "file_system", "action_controller.js"), "r", encoding="utf-8"
    ) as f:
        action_js = f.read()
    assert "UIManager.isInsideSharedZone" in action_js
    assert "UIManager.isSharedRoot" in action_js

    # Verify import folder name format is Windows-safe (no colon)
    folder_name = build_import_folder_name("Alice:Bob/Test", timestamp=1700000000.0)
    assert ":" not in folder_name
    assert "/" not in folder_name


def test_metadata_manager_restores_legacy_7_column_folders_snapshot(in_memory_db, caplog):
    ss = SharedState()
    mgr = MetadataManager(in_memory_db.main_db, ss)
    conn = in_memory_db.main_db._get_conn()

    legacy_dump = "\n".join(
        [
            "INSERT INTO \"folders\" VALUES(1,NULL,'TDrive',1024.0,1700000000.0,NULL,NULL);",
            "INSERT INTO \"folders\" VALUES(2,NULL,'Recycle Bin',0.0,1700000000.0,NULL,NULL);",
            "INSERT INTO \"folders\" VALUES(3,1,'Documents',1024.0,1700000050.0,NULL,NULL);",
            "INSERT INTO \"files\" VALUES(1,'abc123',1024.0,NULL,NULL,999,NULL,0);",
            "INSERT INTO \"file_folder_map\" VALUES(1,3,1,'report.pdf',1700000050.0);",
        ]
    )

    with caplog.at_level("WARNING"):
        mgr._apply_snapshot_sql(conn, legacy_dump)

    assert "Skipping problematic INSERT" not in caplog.text

    folder_repo = FolderRepository(in_memory_db.main_db)
    docs_contents = folder_repo.get_folder_contents(3)
    assert docs_contents["current_folder"]["name"] == "Documents"
    assert docs_contents["current_folder"]["folder_type"] == "normal"
    assert docs_contents["current_folder"]["icon_data"] is None
    assert [f["name"] for f in docs_contents["files"]] == ["report.pdf"]

    shared_root_id = folder_repo.get_shared_root_id()
    assert shared_root_id > 3
    root_contents = folder_repo.get_folder_contents(1)
    assert [f["name"] for f in root_contents["folders"]] == ["Documents", SHARED_ROOT_INTERNAL_NAME]


def test_bridge_clipboard_copy_and_read_roundtrip(web_bridge):
    bridge = web_bridge.bridge
    sample = "tdrive://s/sample_clipboard_token_123"
    assert bridge.copy_to_clipboard(sample) is True
    assert bridge.read_from_clipboard() == sample


def test_trash_delete_and_restore_shared_subfolder_preserves_tree_and_path(in_memory_db):
    from core_app.infrastructure.database.main_db.repositories.trash_repository import TrashRepository

    main_db = in_memory_db.main_db
    folder_repo = FolderRepository(main_db)
    trash_repo = TrashRepository(main_db)

    shared_root_id = folder_repo.get_shared_root_id()
    orig_name = "2026-11-28 00-33-09-Sunset"
    sub_id = folder_repo.add_folder(shared_root_id, orig_name, folder_type=FOLDER_TYPE_SHARED_IMPORT)
    nested_id = folder_repo.add_folder(sub_id, "NestedFolder")

    # 1. Soft delete: both the subfolder and nested descendant must be excluded from get_folder_tree
    trash_repo.soft_delete_item(sub_id, "folder")
    tree_ids_while_trashed = {f["id"] for f in folder_repo.get_folder_tree()}
    assert sub_id not in tree_ids_while_trashed
    assert nested_id not in tree_ids_while_trashed

    # 2. Restore: original name (without _deleted_ suffix) and parent_id under shared_root must be restored
    restored_name = trash_repo.restore_item(sub_id, "folder")
    assert restored_name == orig_name

    tree_after_restore = {f["id"]: f for f in folder_repo.get_folder_tree()}
    assert sub_id in tree_after_restore
    assert nested_id in tree_after_restore
    assert tree_after_restore[sub_id]["name"] == orig_name
    assert tree_after_restore[sub_id]["parent_id"] == shared_root_id

    contents = folder_repo.get_folder_contents(sub_id)
    assert contents["current_folder"]["name"] == orig_name
    assert [node["name"] for node in contents["current_folder"]["path"]] == [
        "TDrive",
        SHARED_ROOT_INTERNAL_NAME,
        orig_name,
    ]

    # 3. Frontend contract: TrashHandler receives refreshAll and syncs before reloading trash
    root_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", ".."))
    with open(os.path.join(root_dir, "web", "js", "main.js"), "r", encoding="utf-8") as f:
        main_js = f.read()
    with open(
        os.path.join(root_dir, "web", "js", "modules", "trash", "trash_controller.js"), "r", encoding="utf-8"
    ) as f:
        trash_js = f.read()

    assert "TrashHandler.init({ refreshFilesCallback: refreshAll });" in main_js
    assert "TrashHandler._syncFilesAndReloadTrash" in trash_js


def test_link_handler_extraction_and_argv():
    from core_app.presentation.native_ui.link_handler import (
        extract_share_link_from_argv,
        extract_valid_share_link,
    )

    _, key_b64 = share_crypto.generate_package_key()
    valid_link = share_crypto.encode_share_link("https://t.me/+AbCdEfGhIjKlMnOp", 4242, key_b64)
    token = valid_link.split("tdrive://s/", 1)[1]

    assert extract_valid_share_link(valid_link) == valid_link
    assert extract_valid_share_link(f"{valid_link}/") == valid_link
    assert extract_valid_share_link(f"TDRIVE://S/{token}/") == valid_link
    pct_encoded = f"tdrive://s/{token.replace('_', '%5F').replace('-', '%2D')}"
    assert extract_valid_share_link(pct_encoded) == valid_link

    chat_msg = f"Hi! Download here:\n{valid_link},\nthanks!"
    assert extract_valid_share_link(chat_msg) == valid_link

    tampered = valid_link[:-1] + ("A" if valid_link[-1] != "A" else "B")
    assert extract_valid_share_link(tampered) is None
    assert extract_valid_share_link("tdrive://share/legacy_token_should_ignore") is None
    assert extract_valid_share_link("plain text") is None

    assert extract_share_link_from_argv(["TDrive.exe", "--flag", valid_link]) == valid_link
    assert extract_share_link_from_argv(["TDrive.exe", tampered]) is None


def test_main_resolves_app_root_before_logging_and_ipc():
    import main as main_mod

    root_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", ".."))
    assert os.path.normcase(main_mod._resolve_app_root()) == os.path.normcase(root_dir)
    assert os.path.isfile(os.path.join(main_mod._resolve_app_root(), "main.py"))

    with open(os.path.join(root_dir, "main.py"), "r", encoding="utf-8") as f:
        src = f.read()
    chdir_pos = src.index("os.chdir(_resolve_app_root())")
    ipc_pos = src.index("SingleInstanceBridge.try_forward_with_retry")
    log_pos = src.index("logger_config.setup_logging()")
    assert chdir_pos < ipc_pos < log_pos


def test_register_windows_url_protocol_mocked_winreg(monkeypatch):
    import sys
    import types
    from core_app.presentation.native_ui import link_handler

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "frozen", False, raising=False)

    created_keys = {}

    class _FakeRegKey:
        def __init__(self, path):
            self.path = path
            created_keys.setdefault(path, {})

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

    fake_winreg = types.SimpleNamespace(
        HKEY_CURRENT_USER="HKCU",
        KEY_SET_VALUE=0x0002,
        REG_SZ=1,
        CreateKeyEx=lambda root, subkey, res, sam: _FakeRegKey(f"{root}\\{subkey}"),
        SetValueEx=lambda key, name, res, rtype, val: created_keys[key.path].__setitem__(name, val),
    )
    monkeypatch.setitem(sys.modules, "winreg", fake_winreg)

    assert (
        link_handler.register_windows_url_protocol(
            executable_path="C:\\Python\\python.exe", script_path="D:\\TDrive\\main.py"
        )
        is True
    )
    base = created_keys["HKCU\\Software\\Classes\\tdrive"]
    assert base[""] == "URL:TDrive Protocol"
    assert base["URL Protocol"] == ""
    assert "DefaultIcon" in "|".join(created_keys.keys())
    cmd_val = created_keys["HKCU\\Software\\Classes\\tdrive\\shell\\open\\command"][""]
    assert 'main.py" "%1"' in cmd_val

    # Verify frozen executable mode
    created_keys.clear()
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert link_handler.register_windows_url_protocol(executable_path="C:\\App\\TDrive.exe") is True
    frozen_cmd = created_keys["HKCU\\Software\\Classes\\tdrive\\shell\\open\\command"][""]
    assert frozen_cmd.endswith('TDrive.exe" "%1"')
    assert created_keys["HKCU\\Software\\Classes\\tdrive\\DefaultIcon"][""].endswith('TDrive.exe",0')


def test_single_instance_ipc_and_clipboard_monitor(web_bridge, monkeypatch):
    import uuid
    from PySide6.QtCore import QObject, Signal
    from PySide6.QtWidgets import QApplication
    from core_app.presentation.native_ui.link_handler import ClipboardLinkMonitor, SingleInstanceBridge

    app = QApplication.instance()
    assert app is not None

    _, key_b64 = share_crypto.generate_package_key()
    link1 = share_crypto.encode_share_link("https://t.me/+AbCdEfGhIjKlMnOp", 101, key_b64)
    link2 = share_crypto.encode_share_link("https://t.me/+AbCdEfGhIjKlMnOp", 202, key_b64)

    # 1. SingleInstanceBridge IPC round-trip via an isolated child process
    srv_name = f"TDrive_Test_IPC_{uuid.uuid4().hex[:12]}"
    ipc = SingleInstanceBridge(server_name=srv_name)
    received = []
    ipc.activation_received.connect(received.append)
    assert ipc.start_server() is True
    proc = None
    try:
        import os
        import subprocess
        import sys
        import time as _t
        from pathlib import Path

        repo_root = str(Path(__file__).resolve().parents[4])
        env = os.environ.copy()
        existing_pp = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = f"{repo_root}{os.pathsep}{existing_pp}" if existing_pp else repo_root

        child_code = (
            "from PySide6.QtCore import QCoreApplication; "
            "from core_app.presentation.native_ui.link_handler import SingleInstanceBridge; "
            "app = QCoreApplication([]); "
            f"ok = SingleInstanceBridge.try_forward_to_existing({link1!r}, server_name={srv_name!r}, timeout_ms=1500); "
            "print(ok)"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", child_code],
            cwd=repo_root,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(300):
            app.processEvents()
            if proc.poll() is not None and received:
                break
            _t.sleep(0.01)

        stdout, stderr = proc.communicate(timeout=3)
        assert proc.returncode == 0, f"Child process failed: {stderr}"
        assert stdout.strip().splitlines()[-1] == "True"
        for _ in range(50):
            app.processEvents()
            if received:
                break
            _t.sleep(0.01)
        assert received == [link1]
    finally:
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait(timeout=2)
        ipc.close()
        app.processEvents()

    # 2. ClipboardLinkMonitor lifecycle (isolated fake QClipboard avoids OS clipboard contention)
    class _FakeClipboard(QObject):
        dataChanged = Signal()

        def __init__(self):
            super().__init__()
            self._text = ""

        def text(self):
            return self._text

        def setText(self, value):
            self._text = value
            self.dataChanged.emit()

    fake_clipboard = _FakeClipboard()
    fake_app = SimpleNamespace(clipboard=lambda: fake_clipboard)
    monkeypatch.setattr(
        "core_app.presentation.web_bridge.api_bridge.QApplication.clipboard",
        staticmethod(lambda: fake_clipboard),
    )

    fake_clipboard.setText(link1)  # pre-existing before monitor creation -> must not fire
    monitor = ClipboardLinkMonitor(fake_app, enabled=True)
    detected = []
    monitor.share_link_detected.connect(detected.append)

    # Non-share text ignored
    fake_clipboard.setText("hello world")
    assert detected == []

    # Self-copied link suppressed via Bridge.copy_to_clipboard -> clipboard_copied_by_app
    bridge = web_bridge.bridge
    bridge.clipboard_copied_by_app.connect(monitor.ignore_link)
    bridge.clipboard_monitor_toggled.connect(monitor.set_enabled)

    assert bridge.copy_to_clipboard(link1) is True
    assert detected == []

    # Copying unrelated text clears _ignored_link so re-copying link1 externally fires detection
    fake_clipboard.setText("something else")
    assert detected == []
    fake_clipboard.setText(f"re-copied from chat: {link1}")
    assert detected == [link1]
    detected.clear()

    # Disabled monitor must ignore external copy
    bridge.save_setting("autoDetectClipboardShare", "false")
    fake_clipboard.setText(link2)
    assert detected == []

    # Re-enabling snapshots current link2 without firing; external copy of a new link fires once
    bridge.save_setting("autoDetectClipboardShare", "true")
    assert detected == []
    link3 = share_crypto.encode_share_link("https://t.me/+AbCdEfGhIjKlMnOp", 303, key_b64)
    fake_clipboard.setText(f"copy from LINE:\n{link3}")
    assert detected == [link3]

    # 3. Bridge deliver_share_link & consume_pending_share_link
    delivered = []
    bridge.share_link_received.connect(delivered.append)
    bridge.deliver_share_link(link3)
    assert delivered == [link3]
    assert bridge.consume_pending_share_link() == link3
    assert bridge.consume_pending_share_link() == ""


def test_frontend_link_capture_and_settings_contracts():
    root_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", ".."))
    with open(os.path.join(root_dir, "web", "js", "core", "api_service.js"), "r", encoding="utf-8") as f:
        api_js = f.read()
    with open(
        os.path.join(root_dir, "web", "js", "modules", "share", "share_controller.js"), "r", encoding="utf-8"
    ) as f:
        share_js = f.read()
    with open(os.path.join(root_dir, "web", "js", "modules", "share", "share_view.js"), "r", encoding="utf-8") as f:
        share_view_js = f.read()
    with open(os.path.join(root_dir, "web", "js", "main.js"), "r", encoding="utf-8") as f:
        main_js = f.read()
    with open(
        os.path.join(root_dir, "web", "js", "modules", "settings", "settings_handler.js"), "r", encoding="utf-8"
    ) as f:
        settings_js = f.read()
    with open(os.path.join(root_dir, "web", "index.html"), "r", encoding="utf-8") as f:
        html = f.read()
    with open(os.path.join(root_dir, "web", "locales", "zh-TW.json"), "r", encoding="utf-8") as f:
        zh = json.load(f)
    with open(os.path.join(root_dir, "web", "locales", "en-US.json"), "r", encoding="utf-8") as f:
        en = json.load(f)

    assert "consumePendingShareLink" in api_js
    assert "previewShare" in api_js
    assert "share_link_received" in share_js
    assert "handleIncomingShareLink" in share_js
    assert "previewImport" in share_js
    assert "renderImportPreview" in share_view_js
    assert "consumePendingShareLink" in main_js
    assert "autoDetectClipboardShare" in settings_js
    assert 'id="auto-detect-clipboard-share-toggle"' in html
    assert 'id="share-import-preview-stage"' in html
    assert 'id="share-import-preview-tree"' in html
    assert "settings_clipboard_share" in zh["dialog"]
    assert "settings_clipboard_share" in en["dialog"]
    for key in ("btn_preview_share", "btn_confirm_import", "preview_tree_title", "preview_dest_hint"):
        assert key in zh["share"]
        assert key in en["share"]


def test_stale_relay_file_recovery_on_create_share(in_memory_db, tmp_path):
    """Ensure stale relay_files entries pointing to deleted relay messages are purged and re-forwarded."""

    async def _run():
        main_db = in_memory_db.main_db
        share_db = in_memory_db.share_db
        file_repo = FileRepository(main_db)
        share_repo = ShareRepository(share_db)

        state = SharedState()
        state.api_id = 111111
        state.group_id = -1001000
        state.group_id_map = {1: -1001000}
        state.active_group_index = 1
        state.relay_channel_id = -1008888
        state.relay_invite_hash = "SenderRelayHash"
        state.is_logged_in = True

        tg_messages = {}
        msg_seq = [500]

        def _alloc(peer_id, content=None, media_bytes=None, text=None):
            msg_seq[0] += 1
            mid = msg_seq[0]
            m = MagicMock()
            m.id = mid
            m.content = content
            m.media_bytes = media_bytes
            m.text = text
            m.download_media = AsyncMock(return_value=media_bytes)
            tg_messages[(peer_id, mid)] = m
            return m

        class _Client:
            def __init__(self):
                self.forward_calls = []

            def is_connected(self):
                return True

            async def get_me(self):
                return SimpleNamespace(first_name="Alice", last_name="", username="alice")

            async def download_profile_photo(self, who, file=None):
                return None

            async def send_message(self, peer_id, text):
                return _alloc(peer_id, text=text)

            async def send_file(self, peer_id, file=None, caption="", force_document=False):
                data = file.read() if hasattr(file, "read") else bytes(file)
                return _alloc(peer_id, media_bytes=data, text=caption)

            async def get_messages(self, peer_id, ids=None, limit=None, search=None):
                if ids is not None:
                    return [tg_messages.get((peer_id, mid)) for mid in ids]
                return []

            async def forward_messages(self, to_peer, msgs, from_peer=None, drop_author=False, silent=False):
                self.forward_calls.append((from_peer, to_peer, list(msgs)))
                return [
                    _alloc(
                        to_peer,
                        content=tg_messages[(from_peer, mid)].content,
                        media_bytes=tg_messages[(from_peer, mid)].media_bytes,
                        text=tg_messages[(from_peer, mid)].text,
                    )
                    for mid in msgs
                ]

        client = _Client()
        state.client = client
        meta = MetadataManager(main_db, state)
        state.metadata_manager = meta
        share_meta = ShareMetadataManager(share_db, state)
        thumb_mgr = ThumbnailManager(db_path=str(tmp_path / "stale_thumbs.db"))

        try:
            src_msg = _alloc(-1001000, media_bytes=b"fresh_chunk_data")
            fid, ui_id = file_repo.add_file(1, "stale_recover.bin", 1700000100.0, file_hash="stale_hash_1", size=16)
            await meta.process_file_transfer(
                client, state.api_id, 1, fid, [[1, (1 << 32) | src_msg.id, "part_hash_1"]], metadata={}
            )

            # Seed stale relay_files record whose relay message ID 99999 no longer exists in TDrive_Share
            share_repo.upsert_relay_file("stale_hash_1", 16, [[1, 99999, "part_hash_1"]])

            svc = ShareService(state, main_db, share_db, share_meta, thumb_mgr)
            res = await svc.create_share([{"id": ui_id, "type": "file"}])
            assert res["success"] is True
            assert res["dedup_count"] == 0
            assert len(client.forward_calls) == 1

            updated_relay = share_repo.get_relay_files_by_hashes(["stale_hash_1"])
            assert "stale_hash_1" in updated_relay
            assert updated_relay["stale_hash_1"]["relay_chunks"][0][1] != 99999
        finally:
            thumb_mgr.close()

    asyncio.run(_run())


def test_share_cancel_and_nonblocking_async_bridge_slots(web_bridge, qapp):
    """Verify Bridge cancel_share_operation, active operation tracking, and non-blocking *_async slots."""
    bridge = web_bridge.bridge
    service = web_bridge.service
    loop = bridge._loop

    query_events = []
    share_events = []
    bridge.queryResultReady.connect(query_events.append)
    bridge.share_operation_finished.connect(share_events.append)

    share_svc = getattr(service, "share_service", getattr(service, "_share_service", None))
    assert share_svc is not None

    async def _run():
        # 1. Non-blocking async slots emit queryResultReady without blocking the Qt loop
        bridge.get_folder_tree_data_async("req_tree_async")
        bridge.get_user_info_async("req_user_async")

        for _ in range(50):
            qapp.processEvents()
            await asyncio.sleep(0.02)
            req_ids = {ev.get("request_id") for ev in query_events}
            if {"req_tree_async", "req_user_async"} <= req_ids:
                break

        by_req = {ev.get("request_id"): ev.get("data") for ev in query_events}
        assert "req_tree_async" in by_req
        assert "req_user_async" in by_req
        assert bridge._is_busy is False

        # 2. Mid-flight cancellation of create_share_async
        entered = asyncio.Event()
        orig_create = share_svc.create_share

        async def _slow_create(items, progress_cb=None):
            share_svc._active_op_count += 1
            entered.set()
            try:
                await asyncio.sleep(5.0)
                return {"success": True}
            finally:
                share_svc._active_op_count = max(0, share_svc._active_op_count - 1)

        share_svc.create_share = _slow_create
        try:
            assert service.has_active_share_operations() is False
            bridge.create_share_async(json.dumps([{"id": 1, "type": "file"}]), "req_cancel_1")
            await asyncio.wait_for(entered.wait(), timeout=2.0)

            assert service.has_active_share_operations() is True
            assert bridge.cancel_share_operation("req_cancel_1") is True

            for _ in range(50):
                qapp.processEvents()
                await asyncio.sleep(0.02)
                if any(ev.get("request_id") == "req_cancel_1" for ev in share_events):
                    break

            assert service.has_active_share_operations() is False
            matched = [ev for ev in share_events if ev.get("request_id") == "req_cancel_1"]
            assert len(matched) == 1
            assert matched[0]["data"]["success"] is False
            assert matched[0]["data"]["error_code"] == ErrorCode.CANCELLED
        finally:
            share_svc.create_share = orig_create

    loop.run_until_complete(_run())


def test_ux_settings_defaults_external_drag_signal_and_i18n_parity(web_bridge, qapp, tmp_path):
    """Verify workspace preference defaults, external drag overlay Bridge signal, and UX locale key parity."""
    from core_app.core.settings_manager import SettingsManager
    from core_app.presentation.native_ui.windows.main_window import TDriveWebEngineView

    mgr = SettingsManager(settings_dir=str(tmp_path), settings_filename="ux_settings.json")
    defaults = mgr.get_all()
    assert defaults["viewMode"] == "list"
    assert defaults["sortKey"] == "name"
    assert defaults["sortOrder"] == "asc"
    assert defaults["sidebarCollapsed"] is False

    mgr.set("viewMode", "grid")
    mgr.set("sortKey", "size")
    mgr.set("sortOrder", "desc")
    mgr.set("sidebarCollapsed", True)
    updated = mgr.get_all()
    assert updated["viewMode"] == "grid"
    assert updated["sortKey"] == "size"
    assert updated["sortOrder"] == "desc"
    assert updated["sidebarCollapsed"] is True

    mgr.restore_defaults()
    restored = mgr.get_all()
    assert restored["viewMode"] == "list"
    assert restored["sidebarCollapsed"] is False

    bridge = web_bridge.bridge
    drag_events = []
    bridge.external_drag_state_changed.connect(drag_events.append)

    view = TDriveWebEngineView()
    try:
        view.local_drag_state_changed.connect(bridge.emit_external_drag_state)
        view._set_external_drag_active(True)
        view._set_external_drag_active(True)  # idempotent duplicate must not re-emit
        view._set_external_drag_active(False, immediate=True)
        qapp.processEvents()
        assert drag_events == [True, False]
    finally:
        view.deleteLater()
        qapp.processEvents()

    root_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", ".."))
    with open(os.path.join(root_dir, "web", "locales", "zh-TW.json"), "r", encoding="utf-8") as f:
        zh = json.load(f)
    with open(os.path.join(root_dir, "web", "locales", "en-US.json"), "r", encoding="utf-8") as f:
        en = json.load(f)
    assert set(zh["ux"].keys()) == set(en["ux"].keys())
    assert len(zh["ux"]) >= 25
    assert set(zh["help"].keys()) == set(en["help"].keys())
    assert len(zh["help"]) >= 35


def test_help_center_diagnostics_cache_clear_and_bridge(web_bridge, qapp, tmp_path):
    """Verify Help Center sanitized diagnostics, preview cache clearing, and async bridge slot."""
    from core_app.application.file_system.preview_cache_manager import PreviewCacheManager

    cache_db = tmp_path / "help_cache_test.db"
    pcm = PreviewCacheManager(db_path=str(cache_db))
    try:
        payload = b"hello cached preview body"
        assert pcm.put(1, payload, "text", "hash_help_test_1" * 4, len(payload)) is True
        assert pcm.get_total_size() > 0
        cleared = pcm.clear_all()
        assert cleared["cleared_entries"] == 1
        assert cleared["freed_bytes"] > 0
        assert pcm.get_total_size() == 0
    finally:
        pcm.close()

    service = web_bridge.service
    bridge = web_bridge.bridge

    diag = service.get_system_diagnostics()
    assert diag["success"] is True
    assert "connected" in diag
    assert "preview_cache_bytes" in diag
    assert "thumb_cache_bytes" in diag
    assert "api_hash" not in diag
    assert "phone" not in diag

    clear_res = service.clear_preview_cache()
    assert clear_res["success"] is True
    assert "cleared_entries" in clear_res

    events = []
    bridge.queryResultReady.connect(events.append)

    async def _run():
        bridge.get_system_diagnostics_async("req_diag_1")
        for _ in range(50):
            qapp.processEvents()
            await asyncio.sleep(0.02)
            if any(ev.get("request_id") == "req_diag_1" for ev in events):
                break
        matched = [ev for ev in events if ev.get("request_id") == "req_diag_1"]
        assert len(matched) == 1
        assert matched[0]["data"]["success"] is True

    bridge._loop.run_until_complete(_run())


def test_share_avatar_b64_sanitization_blocks_xss(in_memory_db, tmp_path):
    """P0 1.1: Malicious avatar_b64 payloads must be rejected in preview/import while valid images pass."""
    from core_app.application.share.share_service import ShareService
    from core_app.core import share_crypto
    from core_app.core.shared_state import SharedState
    from core_app.infrastructure.database.share_db.share_database import ShareDatabaseConnection
    from core_app.infrastructure.telegram.share_metadata_manager import ShareMetadataManager

    ShareDatabaseConnection._instance = None
    share_db = ShareDatabaseConnection(db_path=":memory:")
    state = SharedState()
    state.api_id = 333333
    state.relay_channel_id = -1007777
    state.relay_invite_hash = "OwnRelayHash"
    state.is_logged_in = True

    valid_jpg_b64 = base64.b64encode(_make_sample_jpeg_bytes()).decode("ascii")
    valid_png_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16).decode("ascii")
    valid_webp_b64 = base64.b64encode(b"RIFF\x10\x00\x00\x00WEBP" + b"\x00" * 8).decode("ascii")

    assert ShareService._sanitize_avatar_b64(valid_jpg_b64) == valid_jpg_b64
    assert ShareService._sanitize_avatar_b64(valid_png_b64) == valid_png_b64
    assert ShareService._sanitize_avatar_b64(valid_webp_b64) == valid_webp_b64
    assert ShareService._sanitize_avatar_b64('" onerror="window.tdrive_bridge.logout()') is None
    assert ShareService._sanitize_avatar_b64(base64.b64encode(b"<svg onload=alert(1)>").decode("ascii")) is None
    assert ShareService._sanitize_avatar_b64("not-base64!!!") is None
    assert ShareService._sanitize_avatar_b64("A" * (300 * 1024)) is None

    pkg = {
        "v": 1,
        "created_at": 1700000000.0,
        "sharer": {"name": "Attacker", "avatar_b64": '" onerror="alert(1)'},
        "root_items": [{"type": "folder", "name": "SafeFolder", "children": []}],
        "files": {},
    }
    pkg_key, pkg_key_b64 = share_crypto.generate_package_key()
    enc_pkg = share_crypto.encrypt_share_package(pkg, pkg_key)
    fake_msg = SimpleNamespace(id=55, download_media=AsyncMock(return_value=enc_pkg))
    fake_client = MagicMock()
    fake_client.is_connected.return_value = True
    fake_client.get_messages = AsyncMock(return_value=[fake_msg])
    state.client = fake_client

    svc = ShareService(
        state,
        in_memory_db.main_db,
        share_db,
        ShareMetadataManager(share_db, state),
        MagicMock(),
    )
    link = share_crypto.encode_share_link("OwnRelayHash", 55, pkg_key_b64)

    loop = asyncio.new_event_loop()
    try:
        from unittest.mock import patch

        with patch(
            "core_app.application.share.share_service.utils.ensure_client_connected",
            AsyncMock(return_value=fake_client),
        ):
            preview = loop.run_until_complete(svc.preview_share(link))
            assert preview["success"] is True
            assert preview["sharer_avatar"] is None

            imported = loop.run_until_complete(svc.import_share(link))
            assert imported["success"] is True
    finally:
        loop.close()

    with in_memory_db.main_db.locked_connection() as conn:
        row = conn.execute("SELECT icon_data FROM folders WHERE id = ?", (imported["import_folder_id"],)).fetchone()
        assert row["icon_data"] is None
    ShareDatabaseConnection._instance = None


def test_p1_share_service_retry_bytesio_leave_relay_and_sanitize_names(in_memory_db):
    """P1 2.8: create_share retries with fresh BytesIO, leaves relay on download exception, and sanitizes reserved names."""
    from core_app.application.share.share_service import ShareService
    from core_app.infrastructure.telegram.share_metadata_manager import ShareMetadataManager

    assert ShareService._sanitize_import_name("bad:name*?.txt") == "bad_name__.txt"
    assert ShareService._sanitize_import_name("Recycle Bin") == "Recycle Bin (imported)"
    assert ShareService._sanitize_import_name("TDrive") == "TDrive (imported)"

    ShareDatabaseConnection._instance = None
    share_db = ShareDatabaseConnection(db_path=":memory:")
    state = SharedState()
    state.api_id = 444444
    state.group_id = -1001000
    state.group_id_map = {1: -1001000}
    state.relay_channel_id = -1008888
    state.relay_invite_hash = "SenderRelay"
    state.is_logged_in = True

    folder_repo = FolderRepository(in_memory_db.main_db)
    file_repo = FileRepository(in_memory_db.main_db)
    root_id = next(f["id"] for f in folder_repo.get_folder_tree() if f["parent_id"] is None and f["name"] == "TDrive")
    _, map_id = file_repo.add_file(
        root_id, "share_retry.txt", 1700000000.0, file_hash="h_sr_1", size=100, map_msg_id=9001
    )

    seen_pos = []

    async def flaky_send_file(gid, file=None, force_document=True):
        seen_pos.append(file.tell())
        file.read()  # Exhaust stream on first attempt
        if len(seen_pos) == 1:
            raise ConnectionError("transient send failure")
        return SimpleNamespace(id=7001)

    fake_client = MagicMock()
    fake_client.is_connected.return_value = True
    fake_client.send_file = AsyncMock(side_effect=flaky_send_file)
    state.client = fake_client

    fake_mm = MagicMock()
    fake_mm.fetch_map_file = AsyncMock(return_value={"1": {"c": [[1, 9001, "ph"]], "m": {}}})
    state.metadata_manager = fake_mm

    svc = ShareService(state, in_memory_db.main_db, share_db, ShareMetadataManager(share_db, state), MagicMock())
    svc.share_repo.upsert_relay_file("h_sr_1", 100, [[1, 9001, "ph"]], None, None)
    svc._prepare_share_files_for_relay = AsyncMock(
        return_value=({"h_sr_1": {"size": 100, "chunks": [[1, 9001, "ph"]], "meta": {}}}, 0)
    )
    svc._fetch_sharer_profile = AsyncMock(return_value={"name": "Alice", "avatar_b64": None})

    loop = asyncio.new_event_loop()
    try:
        from unittest.mock import patch

        with (
            patch(
                "core_app.application.share.share_service.utils.ensure_client_connected",
                AsyncMock(return_value=fake_client),
            ),
            patch("core_app.infrastructure.telegram.telegram_comms.asyncio.sleep", AsyncMock()),
        ):
            res = loop.run_until_complete(svc.create_share([{"id": map_id, "type": "file"}]))
        assert res["success"] is True
        assert seen_pos == [0, 0]

        # Test relay leave when _download_and_decrypt_package raises
        left_peers = []

        async def _fake_leave(c, p):
            left_peers.append(p)

        with (
            patch(
                "core_app.application.share.share_service.ShareService._resolve_relay_peer",
                AsyncMock(return_value=(-100999, True)),
            ),
            patch(
                "core_app.application.share.share_service.ShareService._download_and_decrypt_package",
                AsyncMock(side_effect=RuntimeError("boom")),
            ),
            patch(
                "core_app.infrastructure.telegram.telegram_comms.leave_relay_channel",
                AsyncMock(side_effect=_fake_leave),
            ),
        ):
            with pytest.raises(RuntimeError, match="boom"):
                loop.run_until_complete(
                    svc._load_import_package_and_peer(
                        fake_client, "link", {"invite_hash": "X", "pkg_msg_id": 1, "pkg_key": b"k" * 16}, None
                    )
                )
        assert left_peers == [-100999]
    finally:
        loop.close()
        ShareDatabaseConnection._instance = None


def test_p2_collect_selection_tree_deduplicates_ancestor_and_descendant_selections(in_memory_db):
    """P2 3.3: Selecting both a parent folder and nested child folders/files counts each item once without duplicate roots."""
    from core_app.application.share.share_packager import collect_selection_tree

    main_db = in_memory_db.main_db
    folder_repo = FolderRepository(main_db)
    file_repo = FileRepository(main_db)
    root_id = next(f["id"] for f in folder_repo.get_folder_tree() if f["parent_id"] is None and f["name"] == "TDrive")

    parent_dir = folder_repo.add_folder(root_id, "ParentDir")
    child_dir = folder_repo.add_folder(parent_dir, "ChildDir")
    sibling_dir = folder_repo.add_folder(root_id, "SiblingDir")
    _, child_map_id = file_repo.add_file(
        child_dir, "nested.txt", 1700000000.0, file_hash="h_nest_1", size=128, map_msg_id=8001
    )
    _, sibling_map_id = file_repo.add_file(
        sibling_dir, "sib.txt", 1700000000.0, file_hash="h_sib_1", size=64, map_msg_id=8002
    )

    roots, unique_files, counters = collect_selection_tree(
        main_db,
        [
            {"id": child_dir, "type": "folder"},
            {"id": child_map_id, "type": "file"},
            {"id": parent_dir, "type": "folder"},
            {"id": sibling_map_id, "type": "file"},
        ],
    )

    root_names = [r["name"] for r in roots]
    assert root_names == ["ParentDir", "sib.txt"]
    assert counters["folder_count"] == 2  # ParentDir + ChildDir
    assert counters["file_count"] == 2  # nested.txt + sib.txt
    assert counters["total_size"] == 192
    assert set(unique_files.keys()) == {"h_nest_1", "h_sib_1"}


def test_relay_channel_creator_guard_and_snapshot_failure_preservation(in_memory_db, monkeypatch):
    async def _run():
        # 1. get_or_create_relay_channel ignores stale non-creator TDrive_Share dialog and creates own channel
        non_owned = SimpleNamespace(
            name="TDrive_Share",
            is_group=False,
            id=-100111,
            entity=SimpleNamespace(creator=False, broadcast=True),
        )
        client = MagicMock()
        client.get_dialogs = AsyncMock(return_value=[non_owned])
        client.get_input_entity = AsyncMock(side_effect=lambda x: x)
        client.get_entity = AsyncMock(return_value=SimpleNamespace(ttl_period=0))

        created_calls = []

        async def _rpc(req):
            if isinstance(req, CreateChannelRequest):
                created_calls.append(req.title)
                return SimpleNamespace(chats=[SimpleNamespace(id=777888)])
            return SimpleNamespace()

        client.side_effect = _rpc
        ss = SharedState()
        ss.client = client
        relay_id = await telegram_comms.get_or_create_relay_channel(ss)
        assert relay_id == -100777888
        assert created_calls == ["TDrive_Share"]

        # 2. Failed snapshot decrypt must return False and clear _last_snapshot_msg_id so cloud sync won't delete it
        bad_msg = MagicMock()
        bad_msg.id = 950
        bad_msg.text = "#tdrive_share_db_snapshot"
        bad_msg.date = 1700000100.0
        bad_msg.download_media = AsyncMock(return_value=b"corrupt_encrypted_blob")

        async def _iter_msgs(*args, **kwargs):
            yield bad_msg

        client.iter_messages = MagicMock(side_effect=_iter_msgs)
        attempts = []

        async def _flaky_send(gid, file=None, caption=""):
            attempts.append(file.read())
            if len(attempts) == 1:
                raise ConnectionError("transient upload glitch")
            return SimpleNamespace(id=951)

        client.send_file = AsyncMock(side_effect=_flaky_send)
        client.delete_messages = AsyncMock(return_value=True)
        client.get_messages = AsyncMock(return_value=[])

        mgr = ShareMetadataManager(in_memory_db.share_db, ss)
        mgr._last_snapshot_msg_id = 999
        ok_restore = await mgr.initialize_db(client, group_id=[-100123], api_id=123456)
        assert ok_restore is False
        assert mgr._last_snapshot_msg_id is None

        with monkeypatch.context() as mp:
            mp.setattr("core_app.infrastructure.telegram.telegram_comms.asyncio.sleep", AsyncMock())
            ok_sync = await mgr.sync_db_to_cloud(client, -100123, 123456)
        assert ok_sync is True
        assert len(attempts) == 2 and attempts[0] == attempts[1]
        # Must NOT have deleted msg 950 after failed restore
        deleted_ids = [call.args[1] for call in client.delete_messages.call_args_list]
        assert not any(950 in ids for ids in deleted_ids)

    asyncio.run(_run())


def test_collect_selection_tree_blocks_nested_shared_and_trashed_items(in_memory_db):
    from core_app.infrastructure.database.main_db.repositories.trash_repository import TrashRepository

    main_db = in_memory_db.main_db
    folder_repo = FolderRepository(main_db)
    file_repo = FileRepository(main_db)
    trash_repo = TrashRepository(main_db)

    root_id = next(f["id"] for f in folder_repo.get_folder_tree() if f["parent_id"] is None and f["name"] == "TDrive")
    shared_root_id = folder_repo.get_shared_root_id()
    import_folder = folder_repo.add_folder(shared_root_id, "2026-12-07-Alice", folder_type=FOLDER_TYPE_SHARED_IMPORT)
    nested_shared = folder_repo.add_folder(import_folder, "InnerAlbum")
    _, shared_file_map = file_repo.add_file(
        nested_shared, "shared.png", 1700000000.0, file_hash="h_sh_1", size=100, map_msg_id=101
    )

    normal_folder = folder_repo.add_folder(root_id, "PublicDir")
    _, trashed_file_map = file_repo.add_file(
        normal_folder, "gone.txt", 1700000000.0, file_hash="h_gone_1", size=50, map_msg_id=102
    )
    _, active_file_map = file_repo.add_file(
        normal_folder, "keep.txt", 1700000000.0, file_hash="h_keep_1", size=75, map_msg_id=103
    )
    trash_repo.soft_delete_item(trashed_file_map, "file")

    # Direct selection of nested shared items or trashed items must yield empty selection
    roots_blocked, _, _ = collect_selection_tree(
        main_db,
        [
            {"id": nested_shared, "type": "folder"},
            {"id": shared_file_map, "type": "file"},
            {"id": trashed_file_map, "type": "file"},
        ],
    )
    assert roots_blocked == []

    # Selecting root folder skips Recycle Bin & shared_root and only includes active normal files
    roots_all, unique_all, counters_all = collect_selection_tree(
        main_db,
        [{"id": root_id, "type": "folder"}],
    )
    assert len(roots_all) == 1
    assert set(unique_all.keys()) == {"h_keep_1"}
    assert counters_all["file_count"] == 1


def test_share_super_batch_delete_retry_rollback_and_integrity_safety(in_memory_db, tmp_path):
    async def _run():
        from unittest.mock import patch

        main_db = in_memory_db.main_db
        share_db = in_memory_db.share_db
        folder_repo = FolderRepository(main_db)
        file_repo = FileRepository(main_db)

        tg_messages = {}
        msg_seq = [100]

        def _alloc_msg(peer_id, media_bytes=None):
            msg_seq[0] += 1
            mid = msg_seq[0]
            msg_obj = MagicMock()
            msg_obj.id = mid
            msg_obj.media_bytes = media_bytes
            msg_obj.download_media = AsyncMock(return_value=media_bytes)
            tg_messages[(peer_id, mid)] = msg_obj
            return msg_obj

        class _BatchClient:
            def __init__(self, own_relay):
                self.own_relay = own_relay
                self.forward_calls = []
                self.delete_calls = []
                self.left_channels = []
                self.fail_next_delete = 0
                self.fail_next_save_map = False

            def is_connected(self):
                return True

            async def get_me(self):
                return SimpleNamespace(first_name="Alice", last_name="", username="alice")

            async def download_profile_photo(self, who, file=None):
                return None

            async def send_message(self, peer_id, text):
                return _alloc_msg(peer_id, media_bytes=text.encode("utf-8"))

            async def send_file(self, peer_id, file=None, caption="", force_document=False):
                data = file.read() if hasattr(file, "read") else bytes(file)
                return _alloc_msg(peer_id, media_bytes=data)

            async def get_messages(self, peer_id, ids=None, limit=None, search=None):
                if ids is not None:
                    return [tg_messages.get((peer_id, mid)) for mid in ids]
                return []

            async def forward_messages(self, to_peer, msgs, from_peer=None, drop_author=False, silent=False):
                self.forward_calls.append((from_peer, to_peer, list(msgs)))
                out = []
                for mid in msgs:
                    src = tg_messages[(from_peer, mid)]
                    out.append(_alloc_msg(to_peer, media_bytes=src.media_bytes))
                return out

            async def delete_messages(self, peer_id, msg_ids):
                if self.fail_next_delete > 0:
                    self.fail_next_delete -= 1
                    raise ConnectionError("temporary delete error")
                self.delete_calls.append((peer_id, list(msg_ids)))
                for mid in msg_ids:
                    tg_messages.pop((peer_id, mid), None)
                return True

            async def __call__(self, req):
                if isinstance(req, CheckChatInviteRequest):
                    return SimpleNamespace(title="TDrive_Share")
                if isinstance(req, ImportChatInviteRequest):
                    return SimpleNamespace(chats=[self.own_relay])
                if isinstance(req, LeaveChannelRequest):
                    self.left_channels.append(req.channel)
                    return True
                return SimpleNamespace()

        s_state = SharedState()
        s_state.api_id = 333333
        s_state.group_id = -1001000
        s_state.group_id_map = {1: -1001000}
        s_state.active_group_index = 1
        s_state.relay_channel_id = -1008888
        s_state.relay_invite_hash = "BatchRelayHash"
        s_state.is_logged_in = True
        s_client = _BatchClient(-1008888)
        s_state.client = s_client
        s_mm = MetadataManager(main_db, s_state)
        s_state.metadata_manager = s_mm
        s_svc = ShareService(s_state, main_db, share_db, ShareMetadataManager(share_db, s_state), MagicMock())

        # Create 5 multi-file items (each with chunk + preview = 10 Telegram messages)
        root_id = next(
            f["id"] for f in folder_repo.get_folder_tree() if f["parent_id"] is None and f["name"] == "TDrive"
        )
        items = []
        for idx in range(5):
            c_msg = _alloc_msg(-1001000, media_bytes=f"chunk_{idx}".encode())
            p_msg = _alloc_msg(-1001000, media_bytes=f"prev_{idx}".encode())
            fid, mid = file_repo.add_file(
                root_id,
                f"track_{idx}.mp3",
                1700000000.0 + idx,
                file_hash=f"batch_hash_{idx}",
                size=512 + idx,
                preview_msg_id=(1 << 32) | p_msg.id,
                preview_hash=f"ph_{idx}",
            )
            await s_mm.process_file_transfer(
                s_client, s_state.api_id, root_id, fid, [[1, (1 << 32) | c_msg.id, f"ch_{idx}"]], metadata={"i": idx}
            )
            items.append({"id": mid, "type": "file"})

        # 1. Cross-file super-batch create: all 10 messages forwarded in 1 single RPC
        s_client.forward_calls.clear()
        create_res = await s_svc.create_share(items)
        assert create_res["success"] is True
        assert len(s_client.forward_calls) == 1
        assert len(s_client.forward_calls[0][2]) == 10
        share_id = create_res["share"]["id"]
        share_link = create_res["share"]["share_token"]

        # 2. Cross-file super-batch import on receiver: all 10 relay messages forwarded in 1 single RPC
        DatabaseConnection._instance = None
        from core_app.infrastructure.database.main_db.database import DatabaseConnection as MainDBCls

        r_db = MainDBCls(db_path=":memory:")
        r_state = SharedState()
        r_state.api_id = 444444
        r_state.group_id = -1002000
        r_state.group_id_map = {1: -1002000}
        r_state.active_group_index = 1
        r_state.relay_channel_id = -1009999
        r_state.relay_invite_hash = "RecvRelay"
        r_state.is_logged_in = True
        r_client = _BatchClient(-1008888)
        r_state.client = r_client
        r_mm = MetadataManager(r_db, r_state)
        r_state.metadata_manager = r_mm
        r_svc = ShareService(r_state, r_db, share_db, ShareMetadataManager(share_db, r_state), MagicMock())

        # Warm preview cache when none exist -> then test lazy join when preview cache existed for all-local files
        r_svc._store_cached_preview(
            share_link,
            {
                "v": 1,
                "sharer": {"name": "Alice", "avatar_b64": None},
                "root_items": create_res["share"]["structure_preview"],  # not used by test below
            },
        )
        r_svc._preview_cache.clear()
        with patch("core_app.infrastructure.telegram.telegram_comms.asyncio.sleep", AsyncMock()):
            imp_res = await r_svc.import_share(share_link)
        assert imp_res["success"] is True
        assert imp_res["file_count"] == 5
        assert len(r_client.forward_calls) == 1
        assert len(r_client.forward_calls[0][2]) == 10
        assert -1008888 in r_client.left_channels

        # 3. delete_share preserves DB row when Telegram delete fails, succeeding cleanly on retry
        with patch("core_app.infrastructure.telegram.telegram_comms.asyncio.sleep", AsyncMock()):
            s_client.fail_next_delete = 10
            fail_del = await s_svc.delete_share(share_id)
            assert fail_del["success"] is False
            assert s_svc.share_repo.get_share(share_id) is not None

            s_client.fail_next_delete = 0
            ok_del = await s_svc.delete_share(share_id)
            assert ok_del["success"] is True
            assert ok_del["deleted_messages"] == 11
            assert s_svc.share_repo.get_share(share_id) is None

        # 4. create_share failure mid-flight rolls back forwarded messages and relay_files rows
        s_client.delete_calls.clear()
        with (
            patch.object(s_client, "send_file", AsyncMock(side_effect=RuntimeError("pkg send failed"))),
            patch("core_app.infrastructure.telegram.telegram_comms.asyncio.sleep", AsyncMock()),
        ):
            fail_create = await s_svc.create_share(items[:2])
        assert fail_create["success"] is False
        assert s_svc.share_repo.get_relay_files_by_hashes(["batch_hash_0", "batch_hash_1"]) == {}
        assert any(call[0] == -1008888 and len(call[1]) == 4 for call in s_client.delete_calls)

        # 5. import_share failure during map upload rolls back inserted files rows & forwarded messages, and leaves relay
        r_client.left_channels.clear()
        r_client.delete_calls.clear()
        fail_create2 = await s_svc.create_share([items[0]])
        link2 = fail_create2["share"]["share_token"]
        # Remove hash from receiver DB so import tries to insert & upload map
        with r_db.locked_connection() as conn:
            conn.execute("DELETE FROM file_folder_map")
            conn.execute("DELETE FROM files WHERE hash = 'batch_hash_0'")
            conn.commit()
        with (
            patch.object(r_mm, "save_map_file", AsyncMock(side_effect=RuntimeError("map upload error"))),
            patch("core_app.infrastructure.telegram.telegram_comms.asyncio.sleep", AsyncMock()),
        ):
            fail_imp = await r_svc.import_share(link2)
        assert fail_imp["success"] is False
        assert FileRepository(r_db).find_file_by_hash("batch_hash_0") is None
        assert -1008888 in r_client.left_channels
        assert len(r_client.delete_calls) >= 1

        # 6. reset_caches clears preview & profile caches
        r_svc._store_cached_preview("tdrive://s/dummy", {"v": 1})
        r_svc._sharer_profile_cache = (1, 0.0, {"name": "Bob", "avatar_b64": None})
        r_svc.reset_caches()
        assert r_svc._preview_cache == {}
        assert r_svc._sharer_profile_cache is None

        r_db.sync_manager.stop()
        share_db.sync_manager.stop()
        pending = r_db.sync_manager.get_active_sync_futures() + share_db.sync_manager.get_active_sync_futures()
        if pending:
            await asyncio.gather(*(asyncio.wrap_future(f) for f in pending), return_exceptions=True)
        r_db.close()
        share_db.close()

    asyncio.run(_run())
