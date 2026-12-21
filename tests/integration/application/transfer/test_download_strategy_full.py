import pytest
import asyncio
import os
from collections import defaultdict
from unittest.mock import MagicMock, AsyncMock, patch

from core_app.application.transfer.strategies.download_strategy import DownloadStrategy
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
    ctx.controller = MagicMock()
    ctx.controller.add_download_task_async = AsyncMock()
    ctx.controller.mark_failed_async = AsyncMock()
    ctx.controller.get_task_async = AsyncMock(return_value=None)
    ctx.controller.mark_sub_task_completed_async = AsyncMock()
    ctx.controller.mark_sub_task_failed_async = AsyncMock()
    ctx.controller.add_child_tasks_bulk_async = AsyncMock()
    ctx.controller.update_progress = MagicMock()
    ctx.controller.update_transferred_bytes = AsyncMock()
    ctx.controller.queue_repo = MagicMock()
    ctx.controller.queue_repo.get_main_task_status = MagicMock(return_value="queued")
    ctx.file_repo = MagicMock()
    ctx.folder_repo = MagicMock()
    ctx.metadata_manager = MagicMock()
    ctx.metadata_manager.get_file_chunks = AsyncMock(return_value=[(1, 1001, "hash_a"), (2, 1002, "hash_b")])
    ctx._active_sub_tasks = defaultdict(set)
    ctx._semaphore = asyncio.Semaphore(3)
    return ctx


def _make_progress_cb():
    calls = []

    def cb(*args, **kwargs):
        calls.append((args, kwargs))

    cb._calls = calls
    return cb


