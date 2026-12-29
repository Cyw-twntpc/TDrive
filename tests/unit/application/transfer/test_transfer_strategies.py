"""
Unit tests for UploadStrategy and DownloadStrategy.
Tests start() routing, upload_files, upload_folder_recursive, cleanup,
client-not-connected paths, and download cleanup (file deletion).
"""

import os
import asyncio
import tempfile
import shutil
from unittest.mock import MagicMock, AsyncMock, patch

import pytest

from core_app.application.transfer.strategies.upload_strategy import UploadStrategy
from core_app.application.transfer.strategies.download_strategy import DownloadStrategy
from core_app.core.errors import ErrorCode, ItemAlreadyExistsError


class FakeSyncManager:
    def __init__(self):
        self._busy = False
        self.set_busy = MagicMock(side_effect=self._set_busy)

    def _set_busy(self, value):
        self._busy = value


class FakeQueueRepo:
    def __init__(self):
        self.tasks = {}

    def get_main_task_status(self, task_id):
        return self.tasks.get(task_id, {}).get("status")

    def update_sub_task_status(self, sub_task_id, status, *args, **kwargs):
        pass

    def update_main_task_status(self, task_id, status, *args, **kwargs):
        if task_id in self.tasks:
            self.tasks[task_id]["status"] = status

    def add_progress_part(self, *args, **kwargs):
        pass

    def get_all_tasks(self, *args, **kwargs):
        return {"uploads": [], "downloads": []}

    def update_sub_task_hash(self, *args, **kwargs):
        pass

    def set_preview_msg_id(self, *args, **kwargs):
        pass

    def reset_zombie_tasks(self):
        pass

    def update_main_task_total_size(self, *args, **kwargs):
        pass

    def delete_task(self, *args, **kwargs):
        pass

    def create_main_task(self, data):
        self.tasks[data["task_id"]] = {"status": data.get("status", "queued"), **data}

    def create_sub_tasks_bulk(self, *args, **kwargs):
        pass

    def add_created_artifact(self, *args, **kwargs):
        pass

    def get_created_artifacts(self, *args, **kwargs):
        return []

    def pause_active_sub_tasks(self, *args, **kwargs):
        pass

    def add_task_thumbnail(self, *args, **kwargs):
        pass

    def get_task_thumbnails(self, *args, **kwargs):
        return []

    def delete_task_thumbnails(self, *args, **kwargs):
        pass

    def update_traffic(self, *args, **kwargs):
        pass

    def get_traffic_by_date(self, *args, **kwargs):
        return 0

    def get_task(self, task_id):
        return self.tasks.get(task_id)


def _mock_normalize_path(p):
    """Mimics real _normalize_path: strip Windows UNC prefix, normpath + abspath."""
    if not p:
        return ""
    p = p.replace(r"\\?\\", "").replace("\\\\?\\", "")
    return os.path.normpath(os.path.abspath(p))


@pytest.fixture
def mock_strategy_context():
    """
    Lightweight mock of TransferService used as `self.context` by both strategies.
    Provides all attributes accessed by UploadStrategy and DownloadStrategy.
    """
    ctx = MagicMock()
    ctx.db = MagicMock()
    ctx.db.sync_manager = FakeSyncManager()
    ctx.controller = MagicMock()
    ctx.controller.queue_repo = FakeQueueRepo()
    ctx.controller.add_upload_task_async = AsyncMock()
    ctx.controller.add_download_task_async = AsyncMock()
    ctx.controller.add_child_tasks_bulk_async = AsyncMock()
    ctx.controller.mark_sub_task_completed_async = AsyncMock()
    ctx.controller.mark_sub_task_failed_async = AsyncMock()
    ctx.controller.mark_failed_async = AsyncMock()
    ctx.controller.record_created_artifact_async = AsyncMock()
    ctx.controller.update_progress = MagicMock()
    ctx.controller.update_transferred_bytes = AsyncMock()
    ctx.controller.set_file_hash_async = AsyncMock()
    ctx.controller.set_preview_msg_id_async = AsyncMock()
    ctx.controller.get_task_async = AsyncMock(return_value=None)
    ctx.controller.update_task_total_size_async = AsyncMock()
    ctx.controller.reset_zombie_tasks = MagicMock()
    ctx.controller.get_created_artifacts = MagicMock(return_value=[])
    ctx.controller.get_incomplete_transfers = MagicMock(return_value={"uploads": [], "downloads": []})

    ctx.file_repo = MagicMock()
    ctx.file_repo.find_file_by_hash = MagicMock(return_value=None)
    ctx.file_repo.has_file_in_folder = MagicMock(return_value=False)
    ctx.file_repo.add_file = MagicMock(return_value=(1, 101))
    ctx.file_repo.get_file_details = MagicMock(return_value=None)

    ctx.folder_repo = MagicMock()
    ctx.folder_repo.add_folder = MagicMock(return_value=100)
    ctx.folder_repo.get_folder_contents = MagicMock(return_value={"folders": []})
    ctx.folder_repo.get_folder_contents_recursive = MagicMock(return_value=None)

    ctx.trash_repo = MagicMock()
    ctx.trash_repo.remove_file = MagicMock(return_value=None)
    ctx.trash_repo.remove_folder = MagicMock(return_value=[])

    ctx.metadata_manager = MagicMock()
    ctx.metadata_manager.sync_db_to_cloud = AsyncMock()
    ctx.metadata_manager.process_file_transfer = AsyncMock()
    ctx.metadata_manager.handle_deletion = AsyncMock()
    ctx.metadata_manager.update_folder_thumbnails = AsyncMock()
    ctx.metadata_manager.get_file_chunks = AsyncMock(return_value=[])

    ctx.thumb_manager = MagicMock()
    ctx.watcher = MagicMock()
    ctx.watcher.add_watch = MagicMock()

    ctx.shared_state = MagicMock()
    ctx.shared_state.group_id = 12345
    ctx.shared_state.api_id = 1
    ctx.shared_state.active_tasks = {}
    ctx.shared_state.background_tasks = set()

    ctx._semaphore = asyncio.Semaphore(5)
    ctx._active_sub_tasks = {}
    ctx._trigger_folder_refresh = MagicMock()
    ctx._normalize_path = MagicMock(side_effect=_mock_normalize_path)

    return ctx


# ──────────────────────────────────────────────────────────────────────────────
# UploadStrategy — start() routing
# ──────────────────────────────────────────────────────────────────────────────


class TestUploadStrategyStart:
    @pytest.mark.asyncio
    async def test_start_files_delegates_to_upload_files(self, mock_strategy_context):
        strategy = UploadStrategy(mock_strategy_context)
        with patch.object(strategy, "upload_files", new_callable=AsyncMock, return_value="files_ok") as m:
            result = await strategy.start("files", 1, [], lambda *a: None)
            m.assert_awaited_once()
            assert result == "files_ok"

    @pytest.mark.asyncio
    async def test_start_folder_delegates_to_upload_folder_recursive(self, mock_strategy_context):
        strategy = UploadStrategy(mock_strategy_context)
        with patch.object(strategy, "upload_folder_recursive", new_callable=AsyncMock, return_value="folder_ok") as m:
            result = await strategy.start("folder", 1, "/tmp/f", "t1", lambda *a: None)
            m.assert_awaited_once()
            assert result == "folder_ok"

    @pytest.mark.asyncio
    async def test_start_unknown_type_returns_none(self, mock_strategy_context):
        strategy = UploadStrategy(mock_strategy_context)
        result = await strategy.start("unknown")
        assert result is None


# ──────────────────────────────────────────────────────────────────────────────
# UploadStrategy — upload_files
# ──────────────────────────────────────────────────────────────────────────────


class TestUploadFiles:
    @pytest.mark.asyncio
    async def test_client_not_connected_marks_all_failed(self, mock_strategy_context):
        mock_strategy_context.shared_state = MagicMock()
        with patch("core_app.application.transfer.strategies.upload_strategy.utils") as mock_utils:
            mock_utils.ensure_client_connected = AsyncMock(return_value=None)
            strategy = UploadStrategy(mock_strategy_context)
            progress = MagicMock()
            items = [
                {"task_id": "t1", "local_path": "/a.txt"},
                {"task_id": "t2", "local_path": "/b.txt"},
            ]
            await strategy.upload_files(1, items, progress)
            assert progress.call_count == 2
            calls = {c[0][0]: c for c in progress.call_args_list}
            assert calls["t1"][0][4] == "paused"
            assert calls["t2"][0][4] == "paused"

    @pytest.mark.asyncio
    async def test_upload_files_registers_tasks_and_starts_gather(self, mock_strategy_context, tmp_path):
        test_file = tmp_path / "hello.txt"
        test_file.write_text("x" * 10)

        mock_client = AsyncMock()
        with patch("core_app.application.transfer.strategies.upload_strategy.utils") as mock_utils:
            mock_utils.ensure_client_connected = AsyncMock(return_value=mock_client)
            strategy = UploadStrategy(mock_strategy_context)
            with patch.object(strategy, "_upload_single_file", new_callable=AsyncMock, return_value=None) as single:
                progress = MagicMock()
                items = [{"task_id": "t1", "local_path": str(test_file)}]
                await strategy.upload_files(99, items, progress)
                mock_strategy_context.controller.add_upload_task_async.assert_awaited_once()
                single.assert_awaited_once()
                assert progress.call_args_list[0][0][4] == "queued"

    @pytest.mark.asyncio
    async def test_upload_files_catches_os_error_on_getsize(self, mock_strategy_context):
        mock_client = AsyncMock()
        with patch("core_app.application.transfer.strategies.upload_strategy.utils") as mock_utils:
            mock_utils.ensure_client_connected = AsyncMock(return_value=mock_client)
            strategy = UploadStrategy(mock_strategy_context)
            with patch.object(strategy, "_upload_single_file", new_callable=AsyncMock):
                progress = MagicMock()
                items = [{"task_id": "t_bad", "local_path": "/nonexistent_path_xyz"}]
                await strategy.upload_files(1, items, progress)
                mock_strategy_context.controller.add_upload_task_async.assert_not_awaited()
                progress.assert_called_once()
                assert progress.call_args.args[4] == "failed"
                assert progress.call_args.kwargs["error_code"] == ErrorCode.PATH_NOT_FOUND


# ──────────────────────────────────────────────────────────────────────────────
# UploadStrategy — upload_folder_recursive
# ──────────────────────────────────────────────────────────────────────────────


