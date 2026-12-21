"""Regression tests for v2.3.0 stalled transfer queue and missing video thumbnail fixes."""

import asyncio
import io
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
import pytest
from PIL import Image

from core_app.application.file_system.thumbnail.manager import ThumbnailManager
from core_app.application.file_system.thumbnail.video_generator import VideoThumbnailGenerator
from core_app.application.transfer.transfer_service import PrioritySemaphore
from core_app.core.shared_state import SharedState
from core_app.infrastructure.database.transfer_db.queue_repository import QueueRepository
from core_app.infrastructure.database.transfer_db.transfer_database import TransferDatabaseConnection
from core_app.migrations import (
    VIDEO_THUMBNAIL_EXTENSIONS,
    backfill_missing_video_thumbnails,
    migrate_transfer_db,
    recover_orphaned_task_thumbnails,
    repair_v230_stalled_transfer_queue,
    run_v230_post_login_compat_repairs,
)


def _make_jpeg_bytes(color=(255, 0, 0), size=(64, 64)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="JPEG", quality=80)
    return buf.getvalue()


def _create_tiny_mp4_bytes(tmp_path, name="sample.mp4") -> bytes:
    import cv2

    p = tmp_path / name
    fourcc = cv2.VideoWriter_fourcc(*"mp4v")
    writer = cv2.VideoWriter(str(p), fourcc, 10.0, (128, 96))
    for i in range(12):
        frame = np.full((96, 128, 3), min(255, i * 20), dtype=np.uint8)
        writer.write(frame)
    writer.release()
    return p.read_bytes()


class TestV230TransferQueueCompat:
    def test_repair_normalizes_queued_pending_transferring_and_reconciles_completed(self, tmp_path):
        db_path = tmp_path / "legacy_v230_transfer.db"
        tdb = TransferDatabaseConnection(str(db_path))
        qrepo = QueueRepository(tdb)
        now = time.time()

        # Stalled single queued upload with progress rows that must survive repair.
        qrepo.create_main_task(
            {
                "task_id": "q_single",
                "type": "upload",
                "is_folder": False,
                "status": "queued",
                "total_size": 16 * 1024 * 1024,
                "created_at": now,
                "updated_at": now,
                "local_path": "C:/videos/a.mp4",
                "remote_id": 1,
            }
        )
        qrepo.create_sub_tasks_bulk(
            [
                {
                    "sub_task_id": "q_single",
                    "main_task_id": "q_single",
                    "status": "queued",
                    "local_path": "C:/videos/a.mp4",
                    "remote_id": 1,
                    "total_size": 16 * 1024 * 1024,
                }
            ]
        )
        qrepo.add_progress_part("q_single", 1, (1 << 32) | 10, "part_h1")

        # Stalled parent folder whose children all completed.
        qrepo.create_main_task(
            {
                "task_id": "q_all_done",
                "type": "upload",
                "is_folder": True,
                "status": "queued",
                "total_size": 100,
                "created_at": now,
                "updated_at": now,
                "local_path": "C:/dir",
                "remote_id": 1,
            }
        )
        qrepo.create_sub_tasks_bulk(
            [
                {
                    "sub_task_id": "q_all_done_s1",
                    "main_task_id": "q_all_done",
                    "status": "completed",
                    "local_path": "C:/dir/f1.mp4",
                    "remote_id": 1,
                    "total_size": 100,
                }
            ]
        )

        # Already transferring task and terminal failed task.
        qrepo.create_main_task(
            {
                "task_id": "x_running",
                "type": "download",
                "is_folder": False,
                "status": "transferring",
                "total_size": 1024,
                "created_at": now,
                "updated_at": now,
                "local_path": "C:/dl/b.mp4",
                "remote_id": 2,
            }
        )
        qrepo.create_main_task(
            {
                "task_id": "x_failed",
                "type": "upload",
                "is_folder": False,
                "status": "failed",
                "total_size": 1024,
                "created_at": now,
                "updated_at": now,
                "local_path": "C:/ul/c.mp4",
                "remote_id": 1,
            }
        )

        with tdb.locked_connection() as conn:
            with conn:
                stats = repair_v230_stalled_transfer_queue(conn.cursor())
            assert stats["reconciled_completed"] == 1
            assert stats["paused_main_tasks"] == 2
            assert stats["paused_sub_tasks"] == 1
            # Re-running is strictly idempotent.
            stats2 = repair_v230_stalled_transfer_queue(conn.cursor())
            assert stats2 == {"reconciled_completed": 0, "paused_main_tasks": 0, "paused_sub_tasks": 0}

        assert qrepo.get_main_task_status("q_single") == "paused"
        assert qrepo.get_sub_task_status("q_single") == "paused"
        assert qrepo.get_completed_parts_details("q_single") == [[1, (1 << 32) | 10, "part_h1"]]
        assert qrepo.get_main_task_status("q_all_done") == "completed"
        assert qrepo.get_main_task_status("x_running") == "paused"
        assert qrepo.get_main_task_status("x_failed") == "failed"

        # Opening the same DB runs migrate_transfer_db automatically via TransferDatabaseConnection.
        with tdb.locked_connection() as conn:
            with conn:
                conn.execute("UPDATE main_tasks SET status = 'pending' WHERE task_id = 'q_single'")
        with tdb.locked_connection() as conn:
            with conn:
                applied = migrate_transfer_db(conn.cursor())
        assert "transfer_repair_v230_stalled_queue" in applied
        assert qrepo.get_main_task_status("q_single") == "paused"

    def test_mark_task_transferring_preserves_terminal_and_paused(self, tmp_path):
        tdb = TransferDatabaseConnection(str(tmp_path / "mark_xfer.db"))
        qrepo = QueueRepository(tdb)
        now = time.time()
        for tid, st in (("t_queued", "queued"), ("t_paused", "paused")):
            qrepo.create_main_task(
                {
                    "task_id": tid,
                    "type": "upload",
                    "is_folder": False,
                    "status": st,
                    "total_size": 100,
                    "created_at": now,
                    "updated_at": now,
                    "local_path": f"C:/{tid}.mp4",
                    "remote_id": 1,
                }
            )
            qrepo.create_sub_tasks_bulk(
                [
                    {
                        "sub_task_id": tid,
                        "main_task_id": tid,
                        "status": st,
                        "local_path": f"C:/{tid}.mp4",
                        "remote_id": 1,
                        "total_size": 100,
                    }
                ]
            )
        qrepo.mark_task_transferring("t_queued", "t_queued", now + 1)
        qrepo.mark_task_transferring("t_paused", "t_paused", now + 1)
        assert qrepo.get_main_task_status("t_queued") == "transferring"
        assert qrepo.get_sub_task_status("t_queued") == "transferring"
        assert qrepo.get_main_task_status("t_paused") == "paused"

    @pytest.mark.asyncio
    async def test_priority_semaphore_locked_ignores_done_waiters(self):
        sem = PrioritySemaphore(1)
        done_fut = asyncio.get_running_loop().create_future()
        done_fut.set_result(True)
        sem._waiters = __import__("collections").deque([done_fut])
        sem._in_use = 0
        assert sem.locked() is False


