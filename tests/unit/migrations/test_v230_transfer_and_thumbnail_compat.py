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
    backfill_dedup_video_preview_if_missing,
    backfill_legacy_video_thumbs_and_previews,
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
        assert res is not None and res[:4] == b"RIFF" and res[8:12] == b"WEBP"
        calls = [c.args[0] for c in mock_run.call_args_list]
        assert any("-frames:v" in cmd and "pipe:1" in cmd for cmd in calls)


class TestUploadAndImageThumbnailAuditFixes:
    def test_image_extensions_include_tif_and_jfif(self):
        from core_app.migrations import IMAGE_THUMBNAIL_EXTENSIONS

        for ext in (".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".ico", ".tiff", ".tif", ".jfif"):
            assert ext in IMAGE_THUMBNAIL_EXTENSIONS

    def test_transparent_rgba_png_flattens_onto_white_not_black(self, qapp, tmp_path):
        from core_app.application.file_system.thumbnail.image_generator import ImageThumbnailGenerator
        from core_app.application.preview.image.viewer import ImagePreviewer

        p = tmp_path / "alpha.png"
        Image.new("RGBA", (600, 600), (255, 0, 0, 0)).save(p)

        _prev, thumb = ImagePreviewer.generate_preview_and_thumbnail(str(p))
        assert thumb is not None and thumb[:4] == b"RIFF" and thumb[8:12] == b"WEBP"
        im = Image.open(io.BytesIO(thumb))
        r, g, b = im.getpixel((10, 10))
        assert r >= 250 and g >= 250 and b >= 250

        thumb2 = ImageThumbnailGenerator.generate(str(p))
        assert thumb2 is not None and thumb2[:4] == b"RIFF" and thumb2[8:12] == b"WEBP"
        im2 = Image.open(io.BytesIO(thumb2))
        r2, g2, b2 = im2.getpixel((10, 10))
        assert r2 >= 250 and g2 >= 250 and b2 >= 250

        # Pillow save failure returns (None, None) instead of empty b""
        with patch("PIL.Image.Image.save", side_effect=OSError("disk full")):
            assert ImagePreviewer.generate_preview_and_thumbnail(str(p)) == (None, None)

    def test_image_previewer_pillow_fallback_on_allocation_error(self, tmp_path):
        from core_app.application.preview.image.viewer import ImagePreviewer

        p = tmp_path / "big_alpha.png"
        Image.new("RGBA", (2400, 1200), (20, 120, 220, 0)).save(p)

        prev, thumb = ImagePreviewer.generate_preview_and_thumbnail(str(p))
        assert prev is not None and prev.startswith(b"\xff\xd8")
        assert thumb is not None and thumb[:4] == b"RIFF" and thumb[8:12] == b"WEBP"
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


def _insert_folder(main_db, name: str, parent_id: int = 1, folder_type=None) -> int:
    with main_db.batch_write():
        with main_db.transaction() as conn:
            cur = conn.cursor()
            if folder_type is None:
                cur.execute("INSERT INTO folders (name, parent_id) VALUES (?, ?)", (name, parent_id))
            else:
                cur.execute(
                    "INSERT INTO folders (name, parent_id, folder_type) VALUES (?, ?, ?)",
                    (name, parent_id, folder_type),
                )
            return int(cur.lastrowid)


def _insert_file_row(
    main_db,
    folder_id: int,
    name: str,
    size: int = 4096,
    file_hash: str | None = None,
    has_thumb: int = 0,
    preview_msg_id=None,
    preview_hash=None,
) -> tuple[int, int]:
    with main_db.batch_write():
        with main_db.transaction() as conn:
            cur = conn.cursor()
            cur.execute(
                "INSERT INTO files (size, hash, has_thumb, preview_msg_id, preview_hash) VALUES (?, ?, ?, ?, ?)",
                (size, file_hash or f"h_{name}", int(has_thumb), preview_msg_id, preview_hash),
            )
            fid = int(cur.lastrowid)
            cur.execute(
                "INSERT INTO file_folder_map (folder_id, file_id, name) VALUES (?, ?, ?)",
                (folder_id, fid, name),
            )
            map_id = int(cur.lastrowid)
            return fid, map_id


def _mark_trash(main_db, item_id: int, item_type: str, name: str) -> None:
    with main_db.batch_write():
        with main_db.transaction() as conn:
            conn.execute(
                "INSERT INTO trash_metadata (item_id, item_type, original_parent_id, original_name, trashed_date) "
                "VALUES (?, ?, 1, ?, '2026-01-01')",
                (item_id, item_type, name),
            )


def _make_legacy_video_state() -> SharedState:
    state = SharedState()
    state.api_id = 123
    state.group_id = -1001
    state.group_id_map = {1: -1001}
    state.active_group_index = 1
    state.current_group_msg_count = 10
    state.client = MagicMock()
    state.client.is_connected.return_value = True
    return state


class TestV240VideoPreviewBackfillCompat:
    @pytest.mark.asyncio
    async def test_backfill_legacy_video_thumbs_and_previews_upgrades_and_skips_excluded_rows(
        self, in_memory_db, tmp_path
    ):
        from core_app.core.utils import encode_global_msg_id

        main_db = in_memory_db.main_db
        fid_legacy, map_id_legacy = _insert_file_row(main_db, 1, "legacy.mp4", size=4096)
        fid_done, _ = _insert_file_row(
            main_db, 1, "done.mp4", size=4096, has_thumb=1, preview_msg_id=encode_global_msg_id(1, 5)
        )
        from core_app.application.file_system.thumbnail.video_generator import VIDEO_PREVIEW_SPEC_VERSION

        with main_db.locked_connection() as conn:
            conn.execute(
                "UPDATE files SET preview_ver = ? WHERE id = ?",
                (VIDEO_PREVIEW_SPEC_VERSION, fid_done),
            )
            conn.commit()
        fid_trashed, _ = _insert_file_row(main_db, 1, "trash.mp4", size=4096)
        _mark_trash(main_db, fid_trashed, "file", "trash.mp4")

        folder_trashed = _insert_folder(main_db, "TrashedFolder")
        _mark_trash(main_db, folder_trashed, "folder", "TrashedFolder")
        fid_trashed_folder, _ = _insert_file_row(main_db, folder_trashed, "inside_trash.mp4", size=4096)

        shared_root = _insert_folder(main_db, "Shared Zone", 1, "shared_root")
        fid_shared_root, _ = _insert_file_row(main_db, shared_root, "shared.mp4", size=4096)
        shared_child = _insert_folder(main_db, "SharedChild", shared_root)
        fid_shared_child, _ = _insert_file_row(main_db, shared_child, "shared_child.mp4", size=4096)

        recycle_bin = _insert_folder(main_db, "Recycle Bin")
        fid_recycle, _ = _insert_file_row(main_db, recycle_bin, "recycled.mp4", size=4096)

        fid_text, _ = _insert_file_row(main_db, 1, "notes.txt", size=4096)
        fid_zero, _ = _insert_file_row(main_db, 1, "zero.mp4", size=0)

        thumb_bytes = _make_jpeg_bytes((11, 22, 33))
        webp_bytes = b"RIFF\x10\x00\x00\x00WEBP\x00\x00\x00\x00\x00\x00\x00\x00"

        vp = MagicMock()
        vp.runner = object()
        vp.port = 12345
        vp.get_stream_url.side_effect = lambda mid: f"http://127.0.0.1:12345/stream/{mid}?token=t"
        state = _make_legacy_video_state()
        thumb_mgr = ThumbnailManager(str(tmp_path / "legacy_video_thumbs.db"))
        mm = MagicMock()
        mm.update_folder_thumbnails = AsyncMock()
        mm.sync_db_to_cloud = AsyncMock()
        stream_buf = MagicMock()
        refreshed = []
        attempted = set()
        try:
            with (
                patch.object(
                    VideoThumbnailGenerator,
                    "generate_with_preview",
                    return_value=(thumb_bytes, webp_bytes),
                ) as mock_gen,
                patch(
                    "core_app.infrastructure.telegram.telegram_comms.upload_data_as_file",
                    new=AsyncMock(return_value=[[1, 777]]),
                ) as mock_upload,
                patch(
                    "core_app.infrastructure.telegram.telegram_comms.check_and_rotate_group_if_needed",
                    new=AsyncMock(),
                ) as mock_rotate,
                patch("core_app.core.crypto_handler.hash_bytes", return_value="phash_preview"),
            ):
                stats = await backfill_legacy_video_thumbs_and_previews(
                    main_db,
                    thumb_mgr,
                    mm,
                    stream_buf,
                    vp,
                    state,
                    refresh_callback=refreshed.extend,
                    attempted_file_ids=attempted,
                    busy_poll_seconds=0.0,
                )

            assert stats == {"scanned": 1, "upgraded": 1, "failed": 0}
            expected_stream_url = f"http://127.0.0.1:12345/stream/{map_id_legacy}?token=t&readahead=0&background=1"
            mock_gen.assert_called_once_with(expected_stream_url)
            mock_upload.assert_awaited_once_with(state.client, -1001, webp_bytes, "phash_preview")
            mock_rotate.assert_awaited_once_with(state)
            assert state.current_group_msg_count == 11
            assert attempted == {fid_legacy}

            with main_db.locked_connection() as conn:
                row = conn.execute(
                    "SELECT preview_msg_id, preview_hash, has_thumb FROM files WHERE id = ?", (fid_legacy,)
                ).fetchone()
                assert row["preview_msg_id"] == encode_global_msg_id(1, 777)
                assert row["preview_hash"] == "phash_preview"
                assert row["has_thumb"] == 1
                for skipped_fid in (
                    fid_done,
                    fid_trashed,
                    fid_trashed_folder,
                    fid_shared_root,
                    fid_shared_child,
                    fid_recycle,
                    fid_text,
                    fid_zero,
                ):
                    skipped = conn.execute(
                        "SELECT preview_msg_id, has_thumb FROM files WHERE id = ?", (skipped_fid,)
                    ).fetchone()
                    if skipped_fid == fid_done:
                        assert skipped["preview_msg_id"] == encode_global_msg_id(1, 5)
                    else:
                        assert skipped["preview_msg_id"] is None
                        assert int(skipped["has_thumb"] or 0) == 0

            assert fid_legacy in thumb_mgr.get_existing_file_ids([fid_legacy])
            mm.update_folder_thumbnails.assert_awaited_once_with(
                state.client,
                -1001,
                1,
                {fid_legacy: thumb_bytes},
                thumb_mgr,
                updated_file_ids=[fid_legacy],
            )
            mm.sync_db_to_cloud.assert_awaited_once_with(state.client, -1001, 123)
            assert refreshed == [1]
            vp.invalidate_file_info.assert_called_once_with(map_id_legacy)

            # Idempotent second run: no candidates remain and cloud sync is not repeated.
            stats2 = await backfill_legacy_video_thumbs_and_previews(
                main_db,
                thumb_mgr,
                mm,
                stream_buf,
                vp,
                state,
                refresh_callback=refreshed.extend,
                attempted_file_ids=attempted,
                busy_poll_seconds=0.0,
            )
            assert stats2 == {"scanned": 0, "upgraded": 0, "failed": 0}
            assert mock_gen.call_count == 1
            assert mm.sync_db_to_cloud.await_count == 1
        finally:
            thumb_mgr.close()

    @pytest.mark.asyncio
    async def test_backfill_respects_attempted_and_guard_conditions(self, in_memory_db, tmp_path):
        main_db = in_memory_db.main_db
        fid, _ = _insert_file_row(main_db, 1, "legacy.mp4", size=4096)
        vp = MagicMock()
        vp.runner = object()
        vp.port = 12345
        vp.get_stream_url.return_value = "http://127.0.0.1:12345/stream/1?token=t"
        state = _make_legacy_video_state()
        thumb_mgr = ThumbnailManager(str(tmp_path / "attempted_thumbs.db"))
        mm = MagicMock()
        stream_buf = MagicMock()
        try:
            with patch.object(VideoThumbnailGenerator, "generate_with_preview") as mock_gen:
                attempted = {fid}
                stats = await backfill_legacy_video_thumbs_and_previews(
                    main_db,
                    thumb_mgr,
                    mm,
                    stream_buf,
                    vp,
                    state,
                    attempted_file_ids=attempted,
                    busy_poll_seconds=0.0,
                )
                assert stats == {"scanned": 1, "upgraded": 0, "failed": 0}
                assert mock_gen.call_count == 0

                zero = {"scanned": 0, "upgraded": 0, "failed": 0}
                assert (
                    await backfill_legacy_video_thumbs_and_previews(main_db, thumb_mgr, mm, stream_buf, None, state)
                    == zero
                )
                assert (
                    await backfill_legacy_video_thumbs_and_previews(None, thumb_mgr, mm, stream_buf, vp, state) == zero
                )
                assert await backfill_legacy_video_thumbs_and_previews(main_db, None, mm, stream_buf, vp, state) == zero
                assert (
                    await backfill_legacy_video_thumbs_and_previews(main_db, thumb_mgr, mm, stream_buf, vp, None)
                    == zero
                )
                state.client.is_connected.return_value = False
                assert (
                    await backfill_legacy_video_thumbs_and_previews(main_db, thumb_mgr, mm, stream_buf, vp, state)
                    == zero
                )
        finally:
            thumb_mgr.close()

    @pytest.mark.asyncio
    async def test_backfill_streamer_start_failure_port_missing_and_disconnect(self, in_memory_db, tmp_path):
        main_db = in_memory_db.main_db
        _insert_file_row(main_db, 1, "legacy.mp4", size=4096)
        state = _make_legacy_video_state()
        thumb_mgr = ThumbnailManager(str(tmp_path / "start_thumbs.db"))
        mm = MagicMock()
        stream_buf = MagicMock()
        try:
            vp_fail = MagicMock()
            vp_fail.runner = None
            vp_fail.start = AsyncMock(side_effect=RuntimeError("start failed"))
            stats = await backfill_legacy_video_thumbs_and_previews(
                main_db, thumb_mgr, mm, stream_buf, vp_fail, state, busy_poll_seconds=0.0
            )
            assert stats == {"scanned": 1, "upgraded": 0, "failed": 0}
            vp_fail.start.assert_awaited_once()

            vp_no_port = MagicMock()
            vp_no_port.runner = object()
            vp_no_port.port = None
            stats2 = await backfill_legacy_video_thumbs_and_previews(
                main_db, thumb_mgr, mm, stream_buf, vp_no_port, state, busy_poll_seconds=0.0
            )
            assert stats2 == {"scanned": 1, "upgraded": 0, "failed": 0}

            # Client reports connected once at entry then disconnects before processing candidate.
            vp_ok = MagicMock()
            vp_ok.runner = object()
            vp_ok.port = 12345
            vp_ok.get_stream_url.return_value = "http://127.0.0.1:12345/stream/1?token=t"
            state.client.is_connected.side_effect = [True, False]
            attempted = set()
            with patch.object(VideoThumbnailGenerator, "generate_with_preview") as mock_gen:
                stats3 = await backfill_legacy_video_thumbs_and_previews(
                    main_db,
                    thumb_mgr,
                    mm,
                    stream_buf,
                    vp_ok,
                    state,
                    attempted_file_ids=attempted,
                    busy_poll_seconds=0.0,
                )
            assert stats3 == {"scanned": 1, "upgraded": 0, "failed": 0}
            assert mock_gen.call_count == 0
            assert attempted == set()
        finally:
            thumb_mgr.close()

    @pytest.mark.asyncio
    async def test_backfill_counts_stream_url_and_decode_failures(self, in_memory_db, tmp_path):
        main_db = in_memory_db.main_db
        _insert_file_row(main_db, 1, "no_stream.mp4", size=4096)
        _insert_file_row(main_db, 1, "undecodable.mp4", size=4096)
        state = _make_legacy_video_state()
        thumb_mgr = ThumbnailManager(str(tmp_path / "fail_thumbs.db"))
        mm = MagicMock()
        mm.sync_db_to_cloud = AsyncMock()
        stream_buf = MagicMock()
        vp = MagicMock()
        vp.runner = object()
        vp.port = 12345

        def _stream_url(mid):
            return "http://127.0.0.1:12345/stream/1?token=t" if mid == 1 else ""

        vp.get_stream_url.side_effect = _stream_url
        attempted = set()
        try:
            with (
                patch.object(VideoThumbnailGenerator, "generate_with_preview", return_value=(None, None)) as mock_gen,
                patch(
                    "core_app.infrastructure.telegram.telegram_comms.upload_data_as_file", new=AsyncMock()
                ) as mock_upload,
            ):
                stats = await backfill_legacy_video_thumbs_and_previews(
                    main_db,
                    thumb_mgr,
                    mm,
                    stream_buf,
                    vp,
                    state,
                    attempted_file_ids=attempted,
                    busy_poll_seconds=0.0,
                )
            assert stats == {"scanned": 2, "upgraded": 0, "failed": 2}
            assert mock_gen.call_count == 1
            mock_upload.assert_not_awaited()
            mm.sync_db_to_cloud.assert_not_awaited()
            assert len(attempted) == 2
        finally:
            thumb_mgr.close()

    @pytest.mark.asyncio
    async def test_legacy_backfill_invalidation_and_refresh_callback_failures_are_guarded(self, in_memory_db, tmp_path):
        main_db = in_memory_db.main_db
        fid, map_id = _insert_file_row(main_db, 1, "legacy.mp4", size=4096)
        state = _make_legacy_video_state()
        thumb_mgr = ThumbnailManager(str(tmp_path / "guarded_thumbs.db"))
        mm = MagicMock()
        mm.update_folder_thumbnails = AsyncMock()
        mm.sync_db_to_cloud = AsyncMock()
        stream_buf = MagicMock()
        vp = MagicMock()
        vp.runner = object()
        vp.port = 12345
        vp.get_stream_url.return_value = "http://127.0.0.1:12345/stream/1?token=t"
        vp.invalidate_file_info.side_effect = RuntimeError("invalidate fail")
        refreshed = []

        def _bad_refresh(folders):
            refreshed.append(list(folders))

        try:
            with (
                patch.object(
                    VideoThumbnailGenerator,
                    "generate_with_preview",
                    return_value=(_make_jpeg_bytes(), None),
                ),
                patch("core_app.core.crypto_handler.hash_bytes", return_value="phash"),
                patch(
                    "core_app.infrastructure.telegram.telegram_comms.upload_data_as_file", new=AsyncMock()
                ) as mock_upload,
                patch(
                    "core_app.infrastructure.telegram.telegram_comms.check_and_rotate_group_if_needed",
                    new=AsyncMock(),
                ),
            ):
                stats = await backfill_legacy_video_thumbs_and_previews(
                    main_db, thumb_mgr, mm, stream_buf, vp, state, refresh_callback=_bad_refresh
                )
            assert stats == {"scanned": 1, "upgraded": 1, "failed": 0}
            mock_upload.assert_not_awaited()
            assert refreshed == [[1]]
            vp.invalidate_file_info.assert_called_once_with(map_id)
        finally:
            thumb_mgr.close()

    @pytest.mark.asyncio
    async def test_wait_while_transfers_busy_yields_past_30_rounds_and_stops_on_disconnect_or_close(self):
        from core_app.migrations.thumbnail_compat import _wait_while_transfers_busy

        calls = 0

        class _BusyTransfer:
            _is_closing = False

            def has_active_transfers(self):
                nonlocal calls
                calls += 1
                return calls <= 40

        state = _make_legacy_video_state()
        assert await _wait_while_transfers_busy(_BusyTransfer(), poll_seconds=0.0, shared_state=state) is True
        assert calls == 41

        # Disconnect stops waiting immediately.
        state_disc = _make_legacy_video_state()
        state_disc.client.is_connected.return_value = False
        busy_forever = MagicMock()
        busy_forever._is_closing = False
        busy_forever.has_active_transfers.return_value = True
        assert await _wait_while_transfers_busy(busy_forever, poll_seconds=0.0, shared_state=state_disc) is False
        busy_forever.has_active_transfers.assert_not_called()

        # Transfer service shutdown stops waiting immediately.
        state_ok = _make_legacy_video_state()
        busy_closing = MagicMock()
        busy_closing._is_closing = True
        busy_closing.has_active_transfers.return_value = True
        assert await _wait_while_transfers_busy(busy_closing, poll_seconds=0.0, shared_state=state_ok) is False
        busy_closing.has_active_transfers.assert_not_called()

    @pytest.mark.asyncio
    async def test_backfill_cancels_streams_and_readaheads_after_success_decode_failure_and_cancellation(
        self, in_memory_db, tmp_path
    ):
        main_db = in_memory_db.main_db
        fid, _ = _insert_file_row(main_db, 1, "cleanup.mp4", size=4096)
        thumb_bytes = _make_jpeg_bytes((15, 25, 35))
        state = _make_legacy_video_state()
        thumb_mgr = ThumbnailManager(str(tmp_path / "cleanup_thumbs.db"))
        mm = MagicMock()
        mm.update_folder_thumbnails = AsyncMock()
        mm.sync_db_to_cloud = AsyncMock()
        stream_buf = MagicMock()
        stream_buf.cancel_readaheads = MagicMock()
        vp = MagicMock()
        vp.runner = object()
        vp.port = 12345
        vp.get_stream_url.return_value = "http://127.0.0.1:12345/stream/1?token=t"
        vp.cancel_streams = MagicMock()

        try:
            # 1) Disconnect during wait must break without adding fid to attempted.
            transfer_disc = MagicMock()
            transfer_disc._is_closing = True
            transfer_disc.has_active_transfers.return_value = True
            attempted_disc = set()
            with patch.object(VideoThumbnailGenerator, "generate_with_preview") as mock_gen_disc:
                stats_disc = await backfill_legacy_video_thumbs_and_previews(
                    main_db,
                    thumb_mgr,
                    mm,
                    stream_buf,
                    vp,
                    state,
                    transfer_service=transfer_disc,
                    attempted_file_ids=attempted_disc,
                    busy_poll_seconds=0.0,
                )
            assert stats_disc == {"scanned": 1, "upgraded": 0, "failed": 0}
            assert attempted_disc == set()
            mock_gen_disc.assert_not_called()

            # 2) Decode failure (None, None) still runs cleanup in finally.
            with patch.object(VideoThumbnailGenerator, "generate_with_preview", return_value=(None, None)):
                stats_fail = await backfill_legacy_video_thumbs_and_previews(
                    main_db, thumb_mgr, mm, stream_buf, vp, state, attempted_file_ids=set(), busy_poll_seconds=0.0
                )
            assert stats_fail == {"scanned": 1, "upgraded": 0, "failed": 1}
            vp.cancel_streams.assert_called_with(fid)
            stream_buf.cancel_readaheads.assert_called_with(fid)

            # 3) Cancellation propagates after cleanup runs in finally.
            vp.cancel_streams.reset_mock()
            stream_buf.cancel_readaheads.reset_mock()
            with (
                patch.object(
                    VideoThumbnailGenerator,
                    "generate_with_preview",
                    side_effect=asyncio.CancelledError(),
                ),
                pytest.raises(asyncio.CancelledError),
            ):
                await backfill_legacy_video_thumbs_and_previews(
                    main_db, thumb_mgr, mm, stream_buf, vp, state, attempted_file_ids=set(), busy_poll_seconds=0.0
                )
            vp.cancel_streams.assert_called_with(fid)
            stream_buf.cancel_readaheads.assert_called_with(fid)

            # 4) Success path also runs cleanup in finally.
            vp.cancel_streams.reset_mock()
            stream_buf.cancel_readaheads.reset_mock()
            with patch.object(VideoThumbnailGenerator, "generate_with_preview", return_value=(thumb_bytes, None)):
                stats_ok = await backfill_legacy_video_thumbs_and_previews(
                    main_db, thumb_mgr, mm, stream_buf, vp, state, attempted_file_ids=set(), busy_poll_seconds=0.0
                )
            assert stats_ok == {"scanned": 1, "upgraded": 1, "failed": 0}
            vp.cancel_streams.assert_called_with(fid)
            stream_buf.cancel_readaheads.assert_called_with(fid)
        finally:
            thumb_mgr.close()

    @pytest.mark.asyncio
    async def test_backfill_dedup_video_preview_if_missing_upgrades_from_local_file(self, in_memory_db, tmp_path):
        from core_app.core.utils import encode_global_msg_id

        main_db = in_memory_db.main_db
        fid, _ = _insert_file_row(main_db, 1, "dedup_legacy.mp4", size=4096)
        local_file = tmp_path / "dedup_legacy.mp4"
        local_file.write_bytes(b"local-video")
        thumb_bytes = _make_jpeg_bytes((90, 80, 70))
        webp_bytes = b"RIFF\x10\x00\x00\x00WEBP\x00\x00\x00\x00\x00\x00\x00\x00"
        thumb_mgr = ThumbnailManager(str(tmp_path / "dedup_video_thumbs.db"))
        state = _make_legacy_video_state()
        client = MagicMock()
        client.is_connected.return_value = True
        queue_repo = MagicMock()
        queue_repo.add_task_thumbnail = MagicMock()
        try:
            with (
                patch.object(
                    VideoThumbnailGenerator,
                    "generate_with_preview",
                    return_value=(thumb_bytes, webp_bytes),
                ) as mock_gen,
                patch("core_app.core.crypto_handler.hash_bytes", return_value="dedup_phash"),
                patch(
                    "core_app.infrastructure.telegram.telegram_comms.upload_data_as_file",
                    new=AsyncMock(return_value=[[1, 888]]),
                ) as mock_upload,
                patch(
                    "core_app.infrastructure.telegram.telegram_comms.check_and_rotate_group_if_needed",
                    new=AsyncMock(),
                ),
            ):
                ok = await backfill_dedup_video_preview_if_missing(
                    main_db,
                    thumb_mgr,
                    MagicMock(),
                    queue_repo,
                    client,
                    state,
                    "task_dedup",
                    1,
                    fid,
                    str(local_file),
                )
            assert ok is True
            mock_gen.assert_called_once_with(str(local_file))
            mock_upload.assert_awaited_once_with(client, -1001, webp_bytes, "dedup_phash")
            with main_db.locked_connection() as conn:
                row = conn.execute(
                    "SELECT has_thumb, preview_msg_id, preview_hash FROM files WHERE id = ?", (fid,)
                ).fetchone()
                assert row["has_thumb"] == 1
                assert row["preview_msg_id"] == encode_global_msg_id(1, 888)
                assert row["preview_hash"] == "dedup_phash"
            assert fid in thumb_mgr.get_existing_file_ids([fid])
            queue_repo.add_task_thumbnail.assert_called_once_with("task_dedup", 1, fid, thumb_bytes)

            # Row now has both has_thumb and preview_msg_id -> later calls return False without regenerating.
            ok2 = await backfill_dedup_video_preview_if_missing(
                main_db,
                thumb_mgr,
                MagicMock(),
                queue_repo,
                client,
                state,
                "task_dedup",
                1,
                fid,
                str(local_file),
            )
            assert ok2 is False
            assert mock_gen.call_count == 1
        finally:
            thumb_mgr.close()

    @pytest.mark.asyncio
    async def test_backfill_dedup_video_preview_edge_cases_and_disconnect(self, in_memory_db, tmp_path):
        main_db = in_memory_db.main_db
        fid, _ = _insert_file_row(main_db, 1, "needs_preview.mp4", size=4096, has_thumb=1)
        thumb_mgr = ThumbnailManager(str(tmp_path / "dedup_edge_thumbs.db"))
        state = _make_legacy_video_state()
        client = MagicMock()
        client.is_connected.return_value = False
        queue_repo = MagicMock()
        thumb_bytes = _make_jpeg_bytes((1, 2, 3))
        webp_bytes = b"RIFF\x10\x00\x00\x00WEBP\x00\x00\x00\x00\x00\x00\x00\x00"
        try:
            with (
                patch.object(
                    VideoThumbnailGenerator,
                    "generate_with_preview",
                    return_value=(thumb_bytes, webp_bytes),
                ) as mock_gen,
                patch(
                    "core_app.infrastructure.telegram.telegram_comms.upload_data_as_file",
                    new=AsyncMock(),
                ) as mock_upload,
            ):
                # Disconnected client skips preview upload but still stores the local thumbnail.
                ok = await backfill_dedup_video_preview_if_missing(
                    main_db,
                    thumb_mgr,
                    MagicMock(),
                    queue_repo,
                    client,
                    state,
                    "task_edge",
                    1,
                    fid,
                    str(tmp_path / "needs_preview.mp4"),
                )
            assert ok is True
            mock_upload.assert_not_awaited()
            with main_db.locked_connection() as conn:
                row = conn.execute("SELECT has_thumb, preview_msg_id FROM files WHERE id = ?", (fid,)).fetchone()
                assert row["has_thumb"] == 1
                assert row["preview_msg_id"] is None

            # Missing path / missing DB / thumb manager / row return False without generating.
            assert (
                await backfill_dedup_video_preview_if_missing(
                    main_db, thumb_mgr, MagicMock(), queue_repo, client, state, "t", 1, fid, ""
                )
                is False
            )
            assert (
                await backfill_dedup_video_preview_if_missing(
                    None, thumb_mgr, MagicMock(), queue_repo, client, state, "t", 1, fid, "x.mp4"
                )
                is False
            )
            assert (
                await backfill_dedup_video_preview_if_missing(
                    main_db, None, MagicMock(), queue_repo, client, state, "t", 1, fid, "x.mp4"
                )
                is False
            )
            assert (
                await backfill_dedup_video_preview_if_missing(
                    SimpleNamespace(), thumb_mgr, MagicMock(), queue_repo, client, state, "t", 1, fid, "x.mp4"
                )
                is False
            )
            assert (
                await backfill_dedup_video_preview_if_missing(
                    main_db, thumb_mgr, MagicMock(), queue_repo, client, state, "t", 1, 999999, "x.mp4"
                )
                is False
            )
            assert mock_gen.call_count == 1

            # Generator exceptions return False; cancellation propagates.
            fid2, _ = _insert_file_row(main_db, 1, "exception.mp4", size=4096)
            with patch.object(
                VideoThumbnailGenerator, "generate_with_preview", side_effect=RuntimeError("decode boom")
            ):
                assert (
                    await backfill_dedup_video_preview_if_missing(
                        main_db, thumb_mgr, MagicMock(), queue_repo, client, state, "t", 1, fid2, "x.mp4"
                    )
                    is False
                )
            with patch.object(VideoThumbnailGenerator, "generate_with_preview", side_effect=asyncio.CancelledError()):
                with pytest.raises(asyncio.CancelledError):
                    await backfill_dedup_video_preview_if_missing(
                        main_db, thumb_mgr, MagicMock(), queue_repo, client, state, "t", 1, fid2, "x.mp4"
                    )
        finally:
            thumb_mgr.close()

    @pytest.mark.asyncio
    async def test_run_v230_post_login_compat_repairs_includes_video_preview_backfill(self):
        state = _make_legacy_video_state()
        thumb_mgr = MagicMock()
        queue_repo = object()
        transfer_service = SimpleNamespace(
            controller=SimpleNamespace(queue_repo=queue_repo), _trigger_folder_refresh=None
        )
        service = SimpleNamespace(
            _closed=False,
            _shared_state=state,
            db_handler=MagicMock(),
            thumb_manager=thumb_mgr,
            metadata_manager=MagicMock(),
            buffer=MagicMock(),
            _transfer_service=transfer_service,
            video_player=None,
        )
        media_stats = {"backfilled": 0, "failed": 0}
        video_stats = {"scanned": 2, "upgraded": 1, "failed": 0}

        with (
            patch(
                "core_app.migrations.thumbnail_compat.repair_cross_folder_dedup_thumb_links",
                return_value=3,
            ),
            patch(
                "core_app.migrations.thumbnail_compat.recover_orphaned_task_thumbnails",
                new=AsyncMock(return_value={"recovered_files": 1}),
            ) as mock_recover,
            patch(
                "core_app.migrations.thumbnail_compat.backfill_missing_media_thumbnails",
                new=AsyncMock(return_value=media_stats),
            ) as mock_media,
            patch(
                "core_app.migrations.thumbnail_compat.backfill_legacy_video_thumbs_and_previews",
                new=AsyncMock(return_value=video_stats),
            ) as mock_video,
            patch(
                "core_app.migrations.video_subblock_compat.backfill_legacy_video_subblocks",
                new=AsyncMock(
                    return_value={
                        "scanned": 0,
                        "upgraded": 0,
                        "already_upgraded": 0,
                        "skipped": 0,
                        "failed": 0,
                    }
                ),
            ),
        ):
            res = await run_v230_post_login_compat_repairs(service)
            assert res == {
                "repaired_dedup_links": 3,
                "recovered": {"recovered_files": 1},
                "backfilled": media_stats,
                "video_preview_backfill": {"scanned": 0, "upgraded": 0, "failed": 0},
                "video_subblock_backfill": {
                    "scanned": 0,
                    "upgraded": 0,
                    "already_upgraded": 0,
                    "skipped": 0,
                    "failed": 0,
                },
            }
            assert isinstance(service._v230_thumb_backfill_attempted, set)
            assert isinstance(service._v240_video_preview_backfill_attempted, set)
            assert mock_media.await_args.kwargs["attempted_file_ids"] is service._v230_thumb_backfill_attempted
            mock_recover.assert_awaited_once()
            mock_video.assert_not_awaited()

            service.video_player = MagicMock()
            res2 = await run_v230_post_login_compat_repairs(service)
            assert res2["video_preview_backfill"] == video_stats
            mock_video.assert_awaited_once()
            call_args = mock_video.await_args
            assert call_args.args[4] is service.video_player
            assert call_args.kwargs["attempted_file_ids"] is service._v240_video_preview_backfill_attempted

    @pytest.mark.asyncio
    async def test_run_v230_post_login_compat_repairs_forwards_video_player_and_defer_kwargs(self):
        state = _make_legacy_video_state()
        thumb_mgr = MagicMock()
        transfer_service = SimpleNamespace(
            controller=SimpleNamespace(queue_repo=object()), _trigger_folder_refresh=None
        )
        video_player = MagicMock()
        service = SimpleNamespace(
            _closed=False,
            _shared_state=state,
            db_handler=MagicMock(),
            thumb_manager=thumb_mgr,
            metadata_manager=MagicMock(),
            buffer=MagicMock(),
            _transfer_service=transfer_service,
            video_player=video_player,
        )
        media_stats = {"backfilled": 1, "failed": 0}
        video_stats = {"scanned": 1, "upgraded": 1, "failed": 0}

        with (
            patch(
                "core_app.migrations.thumbnail_compat.repair_cross_folder_dedup_thumb_links",
                return_value=0,
            ),
            patch(
                "core_app.migrations.thumbnail_compat.recover_orphaned_task_thumbnails",
                new=AsyncMock(return_value={"recovered_files": 0}),
            ),
            patch(
                "core_app.migrations.thumbnail_compat.backfill_missing_media_thumbnails",
                new=AsyncMock(return_value=media_stats),
            ) as mock_media,
            patch(
                "core_app.migrations.thumbnail_compat.backfill_legacy_video_thumbs_and_previews",
                new=AsyncMock(return_value=video_stats),
            ) as mock_video,
        ):
            result = await run_v230_post_login_compat_repairs(service)

        assert result["backfilled"] == media_stats
        assert result["video_preview_backfill"] == video_stats
        assert mock_media.await_args.kwargs["video_player"] is video_player
        assert mock_media.await_args.kwargs["defer_legacy_videos_to_preview_backfill"] is True
        assert mock_video.await_args.args[4] is video_player


class TestPass1LegacyVideoDeferralAndRangeFallback:
    @pytest.mark.asyncio
    async def test_pass1_defers_non_shared_legacy_videos_but_processes_images_and_shared_zone(
        self, in_memory_db, tmp_path
    ):
        from core_app.migrations.thumbnail_compat import backfill_missing_video_thumbnails

        main_db = in_memory_db.main_db
        fid_deferred, _ = _insert_file_row(main_db, 1, "legacy_deferred.mp4", size=4096)
        fid_image, _ = _insert_file_row(main_db, 1, "legacy_photo.png", size=4096)
        shared_root = _insert_folder(main_db, "Shared Zone", 1, "shared_root")
        fid_shared, _ = _insert_file_row(main_db, shared_root, "shared_video.mp4", size=4096)

        state = _make_legacy_video_state()
        thumb_mgr = ThumbnailManager(str(tmp_path / "defer_pass1_thumbs.db"))
        mm = MagicMock()
        mm.update_folder_thumbnails = AsyncMock()
        mm.sync_db_to_cloud = AsyncMock()
        stream_buf = MagicMock()
        stream_buf.read = AsyncMock(return_value=b"prefix-media-bytes")
        video_player = MagicMock()
        video_player.runner = object()
        attempted = set()
        thumb_bytes = _make_jpeg_bytes((30, 140, 210))

        try:
            with (
                patch(
                    "core_app.migrations.thumbnail_compat._extract_media_thumbnail_from_bytes",
                    new=AsyncMock(return_value=thumb_bytes),
                ) as mock_extract,
                patch.object(VideoThumbnailGenerator, "generate") as mock_range_generate,
            ):
                stats = await backfill_missing_video_thumbnails(
                    main_db,
                    thumb_mgr,
                    mm,
                    stream_buf,
                    state,
                    include_images=True,
                    attempted_file_ids=attempted,
                    busy_poll_seconds=0.0,
                    video_player=video_player,
                    defer_legacy_videos_to_preview_backfill=True,
                )

            assert stats == {
                "scanned": 3,
                "skipped_existing": 1,
                "backfilled": 2,
                "failed": 0,
            }
            assert attempted == {fid_image, fid_shared}
            assert fid_deferred not in attempted
            read_file_ids = [call.args[0] for call in stream_buf.read.await_args_list]
            assert set(read_file_ids) == {fid_image, fid_shared}
            assert fid_deferred not in read_file_ids
            assert mock_extract.await_count == 2
            mock_range_generate.assert_not_called()
            existing = thumb_mgr.get_existing_file_ids([fid_deferred, fid_image, fid_shared])
            assert fid_deferred not in existing
            assert fid_image in existing
            assert fid_shared in existing
            with main_db.locked_connection() as conn:
                deferred_row = conn.execute(
                    "SELECT preview_msg_id, has_thumb FROM files WHERE id = ?", (fid_deferred,)
                ).fetchone()
                assert deferred_row["preview_msg_id"] is None
                assert int(deferred_row["has_thumb"] or 0) == 0
        finally:
            thumb_mgr.close()

    @pytest.mark.asyncio
    async def test_large_shared_nonfaststart_video_uses_http_range_stream_fallback(self, in_memory_db, tmp_path):
        from core_app.migrations.thumbnail_compat import backfill_missing_video_thumbnails

        main_db = in_memory_db.main_db
        shared_root = _insert_folder(main_db, "Shared Zone", 1, "shared_root")
        fid_range, map_id_range = _insert_file_row(main_db, shared_root, "large_nonfaststart.mp4", size=4096)
        state = _make_legacy_video_state()
        thumb_mgr = ThumbnailManager(str(tmp_path / "range_fallback_thumbs.db"))
        mm = MagicMock()
        mm.update_folder_thumbnails = AsyncMock()
        mm.sync_db_to_cloud = AsyncMock()
        stream_buf = MagicMock()
        stream_buf.read = AsyncMock(return_value=b"x" * 500)
        video_player = MagicMock()
        video_player.runner = None
        video_player.start = AsyncMock()
        expected_stream_url = f"http://127.0.0.1:12345/stream/{map_id_range}?token=t"
        video_player.get_stream_url = MagicMock(return_value=expected_stream_url)
        range_thumb = _make_jpeg_bytes((200, 30, 40))

        try:
            with (
                patch(
                    "core_app.migrations.thumbnail_compat._extract_media_thumbnail_from_bytes",
                    new=AsyncMock(return_value=None),
                ) as mock_extract,
                patch.object(VideoThumbnailGenerator, "generate", return_value=range_thumb) as mock_range_generate,
            ):
                stats = await backfill_missing_video_thumbnails(
                    main_db,
                    thumb_mgr,
                    mm,
                    stream_buf,
                    state,
                    max_prefix_bytes=500,
                    max_fallback_full_bytes=1000,
                    attempted_file_ids=set(),
                    busy_poll_seconds=0.0,
                    video_player=video_player,
                    defer_legacy_videos_to_preview_backfill=True,
                )

            assert stats == {
                "scanned": 1,
                "skipped_existing": 0,
                "backfilled": 1,
                "failed": 0,
            }
            video_player.start.assert_awaited_once()
            video_player.get_stream_url.assert_called_once_with(map_id_range)
            mock_range_generate.assert_called_once_with(f"{expected_stream_url}&readahead=0&background=1")
            mock_extract.assert_awaited_once()
            stream_buf.read.assert_awaited_once()
            assert stream_buf.read.await_args.kwargs["readahead"] is False
            assert stream_buf.read.await_args.kwargs["realtime_demand"] is False
            assert fid_range in thumb_mgr.get_existing_file_ids([fid_range])
            with main_db.locked_connection() as conn:
                row = conn.execute("SELECT has_thumb FROM files WHERE id = ?", (fid_range,)).fetchone()
                assert int(row["has_thumb"] or 0) == 1
        finally:
            thumb_mgr.close()

    @pytest.mark.asyncio
    async def test_post_login_compat_repairs_runs_video_preview_pass_before_media_pass(self):
        state = _make_legacy_video_state()
        service = SimpleNamespace(
            _closed=False,
            _shared_state=state,
            db_handler=MagicMock(),
            thumb_manager=MagicMock(),
            metadata_manager=MagicMock(),
            buffer=MagicMock(),
            _transfer_service=SimpleNamespace(
                controller=SimpleNamespace(queue_repo=None), _trigger_folder_refresh=None
            ),
            video_player=MagicMock(),
        )
        call_order = []

        async def _fake_video(*_args, **_kwargs):
            call_order.append("video_preview_pass")
            return {"scanned": 1, "upgraded": 1, "failed": 0}

        async def _fake_media(*_args, **_kwargs):
            call_order.append("media_thumb_pass")
            return {"backfilled": 0, "failed": 0}

        async def _fake_subblock(*_args, **_kwargs):
            call_order.append("video_subblock_pass")
            return {"scanned": 1, "upgraded": 1, "already_upgraded": 0, "skipped": 0, "failed": 0}

        with (
            patch("core_app.migrations.thumbnail_compat.repair_cross_folder_dedup_thumb_links", return_value=0),
            patch(
                "core_app.migrations.thumbnail_compat.backfill_legacy_video_thumbs_and_previews",
                side_effect=_fake_video,
            ),
            patch("core_app.migrations.thumbnail_compat.backfill_missing_media_thumbnails", side_effect=_fake_media),
            patch(
                "core_app.migrations.video_subblock_compat.backfill_legacy_video_subblocks",
                side_effect=_fake_subblock,
            ),
        ):
            result = await run_v230_post_login_compat_repairs(service)

        assert call_order == ["video_preview_pass", "media_thumb_pass", "video_subblock_pass"]
        assert result["video_subblock_backfill"] == {
            "scanned": 1,
            "upgraded": 1,
            "already_upgraded": 0,
            "skipped": 0,
            "failed": 0,
        }

    @pytest.mark.asyncio
    async def test_upload_previews_generates_animated_webp_with_external_thumb_for_video(self, tmp_path):
        from core_app.application.transfer.strategies.upload.previews import UploadPreviewsMixin

        video_file = tmp_path / "ext_cover.mp4"
        video_file.write_bytes(b"video-bytes")
        ext_thumb = _make_jpeg_bytes((10, 20, 30))
        fake_webp = b"RIFF\x10\x00\x00\x00WEBP\x00\x00\x00\x00\x00\x00\x00\x00"
        mixin = UploadPreviewsMixin()

        with patch.object(
            VideoThumbnailGenerator,
            "generate_with_preview",
            return_value=(b"fallback_jpg", fake_webp),
        ) as mock_gen:
            thumb_out, preview_out, doc_task = await mixin._generate_upload_previews(
                str(video_file), external_thumb_bytes=ext_thumb, external_only=False
            )
            assert thumb_out is not None and thumb_out[:4] == b"RIFF" and thumb_out[8:12] == b"WEBP"
            assert preview_out == fake_webp
            assert doc_task is None
            mock_gen.assert_called_once_with(str(video_file))

            # external_only=True skips Animated WebP generation.
            mock_gen.reset_mock()
            thumb_only, preview_only, _ = await mixin._generate_upload_previews(
                str(video_file), external_thumb_bytes=ext_thumb, external_only=True
            )
            assert thumb_only is not None
            assert preview_only is None
            mock_gen.assert_not_called()

    def test_search_db_items_includes_preview_msg_id(self, in_memory_db):
        from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository

        repo = FileRepository(in_memory_db.main_db)
        fid, _mid = repo.add_file(
            1,
            "clip_search_preview.mp4",
            1700000000.0,
            file_hash="a" * 64,
            size=4096.0,
            preview_msg_id=(1 << 32) | 777,
            preview_hash="phash",
            has_thumb=True,
        )
        assert fid > 0
        batches = []
        repo.search_db_items("clip_search_preview", 1, lambda b: batches.append(b))
        files = [f for b in batches for f in b.get("files", [])]
        assert len(files) == 1
        assert files[0]["preview_msg_id"] == (1 << 32) | 777

    def test_main_add_files_preview_ver_migration_is_idempotent(self):
        import sqlite3

        from core_app.migrations.schema_migrations import _migrate_main_add_files_preview_ver

        conn = sqlite3.connect(":memory:")
        cur = conn.cursor()
        cur.execute("CREATE TABLE files (id INTEGER PRIMARY KEY, hash TEXT, size REAL)")
        _migrate_main_add_files_preview_ver(cur)
        _migrate_main_add_files_preview_ver(cur)
        cols = {row[1] for row in cur.execute("PRAGMA table_info(files)").fetchall()}
        assert "preview_ver" in cols
        conn.close()

    @pytest.mark.asyncio
    async def test_legacy_backfill_upgrades_280px_preview_replaces_cache_and_deletes_old_msg_safely(
        self, in_memory_db, tmp_path
    ):
        from core_app.application.file_system.thumbnail.video_generator import VIDEO_PREVIEW_SPEC_VERSION
        from core_app.core import utils

        main_db = in_memory_db.main_db
        old_msg_unshared = utils.encode_global_msg_id(1, 501)
        old_msg_shared = utils.encode_global_msg_id(1, 502)
        new_msg_1 = utils.encode_global_msg_id(1, 901)
        new_msg_2 = utils.encode_global_msg_id(1, 902)

        fid_upgrade, _ = _insert_file_row(
            main_db, 1, "old280.mp4", size=4096, preview_msg_id=old_msg_unshared, has_thumb=True
        )
        fid_shared_ref, _ = _insert_file_row(
            main_db, 1, "shared_ref_a.mp4", size=4096, preview_msg_id=old_msg_shared, has_thumb=True
        )
        # Second row shares old_msg_shared -> must NOT delete old_msg_shared on Telegram.
        with main_db.locked_connection() as conn:
            conn.execute(
                "INSERT INTO files (hash, size, preview_msg_id, preview_hash, preview_ver, has_thumb) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                ("h_other_ref", 2048.0, old_msg_shared, "ph", VIDEO_PREVIEW_SPEC_VERSION, 1),
            )
            # Single-frame video with existing preview_msg_id -> stamped preview_ver=2 to stop infinite retries.
            conn.execute(
                "INSERT INTO files (hash, size, preview_msg_id, preview_hash, preview_ver, has_thumb) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                ("h_single_frame", 2048.0, utils.encode_global_msg_id(1, 503), "ph_sf", None, 1),
            )
            sf_fid = conn.execute("SELECT id FROM files WHERE hash = 'h_single_frame'").fetchone()[0]
            conn.execute(
                "INSERT INTO file_folder_map (folder_id, file_id, name, modif_date) VALUES (1, ?, 'single.mp4', 1.0)",
                (sf_fid,),
            )
            # Already on spec version 2 -> must NOT be scanned again.
            conn.execute(
                "INSERT INTO files (hash, size, preview_msg_id, preview_hash, preview_ver, has_thumb) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                ("h_already_v2", 2048.0, utils.encode_global_msg_id(1, 504), "ph_v2", VIDEO_PREVIEW_SPEC_VERSION, 1),
            )
            v2_fid = conn.execute("SELECT id FROM files WHERE hash = 'h_already_v2'").fetchone()[0]
            conn.execute(
                "INSERT INTO file_folder_map (folder_id, file_id, name, modif_date) VALUES (1, ?, 'v2ok.mp4', 1.0)",
                (v2_fid,),
            )
            conn.commit()

        state = _make_legacy_video_state()
        state.client.delete_messages = AsyncMock()
        thumb_mgr = ThumbnailManager(str(tmp_path / "upgrade_thumbs.db"))
        mm = MagicMock()
        mm.update_folder_thumbnails = AsyncMock()
        mm.sync_db_to_cloud = AsyncMock()
        stream_buf = MagicMock()
        vp = MagicMock()
        vp.runner = object()
        vp.port = 12345
        vp.get_stream_url.side_effect = lambda mid: f"http://127.0.0.1:12345/stream/{mid}?token=t"
        preview_cache = MagicMock()
        fake_webp = b"RIFF\x10\x00\x00\x00WEBP\x00\x00\x00\x00\x00\x00\x00\x00"
        thumb_jpg = _make_jpeg_bytes((12, 34, 56))

        try:
            with (
                patch.object(
                    VideoThumbnailGenerator,
                    "generate_with_preview",
                    side_effect=[
                        (thumb_jpg, fake_webp),
                        (thumb_jpg, fake_webp),
                        (thumb_jpg, None),
                    ],
                ),
                patch("core_app.core.crypto_handler.hash_bytes", return_value="new_phash"),
                patch(
                    "core_app.infrastructure.telegram.telegram_comms.upload_data_as_file",
                    new=AsyncMock(side_effect=[[(1, 901)], [(1, 902)]]),
                ),
                patch(
                    "core_app.infrastructure.telegram.telegram_comms.check_and_rotate_group_if_needed",
                    new=AsyncMock(),
                ),
            ):
                stats = await backfill_legacy_video_thumbs_and_previews(
                    main_db,
                    thumb_mgr,
                    mm,
                    stream_buf,
                    vp,
                    state,
                    preview_cache=preview_cache,
                )

            assert stats == {"scanned": 3, "upgraded": 3, "failed": 0}
            # Existing has_thumb=1 upgrades skip redundant folder thumbnail package uploads.
            mm.update_folder_thumbnails.assert_not_awaited()
            assert preview_cache.put.call_count == 2
            # Only unreferenced old_msg_unshared (raw 501) is deleted; shared 502 is preserved.
            state.client.delete_messages.assert_awaited_once_with(state.group_id, [501])

            with main_db.locked_connection() as conn:
                r1 = conn.execute(
                    "SELECT preview_msg_id, preview_ver FROM files WHERE id = ?", (fid_upgrade,)
                ).fetchone()
                r2 = conn.execute(
                    "SELECT preview_msg_id, preview_ver FROM files WHERE id = ?", (fid_shared_ref,)
                ).fetchone()
                r_sf = conn.execute("SELECT preview_msg_id, preview_ver FROM files WHERE id = ?", (sf_fid,)).fetchone()
            assert tuple(r1) == (new_msg_1, VIDEO_PREVIEW_SPEC_VERSION)
            assert tuple(r2) == (new_msg_2, VIDEO_PREVIEW_SPEC_VERSION)
            assert r_sf[0] == utils.encode_global_msg_id(1, 503)
            assert r_sf[1] == VIDEO_PREVIEW_SPEC_VERSION
        finally:
            thumb_mgr.close()

    @pytest.mark.asyncio
    async def test_video_preview_backfill_does_not_mark_has_thumb_without_thumbnail_bytes(self, in_memory_db, tmp_path):
        """A video whose WebP preview succeeds without a static cover must keep has_thumb=0."""
        from core_app.core import utils

        main_db = in_memory_db.main_db
        fid_legacy, _ = _insert_file_row(main_db, 1, "no_cover_legacy.mp4", size=4096, has_thumb=0)
        state = _make_legacy_video_state()
        thumb_mgr = ThumbnailManager(str(tmp_path / "no_cover_thumbs.db"))
        mm = MagicMock()
        mm.update_folder_thumbnails = AsyncMock(return_value=True)
        mm.sync_db_to_cloud = AsyncMock()
        stream_buf = MagicMock()
        vp = MagicMock()
        vp.runner = object()
        vp.port = 12345
        vp.get_stream_url.return_value = "http://127.0.0.1:12345/stream/1?token=t"
        webp_bytes = b"RIFF\x10\x00\x00\x00WEBP\x00\x00\x00\x00\x00\x00\x00\x00"
        local_video = tmp_path / "no_cover_dedup.mp4"
        local_video.write_bytes(b"video")
        try:
            with (
                patch.object(
                    VideoThumbnailGenerator,
                    "generate_with_preview",
                    return_value=(None, webp_bytes),
                ),
                patch("core_app.core.crypto_handler.hash_bytes", return_value="phash"),
                patch(
                    "core_app.infrastructure.telegram.telegram_comms.upload_data_as_file",
                    new=AsyncMock(side_effect=[[(1, 701)], [(1, 702)]]),
                ),
                patch(
                    "core_app.infrastructure.telegram.telegram_comms.check_and_rotate_group_if_needed",
                    new=AsyncMock(),
                ),
            ):
                stats = await backfill_legacy_video_thumbs_and_previews(main_db, thumb_mgr, mm, stream_buf, vp, state)
                assert stats["upgraded"] == 1
                fid_dedup, _ = _insert_file_row(main_db, 1, "no_cover_dedup.mp4", size=4096, has_thumb=0)
                dedup_ok = await backfill_dedup_video_preview_if_missing(
                    main_db,
                    thumb_mgr,
                    mm,
                    MagicMock(),
                    state.client,
                    state,
                    "t_dedup",
                    1,
                    fid_dedup,
                    str(local_video),
                )
                assert dedup_ok is True

            with main_db.locked_connection() as conn:
                row_legacy = conn.execute(
                    "SELECT has_thumb, preview_msg_id FROM files WHERE id = ?", (fid_legacy,)
                ).fetchone()
                row_dedup = conn.execute(
                    "SELECT has_thumb, preview_msg_id FROM files WHERE id = ?", (fid_dedup,)
                ).fetchone()
            assert int(row_legacy["has_thumb"] or 0) == 0
            assert row_legacy["preview_msg_id"] == utils.encode_global_msg_id(1, 701)
            assert int(row_dedup["has_thumb"] or 0) == 0
            assert row_dedup["preview_msg_id"] == utils.encode_global_msg_id(1, 702)
            assert thumb_mgr.get_existing_file_ids([fid_legacy, fid_dedup]) == set()
        finally:
            thumb_mgr.close()


class TestMigrationV5ThumbPacksAndLegacyReader:
    def test_migration_v5_idempotent_on_v2_snapshot(self):
        import sqlite3
        from core_app.migrations.schema_migrations import migrate_main_db

        conn = sqlite3.connect(":memory:")
        conn.execute(
            "CREATE TABLE files (id INTEGER PRIMARY KEY, hash TEXT, size REAL, preview_msg_id INTEGER, "
            "preview_hash TEXT, map_msg_id INTEGER, has_thumb INTEGER, thumb_src_folder_id INTEGER)"
        )
        cur = conn.cursor()
        migrate_main_db(cur)
        migrate_main_db(cur)
        cols = {row[1] for row in cur.execute("PRAGMA table_info(files)").fetchall()}
        assert {"thumb_pack_msg_id", "thumb_offset", "thumb_length"}.issubset(cols)
        tables = {row[0] for row in cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        assert "thumb_packs" in tables
        conn.close()

    def test_read_legacy_folder_thumbs_package(self):
        import sqlite3
        from core_app.migrations import read_legacy_folder_thumbs_package

        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE thumbnails (file_id INTEGER PRIMARY KEY, thumb_data BLOB)")
        conn.execute("INSERT INTO thumbnails (file_id, thumb_data) VALUES (1, X'0102'), (2, X'')")
        conn.commit()
        raw = conn.serialize()
        conn.close()

        assert read_legacy_folder_thumbs_package(raw) == {1: b"\x01\x02"}
        assert read_legacy_folder_thumbs_package(b"not sqlite") == {}

    @pytest.mark.asyncio
    async def test_recover_orphaned_task_thumbnails_uses_pack_publisher(self, in_memory_db, tmp_path):
        from core_app.infrastructure.database.transfer_db.queue_repository import QueueRepository
        from core_app.infrastructure.database.transfer_db.transfer_database import TransferDatabaseConnection
        from core_app.migrations.thumbnail_compat import _count_pending_health_media_items

        main_db = in_memory_db.main_db
        fid_img, _ = _insert_file_row(main_db, 1, "photo.jpg", size=1024, has_thumb=0)
        _insert_file_row(main_db, 1, "clip.mp4", size=4096, has_thumb=0)
        _insert_file_row(main_db, 1, "notes.txt", size=256, has_thumb=0)

        tdb = TransferDatabaseConnection(str(tmp_path / "orphan_pack_tdb.db"))
        queue_repo = QueueRepository(tdb)
        queue_repo.create_main_task(
            {
                "task_id": "t_pack",
                "type": "upload",
                "is_folder": False,
                "status": "completed",
                "total_size": 1024,
                "created_at": 1.0,
                "updated_at": 1.0,
                "local_path": "photo.jpg",
                "remote_id": 1,
            }
        )
        queue_repo.add_task_thumbnail("t_pack", 1, fid_img, _make_jpeg_bytes((40, 120, 200)))

        counts = _count_pending_health_media_items(main_db, queue_repo)
        assert counts["missing_video_previews"] == 1
        assert counts["pending_orphan_task_thumbnails"] == 1

        thumb_mgr = ThumbnailManager(str(tmp_path / "orphan_pack_thumbs.db"))
        mm = MagicMock()
        mm.update_folder_thumbnails = AsyncMock()
        pack_publisher = MagicMock()
        pack_publisher.publish_thumbnails = AsyncMock(return_value={fid_img: 9999})
        state = _make_legacy_video_state()
        try:
            stats = await recover_orphaned_task_thumbnails(
                queue_repo,
                main_db,
                thumb_mgr,
                mm,
                state.client,
                state,
                None,
                pack_publisher=pack_publisher,
            )
            assert stats["recovered_files"] == 1
            pack_publisher.publish_thumbnails.assert_awaited_once()
            published_map = pack_publisher.publish_thumbnails.await_args.args[1]
            assert published_map[fid_img][:4] == b"RIFF" and published_map[fid_img][8:12] == b"WEBP"
            mm.update_folder_thumbnails.assert_not_awaited()
            assert queue_repo.get_all_task_thumbnails() == []
        finally:
            thumb_mgr.close()
            TransferDatabaseConnection.close_all()