class TestUploadFolderRecursive:
    @pytest.mark.asyncio
    async def test_client_not_connected_marks_failed(self, mock_strategy_context):
        mock_strategy_context.pause_for_network_disconnect = MagicMock()
        with patch("core_app.application.transfer.strategies.upload_strategy.utils") as mock_utils:
            mock_utils.ensure_client_connected = AsyncMock(return_value=None)
            strategy = UploadStrategy(mock_strategy_context)
            progress = MagicMock()
            await strategy.upload_folder_recursive(1, "/tmp/fake", "task_f", progress)
            mock_strategy_context.pause_for_network_disconnect.assert_called_once()
            mock_strategy_context.controller.mark_failed_async.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_empty_folder_skips_upload(self, mock_strategy_context):
        empty_dir = tempfile.mkdtemp(prefix="tdrive_test_empty_")
        try:
            mock_client = AsyncMock()
            with patch("core_app.application.transfer.strategies.upload_strategy.utils") as mock_utils:
                mock_utils.ensure_client_connected = AsyncMock(return_value=mock_client)
                strategy = UploadStrategy(mock_strategy_context)
                with patch.object(strategy, "_upload_single_file", new_callable=AsyncMock) as single:
                    progress = MagicMock()
                    await strategy.upload_folder_recursive(1, empty_dir, "task_empty", progress)
                    single.assert_not_awaited()
                    mock_strategy_context.controller.add_upload_task_async.assert_awaited_once()
        finally:
            shutil.rmtree(empty_dir, ignore_errors=True)

    @pytest.mark.asyncio
    async def test_folder_with_files_delegates_to_single_file(self, mock_strategy_context):
        test_dir = tempfile.mkdtemp(prefix="tdrive_test_dir_")
        try:
            for name in ("a.txt", "b.txt"):
                with open(os.path.join(test_dir, name), "w") as f:
                    f.write("data")

            mock_client = AsyncMock()
            with patch("core_app.application.transfer.strategies.upload_strategy.utils") as mock_utils:
                mock_utils.ensure_client_connected = AsyncMock(return_value=mock_client)
                strategy = UploadStrategy(mock_strategy_context)
                with patch.object(strategy, "_upload_single_file", new_callable=AsyncMock, return_value=None) as single:
                    progress = MagicMock()
                    await strategy.upload_folder_recursive(1, test_dir, "task_f2", progress)
                    assert single.await_count == 2
        finally:
            shutil.rmtree(test_dir, ignore_errors=True)

    @pytest.mark.asyncio
    async def test_item_already_exists_reuses_existing_folder(self, mock_strategy_context):
        mock_strategy_context.folder_repo.add_folder.side_effect = ItemAlreadyExistsError("already exists")
        mock_strategy_context.folder_repo.get_folder_contents.return_value = {
            "folders": [{"id": 42, "name": "existing"}]
        }
        empty_dir = tempfile.mkdtemp(prefix="tdrive_test_existing_")
        try:
            mock_client = AsyncMock()
            with patch("core_app.application.transfer.strategies.upload_strategy.utils") as mock_utils:
                mock_utils.ensure_client_connected = AsyncMock(return_value=mock_client)
                strategy = UploadStrategy(mock_strategy_context)
                with patch.object(strategy, "_upload_single_file", new_callable=AsyncMock):
                    progress = MagicMock()
                    await strategy.upload_folder_recursive(1, empty_dir, "task_existing", progress)
                    mock_strategy_context.folder_repo.get_folder_contents.assert_called_once()
        finally:
            shutil.rmtree(empty_dir, ignore_errors=True)


# ──────────────────────────────────────────────────────────────────────────────
# UploadStrategy — cleanup
# ──────────────────────────────────────────────────────────────────────────────


class TestUploadCleanup:
    @pytest.mark.asyncio
    async def test_client_not_connected_skips_cleanup(self, mock_strategy_context):
        with patch("core_app.application.transfer.strategies.upload_strategy.utils") as mock_utils:
            mock_utils.ensure_client_connected = AsyncMock(return_value=None)
            strategy = UploadStrategy(mock_strategy_context)
            await strategy.cleanup({"task_id": "t1", "created_artifacts": []})
            assert mock_strategy_context.db.sync_manager._busy is False

    @pytest.mark.asyncio
    async def test_cleanup_removes_artifacts_and_sets_busy(self, mock_strategy_context):
        mock_client = AsyncMock()
        mock_strategy_context.shared_state.loop = asyncio.get_event_loop()
        with patch("core_app.application.transfer.strategies.upload_strategy.utils") as mock_utils:
            mock_utils.ensure_client_connected = AsyncMock(return_value=mock_client)
            strategy = UploadStrategy(mock_strategy_context)
            task_info = {
                "task_id": "t_clean",
                "created_artifacts": [{"artifact_type": "file", "db_id": 77}],
                "is_folder": False,
                "split_files_info": [[None, 999, None]],
            }
            mock_strategy_context.trash_repo.remove_file.return_value = {"parent_id": 10}
            mock_utils.decode_global_msg_id = MagicMock(side_effect=lambda gid: (1, gid))
            mock_strategy_context.shared_state.get_telegram_group_id = MagicMock(return_value=-1001234567890)
            await strategy.cleanup(task_info)
            mock_strategy_context.trash_repo.remove_file.assert_called_once_with(77)
            mock_strategy_context.metadata_manager.handle_deletion.assert_awaited_once()
            assert mock_strategy_context.db.sync_manager._busy is False

    @pytest.mark.asyncio
    async def test_cleanup_deletes_cloud_messages(self, mock_strategy_context):
        mock_client = AsyncMock()
        mock_strategy_context.shared_state.loop = asyncio.get_event_loop()
        with patch("core_app.application.transfer.strategies.upload_strategy.utils") as mock_utils:
            mock_utils.ensure_client_connected = AsyncMock(return_value=mock_client)
            strategy = UploadStrategy(mock_strategy_context)
            task_info = {
                "task_id": "t_msg",
                "created_artifacts": [],
                "is_folder": False,
                "split_files_info": [[None, 1001, None], [None, 1002, None]],
                "preview_msg_id": 2001,
            }
            mock_utils.decode_global_msg_id = MagicMock(side_effect=lambda gid: (1, gid))
            mock_strategy_context.shared_state.get_telegram_group_id = MagicMock(return_value=-1001234567890)
            await strategy.cleanup(task_info)
            mock_client.delete_messages.assert_awaited_once()
            deleted_ids = mock_client.delete_messages.call_args[0][1]
            assert set(deleted_ids) == {1001, 1002, 2001}


# ──────────────────────────────────────────────────────────────────────────────
# DownloadStrategy — start() routing
# ──────────────────────────────────────────────────────────────────────────────


class TestDownloadStrategyStart:
    @pytest.mark.asyncio
    async def test_start_delegates_to_download_items(self, mock_strategy_context):
        strategy = DownloadStrategy(mock_strategy_context)
        with patch.object(strategy, "download_items", new_callable=AsyncMock, return_value="dl_ok") as m:
            result = await strategy.start("items", [], "/tmp", lambda *a: None)
            m.assert_awaited_once()
            assert result == "dl_ok"


# ──────────────────────────────────────────────────────────────────────────────
# DownloadStrategy — download_items
# ──────────────────────────────────────────────────────────────────────────────


class TestDownloadItems:
    @pytest.mark.asyncio
    async def test_client_not_connected_returns_early(self, mock_strategy_context):
        with patch("core_app.application.transfer.strategies.download_strategy.utils") as mock_utils:
            mock_utils.ensure_client_connected = AsyncMock(return_value=None)
            strategy = DownloadStrategy(mock_strategy_context)
            progress = MagicMock()
            items = [{"task_id": "t1", "type": "file", "db_id": 1, "name": "a.txt"}]
            await strategy.download_items(items, "/tmp/dl", progress)
            mock_strategy_context.controller.add_download_task_async.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_file_item_not_found_marks_failed(self, mock_strategy_context):
        mock_client = AsyncMock()
        mock_strategy_context.controller.get_task_async = AsyncMock(return_value=None)
        with patch("core_app.application.transfer.strategies.download_strategy.utils") as mock_utils:
            mock_utils.ensure_client_connected = AsyncMock(return_value=mock_client)
            strategy = DownloadStrategy(mock_strategy_context)
            with patch.object(strategy, "_download_single_item", new_callable=AsyncMock) as single:
                progress = MagicMock()
                items = [{"task_id": "t_bad", "type": "file", "db_id": 999, "name": "missing.txt"}]
                await strategy.download_items(items, "/tmp/dl", progress)
                mock_strategy_context.file_repo.get_file_details.assert_called_with(999)
                progress.assert_called()
                assert progress.call_args[0][4] == "failed"
                single.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_folder_item_delegates_to_download_folder(self, mock_strategy_context):
        mock_client = AsyncMock()
        with patch("core_app.application.transfer.strategies.download_strategy.utils") as mock_utils:
            mock_utils.ensure_client_connected = AsyncMock(return_value=mock_client)
            strategy = DownloadStrategy(mock_strategy_context)
            with patch.object(strategy, "_download_folder", new_callable=AsyncMock) as folder_dl:
                progress = MagicMock()
                items = [{"task_id": "t_f", "type": "folder", "db_id": 10, "name": "dir"}]
                await strategy.download_items(items, "/tmp/dl", progress)
                folder_dl.assert_awaited_once()


# ──────────────────────────────────────────────────────────────────────────────
# DownloadStrategy — cleanup (file deletion)
# ──────────────────────────────────────────────────────────────────────────────


class TestDownloadCleanup:
    @pytest.mark.asyncio
    async def test_cleanup_removes_single_file(self, mock_strategy_context, tmp_path):
        test_file = tmp_path / "to_delete.txt"
        test_file.write_text("delete me")
        strategy = DownloadStrategy(mock_strategy_context)
        await strategy.cleanup(
            {
                "is_folder": False,
                "save_path": str(test_file),
            }
        )
        assert not test_file.exists()

    @pytest.mark.asyncio
    async def test_cleanup_removes_child_file_paths(self, mock_strategy_context, tmp_path):
        child1 = tmp_path / "child1.txt"
        child2 = tmp_path / "child2.txt"
        child1.write_text("c1")
        child2.write_text("c2")
        strategy = DownloadStrategy(mock_strategy_context)
        await strategy.cleanup(
            {
                "is_folder": True,
                "child_tasks": {
                    "sub1": {"save_path": str(child1)},
                    "sub2": {"save_path": str(child2)},
                },
            }
        )
        assert not child1.exists()
        assert not child2.exists()

    @pytest.mark.asyncio
    async def test_cleanup_handles_missing_file(self, mock_strategy_context):
        strategy = DownloadStrategy(mock_strategy_context)
        await strategy.cleanup(
            {
                "is_folder": False,
                "save_path": "/nonexistent/path/file.txt",
            }
        )

    @pytest.mark.asyncio
    async def test_cleanup_no_save_path_no_error(self, mock_strategy_context):
        strategy = DownloadStrategy(mock_strategy_context)
        await strategy.cleanup(
            {
                "is_folder": False,
            }
        )

    @pytest.mark.asyncio
    async def test_cleanup_os_error_logs_warning(self, mock_strategy_context, tmp_path, caplog):
        strategy = DownloadStrategy(mock_strategy_context)
        bad_path = str(tmp_path / "locked.txt")
        with patch("os.path.exists", return_value=True), patch("os.remove", side_effect=OSError("permission denied")):
            await strategy.cleanup(
                {
                    "is_folder": False,
                    "save_path": bad_path,
                }
            )
        assert "Failed to delete" in caplog.text or caplog.text != ""


