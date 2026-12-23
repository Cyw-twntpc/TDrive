import pytest
import asyncio
from unittest.mock import MagicMock, AsyncMock, patch

from core_app.application.transfer.transfer_service import TransferService
from core_app.core.errors import ErrorCode
from core_app.core.shared_state import SharedState


def _make_transfer_service(tmp_path):
    shared_state = MagicMock(spec=SharedState)
    shared_state.loop = MagicMock()
    shared_state.active_tasks = {}
    shared_state.background_tasks = set()

    svc = TransferService.__new__(TransferService)
    svc.shared_state = shared_state
    svc.controller = MagicMock()
    svc.controller.pause_all_sub_tasks = AsyncMock()
    svc.controller.get_task = MagicMock(return_value=None)
    svc.controller.get_task_async = AsyncMock(return_value=None)
    svc.controller.mark_resumed_async = AsyncMock()
    svc.controller.mark_failed_async = AsyncMock()
    svc.controller.mark_sub_task_completed_async = AsyncMock()
    svc.controller.get_created_artifacts = MagicMock(return_value=[])
    svc.controller.remove_task = MagicMock()
    svc.controller.queue_repo = MagicMock()
    svc.controller.queue_repo.get_main_task_status = MagicMock(return_value="queued")
    svc.uploader = MagicMock()
    svc.uploader._finalize_thumbnails = AsyncMock()
    svc.uploader._upload_single_file = AsyncMock()
    svc.downloader = MagicMock()
    svc.downloader._download_single_item = AsyncMock()
    svc.watcher = MagicMock()
    svc._active_sub_tasks = {}
    svc._cancelled_task_ids = set()
    svc.sleep_inhibitor = MagicMock()
    svc._refresh_callback = None
    svc._refresh_timer_task = None
    svc._pending_refresh_folders = set()
    svc._last_refresh_time = 0
    svc._semaphore = asyncio.Semaphore(3)
    svc.metadata_manager = MagicMock()
    svc.metadata_manager.sync_db_to_cloud = AsyncMock()
    return svc


