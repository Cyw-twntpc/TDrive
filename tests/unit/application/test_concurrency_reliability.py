"""Phase 2 regression tests for concurrency, preview/cache reliability, repo safety, and system hardening."""

import asyncio
import logging
import os
import subprocess
import sys
import threading
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from core_app.application.file_system.defrag_worker import DefragWorker
from core_app.application.file_system.preview_cache_manager import PreviewCacheManager
from core_app.application.file_system.preview_service import PreviewService
from core_app.application.preview.buffer import StreamBuffer
from core_app.application.preview.document.viewer import DocumentPreviewer
from core_app.application.preview.text.viewer import TextPreviewer, _detect_language
from core_app.application.preview.video.player import VideoStreamer
from core_app.application.system.power_manager import SleepInhibitor
from core_app.core.errors import InvalidOperationError
from core_app.core.logger_config import OneTimeFilter
from core_app.core.shared_state import SharedState
from core_app.core.utils import encode_global_msg_id
from core_app.infrastructure.database.main_db.repositories.base_repository import BaseRepository
from core_app.infrastructure.database.main_db.repositories.folder_repository import FolderRepository
from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository
from core_app.infrastructure.database.main_db.repositories.trash_repository import TrashRepository
from core_app.infrastructure.telegram import telegram_comms
from core_app.infrastructure.telegram.bot_manager import BotManager
from core_app.infrastructure.telegram.botfather_client import BotFatherClient
from core_app.infrastructure.telegram.metadata_manager import MetadataManager


