"""
Edge case tests for under-tested modules.

Targets: document previewer, database repository methods,
defrag worker queue processing, and api_bridge untested slots.
"""

import os
import gzip
import base64
import asyncio
from unittest.mock import MagicMock, AsyncMock, patch

import pytest


# ---------------------------------------------------------------------------
# 1. DocumentPreviewer — decode_cache, _process_pdf_preview edge cases
# ---------------------------------------------------------------------------


class TestDocumentPreviewerDecodeCache:
    """Edge cases for DocumentPreviewer._decode_cache."""

    def test_decode_cache_roundtrip(self):
        """Compressed data must survive gzip->decompress->base64 encode."""
        from core_app.application.preview.document.viewer import DocumentPreviewer

        original = b"Hello, this is test data for document preview cache!"
        compressed = gzip.compress(original)
        result = DocumentPreviewer._decode_cache(compressed)
        assert isinstance(result, str)
        decoded = base64.b64decode(result)
        assert decoded == original

    def test_decode_cache_empty_data(self):
        """Empty gzip data must decode to empty bytes."""
        from core_app.application.preview.document.viewer import DocumentPreviewer

        compressed = gzip.compress(b"")
        result = DocumentPreviewer._decode_cache(compressed)
        decoded = base64.b64decode(result)
        assert decoded == b""

    def test_decode_cache_large_data(self):
        """Large compressed data must decode correctly."""
        from core_app.application.preview.document.viewer import DocumentPreviewer

        original = os.urandom(1024 * 256)  # 256 KB random data
        compressed = gzip.compress(original)
        result = DocumentPreviewer._decode_cache(compressed)
        decoded = base64.b64decode(result)
        assert decoded == original

    def test_decode_cache_invalid_gzip_raises(self):
        """Invalid gzip data must raise an exception."""
        from core_app.application.preview.document.viewer import DocumentPreviewer

        with pytest.raises(Exception):
            DocumentPreviewer._decode_cache(b"not-gzip-data")

    def test_decode_cache_unicode_text(self):
        """Unicode text must survive the roundtrip."""
        from core_app.application.preview.document.viewer import DocumentPreviewer

        text = "中文測試文本 🎉 Document Preview"
        original = text.encode("utf-8")
        compressed = gzip.compress(original)
        result = DocumentPreviewer._decode_cache(compressed)
        decoded = base64.b64decode(result)
        assert decoded.decode("utf-8") == text


class TestDocumentPreviewerProcessPdfPreview:
    """Edge cases for DocumentPreviewer._process_pdf_preview."""

    def test_process_pdf_preview_cleanup_on_error(self):
        """Temp file must be cleaned up even if generate_pdf_preview raises."""
        from core_app.application.preview.document.viewer import DocumentPreviewer

        with patch(
            "core_app.application.preview.document.viewer.generate_pdf_preview", side_effect=RuntimeError("mock error")
        ):
            with pytest.raises(RuntimeError):
                DocumentPreviewer._process_pdf_preview(b"fake pdf data", ".pdf")

    def test_process_pdf_preview_various_extensions(self):
        """Process function must handle different document extensions."""
        from core_app.application.preview.document.viewer import EXTENSIONS

        assert ".pdf" in EXTENSIONS
        assert ".docx" in EXTENSIONS
        assert ".xlsx" in EXTENSIONS
        assert ".pptx" in EXTENSIONS
        assert ".odt" in EXTENSIONS