# ──────────────────────────────────────────────────────────────────────────────
# DownloadStrategy — _download_folder
# ──────────────────────────────────────────────────────────────────────────────


class TestDownloadFolder:
    @pytest.mark.asyncio
    async def test_empty_folder_calls_progress_failed(self, mock_strategy_context):
        mock_strategy_context.folder_repo.get_folder_contents_recursive.return_value = None
        mock_strategy_context.controller.get_task_async = AsyncMock(return_value=None)
        strategy = DownloadStrategy(mock_strategy_context)
        progress = MagicMock()
        await strategy._download_folder(AsyncMock(), "t_empty", {"db_id": 1, "name": "empty"}, "/tmp/dl", progress)
        last_call = progress.call_args_list[-1]
        assert last_call[0][4] == "failed"

    @pytest.mark.asyncio
    async def test_upload_single_file_pdf_preview_no_unbound_local_error(self, mock_strategy_context, tmp_path):
        """Regression test: large PDF preview upload must not raise UnboundLocalError on hidden_progress."""
        pdf_file = tmp_path / "large.pdf"
        pdf_file.write_bytes(b"%PDF-1.4 dummy content")

        mock_strategy_context.shared_state.loop = asyncio.get_running_loop()
        mock_strategy_context.shared_state.active_telegram_group_id = -100123456
        mock_strategy_context.shared_state.active_group_index = 1
        mock_strategy_context.shared_state.current_group_msg_count = 0
        mock_strategy_context._active_sub_tasks["t_pdf"] = set()

        mock_client = AsyncMock()
        strategy = UploadStrategy(mock_strategy_context)
        progress = MagicMock()

        with (
            patch(
                "core_app.application.transfer.strategies.upload_strategy.crypto_handler.hash_data",
                return_value="pdf_hash",
            ),
            patch(
                "core_app.application.transfer.strategies.upload_strategy.crypto_handler.hash_bytes",
                return_value="preview_hash",
            ),
            patch.object(
                UploadStrategy,
                "_generate_pdf_preview_async",
                AsyncMock(return_value=(b"%PDF-preview", b"thumb", "src_hash")),
            ),
            patch(
                "core_app.application.transfer.dispatcher.TransferDispatcher.dispatch_upload",
                AsyncMock(return_value=[[1, 4294967297, "ph"]]),
            ),
            patch(
                "core_app.application.transfer.strategies.upload_strategy.telegram_comms.upload_data_as_file",
                AsyncMock(return_value=[[1, 777, "p_hash"]]),
            ) as mock_upload_preview,
            patch(
                "core_app.application.transfer.strategies.upload_strategy.telegram_comms.check_and_rotate_group_if_needed",
                AsyncMock(return_value=None),
            ),
        ):
            await strategy._upload_single_file(mock_client, "t_pdf", "t_pdf", str(pdf_file), 1, progress)

        mock_upload_preview.assert_awaited_once()
        cb = mock_upload_preview.call_args.kwargs.get("progress_callback")
        assert callable(cb)
        cb(100, 200)  # Must execute cleanly without raising


class TestTransferFailureCallbacks:
    @pytest.mark.asyncio
    async def test_upload_files_client_none_reports_error_code(self, mock_strategy_context):
        with patch(
            "core_app.application.transfer.strategies.upload_strategy.utils.ensure_client_connected",
            AsyncMock(return_value=None),
        ):
            strategy = UploadStrategy(mock_strategy_context)
            progress = MagicMock()
            await strategy.upload_files(1, [{"task_id": "t_nc", "local_path": "/tmp/a.txt"}], progress)
        progress.assert_called_once()
        assert progress.call_args[0][4] == "paused"
        assert progress.call_args.kwargs["error_code"] == ErrorCode.CONNECTION_FAILED

    @pytest.mark.asyncio
    async def test_upload_single_file_exception_notifies_progress_failed(self, mock_strategy_context, tmp_path):
        missing = tmp_path / "does_not_exist.bin"
        mock_strategy_context.shared_state.loop = asyncio.get_running_loop()
        mock_strategy_context._active_sub_tasks["t_up_err"] = set()
        strategy = UploadStrategy(mock_strategy_context)
        progress = MagicMock()
        await strategy._upload_single_file(AsyncMock(), "t_up_err", "t_up_err", str(missing), 1, progress)
        failed_calls = [c for c in progress.call_args_list if len(c[0]) >= 5 and c[0][4] == "failed"]
        assert len(failed_calls) == 1
        assert failed_calls[0].kwargs["error_code"] == ErrorCode.TASK_FAILED

    @pytest.mark.asyncio
    async def test_upload_single_file_dedup_duplicate_notifies_progress_failed(self, mock_strategy_context, tmp_path):
        f = tmp_path / "dup.bin"
        f.write_bytes(b"dup")
        mock_strategy_context.shared_state.loop = asyncio.get_running_loop()
        mock_strategy_context._active_sub_tasks["t_dup"] = set()
        mock_strategy_context.file_repo.find_file_by_hash.return_value = 99
        mock_strategy_context.file_repo.add_file.side_effect = ItemAlreadyExistsError("dup")
        strategy = UploadStrategy(mock_strategy_context)
        progress = MagicMock()
        await strategy._upload_single_file(
            AsyncMock(), "t_dup", "t_dup", str(f), 1, progress, pre_calculated_hash="h_dup"
        )
        failed_calls = [c for c in progress.call_args_list if len(c[0]) >= 5 and c[0][4] == "failed"]
        assert len(failed_calls) == 1
        assert failed_calls[0].kwargs["error_code"] == ErrorCode.ITEM_ALREADY_EXISTS

    @pytest.mark.asyncio
    async def test_download_items_client_none_notifies_failed(self, mock_strategy_context):
        with patch(
            "core_app.application.transfer.strategies.download_strategy.utils.ensure_client_connected",
            AsyncMock(return_value=None),
        ):
            strategy = DownloadStrategy(mock_strategy_context)
            progress = MagicMock()
            await strategy.download_items(
                [{"task_id": "dl1", "type": "file", "db_id": 1, "name": "f.txt"}], "/tmp", progress
            )
        progress.assert_called_once()
        assert progress.call_args[0][4] == "paused"
        assert progress.call_args.kwargs["error_code"] == ErrorCode.CONNECTION_FAILED

    @pytest.mark.asyncio
    async def test_download_folder_exception_notifies_failed(self, mock_strategy_context):
        mock_strategy_context.folder_repo.get_folder_contents_recursive.side_effect = RuntimeError("db err")
        strategy = DownloadStrategy(mock_strategy_context)
        progress = MagicMock()
        await strategy._download_folder(AsyncMock(), "dl_f_err", {"db_id": 1, "name": "dir"}, "/tmp", progress)
        failed_calls = [c for c in progress.call_args_list if len(c[0]) >= 5 and c[0][4] == "failed"]
        assert len(failed_calls) == 1
        assert failed_calls[0].kwargs["error_code"] == ErrorCode.TASK_FAILED

    @pytest.mark.asyncio
    async def test_download_single_item_exception_notifies_failed(self, mock_strategy_context):
        mock_strategy_context.controller.get_task_async = AsyncMock(return_value=None)
        mock_strategy_context._active_sub_tasks["dl_s_err"] = set()
        strategy = DownloadStrategy(mock_strategy_context)
        progress = MagicMock()
        await strategy._download_single_item(
            AsyncMock(), "dl_s_err", "dl_s_err", "/tmp/x.bin", {"name": "x.bin", "size": 10, "chunks": []}, progress
        )
        failed_calls = [c for c in progress.call_args_list if len(c[0]) >= 5 and c[0][4] == "failed"]
        assert len(failed_calls) == 1
        assert failed_calls[0].kwargs["error_code"] == ErrorCode.TASK_FAILED

    @pytest.mark.asyncio
    async def test_upload_single_file_connection_error_pauses_instead_of_failing(self, mock_strategy_context, tmp_path):
        f = tmp_path / "net.bin"
        f.write_bytes(b"hello world")
        mock_strategy_context.shared_state.loop = asyncio.get_running_loop()
        mock_strategy_context.shared_state.connection_emitter = MagicMock()
        mock_strategy_context._active_sub_tasks["t_up_net"] = set()
        mock_strategy_context.pause_for_network_disconnect = MagicMock()
        mock_strategy_context.file_repo.find_file_by_hash.return_value = None
        strategy = UploadStrategy(mock_strategy_context)
        progress = MagicMock()
        with patch(
            "core_app.application.transfer.dispatcher.TransferDispatcher.dispatch_upload",
            AsyncMock(side_effect=ConnectionError("network dropped")),
        ):
            await strategy._upload_single_file(AsyncMock(), "t_up_net", "t_up_net", str(f), 1, progress)
        mock_strategy_context.pause_for_network_disconnect.assert_called_once()
        mock_strategy_context.controller.mark_sub_task_failed_async.assert_not_awaited()
        mock_strategy_context.shared_state.connection_emitter.assert_called_with("lost")

    @pytest.mark.asyncio
    async def test_download_single_item_connection_error_pauses_instead_of_failing(
        self, mock_strategy_context, tmp_path
    ):
        mock_strategy_context.shared_state.loop = asyncio.get_running_loop()
        mock_strategy_context.shared_state.connection_emitter = MagicMock()
        mock_strategy_context._active_sub_tasks["t_dl_net"] = set()
        mock_strategy_context.pause_for_network_disconnect = MagicMock()
        strategy = DownloadStrategy(mock_strategy_context)
        progress = MagicMock()
        details = {
            "name": "clip.bin",
            "size": 100,
            "hash": "h",
            "chunks": [{"part_num": 1, "message_id": 10, "part_hash": "ph"}],
        }
        with patch(
            "core_app.application.transfer.dispatcher.TransferDispatcher.dispatch_download",
            AsyncMock(side_effect=ConnectionError("network dropped")),
        ):
            await strategy._download_single_item(
                AsyncMock(), "t_dl_net", "t_dl_net", str(tmp_path / "clip.bin"), details, progress
            )
        mock_strategy_context.pause_for_network_disconnect.assert_called_once()
        mock_strategy_context.controller.mark_sub_task_failed_async.assert_not_awaited()
        mock_strategy_context.shared_state.connection_emitter.assert_called_with("lost")


