import pytest
import asyncio
import os
from collections import defaultdict
from unittest.mock import MagicMock, AsyncMock, patch

from core_app.application.transfer.strategies.upload_strategy import UploadStrategy
from core_app.core.errors import ErrorCode
from core_app.core.shared_state import SharedState


def _make_context(tmp_path):
    ctx = MagicMock()
    ctx.shared_state = MagicMock(spec=SharedState)
    ctx.shared_state.loop = MagicMock()
    ctx.shared_state.active_tasks = {}
    ctx.shared_state.background_tasks = set()
    ctx.shared_state.group_id = 12345
    ctx.shared_state.api_id = "12345678"
    ctx.shared_state.client = MagicMock()
    ctx.shared_state.client.is_connected = MagicMock(return_value=True)
    ctx.db = MagicMock()
    ctx.db.sync_manager = MagicMock()
    ctx.db.sync_manager._busy_count = 0
    ctx.controller = MagicMock()
    ctx.controller.add_upload_task_async = AsyncMock()
    ctx.controller.record_created_artifact_async = AsyncMock()
    ctx.controller.mark_failed_async = AsyncMock()
    ctx.controller.get_task_async = AsyncMock(return_value=None)
    ctx.controller.mark_sub_task_completed_async = AsyncMock()
    ctx.controller.mark_sub_task_failed_async = AsyncMock()
    ctx.controller.update_task_total_size_async = AsyncMock()
    ctx.controller.add_child_tasks_bulk_async = AsyncMock()
    ctx.controller.update_progress = MagicMock()
    ctx.controller.update_transferred_bytes = AsyncMock()
    ctx.controller.get_created_artifacts = MagicMock(return_value=[])
    ctx.controller.set_file_hash_async = AsyncMock()
    ctx.controller.set_preview_msg_id_async = AsyncMock()
    ctx.controller.queue_repo = MagicMock()
    ctx.controller.queue_repo.get_main_task_status = MagicMock(return_value="queued")
    ctx.file_repo = MagicMock()
    ctx.file_repo.add_file = MagicMock(return_value=(42, 100))
    ctx.file_repo.find_file_by_hash = MagicMock(return_value=None)
    ctx.folder_repo = MagicMock()
    ctx.metadata_manager = MagicMock()
    ctx.metadata_manager.get_file_chunks = AsyncMock(return_value=[])
    ctx.metadata_manager.handle_deletion = AsyncMock()
    ctx.metadata_manager.sync_db_to_cloud = AsyncMock()
    ctx.metadata_manager.process_file_transfer = AsyncMock()
    ctx.thumb_manager = MagicMock()
    ctx._active_sub_tasks = defaultdict(set)
    ctx._trigger_folder_refresh = MagicMock()
    ctx._normalize_path = lambda s, p: os.path.normpath(os.path.abspath(p))
    ctx._semaphore = asyncio.Semaphore(3)
    return ctx


def _make_progress_cb():
    calls = []

    def cb(*args, **kwargs):
        calls.append((args, kwargs))

    cb._calls = calls
    return cb