class TestPhase2DefragAndRepoSafety:
    @pytest.mark.asyncio
    async def test_defrag_ignores_bg_tasks_and_clears_queue_on_stop(self, in_memory_db):
        state = SharedState()
        state.is_logged_in = True
        state.active_tasks = {"bg_task_123": object(), "bg_task_456": object()}
        worker = DefragWorker(state, MagicMock())

        assert await worker._check_system_busy_async() is False

        state.active_tasks["transfer_upload_1"] = object()
        assert await worker._check_system_busy_async() is True

        worker.queued_folders.add(42)
        worker.is_running = True
        worker.stop()
        assert worker.is_running is False
        assert len(worker.queued_folders) == 0

    @pytest.mark.asyncio
    async def test_update_folder_thumbnails_only_clears_updated_file_ids(self, in_memory_db):
        db = in_memory_db.main_db
        conn = db._get_conn()
        root_id = conn.execute("SELECT id FROM folders WHERE parent_id IS NULL AND name='TDrive'").fetchone()[0]
        f_repo = FolderRepository(db)
        file_repo = FileRepository(db)
        folder_id = f_repo.add_folder(root_id, "Photos")

        _, fid_a = file_repo.add_file(
            folder_id, "a.jpg", 100.0, file_hash="a" * 64, size=100, map_msg_id=(1 << 32) | 10, has_thumb=1
        )
        _, fid_b = file_repo.add_file(
            folder_id, "b.jpg", 100.0, file_hash="b" * 64, size=100, map_msg_id=(1 << 32) | 11, has_thumb=1
        )
        conn.execute(
            "UPDATE files SET thumb_src_folder_id = ? WHERE id IN (?, ?)",
            (folder_id, fid_a, fid_b),
        )
        conn.commit()

        state = SharedState()
        state.active_group_index = 1
        state.group_id_map = {1: -100123}
        mgr = MetadataManager(db, state)
        thumb_mgr = MagicMock()
        thumb_mgr.has_db.return_value = True
        thumb_mgr.update_thumbs_db.return_value = b"sqlite-thumb-bytes"

        expected_global_msg_id = encode_global_msg_id(1, 555)
        with patch(
            "core_app.infrastructure.telegram.telegram_comms.upload_data_as_file",
            AsyncMock(return_value=[("thumbs.db", 555)]),
        ):
            synced = await mgr.update_folder_thumbnails(
                MagicMock(), -100123, folder_id, {fid_a: b"jpg"}, thumb_mgr, updated_file_ids=[fid_a]
            )

        assert synced is True
        thumb_mgr.set_folder_thumbs_version.assert_called_once_with(folder_id, expected_global_msg_id)
        row_a = conn.execute("SELECT thumb_src_folder_id FROM files WHERE id = ?", (fid_a,)).fetchone()[0]
        row_b = conn.execute("SELECT thumb_src_folder_id FROM files WHERE id = ?", (fid_b,)).fetchone()[0]
        assert row_a is None
        assert row_b == folder_id

    @pytest.mark.asyncio
    async def test_update_folder_thumbnails_returns_bool_on_skip_and_failure(self, in_memory_db):
        db = in_memory_db.main_db
        conn = db._get_conn()
        root_id = conn.execute("SELECT id FROM folders WHERE parent_id IS NULL AND name='TDrive'").fetchone()[0]
        folder_id = FolderRepository(db).add_folder(root_id, "Thumbs")

        state = SharedState()
        state.active_group_index = 1
        state.group_id_map = {1: -100123}
        mgr = MetadataManager(db, state)

        def _new_thumb_mgr():
            thumb_mgr = MagicMock()
            thumb_mgr.has_db.return_value = True
            thumb_mgr.update_thumbs_db.return_value = b"sqlite-thumb-bytes"
            return thumb_mgr

        upload_target = "core_app.infrastructure.telegram.telegram_comms.upload_data_as_file"
        client = MagicMock()

        # Empty serialized package -> False without upload or version recording.
        thumb_mgr = _new_thumb_mgr()
        thumb_mgr.update_thumbs_db.return_value = None
        with patch(upload_target, AsyncMock(return_value=[("thumbs.db", 555)])) as mock_upload:
            result = await mgr.update_folder_thumbnails(client, -100123, folder_id, {1: b"jpg"}, thumb_mgr)
        assert result is False
        mock_upload.assert_not_awaited()
        thumb_mgr.set_folder_thumbs_version.assert_not_called()

        # Empty upload info (None / []) -> False without version recording.
        for upload_info in (None, []):
            thumb_mgr = _new_thumb_mgr()
            with patch(upload_target, AsyncMock(return_value=upload_info)):
                result = await mgr.update_folder_thumbnails(client, -100123, folder_id, {1: b"jpg"}, thumb_mgr)
            assert result is False
            thumb_mgr.set_folder_thumbs_version.assert_not_called()

        # Upload exception -> False without version recording.
        thumb_mgr = _new_thumb_mgr()
        with patch(upload_target, AsyncMock(side_effect=RuntimeError("upload failed"))):
            result = await mgr.update_folder_thumbnails(client, -100123, folder_id, {1: b"jpg"}, thumb_mgr)
        assert result is False
        thumb_mgr.set_folder_thumbs_version.assert_not_called()

        # Cancellation must propagate rather than returning False.
        with patch(upload_target, AsyncMock(side_effect=asyncio.CancelledError())):
            with pytest.raises(asyncio.CancelledError):
                await mgr.update_folder_thumbnails(client, -100123, folder_id, {1: b"jpg"}, _new_thumb_mgr())

        # Old package deletion failure is best-effort and still reports success.
        old_msg_id = encode_global_msg_id(1, 123)
        conn.execute(
            "UPDATE folders SET thumbs_db_msg_id = ?, thumbs_db_hash = ? WHERE id = ?",
            (old_msg_id, "oldhash", folder_id),
        )
        conn.commit()
        thumb_mgr = _new_thumb_mgr()
        delete_client = MagicMock()
        delete_client.delete_messages = AsyncMock(side_effect=RuntimeError("delete failed"))
        with patch(upload_target, AsyncMock(return_value=[("thumbs.db", 555)])):
            result = await mgr.update_folder_thumbnails(delete_client, -100123, folder_id, {1: b"jpg"}, thumb_mgr)
        assert result is True
        delete_client.delete_messages.assert_awaited_once()
        thumb_mgr.set_folder_thumbs_version.assert_called_once_with(folder_id, encode_global_msg_id(1, 555))

    @pytest.mark.asyncio
    async def test_update_folder_thumbnails_aborts_when_existing_cloud_package_download_fails(self, in_memory_db):
        """Must not overwrite/delete cloud thumbs.db with a partial package if download fails."""
        db = in_memory_db.main_db
        conn = db._get_conn()
        root_id = conn.execute("SELECT id FROM folders WHERE parent_id IS NULL AND name='TDrive'").fetchone()[0]
        folder_id = FolderRepository(db).add_folder(root_id, "ExistingThumbs")
        old_msg_id = encode_global_msg_id(1, 444)
        conn.execute(
            "UPDATE folders SET thumbs_db_msg_id = ?, thumbs_db_hash = ? WHERE id = ?",
            (old_msg_id, "oldhash", folder_id),
        )
        conn.commit()

        state = SharedState()
        state.active_group_index = 1
        state.group_id_map = {1: -100123}
        mgr = MetadataManager(db, state)
        thumb_mgr = MagicMock()
        thumb_mgr.has_db.return_value = False
        thumb_mgr.update_thumbs_db.return_value = b"partial-sqlite-bytes"
        client = MagicMock()
        client.delete_messages = AsyncMock()

        with (
            patch(
                "core_app.infrastructure.telegram.telegram_comms.download_data_as_bytes",
                AsyncMock(return_value=None),
            ),
            patch(
                "core_app.infrastructure.telegram.telegram_comms.upload_data_as_file",
                AsyncMock(return_value=[("thumbs.db", 555)]),
            ) as mock_upload,
        ):
            result = await mgr.update_folder_thumbnails(client, -100123, folder_id, {1: b"jpg"}, thumb_mgr)

        assert result is False
        mock_upload.assert_not_awaited()
        client.delete_messages.assert_not_awaited()
        thumb_mgr.update_thumbs_db.assert_not_called()
        thumb_mgr.set_folder_thumbs_version.assert_not_called()
        still_old = conn.execute("SELECT thumbs_db_msg_id FROM folders WHERE id = ?", (folder_id,)).fetchone()[0]
        assert still_old == old_msg_id

    def test_repo_guards_cycles_root_and_surviving_thumb_refs(self, in_memory_db):
        db = in_memory_db.main_db
        conn = db._get_conn()
        root_id = conn.execute("SELECT id FROM folders WHERE parent_id IS NULL AND name='TDrive'").fetchone()[0]
        f_repo = FolderRepository(db)
        file_repo = FileRepository(db)
        t_repo = TrashRepository(db)
        base = BaseRepository(db)

        parent_id = f_repo.add_folder(root_id, "Parent")
        child_id = f_repo.add_folder(parent_id, "Child")
        shared_root_id = f_repo.add_folder(root_id, "SharedRoot", folder_type="shared_root")

        with pytest.raises(InvalidOperationError):
            f_repo.rename_folder(root_id, "HackedRoot")
        with pytest.raises(InvalidOperationError):
            f_repo.rename_folder(shared_root_id, "HackedShared")
        with pytest.raises(InvalidOperationError):
            f_repo.move_folder(parent_id, child_id)
        with pytest.raises(InvalidOperationError):
            t_repo.soft_delete_item(shared_root_id, "folder")

        # Introduce artificial cycle directly in DB and ensure recursive size update terminates cleanly
        conn.execute("UPDATE folders SET parent_id = ? WHERE id = ?", (child_id, parent_id))
        conn.commit()
        base._update_folder_size_recursively(conn.cursor(), child_id, 10)
        conn.execute("UPDATE folders SET parent_id = ? WHERE id = ?", (root_id, parent_id))
        conn.commit()

        # Soft-delete folder A while surviving file B still points thumb_src_folder_id -> folder A
        folder_a = f_repo.add_folder(root_id, "ThumbSrc")
        folder_b = f_repo.add_folder(root_id, "Surviving")
        thumb_msg_id = (1 << 32) | 777
        conn.execute("UPDATE folders SET thumbs_db_msg_id = ? WHERE id = ?", (thumb_msg_id, folder_a))
        _, surviving_file_id = file_repo.add_file(
            folder_b, "kept.jpg", 100.0, file_hash="c" * 64, size=50, map_msg_id=(1 << 32) | 12, has_thumb=1
        )
        conn.execute("UPDATE files SET thumb_src_folder_id = ? WHERE id = ?", (folder_a, surviving_file_id))
        conn.commit()

        t_repo.soft_delete_item(folder_a, "folder")
        results = t_repo.remove_folder(folder_a)
        all_msg_ids = [mid for r in results for mid in r.get("msg_ids_to_delete", [])]
        assert thumb_msg_id not in all_msg_ids


