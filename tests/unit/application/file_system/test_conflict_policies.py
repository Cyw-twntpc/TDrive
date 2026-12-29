"""Unit tests for same-name conflict policies across repositories, FileService, upload, and download."""

import asyncio
import hashlib
import os
import time
from collections import defaultdict
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from core_app.application.file_system.file_service import FileService
from core_app.application.transfer.dispatcher import TransferDispatcher
from core_app.application.transfer.strategies.download_strategy import DownloadStrategy
from core_app.application.transfer.strategies.upload_strategy import UploadStrategy
from core_app.core import errors
from core_app.core.errors import ErrorCode
from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository
from core_app.infrastructure.database.main_db.repositories.folder_repository import FolderRepository
from core_app.infrastructure.database.main_db.repositories.trash_repository import TrashRepository


def _get_root_id(db) -> int:
    with db.main_db.locked_connection() as conn:
        row = conn.execute("SELECT id FROM folders WHERE parent_id IS NULL AND name = 'TDrive'").fetchone()
        return int(row["id"])


def _get_folder_total_size(db, folder_id: int) -> float:
    with db.main_db.locked_connection() as conn:
        row = conn.execute("SELECT total_size FROM folders WHERE id = ?", (folder_id,)).fetchone()
        return float(row["total_size"]) if row else 0.0


def _norm_path(path: str) -> str:
    """Normalize paths the same way the strategy context does, including Windows long-path prefixes."""
    if not path:
        return ""
    cleaned = path.replace("\\\\?\\", "")
    return os.path.normpath(os.path.abspath(cleaned))


def _make_upload_context(in_memory_db):
    """Build a lightweight TransferService-like context backed by in-memory repositories."""
    queue_repo = SimpleNamespace(
        get_main_task_status=lambda _task_id: "uploading",
        update_sub_task_status=lambda *a, **k: None,
        mark_task_transferring=lambda *a, **k: None,
        add_task_thumbnail=lambda *a, **k: None,
    )
    controller = SimpleNamespace(
        queue_repo=queue_repo,
        add_upload_task_async=AsyncMock(),
        add_download_task_async=AsyncMock(),
        add_child_tasks_bulk_async=AsyncMock(),
        mark_sub_task_completed_async=AsyncMock(),
        mark_sub_task_failed_async=AsyncMock(),
        mark_failed_async=AsyncMock(),
        record_created_artifact_async=AsyncMock(),
        record_created_artifact=MagicMock(),
        update_progress=MagicMock(),
        update_transferred_bytes=AsyncMock(),
        set_file_hash_async=AsyncMock(),
        get_created_artifacts=MagicMock(return_value=[]),
        get_task_async=AsyncMock(return_value=None),
        get_main_task_status_async=AsyncMock(return_value="completed"),
        update_task_total_size_async=AsyncMock(),
    )
    shared_state = SimpleNamespace(
        group_id=-1001,
        api_id=1,
        active_tasks={},
        background_tasks=set(),
        client=MagicMock(),
    )
    return SimpleNamespace(
        db=in_memory_db.main_db,
        controller=controller,
        file_repo=FileRepository(in_memory_db.main_db),
        folder_repo=FolderRepository(in_memory_db.main_db),
        trash_repo=TrashRepository(in_memory_db.main_db),
        metadata_manager=SimpleNamespace(
            process_file_transfer=AsyncMock(),
            sync_db_to_cloud=AsyncMock(),
            get_file_chunks=AsyncMock(return_value=[]),
        ),
        thumb_manager=None,
        watcher=SimpleNamespace(add_watch=MagicMock()),
        shared_state=shared_state,
        _semaphore=asyncio.Semaphore(4),
        _active_sub_tasks=defaultdict(set),
        _cancelled_task_ids=set(),
        _normalize_path=_norm_path,
        _trigger_folder_refresh=MagicMock(),
        concurrency_limit=2,
    )


def _prepare_upload_strategy(monkeypatch, in_memory_db):
    """Create an UploadStrategy whose previews and chunk dispatch are stubbed for DB conflict tests."""
    ctx = _make_upload_context(in_memory_db)
    strategy = UploadStrategy(ctx)
    monkeypatch.setattr(strategy, "_generate_upload_previews", AsyncMock(return_value=(None, None, None)))
    monkeypatch.setattr(strategy, "_finalize_doc_preview", AsyncMock(return_value=(None, None, None)))
    dispatch_mock = AsyncMock(return_value=[])
    monkeypatch.setattr(TransferDispatcher, "dispatch_upload", dispatch_mock)
    client = MagicMock()
    client.delete_messages = AsyncMock()
    return ctx, strategy, client, dispatch_mock


def _make_download_context(contents=None, *, task_status="downloading", client=None):
    """Build a lightweight TransferService-like context for DownloadStrategy conflict tests."""
    queue_repo = SimpleNamespace(get_main_task_status=lambda _task_id: task_status)
    controller = SimpleNamespace(
        queue_repo=queue_repo,
        add_download_task_async=AsyncMock(),
        add_child_tasks_bulk_async=AsyncMock(),
        mark_sub_task_completed_async=AsyncMock(),
        mark_sub_task_failed_async=AsyncMock(),
        mark_failed_async=AsyncMock(),
        update_progress=MagicMock(),
        update_transferred_bytes=AsyncMock(),
        get_task_async=AsyncMock(return_value={"status": "completed"}),
        get_main_task_status_async=AsyncMock(return_value="completed"),
    )
    shared_state = SimpleNamespace(
        client=client or MagicMock(),
        active_tasks={},
        background_tasks=set(),
        api_id=1,
        download_rate_limiter=None,
    )
    return SimpleNamespace(
        shared_state=shared_state,
        folder_repo=SimpleNamespace(get_folder_contents_recursive=lambda _fid: contents),
        metadata_manager=SimpleNamespace(),
        controller=controller,
        watcher=SimpleNamespace(add_watch=MagicMock()),
        _active_sub_tasks=defaultdict(set),
        _cancelled_task_ids=set(),
        _semaphore=asyncio.Semaphore(4),
        file_repo=SimpleNamespace(get_file_details=lambda _id: None),
    )


