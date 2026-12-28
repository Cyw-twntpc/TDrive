"""Regression tests for the 2026-12-08 audit report fixes (P1, P2-1..P2-4, P3-2..P3-7, P4-2, P4-3)."""

import asyncio
from collections import defaultdict
import sqlite3
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from core_app.application.share.share_service import ShareService
from core_app.application.transfer.strategies.upload_strategy import UploadStrategy, _to_extended_path
from core_app.application.transfer.transfer_service import TransferService
from core_app.core import errors
from core_app.core.errors import ErrorCode
from core_app.core.shared_state import SharedState
from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository
from core_app.infrastructure.database.main_db.repositories.folder_repository import FolderRepository
from core_app.infrastructure.telegram.bot_manager import BotManager
from core_app.presentation.web_bridge.api_bridge import Bridge


class TestP1RemoveTransferHistoryOrphanCleanup:
    @pytest.mark.asyncio
    async def test_remove_transfer_history_async_deletes_unreferenced_chunks_and_preserves_on_failure(
        self, in_memory_db
    ):
        state = SharedState()
        state.group_id = -100111
        state.active_group_index = 1
        state.group_id_map = {1: -100111}
        mock_client = MagicMock()
        mock_client.delete_messages = AsyncMock()
        state.client = mock_client

        svc = TransferService(
            shared_state=state,
            thumb_manager=MagicMock(),
            metadata_manager=MagicMock(),
        )
        svc.watcher = MagicMock()
        svc.controller = MagicMock()

        # Case 1: Incomplete upload -> deletes unreferenced orphan chunks, skips referenced hash & completed child
        referenced_hash = "ref_" + "a" * 60
        in_memory_db.main_db._get_conn().execute("INSERT INTO files (hash, size) VALUES (?, ?)", (referenced_hash, 123))
        in_memory_db.main_db._get_conn().commit()

        incomplete_folder_task = {
            "task_id": "t_incomplete",
            "type": "upload",
            "status": "paused",
            "is_folder": True,
            "child_tasks": {
                "c1": {
                    "status": "failed",
                    "file_hash": "orphan_hash_1",
                    "split_files_info": [[1, (1 << 32) | 10, "h1"], [2, (1 << 32) | 11, "h2"]],
                    "preview_msg_id": (1 << 32) | 12,
                },
                "c2": {
                    "status": "completed",
                    "file_hash": "completed_hash",
                    "split_files_info": [[1, (1 << 32) | 20, "h3"]],
                },
                "c3": {
                    "status": "paused",
                    "file_hash": referenced_hash,
                    "split_files_info": [[1, (1 << 32) | 30, "h4"]],
                },
            },
        }
        svc.controller.get_task.return_value = incomplete_folder_task

        with patch("core_app.core.utils.ensure_client_connected", AsyncMock(return_value=mock_client)):
            res = await svc.remove_transfer_history_async("t_incomplete")

        assert res == {"success": True}
        mock_client.delete_messages.assert_awaited_once()
        gid, raw_ids = mock_client.delete_messages.await_args.args
        assert gid == -100111
        assert set(raw_ids) == {10, 11, 12}
        svc.controller.remove_task.assert_called_once_with("t_incomplete")
        svc.watcher.remove_watch.assert_called_once_with("t_incomplete")

        # Case 2: Completed upload -> never deletes Telegram messages
        mock_client.delete_messages.reset_mock()
        svc.controller.remove_task.reset_mock()
        svc.controller.get_task.return_value = {
            "task_id": "t_done",
            "type": "upload",
            "status": "completed",
            "split_files_info": [[1, (1 << 32) | 40, "h5"]],
        }
        res_done = await svc.remove_transfer_history_async("t_done")
        assert res_done == {"success": True}
        mock_client.delete_messages.assert_not_awaited()
        svc.controller.remove_task.assert_called_once_with("t_done")

        # Case 3: Offline when removing incomplete upload with orphans -> preserves DB record for retry
        svc.controller.remove_task.reset_mock()
        svc.controller.get_task.return_value = {
            "task_id": "t_offline",
            "type": "upload",
            "status": "failed",
            "file_hash": "orphan_hash_2",
            "split_files_info": [[1, (1 << 32) | 50, "h6"]],
        }
        with patch("core_app.core.utils.ensure_client_connected", AsyncMock(return_value=None)):
            res_offline = await svc.remove_transfer_history_async("t_offline")
        assert res_offline == {"success": False, "error_code": ErrorCode.CONNECTION_FAILED}
        svc.controller.remove_task.assert_not_called()