class TestPhase2PreviewCacheAndStream:
    def test_document_timeout_kills_process_tree_and_cleans_workdir(self, tmp_path):
        fake_lo = tmp_path / "lo"
        created_dirs = []
        orig_mkdtemp = __import__("tempfile").mkdtemp

        def tracking_mkdtemp(*args, **kwargs):
            d = orig_mkdtemp(*args, **kwargs)
            created_dirs.append(d)
            return d

        proc_mock = MagicMock()
        proc_mock.pid = 42424
        proc_mock.communicate.side_effect = [
            subprocess.TimeoutExpired(cmd="soffice.exe", timeout=1),
            (b"", b""),
        ]

        with (
            patch("core_app.core.utils.ensure_extracted", return_value=str(fake_lo)),
            patch("tempfile.mkdtemp", side_effect=tracking_mkdtemp),
            patch("subprocess.Popen", return_value=proc_mock),
            patch("subprocess.run") as run_mock,
            pytest.raises(TimeoutError),
        ):
            DocumentPreviewer._process_full_document(b"fake docx", ".docx")

        proc_mock.kill.assert_called_once()
        if sys.platform.startswith("win"):
            assert any("taskkill" in str(call.args[0]) for call in run_mock.call_args_list)
        assert created_dirs and not os.path.exists(created_dirs[0])

    @pytest.mark.asyncio
    async def test_preview_service_maps_duplicate_content_ids_to_all_map_ids(self, in_memory_db):
        db = in_memory_db.main_db
        conn = db._get_conn()
        root_id = conn.execute("SELECT id FROM folders WHERE parent_id IS NULL AND name='TDrive'").fetchone()[0]
        f_repo = FolderRepository(db)
        file_repo = FileRepository(db)
        folder_id = f_repo.add_folder(root_id, "DupFolder")

        map_1, cid = file_repo.add_file(
            folder_id, "copy1.jpg", 100.0, file_hash="d" * 64, size=100, map_msg_id=(1 << 32) | 1, has_thumb=1
        )
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO file_folder_map (folder_id, file_id, name, modif_date) VALUES (?, ?, ?, ?)",
            (folder_id, cid, "copy2.jpg", 100.0),
        )
        map_2 = cur.lastrowid
        conn.commit()

        thumb_mgr = MagicMock()
        thumb_mgr.get_thumbnails.return_value = {str(cid): "BASE64_DATA"}
        svc = PreviewService(SharedState(), thumb_mgr, MagicMock())
        res = await svc.get_thumbnails(folder_id)

        assert res["success"] is True
        assert res["thumbnails"][str(map_1)] == "BASE64_DATA"
        assert res["thumbnails"][str(map_2)] == "BASE64_DATA"

    def test_preview_cache_in_flight_guard_and_mutation_epoch_abort(self, tmp_path):
        db_path = str(tmp_path / "cache.db")
        mgr = PreviewCacheManager(db_path=db_path)
        try:
            in_flight_dir = os.path.join(mgr._blob_dir, "text")
            os.makedirs(in_flight_dir, exist_ok=True)
            in_flight_tmp = os.path.normpath(os.path.join(in_flight_dir, "preview_99.enc.1.tmp"))
            with open(in_flight_tmp, "wb") as fh:
                fh.write(b"busy")
            mgr._in_flight_paths.add(in_flight_tmp)
            mgr.cleanup_orphan_blobs()
            assert os.path.exists(in_flight_tmp)
            mgr._in_flight_paths.discard(in_flight_tmp)

            # Simulate clear_all() executing while put() is in Stage 2 blob write
            orig_write = mgr._write_blob_atomic

            def write_and_clear(abs_path, payload, tmp_path=None):
                orig_write(abs_path, payload, tmp_path=tmp_path)
                mgr.clear_all()

            with patch.object(mgr, "_write_blob_atomic", side_effect=write_and_clear):
                ok = mgr.put(55, b"hello", "text", "e" * 64, 5, compress=False)

            assert ok is False
            assert mgr.get(55) is None
        finally:
            mgr.close()

    @pytest.mark.asyncio
    async def test_stream_buffer_client_selection_and_epoch_protection(self):
        state = SharedState()
        state.client = MagicMock(is_connected=MagicMock(return_value=True), name="main")
        state.clients_pool = [
            MagicMock(is_connected=MagicMock(return_value=True), tdrive_worker_name=f"bot_{i}") for i in range(5)
        ]
        buf = StreamBuffer(state)
        selected = buf._select_stream_clients()
        assert state.client in selected
        assert len(selected) == 3

        # Epoch prevents stale in-flight download from re-inserting into _cache after invalidate_file()
        chunk_key = (77, 0)

        async def slow_download(*_args, **_kwargs):
            buf.invalidate_file(77)
            return b"stale-chunk"

        buf._download_chunk_from_candidates = slow_download
        data = await buf._get_chunk(77, 0, "f" * 64, {0: (1 << 32) | 1})
        assert data == b"stale-chunk"
        assert chunk_key not in buf._cache


