"""Critical end-to-end user flow tests wired through TDriveService and Bridge."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from core_app.application.file_system.preview_cache_manager import PreviewCacheManager
from core_app.core import crypto_handler as cr
from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository
from core_app.infrastructure.database.main_db.repositories.folder_repository import FolderRepository
from core_app.infrastructure.local_fs import file_processor as fp
from core_app.infrastructure.telegram import telegram_comms


def _await_bridge_signal(web_bridge, signal, trigger_fn, request_id: str, timeout: float = 5.0) -> dict:
    """Invoke an async Bridge slot and wait for its matching signal payload."""
    results: dict[str, dict] = {}
    loop = web_bridge.shared_state.loop

    def _on_result(payload: dict) -> None:
        if isinstance(payload, dict) and payload.get("request_id") == request_id:
            results[request_id] = payload.get("data") or {}

    signal.connect(_on_result)
    try:
        trigger_fn(request_id)

        async def _wait_until_ready() -> dict:
            deadline = loop.time() + timeout
            while request_id not in results:
                if loop.time() >= deadline:
                    raise TimeoutError(f"Timed out waiting for bridge signal ({request_id})")
                await asyncio.sleep(0.01)
            return results[request_id]

        return loop.run_until_complete(_wait_until_ready())
    finally:
        try:
            signal.disconnect(_on_result)
        except Exception:
            pass


def _await_bridge_query(web_bridge, trigger_fn, request_id: str, timeout: float = 5.0) -> dict:
    """Invoke an async Bridge slot and wait for its matching queryResultReady payload."""
    return _await_bridge_signal(web_bridge, web_bridge.bridge.queryResultReady, trigger_fn, request_id, timeout)


@pytest.mark.e2e
class TestCriticalUserFlows:
    """Offline E2E verification of TDrive's core Bridge, service, encrypted storage, and share pipelines."""

    def test_encrypted_chunk_service_listing_and_decrypt_roundtrip(self, web_bridge, in_memory_db, tmp_path):
        # Arrange: generate multi-chunk payload across chunk boundary
        original = b"TDrive-E2E-Payload-" * 6000
        src = tmp_path / "source.bin"
        dst = tmp_path / "restored.bin"
        src.write_bytes(original)

        file_hash = cr.hash_data(str(src))
        key = cr.generate_key(file_hash[:32], file_hash[-32:])
        encrypted_blob = cr.encrypt(original, key)
        chunk_hash = cr.hash_bytes(encrypted_blob)

        # Act 1: discover root folder via Bridge and persist folder & file metadata inside batch_write()
        tree = _await_bridge_query(
            web_bridge,
            lambda req_id: web_bridge.bridge.get_folder_tree_data_async(req_id),
            "e2e-tree-0",
        )
        root_id = tree["root_folder_id"] if isinstance(tree, dict) and "root_folder_id" in tree else 1
        main_db = in_memory_db.main_db
        folder_repo = FolderRepository(main_db)
        file_repo = FileRepository(main_db)
        with main_db.batch_write():
            folder_id = folder_repo.add_folder(root_id, "e2e_docs")
            file_id, _created = file_repo.add_file(
                folder_id=folder_id,
                name="source.bin",
                size=len(original),
                file_hash=file_hash,
                modif_date_ts=1_700_000_000.0,
                map_msg_id=(1 << 32) | 42,
            )

        # Act 2: list via Bridge async slot -> TDriveService -> DB, then decrypt blob back to disk
        listed = _await_bridge_query(
            web_bridge,
            lambda req_id: web_bridge.bridge.get_folder_contents(folder_id, req_id),
            "e2e-list-1",
        )
        dst.write_bytes(b"")
        fp.decrypt_bytes_and_write(
            encrypted_blob,
            str(dst),
            key,
            offset=0,
            file_hash=file_hash,
        )

        # Assert
        assert file_id > 0
        assert cr.hash_bytes(encrypted_blob) == chunk_hash
        assert dst.read_bytes() == original
        assert listed.get("success") is True
        assert [f["name"] for f in listed["files"]] == ["source.bin"]

    def test_share_link_encrypt_decrypt_and_preview_cache_lifecycle(
        self, web_bridge, in_memory_db, tmp_path, monkeypatch
    ):
        # Arrange: seed folder & file in main_db and mock relay channel Telegram I/O
        main_db = in_memory_db.main_db
        folder_repo = FolderRepository(main_db)
        file_repo = FileRepository(main_db)
        tree = _await_bridge_query(
            web_bridge,
            lambda req_id: web_bridge.bridge.get_folder_tree_data_async(req_id),
            "e2e-share-tree",
        )
        root_id = tree["root_folder_id"] if isinstance(tree, dict) and "root_folder_id" in tree else 1

        with main_db.batch_write():
            folder_id = folder_repo.add_folder(root_id, "shared_docs")
            file_id, _ = file_repo.add_file(
                folder_id=folder_id,
                name="shared-report.pdf",
                size=2048,
                file_hash="a" * 64,
                modif_date_ts=1_700_000_000.0,
                map_msg_id=(1 << 32) | 100,
            )

        relay_id = -100999888
        web_bridge.shared_state.api_id = 123456
        web_bridge.shared_state.group_id = -100111222
        web_bridge.shared_state.group_id_map[1] = -100111222

        file_map_data = {
            str(file_id): {
                "c": [[1, (1 << 32) | 100, "b" * 64]],
                "m": {},
            }
        }
        stored_pkgs: dict[int, bytes] = {}
        deleted_batches: list[tuple[int, list[int]]] = []
        next_msg_id = 5000

        async def _fake_send_file(target, file=None, **_kwargs):
            nonlocal next_msg_id
            next_msg_id += 1
            raw = file.getvalue() if hasattr(file, "getvalue") else file.read()
            stored_pkgs[next_msg_id] = bytes(raw)
            return SimpleNamespace(id=next_msg_id)

        async def _fake_get_messages(_target, ids=None, **_kwargs):
            import gzip

            if ids is None:
                return []
            id_list = ids if isinstance(ids, list) else [ids]
            out = []
            for mid in id_list:
                if int(mid) == 100:
                    # Encrypted gzipped file-map message matching MetadataManager._decode_map_bytes_sync
                    map_key = cr.generate_key_from_api_id(str(web_bridge.shared_state.api_id))
                    enc_map = cr.encrypt(gzip.compress(json.dumps(file_map_data).encode("utf-8")), map_key)
                    out.append(SimpleNamespace(id=100, text=None, download_media=AsyncMock(return_value=enc_map)))
                else:
                    blob = stored_pkgs.get(int(mid))
                    if blob is None:
                        out.append(None)
                    else:
                        out.append(SimpleNamespace(id=int(mid), download_media=AsyncMock(return_value=blob)))
            return out if isinstance(ids, list) else out[0]

        client = web_bridge.shared_state.client
        client.send_file = AsyncMock(side_effect=_fake_send_file)
        client.get_messages = AsyncMock(side_effect=_fake_get_messages)
        client.get_me = AsyncMock(
            return_value=SimpleNamespace(id=777, first_name="Alice", last_name="", username="alice")
        )
        client.download_profile_photo = AsyncMock(return_value=None)

        monkeypatch.setattr(telegram_comms, "get_or_create_relay_channel", AsyncMock(return_value=relay_id))
        monkeypatch.setattr(
            telegram_comms,
            "get_or_export_channel_invite",
            AsyncMock(return_value=("https://t.me/+INVITEHASH123", "INVITEHASH123")),
        )
        monkeypatch.setattr(telegram_comms, "join_relay_channel", AsyncMock(return_value=relay_id))
        monkeypatch.setattr(
            telegram_comms,
            "forward_messages_batched",
            AsyncMock(side_effect=lambda _c, _src, _dst, msg_ids, **_kw: [8000 + i for i, _ in enumerate(msg_ids)]),
        )
        monkeypatch.setattr(
            telegram_comms,
            "delete_messages_batched",
            AsyncMock(side_effect=lambda _c, chan_id, mids: deleted_batches.append((int(chan_id), list(mids)))),
        )

        bridge = web_bridge.bridge
        # Act 1: create_share_async -> get_shares_async -> preview_share_async -> import_share_async -> delete_share_async
        created = _await_bridge_signal(
            web_bridge,
            bridge.share_operation_finished,
            lambda req_id: bridge.create_share_async(json.dumps([{"id": folder_id, "type": "folder"}]), req_id),
            "e2e-share-create",
        )
        assert created.get("success") is True
        share_rec = created["share"]
        share_link = share_rec.get("share_token") or share_rec["token"]
        share_id = share_rec["id"]
        assert share_link.startswith("tdrive://s/")

        listed_shares = _await_bridge_query(
            web_bridge, lambda req_id: bridge.get_shares_async(req_id), "e2e-share-list"
        )
        assert listed_shares.get("success") is True
        assert [s["id"] for s in listed_shares["shares"]] == [share_id]

        previewed = _await_bridge_signal(
            web_bridge,
            bridge.share_operation_finished,
            lambda req_id: bridge.preview_share_async(share_link, req_id),
            "e2e-share-preview",
        )
        assert previewed.get("success") is True
        assert previewed["file_count"] == 1

        imported = _await_bridge_signal(
            web_bridge,
            bridge.share_operation_finished,
            lambda req_id: bridge.import_share_async(share_link, req_id),
            "e2e-share-import",
        )
        assert imported.get("success") is True

        deleted = _await_bridge_signal(
            web_bridge,
            bridge.share_operation_finished,
            lambda req_id: bridge.delete_share_async(share_id, req_id),
            "e2e-share-delete",
        )
        assert deleted.get("success") is True
        assert deleted_batches

        listed_after = _await_bridge_query(
            web_bridge, lambda req_id: bridge.get_shares_async(req_id), "e2e-share-list-after"
        )
        assert listed_after.get("shares") == []

        # Act 2: verify PreviewCacheManager encrypted put/get/clear_all lifecycle
        pcm = PreviewCacheManager(
            db_path=str(tmp_path / "e2e_preview.db"),
            max_total_cache_bytes=4096,
            min_free_disk_bytes=0,
        )
        try:
            blob = share_link.encode("utf-8")
            assert pcm.put(7, blob, "document_preview", "share-hash-7", len(blob), compress=False) is True
            cached = pcm.get(7, expected_hash="share-hash-7")
            assert cached is not None
            assert cached["data"] == blob

            cleared = pcm.clear_all()
            assert cleared["cleared_entries"] == 1
            assert pcm.get(7, expected_hash="share-hash-7") is None
        finally:
            pcm.close()

    def test_bridge_folder_crud_and_service_shutdown_drains_background_tasks(self, web_bridge):
        # Arrange: discover root folder via real Bridge async slot
        tree = _await_bridge_query(
            web_bridge,
            lambda req_id: web_bridge.bridge.get_folder_tree_data_async(req_id),
            "e2e-tree-1",
        )
        root_id = tree["root_folder_id"] if isinstance(tree, dict) and "root_folder_id" in tree else 1

        # Act 1: create -> rename -> delete -> restore folder through Bridge async slots
        created = _await_bridge_query(
            web_bridge,
            lambda req_id: web_bridge.bridge.create_folder_async(root_id, "e2e_lifecycle", req_id),
            "e2e-create-1",
        )
        assert created.get("success") is True

        initial_list = _await_bridge_query(
            web_bridge,
            lambda req_id: web_bridge.bridge.get_folder_contents(root_id, req_id),
            "e2e-list-after-create",
        )
        matches = [f for f in initial_list.get("folders", []) if f["name"] == "e2e_lifecycle"]
        assert len(matches) == 1
        folder_id = matches[0]["id"]

        renamed = _await_bridge_query(
            web_bridge,
            lambda req_id: web_bridge.bridge.rename_item_async(folder_id, "e2e_renamed", "folder", req_id),
            "e2e-rename-1",
        )
        assert renamed.get("success") is True

        deleted = _await_bridge_query(
            web_bridge,
            lambda req_id: web_bridge.bridge.delete_items_async([{"id": folder_id, "type": "folder"}], req_id),
            "e2e-delete-1",
        )
        assert deleted.get("success") is True

        restored = _await_bridge_query(
            web_bridge,
            lambda req_id: web_bridge.bridge.restore_items_async([{"id": folder_id, "type": "folder"}], req_id),
            "e2e-restore-1",
        )
        assert restored.get("success") is True

        # Verify folder is back in root listing
        listed = _await_bridge_query(
            web_bridge,
            lambda req_id: web_bridge.bridge.get_folder_contents(root_id, req_id),
            "e2e-list-root",
        )
        assert "e2e_renamed" in [f["name"] for f in listed.get("folders", [])]

        # Act 2: schedule a real SharedState background task and verify shutdown drains cleanly
        started = asyncio.Event()

        async def _bg_worker():
            started.set()
            await asyncio.sleep(30)

        async def _spawn_and_drain():
            task = web_bridge.shared_state.create_background_task(_bg_worker())
            assert task is not None
            await asyncio.wait_for(started.wait(), timeout=2.0)
            await web_bridge.service.close()
            assert task.done()
            assert len(web_bridge.shared_state.background_tasks) == 0

        web_bridge.shared_state.loop.run_until_complete(_spawn_and_drain())