class TestTransferOptimizations:
    @pytest.mark.asyncio
    async def test_has_active_transfers_ignores_bg_tasks(self):
        from core_app.application.transfer.transfer_service import TransferService

        svc = TransferService.__new__(TransferService)
        svc._active_sub_tasks = {}
        bg_task = asyncio.create_task(asyncio.sleep(10))
        try:
            svc.shared_state = MagicMock()
            svc.shared_state.active_tasks = {"bg_task_1": bg_task}
            assert svc.has_active_transfers() is False

            svc._active_sub_tasks["main_1"] = {"sub_1"}
            assert svc.has_active_transfers() is True

            svc._active_sub_tasks.clear()
            svc.shared_state.active_tasks["dl_main_1"] = bg_task
            assert svc.has_active_transfers() is True
        finally:
            bg_task.cancel()
            await asyncio.gather(bg_task, return_exceptions=True)

    @pytest.mark.asyncio
    async def test_upload_folder_recursive_offloads_metadata_to_executor(self, mock_strategy_context, tmp_path):
        from core_app.application.transfer.strategies.upload_strategy import UploadStrategy

        folder = tmp_path / "docs"
        folder.mkdir()
        sample = folder / "a.txt"
        sample.write_text("hello")

        loop = asyncio.get_running_loop()
        mock_strategy_context.shared_state.loop = loop
        mock_client = AsyncMock()
        strategy = UploadStrategy(mock_strategy_context)

        exec_targets = []
        orig_run_in_executor = loop.run_in_executor

        def spy_run_in_executor(executor, func, *args):
            exec_targets.append(func)
            return orig_run_in_executor(executor, func, *args)

        with (
            patch(
                "core_app.application.transfer.strategies.upload_strategy.utils.ensure_client_connected",
                AsyncMock(return_value=mock_client),
            ),
            patch(
                "core_app.application.transfer.strategies.upload_strategy.extract_metadata", return_value={"w_cnt": 1}
            ) as mock_extract,
            patch.object(strategy, "_upload_single_file", AsyncMock()),
            patch.object(strategy, "_finalize_thumbnails", AsyncMock()),
            patch.object(loop, "run_in_executor", side_effect=spy_run_in_executor),
        ):
            await strategy.upload_folder_recursive(1, str(folder), "main_folder_1", MagicMock())

        assert mock_extract in exec_targets