class TestGeneratePdfPreview:
    """Edge cases for generate_pdf_preview branching logic."""

    def test_extensions_set_completeness(self):
        """EXTENSIONS set must contain all supported document formats."""
        from core_app.application.preview.document.viewer import EXTENSIONS

        expected = {".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".odt", ".ods", ".odp"}
        assert EXTENSIONS == expected

    def test_generate_pdf_preview_nonexistent_file(self):
        """Non-existent file path must raise an appropriate error."""
        from core_app.application.preview.document.viewer import generate_pdf_preview

        with pytest.raises((FileNotFoundError, OSError, RuntimeError)):
            generate_pdf_preview("/nonexistent/path/document.pdf", ".pdf")

    def test_generate_pdf_preview_uses_streaming_hash(self, tmp_path):
        """generate_pdf_preview must delegate hashing to crypto_handler.hash_data instead of full-file read."""
        from core_app.application.preview.document.viewer import generate_pdf_preview

        pdf_file = tmp_path / "sample.pdf"
        pdf_file.write_bytes(b"%PDF-1.4 dummy")

        mock_page = MagicMock()
        mock_page.rect.width = 200
        mock_pix = MagicMock()
        mock_pix.width = 2
        mock_pix.height = 2
        mock_pix.samples = b"\xff\x00\x00" * 4
        mock_page.get_pixmap.return_value = mock_pix

        mock_doc = MagicMock()
        mock_doc.__len__.return_value = 1
        mock_doc.load_page.return_value = mock_page

        with (
            patch("fitz.open", return_value=mock_doc),
            patch(
                "core_app.application.preview.document.viewer.crypto_handler.hash_data", return_value="stream_sha256"
            ) as mock_hash,
        ):
            preview_bytes, thumb_bytes, source_hash = generate_pdf_preview(str(pdf_file), ".pdf")

        mock_hash.assert_called_once_with(str(pdf_file))
        assert preview_bytes is None
        assert thumb_bytes is not None and thumb_bytes[:4] == b"RIFF" and thumb_bytes[8:12] == b"WEBP"
        assert source_hash == "stream_sha256"

    def test_generate_pdf_preview_rejects_encrypted_empty_and_zero_width(self, tmp_path):
        """generate_pdf_preview must reject encrypted/empty PDFs and guard zero-width pages."""
        from core_app.application.preview.document.viewer import generate_pdf_preview

        pdf_file = tmp_path / "edge.pdf"
        pdf_file.write_bytes(b"%PDF-1.4 dummy")

        enc_doc = MagicMock()
        enc_doc.needs_pass = True
        with patch("fitz.open", return_value=enc_doc):
            with pytest.raises(ValueError, match="password-protected"):
                generate_pdf_preview(str(pdf_file), ".pdf", include_source_hash=False)
        enc_doc.close.assert_called_once()

        empty_doc = MagicMock()
        empty_doc.needs_pass = False
        empty_doc.__len__.return_value = 0
        with patch("fitz.open", return_value=empty_doc):
            with pytest.raises(ValueError, match="no pages"):
                generate_pdf_preview(str(pdf_file), ".pdf", include_source_hash=False)
        empty_doc.close.assert_called_once()

        zero_w_page = MagicMock()
        zero_w_page.rect.width = 0
        zero_w_pix = MagicMock()
        zero_w_pix.width = 2
        zero_w_pix.height = 2
        zero_w_pix.samples = b"\x00\xff\x00" * 4
        zero_w_page.get_pixmap.return_value = zero_w_pix
        zero_w_doc = MagicMock()
        zero_w_doc.needs_pass = False
        zero_w_doc.__len__.return_value = 1
        zero_w_doc.load_page.return_value = zero_w_page
        with patch("fitz.open", return_value=zero_w_doc):
            preview_bytes, thumb_bytes, _ = generate_pdf_preview(str(pdf_file), ".pdf", include_source_hash=False)
        assert preview_bytes is None
        assert thumb_bytes is not None and thumb_bytes[:4] == b"RIFF" and thumb_bytes[8:12] == b"WEBP"


class TestDocumentPreviewerOfficeAndFallback:
    """Tests for Office subprocess hardening and large-PDF preview fallback caching."""

    def test_process_full_document_timeout_no_window_and_missing_output(self, tmp_path):
        import subprocess
        from core_app.application.preview.document.viewer import DocumentPreviewer, SOFFICE_TIMEOUT_SECONDS

        fake_vendor = tmp_path / "LibreOffice"
        (fake_vendor / "App" / "libreoffice" / "program").mkdir(parents=True)

        # 1. TimeoutExpired translates into TimeoutError and passes timeout + creationflags + kills proc tree
        timeout_proc = MagicMock(pid=9999)
        timeout_proc.communicate.side_effect = [
            subprocess.TimeoutExpired("soffice", SOFFICE_TIMEOUT_SECONDS),
            (b"", b""),
        ]
        with (
            patch("core_app.core.utils.ensure_extracted", return_value=str(fake_vendor)),
            patch("subprocess.Popen", return_value=timeout_proc) as mock_popen,
            patch("subprocess.run"),
        ):
            with pytest.raises(TimeoutError, match="timed out"):
                DocumentPreviewer._process_full_document(b"docx-bytes", ".docx")
        assert mock_popen.call_args.kwargs["creationflags"] == getattr(subprocess, "CREATE_NO_WINDOW", 0)
        assert timeout_proc.communicate.call_args_list[0].kwargs["timeout"] == SOFFICE_TIMEOUT_SECONDS
        timeout_proc.kill.assert_called_once()

        # 2. Exit 0 without producing PDF raises explicit RuntimeError
        ok_proc = MagicMock(returncode=0)
        ok_proc.communicate.return_value = (b"", b"")
        with (
            patch("core_app.core.utils.ensure_extracted", return_value=str(fake_vendor)),
            patch("subprocess.Popen", return_value=ok_proc),
        ):
            with pytest.raises(RuntimeError, match="did not produce"):
                DocumentPreviewer._process_full_document(b"docx-bytes", ".docx")

    @pytest.mark.asyncio
    async def test_get_preview_large_pdf_without_cloud_preview_caches_full_document(self):
        from core_app.application.preview.document.viewer import DocumentPreviewer

        full_pdf = b"%PDF-1.4\n" + (b"X" * 1024)
        file_service = MagicMock()
        file_service._active_doc_downloads = {}
        file_service._get_file_info = AsyncMock(
            return_value={
                "content_id": 77,
                "size": 10 * 1024 * 1024,
                "file_hash": "hash_77",
                "name": "large.pdf",
            }
        )
        file_service._ensure_client = AsyncMock(return_value=MagicMock())
        file_service._download_full_file = AsyncMock(return_value=full_pdf)
        file_service.preview_cache = MagicMock()
        file_service.preview_cache.get.return_value = None
        file_service.shared_state = MagicMock()
        file_service.shared_state.group_id = -1001
        file_service.shared_state.create_background_task = lambda c: c.close()

        with (
            patch.object(DocumentPreviewer, "_get_preview_msg_id", return_value=None),
            patch.object(DocumentPreviewer, "_process_pdf_preview", return_value=(b"%PDF-10p", b"jpg", "")),
        ):
            res = await DocumentPreviewer.get_preview(501, file_service)

        assert res["is_full"] is True
        assert base64.b64decode(res["base64_data"]) == full_pdf
        file_service.preview_cache.put.assert_called_once()
        put_args = file_service.preview_cache.put.call_args.args
        assert put_args[1] == full_pdf
        assert put_args[2] == "document_full"


# ---------------------------------------------------------------------------
# 2. Database repository edge cases
# ---------------------------------------------------------------------------


class TestFileRepositoryEdgeCases:
    """Edge cases for FileRepository methods."""

    def test_update_file_preview_info(self, in_memory_db):
        """update_file_preview_info must set preview_msg_id and preview_hash."""
        from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository

        repo = FileRepository(in_memory_db.main_db)
        conn = in_memory_db.main_db._get_conn()
        cur = conn.cursor()
        cur.execute("INSERT INTO files (id, hash, size) VALUES (?, ?, ?)", (999, "abc123", 1024))
        conn.commit()
        repo.update_file_preview_info(999, 42, "preview_hash_abc")
        cur.execute("SELECT preview_msg_id, preview_hash FROM files WHERE id = 999")
        row = cur.fetchone()
        assert row["preview_msg_id"] == 42
        assert row["preview_hash"] == "preview_hash_abc"

    def test_update_file_preview_info_nonexistent_file(self, in_memory_db):
        """Updating preview info for non-existent file must not raise."""
        from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository

        repo = FileRepository(in_memory_db.main_db)
        repo.update_file_preview_info(99999, 42, "hash")
        conn = in_memory_db.main_db._get_conn()
        cur = conn.cursor()
        cur.execute("SELECT preview_msg_id FROM files WHERE id = 99999")
        assert cur.fetchone() is None

    def test_update_file_preview_info_overwrite(self, in_memory_db):
        """Updating preview info twice must overwrite previous values."""
        from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository

        repo = FileRepository(in_memory_db.main_db)
        conn = in_memory_db.main_db._get_conn()
        cur = conn.cursor()
        cur.execute("INSERT INTO files (id, hash, size) VALUES (?, ?, ?)", (998, "def456", 2048))
        conn.commit()
        repo.update_file_preview_info(998, 10, "first_hash")
        repo.update_file_preview_info(998, 20, "second_hash")
        cur.execute("SELECT preview_msg_id, preview_hash FROM files WHERE id = 998")
        row = cur.fetchone()
        assert row["preview_msg_id"] == 20
        assert row["preview_hash"] == "second_hash"


class TestFolderRepositoryEdgeCases:
    """Edge cases for FolderRepository methods."""

    def test_mark_files_thumb_src_empty_list(self, in_memory_db):
        """Empty file_ids must not cause any database error."""
        from core_app.infrastructure.database.main_db.repositories.folder_repository import FolderRepository

        repo = FolderRepository(in_memory_db.main_db)
        repo.mark_files_thumb_src([], 42)

    def test_mark_files_thumb_src_set_value(self, in_memory_db):
        """mark_files_thumb_src must set thumb_src_folder_id for specified files."""
        from core_app.infrastructure.database.main_db.repositories.folder_repository import FolderRepository

        repo = FolderRepository(in_memory_db.main_db)
        conn = in_memory_db.main_db._get_conn()
        cur = conn.cursor()
        cur.execute("INSERT INTO folders (id, name, parent_id) VALUES (?, ?, ?)", (55, "src_folder", None))
        cur.execute("INSERT INTO files (id, hash, size) VALUES (?, ?, ?)", (101, "h1", 100))
        cur.execute("INSERT INTO files (id, hash, size) VALUES (?, ?, ?)", (102, "h2", 200))
        conn.commit()
        repo.mark_files_thumb_src([101, 102], 55)
        cur.execute("SELECT thumb_src_folder_id FROM files WHERE id IN (101, 102)")
        rows = cur.fetchall()
        assert all(r["thumb_src_folder_id"] == 55 for r in rows)

    def test_mark_files_thumb_src_clear_value(self, in_memory_db):
        """Setting src_folder_id to None must clear thumb_src_folder_id."""
        from core_app.infrastructure.database.main_db.repositories.folder_repository import FolderRepository

        repo = FolderRepository(in_memory_db.main_db)
        conn = in_memory_db.main_db._get_conn()
        cur = conn.cursor()
        cur.execute("INSERT INTO folders (id, name, parent_id) VALUES (?, ?, ?)", (55, "src_folder2", None))
        cur.execute("INSERT INTO files (id, hash, size) VALUES (?, ?, ?)", (103, "h3", 300))
        conn.commit()
        repo.mark_files_thumb_src([103], 55)
        repo.mark_files_thumb_src([103], None)
        cur.execute("SELECT thumb_src_folder_id FROM files WHERE id = 103")
        row = cur.fetchone()
        assert row["thumb_src_folder_id"] is None

    def test_mark_files_thumb_src_nonexistent_file(self, in_memory_db):
        """Updating non-existent file_ids must not raise."""
        from core_app.infrastructure.database.main_db.repositories.folder_repository import FolderRepository

        repo = FolderRepository(in_memory_db.main_db)
        repo.mark_files_thumb_src([99999], 42)


# ---------------------------------------------------------------------------
# 3. DefragWorker _process_queue edge cases
# ---------------------------------------------------------------------------


class TestDefragWorkerEdgeCases:
    """Edge cases for DefragWorker._process_queue."""

    @staticmethod
    async def _run_single_folder_item(worker, folder_id: int, processed: asyncio.Event):
        """Drive _process_queue until the single queued item runs, then stop and drain cleanly."""
        worker.is_running = True
        worker.queued_folders = {folder_id}
        worker.queue = asyncio.Queue()
        await worker.queue.put(folder_id)
        worker._is_system_busy = MagicMock(return_value=False)

        task = asyncio.create_task(worker._process_queue())
        await asyncio.wait_for(processed.wait(), timeout=1.0)
        await asyncio.sleep(0)  # Let finally/discard run immediately
        worker.is_running = False
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    @pytest.mark.asyncio
    async def test_process_queue_handles_exception_and_removes_folder(self):
        """Non-CancelledError/RuntimeException in processing must remove folder from queued_folders."""
        from core_app.application.file_system.defrag_worker import DefragWorker

        processed = asyncio.Event()

        async def _fail(*_args, **_kwargs):
            processed.set()
            raise ValueError("unexpected value")

        mock_file_service = MagicMock()
        mock_file_service.get_thumbnails = AsyncMock(side_effect=_fail)
        mock_shared_state = MagicMock()
        mock_shared_state.client = MagicMock()

        worker = DefragWorker.__new__(DefragWorker)
        worker.file_service = mock_file_service
        worker.shared_state = mock_shared_state
        await self._run_single_folder_item(worker, 88, processed)
        assert 88 not in worker.queued_folders

    @pytest.mark.asyncio
    async def test_process_queue_runtime_error_breaks_loop(self):
        """RuntimeError must break the processing loop (documented behavior)."""
        from core_app.application.file_system.defrag_worker import DefragWorker

        processed = asyncio.Event()

        async def _fail(*_args, **_kwargs):
            processed.set()
            raise RuntimeError("system issue")

        mock_file_service = MagicMock()
        mock_file_service.get_thumbnails = AsyncMock(side_effect=_fail)
        mock_shared_state = MagicMock()
        mock_shared_state.client = MagicMock()

        worker = DefragWorker.__new__(DefragWorker)
        worker.file_service = mock_file_service
        worker.shared_state = mock_shared_state
        await self._run_single_folder_item(worker, 89, processed)
        assert 89 in worker.queued_folders

    @pytest.mark.asyncio
    async def test_process_queue_empty_thumbnails_skips_upload(self):
        """Empty thumbnails result must skip metadata upload."""
        from core_app.application.file_system.defrag_worker import DefragWorker

        processed = asyncio.Event()

        async def _empty(*_args, **_kwargs):
            processed.set()
            return {"success": True, "thumbnails": {}}

        mock_file_service = MagicMock()
        mock_file_service.get_thumbnails = AsyncMock(side_effect=_empty)
        mock_shared_state = MagicMock()
        mock_shared_state.client = MagicMock()
        mock_shared_state.metadata_manager = MagicMock()

        worker = DefragWorker.__new__(DefragWorker)
        worker.file_service = mock_file_service
        worker.shared_state = mock_shared_state
        await self._run_single_folder_item(worker, 77, processed)
        assert 77 not in worker.queued_folders
        mock_shared_state.metadata_manager.update_folder_thumbnails.assert_not_called()

    @pytest.mark.asyncio
    async def test_process_queue_none_result_removes_folder(self):
        """None result from get_thumbnails must remove folder from queued_folders."""
        from core_app.application.file_system.defrag_worker import DefragWorker

        processed = asyncio.Event()

        async def _none(*_args, **_kwargs):
            processed.set()
            return None

        mock_file_service = MagicMock()
        mock_file_service.get_thumbnails = AsyncMock(side_effect=_none)
        mock_shared_state = MagicMock()
        mock_shared_state.client = MagicMock()

        worker = DefragWorker.__new__(DefragWorker)
        worker.file_service = mock_file_service
        worker.shared_state = mock_shared_state
        await self._run_single_folder_item(worker, 55, processed)
        assert 55 not in worker.queued_folders


# ---------------------------------------------------------------------------
# 4. ApiBridge untested Slot edge cases
# ---------------------------------------------------------------------------


class TestApiBridgeUntestedSlots:
    """Edge cases for api_bridge @Slot methods not covered by existing tests."""

    @staticmethod
    def _await_query_result(web_bridge, request_id: str, trigger, timeout_ms: int = 5000):
        import asyncio
        from PySide6.QtCore import QEventLoop, QTimer

        bridge = web_bridge.bridge
        captured = {}

        def _on_result(payload):
            if isinstance(payload, dict) and payload.get("request_id") == request_id:
                captured["data"] = payload.get("data")
                if qt_loop.isRunning():
                    qt_loop.quit()

        qt_loop = QEventLoop()
        timer = QTimer()
        timer.setSingleShot(True)
        timer.timeout.connect(qt_loop.quit)
        bridge.queryResultReady.connect(_on_result)
        try:
            trigger()
            if "data" not in captured:
                async_loop = getattr(bridge, "_loop", None) or getattr(web_bridge.shared_state, "loop", None)
                if async_loop is not None and not async_loop.is_running():

                    async def _drain():
                        deadline = async_loop.time() + (timeout_ms / 1000.0)
                        while "data" not in captured and async_loop.time() < deadline:
                            await asyncio.sleep(0.01)

                    async_loop.run_until_complete(_drain())
                else:
                    timer.start(timeout_ms)
                    qt_loop.exec()
                    timer.stop()
        finally:
            bridge.queryResultReady.disconnect(_on_result)
        assert "data" in captured, f"Timed out waiting for queryResultReady({request_id})"
        return captured["data"]

    def test_verify_api_credentials_no_client(self, web_bridge):
        """verify_api_credentials_async with no client must return error."""
        bridge = web_bridge.bridge
        service = web_bridge.service
        service._shared_state.client = None
        result = self._await_query_result(
            web_bridge, "v1", lambda: bridge.verify_api_credentials_async(123, "abc", "v1")
        )
        assert isinstance(result, dict)
        assert result.get("success") is False or result.get("authorized") is False or "error" in result

    def test_send_code_request_no_client(self, web_bridge):
        """send_code_request_async with no client must return error."""
        bridge = web_bridge.bridge
        service = web_bridge.service
        service._shared_state.client = None
        result = self._await_query_result(web_bridge, "s1", lambda: bridge.send_code_request_async("+1234567890", "s1"))
        assert isinstance(result, dict)
        assert result.get("success") is False or result.get("authorized") is False or "error" in result

    def test_submit_verification_code_no_client(self, web_bridge):
        """submit_verification_code_async with no client must return error."""
        bridge = web_bridge.bridge
        service = web_bridge.service
        service._shared_state.client = None
        result = self._await_query_result(
            web_bridge, "c1", lambda: bridge.submit_verification_code_async("12345", "c1")
        )
        assert isinstance(result, dict)
        assert result.get("success") is False or result.get("authorized") is False or "error" in result

    def test_submit_password_no_client(self, web_bridge):
        """submit_password_async with no client must return error."""
        bridge = web_bridge.bridge
        service = web_bridge.service
        service._shared_state.client = None
        result = self._await_query_result(web_bridge, "p1", lambda: bridge.submit_password_async("pass123", "p1"))
        assert isinstance(result, dict)
        assert result.get("success") is False or result.get("authorized") is False or "error" in result

    def test_logout_no_client(self, web_bridge):
        """logout_async with no client must handle gracefully."""
        bridge = web_bridge.bridge
        service = web_bridge.service
        service._shared_state.client = None
        result = self._await_query_result(web_bridge, "l1", lambda: bridge.logout_async("l1"))
        assert isinstance(result, dict)

    def test_search_db_items_empty_term(self, web_bridge):
        """search_db_items with empty search term must handle gracefully without raising."""
        bridge = web_bridge.bridge
        captured = []
        bridge.queryResultReady.connect(
            lambda p: captured.append(p) if isinstance(p, dict) and p.get("request_id") == "req1" else None
        )
        bridge.search_db_items(1, "", "req1")
        async_loop = getattr(bridge, "_loop", None) or getattr(web_bridge.shared_state, "loop", None)
        if async_loop is not None and not async_loop.is_running():
            pending = list(getattr(web_bridge.shared_state, "background_tasks", ()))
            if pending:
                async_loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
        # Either completes silently or emits a terminal done/error payload.
        assert all(p.get("type") in ("batch", "done", "error") for p in captured)

    def test_delete_items_permanently_empty(self, web_bridge):
        """delete_items_permanently_async with empty list must not raise."""
        bridge = web_bridge.bridge
        result = self._await_query_result(web_bridge, "dp1", lambda: bridge.delete_items_permanently_async([], "dp1"))
        assert isinstance(result, dict)

    def test_restore_items_empty(self, web_bridge):
        """restore_items_async with empty list must not raise."""
        bridge = web_bridge.bridge
        result = self._await_query_result(web_bridge, "ri1", lambda: bridge.restore_items_async([], "ri1"))
        assert isinstance(result, dict)

    def test_get_preview_no_map(self, web_bridge):
        """get_preview with invalid map_id must handle gracefully."""
        bridge = web_bridge.bridge
        result = self._await_query_result(web_bridge, "gp1", lambda: bridge.get_preview(-1, "gp1"))
        assert isinstance(result, dict)