class TestV230ThumbnailCompat:
    @pytest.mark.asyncio
    async def test_recover_orphaned_task_thumbnails_flushes_and_purges_stale(self, in_memory_db, tmp_path):
        main_db = in_memory_db.main_db
        from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository
        from core_app.infrastructure.database.main_db.repositories.folder_repository import FolderRepository

        folder_repo = FolderRepository(main_db)
        file_repo = FileRepository(main_db)
        root_id = folder_repo.get_root_id() if hasattr(folder_repo, "get_root_id") else 1
        fid_ok, _ = file_repo.add_file(
            root_id, "clip.mp4", time.time(), file_hash="h_clip_ok", size=1234, has_thumb=False
        )
        fid_fail, _ = file_repo.add_file(
            root_id, "clip2.mp4", time.time(), file_hash="h_clip_fail", size=1234, has_thumb=False
        )
        folder2 = folder_repo.add_folder(root_id, "FailFolder")
        with main_db.batch_write():
            with main_db.transaction() as conn:
                conn.execute("UPDATE file_folder_map SET folder_id = ? WHERE file_id = ?", (folder2, fid_fail))

        tdb = TransferDatabaseConnection(str(tmp_path / "thumbs_recover.db"))
        qrepo = QueueRepository(tdb)
        blob = _make_jpeg_bytes()
        qrepo.create_main_task(
            {
                "task_id": "t_ok",
                "type": "upload",
                "is_folder": False,
                "status": "paused",
                "total_size": 1234,
                "created_at": time.time(),
                "updated_at": time.time(),
                "local_path": "C:/clip.mp4",
                "remote_id": root_id,
            }
        )
        qrepo.create_main_task(
            {
                "task_id": "t_stale",
                "type": "upload",
                "is_folder": False,
                "status": "paused",
                "total_size": 100,
                "created_at": time.time(),
                "updated_at": time.time(),
                "local_path": "C:/gone.mp4",
                "remote_id": root_id,
            }
        )
        qrepo.create_main_task(
            {
                "task_id": "t_fail",
                "type": "upload",
                "is_folder": False,
                "status": "paused",
                "total_size": 1234,
                "created_at": time.time(),
                "updated_at": time.time(),
                "local_path": "C:/clip2.mp4",
                "remote_id": folder2,
            }
        )
        qrepo.add_task_thumbnail("t_ok", root_id, fid_ok, blob)
        qrepo.add_task_thumbnail("t_stale", root_id, 999999, blob)
        qrepo.add_task_thumbnail("t_fail", folder2, fid_fail, blob)

        thumb_mgr = ThumbnailManager(str(tmp_path / "local_thumbs.db"))
        try:
            mm = MagicMock()

            async def _update_folder(client, gid, f_id, tmap, tmgr, updated_file_ids=None):
                if f_id == folder2:
                    raise RuntimeError("upload failed")

            mm.update_folder_thumbnails = AsyncMock(side_effect=_update_folder)
            client = MagicMock()
            client.is_connected.return_value = True
            state = SharedState()
            state.group_id = -1001
            refreshed = []

            stats = await recover_orphaned_task_thumbnails(
                qrepo, main_db, thumb_mgr, mm, client, state, refresh_callback=refreshed.extend
            )
            assert stats["recovered_files"] == 1
            assert stats["purged_stale"] == 1
            assert stats["failed_folders"] == 1
            assert fid_ok in thumb_mgr.get_existing_file_ids([fid_ok])
            assert refreshed == [root_id]

            # Stale row and succeeded row are gone; failed folder row remains for retry.
            remaining = qrepo.get_all_task_thumbnails()
            assert [r["file_id"] for r in remaining] == [fid_fail]

            with main_db.locked_connection() as conn:
                has_thumb = conn.execute("SELECT has_thumb FROM files WHERE id = ?", (fid_ok,)).fetchone()[0]
                assert has_thumb == 1
        finally:
            thumb_mgr.close()

    @pytest.mark.asyncio
    async def test_backfill_missing_video_thumbnails_hydrates_cloud_and_extracts_missing(
        self, qapp, in_memory_db, tmp_path
    ):
        main_db = in_memory_db.main_db
        from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository

        file_repo = FileRepository(main_db)
        mp4_bytes = _create_tiny_mp4_bytes(tmp_path, "missing_thumb.mp4")

        fid_missing, _ = file_repo.add_file(
            1, "missing_thumb.mp4", time.time(), file_hash="h_miss", size=len(mp4_bytes), has_thumb=False
        )
        fid_cloud_only, _ = file_repo.add_file(
            1, "already_in_cloud.mp4", time.time(), file_hash="h_cloud", size=1000, has_thumb=True
        )
        fid_non_video, _ = file_repo.add_file(1, "notes.txt", time.time(), file_hash="h_txt", size=50, has_thumb=False)

        # Build a valid thumbs.db package containing fid_cloud_only so hydration recovers it without StreamBuffer.read.
        pkg_builder = ThumbnailManager(str(tmp_path / "pkg_src.db"))
        try:
            pkg_builder.save_thumbnails({fid_cloud_only: _make_jpeg_bytes((0, 255, 0))})
            cloud_pkg_bytes = pkg_builder.build_package_bytes([fid_cloud_only])
        finally:
            pkg_builder.close()

        with main_db.batch_write():
            with main_db.transaction() as conn:
                conn.execute(
                    "UPDATE folders SET thumbs_db_msg_id = ?, thumbs_db_hash = ? WHERE id = 1",
                    ((1 << 32) | 50, "pkg_hash"),
                )

        thumb_mgr = ThumbnailManager(str(tmp_path / "bf_local_thumbs.db"))
        try:
            state = SharedState()
            state.api_id = 123
            state.group_id = -1001
            state.active_group_index = 1
            state.group_id_map = {1: -1001}
            state.client = MagicMock()
            state.client.is_connected.return_value = True

            stream_buf = MagicMock()
            stream_buf.read = AsyncMock(return_value=mp4_bytes)
            mm = MagicMock()
            mm.update_folder_thumbnails = AsyncMock()
            mm.sync_db_to_cloud = AsyncMock()
            refreshed = []
            attempted = set()

            with patch(
                "core_app.infrastructure.telegram.telegram_comms.download_data_as_bytes",
                new=AsyncMock(return_value=cloud_pkg_bytes),
            ):
                stats = await backfill_missing_video_thumbnails(
                    main_db,
                    thumb_mgr,
                    mm,
                    stream_buf,
                    state,
                    refresh_callback=refreshed.extend,
                    attempted_file_ids=attempted,
                    busy_poll_seconds=0.0,
                )

            assert stats["backfilled"] == 1
            assert stats["skipped_existing"] == 1
            assert stats["failed"] == 0
            # Only the truly missing video should have been downloaded from StreamBuffer.
            assert stream_buf.read.await_count == 1
            assert stream_buf.read.await_args.args[0] == fid_missing
            assert fid_missing in thumb_mgr.get_existing_file_ids([fid_missing])
            assert fid_cloud_only in thumb_mgr.get_existing_file_ids([fid_cloud_only])
            assert fid_non_video not in thumb_mgr.get_existing_file_ids([fid_non_video])
            assert refreshed == [1]
            mm.update_folder_thumbnails.assert_awaited_once()
            mm.sync_db_to_cloud.assert_awaited_once()

            # Second run must skip both videos.
            stats2 = await backfill_missing_video_thumbnails(
                main_db, thumb_mgr, mm, stream_buf, state, attempted_file_ids=attempted, busy_poll_seconds=0.0
            )
            assert stats2["backfilled"] == 0
            assert stream_buf.read.await_count == 1
        finally:
            thumb_mgr.close()

    @pytest.mark.asyncio
    async def test_run_v230_post_login_compat_repairs_skips_when_closed(self):
        svc = SimpleNamespace(_closed=True)
        res = await run_v230_post_login_compat_repairs(svc)
        assert res == {"skipped": True}