@pytest.mark.asyncio
class TestDownloadStrategyFullFlow:
    @pytest.fixture(autouse=True)
    def setup(self, tmp_path):
        self.ctx = _make_context(tmp_path)
        self.strategy = DownloadStrategy(self.ctx)
        self.tmp_path = tmp_path
        self.dest_dir = tmp_path / "downloads"
        self.dest_dir.mkdir(exist_ok=True)
        yield

    async def test_download_single_file_full_pipeline(self):
        save_path = str(self.dest_dir / "downloaded.txt")

        file_details = {
            "name": "downloaded.txt",
            "size": 1024,
            "hash": "abc123",
            "chunks": [{"part_num": 1, "message_id": 1001, "part_hash": "h1"}],
        }

        progress_cb = _make_progress_cb()

        with patch("core_app.application.transfer.strategies.download_strategy.fp") as mock_fp:
            mock_fp.get_unique_filepath = MagicMock(return_value=save_path)
            mock_fp.CHUNK_SIZE = 512 * 1024
            with patch("core_app.application.transfer.dispatcher.TransferDispatcher") as mock_disp:
                mock_disp.dispatch_download = AsyncMock()
                self.ctx.controller.get_task_async = AsyncMock(
                    return_value={"status": "transferring", "is_folder": False}
                )

                await self.strategy._download_single_item(
                    MagicMock(), "task-1", "sub-1", save_path, file_details, progress_cb
                )

        self.ctx.controller.mark_sub_task_completed_async.assert_called()

    async def test_download_folder_creates_local_structure(self):
        folder_item = {"db_id": 100, "name": "TestFolder", "task_id": "folder-task"}

        self.ctx.folder_repo.get_folder_contents_recursive = MagicMock(
            return_value={
                "folder_name": "TestFolder",
                "items": [
                    {
                        "id": 1,
                        "type": "folder",
                        "name": "SubDir",
                        "relative_path": "SubDir",
                        "size": None,
                        "hash": None,
                        "file_id": None,
                    },
                    {
                        "id": 2,
                        "type": "file",
                        "name": "file1.txt",
                        "relative_path": "file1.txt",
                        "size": 500,
                        "hash": "hash1",
                        "file_id": 10,
                    },
                    {
                        "id": 3,
                        "type": "file",
                        "name": "file2.txt",
                        "relative_path": "SubDir/file2.txt",
                        "size": 300,
                        "hash": "hash2",
                        "file_id": 20,
                    },
                ],
            }
        )

        progress_cb = _make_progress_cb()
        mock_client = MagicMock()

        with patch("core_app.application.transfer.strategies.download_strategy.fp") as mock_fp:
            mock_fp.get_unique_filepath = MagicMock(side_effect=lambda d, n: os.path.join(d, n))
            mock_fp.get_unique_dirpath = MagicMock(side_effect=lambda d, n, reserved=None: os.path.join(d, n))
            mock_fp.safe_join_under_root = MagicMock(side_effect=lambda root, rel: os.path.join(root, rel))
            mock_fp.CHUNK_SIZE = 512 * 1024
            with patch("core_app.application.transfer.dispatcher.TransferDispatcher") as mock_disp:
                mock_disp.dispatch_download = AsyncMock()

                await self.strategy._download_folder(
                    mock_client, "folder-task", folder_item, str(self.dest_dir), progress_cb
                )

        local_root = os.path.join(str(self.dest_dir), "TestFolder")
        assert os.path.exists(local_root)
        assert os.path.exists(os.path.join(local_root, "SubDir"))

    async def test_download_empty_folder_reports_failure(self):
        folder_item = {"db_id": 200, "name": "EmptyFolder", "task_id": "empty-task"}

        self.ctx.folder_repo.get_folder_contents_recursive = MagicMock(return_value=None)

        progress_cb = _make_progress_cb()
        mock_client = MagicMock()

        await self.strategy._download_folder(mock_client, "empty-task", folder_item, str(self.dest_dir), progress_cb)

        assert any("failed" in str(c) for c in progress_cb._calls)

    async def test_download_with_resume_parts(self):
        save_path = str(self.dest_dir / "resume_test.bin")
        part_path = f"{save_path}.tdrive.part"
        with open(part_path, "wb") as pf:
            pf.truncate(2 * 512 * 1024)

        file_details = {
            "name": "resume_test.bin",
            "size": 2 * 512 * 1024,
            "hash": "resume_hash",
            "chunks": [
                {"part_num": 1, "message_id": 2001, "part_hash": "rh1"},
                {"part_num": 2, "message_id": 2002, "part_hash": "rh2"},
            ],
        }

        progress_cb = _make_progress_cb()

        with patch("core_app.application.transfer.strategies.download_strategy.fp") as mock_fp:
            mock_fp.get_unique_filepath = MagicMock(return_value=save_path)
            mock_fp.CHUNK_SIZE = 512 * 1024
            with patch("core_app.application.transfer.dispatcher.TransferDispatcher") as mock_disp:
                mock_disp.dispatch_download = AsyncMock()
                self.ctx.controller.get_task_async = AsyncMock(
                    return_value={"status": "transferring", "is_folder": False}
                )

                await self.strategy._download_single_item(
                    MagicMock(), "resume-task", "resume-sub", save_path, file_details, progress_cb, resume_parts={1}
                )

        call_kwargs = mock_disp.dispatch_download.call_args
        assert call_kwargs[1].get("completed_parts") == {1} or (
            call_kwargs.kwargs and call_kwargs.kwargs.get("completed_parts") == {1}
        )

    async def test_download_with_missing_part_file_resets_resume_parts(self):
        """Missing .tdrive.part must reset recorded resume_parts and clear persisted task_progress."""
        save_path = str(self.dest_dir / "missing_part_test.bin")
        file_details = {
            "name": "missing_part_test.bin",
            "size": 2 * 512 * 1024,
            "hash": "missing_part_hash",
            "chunks": [
                {"part_num": 1, "message_id": 2001, "part_hash": "rh1"},
                {"part_num": 2, "message_id": 2002, "part_hash": "rh2"},
            ],
        }
        self.ctx.controller.clear_progress_parts_async = AsyncMock()
        progress_cb = _make_progress_cb()

        with patch("core_app.application.transfer.strategies.download_strategy.fp") as mock_fp:
            mock_fp.get_unique_filepath = MagicMock(return_value=save_path)
            mock_fp.CHUNK_SIZE = 512 * 1024
            with patch("core_app.application.transfer.dispatcher.TransferDispatcher") as mock_disp:
                mock_disp.dispatch_download = AsyncMock()
                self.ctx.controller.get_task_async = AsyncMock(
                    return_value={
                        "status": "transferring",
                        "is_folder": False,
                    }
                )

                await self.strategy._download_single_item(
                    MagicMock(),
                    "missing-part-task",
                    "missing-part-sub",
                    save_path,
                    file_details,
                    progress_cb,
                    resume_parts={1},
                )

        self.ctx.controller.clear_progress_parts_async.assert_awaited_once_with("missing-part-sub")
        call_kwargs = mock_disp.dispatch_download.call_args
        assert call_kwargs.kwargs.get("completed_parts") == set()

    async def test_download_client_not_connected_returns(self):
        with patch(
            "core_app.application.transfer.strategies.download_strategy.utils.ensure_client_connected",
            new_callable=AsyncMock,
            return_value=None,
        ):
            result = await self.strategy.download_items(
                [{"type": "file", "task_id": "t1", "db_id": 1, "name": "f.txt"}],
                str(self.dest_dir),
                _make_progress_cb(),
            )
        assert result is None

    async def test_download_jit_chunk_fetching(self):
        save_path = str(self.dest_dir / "jit_test.txt")

        file_details = {"name": "jit_test.txt", "size": 512, "hash": "jit_hash", "chunks": [], "file_id": 999}

        progress_cb = _make_progress_cb()

        with patch("core_app.application.transfer.strategies.download_strategy.fp") as mock_fp:
            mock_fp.get_unique_filepath = MagicMock(return_value=save_path)
            mock_fp.CHUNK_SIZE = 512 * 1024
            with patch("core_app.application.transfer.dispatcher.TransferDispatcher") as mock_disp:
                mock_disp.dispatch_download = AsyncMock()
                self.ctx.controller.get_task_async = AsyncMock(
                    return_value={"status": "transferring", "is_folder": False}
                )

                await self.strategy._download_single_item(
                    MagicMock(), "jit-task", "jit-sub", save_path, file_details, progress_cb
                )

        self.ctx.metadata_manager.get_file_chunks.assert_called_once()
        call_args = mock_disp.dispatch_download.call_args
        assert len(call_args[1].get("file_details", file_details).get("chunks", [])) == 2

    async def test_download_zero_byte_file_creates_empty_file_and_completes(self):
        save_path = str(self.dest_dir / "empty.txt")
        file_details = {
            "name": "empty.txt",
            "size": 0,
            "hash": "0" * 64,
            "chunks": [],
            "file_id": 555,
        }
        self.ctx.metadata_manager.get_file_chunks = AsyncMock(return_value=[])
        progress_cb = _make_progress_cb()

        await self.strategy._download_single_item(
            MagicMock(), "empty-main", "empty-main", save_path, file_details, progress_cb, is_new_task=True
        )

        assert os.path.exists(save_path)
        assert os.path.getsize(save_path) == 0
        self.ctx.controller.mark_sub_task_completed_async.assert_awaited_once_with("empty-main", "empty-main")

    async def test_new_folder_download_skips_per_file_get_task_async_lookup(self):
        save_path = str(self.dest_dir / "fast.bin")
        file_details = {
            "name": "fast.bin",
            "size": 128,
            "hash": "h" * 64,
            "chunks": [{"part_num": 1, "message_id": 1001, "part_hash": "p1"}],
        }
        self.ctx.controller.get_task_async = AsyncMock()
        progress_cb = _make_progress_cb()

        with patch(
            "core_app.application.transfer.dispatcher.TransferDispatcher.dispatch_download", new_callable=AsyncMock
        ):
            await self.strategy._download_single_item(
                MagicMock(), "folder-1", "sub-1", save_path, file_details, progress_cb, is_new_task=True
            )

        self.ctx.controller.get_task_async.assert_not_awaited()

    async def test_download_cleanup_removes_part_file_too(self):
        final_file = self.dest_dir / "partial.bin"
        part_file = self.dest_dir / "partial.bin.tdrive.part"
        part_file.write_bytes(b"incomplete")

        await self.strategy.cleanup({"is_folder": False, "save_path": str(final_file)})
        assert not part_file.exists()