class TestTransferQueueControls:
    @pytest.mark.asyncio
    async def test_transfer_service_concurrency_clamping_and_reorder(self, tmp_path, monkeypatch):
        from core_app.application.transfer.priority_semaphore import PrioritySemaphore
        from core_app.application.transfer.transfer_service import TransferService
        from core_app.core.settings_manager import SettingsManager

        fake_mgr = SettingsManager(settings_dir=str(tmp_path), settings_filename="settings.json")
        fake_mgr.set("maxConcurrentTransfers", 6)

        with patch("core_app.application.transfer.transfer_service.SettingsManager", return_value=fake_mgr):
            shared_state = MagicMock()
            bg_tasks = []
            shared_state.create_background_task.side_effect = lambda coro: bg_tasks.append(asyncio.create_task(coro))
            svc = TransferService(shared_state, MagicMock(), MagicMock())

        try:
            assert svc.concurrency_limit == 6
            assert isinstance(svc._semaphore, PrioritySemaphore)

            svc.set_concurrency_limit(99)
            assert svc.concurrency_limit == 10

            svc.set_concurrency_limit(0)
            assert svc.concurrency_limit == 1
            if bg_tasks:
                await asyncio.gather(*bg_tasks, return_exceptions=True)

            assert svc.reorder_queued_tasks("not-a-list") == {"success": False, "reordered": 0}
            assert svc.reorder_queued_tasks(["t2", "t1"]) == {"success": True, "reordered": 0}
        finally:
            for t in bg_tasks:
                if not t.done():
                    t.cancel()
            if bg_tasks:
                await asyncio.gather(*bg_tasks, return_exceptions=True)

    @pytest.mark.asyncio
    async def test_upload_folder_keeps_sync_busy_until_upload_completes(self, mock_strategy_context, tmp_path):
        folder = tmp_path / "small_files"
        folder.mkdir()
        (folder / "a.txt").write_text("alpha", encoding="utf-8")
        (folder / "b.txt").write_text("beta", encoding="utf-8")

        mock_strategy_context.shared_state.loop = asyncio.get_running_loop()
        observed_busy_states = []

        async def fake_single_upload(*args, **kwargs):
            observed_busy_states.append(mock_strategy_context.db.sync_manager._busy)

        strategy = UploadStrategy(mock_strategy_context)
        with (
            patch(
                "core_app.application.transfer.strategies.upload_strategy.utils.ensure_client_connected",
                AsyncMock(return_value=AsyncMock()),
            ),
            patch(
                "core_app.application.transfer.strategies.upload_strategy.extract_metadata", return_value={"w_cnt": 1}
            ),
            patch.object(strategy, "_upload_single_file", side_effect=fake_single_upload),
            patch.object(strategy, "_finalize_thumbnails", AsyncMock()),
        ):
            await strategy.upload_folder_recursive(1, str(folder), "main_busy_1", MagicMock())

        assert observed_busy_states == [True, True]
        assert mock_strategy_context.db.sync_manager._busy is False

    @pytest.mark.asyncio
    async def test_upload_single_file_new_task_skips_redundant_get_task_queries(self, mock_strategy_context, tmp_path):
        sample = tmp_path / "tiny.md"
        sample.write_bytes(b"# hello world")

        mock_strategy_context.shared_state.loop = asyncio.get_running_loop()
        mock_strategy_context._active_sub_tasks["main_new_1"] = set()
        strategy = UploadStrategy(mock_strategy_context)
        details = {"w_cnt": 2}

        with (
            patch(
                "core_app.application.transfer.strategies.upload_strategy.crypto_handler.hash_data",
                return_value="h_tiny",
            ),
            patch(
                "core_app.application.transfer.dispatcher.TransferDispatcher.dispatch_upload",
                AsyncMock(return_value=[[1, 4294967300, "ph"]]),
            ),
        ):
            await strategy._upload_single_file(
                AsyncMock(),
                "main_new_1",
                "sub_new_1",
                str(sample),
                1,
                MagicMock(),
                known_total_size=13,
                known_file_details=details,
                is_new_task=True,
            )

        mock_strategy_context.controller.get_task_async.assert_not_awaited()
        assert mock_strategy_context.metadata_manager.process_file_transfer.await_args.kwargs["metadata"] == details

    @pytest.mark.asyncio
    async def test_upload_folder_uses_elevated_small_file_concurrency_and_skips_chunk_cb(
        self, mock_strategy_context, tmp_path
    ):
        folder = tmp_path / "many_tiny"
        folder.mkdir()
        for idx in range(15):
            (folder / f"f_{idx}.txt").write_bytes(b"tiny")

        mock_strategy_context.shared_state.loop = asyncio.get_running_loop()
        mock_strategy_context.concurrency_limit = 3
        mock_strategy_context._active_sub_tasks["main_many_1"] = set()

        in_flight = 0
        max_seen_in_flight = 0
        captured_chunk_cbs = []
        barrier = asyncio.Event()

        async def fake_dispatch(
            shared_state,
            group_id,
            file_path,
            file_hash,
            progress_callback=None,
            resume_context=None,
            chunk_callback=None,
            chunk_senders_out=None,
        ):
            nonlocal in_flight, max_seen_in_flight
            captured_chunk_cbs.append(chunk_callback)
            in_flight += 1
            max_seen_in_flight = max(max_seen_in_flight, in_flight)
            if in_flight >= 6:
                barrier.set()
            await asyncio.wait_for(barrier.wait(), timeout=2.0)
            in_flight -= 1
            return [[1, 4294967301, "ph"]]

        strategy = UploadStrategy(mock_strategy_context)
        with (
            patch(
                "core_app.application.transfer.strategies.upload_strategy.utils.ensure_client_connected",
                AsyncMock(return_value=AsyncMock()),
            ),
            patch(
                "core_app.application.transfer.strategies.upload_strategy.extract_metadata", return_value={"w_cnt": 1}
            ),
            patch(
                "core_app.application.transfer.strategies.upload_strategy.crypto_handler.hash_data",
                return_value="h_tiny",
            ),
            patch(
                "core_app.application.transfer.dispatcher.TransferDispatcher.dispatch_upload", side_effect=fake_dispatch
            ),
            patch.object(strategy, "_finalize_thumbnails", AsyncMock()),
        ):
            await strategy.upload_folder_recursive(1, str(folder), "main_many_1", MagicMock())

        assert len(captured_chunk_cbs) == 15
        assert all(cb is None for cb in captured_chunk_cbs)
        assert max_seen_in_flight >= 6

    @pytest.mark.asyncio
    async def test_upload_single_file_drains_chunk_cb_before_completion(self, mock_strategy_context, tmp_path):
        import time as _time

        f = tmp_path / "drain.bin"
        f.write_bytes(b"payload")

        mock_strategy_context.shared_state.loop = asyncio.get_running_loop()
        mock_strategy_context._active_sub_tasks["t_drain"] = set()
        events = []

        def slow_update_progress(*args, **kwargs):
            _time.sleep(0.05)
            events.append("chunk_written")

        async def mark_done(*args, **kwargs):
            events.append("completed_marked")

        mock_strategy_context.controller.update_progress.side_effect = slow_update_progress
        mock_strategy_context.controller.mark_sub_task_completed_async.side_effect = mark_done

        async def dispatch_with_chunk(
            shared_state,
            group_id,
            file_path,
            file_hash,
            progress_callback=None,
            resume_context=None,
            chunk_callback=None,
            chunk_senders_out=None,
        ):
            assert chunk_callback is not None
            chunk_callback(1, 901, "ph_1")
            return [[1, 901, "ph_1"]]

        strategy = UploadStrategy(mock_strategy_context)
        with (
            patch(
                "core_app.application.transfer.strategies.upload_strategy.crypto_handler.hash_data",
                return_value="h_drain",
            ),
            patch(
                "core_app.application.transfer.dispatcher.TransferDispatcher.dispatch_upload",
                side_effect=dispatch_with_chunk,
            ),
        ):
            await strategy._upload_single_file(
                AsyncMock(), "t_drain", "t_drain", str(f), 1, MagicMock(), is_new_task=False
            )

        assert events == ["chunk_written", "completed_marked"]

    @pytest.mark.asyncio
    async def test_resume_already_uploaded_file_reconciles_to_completed_instead_of_duplicate_error(
        self, mock_strategy_context, tmp_path
    ):
        f = tmp_path / "already_there.bin"
        f.write_bytes(b"already-stored")

        mock_strategy_context.shared_state.loop = asyncio.get_running_loop()
        mock_strategy_context._active_sub_tasks["t_res"] = set()
        mock_strategy_context.file_repo.find_file_by_hash.return_value = 99
        mock_strategy_context.file_repo.add_file.side_effect = ItemAlreadyExistsError("dup")
        mock_strategy_context.file_repo.has_file_in_folder.return_value = True

        strategy = UploadStrategy(mock_strategy_context)
        progress = MagicMock()
        await strategy._upload_single_file(
            AsyncMock(),
            "t_res",
            "t_res",
            str(f),
            1,
            progress,
            resume_context=[[1, 4294967302, "ph_res"]],
            pre_calculated_hash="h_res",
            known_total_size=14,
            is_new_task=False,
        )

        mock_strategy_context.controller.mark_sub_task_failed_async.assert_not_awaited()
        mock_strategy_context.controller.mark_sub_task_completed_async.assert_awaited_once_with("t_res", "t_res")
        completed_calls = [c for c in progress.call_args_list if len(c[0]) >= 5 and c[0][4] == "completed"]
        assert len(completed_calls) == 1

    @pytest.mark.asyncio
    async def test_dispatch_upload_snapshots_group_index_before_mid_upload_rotation(self, tmp_path):
        """Chunk global_msg_id must use the pre-RPC group_index even if rotation bumps active_group_index mid-upload."""
        from core_app.application.transfer.dispatcher import TransferDispatcher
        from core_app.core import utils
        from core_app.core.shared_state import SharedState

        f = tmp_path / "rotate_race.bin"
        f.write_bytes(b"rotation-race-bytes")
        ss = SharedState()
        ss.group_id_map = {1: -100111, 2: -100222}
        ss.group_id = -100111
        ss.active_group_index = 1
        ss.client = MagicMock()
        ss.client.is_connected.return_value = True

        async def upload_and_rotate(client, target_group_id, part_bytes, cb):
            assert target_group_id == -100111
            # Simulate concurrent group rotation happening before upload finishes
            ss.active_group_index = 2
            msg = MagicMock()
            msg.id = 777
            return msg

        with (
            patch("core_app.infrastructure.telegram.telegram_comms.upload_single_chunk", side_effect=upload_and_rotate),
            patch(
                "core_app.infrastructure.telegram.telegram_comms.check_and_rotate_group_if_needed",
                new_callable=AsyncMock,
            ),
        ):
            info = await TransferDispatcher.dispatch_upload(ss, -100111, str(f), "a" * 64)

        assert len(info) == 1
        decoded_idx, decoded_raw = utils.decode_global_msg_id(info[0][1])
        assert (decoded_idx, decoded_raw) == (1, 777)

    @pytest.mark.asyncio
    async def test_dispatch_download_batches_get_messages_for_large_files(self, tmp_path):
        """Downloads with >100 chunks must fetch message metadata in batches of 100."""
        from core_app.application.transfer.dispatcher import TransferDispatcher
        from core_app.core import crypto_handler as cr, utils
        from core_app.core.shared_state import SharedState

        ss = SharedState()
        ss.group_id_map = {1: -100555}
        ss.group_id = -100555
        ss.client = MagicMock()
        ss.client.is_connected.return_value = True

        file_hash = "b" * 64
        key = cr.generate_key(file_hash[:32], file_hash[-32:])
        raw_chunk = b"X" * 32
        enc_chunk = cr.encrypt(raw_chunk, key)
        enc_hash = cr.hash_bytes(enc_chunk)

        chunks = [
            {"part_num": idx + 1, "message_id": utils.encode_global_msg_id(1, 3000 + idx), "part_hash": enc_hash}
            for idx in range(250)
        ]

        batch_sizes = []

        async def fake_get_messages(gid, ids=None):
            batch_sizes.append(len(ids))
            res = []
            for mid in ids:
                m = MagicMock()
                m.id = mid
                res.append(m)
            return res

        ss.client.get_messages = AsyncMock(side_effect=fake_get_messages)
        save_path = str(tmp_path / "big_download.bin")

        with (
            patch(
                "core_app.infrastructure.telegram.telegram_comms.download_single_chunk",
                new_callable=AsyncMock,
                return_value=enc_chunk,
            ),
            patch("core_app.application.transfer.dispatcher.asyncio.sleep", new_callable=AsyncMock),
        ):
            await TransferDispatcher.dispatch_download(
                ss,
                {"size": len(raw_chunk) * 250, "hash": file_hash, "chunks": chunks},
                save_path,
            )

        assert batch_sizes[:3] == [100, 100, 50]

    @pytest.mark.asyncio
    async def test_dispatch_upload_chunk_failover_to_healthy_client(self, tmp_path):
        """If the first selected bot fails on upload, dispatcher must fail over to another healthy client."""
        from core_app.application.transfer.dispatcher import TransferDispatcher
        from core_app.core.shared_state import SharedState

        f = tmp_path / "failover_up.bin"
        f.write_bytes(b"failover-payload")

        bot1 = MagicMock()
        bot1.is_connected.return_value = True
        bot1.tdrive_worker_name = "bot1"
        bot2 = MagicMock()
        bot2.is_connected.return_value = True
        bot2.tdrive_worker_name = "bot2"

        ss = SharedState()
        ss.group_id_map = {1: -100777}
        ss.group_id = -100777
        ss.clients_pool = [bot1, bot2]
        ss.client = None

        attempted_clients = []

        async def upload_side_effect(client, target_gid, part_bytes, cb):
            attempted_clients.append(client.tdrive_worker_name)
            if len(attempted_clients) == 1:
                raise RuntimeError("transient bot network failure")
            msg = MagicMock()
            msg.id = 888
            return msg

        with (
            patch(
                "core_app.infrastructure.telegram.telegram_comms.upload_single_chunk", side_effect=upload_side_effect
            ),
            patch(
                "core_app.infrastructure.telegram.telegram_comms.check_and_rotate_group_if_needed",
                new_callable=AsyncMock,
            ),
            patch("core_app.application.transfer.dispatcher.asyncio.sleep", new_callable=AsyncMock),
        ):
            info = await TransferDispatcher.dispatch_upload(ss, -100777, str(f), "c" * 64)

        assert len(attempted_clients) == 2
        assert len(info) == 1

    @pytest.mark.asyncio
    async def test_dispatch_download_chunk_failover_on_bot_error(self, tmp_path):
        """If a worker bot fails downloading a chunk, dispatcher retries on another healthy bot/main client."""
        from core_app.application.transfer.dispatcher import TransferDispatcher
        from core_app.core import crypto_handler as cr, utils
        from core_app.core.shared_state import SharedState

        file_hash = "d" * 64
        key = cr.generate_key(file_hash[:32], file_hash[-32:])
        raw_chunk = b"hello failover download!"
        enc_chunk = cr.encrypt(raw_chunk, key)
        enc_hash = cr.hash_bytes(enc_chunk)

        bot1 = MagicMock()
        bot1.is_connected.return_value = True
        bot1.tdrive_worker_name = "bot1"
        bot1.tdrive_worker_id = 7001
        bot1.get_messages = AsyncMock(return_value=[MagicMock(id=401)])

        bot2 = MagicMock()
        bot2.is_connected.return_value = True
        bot2.tdrive_worker_name = "bot2"
        bot2.tdrive_worker_id = 7002
        bot2.get_messages = AsyncMock(return_value=[MagicMock(id=401)])

        main_client = MagicMock()
        main_client.is_connected.return_value = True
        main_client.tdrive_worker_name = "main"
        main_client.get_messages = AsyncMock(
            return_value=[MagicMock(id=401, sender_id=7001, sender=MagicMock(bot=True))]
        )

        ss = SharedState()
        ss.group_id_map = {1: -100888}
        ss.group_id = -100888
        ss.clients_pool = [bot1, bot2]
        ss.client = main_client

        attempted_bots = []

        async def dl_side_effect(client, message, cb):
            attempted_bots.append(getattr(client, "tdrive_worker_name", "main"))
            if len(attempted_bots) == 1:
                raise RuntimeError("bot1 dropped connection")
            return enc_chunk

        save_path = str(tmp_path / "failover_dl.bin")
        with (
            patch("core_app.infrastructure.telegram.telegram_comms.download_single_chunk", side_effect=dl_side_effect),
            patch("core_app.application.transfer.dispatcher.asyncio.sleep", new_callable=AsyncMock),
        ):
            await TransferDispatcher.dispatch_download(
                ss,
                {
                    "size": len(raw_chunk),
                    "hash": file_hash,
                    "chunks": [
                        {"part_num": 1, "message_id": utils.encode_global_msg_id(1, 401), "part_hash": enc_hash}
                    ],
                },
                save_path,
            )

        assert attempted_bots == ["bot1", "main"]
        with open(save_path, "rb") as fh:
            assert fh.read() == raw_chunk

    @pytest.mark.asyncio
    async def test_dispatch_download_uses_part_file_and_keeps_save_path_clean_on_failure(self, tmp_path):
        """Mid-download failure leaves .tdrive.part only and never exposes corrupt save_path."""
        from core_app.application.transfer.dispatcher import TransferDispatcher
        from core_app.core import utils
        from core_app.core.shared_state import SharedState

        main_client = MagicMock()
        main_client.is_connected.return_value = True
        main_client.get_messages = AsyncMock(return_value=[MagicMock(id=501)])

        ss = SharedState()
        ss.group_id_map = {1: -100999}
        ss.group_id = -100999
        ss.client = main_client

        save_path = str(tmp_path / "atomic_fail.bin")
        with (
            patch(
                "core_app.infrastructure.telegram.telegram_comms.download_single_chunk",
                side_effect=RuntimeError("network died"),
            ),
            patch("core_app.application.transfer.dispatcher.asyncio.sleep", new_callable=AsyncMock),
        ):
            with pytest.raises(RuntimeError, match="network died"):
                await TransferDispatcher.dispatch_download(
                    ss,
                    {
                        "size": 64,
                        "hash": "e" * 64,
                        "chunks": [{"part_num": 1, "message_id": utils.encode_global_msg_id(1, 501), "part_hash": "h"}],
                    },
                    save_path,
                )

        assert not os.path.exists(save_path)
        assert os.path.exists(f"{save_path}.tdrive.part")

    @pytest.mark.asyncio
    async def test_dispatch_download_missing_or_mismatched_part_resets_completed_parts(self, tmp_path):
        """P0 1.2: Missing/mismatched .tdrive.part must reset completed_parts instead of leaving zeroed holes or falsely succeeding."""
        from core_app.application.transfer.dispatcher import TransferDispatcher
        from core_app.core import crypto_handler as cr, utils
        from core_app.core.shared_state import SharedState

        raw_chunk = b"verified-payload-123456"
        file_hash = "a" * 64
        key = cr.generate_key(file_hash[:32], file_hash[-32:])
        enc_chunk = cr.encrypt(raw_chunk, key)
        enc_hash = cr.hash_bytes(enc_chunk)

        main_client = MagicMock()
        main_client.is_connected.return_value = True
        main_client.get_messages = AsyncMock(return_value=[MagicMock(id=601)])

        ss = SharedState()
        ss.group_id_map = {1: -100111}
        ss.group_id = -100111
        ss.client = main_client

        # Case 1: completed_parts covers ALL chunks, but neither .tdrive.part nor save_path exists
        save_path = str(tmp_path / "reset_all_missing.bin")
        dl_calls = []

        async def dl_ok(client, message, cb):
            dl_calls.append(message.id)
            return enc_chunk

        with patch("core_app.infrastructure.telegram.telegram_comms.download_single_chunk", side_effect=dl_ok):
            await TransferDispatcher.dispatch_download(
                ss,
                {
                    "size": len(raw_chunk),
                    "hash": file_hash,
                    "chunks": [
                        {"part_num": 1, "message_id": utils.encode_global_msg_id(1, 601), "part_hash": enc_hash}
                    ],
                },
                save_path,
                completed_parts={1},
            )

        assert dl_calls == [601]
        with open(save_path, "rb") as fh:
            assert fh.read() == raw_chunk

        # Case 2: size-mismatched .tdrive.part on disk must trigger reset and re-download
        save_path2 = str(tmp_path / "reset_mismatch.bin")
        with open(f"{save_path2}.tdrive.part", "wb") as pf:
            pf.write(b"stale")
        dl_calls.clear()
        with patch("core_app.infrastructure.telegram.telegram_comms.download_single_chunk", side_effect=dl_ok):
            await TransferDispatcher.dispatch_download(
                ss,
                {
                    "size": len(raw_chunk),
                    "hash": file_hash,
                    "chunks": [
                        {"part_num": 1, "message_id": utils.encode_global_msg_id(1, 601), "part_hash": enc_hash}
                    ],
                },
                save_path2,
                completed_parts={1},
            )
        assert dl_calls == [601]
        with open(save_path2, "rb") as fh:
            assert fh.read() == raw_chunk

    @pytest.mark.asyncio
    async def test_dispatch_download_waits_for_workers_before_closing_handle_on_error(self, tmp_path):
        """P0 1.4: Workers must drain before download_handle closes so no concurrent close error or Windows file lock leaks."""
        from core_app.application.transfer.dispatcher import TransferDispatcher
        from core_app.core import utils
        from core_app.core.shared_state import SharedState

        bot1 = MagicMock()
        bot1.is_connected.return_value = True
        bot1.tdrive_worker_name = "b1"
        bot1.get_messages = AsyncMock(side_effect=lambda gid, ids=None: [MagicMock(id=i) for i in (ids or [])])

        bot2 = MagicMock()
        bot2.is_connected.return_value = True
        bot2.tdrive_worker_name = "b2"
        bot2.get_messages = AsyncMock(side_effect=lambda gid, ids=None: [MagicMock(id=i) for i in (ids or [])])

        ss = SharedState()
        ss.group_id_map = {1: -100222}
        ss.group_id = -100222
        ss.clients_pool = [bot1, bot2]
        ss.client = bot1

        worker2_cancelled = False
        worker2_entered = asyncio.Event()
        block_forever = asyncio.Event()

        async def slow_then_fail(client, message, cb):
            nonlocal worker2_cancelled
            if message.id == 701:
                await worker2_entered.wait()
                raise RuntimeError("boom chunk 1")
            worker2_entered.set()
            try:
                await block_forever.wait()
            except asyncio.CancelledError:
                worker2_cancelled = True
                raise
            return b""

        save_path = str(tmp_path / "handle_race.bin")
        with (
            patch("core_app.infrastructure.telegram.telegram_comms.download_single_chunk", side_effect=slow_then_fail),
            patch("core_app.application.transfer.dispatcher.asyncio.sleep", new_callable=AsyncMock),
        ):
            with pytest.raises(RuntimeError, match="boom chunk 1"):
                await TransferDispatcher.dispatch_download(
                    ss,
                    {
                        "size": 128,
                        "hash": "b" * 64,
                        "chunks": [
                            {"part_num": 1, "message_id": utils.encode_global_msg_id(1, 701), "part_hash": "h1"},
                            {"part_num": 2, "message_id": utils.encode_global_msg_id(1, 702), "part_hash": "h2"},
                        ],
                    },
                    save_path,
                )

        assert worker2_cancelled is True
        part_file = f"{save_path}.tdrive.part"
        assert os.path.exists(part_file)
        os.remove(part_file)  # Must succeed immediately on Windows (no leaked open file handle)

    @pytest.mark.asyncio
    async def test_queued_single_file_paused_never_executes_when_semaphore_frees(self, mock_strategy_context, tmp_path):
        """P0 1.3: A queued upload paused before acquiring semaphore must exit cleanly without dispatching."""
        f1 = tmp_path / "first.bin"
        f2 = tmp_path / "second.bin"
        f1.write_bytes(b"first")
        f2.write_bytes(b"second")

        mock_strategy_context.shared_state.loop = asyncio.get_running_loop()
        mock_strategy_context._semaphore = asyncio.Semaphore(1)
        mock_strategy_context._active_sub_tasks["t1"] = set()
        mock_strategy_context._active_sub_tasks["t2"] = set()
        mock_strategy_context._cancelled_task_ids = set()
        mock_strategy_context.controller.queue_repo.create_main_task({"task_id": "t1", "status": "queued"})
        mock_strategy_context.controller.queue_repo.create_main_task({"task_id": "t2", "status": "queued"})

        first_entered = asyncio.Event()
        release_first = asyncio.Event()
        dispatched = []

        async def fake_dispatch(shared_state, group_id, file_path, *args, **kwargs):
            dispatched.append(os.path.basename(file_path))
            if os.path.basename(file_path) == "first.bin":
                first_entered.set()
                await release_first.wait()
            return [[1, 999, "ph"]]

        strategy = UploadStrategy(mock_strategy_context)
        with (
            patch(
                "core_app.application.transfer.strategies.upload_strategy.crypto_handler.hash_data", return_value="h_q"
            ),
            patch(
                "core_app.application.transfer.dispatcher.TransferDispatcher.dispatch_upload", side_effect=fake_dispatch
            ),
        ):
            t1 = asyncio.create_task(strategy._upload_single_file(AsyncMock(), "t1", "t1", str(f1), 1, MagicMock()))
            t2 = asyncio.create_task(strategy._upload_single_file(AsyncMock(), "t2", "t2", str(f2), 1, MagicMock()))

            await first_entered.wait()
            # Pause t2 while t2 is still blocked on the semaphore
            mock_strategy_context.controller.queue_repo.update_main_task_status("t2", "paused")
            release_first.set()
            await asyncio.gather(t1, t2)

        assert dispatched == ["first.bin"]

    @pytest.mark.asyncio
    async def test_upload_single_file_processes_metadata_before_marking_completed(
        self, mock_strategy_context, tmp_path
    ):
        """P1 2.10: mark_sub_task_completed_async must run AFTER process_file_transfer succeeds."""
        f = tmp_path / "order.bin"
        f.write_bytes(b"ordered")
        mock_strategy_context.shared_state.loop = asyncio.get_running_loop()
        mock_strategy_context._active_sub_tasks["t_ord"] = set()
        events = []

        async def rec_process(*a, **kw):
            events.append("process_file_transfer")

        async def rec_complete(*a, **kw):
            events.append("mark_completed")

        mock_strategy_context.metadata_manager.process_file_transfer = AsyncMock(side_effect=rec_process)
        mock_strategy_context.controller.mark_sub_task_completed_async = AsyncMock(side_effect=rec_complete)

        strategy = UploadStrategy(mock_strategy_context)
        with (
            patch(
                "core_app.application.transfer.strategies.upload_strategy.crypto_handler.hash_data",
                return_value="h_ord",
            ),
            patch(
                "core_app.application.transfer.dispatcher.TransferDispatcher.dispatch_upload",
                AsyncMock(return_value=[[1, 101, "ph"]]),
            ),
        ):
            await strategy._upload_single_file(AsyncMock(), "t_ord", "t_ord", str(f), 1, MagicMock())

        assert events == ["process_file_transfer", "mark_completed"]

    @pytest.mark.asyncio
    async def test_p2_dispatch_upload_closes_generator_and_single_upload_cancels_doc_preview_on_abort(
        self, mock_strategy_context, tmp_path
    ):
        """P2 3.3: dispatch_upload closes stream generator on cancel and _upload_single_file cancels doc_preview_task on failure/cancel."""
        from core_app.application.transfer.dispatcher import TransferDispatcher

        f = tmp_path / "abort_doc.pdf"
        f.write_bytes(b"%PDF-1.4\nbody")
        closed_flag = {"closed": False}

        def _fake_gen(*_args, **_kwargs):
            try:
                yield (1, b"chunk1")
                yield (2, b"chunk2")
            finally:
                closed_flag["closed"] = True

        with (
            patch("core_app.application.transfer.dispatcher.fp.stream_split_and_encrypt", side_effect=_fake_gen),
            patch(
                "core_app.application.transfer.dispatcher.TransferDispatcher._upload_chunk_with_failover",
                AsyncMock(side_effect=asyncio.CancelledError()),
            ),
        ):
            with pytest.raises(asyncio.CancelledError):
                await TransferDispatcher.dispatch_upload(mock_strategy_context.shared_state, -1001, str(f), "a" * 64)
        assert closed_flag["closed"] is True

        preview_cancelled = asyncio.Event()

        async def _never_ending_preview():
            try:
                await asyncio.sleep(10.0)
            except asyncio.CancelledError:
                preview_cancelled.set()
                raise

        mock_strategy_context.shared_state.loop = asyncio.get_running_loop()
        mock_strategy_context._active_sub_tasks["t_doc_abort"] = set()
        strategy = UploadStrategy(mock_strategy_context)
        doc_task = asyncio.create_task(_never_ending_preview())
        with (
            patch.object(strategy, "_generate_upload_previews", AsyncMock(return_value=(None, None, doc_task))),
            patch(
                "core_app.application.transfer.strategies.upload_strategy.crypto_handler.hash_data",
                return_value="h_doc_abort",
            ),
            patch(
                "core_app.application.transfer.dispatcher.TransferDispatcher.dispatch_upload",
                AsyncMock(side_effect=RuntimeError("upload aborted")),
            ),
        ):
            await strategy._upload_single_file(AsyncMock(), "t_doc_abort", "t_doc_abort", str(f), 1, MagicMock())
        assert preview_cancelled.is_set() is True
        assert doc_task.done() is True