class TestThumbnailRootCauseFixes:
    def test_video_extensions_cover_modern_containers(self):
        for ext in (".mp4", ".mkv", ".mov", ".m4v", ".ts", ".mts", ".m2ts", ".webm", ".3gp"):
            assert ext in VIDEO_THUMBNAIL_EXTENSIONS

    def test_thumbnail_manager_has_db_detects_missing_local_thumbnails(self, in_memory_db, tmp_path):
        main_db = in_memory_db.main_db
        from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository

        file_repo = FileRepository(main_db)
        fid, _ = file_repo.add_file(1, "old_video.mp4", time.time(), file_hash="h_old", size=500, has_thumb=True)
        thumb_mgr = ThumbnailManager(str(tmp_path / "has_db_test.db"))
        try:
            # Missing locally -> must return False so update_folder_thumbnails downloads and merges cloud thumbs.db.
            assert thumb_mgr.has_db(1) is False
            thumb_mgr.save_thumbnails({fid: _make_jpeg_bytes()})
            assert thumb_mgr.has_db(1) is True
        finally:
            thumb_mgr.close()

    def test_video_generator_ffmpeg_fallback_when_cv2_fails(self, qapp, tmp_path):
        mock_cap = MagicMock()
        mock_cap.isOpened.return_value = False
        mock_cv2 = MagicMock()
        mock_cv2.VideoCapture.return_value = mock_cap
        fake_jpg = _make_jpeg_bytes((12, 34, 56))
        fake_ffmpeg = tmp_path / "ffmpeg.exe"
        fake_ffmpeg.write_bytes(b"")

        fake_proc = MagicMock(returncode=0, stdout=fake_jpg)
        with (
            patch.dict("sys.modules", {"cv2": mock_cv2}),
            patch(
                "core_app.application.file_system.thumbnail.video_generator._resolve_managed_ffmpeg_exe",
                return_value=str(fake_ffmpeg),
            ),
            patch(
                "core_app.application.file_system.thumbnail.video_generator.subprocess.run",
                return_value=fake_proc,
            ) as mock_run,
        ):
            res = VideoThumbnailGenerator.generate(str(tmp_path / "hevc.mkv"))
        assert res == fake_jpg
        mock_run.assert_called_once()