class TestPhase2SystemTelegramAndPreviewFixes:
    @pytest.mark.asyncio
    async def test_bot_redaction_and_all_group_invite_requirement(self):
        redacted = BotFatherClient._redact_tokens("Here is token 123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi done")
        assert "123456789:" not in redacted
        assert "[REDACTED_TOKEN]" in redacted

        mgr = BotManager(MagicMock())
        state = SharedState()
        state.group_id_map = {1: -1001, 2: -1002}
        state.client = MagicMock()
        state.client.get_input_entity = AsyncMock(return_value="bot_ent")

        call_results = {-1001: True, -1002: False}

        async def fake_invite(_c, _ent, _user, gid):
            return call_results[gid]

        with patch.object(mgr, "_invite_and_promote_in_group", side_effect=fake_invite):
            assert await mgr._invite_and_promote_bot(state, "worker_bot") is False

    def test_text_dockerfile_detection_and_utf8_boundary_trim(self):
        assert _detect_language("Dockerfile") == "dockerfile"
        assert _detect_language("/app/build/Dockerfile") == "dockerfile"

        viewer = TextPreviewer(None, AsyncMock())
        # Place 3-byte UTF-8 CJK char straddling the 65536-byte sample boundary
        payload = b"a" * 65534 + "中".encode("utf-8") + b"b" * 100
        asyncio.run(viewer._build_page_index(123, payload))
        assert viewer._encodings[123] == "utf-8"

    def test_video_range_parser_and_onetime_filter(self):
        assert VideoStreamer._parse_range_header("bytes=foo", 100)[2] is True
        assert VideoStreamer._parse_range_header("bytes=abc-def", 100)[2] is True
        assert VideoStreamer._parse_range_header("bytes=-0", 100)[2] is True
        assert VideoStreamer._parse_range_header("items=0-5", 100) == (0, 99, False)

        filt = OneTimeFilter()
        handler = logging.NullHandler()
        handler.addFilter(filt)
        rec = logging.LogRecord("pypdf._reader", logging.WARNING, "x.py", 1, "warn", (), None)
        assert bool(handler.filter(rec)) is True
        assert bool(handler.filter(rec)) is False

    def test_sleep_inhibitor_uses_consistent_owner_thread(self):
        caller_threads = []
        observed_exec_threads = []
        t1_updated = threading.Event()
        t2_recorded = threading.Event()

        def fake_exec(_flags: int) -> bool:
            observed_exec_threads.append(threading.get_ident())
            return True

        def _worker_update():
            caller_threads.append(threading.get_ident())
            inh.update(True)
            t1_updated.set()
            # Keep thread 1 alive until thread 2 records its ID so Linux glibc cannot reuse the pthread ID.
            t2_recorded.wait(timeout=2)

        def _worker_release():
            t1_updated.wait(timeout=2)
            caller_threads.append(threading.get_ident())
            t2_recorded.set()
            inh.release()

        inh = SleepInhibitor(enabled=True)
        with patch("core_app.application.system.power_manager._set_thread_execution_state", side_effect=fake_exec):
            t1 = threading.Thread(target=_worker_update)
            t2 = threading.Thread(target=_worker_release)
            t1.start()
            t2.start()
            t1.join(timeout=2)
            t2.join(timeout=2)

        assert len(caller_threads) == 2 and caller_threads[0] != caller_threads[1]
        assert len(observed_exec_threads) == 2 and observed_exec_threads[0] == observed_exec_threads[1]

    @pytest.mark.asyncio
    async def test_telegram_comms_no_valueerror_retry_and_per_loop_lock(self):
        assert ValueError not in telegram_comms.RETRIABLE_EXCEPTIONS
        calls = 0

        async def raise_val():
            nonlocal calls
            calls += 1
            raise ValueError("bad input")

        with pytest.raises(ValueError):
            await telegram_comms._retry_with_backoff(raise_val, max_retries=3)
        assert calls == 1

        lock = telegram_comms._get_rotation_lock()
        assert isinstance(lock, asyncio.Lock)
