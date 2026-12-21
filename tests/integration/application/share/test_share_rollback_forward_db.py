"""Regression tests for Share Package v2 rollback cleanup in forward_db (Finding #14)."""

import base64
from collections import defaultdict
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from core_app.application.share.share_service import ShareService
from core_app.core import share_crypto
from core_app.core.errors import ErrorCode
from core_app.core.shared_state import SharedState
from core_app.infrastructure.database.forward_db import ForwardRepository
from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository
from core_app.infrastructure.database.main_db.repositories.folder_repository import FolderRepository
from core_app.infrastructure.telegram.share_metadata_manager import ShareMetadataManager


def _build_share_env(in_memory_db, forward_side_effect):
    main_db = in_memory_db.main_db
    share_db = in_memory_db.share_db
    forward_db = in_memory_db.forward_db

    state = SharedState()
    state.api_id = 12345
    state.group_id = -100111
    state.current_group_index = 1
    state.group_id_map = {1: -100111}
    state.clients_pool = []
    state.forward_metadata_manager = MagicMock()
    state.forward_metadata_manager.sync_db_to_cloud = AsyncMock()
    state.metadata_manager = MagicMock()
    state.metadata_manager.sync_db_to_cloud = AsyncMock()
    state.metadata_manager.update_folder_thumbnails = AsyncMock()

    deleted_msgs = []
    fwd_channel_id = -100880001
    fwd_repo = ForwardRepository(forward_db)
    fwd_repo.register_channel(fwd_channel_id, "TDrive_Forward_Vault_12345_1", channel_index=1, make_active=True)

    client = AsyncMock()
    client.is_connected = MagicMock(return_value=True)
    client.forward_messages = AsyncMock(side_effect=forward_side_effect)

    async def _delete_messages(_entity, msg_ids, revoke=True):
        deleted_msgs.append((int(_entity), list(msg_ids)))

    client.delete_messages = AsyncMock(side_effect=_delete_messages)
    client.get_input_entity = AsyncMock(return_value=SimpleNamespace(id=fwd_channel_id))
    state.client = client

    share_meta = ShareMetadataManager(share_db, state)
    svc = ShareService(
        shared_state=state,
        main_db=main_db,
        share_db=share_db,
        share_metadata_manager=share_meta,
        thumb_manager=MagicMock(),
    )
    return svc, client, main_db, forward_db, fwd_repo, deleted_msgs, fwd_channel_id


def _make_native_package(items: list[dict], sharer_name: str = "Alice") -> dict:
    files_map = {}
    root_items = []
    for item in items:
        fhash = item["hash"]
        files_map[fhash] = {
            "is_forwarded_native": True,
            "relay_msg_id": item["relay_msg_id"],
            "size": item.get("size", 1024),
            "media_meta": {
                "src_chat_id": item.get("src_chat_id", -100500),
                "src_msg_id": item.get("src_msg_id", 11),
                "tg_file_unique_id": item["uid"],
                "media_type": "video",
                "mime_type": "video/mp4",
            },
        }
        root_items.append({"type": "file", "name": item["name"], "hash": fhash})
    return {
        "version": 2,
        "sharer": {"name": sharer_name, "avatar_b64": None},
        "files": files_map,
        "root_items": root_items,
    }


@pytest.mark.asyncio
async def test_share_v2_rollback_deletes_orphan_forward_db_rows_and_retry_reforwards(in_memory_db):
    call_count = {"n": 0}

    async def _forward_messages(*args, **kwargs):
        call_count["n"] += 1
        if call_count["n"] == 1:
            return [SimpleNamespace(id=701)]
        if call_count["n"] == 2:
            raise RuntimeError("Simulated Telegram failure on item 2")
        return [SimpleNamespace(id=801)]

    svc, client, main_db, _forward_db, fwd_repo, deleted_msgs, fwd_channel_id = _build_share_env(
        in_memory_db, _forward_messages
    )

    pkg_two = _make_native_package(
        [
            {"hash": "nat1", "relay_msg_id": 10, "uid": "uid-111", "name": "a.mp4"},
            {"hash": "nat2", "relay_msg_id": 11, "uid": "uid-222", "name": "b.mp4"},
        ]
    )
    pkg_key_b64 = base64.urlsafe_b64encode(b"\x01" * 16).decode("ascii").rstrip("=")
    link_two = share_crypto.encode_share_link("inv_two", 1, pkg_key_b64)
    relay_peer = SimpleNamespace(id=-100999)
    svc._load_import_package_and_peer = AsyncMock(return_value=(pkg_two, relay_peer, False, None))

    res = await svc.import_share(link_two)
    assert res["success"] is False
    assert res["error_code"] == ErrorCode.TASK_FAILED
    assert (fwd_channel_id, [701]) in deleted_msgs
    assert fwd_repo.find_by_unique_id("uid-111") is None

    with main_db.locked_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 0

    # Retrying a single-item share with the same tg_file_unique_id must re-forward a live message.
    call_count_before_retry = call_count["n"]
    pkg_one = _make_native_package([{"hash": "nat1", "relay_msg_id": 10, "uid": "uid-111", "name": "a.mp4"}])
    svc._load_import_package_and_peer = AsyncMock(return_value=(pkg_one, relay_peer, False, None))

    retry_res = await svc.import_share(link_two)
    assert retry_res["success"] is True
    assert call_count["n"] == call_count_before_retry + 1
    new_fwd = fwd_repo.find_by_unique_id("uid-111")
    assert new_fwd is not None
    assert new_fwd["forward_msg_id"] == 801


@pytest.mark.asyncio
async def test_share_v2_rollback_preserves_forward_db_row_still_referenced_by_live_file(in_memory_db):
    async def _noop_forward(*args, **kwargs):
        return [SimpleNamespace(id=900)]

    svc, client, main_db, _forward_db, fwd_repo, _deleted, _fwd_chan = _build_share_env(in_memory_db, _noop_forward)

    FolderRepository(main_db)
    file_repo = FileRepository(main_db)
    with main_db.locked_connection() as conn:
        root_id = int(conn.execute("SELECT id FROM folders WHERE name = 'TDrive' LIMIT 1").fetchone()[0])

    shared_fwd_key = fwd_repo.add_forwarded_media(
        channel_index=1,
        forward_msg_id=555,
        src_chat_id=-100500,
        src_msg_id=55,
        media_type="video",
        file_size=1024,
        tg_file_unique_id="uid-shared-live",
    )
    file_repo.add_file(
        root_id,
        "live.mp4",
        1700000000.0,
        file_hash="hash_live_shared",
        size=1024.0,
        forward_key=shared_fwd_key,
    )

    observed_batch_depths = []
    orig_count = file_repo.count_files_by_forward_key

    def _spy_count(fk):
        observed_batch_depths.append(_forward_db._batch_depth)
        return orig_count(fk)

    from unittest.mock import patch

    with patch(
        "core_app.application.share.share_service.FileRepository.count_files_by_forward_key", side_effect=_spy_count
    ):
        await svc._rollback_failed_import(
            client,
            rollback_msgs_by_group=defaultdict(list),
            inserted_file_ids=[],
            rollback_fwd_keys=[shared_fwd_key],
        )
    assert observed_batch_depths == [0]
    still_there = fwd_repo.get_media_by_key(shared_fwd_key)
    assert still_there is not None
    assert still_there["forward_msg_id"] == 555