class TestRepositoryConflictPolicies:
    def test_add_file_overwrite_rename_skip_and_fail(self, in_memory_db):
        root_id = _get_root_id(in_memory_db)
        file_repo = FileRepository(in_memory_db.main_db)
        trash_repo = TrashRepository(in_memory_db.main_db)

        _, ui_1 = file_repo.add_file(root_id, "report.txt", time.time(), file_hash="h1", size=100)

        with pytest.raises(errors.ItemAlreadyExistsError):
            file_repo.add_file(root_id, "report.txt", time.time(), file_hash="h2", size=200, conflict_policy="fail")

        with pytest.raises(errors.ItemAlreadyExistsError):
            file_repo.add_file(root_id, "report.txt", time.time(), file_hash="h2", size=200, conflict_policy="skip")

        # rename keeps both with stem (1).ext
        _, ui_ren = file_repo.add_file(
            root_id, "report.txt", time.time(), file_hash="h2", size=200, conflict_policy="rename"
        )
        details_ren = file_repo.get_file_details(ui_ren)
        assert details_ren is not None
        assert details_ren["name"] == "report (1).txt"
        assert _get_folder_total_size(in_memory_db, root_id) == pytest.approx(300.0)

        # overwrite soft-deletes old file into Recycle Bin and keeps total_size exact
        _, ui_ow = file_repo.add_file(
            root_id, "report.txt", time.time(), file_hash="h3", size=50, conflict_policy="overwrite"
        )
        assert ui_ow != ui_1
        assert _get_folder_total_size(in_memory_db, root_id) == pytest.approx(250.0)
        trashed = trash_repo.get_trashed_items()
        assert any(item["id"] == ui_1 and item["name"] == "report.txt" for item in trashed["files"])

    def test_dotfile_and_extensionless_rename(self, in_memory_db):
        root_id = _get_root_id(in_memory_db)
        file_repo = FileRepository(in_memory_db.main_db)
        file_repo.add_file(root_id, "README", time.time(), file_hash="r1", size=10)
        _, r2 = file_repo.add_file(root_id, "README", time.time(), file_hash="r2", size=10, conflict_policy="rename")
        assert file_repo.get_file_details(r2)["name"] == "README (1)"

        file_repo.add_file(root_id, ".gitignore", time.time(), file_hash="g1", size=10)
        _, g2 = file_repo.add_file(
            root_id, ".gitignore", time.time(), file_hash="g2", size=10, conflict_policy="rename"
        )
        assert file_repo.get_file_details(g2)["name"] == ".gitignore (1)"

    def test_move_file_and_nested_folder_merge_preserve_sizes(self, in_memory_db):
        root_id = _get_root_id(in_memory_db)
        file_repo = FileRepository(in_memory_db.main_db)
        folder_repo = FolderRepository(in_memory_db.main_db)
        trash_repo = TrashRepository(in_memory_db.main_db)

        src = folder_repo.add_folder(root_id, "src")
        dst = folder_repo.add_folder(root_id, "dst")
        src_proj = folder_repo.add_folder(src, "proj")
        dst_proj = folder_repo.add_folder(dst, "proj")

        file_repo.add_file(src_proj, "a.txt", time.time(), file_hash="a_new", size=40)
        file_repo.add_file(src_proj, "only_src.txt", time.time(), file_hash="os1", size=30)
        _, old_a = file_repo.add_file(dst_proj, "a.txt", time.time(), file_hash="a_old", size=10)
        file_repo.add_file(dst_proj, "only_dst.txt", time.time(), file_hash="od1", size=20)

        assert folder_repo.move_folder(src_proj, dst, conflict_policy="skip") == "skipped"
        assert folder_repo.move_folder(src_proj, dst, conflict_policy="overwrite") == "merged"

        # Empty source folder deleted; dst/proj has a_new(40), only_src(30), only_dst(20) = 90
        assert folder_repo.check_folder_exists(src_proj) is False
        assert _get_folder_total_size(in_memory_db, src) == pytest.approx(0.0)
        assert _get_folder_total_size(in_memory_db, dst_proj) == pytest.approx(90.0)
        assert _get_folder_total_size(in_memory_db, dst) == pytest.approx(90.0)
        assert _get_folder_total_size(in_memory_db, root_id) == pytest.approx(90.0)
        assert any(item["id"] == old_a for item in trash_repo.get_trashed_items()["files"])

        # Circular merge must remain blocked even with overwrite
        sub = folder_repo.add_folder(dst_proj, "sub")
        with pytest.raises(errors.InvalidOperationError):
            folder_repo.move_folder(dst_proj, sub, conflict_policy="overwrite")

    def test_file_repository_move_file_all_policies(self, in_memory_db):
        root_id = _get_root_id(in_memory_db)
        file_repo = FileRepository(in_memory_db.main_db)
        folder_repo = FolderRepository(in_memory_db.main_db)
        trash_repo = TrashRepository(in_memory_db.main_db)

        src = folder_repo.add_folder(root_id, "src")
        dst = folder_repo.add_folder(root_id, "dst")
        _, src_map = file_repo.add_file(src, "doc.txt", time.time(), file_hash="src_hash", size=40)
        _, dst_map = file_repo.add_file(dst, "doc.txt", time.time(), file_hash="dst_hash", size=10)

        def _map_folder(map_id: int) -> int:
            with in_memory_db.main_db.locked_connection() as conn:
                row = conn.execute("SELECT folder_id FROM file_folder_map WHERE id = ?", (map_id,)).fetchone()
                return int(row["folder_id"])

        # Moving into the same folder is a no-op reported as moved.
        assert file_repo.move_file(src_map, src, conflict_policy="fail") == "moved"

        with pytest.raises(errors.ItemAlreadyExistsError):
            file_repo.move_file(src_map, dst, conflict_policy="fail")

        # Skip leaves the source untouched and preserves exact folder sizes.
        assert file_repo.move_file(src_map, dst, conflict_policy="skip") == "skipped"
        assert _map_folder(src_map) == src
        assert file_repo.get_file_details(src_map)["name"] == "doc.txt"
        assert _get_folder_total_size(in_memory_db, src) == pytest.approx(40.0)
        assert _get_folder_total_size(in_memory_db, dst) == pytest.approx(10.0)
        assert _get_folder_total_size(in_memory_db, root_id) == pytest.approx(50.0)

        # Rename moves the file under stem (1).ext while both folders keep exact sizes.
        assert file_repo.move_file(src_map, dst, conflict_policy="rename") == "renamed"
        assert _map_folder(src_map) == dst
        assert file_repo.get_file_details(src_map)["name"] == "doc (1).txt"
        assert _get_folder_total_size(in_memory_db, src) == pytest.approx(0.0)
        assert _get_folder_total_size(in_memory_db, dst) == pytest.approx(50.0)
        assert _get_folder_total_size(in_memory_db, root_id) == pytest.approx(50.0)

        # Overwrite moves the old colliding map entry into Recycle Bin and keeps sizes exact.
        _, src_map2 = file_repo.add_file(src, "doc.txt", time.time(), file_hash="src_hash2", size=25)
        assert file_repo.move_file(src_map2, dst, conflict_policy="overwrite") == "overwritten"
        assert _map_folder(src_map2) == dst
        assert file_repo.get_file_details(src_map2)["name"] == "doc.txt"
        assert any(
            item["id"] == dst_map and item["name"] == "doc.txt" for item in trash_repo.get_trashed_items()["files"]
        )
        assert _get_folder_total_size(in_memory_db, src) == pytest.approx(0.0)
        assert _get_folder_total_size(in_memory_db, dst) == pytest.approx(65.0)
        assert _get_folder_total_size(in_memory_db, root_id) == pytest.approx(65.0)

    def test_folder_repository_move_folder_fail_and_rename(self, in_memory_db):
        root_id = _get_root_id(in_memory_db)
        file_repo = FileRepository(in_memory_db.main_db)
        folder_repo = FolderRepository(in_memory_db.main_db)

        src = folder_repo.add_folder(root_id, "src")
        dst = folder_repo.add_folder(root_id, "dst")
        src_proj = folder_repo.add_folder(src, "Project")
        dst_proj = folder_repo.add_folder(dst, "Project")
        file_repo.add_file(src_proj, "a.txt", time.time(), file_hash="a_src", size=15)
        file_repo.add_file(dst_proj, "b.txt", time.time(), file_hash="b_dst", size=10)

        with pytest.raises(errors.ItemAlreadyExistsError):
            folder_repo.move_folder(src_proj, dst, conflict_policy="fail")
        assert folder_repo.find_folder_by_name_in_parent(dst, "Project") == dst_proj
        assert _get_folder_total_size(in_memory_db, src) == pytest.approx(15.0)

        assert folder_repo.move_folder(src_proj, dst, conflict_policy="rename") == "renamed"
        with in_memory_db.main_db.locked_connection() as conn:
            row = conn.execute("SELECT parent_id, name FROM folders WHERE id = ?", (src_proj,)).fetchone()
        assert row["parent_id"] == dst
        assert row["name"] == "Project (2)"
        assert folder_repo.find_folder_by_name_in_parent(dst, "Project (2)") == src_proj
        assert _get_folder_total_size(in_memory_db, src_proj) == pytest.approx(15.0)
        assert _get_folder_total_size(in_memory_db, src) == pytest.approx(0.0)
        assert _get_folder_total_size(in_memory_db, dst) == pytest.approx(25.0)
        assert _get_folder_total_size(in_memory_db, root_id) == pytest.approx(25.0)


class TestFileServiceConflictAndRenameGuards:
    @pytest.mark.asyncio
    async def test_check_name_conflicts_move_policy_and_rename_stays_blocked(self, in_memory_db):
        root_id = _get_root_id(in_memory_db)
        file_repo = FileRepository(in_memory_db.main_db)
        folder_repo = FolderRepository(in_memory_db.main_db)
        src = folder_repo.add_folder(root_id, "src")
        dst = folder_repo.add_folder(root_id, "dst")
        _, f_src = file_repo.add_file(src, "doc.pdf", time.time(), file_hash="d1", size=12)
        _, f_dst = file_repo.add_file(dst, "doc.pdf", time.time(), file_hash="d2", size=8)
        file_repo.add_file(dst, "other.pdf", time.time(), file_hash="d3", size=5)

        from core_app.core.shared_state import SharedState

        svc = FileService(
            shared_state=SharedState(loop=asyncio.get_running_loop()),
            thumb_manager=MagicMock(),
        )
        try:
            check = await svc.check_name_conflicts(
                dst, [{"name": "doc.pdf", "type": "file"}, {"name": "missing.pdf", "type": "file"}]
            )
            assert check["success"] is True
            assert check["skipped_same_hash"] == []
            assert check["conflicts"] == [
                {
                    "id": None,
                    "key": "file:doc.pdf",
                    "name": "doc.pdf",
                    "display_name": "doc.pdf",
                    "type": "file",
                    "existing_id": f_dst,
                }
            ]

            # Rename collision must continue failing with ITEM_ALREADY_EXISTS
            ren_res = await svc.rename_item(f_dst, "other.pdf", "file")
            assert ren_res["success"] is False
            assert ren_res["error_code"] == ErrorCode.ITEM_ALREADY_EXISTS

            # Move overwrite succeeds and reports overwritten count
            move_res = await svc.move_items([{"id": f_src, "type": "file"}], dst, conflict_policy="overwrite")
            assert move_res["success"] is True
            assert move_res["overwritten"] == 1
        finally:
            svc.defrag_worker.stop()
            bg_tasks = list(svc.shared_state.background_tasks)
            if bg_tasks:
                await asyncio.gather(*bg_tasks, return_exceptions=True)