class TestTransferAuditRegressions:
    """Regression coverage for upload/download audit fixes 1-14."""

    def test_stream_split_all_parts_completed_does_not_emit_empty_chunk(self, tmp_path):
        from core_app.infrastructure.local_fs import file_processor as fp
        from core_app.core import crypto_handler as cr

        key = cr.generate_key("a" * 32, "b" * 32)
        non_empty = tmp_path / "one_chunk.bin"
        non_empty.write_bytes(b"hello-world")
        resumed = list(fp.stream_split_and_encrypt(str(non_empty), key, completed_parts={1}))
        assert resumed == []

        empty = tmp_path / "empty.bin"
        empty.write_bytes(b"")
        fresh_empty = list(fp.stream_split_and_encrypt(str(empty), key, completed_parts=set()))
        assert len(fresh_empty) == 1
        assert fresh_empty[0][0] == 1

    @pytest.mark.asyncio
    async def test_upload_single_file_resume_size_change_resets_hash_and_parts(self, mock_strategy_context, tmp_path):
        f = tmp_path / "changed.bin"
        f.write_bytes(b"new-modified-payload")  # 20 bytes

        mock_strategy_context.shared_state.loop = asyncio.get_running_loop()
        mock_strategy_context._active_sub_tasks["t_chg"] = set()
        mock_strategy_context.controller.clear_progress_parts_async = AsyncMock()
        strategy = UploadStrategy(mock_strategy_context)

        with (
            patch(
                "core_app.application.transfer.strategies.upload_strategy.crypto_handler.hash_data",
                return_value="recomputed_hash",
            ) as mock_hash,
            patch(
                "core_app.application.transfer.dispatcher.TransferDispatcher.dispatch_upload",
                AsyncMock(return_value=[[1, 4294967301, "ph_new"]]),
            ) as mock_disp,
        ):
            await strategy._upload_single_file(
                AsyncMock(),
                "t_chg",
                "t_chg",
                str(f),
                1,
                MagicMock(),
                resume_context=[[1, 4294967300, "ph_old"]],
                pre_calculated_hash="stale_old_hash",
                known_total_size=10,
                is_new_task=False,
            )

        mock_strategy_context.controller.clear_progress_parts_async.assert_awaited_once_with("t_chg")
        mock_hash.assert_called_once_with(str(f))
        assert mock_disp.await_args.kwargs["resume_context"] == []
        assert mock_disp.await_args.args[3] == "recomputed_hash"

    @pytest.mark.asyncio
    async def test_dispatch_upload_cancellation_awaits_workers_and_releases_semaphore(self, tmp_path):
        from core_app.application.transfer.dispatcher import TransferDispatcher, MAX_INFLIGHT_UPLOAD_CHUNKS
        from core_app.core.shared_state import SharedState

        f = tmp_path / "cancel_sem.bin"
        f.write_bytes(b"payload")
        loop = asyncio.get_running_loop()
        sem = TransferDispatcher._get_chunk_buffer_sem(loop)
        sem._value = MAX_INFLIGHT_UPLOAD_CHUNKS

        ss = SharedState()
        ss.group_id_map = {1: -100111}
        ss.group_id = -100111
        ss.active_group_index = 1
        ss.client = MagicMock()
        ss.client.is_connected.return_value = True

        worker_started = asyncio.Event()
        worker_cleaned = False

        async def _slow_upload(*args, **kwargs):
            nonlocal worker_cleaned
            worker_started.set()
            try:
                await asyncio.sleep(30.0)
            except asyncio.CancelledError:
                await asyncio.sleep(0.02)
                worker_cleaned = True
                raise

        with patch(
            "core_app.application.transfer.dispatcher.TransferDispatcher._upload_chunk_with_failover",
            side_effect=_slow_upload,
        ):
            task = asyncio.create_task(TransferDispatcher.dispatch_upload(ss, -100111, str(f), "e" * 64))
            await worker_started.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        assert worker_cleaned is True
        assert sem._value == MAX_INFLIGHT_UPLOAD_CHUNKS

    @pytest.mark.asyncio
    async def test_dispatch_download_missing_msg_raises_value_error(self, tmp_path):
        from core_app.application.transfer.dispatcher import TransferDispatcher
        from core_app.core import utils
        from core_app.core.shared_state import SharedState

        ss = SharedState()
        ss.group_id_map = {1: -100555}
        ss.group_id = -100555
        ss.client = MagicMock()
        ss.client.is_connected.return_value = True

        save_path = str(tmp_path / "missing_msg.bin")
        chunks = [{"part_num": 1, "message_id": utils.encode_global_msg_id(1, 9001), "part_hash": "h1"}]

        with patch(
            "core_app.application.transfer.dispatcher.TransferDispatcher._fetch_download_messages_batched",
            AsyncMock(return_value={(-100555, 9999): MagicMock()}),
        ):
            with pytest.raises(ValueError, match="not found in msg_map"):
                await TransferDispatcher.dispatch_download(
                    ss,
                    {"size": 16, "hash": "f" * 64, "chunks": chunks},
                    save_path,
                )
        assert not os.path.exists(save_path)

    @pytest.mark.asyncio
    async def test_upload_folder_recursive_syncs_cloud_and_emits_full_size(self, mock_strategy_context, tmp_path):
        folder = tmp_path / "sync_dir"
        folder.mkdir()
        (folder / "one.bin").write_bytes(b"123456")

        mock_strategy_context.shared_state.loop = asyncio.get_running_loop()
        mock_strategy_context.controller.get_task_async = AsyncMock(return_value={"status": "transferring"})
        strategy = UploadStrategy(mock_strategy_context)
        progress = MagicMock()

        with (
            patch(
                "core_app.application.transfer.strategies.upload_strategy.utils.ensure_client_connected",
                AsyncMock(return_value=AsyncMock()),
            ),
            patch("core_app.application.transfer.strategies.upload_strategy.extract_metadata", return_value={}),
            patch.object(strategy, "_upload_single_file", AsyncMock()),
            patch.object(strategy, "_finalize_thumbnails", AsyncMock()),
        ):
            await strategy.upload_folder_recursive(1, str(folder), "main_sync_1", progress)

        mock_strategy_context.metadata_manager.sync_db_to_cloud.assert_awaited_once()
        completed_calls = [c[0] for c in progress.call_args_list if len(c[0]) >= 5 and c[0][4] == "completed"]
        assert len(completed_calls) == 1
        assert completed_calls[0][2] == 6
        assert completed_calls[0][3] == 6

    @pytest.mark.asyncio
    async def test_concurrent_hash_collision_skips_process_file_transfer_and_deletes_orphans(
        self, mock_strategy_context, tmp_path
    ):
        import sqlite3
        from core_app.core import utils

        f = tmp_path / "dup_content.bin"
        f.write_bytes(b"same-bytes")
        mock_client = AsyncMock()
        mock_strategy_context.shared_state.loop = asyncio.get_running_loop()
        mock_strategy_context.shared_state.get_telegram_group_id = MagicMock(return_value=-100777)
        mock_strategy_context._active_sub_tasks["t_col"] = set()

        call_count = {"n": 0}

        def fake_add_file(*args, **kwargs):
            call_count["n"] += 1
            if call_count["n"] == 1:
                raise sqlite3.IntegrityError("UNIQUE constraint failed: files.file_hash")
            return (77, 707)

        mock_strategy_context.file_repo.find_file_by_hash.side_effect = [None, 77]
        mock_strategy_context.file_repo.add_file.side_effect = fake_add_file

        orphan_gid = utils.encode_global_msg_id(1, 5150)
        strategy = UploadStrategy(mock_strategy_context)
        with (
            patch(
                "core_app.application.transfer.strategies.upload_strategy.crypto_handler.hash_data",
                return_value="h_dup_race",
            ),
            patch(
                "core_app.application.transfer.dispatcher.TransferDispatcher.dispatch_upload",
                AsyncMock(return_value=[[1, orphan_gid, "ph"]]),
            ),
        ):
            await strategy._upload_single_file(mock_client, "t_col", "t_col", str(f), 1, MagicMock())

        mock_strategy_context.metadata_manager.process_file_transfer.assert_not_awaited()
        mock_client.delete_messages.assert_awaited_once_with(-100777, [5150])
        mock_strategy_context.controller.mark_sub_task_completed_async.assert_awaited_once_with("t_col", "t_col")

    @pytest.mark.asyncio
    async def test_upload_item_already_exists_surfaces_error_code_and_cleans_orphans(
        self, mock_strategy_context, tmp_path
    ):
        from core_app.core import utils

        f = tmp_path / "same_name.bin"
        f.write_bytes(b"abc")
        mock_client = AsyncMock()
        mock_strategy_context.shared_state.loop = asyncio.get_running_loop()
        mock_strategy_context.shared_state.get_telegram_group_id = MagicMock(return_value=-100888)
        mock_strategy_context._active_sub_tasks["main_f"] = set()
        mock_strategy_context.file_repo.find_file_by_hash.return_value = None
        mock_strategy_context.file_repo.add_file.side_effect = ItemAlreadyExistsError("name exists")
        mock_strategy_context.cancel_sibling_sub_tasks = MagicMock()

        orphan_gid = utils.encode_global_msg_id(1, 6160)
        strategy = UploadStrategy(mock_strategy_context)
        progress = MagicMock()

        with (
            patch(
                "core_app.application.transfer.strategies.upload_strategy.crypto_handler.hash_data",
                return_value="h_exists",
            ),
            patch(
                "core_app.application.transfer.dispatcher.TransferDispatcher.dispatch_upload",
                AsyncMock(return_value=[[1, orphan_gid, "ph"]]),
            ),
        ):
            await strategy._upload_single_file(mock_client, "main_f", "t_exists", str(f), 1, progress, is_new_task=True)

        mock_client.delete_messages.assert_awaited_once_with(-100888, [6160])
        mock_strategy_context.controller.mark_sub_task_failed_async.assert_awaited_once_with(
            "main_f", "t_exists", ErrorCode.ITEM_ALREADY_EXISTS
        )
        assert progress.call_args_list[-1].kwargs["error_code"] == ErrorCode.ITEM_ALREADY_EXISTS
        mock_strategy_context.cancel_sibling_sub_tasks.assert_called_once_with("main_f", exclude_sub_id="t_exists")

    @pytest.mark.asyncio
    async def test_cleanup_skips_completed_or_hash_referenced_chunks(self, mock_strategy_context):
        mock_client = AsyncMock()
        mock_strategy_context.shared_state.loop = asyncio.get_running_loop()
        mock_strategy_context.file_repo.find_file_by_hash.side_effect = lambda h: 55 if h == "h_shared" else None

        with patch("core_app.application.transfer.strategies.upload_strategy.utils") as mock_utils:
            mock_utils.ensure_client_connected = AsyncMock(return_value=mock_client)
            mock_utils.decode_global_msg_id = MagicMock(side_effect=lambda gid: (1, gid))
            mock_strategy_context.shared_state.get_telegram_group_id = MagicMock(return_value=-100999)
            strategy = UploadStrategy(mock_strategy_context)
            task_info = {
                "task_id": "t_folder_clean",
                "created_artifacts": [],
                "is_folder": True,
                "child_tasks": {
                    "c_done": {
                        "status": "completed",
                        "file_hash": "h_done",
                        "split_files_info": [[1, 101, "ph"]],
                        "preview_msg_id": 201,
                    },
                    "c_shared": {"status": "failed", "file_hash": "h_shared", "split_files_info": [[1, 102, "ph"]]},
                    "c_orphan": {
                        "status": "paused",
                        "file_hash": "h_orphan",
                        "split_files_info": [[1, 103, "ph"]],
                        "preview_msg_id": 203,
                    },
                },
            }
            await strategy.cleanup(task_info)

        mock_client.delete_messages.assert_awaited_once()
        deleted_ids = set(mock_client.delete_messages.call_args[0][1])
        assert deleted_ids == {103, 203}

    @pytest.mark.asyncio
    async def test_download_safety_paths_isolation_and_folder_cleanup(self, mock_strategy_context, tmp_path):
        from core_app.infrastructure.local_fs import file_processor as fp

        # 1. get_unique_filepath respects .tdrive.part and reserved_paths
        (tmp_path / "dup.txt.tdrive.part").write_bytes(b"part")
        reserved = set()
        first = fp.get_unique_filepath(str(tmp_path), "dup.txt", reserved_paths=reserved)
        second = fp.get_unique_filepath(str(tmp_path), "dup.txt", reserved_paths=reserved)
        assert os.path.basename(first) == "dup (1).txt"
        assert os.path.basename(second) == "dup (2).txt"

        # 2. safe_join_under_root blocks traversal and sanitizes reserved names
        with pytest.raises(ValueError):
            fp.safe_join_under_root(str(tmp_path), "../escape.txt")
        joined = fp.safe_join_under_root(str(tmp_path), "sub/CON.txt")
        assert os.path.basename(joined) == "_CON.txt"

        # 3. download_items isolates per-file get_file_chunks failure
        mock_client = AsyncMock()
        mock_strategy_context.shared_state.loop = asyncio.get_running_loop()
        mock_strategy_context.file_repo.get_file_details.side_effect = [
            {"file_id": 11, "name": "bad.txt", "size": 10, "hash": "h1"},
            {"file_id": 12, "name": "good.txt", "size": 10, "hash": "h2"},
        ]
        mock_strategy_context.metadata_manager.get_files_chunks_batch = AsyncMock(
            side_effect=RuntimeError("batch down")
        )
        mock_strategy_context.metadata_manager.get_file_chunks = AsyncMock(
            side_effect=[RuntimeError("bad map"), [(1, 4294967305, "ph2")]]
        )
        dl_strategy = DownloadStrategy(mock_strategy_context)
        progress = MagicMock()
        with (
            patch(
                "core_app.application.transfer.strategies.download_strategy.utils.ensure_client_connected",
                AsyncMock(return_value=mock_client),
            ),
            patch.object(dl_strategy, "_download_single_item", AsyncMock()) as single_dl,
        ):
            await dl_strategy.download_items(
                [
                    {"task_id": "t_bad", "type": "file", "db_id": 1, "name": "bad.txt"},
                    {"task_id": "t_good", "type": "file", "db_id": 2, "name": "good.txt"},
                ],
                str(tmp_path),
                progress,
            )
        single_dl.assert_awaited_once()
        mock_strategy_context.controller.mark_failed_async.assert_awaited_once_with("t_bad", ErrorCode.TASK_FAILED)

        # 4. DownloadStrategy.cleanup removes empty folder hierarchy
        empty_root = tmp_path / "dl_folder"
        sub_dir = empty_root / "nested"
        sub_dir.mkdir(parents=True)
        part_file = sub_dir / "item.bin.tdrive.part"
        part_file.write_bytes(b"partial")
        await dl_strategy.cleanup(
            {
                "is_folder": True,
                "save_path": str(empty_root),
                "child_tasks": {"c1": {"save_path": str(sub_dir / "item.bin")}},
            }
        )
        assert not empty_root.exists()

    def test_metadata_extractor_skips_huge_text_and_supports_extended_media(self, tmp_path):
        from core_app.application.transfer import metadata_extractor as me

        huge_txt = tmp_path / "huge.txt"
        huge_txt.write_bytes(b"x")
        with patch(
            "core_app.application.transfer.metadata_extractor.os.path.getsize",
            return_value=me.MAX_PLAIN_TEXT_META_BYTES + 1,
        ):
            assert me.extract_metadata(str(huge_txt)) == {}

        for ext in (".m4v", ".ts", ".mts", ".m2ts", ".opus"):
            assert ext in me._EXTENSION_EXTRACTORS

    @pytest.mark.asyncio
    async def test_upload_single_file_auto_faststart_remux_and_cleanup(self, mock_strategy_context, tmp_path):
        src_file = tmp_path / "video.mp4"
        src_file.write_bytes(b"original-non-faststart")
        remuxed_file = tmp_path / "video.faststart.mp4"
        remuxed_file.write_bytes(b"remuxed-faststart-payload-longer")

        mock_strategy_context.shared_state.loop = asyncio.get_running_loop()
        mock_strategy_context._active_sub_tasks["t_fs_on"] = set()
        mock_strategy_context._active_sub_tasks["t_fs_off"] = set()

        strategy = UploadStrategy(mock_strategy_context)
        seen_paths = []
        hashed_paths = []

        async def fake_dispatch(
            shared_state,
            group_id,
            file_path,
            file_hash,
            progress_callback=None,
            resume_context=None,
            chunk_callback=None,
            chunk_senders_out=None,
        ):
            seen_paths.append(file_path)
            return [[1, 4294967301, "ph"]]

        def fake_hash(path):
            hashed_paths.append(path)
            return f"hash-{os.path.basename(path)}"

        fake_settings_on = MagicMock()
        fake_settings_on.get.return_value = True
        with (
            patch(
                "core_app.application.transfer.strategies.upload.file_batch.SettingsManager",
                return_value=fake_settings_on,
            ),
            patch(
                "core_app.application.transfer.strategies.upload.file_batch.prepare_faststart_upload_file",
                return_value=str(remuxed_file),
            ) as mock_prepare,
            patch(
                "core_app.application.transfer.strategies.upload_strategy.crypto_handler.hash_data",
                side_effect=fake_hash,
            ),
            patch(
                "core_app.application.transfer.strategies.upload_strategy.extract_metadata",
                return_value={},
            ),
            patch(
                "core_app.application.transfer.dispatcher.TransferDispatcher.dispatch_upload",
                side_effect=fake_dispatch,
            ),
            patch.object(strategy, "_generate_upload_previews", AsyncMock(return_value=(None, None, None))),
            patch.object(strategy, "_finalize_thumbnails", AsyncMock()),
        ):
            await strategy._upload_single_file(
                AsyncMock(),
                "t_fs_on",
                "t_fs_on",
                str(src_file),
                1,
                MagicMock(),
                is_new_task=True,
            )

        mock_prepare.assert_called_once_with(str(src_file))
        assert hashed_paths == [str(src_file), str(remuxed_file)]
        assert seen_paths == [str(remuxed_file)]
        assert mock_strategy_context.file_repo.add_file.call_args.kwargs["file_hash"] == "hash-video.faststart.mp4"
        assert mock_strategy_context.file_repo.add_file.call_args.kwargs["source_hash"] == "hash-video.mp4"
        assert not remuxed_file.exists()

        # Disabled toggle skips faststart remux completely.
        fake_settings_off = MagicMock()
        fake_settings_off.get.return_value = False
        seen_paths.clear()
        hashed_paths.clear()
        with (
            patch(
                "core_app.application.transfer.strategies.upload.file_batch.SettingsManager",
                return_value=fake_settings_off,
            ),
            patch(
                "core_app.application.transfer.strategies.upload.file_batch.prepare_faststart_upload_file",
            ) as mock_prepare_off,
            patch(
                "core_app.application.transfer.strategies.upload_strategy.crypto_handler.hash_data",
                side_effect=fake_hash,
            ),
            patch(
                "core_app.application.transfer.strategies.upload_strategy.extract_metadata",
                return_value={},
            ),
            patch(
                "core_app.application.transfer.dispatcher.TransferDispatcher.dispatch_upload",
                side_effect=fake_dispatch,
            ),
            patch.object(strategy, "_generate_upload_previews", AsyncMock(return_value=(None, None, None))),
            patch.object(strategy, "_finalize_thumbnails", AsyncMock()),
        ):
            await strategy._upload_single_file(
                AsyncMock(),
                "t_fs_off",
                "t_fs_off",
                str(src_file),
                1,
                MagicMock(),
                is_new_task=True,
            )

        mock_prepare_off.assert_not_called()
        assert hashed_paths == [str(src_file)]
        assert seen_paths == [str(src_file)]

    @pytest.mark.asyncio
    async def test_upload_single_file_stamps_format_ver_and_omits_sb_v(self, mock_strategy_context, tmp_path):
        from core_app.core.app_info import APP_VERSION

        mock_strategy_context.shared_state.loop = asyncio.get_running_loop()
        mock_strategy_context.file_repo.find_file_by_hash.return_value = None
        mock_strategy_context.file_repo.add_file.return_value = (101, 201)
        strategy = UploadStrategy(mock_strategy_context)

        vid_file = tmp_path / "clip.mp4"
        vid_file.write_bytes(b"video-bytes")
        doc_file = tmp_path / "notes.pdf"
        doc_file.write_bytes(b"pdf-bytes")

        fake_settings_off = MagicMock()
        fake_settings_off.get.return_value = False

        with (
            patch(
                "core_app.application.transfer.strategies.upload.file_batch.SettingsManager",
                return_value=fake_settings_off,
            ),
            patch(
                "core_app.application.transfer.strategies.upload_strategy.crypto_handler.hash_data",
                side_effect=["h_vid", "h_doc"],
            ),
            patch(
                "core_app.application.transfer.strategies.upload_strategy.extract_metadata",
                return_value={},
            ),
            patch(
                "core_app.application.transfer.strategies.upload.file_batch.inspect_mp4_moov_layout",
                return_value="faststart",
            ),
            patch(
                "core_app.application.transfer.dispatcher.TransferDispatcher.dispatch_upload",
                AsyncMock(return_value=[[1, (1 << 32) | 501, "ph1"]]),
            ),
            patch.object(strategy, "_generate_upload_previews", AsyncMock(return_value=(None, None, None))),
            patch.object(strategy, "_finalize_thumbnails", AsyncMock()),
        ):
            mock_strategy_context._active_sub_tasks["t_ver_vid"] = set()
            await strategy._upload_single_file(
                AsyncMock(), "t_ver_vid", "t_ver_vid", str(vid_file), 1, MagicMock(), is_new_task=True
            )
            vid_add_kwargs = mock_strategy_context.file_repo.add_file.call_args.kwargs
            vid_meta = mock_strategy_context.metadata_manager.process_file_transfer.call_args.kwargs["metadata"]
            assert vid_add_kwargs["format_ver"] == APP_VERSION
            assert "sb_v" not in vid_meta
            assert vid_meta["moov"] == "faststart"
            assert vid_meta["sb_parts"] == [1]

            mock_strategy_context._active_sub_tasks["t_ver_doc"] = set()
            await strategy._upload_single_file(
                AsyncMock(), "t_ver_doc", "t_ver_doc", str(doc_file), 1, MagicMock(), is_new_task=True
            )
            doc_add_kwargs = mock_strategy_context.file_repo.add_file.call_args.kwargs
            doc_meta = mock_strategy_context.metadata_manager.process_file_transfer.call_args.kwargs["metadata"] or {}
            assert doc_add_kwargs["format_ver"] == APP_VERSION
            assert "sb_v" not in doc_meta
            assert "sb_parts" not in doc_meta