@pytest.mark.asyncio
class TestUploadStrategyFullFlow:
    @pytest.fixture(autouse=True)
    def setup(self, tmp_path):
        self.ctx = _make_context(tmp_path)
        self.strategy = UploadStrategy(self.ctx)
        self.tmp_path = tmp_path
        yield

    async def test_upload_single_file_full_pipeline(self):
        test_file = self.tmp_path / "test_upload.bin"
        test_file.write_bytes(b"Hello TDrive upload!" * 100)

        progress_cb = _make_progress_cb()
        mock_client = MagicMock()
        mock_client.send_file = AsyncMock(return_value=MagicMock(id=999))
        mock_client.is_connected = MagicMock(return_value=True)

        with patch(
            "core_app.application.transfer.strategies.upload_strategy.utils.ensure_client_connected",
            new_callable=AsyncMock,
            return_value=mock_client,
        ):
            with patch("core_app.application.transfer.strategies.upload_strategy.fp") as mock_fp:
                mock_fp.get_unique_filepath = MagicMock(side_effect=lambda d, n: os.path.join(d, n))
                mock_fp.CHUNK_SIZE = 512 * 1024
                mock_fp.stream_split_and_encrypt = MagicMock(return_value=[(1, b"chunk1", "hash1")])
                with patch("core_app.application.transfer.strategies.upload_strategy.crypto_handler") as mock_crypto:
                    mock_crypto.encrypt_chunk = MagicMock(side_effect=lambda data, key: data)
                    mock_crypto.hash_bytes = MagicMock(return_value="a" * 64)
                    mock_crypto.generate_key_from_api_id = MagicMock(return_value=b"\x00" * 32)
                    with patch(
                        "core_app.application.transfer.strategies.upload_strategy.extract_metadata",
                        return_value={"w_cnt": 0},
                    ):
                        await self.strategy._upload_single_file(
                            mock_client, "task-1", "sub-1", str(test_file), 1, progress_cb
                        )

        self.ctx.controller.set_file_hash_async.assert_called()

    async def test_upload_files_with_dedup_existing_hash(self):
        test_file = self.tmp_path / "dedup_test.txt"
        test_file.write_bytes(b"dedup content")

        progress_cb = _make_progress_cb()
        mock_client = MagicMock()
        mock_client.send_file = AsyncMock(return_value=MagicMock(id=100))
        mock_client.is_connected = MagicMock(return_value=True)

        with patch(
            "core_app.application.transfer.strategies.upload_strategy.utils.ensure_client_connected",
            new_callable=AsyncMock,
            return_value=mock_client,
        ):
            with patch("core_app.application.transfer.strategies.upload_strategy.fp") as mock_fp:
                mock_fp.get_unique_filepath = MagicMock(side_effect=lambda d, n: os.path.join(d, n))
                mock_fp.CHUNK_SIZE = 512 * 1024
                mock_fp.stream_split_and_encrypt = MagicMock(return_value=[(1, b"chunk1", "hash1")])
                with patch("core_app.application.transfer.strategies.upload_strategy.crypto_handler") as mock_crypto:
                    mock_crypto.encrypt_chunk = MagicMock(side_effect=lambda data, key: data)
                    mock_crypto.hash_bytes = MagicMock(return_value="a" * 64)
                    mock_crypto.generate_key_from_api_id = MagicMock(return_value=b"\x00" * 32)
                    with patch(
                        "core_app.application.transfer.strategies.upload_strategy.extract_metadata",
                        return_value={"w_cnt": 0},
                    ):
                        await self.strategy._upload_single_file(
                            mock_client, "task-dedup", "sub-dedup", str(test_file), 1, progress_cb
                        )

        self.ctx.controller.set_file_hash_async.assert_called()

    async def test_upload_files_client_not_connected(self):
        test_file = self.tmp_path / "fail.txt"
        test_file.write_bytes(b"fail")

        progress_cb = _make_progress_cb()

        with patch(
            "core_app.application.transfer.strategies.upload_strategy.utils.ensure_client_connected",
            new_callable=AsyncMock,
            return_value=None,
        ):
            await self.strategy.upload_files(1, [{"task_id": "t1", "local_path": str(test_file)}], progress_cb)

        assert any("paused" in str(c) and ErrorCode.CONNECTION_FAILED in str(c) for c in progress_cb._calls)

    async def test_upload_0byte_file(self):
        test_file = self.tmp_path / "empty.txt"
        test_file.write_bytes(b"")

        progress_cb = _make_progress_cb()
        mock_client = MagicMock()
        mock_client.send_file = AsyncMock(return_value=MagicMock(id=100))
        mock_client.is_connected = MagicMock(return_value=True)

        with patch(
            "core_app.application.transfer.strategies.upload_strategy.utils.ensure_client_connected",
            new_callable=AsyncMock,
            return_value=mock_client,
        ):
            with patch("core_app.application.transfer.strategies.upload_strategy.fp") as mock_fp:
                mock_fp.get_unique_filepath = MagicMock(side_effect=lambda d, n: os.path.join(d, n))
                mock_fp.CHUNK_SIZE = 512 * 1024
                mock_fp.stream_split_and_encrypt = MagicMock(return_value=[])
                with patch("core_app.application.transfer.strategies.upload_strategy.crypto_handler") as mock_crypto:
                    mock_crypto.encrypt_chunk = MagicMock(side_effect=lambda data, key: data)
                    mock_crypto.hash_bytes = MagicMock(return_value="a" * 64)
                    mock_crypto.generate_key_from_api_id = MagicMock(return_value=b"\x00" * 32)
                    with patch(
                        "core_app.application.transfer.strategies.upload_strategy.extract_metadata",
                        return_value={"w_cnt": 0},
                    ):
                        await self.strategy._upload_single_file(
                            mock_client, "task-empty", "sub-empty", str(test_file), 1, progress_cb
                        )

        assert progress_cb._calls, "Expected progress callback invocations for 0-byte upload"
        assert "sub-empty" not in self.ctx._active_sub_tasks["task-empty"]

    async def test_upload_files_triggers_sync_busy(self):
        test_file = self.tmp_path / "busy_test.txt"
        test_file.write_bytes(b"busy" * 50)

        progress_cb = _make_progress_cb()
        mock_client = MagicMock()
        mock_client.send_file = AsyncMock(return_value=MagicMock(id=100))
        mock_client.is_connected = MagicMock(return_value=True)

        with patch(
            "core_app.application.transfer.strategies.upload_strategy.utils.ensure_client_connected",
            new_callable=AsyncMock,
            return_value=mock_client,
        ):
            with patch("core_app.application.transfer.strategies.upload_strategy.fp") as mock_fp:
                mock_fp.get_unique_filepath = MagicMock(side_effect=lambda d, n: os.path.join(d, n))
                mock_fp.CHUNK_SIZE = 512 * 1024
                mock_fp.stream_split_and_encrypt = MagicMock(return_value=[(1, b"chunk1", "hash1")])
                with patch("core_app.application.transfer.strategies.upload_strategy.crypto_handler") as mock_crypto:
                    mock_crypto.encrypt_chunk = MagicMock(side_effect=lambda data, key: data)
                    mock_crypto.hash_bytes = MagicMock(return_value="a" * 64)
                    mock_crypto.generate_key_from_api_id = MagicMock(return_value=b"\x00" * 32)
                    with patch(
                        "core_app.application.transfer.strategies.upload_strategy.extract_metadata",
                        return_value={"w_cnt": 0},
                    ):
                        await self.strategy.upload_files(
                            1, [{"task_id": "task-busy", "local_path": str(test_file)}], progress_cb
                        )

        self.ctx.db.sync_manager.set_busy.assert_any_call(True)
        self.ctx.db.sync_manager.set_busy.assert_any_call(False)

    async def test_upload_triggers_folder_refresh(self):
        test_file = self.tmp_path / "refresh_test.txt"
        test_file.write_bytes(b"refresh")

        progress_cb = _make_progress_cb()
        mock_client = MagicMock()
        mock_client.send_file = AsyncMock(return_value=MagicMock(id=100))
        mock_client.is_connected = MagicMock(return_value=True)

        with patch(
            "core_app.application.transfer.strategies.upload_strategy.utils.ensure_client_connected",
            new_callable=AsyncMock,
            return_value=mock_client,
        ):
            with patch("core_app.application.transfer.strategies.upload_strategy.fp") as mock_fp:
                mock_fp.get_unique_filepath = MagicMock(side_effect=lambda d, n: os.path.join(d, n))
                mock_fp.CHUNK_SIZE = 512 * 1024
                mock_fp.stream_split_and_encrypt = MagicMock(return_value=[(1, b"chunk1", "hash1")])
                with patch("core_app.application.transfer.strategies.upload_strategy.crypto_handler") as mock_crypto:
                    mock_crypto.encrypt_chunk = MagicMock(side_effect=lambda data, key: data)
                    mock_crypto.hash_bytes = MagicMock(return_value="a" * 64)
                    mock_crypto.generate_key_from_api_id = MagicMock(return_value=b"\x00" * 32)
                    with patch(
                        "core_app.application.transfer.strategies.upload_strategy.extract_metadata",
                        return_value={"w_cnt": 0},
                    ):
                        await self.strategy.upload_files(
                            7, [{"task_id": "task-refresh", "local_path": str(test_file)}], progress_cb
                        )

        self.ctx._trigger_folder_refresh.assert_called()

    async def test_upload_cleanup_removes_artifacts(self):
        task_info = {
            "task_id": "cleanup-task",
            "type": "upload",
            "created_artifacts": [
                {"artifact_type": "folder", "db_id": 10},
                {"artifact_type": "folder", "db_id": 20},
            ],
        }

        self.ctx.trash_repo = MagicMock()
        self.ctx.trash_repo.remove_folder = MagicMock(
            side_effect=lambda folder_id: [{"parent_id": 1, "msg_ids_to_delete": [folder_id + 100]}]
        )
        self.ctx.shared_state.client = MagicMock()
        self.ctx.shared_state.client.is_connected = MagicMock(return_value=True)
        self.ctx.shared_state.client.delete_messages = AsyncMock()
        self.ctx.shared_state.loop = asyncio.get_running_loop()

        with (
            patch(
                "core_app.application.transfer.strategies.upload_strategy.utils.ensure_client_connected",
                new_callable=AsyncMock,
                return_value=self.ctx.shared_state.client,
            ),
            patch.object(self.strategy, "collect_unreferenced_orphan_msg_ids", return_value=[]),
            patch.object(self.strategy, "delete_orphan_messages", new_callable=AsyncMock) as mock_del_orphans,
        ):
            await self.strategy.cleanup(task_info)

        self.ctx.trash_repo.remove_folder.assert_any_call(10)
        self.ctx.trash_repo.remove_folder.assert_any_call(20)
        self.ctx.metadata_manager.handle_deletion.assert_awaited_once()
        mock_del_orphans.assert_awaited_once_with(self.ctx.shared_state.client, [110, 120])
        self.ctx.db.sync_manager.set_busy.assert_any_call(True)
        self.ctx.db.sync_manager.set_busy.assert_any_call(False)
        self.ctx._trigger_folder_refresh.assert_called_once()

    async def test_upload_mixed_dedup_and_new(self):
        test_file1 = self.tmp_path / "new_file.txt"
        test_file1.write_bytes(b"new content")
        test_file2 = self.tmp_path / "existing_file.txt"
        test_file2.write_bytes(b"existing content")

        progress_cb = _make_progress_cb()
        mock_client = MagicMock()
        mock_client.send_file = AsyncMock(return_value=MagicMock(id=100))
        mock_client.is_connected = MagicMock(return_value=True)

        with patch(
            "core_app.application.transfer.strategies.upload_strategy.utils.ensure_client_connected",
            new_callable=AsyncMock,
            return_value=mock_client,
        ):
            with patch("core_app.application.transfer.strategies.upload_strategy.fp") as mock_fp:
                mock_fp.get_unique_filepath = MagicMock(side_effect=lambda d, n: os.path.join(d, n))
                mock_fp.CHUNK_SIZE = 512 * 1024
                mock_fp.stream_split_and_encrypt = MagicMock(return_value=[(1, b"chunk1", "hash1")])
                with patch("core_app.application.transfer.strategies.upload_strategy.crypto_handler") as mock_crypto:
                    mock_crypto.encrypt_chunk = MagicMock(side_effect=lambda data, key: data)
                    mock_crypto.hash_bytes = MagicMock(return_value="new_hash")
                    mock_crypto.generate_key_from_api_id = MagicMock(return_value=b"\x00" * 32)
                    with patch(
                        "core_app.application.transfer.strategies.upload_strategy.extract_metadata",
                        return_value={"w_cnt": 0},
                    ):
                        with patch("core_app.application.transfer.dispatcher.TransferDispatcher") as mock_disp:
                            mock_disp.dispatch_upload = AsyncMock(return_value=[(1, MagicMock(id=100), "hash1")])
                            for task_id, fpath in [("t-new", str(test_file1)), ("t-exist", str(test_file2))]:
                                await self.strategy._upload_single_file(
                                    mock_client, task_id, task_id, fpath, 1, progress_cb
                                )

        assert mock_disp.dispatch_upload.call_count >= 2