class TestDownloadStrategyConflictPolicies:
    @pytest.mark.asyncio
    async def test_download_items_skip_and_overwrite(self, tmp_path, monkeypatch):
        existing_file = tmp_path / "notes.txt"
        existing_file.write_bytes(b"ORIGINAL")

        events = []

        def progress_cb(*args, **kwargs):
            events.append((args, kwargs))

        fake_context = SimpleNamespace(
            shared_state=SimpleNamespace(client=MagicMock(), active_tasks={}, api_id=1),
            file_repo=SimpleNamespace(
                get_file_details=lambda db_id: {
                    "id": db_id,
                    "file_id": 100,
                    "name": "notes.txt",
                    "size": 8,
                    "hash": "h" * 64,
                    "forward_key": None,
                }
            ),
            metadata_manager=SimpleNamespace(get_file_chunks=AsyncMock(return_value=[[1, 10, "p"]])),
            controller=SimpleNamespace(add_download_task_async=AsyncMock(), mark_failed_async=AsyncMock()),
        )
        strategy = DownloadStrategy(fake_context)
        monkeypatch.setattr(
            "core_app.application.transfer.strategies.download_strategy.utils.ensure_client_connected",
            AsyncMock(return_value=fake_context.shared_state.client),
        )

        # Skip must complete immediately without modifying existing file
        await strategy.download_items(
            [{"task_id": "t_skip", "db_id": 1, "type": "file", "name": "notes.txt", "conflict_policy": "skip"}],
            str(tmp_path),
            progress_cb,
        )
        assert existing_file.read_bytes() == b"ORIGINAL"
        assert any(args[0] == "t_skip" and args[4] == "completed" for args, _ in events)
        assert fake_context.controller.add_download_task_async.await_count == 0

        # Overwrite targets exact save_path (no (1) suffix)
        captured_paths = []

        async def fake_dl_single(client, main_id, sub_id, save_path, file_details, cb, **kw):
            captured_paths.append(save_path)

        monkeypatch.setattr(strategy, "_download_single_item", fake_dl_single)
        await strategy.download_items(
            [{"task_id": "t_ow", "db_id": 1, "type": "file", "name": "notes.txt", "conflict_policy": "overwrite"}],
            str(tmp_path),
            progress_cb,
        )
        assert captured_paths == [str(existing_file)]

    @pytest.mark.asyncio
    async def test_download_items_rename_policy(self, tmp_path, monkeypatch):
        existing_file = tmp_path / "notes.txt"
        existing_file.write_bytes(b"ORIGINAL")
        events = []

        def progress_cb(*args, **kwargs):
            events.append((args, kwargs))

        fake_context = SimpleNamespace(
            shared_state=SimpleNamespace(client=MagicMock(), active_tasks={}, api_id=1),
            file_repo=SimpleNamespace(
                get_file_details=lambda db_id: {
                    "id": db_id,
                    "file_id": 100,
                    "name": "notes.txt",
                    "size": 8,
                    "hash": "h" * 64,
                    "forward_key": None,
                }
            ),
            metadata_manager=SimpleNamespace(get_file_chunks=AsyncMock(return_value=[[1, 10, "p"]])),
            controller=SimpleNamespace(add_download_task_async=AsyncMock(), mark_failed_async=AsyncMock()),
        )
        strategy = DownloadStrategy(fake_context)
        monkeypatch.setattr(
            "core_app.application.transfer.strategies.download_strategy.utils.ensure_client_connected",
            AsyncMock(return_value=fake_context.shared_state.client),
        )
        captured_paths = []

        async def fake_dl_single(client, main_id, sub_id, save_path, file_details, cb, **kw):
            captured_paths.append(save_path)

        monkeypatch.setattr(strategy, "_download_single_item", fake_dl_single)

        await strategy.download_items(
            [{"task_id": "t_ren", "db_id": 1, "type": "file", "name": "notes.txt", "conflict_policy": "rename"}],
            str(tmp_path),
            progress_cb,
        )
        assert captured_paths == [str(tmp_path / "notes (1).txt")]
        assert existing_file.read_bytes() == b"ORIGINAL"

        # Omitting conflict_policy defaults to rename for single-file downloads.
        await strategy.download_items(
            [{"task_id": "t_default", "db_id": 1, "type": "file", "name": "notes.txt"}],
            str(tmp_path),
            progress_cb,
        )
        assert captured_paths[-1] == str(tmp_path / "notes (1).txt")
        assert fake_context.controller.add_download_task_async.await_count == 2

    @pytest.mark.asyncio
    async def test_download_folder_conflict_policies(self, tmp_path):
        contents = {
            "folder_name": "Folder",
            "items": [
                {
                    "id": 1,
                    "type": "file",
                    "name": "a.txt",
                    "relative_path": "a.txt",
                    "size": 5,
                    "hash": "ha",
                    "file_id": 11,
                    "forward_key": None,
                },
                {
                    "id": 2,
                    "type": "file",
                    "name": "b.txt",
                    "relative_path": "b.txt",
                    "size": 7,
                    "hash": "hb",
                    "file_id": 12,
                    "forward_key": None,
                },
            ],
        }
        events = []

        def progress_cb(*args, **kwargs):
            events.append((args, kwargs))

        for policy in ("rename", "skip", "overwrite"):
            dest = tmp_path / policy
            existing_root = dest / "Folder"
            existing_root.mkdir(parents=True)
            original_a = existing_root / "a.txt"
            original_a.write_bytes(b"ORIGINAL")

            ctx = _make_download_context(contents)
            strategy = DownloadStrategy(ctx)
            strategy._download_single_item = AsyncMock()
            await strategy._download_folder(
                MagicMock(),
                "t_folder",
                {
                    "task_id": "t_folder",
                    "db_id": 5,
                    "name": "Folder",
                    "type": "folder",
                    "conflict_policy": policy,
                },
                str(dest),
                progress_cb,
                reserved_paths=set(),
            )

            ctx.controller.add_child_tasks_bulk_async.assert_awaited_once()
            _main_id, child_map = ctx.controller.add_child_tasks_bulk_async.await_args.args
            save_paths = {child["file_details"]["name"]: child["save_path"] for child in child_map.values()}
            if policy == "rename":
                assert set(save_paths) == {"a.txt", "b.txt"}
                assert save_paths["a.txt"] == str(dest / "Folder (1)" / "a.txt")
                assert save_paths["b.txt"] == str(dest / "Folder (1)" / "b.txt")
                assert (dest / "Folder (1)").is_dir()
            elif policy == "skip":
                assert set(save_paths) == {"b.txt"}
                assert save_paths["b.txt"] == str(dest / "Folder" / "b.txt")
                ctx.controller.add_download_task_async.assert_awaited_once()
                assert ctx.controller.add_download_task_async.await_args.args[3] == 7
            else:
                assert set(save_paths) == {"a.txt", "b.txt"}
                assert save_paths["a.txt"] == str(dest / "Folder" / "a.txt")
                assert save_paths["b.txt"] == str(dest / "Folder" / "b.txt")
            assert original_a.read_bytes() == b"ORIGINAL"

    @pytest.mark.asyncio
    async def test_download_overwrite_atomic_part_preserves_original_on_cancel(
        self, tmp_path, in_memory_db, monkeypatch
    ):
        from core_app.infrastructure.database.forward_db import ForwardRepository

        save_path = tmp_path / "file.bin"
        save_path.write_bytes(b"ORIGINAL")
        part_path = tmp_path / "file.bin.tdrive.part"
        media_rec = {"telegram_channel_id": -100900, "forward_msg_id": 55, "file_size": 12}
        monkeypatch.setattr(ForwardRepository, "get_media_by_key", lambda self, _key: media_rec)

        client = MagicMock()
        client.get_messages = AsyncMock(return_value=[SimpleNamespace(id=55, media=object())])

        async def fake_iter_download(_media, offset=0):
            yield b"PARTIAL"
            raise asyncio.CancelledError()

        client.iter_download = fake_iter_download
        progress_cb = MagicMock()
        ui_cb = MagicMock()
        ctx = _make_download_context(task_status="cancelled", client=client)
        strategy = DownloadStrategy(ctx)
        file_details = {"name": "file.bin", "size": 12, "forward_key": "forward-key-1"}

        with pytest.raises(asyncio.CancelledError):
            await strategy._download_forwarded_item(
                client, "t_cancel", "t_cancel", str(save_path), file_details, ui_cb, progress_cb
            )

        assert save_path.read_bytes() == b"ORIGINAL"
        assert not part_path.exists()
        ui_cb.assert_called()
        ctx.controller.mark_sub_task_completed_async.assert_not_awaited()