@pytest.mark.asyncio
class TestTransferServiceLifecycle:
    @pytest.fixture(autouse=True)
    def setup(self, tmp_path):
        self.svc = _make_transfer_service(tmp_path)
        self.tmp_path = tmp_path
        yield

    async def test_pause_clears_active_tasks(self):
        task = asyncio.create_task(asyncio.sleep(10))
        self.svc.shared_state.active_tasks["task-1"] = task
        self.svc._active_sub_tasks["task-1"] = {"sub-1", "sub-2"}

        sub_task1 = asyncio.create_task(asyncio.sleep(10))
        sub_task2 = asyncio.create_task(asyncio.sleep(10))
        self.svc.shared_state.active_tasks["sub-1"] = sub_task1
        self.svc.shared_state.active_tasks["sub-2"] = sub_task2

        self.svc.pause_transfer("task-1")

        await asyncio.sleep(0.1)
        assert self.svc._active_sub_tasks["task-1"] == set()

        task.cancel()
        sub_task1.cancel()
        sub_task2.cancel()

    async def test_cancel_removes_task_and_cleans_up(self):
        task = asyncio.create_task(asyncio.sleep(10))
        self.svc.shared_state.active_tasks["cancel-task"] = task
        self.svc._active_sub_tasks["cancel-task"] = {"c-sub"}

        sub_task = asyncio.create_task(asyncio.sleep(10))
        self.svc.shared_state.active_tasks["c-sub"] = sub_task

        self.svc.controller.get_task = MagicMock(
            return_value={"task_id": "cancel-task", "type": "upload", "created_artifacts": []}
        )

        with patch(
            "core_app.application.transfer.transfer_service.TransferService._cleanup_task_data", new_callable=AsyncMock
        ):
            result = self.svc.cancel_transfer("cancel-task")

        assert result["success"] is True
        self.svc.controller.remove_task.assert_called_with("cancel-task")
        self.svc.watcher.remove_watch.assert_called_with("cancel-task")

        task.cancel()
        sub_task.cancel()

    async def test_pause_resume_calculates_initial_progress(self):
        self.svc.controller.get_task_async = AsyncMock(
            return_value={
                "task_id": "resume-task",
                "type": "upload",
                "is_folder": False,
                "status": "paused",
                "total_size": 1024,
                "name": "resume.bin",
                "file_path": "/tmp/resume.bin",
                "parent_id": 1,
                "transferred_parts": [1, 2],
                "split_files_info": None,
                "file_hash": None,
            }
        )

        self.svc.shared_state.active_tasks["resume-task"] = asyncio.current_task()

        progress_cb = MagicMock()

        mock_client = MagicMock()
        mock_client.is_connected = MagicMock(return_value=True)

        with patch(
            "core_app.application.transfer.transfer_service.utils.ensure_client_connected",
            new_callable=AsyncMock,
            return_value=mock_client,
        ):
            try:
                await self.svc.resume_transfer("resume-task", progress_cb)
            except Exception:
                pass

        progress_cb.assert_called()

    async def test_pause_nonexistent_task_no_crash(self):
        self.svc.controller.get_task = MagicMock(return_value=None)
        self.svc.pause_transfer("nonexistent")

    async def test_resume_nonexistent_task_no_crash(self):
        self.svc.controller.get_task_async = AsyncMock(return_value=None)
        self.svc.shared_state.active_tasks["nonexistent"] = asyncio.current_task()
        await self.svc.resume_transfer("nonexistent", MagicMock())

    async def test_shutdown_cancels_background_tasks(self):
        bg_task1 = asyncio.create_task(asyncio.sleep(10))
        bg_task2 = asyncio.create_task(asyncio.sleep(10))
        self.svc.shared_state.background_tasks = {bg_task1, bg_task2}

        self.svc.shutdown()

        await asyncio.sleep(0.1)
        assert bg_task1.cancelled() or bg_task1.done()
        assert bg_task2.cancelled() or bg_task2.done()

    async def test_concurrent_pause_and_cancel(self):
        task = asyncio.create_task(asyncio.sleep(10))
        self.svc.shared_state.active_tasks["concurrent-task"] = task
        self.svc._active_sub_tasks["concurrent-task"] = {"c-sub"}

        sub_task = asyncio.create_task(asyncio.sleep(10))
        self.svc.shared_state.active_tasks["c-sub"] = sub_task

        self.svc.controller.get_task = MagicMock(
            return_value={"task_id": "concurrent-task", "type": "upload", "created_artifacts": []}
        )

        with patch(
            "core_app.application.transfer.transfer_service.TransferService._cleanup_task_data", new_callable=AsyncMock
        ):
            self.svc.pause_transfer("concurrent-task")
            result = self.svc.cancel_transfer("concurrent-task")

        assert result["success"] is True

        task.cancel()
        sub_task.cancel()

    async def test_resume_transfer_client_none_pauses_for_disconnect(self):
        self.svc.controller.get_task_async = AsyncMock(
            return_value={
                "task_id": "r-nc",
                "type": "download",
                "is_folder": False,
                "status": "paused",
                "total_size": 100,
                "name": "a.bin",
            }
        )
        progress_cb = MagicMock()
        with patch(
            "core_app.application.transfer.transfer_service.utils.ensure_client_connected",
            new_callable=AsyncMock,
            return_value=None,
        ):
            await self.svc.resume_transfer("r-nc", progress_cb)

        self.svc.controller.mark_failed_async.assert_not_awaited()
        self.svc.controller.mark_sub_task_completed_async.assert_not_awaited()
        assert "r-nc" in self.svc._network_paused_task_ids
        assert progress_cb.call_args[0][4] == "paused"
        assert progress_cb.call_args.kwargs.get("error_code") == ErrorCode.CONNECTION_FAILED

    async def test_resume_transfer_subtask_exception_does_not_mark_completed(self):
        self.svc.controller.get_task_async = AsyncMock(
            return_value={
                "task_id": "r-exc",
                "type": "download",
                "is_folder": False,
                "status": "paused",
                "total_size": 100,
                "name": "b.bin",
                "save_path": "/tmp/b.bin",
                "file_details": {"name": "b.bin", "size": 100, "chunks": []},
                "transferred_parts": [],
            }
        )
        self.svc.downloader._download_single_item = AsyncMock(side_effect=RuntimeError("boom"))
        progress_cb = MagicMock()
        mock_client = MagicMock()
        mock_client.is_connected.return_value = True

        with patch(
            "core_app.application.transfer.transfer_service.utils.ensure_client_connected",
            new_callable=AsyncMock,
            return_value=mock_client,
        ):
            await self.svc.resume_transfer("r-exc", progress_cb)

        self.svc.controller.mark_failed_async.assert_awaited_once()
        self.svc.controller.mark_sub_task_completed_async.assert_not_awaited()
        last_call = progress_cb.call_args_list[-1]
        assert last_call[0][4] == "failed"

    async def test_resume_transfer_db_failed_status_skips_completed(self):
        initial_task = {
            "task_id": "r-dbfail",
            "type": "download",
            "is_folder": False,
            "status": "paused",
            "total_size": 100,
            "name": "c.bin",
            "save_path": "/tmp/c.bin",
            "file_details": {"name": "c.bin", "size": 100, "chunks": []},
            "transferred_parts": [],
        }
        after_task = {**initial_task, "status": "failed"}
        self.svc.controller.get_task_async = AsyncMock(side_effect=[initial_task, after_task])
        self.svc.downloader._download_single_item = AsyncMock(return_value=None)
        progress_cb = MagicMock()
        mock_client = MagicMock()
        mock_client.is_connected.return_value = True

        with patch(
            "core_app.application.transfer.transfer_service.utils.ensure_client_connected",
            new_callable=AsyncMock,
            return_value=mock_client,
        ):
            await self.svc.resume_transfer("r-dbfail", progress_cb)

        self.svc.controller.mark_sub_task_completed_async.assert_not_awaited()
        assert not any(c[0][4] == "completed" for c in progress_cb.call_args_list if len(c[0]) >= 5)

    async def test_resume_transfer_deleted_task_none_skips_completed_and_preserves_parent_handle(self):
        """P1 2.10: Deleted/None latest_info must not mark completed."""
        initial_task = {
            "task_id": "r-none",
            "type": "download",
            "is_folder": False,
            "status": "paused",
            "total_size": 100,
            "name": "gone.bin",
            "save_path": "/tmp/gone.bin",
            "file_details": {"name": "gone.bin", "size": 100, "chunks": []},
            "transferred_parts": [],
        }
        self.svc.controller.get_task_async = AsyncMock(side_effect=[initial_task, None])
        self.svc.downloader._download_single_item = AsyncMock(return_value=None)
        progress_cb = MagicMock()
        mock_client = MagicMock()
        mock_client.is_connected.return_value = True

        with patch(
            "core_app.application.transfer.transfer_service.utils.ensure_client_connected",
            new_callable=AsyncMock,
            return_value=mock_client,
        ):
            await self.svc.resume_transfer("r-none", progress_cb)

        self.svc.controller.mark_sub_task_completed_async.assert_not_awaited()