class TestUploadAndImageThumbnailAuditFixes:
    def test_image_extensions_include_tif_and_jfif(self):
        from core_app.migrations import IMAGE_THUMBNAIL_EXTENSIONS

        for ext in (".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".ico", ".tiff", ".tif", ".jfif"):
            assert ext in IMAGE_THUMBNAIL_EXTENSIONS

    def test_transparent_rgba_png_flattens_onto_white_not_black(self, qapp, tmp_path):
        from PySide6.QtGui import QImage
        from core_app.application.file_system.thumbnail.image_generator import ImageThumbnailGenerator
        from core_app.application.preview.image.viewer import ImagePreviewer

        p = tmp_path / "alpha.png"
        Image.new("RGBA", (600, 600), (255, 0, 0, 0)).save(p)

        _prev, thumb = ImagePreviewer.generate_preview_and_thumbnail(str(p))
        assert thumb is not None and thumb.startswith(b"\xff\xd8")
        im = Image.open(io.BytesIO(thumb))
        r, g, b = im.getpixel((10, 10))
        assert r >= 250 and g >= 250 and b >= 250

        thumb2 = ImageThumbnailGenerator.generate(str(p))
        assert thumb2 is not None and thumb2.startswith(b"\xff\xd8")
        im2 = Image.open(io.BytesIO(thumb2))
        r2, g2, b2 = im2.getpixel((10, 10))
        assert r2 >= 250 and g2 >= 250 and b2 >= 250

        # _qimage_to_bytes returns None on save failure instead of empty b""
        with patch.object(QImage, "save", return_value=False):
            assert ImagePreviewer._qimage_to_bytes(QImage(10, 10, QImage.Format_RGB888), "JPG", 80) is None

    def test_image_previewer_pillow_fallback_on_allocation_error(self, qapp, tmp_path):
        from PySide6.QtGui import QImage, QImageReader
        from core_app.application.preview.image.viewer import ImagePreviewer

        p = tmp_path / "big_alpha.png"
        Image.new("RGBA", (2400, 1200), (20, 120, 220, 0)).save(p)

        with (
            patch.object(QImageReader, "read", return_value=QImage()),
            patch.object(QImageReader, "error", return_value=QImageReader.ImageReaderError.InvalidDataError),
        ):
            prev, thumb = ImagePreviewer.generate_preview_and_thumbnail(str(p))
        assert prev is not None and prev.startswith(b"\xff\xd8")
        assert thumb is not None and thumb.startswith(b"\xff\xd8")
        im = Image.open(io.BytesIO(thumb))
        r, g, b = im.getpixel((10, 10))
        assert r >= 250 and g >= 250 and b >= 250

    def test_cross_folder_dedup_sets_thumb_src_folder_id_and_compat_repair(self, in_memory_db):
        from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository
        from core_app.infrastructure.database.main_db.repositories.folder_repository import FolderRepository
        from core_app.migrations import repair_cross_folder_dedup_thumb_links

        main_db = in_memory_db.main_db
        folder_repo = FolderRepository(main_db)
        file_repo = FileRepository(main_db)
        folder_b = folder_repo.add_folder(1, "FolderB")
        with main_db.batch_write():
            with main_db.transaction() as conn:
                conn.execute("UPDATE folders SET thumbs_db_msg_id = ? WHERE id = 1", ((1 << 32) | 77,))

        fid, _ = file_repo.add_file(1, "pic.png", time.time(), file_hash="h_dedup_pic", size=500, has_thumb=True)
        # Linking existing file into FolderB must automatically point thumb_src_folder_id to folder 1.
        file_repo.add_file(folder_b, "pic_copy.png", time.time(), file_id=fid)
        with main_db.locked_connection() as conn:
            src = conn.execute("SELECT thumb_src_folder_id FROM files WHERE id = ?", (fid,)).fetchone()[0]
        assert src == 1

        # Simulate legacy v2.3.0 row where thumb_src_folder_id was left NULL.
        with main_db.batch_write():
            with main_db.transaction() as conn:
                conn.execute("UPDATE files SET thumb_src_folder_id = NULL WHERE id = ?", (fid,))
        assert repair_cross_folder_dedup_thumb_links(main_db) == 1
        with main_db.locked_connection() as conn:
            assert conn.execute("SELECT thumb_src_folder_id FROM files WHERE id = ?", (fid,)).fetchone()[0] == 1
        # Idempotent re-run.
        assert repair_cross_folder_dedup_thumb_links(main_db) == 0

    @pytest.mark.asyncio
    async def test_dedup_upload_opportunistically_backfills_missing_thumbnail(self, qapp, in_memory_db, tmp_path):
        from core_app.application.transfer.strategies.upload_strategy import UploadStrategy
        from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository

        main_db = in_memory_db.main_db
        file_repo = FileRepository(main_db)
        fid, _ = file_repo.add_file(1, "old_img.png", time.time(), file_hash="h_old_img", size=123, has_thumb=False)

        img_path = tmp_path / "old_img.png"
        Image.new("RGB", (500, 500), (10, 150, 200)).save(img_path)
        thumb_mgr = ThumbnailManager(str(tmp_path / "dedup_thumbs.db"))
        tdb = TransferDatabaseConnection(str(tmp_path / "dedup_xfer.db"))
        qrepo = QueueRepository(tdb)
        now = time.time()
        qrepo.create_main_task(
            {
                "task_id": "t_dedup_bf",
                "type": "upload",
                "is_folder": False,
                "status": "transferring",
                "total_size": 123,
                "created_at": now,
                "updated_at": now,
                "local_path": str(img_path),
                "remote_id": 1,
            }
        )
        qrepo.create_sub_tasks_bulk(
            [
                {
                    "sub_task_id": "t_dedup_bf",
                    "main_task_id": "t_dedup_bf",
                    "status": "transferring",
                    "local_path": str(img_path),
                    "remote_id": 1,
                    "total_size": 123,
                }
            ]
        )
        try:
            ctx = MagicMock()
            ctx.db = main_db
            ctx.file_repo = file_repo
            ctx.thumb_manager = thumb_mgr
            ctx.shared_state = SharedState()
            ctx.shared_state.group_id = -1001
            ctx.shared_state.api_id = 123
            ctx.metadata_manager = MagicMock()
            ctx.metadata_manager.sync_db_to_cloud = AsyncMock()
            ctx.watcher = MagicMock()
            ctx.controller = MagicMock()
            ctx.controller.queue_repo = qrepo
            ctx.controller.record_created_artifact = MagicMock()
            ctx.controller.mark_sub_task_completed_async = AsyncMock()

            strategy = UploadStrategy(ctx)
            await strategy._try_dedup_upload(
                client=MagicMock(),
                main_task_id="t_dedup_bf",
                sub_task_id="t_dedup_bf",
                parent_id=1,
                file_name="old_img_dup.png",
                existing_file_id=fid,
                original_file_hash="h_old_img",
                total_size=123,
                split_files_info=[],
                last_uploaded=0,
                is_new_task=True,
                progress_callback=MagicMock(),
                file_path=str(img_path),
            )
            assert fid in thumb_mgr.get_existing_file_ids([fid])
            with main_db.locked_connection() as conn:
                assert conn.execute("SELECT has_thumb FROM files WHERE id = ?", (fid,)).fetchone()[0] == 1
            assert len(qrepo.get_task_thumbnails("t_dedup_bf")) == 1
        finally:
            thumb_mgr.close()

    @pytest.mark.asyncio
    async def test_forward_ingest_downloads_telegram_thumbnail(self, in_memory_db, tmp_path):
        from core_app.application.ingest.forward_ingest_service import ForwardIngestService

        main_db = in_memory_db.main_db
        forward_db = in_memory_db.forward_db
        thumb_mgr = ThumbnailManager(str(tmp_path / "fwd_thumbs.db"))
        try:
            state = SharedState()
            state.api_id = 123
            state.group_id = -1001
            mm = MagicMock()
            mm.update_folder_thumbnails = AsyncMock()

            fwd = ForwardIngestService(
                state,
                main_db=main_db,
                forward_db=forward_db,
                thumb_manager=thumb_mgr,
                metadata_manager=mm,
            )
            fwd.forward_repo.register_channel(-100999, "TDrive_Forward_Vault_123_1", channel_index=1)
            fwd.ensure_active_forward_channel = AsyncMock(
                return_value={"channel_index": 1, "telegram_channel_id": -100999}
            )
            msg = MagicMock(id=42, noforwards=False, chat=MagicMock(noforwards=False), photo=MagicMock(id=555))
            msg.document = None
            msg.media = msg.photo
            msg.file = MagicMock(name="shot.jpg", size=2048, mime_type="image/jpeg")

            client = MagicMock()
            client.get_messages = AsyncMock(return_value=msg)
            client.forward_messages = AsyncMock(return_value=MagicMock(id=99))
            client.download_media = AsyncMock(return_value=_make_jpeg_bytes((40, 180, 90)))

            res = await fwd.ingest_telegram_message(client, -100500, 42, 1, file_name="shot.jpg")
            assert res["success"] is True
            fid = res["file_id"]
            assert fid in thumb_mgr.get_existing_file_ids([fid])
            with main_db.locked_connection() as conn:
                assert conn.execute("SELECT has_thumb FROM files WHERE id = ?", (fid,)).fetchone()[0] == 1
            mm.update_folder_thumbnails.assert_awaited_once()
        finally:
            thumb_mgr.close()

    @pytest.mark.asyncio
    async def test_backfill_missing_media_thumbnails_includes_images(self, qapp, in_memory_db, tmp_path):
        from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository
        from core_app.migrations import backfill_missing_media_thumbnails

        main_db = in_memory_db.main_db
        file_repo = FileRepository(main_db)
        img_buf = io.BytesIO()
        Image.new("RGB", (500, 400), (20, 80, 200)).save(img_buf, format="PNG")
        img_bytes = img_buf.getvalue()

        fid_img, _ = file_repo.add_file(
            1, "legacy.png", time.time(), file_hash="h_leg_img", size=len(img_bytes), has_thumb=False
        )
        thumb_mgr = ThumbnailManager(str(tmp_path / "bf_media_thumbs.db"))
        try:
            state = SharedState()
            state.api_id = 123
            state.group_id = -1001
            state.client = MagicMock()
            state.client.is_connected.return_value = True
            stream_buf = MagicMock()
            stream_buf.read = AsyncMock(return_value=img_bytes)
            mm = MagicMock()
            mm.update_folder_thumbnails = AsyncMock()
            mm.sync_db_to_cloud = AsyncMock()

            stats = await backfill_missing_media_thumbnails(
                main_db, thumb_mgr, mm, stream_buf, state, attempted_file_ids=set(), busy_poll_seconds=0.0
            )
            assert stats["backfilled"] == 1
            assert fid_img in thumb_mgr.get_existing_file_ids([fid_img])
            with main_db.locked_connection() as conn:
                assert conn.execute("SELECT has_thumb FROM files WHERE id = ?", (fid_img,)).fetchone()[0] == 1
        finally:
            thumb_mgr.close()

    @pytest.mark.asyncio
    async def test_single_file_resume_transfer_syncs_cloud_db_once(self, in_memory_db, tmp_path):
        from core_app.application.transfer.transfer_service import TransferService

        state = SharedState()
        state.api_id = 123
        state.group_id = -1001
        state.client = MagicMock()
        state.client.is_connected.return_value = True
        thumb_mgr = ThumbnailManager(str(tmp_path / "res_thumbs.db"))
        mm = MagicMock()
        mm.sync_db_to_cloud = AsyncMock()
        try:
            ts = TransferService(state, thumb_mgr, mm)
            task_info = {
                "task_id": "u_res_1",
                "type": "upload",
                "is_folder": False,
                "status": "paused",
                "file_path": str(tmp_path / "a.bin"),
                "parent_id": 1,
                "total_size": 100,
                "name": "a.bin",
            }
            ts.controller.get_task_async = AsyncMock(side_effect=[task_info, {**task_info, "status": "completed"}])
            ts.controller.mark_resumed_async = AsyncMock()
            ts.controller.mark_sub_task_completed_async = AsyncMock()
            ts.uploader._finalize_thumbnails = AsyncMock()

            busy_seen_during_upload = []

            async def _fake_single_upload(*_args, **_kwargs):
                busy_seen_during_upload.append(
                    ts.db.sync_manager._busy_count > 0 or bool(getattr(ts.db.sync_manager, "_busy", False))
                )

            ts.uploader._upload_single_file = AsyncMock(side_effect=_fake_single_upload)
            events = []
            with patch(
                "core_app.application.transfer.transfer_service.utils.ensure_client_connected",
                new=AsyncMock(return_value=state.client),
            ):
                await ts.resume_transfer("u_res_1", lambda *a, **kw: events.append((a, kw)))

            assert busy_seen_during_upload == [True]
            assert mm.sync_db_to_cloud.await_count == 1
            # Single-file upload already reached completed -> no duplicate completed emit.
            assert not any(len(a) >= 5 and a[4] == "completed" for a, _ in events)
            ts.controller.mark_sub_task_completed_async.assert_not_awaited()
        finally:
            thumb_mgr.close()