class TestUploadStrategyConflictPolicies:
    @pytest.mark.asyncio
    async def test_upload_single_file_skip_policy(self, tmp_path, in_memory_db, monkeypatch):
        ctx, strategy, client, dispatch_mock = _prepare_upload_strategy(monkeypatch, in_memory_db)
        root_id = _get_root_id(in_memory_db)
        folder_id = ctx.folder_repo.add_folder(root_id, "target")
        _, existing_map = ctx.file_repo.add_file(folder_id, "doc.txt", time.time(), file_hash="old-hash", size=5)
        local_file = tmp_path / "doc.txt"
        content = b"new-document-content"
        local_file.write_bytes(content)
        progress_cb = MagicMock()

        await strategy._upload_single_file(
            client,
            "task_skip",
            "task_skip",
            str(local_file),
            folder_id,
            progress_cb,
            known_total_size=len(content),
            is_new_task=True,
            conflict_policy="skip",
        )

        ctx.controller.mark_sub_task_completed_async.assert_awaited_once_with("task_skip", "task_skip")
        dispatch_mock.assert_not_awaited()
        assert ctx.file_repo.find_file_by_name_in_folder(folder_id, "doc.txt") == existing_map
        assert ctx.file_repo.get_file_details(existing_map)["hash"] == "old-hash"

    @pytest.mark.asyncio
    async def test_upload_single_file_rename_policy(self, tmp_path, in_memory_db, monkeypatch):
        ctx, strategy, client, dispatch_mock = _prepare_upload_strategy(monkeypatch, in_memory_db)
        root_id = _get_root_id(in_memory_db)
        folder_id = ctx.folder_repo.add_folder(root_id, "target")
        _, existing_map = ctx.file_repo.add_file(folder_id, "doc.txt", time.time(), file_hash="old-hash", size=5)
        local_file = tmp_path / "doc.txt"
        content = b"new-document-content"
        local_file.write_bytes(content)
        progress_cb = MagicMock()

        await strategy._upload_single_file(
            client,
            "task_rename",
            "task_rename",
            str(local_file),
            folder_id,
            progress_cb,
            known_total_size=len(content),
            is_new_task=True,
            conflict_policy="rename",
        )

        ctx.controller.mark_sub_task_completed_async.assert_awaited_once_with("task_rename", "task_rename")
        dispatch_mock.assert_awaited_once()
        renamed_map = ctx.file_repo.find_file_by_name_in_folder(folder_id, "doc (1).txt")
        assert renamed_map is not None and renamed_map != existing_map
        assert ctx.file_repo.get_file_details(renamed_map)["hash"] == hashlib.sha256(content).hexdigest()
        assert ctx.file_repo.find_file_by_name_in_folder(folder_id, "doc.txt") == existing_map

    @pytest.mark.asyncio
    async def test_upload_single_file_overwrite_policy(self, tmp_path, in_memory_db, monkeypatch):
        ctx, strategy, client, dispatch_mock = _prepare_upload_strategy(monkeypatch, in_memory_db)
        root_id = _get_root_id(in_memory_db)
        folder_id = ctx.folder_repo.add_folder(root_id, "target")
        _, existing_map = ctx.file_repo.add_file(folder_id, "doc.txt", time.time(), file_hash="old-hash", size=5)
        local_file = tmp_path / "doc.txt"
        content = b"new-document-content"
        local_file.write_bytes(content)
        progress_cb = MagicMock()

        await strategy._upload_single_file(
            client,
            "task_overwrite",
            "task_overwrite",
            str(local_file),
            folder_id,
            progress_cb,
            known_total_size=len(content),
            is_new_task=True,
            conflict_policy="overwrite",
        )

        ctx.controller.mark_sub_task_completed_async.assert_awaited_once_with("task_overwrite", "task_overwrite")
        dispatch_mock.assert_awaited_once()
        new_map = ctx.file_repo.find_file_by_name_in_folder(folder_id, "doc.txt")
        assert new_map is not None and new_map != existing_map
        assert ctx.file_repo.get_file_details(new_map)["hash"] == hashlib.sha256(content).hexdigest()
        assert any(item["id"] == existing_map for item in ctx.trash_repo.get_trashed_items()["files"])
        ctx._trigger_folder_refresh.assert_any_call([folder_id])
        assert _get_folder_total_size(in_memory_db, folder_id) == pytest.approx(float(len(content)))

    @pytest.mark.asyncio
    async def test_upload_single_file_fail_policy(self, tmp_path, in_memory_db, monkeypatch):
        ctx, strategy, client, dispatch_mock = _prepare_upload_strategy(monkeypatch, in_memory_db)
        root_id = _get_root_id(in_memory_db)
        folder_id = ctx.folder_repo.add_folder(root_id, "target")
        _, existing_map = ctx.file_repo.add_file(folder_id, "doc.txt", time.time(), file_hash="old-hash", size=5)
        local_file = tmp_path / "doc.txt"
        content = b"new-document-content"
        local_file.write_bytes(content)
        progress_cb = MagicMock()

        await strategy._upload_single_file(
            client,
            "task_fail",
            "task_fail",
            str(local_file),
            folder_id,
            progress_cb,
            known_total_size=len(content),
            is_new_task=True,
            conflict_policy="fail",
        )

        ctx.controller.mark_sub_task_failed_async.assert_awaited_once_with(
            "task_fail", "task_fail", ErrorCode.ITEM_ALREADY_EXISTS
        )
        ctx.controller.mark_sub_task_completed_async.assert_not_awaited()
        dispatch_mock.assert_awaited_once()
        assert ctx.file_repo.find_file_by_name_in_folder(folder_id, "doc.txt") == existing_map
        assert not ctx.trash_repo.get_trashed_items()["files"]

    @pytest.mark.asyncio
    async def test_upload_single_file_resume_honors_persisted_conflict_policy(
        self, tmp_path, in_memory_db, monkeypatch
    ):
        ctx, strategy, client, dispatch_mock = _prepare_upload_strategy(monkeypatch, in_memory_db)
        root_id = _get_root_id(in_memory_db)
        folder_id = ctx.folder_repo.add_folder(root_id, "target")
        _, existing_map = ctx.file_repo.add_file(folder_id, "doc.txt", time.time(), file_hash="old-hash", size=3)
        local_file = tmp_path / "doc.txt"
        content = b"resumed-content"
        local_file.write_bytes(content)
        progress_cb = MagicMock()

        await strategy._upload_single_file(
            client,
            "task_resume",
            "task_resume",
            str(local_file),
            folder_id,
            progress_cb,
            known_total_size=len(content),
            known_file_details={"_conflict_policy": "overwrite"},
            is_new_task=False,
            conflict_policy="fail",
        )

        ctx.controller.mark_sub_task_completed_async.assert_awaited_once_with("task_resume", "task_resume")
        dispatch_mock.assert_awaited_once()
        new_map = ctx.file_repo.find_file_by_name_in_folder(folder_id, "doc.txt")
        assert new_map is not None and new_map != existing_map
        assert any(item["id"] == existing_map for item in ctx.trash_repo.get_trashed_items()["files"])
        ctx._trigger_folder_refresh.assert_any_call([folder_id])

    @pytest.mark.asyncio
    async def test_dedup_upload_conflict_policies(self, in_memory_db, monkeypatch):
        ctx, strategy, client, _dispatch_mock = _prepare_upload_strategy(monkeypatch, in_memory_db)
        root_id = _get_root_id(in_memory_db)
        folder_id = ctx.folder_repo.add_folder(root_id, "target")
        content = b"shared-content"
        content_hash = hashlib.sha256(content).hexdigest()
        file_id, old_map = ctx.file_repo.add_file(
            folder_id, "doc.txt", time.time(), file_hash=content_hash, size=len(content)
        )
        progress_cb = MagicMock()

        # "fail" rejects the colliding filename while leaving the old map entry active.
        await strategy._try_dedup_upload(
            client,
            "t_dedup_fail",
            "t_dedup_fail",
            folder_id,
            "doc.txt",
            file_id,
            content_hash,
            len(content),
            [],
            0,
            True,
            progress_cb,
            file_path=None,
            conflict_policy="fail",
        )
        ctx.controller.mark_sub_task_failed_async.assert_awaited_once_with(
            "t_dedup_fail", "t_dedup_fail", ErrorCode.ITEM_ALREADY_EXISTS
        )
        assert ctx.file_repo.find_file_by_name_in_folder(folder_id, "doc.txt") == old_map
        assert not ctx.trash_repo.get_trashed_items()["files"]
        ctx.controller.record_created_artifact.assert_not_called()

        # "overwrite" soft-deletes the old map entry and links a new row to existing file_id.
        await strategy._try_dedup_upload(
            client,
            "t_dedup_ow",
            "t_dedup_ow",
            folder_id,
            "doc.txt",
            file_id,
            content_hash,
            len(content),
            [],
            0,
            True,
            progress_cb,
            file_path=None,
            conflict_policy="overwrite",
        )
        new_map = ctx.file_repo.find_file_by_name_in_folder(folder_id, "doc.txt")
        assert new_map is not None and new_map != old_map
        assert ctx.file_repo.get_file_details(new_map)["file_id"] == file_id
        assert any(item["id"] == old_map for item in ctx.trash_repo.get_trashed_items()["files"])
        ctx._trigger_folder_refresh.assert_any_call([folder_id])
        ctx.controller.record_created_artifact.assert_called_once()

        # "rename" keeps the collision-free stem (1).ext mapping to the same file_id.
        await strategy._try_dedup_upload(
            client,
            "t_dedup_ren",
            "t_dedup_ren",
            folder_id,
            "doc.txt",
            file_id,
            content_hash,
            len(content),
            [],
            0,
            True,
            progress_cb,
            file_path=None,
            conflict_policy="rename",
        )
        renamed_map = ctx.file_repo.find_file_by_name_in_folder(folder_id, "doc (1).txt")
        assert renamed_map is not None
        assert ctx.file_repo.get_file_details(renamed_map)["file_id"] == file_id
        assert ctx.file_repo.find_file_by_name_in_folder(folder_id, "doc.txt") == new_map

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "policy,expect_new_root",
        [("rename", True), ("skip", False), ("overwrite", False), ("fail", False)],
    )
    async def test_ensure_remote_folder_hierarchy_conflict_policies(
        self, tmp_path, in_memory_db, monkeypatch, policy, expect_new_root
    ):
        ctx, strategy, _client, _dispatch_mock = _prepare_upload_strategy(monkeypatch, in_memory_db)
        root_id = _get_root_id(in_memory_db)
        parent_id = ctx.folder_repo.add_folder(root_id, "parent")
        existing_id = ctx.folder_repo.add_folder(parent_id, "Folder")
        existing_sub_id = ctx.folder_repo.add_folder(existing_id, "sub")

        local_root = tmp_path / "Folder"
        (local_root / "sub").mkdir(parents=True)
        entries = [(str(local_root), ["sub"]), (str(local_root / "sub"), [])]

        path_map = await strategy._ensure_remote_folder_hierarchy(
            parent_id,
            str(local_root),
            "Folder",
            "task_hi",
            dir_walk_entries=entries,
            conflict_policy=policy,
        )

        root_key = _norm_path(str(local_root)).lower()
        sub_key = _norm_path(str(local_root / "sub")).lower()
        if expect_new_root:
            new_id = path_map[root_key]
            assert new_id != existing_id
            assert ctx.folder_repo.find_folder_by_name_in_parent(parent_id, "Folder (2)") == new_id
            created_sub = ctx.folder_repo.find_folder_by_name_in_parent(new_id, "sub")
            assert created_sub is not None
            assert path_map[sub_key] == created_sub
            ctx.controller.record_created_artifact_async.assert_any_await("task_hi", "folder", new_id)
        else:
            assert path_map[root_key] == existing_id
            assert path_map[sub_key] == existing_sub_id
            ctx.controller.record_created_artifact_async.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("policy", ["rename", "skip", "overwrite", "fail"])
    async def test_build_folder_upload_tasks_propagates_conflict_policy(
        self, tmp_path, in_memory_db, monkeypatch, policy
    ):
        import core_app.application.transfer.strategies.upload_strategy as upload_strategy_mod

        ctx, strategy, _client, _dispatch_mock = _prepare_upload_strategy(monkeypatch, in_memory_db)
        monkeypatch.setattr(upload_strategy_mod, "extract_metadata", lambda _p: {"meta": "value"})
        upload_mock = MagicMock(return_value=None)
        monkeypatch.setattr(strategy, "_upload_single_file", upload_mock)

        local_file = tmp_path / "a.txt"
        local_file.write_bytes(b"data")
        path_to_remote_id = {_norm_path(str(tmp_path)).lower(): 77}

        tasks, total_size = await strategy._build_folder_upload_tasks(
            MagicMock(),
            "task_build",
            "Folder",
            77,
            4,
            [(str(local_file), 4)],
            path_to_remote_id,
            MagicMock(),
            conflict_policy=policy,
        )

        if policy == "skip":
            assert total_size == 0
            assert tasks == []
            ctx.controller.add_child_tasks_bulk_async.assert_not_awaited()
            upload_mock.assert_not_called()
            return

        assert total_size == 4
        assert tasks == [None]
        ctx.controller.add_child_tasks_bulk_async.assert_awaited_once()
        main_task_id, child_map = ctx.controller.add_child_tasks_bulk_async.await_args.args
        assert main_task_id == "task_build"
        child = next(iter(child_map.values()))
        assert child["file_details"]["meta"] == "value"
        if policy != "fail":
            assert child["file_details"]["_conflict_policy"] == policy
        else:
            assert "_conflict_policy" not in child["file_details"]
        upload_mock.assert_called_once()
        call = upload_mock.call_args
        assert call.kwargs["known_file_details"] == child["file_details"]
        assert call.kwargs["conflict_policy"] == policy