class TestP2OfflineLocalOpsAndDbBoundaries:
    @pytest.mark.asyncio
    async def test_local_db_operations_succeed_offline(self, web_bridge, in_memory_db):
        file_service = web_bridge.service._file_service
        folder_repo = FolderRepository(in_memory_db.main_db)
        root_id = folder_repo.add_folder(None, "OfflineRoot")
        target_id = folder_repo.add_folder(root_id, "TargetDir")

        try:
            with patch("core_app.core.utils.ensure_client_connected", AsyncMock(return_value=None)):
                create_res = await file_service.create_folder(root_id, "CreatedOffline")
                assert create_res == {"success": True}

                contents = folder_repo.get_folder_contents(root_id)
                created = next(f for f in contents["folders"] if f["name"] == "CreatedOffline")

                rename_res = await file_service.rename_item(created["id"], "RenamedOffline", "folder")
                assert rename_res == {"success": True}

                move_res = await file_service.move_items([{"id": created["id"], "type": "folder"}], target_id)
                assert move_res["success"] is True
                assert move_res["moved"] == 1

                del_res = await file_service.delete_items([{"id": created["id"], "type": "folder"}])
                assert del_res == {"success": True}

                restore_res = await file_service.restore_items([{"id": created["id"], "type": "folder"}])
                assert restore_res == {"success": True}

                # Permanent cloud deletions must still enforce connection
                perm_res = await file_service.delete_items_permanently([{"id": created["id"], "type": "folder"}])
                assert perm_res == {"success": False, "error_code": ErrorCode.CONNECTION_FAILED}
                empty_res = await file_service.empty_trash()
                assert empty_res == {"success": False, "error_code": ErrorCode.CONNECTION_FAILED}
        finally:
            file_service.defrag_worker.stop()

    def test_main_and_share_batch_write_isolate_external_tx_and_nested_savepoints(self, in_memory_db):
        for db, table, col in (
            (in_memory_db.main_db, "folders", "name"),
            (in_memory_db.share_db, "relay_files", "file_hash"),
        ):
            conn = db._get_conn()
            # 1. Nested batch_write failure rolls back inner writes and restores score
            db.sync_manager.add_change = MagicMock()
            with db.batch_write():
                cur = conn.cursor()
                if table == "folders":
                    db._execute_write(
                        cur, "INSERT INTO folders (name, parent_id) VALUES (?, NULL)", ("OuterOk",), score=2
                    )
                else:
                    db._execute_write(
                        cur,
                        "INSERT INTO relay_files (file_hash, size, relay_chunk_msg_ids_json, created_at) VALUES (?, 1, '[]', 1.0)",
                        ("outer_hash",),
                        score=2,
                    )
                with pytest.raises(RuntimeError, match="inner boom"):
                    with db.batch_write():
                        if table == "folders":
                            db._execute_write(
                                cur, "INSERT INTO folders (name, parent_id) VALUES (?, NULL)", ("InnerFail",), score=5
                            )
                        else:
                            db._execute_write(
                                cur,
                                "INSERT INTO relay_files (file_hash, size, relay_chunk_msg_ids_json, created_at) VALUES (?, 1, '[]', 1.0)",
                                ("inner_hash",),
                                score=5,
                            )
                        raise RuntimeError("inner boom")

            rows = [r[0] for r in conn.execute(f"SELECT {col} FROM {table}").fetchall()]
            if table == "folders":
                assert "OuterOk" in rows and "InnerFail" not in rows
            else:
                assert "outer_hash" in rows and "inner_hash" not in rows
            db.sync_manager.add_change.assert_called_once_with(2)

            # 2. Pre-existing external transaction is isolated via savepoint and NOT committed/rolled back by batch_write
            conn.execute(
                "INSERT INTO folders (name, parent_id) VALUES (?, NULL)"
                if table == "folders"
                else "INSERT INTO relay_files (file_hash, size, relay_chunk_msg_ids_json, created_at) VALUES (?, 1, '[]', 1.0)",
                ("ExternalPending",) if table == "folders" else ("external_pending",),
            )
            assert conn.in_transaction
            with pytest.raises(RuntimeError, match="batch fail"):
                with db.batch_write():
                    cur = conn.cursor()
                    if table == "folders":
                        db._execute_write(
                            cur, "INSERT INTO folders (name, parent_id) VALUES (?, NULL)", ("BatchFail",), score=1
                        )
                    else:
                        db._execute_write(
                            cur,
                            "INSERT INTO relay_files (file_hash, size, relay_chunk_msg_ids_json, created_at) VALUES (?, 1, '[]', 1.0)",
                            ("batch_fail_hash",),
                            score=1,
                        )
                    raise RuntimeError("batch fail")

            # ExternalPending must still be present (in_transaction preserved, not wiped by outer rollback)
            assert conn.in_transaction
            rows_after = [r[0] for r in conn.execute(f"SELECT {col} FROM {table}").fetchall()]
            if table == "folders":
                assert "ExternalPending" in rows_after and "BatchFail" not in rows_after
            else:
                assert "external_pending" in rows_after and "batch_fail_hash" not in rows_after
            conn.commit()


class TestP24BridgeTimeoutAndP3Fixes:
    def test_bridge_retired_sync_wait_primitives(self):
        loop = asyncio.new_event_loop()
        try:
            bridge = Bridge(tdrive_service=MagicMock(), loop=loop, attach_runtime_callbacks=False)
            assert not hasattr(bridge, "_wait_for_async")
            assert not hasattr(bridge, "_async_call")
            assert not hasattr(bridge, "_is_busy")
        finally:
            loop.close()

    @pytest.mark.asyncio
    async def test_search_error_emits_search_failed_and_registers_bg_task(self, web_bridge, in_memory_db):
        file_repo = FileRepository(in_memory_db.main_db)
        with pytest.raises(sqlite3.OperationalError):
            with patch.object(file_repo, "_get_conn", side_effect=sqlite3.OperationalError("fts syntax")):
                file_repo.search_db_items("term", 1, lambda _b: None)

        events = []
        file_service = web_bridge.service._file_service
        try:
            with patch.object(FileRepository, "search_db_items", side_effect=sqlite3.OperationalError("fts error")):
                await file_service.search_db_items(1, "term", events.append, "req_err_1")
            assert events == [
                {"request_id": "req_err_1", "type": "error", "data": {"error_code": errors.ErrorCode.SEARCH_FAILED}}
            ]

            # Bridge registers search task in _active_bg_tasks for cancel_request
            running_loop = asyncio.get_running_loop()
            svc = MagicMock()
            svc._shared_state = SharedState(loop=running_loop)
            bridge = Bridge(
                tdrive_service=svc,
                loop=running_loop,
                attach_runtime_callbacks=False,
            )
            started = asyncio.Event()

            async def _slow_search(*_args, **_kwargs):
                started.set()
                await asyncio.sleep(10)

            with patch.object(svc, "search_db_items", side_effect=_slow_search):
                bridge.search_db_items(1, "q", "req_cancel_1")
                await asyncio.wait_for(started.wait(), timeout=2.0)
                assert "req_cancel_1" in bridge._active_bg_tasks
                task = bridge._active_bg_tasks["req_cancel_1"]
                assert bridge.cancel_request("req_cancel_1") is True
                await asyncio.gather(task, return_exceptions=True)
                await asyncio.sleep(0)
                assert "req_cancel_1" not in bridge._active_bg_tasks
        finally:
            file_service.defrag_worker.stop()

    @pytest.mark.asyncio
    async def test_upload_strategy_extended_path_failed_items_and_merged_thumbnails(self, tmp_path):
        with patch("os.name", "nt"), patch("os.path.abspath", side_effect=lambda p: p):
            assert _to_extended_path(r"C:\a\b") == r"\\?\C:\a\b"
            assert _to_extended_path(r"\\?\C:\a\b") == r"\\?\C:\a\b"
            assert _to_extended_path(r"\\server\share\dir") == r"\\?\UNC\server\share\dir"

        ctx = MagicMock()
        ctx.shared_state = MagicMock(group_id=-1001, api_id=123, active_tasks={})
        ctx.semaphore = asyncio.Semaphore(1)
        ctx._active_sub_tasks = defaultdict(set)
        ctx._trigger_folder_refresh = MagicMock()
        ctx.sync_sleep_inhibition = MagicMock()
        ctx.db = MagicMock()
        ctx.db.sync_manager = MagicMock()
        ctx.controller = MagicMock()
        ctx.controller.add_upload_task_async = AsyncMock()
        ctx.controller.set_file_hash_async = AsyncMock()
        ctx.metadata_manager = MagicMock()
        ctx.metadata_manager.sync_db_to_cloud = AsyncMock()
        ctx.metadata_manager.update_folder_thumbnails = AsyncMock()
        ctx.thumb_manager = MagicMock()
        ctx.pack_publisher = None

        strategy = UploadStrategy(ctx)
        missing_file = str(tmp_path / "does_not_exist.bin")
        progress = MagicMock()

        with patch("core_app.core.utils.ensure_client_connected", AsyncMock(return_value=MagicMock())):
            await strategy.upload_files(1, [{"task_id": "t_missing", "local_path": missing_file}], progress)

        ctx.controller.add_upload_task_async.assert_not_awaited()
        progress.assert_called_once()
        assert progress.call_args.args[4] == "failed"
        assert progress.call_args.kwargs["error_code"] == ErrorCode.PATH_NOT_FOUND

        # P3-5: _upload_single_file failure reports known total_size instead of 0
        existing = tmp_path / "fail.bin"
        existing.write_bytes(b"12345678")
        ctx.controller.queue_repo = MagicMock()
        ctx.controller.queue_repo.get_main_task_status.return_value = "queued"
        ctx.controller.queue_repo.get_progress_parts.return_value = []
        ctx.controller.mark_sub_task_failed_async = AsyncMock()
        ctx.watcher = MagicMock()
        progress_fail = MagicMock()
        with patch("core_app.core.crypto_handler.hash_data", side_effect=RuntimeError("boom")):
            await strategy._upload_single_file(
                MagicMock(), "t1", "t1", str(existing), 1, progress_fail, known_total_size=8, is_new_task=True
            )
        failed_calls = [c for c in progress_fail.call_args_list if len(c.args) >= 5 and c.args[4] == "failed"]
        assert failed_calls and failed_calls[-1].args[3] == 8

        # P4-3: _finalize_thumbnails_batch merges same-folder thumbnails into one update call
        ctx.controller.queue_repo.get_task_thumbnails.side_effect = [
            [{"target_folder_id": 10, "file_id": 101, "thumbnail_blob": b"a"}],
            [{"target_folder_id": 10, "file_id": 102, "thumbnail_blob": b"b"}],
        ]
        await strategy._finalize_thumbnails_batch(MagicMock(), ["t_a", "t_b"])
        ctx.metadata_manager.update_folder_thumbnails.assert_awaited_once()
        merged_map = ctx.metadata_manager.update_folder_thumbnails.await_args.args[3]
        assert merged_map == {101: b"a", 102: b"b"}
        assert ctx.controller.queue_repo.delete_task_thumbnails.call_count == 2

    @pytest.mark.asyncio
    async def test_finalize_thumbnails_retains_queue_rows_when_cloud_update_returns_false(self):
        ctx = MagicMock()
        ctx.shared_state.group_id = -100123
        ctx.thumb_manager = MagicMock()
        ctx.pack_publisher = None
        ctx.controller.queue_repo = MagicMock()
        ctx.controller.queue_repo.get_task_thumbnails.return_value = [
            {"target_folder_id": 10, "file_id": 101, "thumbnail_blob": b"a"}
        ]
        ctx.metadata_manager.update_folder_thumbnails = AsyncMock(return_value=False)

        strategy = UploadStrategy(ctx)
        await strategy._finalize_thumbnails(MagicMock(), "t_single")
        ctx.controller.queue_repo.delete_task_thumbnails.assert_not_called()

        ctx.controller.queue_repo.get_task_thumbnails.side_effect = [
            [{"target_folder_id": 10, "file_id": 101, "thumbnail_blob": b"a"}],
            [{"target_folder_id": 20, "file_id": 102, "thumbnail_blob": b"b"}],
        ]
        ctx.metadata_manager.update_folder_thumbnails = AsyncMock(side_effect=[False, True])
        await strategy._finalize_thumbnails_batch(MagicMock(), ["t_fail", "t_ok"])
        ctx.controller.queue_repo.delete_task_thumbnails.assert_called_once_with("t_ok")

    @pytest.mark.asyncio
    async def test_share_rollback_reraises_cancelled_and_bot_manager_skips_bad_token(self):
        share_svc = ShareService.__new__(ShareService)
        share_svc.shared_state = MagicMock()

        async def _slow_del(*_args, **_kwargs):
            await asyncio.sleep(5)

        with patch("core_app.infrastructure.telegram.telegram_comms.delete_messages_batched", side_effect=_slow_del):
            task = asyncio.create_task(share_svc._rollback_failed_import(MagicMock(), {-100999: [1, 2]}, []))
            await asyncio.sleep(0.02)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        bm = BotManager.__new__(BotManager)
        bm._click_bot_button = AsyncMock(return_value=10)
        bm._get_token_and_navigate_back = AsyncMock(return_value=("malformed_token_no_colon", 99))
        bm.add_bot = MagicMock()
        next_id = await bm._recover_missing_bot(
            SharedState(), 1, [{"username": "bad_bot", "callback_data": b"x"}], "bad_bot"
        )
        assert next_id == 99
        bm.add_bot.assert_not_called()

    def test_folder_repository_get_folder_contents_ordered_and_paginated(self, in_memory_db):
        folder_repo = FolderRepository(in_memory_db.main_db)
        file_repo = FileRepository(in_memory_db.main_db)
        parent = folder_repo.add_folder(None, "PaginateRoot")
        folder_repo.add_folder(parent, "z_dir")
        folder_repo.add_folder(parent, "A_dir")
        file_repo.add_file(parent, "z_file.txt", 1.0, file_hash="h1" * 32, size=10)
        file_repo.add_file(parent, "a_file.txt", 1.0, file_hash="h2" * 32, size=10)

        full = folder_repo.get_folder_contents(parent)
        assert [f["name"] for f in full["folders"]] == ["A_dir", "z_dir"]
        assert [f["name"] for f in full["files"]] == ["a_file.txt", "z_file.txt"]

        page1 = folder_repo.get_folder_contents(parent, limit=3, offset=0)
        assert [f["name"] for f in page1["folders"]] == ["A_dir", "z_dir"]
        assert [f["name"] for f in page1["files"]] == ["a_file.txt"]

        page2 = folder_repo.get_folder_contents(parent, limit=3, offset=3)
        assert page2["folders"] == []
        assert [f["name"] for f in page2["files"]] == ["z_file.txt"]

    @pytest.mark.asyncio
    async def test_forward_importer_format_ver_missing_name_native_and_strips_sb_v(self, in_memory_db):
        from core_app.application.share.forward_importer import (
            ShareForwardImportMixin,
            _resolve_imported_format_ver,
        )
        from core_app.core.app_info import APP_VERSION

        # Real share packages omit "name" from files_map entries; fail-safe to None unless proven upgraded.
        assert _resolve_imported_format_ver({}, "") is None
        assert _resolve_imported_format_ver({"res": "1920x1080"}, "") is None
        assert _resolve_imported_format_ver({"sb_parts": [1]}, "") == APP_VERSION
        assert _resolve_imported_format_ver({"sb_v": 1}, "") == APP_VERSION
        assert _resolve_imported_format_ver({}, "clip.mp4") is None
        assert _resolve_imported_format_ver({}, "notes.pdf") == APP_VERSION
        assert _resolve_imported_format_ver({"sb_parts": [1, 3]}, "clip.mp4") == APP_VERSION
        assert _resolve_imported_format_ver({"sb_v": 2}, "clip.mp4") == APP_VERSION

        main_db = in_memory_db.main_db
        file_repo = FileRepository(main_db)

        class _DummyImporter(ShareForwardImportMixin):
            pass

        importer = _DummyImporter()
        importer.main_db = main_db
        importer.shared_state = SharedState()
        importer.shared_state.api_id = 1
        importer.shared_state.group_id = -100111
        importer.shared_state.group_id_map = {1: -100111}
        importer.shared_state.active_group_index = 1
        importer.shared_state.current_group_msg_count = 0
        importer.shared_state.metadata_manager = MagicMock()
        importer.shared_state.metadata_manager.save_map_file = AsyncMock(return_value=(1 << 32) | 99)

        files_map = {
            "h_legacy": {"size": 100, "meta": {"res": "1280x720"}, "preview": None},
            "h_upgraded": {"size": 200, "meta": {"sb_parts": [1], "sb_v": 1, "moov": "faststart"}, "preview": None},
            "h_doc": {"size": 50, "name": "readme.pdf", "meta": {"sb_v": 1}, "preview": None},
        }
        newly_created, _existing = importer._insert_chunked_file_rows(
            file_repo,
            ["h_legacy", "h_upgraded", "h_doc"],
            files_map,
            {"h_legacy": None, "h_upgraded": None, "h_doc": None},
            {"h_legacy": None, "h_upgraded": None, "h_doc": None},
        )
        fid_by_hash = dict(newly_created)
        with main_db.locked_connection() as conn:
            vers = {row["id"]: row["format_ver"] for row in conn.execute("SELECT id, format_ver FROM files").fetchall()}
        assert vers[fid_by_hash["h_legacy"]] is None
        assert vers[fid_by_hash["h_upgraded"]] == APP_VERSION
        assert vers[fid_by_hash["h_doc"]] == APP_VERSION

        # Verify _upload_import_maps strips legacy sb_v from newly written chunk maps.
        with patch(
            "core_app.infrastructure.telegram.telegram_comms.check_and_rotate_group_if_needed",
            new_callable=AsyncMock,
        ):
            await importer._upload_import_maps(
                MagicMock(),
                file_repo,
                newly_created,
                {"h_legacy": [[1, 10, "p"]], "h_upgraded": [[1, 11, "p"]], "h_doc": [[1, 12, "p"]]},
                files_map,
                None,
            )
        for call in importer.shared_state.metadata_manager.save_map_file.call_args_list:
            payload = call.args[3]
            for entry in payload.values():
                assert "sb_v" not in entry["m"]

        # Native forwarded share import stamps APP_VERSION.
        importer._emit_progress = MagicMock()
        native_map = {
            "h_native": {
                "size": 300,
                "is_forwarded_native": True,
                "relay_msg_id": 77,
                "media_meta": {"media_type": "video", "tg_file_unique_id": "uid_n1"},
            }
        }
        hash_to_fid: dict[str, int] = {}
        with (
            patch(
                "core_app.application.ingest.forward_ingest_service.ForwardIngestService.ensure_active_forward_channel",
                AsyncMock(return_value={"channel_index": 1, "telegram_channel_id": -100333}),
            ),
            patch(
                "core_app.infrastructure.telegram.telegram_comms.forward_messages_batched",
                AsyncMock(return_value=[88]),
            ),
            patch(
                "core_app.infrastructure.database.forward_db.ForwardRepository.find_by_unique_id",
                return_value=None,
            ),
            patch(
                "core_app.infrastructure.database.forward_db.ForwardRepository.add_forwarded_media",
                return_value="fk_native_test",
            ),
        ):
            await importer._import_native_forwarded_files(
                MagicMock(),
                -100222,
                ["h_native"],
                native_map,
                file_repo,
                hash_to_fid,
                [],
                None,
                [],
                0,
                1,
                0,
                None,
            )
        with main_db.locked_connection() as conn:
            native_row = conn.execute(
                "SELECT format_ver FROM files WHERE id = ?", (hash_to_fid["h_native"],)
            ).fetchone()
        assert native_row["format_ver"] == APP_VERSION