class TestSeamlessFolderMergeAndHashConflicts:
    @pytest.mark.asyncio
    async def test_check_name_conflicts_recursive_hash_comparison_and_folder_skip(self, in_memory_db):
        root_id = _get_root_id(in_memory_db)
        file_repo = FileRepository(in_memory_db.main_db)
        folder_repo = FolderRepository(in_memory_db.main_db)

        src = folder_repo.add_folder(root_id, "src")
        dst = folder_repo.add_folder(root_id, "dst")
        src_proj = folder_repo.add_folder(src, "Proj")
        dst_proj = folder_repo.add_folder(dst, "Proj")
        src_sub = folder_repo.add_folder(src_proj, "Sub")
        dst_sub = folder_repo.add_folder(dst_proj, "Sub")

        same_fid, src_same = file_repo.add_file(src_proj, "same.txt", time.time(), file_hash="h_same", size=10)
        _, dst_same = file_repo.add_file(dst_proj, "same.txt", time.time(), file_id=same_fid, size=10)
        _, src_diff = file_repo.add_file(src_sub, "diff.txt", time.time(), file_hash="h_new", size=12)
        _, dst_diff = file_repo.add_file(dst_sub, "diff.txt", time.time(), file_hash="h_old", size=12)

        from core_app.core.shared_state import SharedState

        svc = FileService(
            shared_state=SharedState(loop=asyncio.get_running_loop()),
            thumb_manager=MagicMock(),
        )
        try:
            res = await svc.check_name_conflicts(dst, [{"id": src_proj, "name": "Proj", "type": "folder"}])
            assert res["success"] is True
            assert res["skipped_same_hash"] == [
                {
                    "id": src_same,
                    "key": f"file:{src_same}",
                    "name": "same.txt",
                    "display_name": "Proj/same.txt",
                    "type": "file",
                    "existing_id": dst_same,
                }
            ]
            assert res["conflicts"] == [
                {
                    "id": src_diff,
                    "key": f"file:{src_diff}",
                    "name": "diff.txt",
                    "display_name": "Proj/Sub/diff.txt",
                    "type": "file",
                    "existing_id": dst_diff,
                }
            ]
        finally:
            svc.defrag_worker.stop()
            bg_tasks = list(svc.shared_state.background_tasks)
            if bg_tasks:
                await asyncio.gather(*bg_tasks, return_exceptions=True)

    def test_move_folder_with_file_conflict_policies_keeps_skipped_in_source(self, in_memory_db):
        root_id = _get_root_id(in_memory_db)
        file_repo = FileRepository(in_memory_db.main_db)
        folder_repo = FolderRepository(in_memory_db.main_db)

        src = folder_repo.add_folder(root_id, "src")
        dst = folder_repo.add_folder(root_id, "dst")
        src_proj = folder_repo.add_folder(src, "Proj")
        dst_proj = folder_repo.add_folder(dst, "Proj")

        skip_fid, src_skip = file_repo.add_file(src_proj, "skip.txt", time.time(), file_hash="h_skip", size=15)
        file_repo.add_file(dst_proj, "skip.txt", time.time(), file_id=skip_fid, size=15)
        _, src_ow = file_repo.add_file(src_proj, "ow.txt", time.time(), file_hash="h_ow_new", size=20)
        file_repo.add_file(dst_proj, "ow.txt", time.time(), file_hash="h_ow_old", size=5)
        _, src_ren = file_repo.add_file(src_proj, "ren.txt", time.time(), file_hash="h_ren_new", size=10)
        file_repo.add_file(dst_proj, "ren.txt", time.time(), file_hash="h_ren_old", size=10)

        outcome = folder_repo.move_folder(
            src_proj,
            dst,
            conflict_policy="overwrite",
            file_conflict_policies={str(src_skip): "skip", src_ow: "overwrite", src_ren: "rename"},
        )
        assert outcome == "merged"
        assert folder_repo.check_folder_exists(src_proj) is True
        assert file_repo.find_file_by_name_in_folder(src_proj, "skip.txt") == src_skip
        assert file_repo.find_file_by_name_in_folder(dst_proj, "ow.txt") == src_ow
        assert file_repo.find_file_by_name_in_folder(dst_proj, "ren (1).txt") == src_ren
        assert _get_folder_total_size(in_memory_db, src_proj) == pytest.approx(15.0)
        assert _get_folder_total_size(in_memory_db, dst_proj) == pytest.approx(55.0)

    def test_check_upload_and_download_conflicts_hash_aware(self, tmp_path, in_memory_db):
        from core_app.presentation.web_bridge.service_mixins.files_transfer_mixin import FilesTransferServiceMixin

        root_id = _get_root_id(in_memory_db)
        file_repo = FileRepository(in_memory_db.main_db)
        folder_repo = FolderRepository(in_memory_db.main_db)
        remote_folder = folder_repo.add_folder(root_id, "Docs")

        same_bytes = b"identical-content"
        same_hash = hashlib.sha256(same_bytes).hexdigest()
        old_bytes = b"old-content-1234"
        old_hash = hashlib.sha256(old_bytes).hexdigest()
        new_bytes = b"new-content-5678"

        _, remote_same_id = file_repo.add_file(
            remote_folder, "same.txt", time.time(), file_hash=same_hash, size=len(same_bytes)
        )
        _, remote_diff_id = file_repo.add_file(
            remote_folder, "diff.txt", time.time(), file_hash=old_hash, size=len(old_bytes)
        )

        local_dir = tmp_path / "Docs"
        local_dir.mkdir()
        local_same = local_dir / "same.txt"
        local_same.write_bytes(same_bytes)
        local_diff = local_dir / "diff.txt"
        local_diff.write_bytes(new_bytes)

        mixin = FilesTransferServiceMixin()
        up_res = mixin.check_upload_conflicts(root_id, [str(local_dir)])
        assert up_res["success"] is True
        assert [e["display_name"] for e in up_res["skipped_same_hash"]] == ["Docs/same.txt"]
        assert [e["display_name"] for e in up_res["conflicts"]] == ["Docs/diff.txt"]

        dl_res = mixin.check_local_download_conflicts(
            [{"db_id": remote_folder, "name": "Docs", "type": "folder"}], str(tmp_path)
        )
        assert dl_res["success"] is True
        assert [e["db_id"] for e in dl_res["skipped_same_hash"]] == [remote_same_id]
        assert [e["db_id"] for e in dl_res["conflicts"]] == [remote_diff_id]

    @pytest.mark.asyncio
    async def test_upload_folder_tasks_and_download_folder_honor_file_conflict_policies(
        self, tmp_path, in_memory_db, monkeypatch
    ):
        import core_app.application.transfer.strategies.upload_strategy as upload_strategy_mod

        ctx, strategy, _client, _dispatch_mock = _prepare_upload_strategy(monkeypatch, in_memory_db)
        monkeypatch.setattr(upload_strategy_mod, "extract_metadata", lambda _p: {"meta": "v"})
        upload_mock = MagicMock(return_value=None)
        monkeypatch.setattr(strategy, "_upload_single_file", upload_mock)

        f_skip = tmp_path / "skip.txt"
        f_skip.write_bytes(b"1111")
        f_ow = tmp_path / "ow.txt"
        f_ow.write_bytes(b"22222")
        path_map = {_norm_path(str(tmp_path)).lower(): 77}

        tasks, total_size = await strategy._build_folder_upload_tasks(
            MagicMock(),
            "task_fp",
            "Folder",
            77,
            9,
            [(str(f_skip), 4), (str(f_ow), 5)],
            path_map,
            MagicMock(),
            conflict_policy="fail",
            file_conflict_policies={str(f_skip): "skip", str(f_ow): "overwrite"},
        )
        assert total_size == 5
        assert len(tasks) == 1
        assert upload_mock.call_args.kwargs["conflict_policy"] == "overwrite"

        # Download folder honors per-file skip and rename inside merged folder
        dest_root = tmp_path / "dest"
        merged_dir = dest_root / "Docs"
        merged_dir.mkdir(parents=True)
        (merged_dir / "skip.txt").write_bytes(b"KEEP")
        (merged_dir / "ren.txt").write_bytes(b"ORIG")

        contents = {
            "folder_name": "Docs",
            "items": [
                {
                    "id": 1,
                    "file_id": 11,
                    "type": "file",
                    "name": "skip.txt",
                    "relative_path": "skip.txt",
                    "size": 4,
                    "hash": "h1",
                },
                {
                    "id": 2,
                    "file_id": 12,
                    "type": "file",
                    "name": "ren.txt",
                    "relative_path": "ren.txt",
                    "size": 4,
                    "hash": "h2",
                },
            ],
        }
        dl_ctx = _make_download_context(contents=contents)
        dl_strategy = DownloadStrategy(dl_ctx)
        dl_calls = []

        async def _fake_dl(_client, _mid, _sid, save_path, file_details, _cb, **_kw):
            dl_calls.append((save_path, file_details["name"]))

        monkeypatch.setattr(dl_strategy, "_download_single_item", _fake_dl)
        await dl_strategy._download_folder(
            MagicMock(),
            "dl_main",
            {
                "db_id": 99,
                "name": "Docs",
                "conflict_policy": "overwrite",
                "file_conflict_policies": {"1": "skip", "2": "rename"},
            },
            str(dest_root),
            MagicMock(),
        )
        assert len(dl_calls) == 1
        assert os.path.basename(dl_calls[0][0]) == "ren (1).txt"
        assert (merged_dir / "skip.txt").read_bytes() == b"KEEP"

    def test_move_folder_explicit_empty_policies_fails_closed_and_updates_dest_mtime(self, in_memory_db):
        root_id = _get_root_id(in_memory_db)
        file_repo = FileRepository(in_memory_db.main_db)
        folder_repo = FolderRepository(in_memory_db.main_db)

        src = folder_repo.add_folder(root_id, "src")
        dst = folder_repo.add_folder(root_id, "dst")
        src_proj = folder_repo.add_folder(src, "Proj")
        dst_proj = folder_repo.add_folder(dst, "Proj")
        _, src_f = file_repo.add_file(src_proj, "a.txt", time.time(), file_hash="h_new", size=12)
        _, dst_f = file_repo.add_file(dst_proj, "a.txt", time.time(), file_hash="h_old", size=8)

        with in_memory_db.main_db.transaction() as conn:
            conn.execute("UPDATE folders SET modif_date = ? WHERE id = ?", (1000.0, dst_proj))

        # Empty explicit map means pre-check approved zero overwrites: unlisted collision must fail closed.
        with pytest.raises(errors.ItemAlreadyExistsError):
            folder_repo.move_folder(src_proj, dst, conflict_policy="overwrite", file_conflict_policies={})
        assert file_repo.find_file_by_name_in_folder(src_proj, "a.txt") == src_f
        assert file_repo.find_file_by_name_in_folder(dst_proj, "a.txt") == dst_f

        # Explicit overwrite succeeds and bumps destination folder modif_date.
        assert (
            folder_repo.move_folder(
                src_proj, dst, conflict_policy="overwrite", file_conflict_policies={src_f: "overwrite"}
            )
            == "merged"
        )
        with in_memory_db.main_db.locked_connection() as conn:
            modif = conn.execute("SELECT modif_date FROM folders WHERE id = ?", (dst_proj,)).fetchone()["modif_date"]
        assert float(modif) > 1000.0

    @pytest.mark.asyncio
    async def test_check_name_conflicts_detects_intra_batch_file_and_folder_collisions(self, in_memory_db):
        root_id = _get_root_id(in_memory_db)
        file_repo = FileRepository(in_memory_db.main_db)
        folder_repo = FolderRepository(in_memory_db.main_db)

        src_a = folder_repo.add_folder(root_id, "src_a")
        src_b = folder_repo.add_folder(root_id, "src_b")
        dst = folder_repo.add_folder(root_id, "dst")
        proj_a = folder_repo.add_folder(src_a, "Proj")
        proj_b = folder_repo.add_folder(src_b, "Proj")

        _, f_top_a = file_repo.add_file(src_a, "top.txt", time.time(), file_hash="ht1", size=5)
        _, f_top_b = file_repo.add_file(src_b, "top.txt", time.time(), file_hash="ht2", size=5)
        same_fid, _ = file_repo.add_file(proj_a, "same.txt", time.time(), file_hash="hs", size=5)
        _, f_same_b = file_repo.add_file(proj_b, "same.txt", time.time(), file_id=same_fid, size=5)
        file_repo.add_file(proj_a, "diff.txt", time.time(), file_hash="hd1", size=5)
        _, f_diff_b = file_repo.add_file(proj_b, "diff.txt", time.time(), file_hash="hd2", size=5)

        from core_app.core.shared_state import SharedState

        svc = FileService(shared_state=SharedState(loop=asyncio.get_running_loop()), thumb_manager=MagicMock())
        try:
            res = await svc.check_name_conflicts(
                dst,
                [
                    {"id": f_top_a, "name": "top.txt", "type": "file"},
                    {"id": f_top_b, "name": "top.txt", "type": "file"},
                    {"id": proj_a, "name": "Proj", "type": "folder"},
                    {"id": proj_b, "name": "Proj", "type": "folder"},
                ],
            )
            assert res["success"] is True
            assert {c["id"] for c in res["conflicts"]} == {f_top_b, f_diff_b}
            assert {s["id"] for s in res["skipped_same_hash"]} == {f_same_b}
        finally:
            svc.defrag_worker.stop()
            bg_tasks = list(svc.shared_state.background_tasks)
            if bg_tasks:
                await asyncio.gather(*bg_tasks, return_exceptions=True)

    def test_check_upload_and_download_conflicts_intra_batch_and_blocking_dir(self, tmp_path, in_memory_db):
        from core_app.presentation.web_bridge.service_mixins.files_transfer_mixin import FilesTransferServiceMixin

        root_id = _get_root_id(in_memory_db)
        file_repo = FileRepository(in_memory_db.main_db)
        folder_repo = FolderRepository(in_memory_db.main_db)

        dir_a = tmp_path / "a" / "Docs"
        dir_b = tmp_path / "b" / "Docs"
        dir_a.mkdir(parents=True)
        dir_b.mkdir(parents=True)
        (dir_a / "same.txt").write_bytes(b"SAME")
        (dir_b / "same.txt").write_bytes(b"SAME")
        (dir_a / "diff.txt").write_bytes(b"ONE")
        (dir_b / "diff.txt").write_bytes(b"TWO")

        mixin = FilesTransferServiceMixin()
        up_res = mixin.check_upload_conflicts(root_id, [str(dir_a), str(dir_b)])
        assert up_res["success"] is True
        assert [e["display_name"] for e in up_res["skipped_same_hash"]] == ["Docs/same.txt"]
        assert [e["display_name"] for e in up_res["conflicts"]] == ["Docs/diff.txt"]

        # Local extended-length prefix normalization handles \\?\ cleanly
        normed = mixin._normalize_conflict_local_path(r"\\?\C:\some\folder\file.txt")
        assert not normed.startswith("\\\\?\\")

        # Download detects a local directory blocking a file path AND intra-batch duplicate folders
        cloud_a = folder_repo.add_folder(root_id, "BundleA")
        cloud_b = folder_repo.add_folder(root_id, "BundleB")
        sub_a = folder_repo.add_folder(cloud_a, "Pack")
        sub_b = folder_repo.add_folder(cloud_b, "Pack")
        _, f_blocked = file_repo.add_file(sub_a, "blocked.txt", time.time(), file_hash="hb", size=4)
        _, f_dup_a = file_repo.add_file(sub_a, "dup.txt", time.time(), file_hash="hd1", size=4)
        _, f_dup_b = file_repo.add_file(sub_b, "dup.txt", time.time(), file_hash="hd2", size=4)

        dl_dest = tmp_path / "dl"
        (dl_dest / "Pack" / "blocked.txt").mkdir(parents=True)

        dl_res = mixin.check_local_download_conflicts(
            [
                {"db_id": sub_a, "name": "Pack", "type": "folder"},
                {"db_id": sub_b, "name": "Pack", "type": "folder"},
            ],
            str(dl_dest),
        )
        assert dl_res["success"] is True
        assert {c["db_id"] for c in dl_res["conflicts"]} == {f_blocked, f_dup_b}
        assert f_dup_a not in {c["db_id"] for c in dl_res["conflicts"]}

    @pytest.mark.asyncio
    async def test_download_folder_reserves_paths_and_protects_unlisted_existing_files(self, tmp_path, monkeypatch):
        dest_root = tmp_path / "dest"
        merged_dir = dest_root / "Docs"
        merged_dir.mkdir(parents=True)
        (merged_dir / "unlisted.txt").write_bytes(b"KEEP_LOCAL")

        contents = {
            "folder_name": "Docs",
            "items": [
                {
                    "id": 1,
                    "file_id": 11,
                    "type": "file",
                    "name": "unlisted.txt",
                    "relative_path": "unlisted.txt",
                    "size": 5,
                    "hash": "h1",
                },
                {
                    "id": 2,
                    "file_id": 12,
                    "type": "file",
                    "name": "dup.txt",
                    "relative_path": "dup.txt",
                    "size": 5,
                    "hash": "h2",
                },
                {
                    "id": 3,
                    "file_id": 13,
                    "type": "file",
                    "name": "DUP.txt",
                    "relative_path": "DUP.txt",
                    "size": 5,
                    "hash": "h3",
                },
            ],
        }
        dl_ctx = _make_download_context(contents=contents)
        dl_strategy = DownloadStrategy(dl_ctx)
        dl_paths = []

        async def _fake_dl(_client, _mid, _sid, save_path, _details, _cb, **_kw):
            dl_paths.append(os.path.basename(save_path))

        monkeypatch.setattr(dl_strategy, "_download_single_item", _fake_dl)
        await dl_strategy._download_folder(
            MagicMock(),
            "dl_res",
            {"db_id": 99, "name": "Docs", "conflict_policy": "overwrite", "file_conflict_policies": {}},
            str(dest_root),
            MagicMock(),
        )
        # Unlisted existing file is renamed instead of silently overwritten;
        # case-variant dup.txt / DUP.txt do not collide on the OS-normalized reserved path.
        assert dl_paths[0] == "unlisted (1).txt"
        assert len({os.path.normcase(p) for p in dl_paths}) == 3
        assert (merged_dir / "unlisted.txt").read_bytes() == b"KEEP_LOCAL"

    @pytest.mark.asyncio
    async def test_upload_single_file_rename_avoids_double_suffix_on_race(self, tmp_path, in_memory_db, monkeypatch):
        ctx, strategy, client, _dispatch_mock = _prepare_upload_strategy(monkeypatch, in_memory_db)
        root_id = _get_root_id(in_memory_db)
        folder_id = ctx.folder_repo.add_folder(root_id, "target")
        ctx.file_repo.add_file(folder_id, "doc.txt", time.time(), file_hash="h_orig", size=5)
        local_file = tmp_path / "doc.txt"
        content = b"brand-new-content"
        local_file.write_bytes(content)

        # Simulate a concurrent upload grabbing "doc (1).txt" right after pre-rename calculation.
        orig_dispatch = strategy._insert_or_dedup_uploaded_file

        def _insert_with_race(*args, **kwargs):
            ctx.file_repo.add_file(folder_id, "doc (1).txt", time.time(), file_hash="h_race", size=6)
            return orig_dispatch(*args, **kwargs)

        monkeypatch.setattr(strategy, "_insert_or_dedup_uploaded_file", _insert_with_race)
        await strategy._upload_single_file(
            client,
            "task_race",
            "task_race",
            str(local_file),
            folder_id,
            MagicMock(),
            known_total_size=len(content),
            is_new_task=True,
            conflict_policy="rename",
        )
        assert ctx.file_repo.find_file_by_name_in_folder(folder_id, "doc (2).txt") is not None
        assert ctx.file_repo.find_file_by_name_in_folder(folder_id, "doc (1) (1).txt") is None

    def test_upload_conflict_uses_source_hash_and_legacy_faststart_backfill_while_download_stays_exact(
        self, tmp_path, in_memory_db, monkeypatch
    ):
        from core_app.presentation.web_bridge.service_mixins.files_transfer_mixin import FilesTransferServiceMixin

        root_id = _get_root_id(in_memory_db)
        file_repo = FileRepository(in_memory_db.main_db)

        raw_bytes = b"original-non-faststart-mp4-bytes"
        remux_bytes = b"remuxed-faststart-mp4-bytes-plus"
        raw_hash = hashlib.sha256(raw_bytes).hexdigest()
        remux_hash = hashlib.sha256(remux_bytes).hexdigest()

        legacy_raw_bytes = b"legacy-original-non-faststart-mp4"
        legacy_remux_bytes = b"legacy-remuxed-faststart-mp4-plus"
        legacy_raw_hash = hashlib.sha256(legacy_raw_bytes).hexdigest()
        legacy_remux_hash = hashlib.sha256(legacy_remux_bytes).hexdigest()

        # Case 1: file already has source_hash recorded -> O(1) auto-skip on upload, no remux.
        file_repo.add_file(
            root_id,
            "known.mp4",
            time.time(),
            file_hash=remux_hash,
            size=len(remux_bytes),
            source_hash=raw_hash,
        )
        local_known = tmp_path / "known.mp4"
        local_known.write_bytes(raw_bytes)

        # Case 2: legacy file without source_hash -> upload calls migration hook and backfills source_hash.
        legacy_fid, legacy_map_id = file_repo.add_file(
            root_id,
            "legacy.mp4",
            time.time(),
            file_hash=legacy_remux_hash,
            size=len(legacy_remux_bytes),
        )
        local_legacy = tmp_path / "legacy.mp4"
        local_legacy.write_bytes(legacy_raw_bytes)

        mixin = FilesTransferServiceMixin()
        compat_calls = []

        def _fake_compat(
            local_path,
            remote_details,
            *,
            auto_faststart_enabled,
            to_extended_fn,
            local_source_hash=None,
            hash_fn=None,
            on_matched_source_hash=None,
            **_kw,
        ):
            compat_calls.append(os.path.basename(local_path))
            if remote_details.get("file_id") == legacy_fid and on_matched_source_hash is not None:
                on_matched_source_hash(legacy_fid, legacy_raw_hash)
                return True
            return False

        monkeypatch.setattr("core_app.migrations.matches_legacy_faststart_file", _fake_compat)
        up_res = mixin.check_upload_conflicts(root_id, [str(local_known), str(local_legacy)])
        assert up_res["success"] is True
        assert up_res["conflicts"] == []
        assert {e["name"] for e in up_res["skipped_same_hash"]} == {"known.mp4", "legacy.mp4"}
        # known.mp4 matched source_hash directly without invoking legacy faststart compat.
        assert compat_calls == ["legacy.mp4"]
        assert file_repo.get_file_details(legacy_map_id)["source_hash"] == legacy_raw_hash

        # Download pre-check must NOT auto-skip via source_hash or invoke faststart compat.
        compat_calls.clear()
        dl_res = mixin.check_local_download_conflicts(
            [{"db_id": legacy_map_id, "name": "legacy.mp4", "type": "file"}],
            str(tmp_path),
        )
        assert dl_res["success"] is True
        assert compat_calls == []
        assert dl_res["skipped_same_hash"] == []
        assert [c["name"] for c in dl_res["conflicts"]] == ["legacy.mp4"]

    @pytest.mark.asyncio
    async def test_check_name_conflicts_cross_matches_source_hash(self, in_memory_db):
        root_id = _get_root_id(in_memory_db)
        file_repo = FileRepository(in_memory_db.main_db)
        folder_repo = FolderRepository(in_memory_db.main_db)

        src = folder_repo.add_folder(root_id, "src")
        dst = folder_repo.add_folder(root_id, "dst")
        _, src_map = file_repo.add_file(
            src, "movie.mp4", time.time(), file_hash="h_remux", size=100, source_hash="h_orig"
        )
        _, dst_map = file_repo.add_file(dst, "movie.mp4", time.time(), file_hash="h_orig", size=100)

        from core_app.core.shared_state import SharedState

        svc = FileService(shared_state=SharedState(loop=asyncio.get_running_loop()), thumb_manager=MagicMock())
        try:
            res = await svc.check_name_conflicts(dst, [{"id": src_map, "name": "movie.mp4", "type": "file"}])
            assert res["success"] is True
            assert res["conflicts"] == []
            assert [s["id"] for s in res["skipped_same_hash"]] == [src_map]
            assert [s["existing_id"] for s in res["skipped_same_hash"]] == [dst_map]
        finally:
            svc.defrag_worker.stop()
            bg_tasks = list(svc.shared_state.background_tasks)
            if bg_tasks:
                await asyncio.gather(*bg_tasks, return_exceptions=True)

    @pytest.mark.asyncio
    async def test_upload_single_file_option_b_dedups_via_source_hash_before_remux(
        self, tmp_path, in_memory_db, monkeypatch
    ):
        ctx, strategy, client, dispatch_mock = _prepare_upload_strategy(monkeypatch, in_memory_db)
        root_id = _get_root_id(in_memory_db)
        folder_id = ctx.folder_repo.add_folder(root_id, "target")
        local_file = tmp_path / "clip.mp4"
        raw_bytes = b"original-moov-after-mdat-bytes"
        local_file.write_bytes(raw_bytes)
        raw_hash = hashlib.sha256(raw_bytes).hexdigest()

        existing_fid, _ = ctx.file_repo.add_file(
            root_id, "old.mp4", time.time(), file_hash="h_remux_existing", size=30, source_hash=raw_hash
        )
        prepare_mock = MagicMock()
        monkeypatch.setattr(
            "core_app.application.transfer.strategies.upload.file_batch.inspect_mp4_moov_layout",
            lambda _p: "moov_after_mdat",
        )
        monkeypatch.setattr(
            "core_app.application.transfer.strategies.upload.file_batch.prepare_faststart_upload_file",
            prepare_mock,
        )
        fake_settings = MagicMock()
        fake_settings.get.return_value = True
        monkeypatch.setattr(
            "core_app.application.transfer.strategies.upload.file_batch.SettingsManager",
            lambda: fake_settings,
        )

        await strategy._upload_single_file(
            client,
            "task_opt_b",
            "task_opt_b",
            str(local_file),
            folder_id,
            MagicMock(),
            known_total_size=len(raw_bytes),
            is_new_task=True,
        )
        prepare_mock.assert_not_called()
        dispatch_mock.assert_not_awaited()
        ctx.controller.set_file_hash_async.assert_awaited_once_with("task_opt_b", "h_remux_existing")
        linked_map = ctx.file_repo.find_file_by_name_in_folder(folder_id, "clip.mp4")
        assert linked_map is not None
        assert ctx.file_repo.get_file_details(linked_map)["file_id"] == existing_fid

    @pytest.mark.asyncio
    async def test_check_name_conflicts_deduplicates_folder_collision_against_target_and_batch(self, in_memory_db):
        root_id = _get_root_id(in_memory_db)
        file_repo = FileRepository(in_memory_db.main_db)
        folder_repo = FolderRepository(in_memory_db.main_db)

        target = folder_repo.add_folder(root_id, "T")
        target_proj = folder_repo.add_folder(target, "Proj")
        src_a = folder_repo.add_folder(root_id, "A")
        a_proj = folder_repo.add_folder(src_a, "Proj")
        src_b = folder_repo.add_folder(root_id, "B")
        b_proj = folder_repo.add_folder(src_b, "Proj")

        file_repo.add_file(target_proj, "a.txt", time.time(), file_hash="h_t", size=1)
        _, a_map = file_repo.add_file(a_proj, "a.txt", time.time(), file_hash="h_a", size=1)
        _, b_map = file_repo.add_file(b_proj, "a.txt", time.time(), file_hash="h_b", size=1)

        from core_app.core.shared_state import SharedState

        svc = FileService(shared_state=SharedState(loop=asyncio.get_running_loop()), thumb_manager=MagicMock())
        try:
            res = await svc.check_name_conflicts(
                target,
                [
                    {"id": a_proj, "name": "Proj", "type": "folder"},
                    {"id": b_proj, "name": "Proj", "type": "folder"},
                ],
            )
            assert res["success"] is True
            assert [c["key"] for c in res["conflicts"]] == [f"file:{a_map}", f"file:{b_map}"]
        finally:
            svc.defrag_worker.stop()
            bg_tasks = list(svc.shared_state.background_tasks)
            if bg_tasks:
                await asyncio.gather(*bg_tasks, return_exceptions=True)

    def test_upload_conflict_respects_disabled_auto_faststart_for_source_hash(
        self, tmp_path, in_memory_db, monkeypatch
    ):
        from core_app.presentation.web_bridge.service_mixins.files_transfer_mixin import FilesTransferServiceMixin

        root_id = _get_root_id(in_memory_db)
        file_repo = FileRepository(in_memory_db.main_db)

        raw_bytes = b"raw-video-content-bytes"
        remux_bytes = b"remuxed-video-content-bytes-ok"
        file_repo.add_file(
            root_id,
            "movie.mp4",
            time.time(),
            file_hash=hashlib.sha256(remux_bytes).hexdigest(),
            size=len(remux_bytes),
            source_hash=hashlib.sha256(raw_bytes).hexdigest(),
        )
        local_file = tmp_path / "movie.mp4"
        local_file.write_bytes(raw_bytes)

        fake_settings = MagicMock()
        fake_settings.get.return_value = False
        monkeypatch.setattr("core_app.core.settings_manager.SettingsManager", lambda: fake_settings)

        mixin = FilesTransferServiceMixin()
        res = mixin.check_upload_conflicts(root_id, [str(local_file)])
        assert res["success"] is True
        assert res["skipped_same_hash"] == []
        assert [c["name"] for c in res["conflicts"]] == ["movie.mp4"]

    @pytest.mark.asyncio
    async def test_upload_single_file_rehashes_when_pre_calculated_hash_meets_faststart_remux(
        self, tmp_path, in_memory_db, monkeypatch
    ):
        ctx, strategy, client, dispatch_mock = _prepare_upload_strategy(monkeypatch, in_memory_db)
        root_id = _get_root_id(in_memory_db)
        folder_id = ctx.folder_repo.add_folder(root_id, "target")
        local_file = tmp_path / "raw.mp4"
        raw_bytes = b"original-raw-mp4-bytes"
        local_file.write_bytes(raw_bytes)
        raw_hash = hashlib.sha256(raw_bytes).hexdigest()

        remux_file = tmp_path / "remuxed.mp4"
        remux_bytes = b"remuxed-faststart-mp4-bytes-longer"
        remux_file.write_bytes(remux_bytes)
        remux_hash = hashlib.sha256(remux_bytes).hexdigest()

        fake_settings = MagicMock()
        fake_settings.get.return_value = True
        monkeypatch.setattr(
            "core_app.application.transfer.strategies.upload.file_batch.SettingsManager",
            lambda: fake_settings,
        )
        monkeypatch.setattr(
            "core_app.application.transfer.strategies.upload.file_batch.prepare_faststart_upload_file",
            lambda _p: str(remux_file),
        )

        await strategy._upload_single_file(
            client,
            "task_rehash",
            "task_rehash",
            str(local_file),
            folder_id,
            MagicMock(),
            pre_calculated_hash=raw_hash,
            known_total_size=len(raw_bytes),
            is_new_task=True,
        )
        dispatch_mock.assert_awaited_once()
        ctx.controller.set_file_hash_async.assert_awaited_once_with("task_rehash", remux_hash)
        uploaded_map = ctx.file_repo.find_file_by_name_in_folder(folder_id, "raw.mp4")
        assert uploaded_map is not None
        details = ctx.file_repo.get_file_details(uploaded_map)
        assert details["hash"] == remux_hash
        assert details["source_hash"] == raw_hash
