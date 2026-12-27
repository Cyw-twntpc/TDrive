"""Phase 3 tests covering ImagePreviewer, DocumentPreviewer, vlc_runtime, and PreviewService."""

import asyncio
import base64
import gzip
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call, patch

from core_app.application.file_system.thumbnail.manager import ThumbnailManager

import fitz
from PIL import Image
import pytest

from core_app.application.file_system.preview_service import PreviewService
from core_app.application.preview import vlc_runtime
from core_app.application.preview.document.viewer import DocumentPreviewer, generate_pdf_preview
from core_app.application.preview.image.viewer import ImagePreviewer, LRUCache
from core_app.core.errors import ErrorCode
from core_app.core.shared_state import SharedState
from core_app.core.utils import encode_global_msg_id


def _create_image(path: Path, width: int, height: int, fmt: str = "PNG") -> str:
    Image.new("RGB", (width, height), color=(20, 120, 220)).save(path, format=fmt)
    return str(path)


def _create_pdf(path: Path, pages: int = 1) -> str:
    doc = fitz.open()
    for i in range(pages):
        page = doc.new_page(width=400, height=600)
        page.insert_text((40, 60), f"Page {i + 1}")
    doc.save(str(path))
    doc.close()
    return str(path)


def _seed_file_row(
    main_db,
    name: str = "photo.jpg",
    size: int = 1024,
    file_hash: str = "h_abc",
    has_thumb: int = 1,
    preview_msg_id=None,
    preview_hash=None,
    map_msg_id=None,
    folder_name: str = "TDrive",
    parent_id=None,
    trashed_file: bool = False,
    trashed_folder: bool = False,
):
    with main_db.locked_connection() as conn:
        cur = conn.cursor()
        if parent_id is None and folder_name == "TDrive":
            cur.execute("SELECT id FROM folders WHERE name = 'TDrive' LIMIT 1")
            folder_id = int(cur.fetchone()[0])
        else:
            cur.execute(
                "INSERT INTO folders (name, parent_id) VALUES (?, ?)",
                (folder_name, parent_id),
            )
            folder_id = int(cur.lastrowid)
        cur.execute(
            "INSERT INTO files (size, hash, has_thumb, preview_msg_id, preview_hash, map_msg_id) VALUES (?, ?, ?, ?, ?, ?)",
            (size, file_hash, has_thumb, preview_msg_id, preview_hash, map_msg_id),
        )
        content_id = int(cur.lastrowid)
        cur.execute(
            "INSERT INTO file_folder_map (folder_id, file_id, name) VALUES (?, ?, ?)",
            (folder_id, content_id, name),
        )
        map_id = int(cur.lastrowid)
        if trashed_file:
            cur.execute(
                "INSERT INTO trash_metadata (item_id, item_type, original_parent_id, original_name, trashed_date) VALUES (?, 'file', ?, ?, '2026-01-01')",
                (map_id, folder_id, name),
            )
        if trashed_folder:
            cur.execute(
                "INSERT INTO trash_metadata (item_id, item_type, original_parent_id, original_name, trashed_date) VALUES (?, 'folder', ?, ?, '2026-01-01')",
                (folder_id, parent_id or 1, folder_name),
            )
        conn.commit()
    return folder_id, content_id, map_id


class TestImagePreviewerAndLRUCache:
    def test_lru_cache_eviction_overwrite_delete_idle_and_clear(self):
        cache = LRUCache(capacity_mb=1)
        cache.capacity_bytes = 10

        cache.put(1, b"x" * 20)  # larger than capacity -> ignored
        assert cache.get(1) is None

        cache.put(1, b"aaaa")
        cache.put(2, b"bbbb")
        assert cache.get(1) == b"aaaa"  # promotes 1, 2 is LRU
        cache.put(3, b"cccc")  # evicts 2
        assert cache.get(2) is None
        assert cache.get(1) == b"aaaa"
        assert cache.get(3) == b"cccc"

        cache.put(1, b"AA")  # overwrite shrinks size
        assert cache.current_size == 6

        cache.delete(99)  # missing key no-op
        cache.delete(3)
        assert cache.current_size == 2

        cache.clear()
        with patch("core_app.application.preview.image.viewer.time.monotonic", side_effect=[100.0, 100.0, 200.0]):
            cache.put(1, b"AA")
            cache.put(4, b"DD")
            assert cache.evict_idle(50.0) == 2
        assert cache.current_size == 0

        cache.put(5, b"EE")
        cache.clear()
        assert cache.current_size == 0
        assert cache.get(5) is None

    def test_image_previewer_generate_and_thumbnail_branches(self, tmp_path):
        previewer = ImagePreviewer()
        missing = str(tmp_path / "missing.png")
        assert previewer.generate(missing) is None
        assert ImagePreviewer.generate_preview_and_thumbnail(missing) == (None, None)

        small_path = _create_image(tmp_path / "small.png", 320, 240)
        assert previewer.generate(small_path) is None
        prev, thumb = ImagePreviewer.generate_preview_and_thumbnail(small_path)
        assert prev is None and thumb and thumb[:4] == b"RIFF" and thumb[8:12] == b"WEBP"

        mid_path = _create_image(tmp_path / "mid.png", 800, 600)
        prev_m, thumb_m = ImagePreviewer.generate_preview_and_thumbnail(mid_path)
        assert prev_m is None and thumb_m and thumb_m[:4] == b"RIFF" and thumb_m[8:12] == b"WEBP"

        large_path = _create_image(tmp_path / "large.png", 2400, 1400)
        gen = previewer.generate(large_path)
        assert gen and gen.startswith(b"\xff\xd8\xff")
        prev_l, thumb_l = ImagePreviewer.generate_preview_and_thumbnail(large_path)
        assert prev_l and prev_l.startswith(b"\xff\xd8\xff")
        assert thumb_l and thumb_l[:4] == b"RIFF" and thumb_l[8:12] == b"WEBP"

        # Exception paths & corrupt bytes branch (pure Pillow)
        corrupt_path = tmp_path / "corrupt.png"
        corrupt_path.write_bytes(b"not-a-valid-image")
        assert previewer.generate(str(corrupt_path)) is None
        assert ImagePreviewer.generate_preview_and_thumbnail(str(corrupt_path)) == (None, None)

        alpha_path = tmp_path / "alpha.png"
        Image.new("RGBA", (800, 600), (10, 20, 30, 0)).save(alpha_path)
        p_alpha, t_alpha = ImagePreviewer.generate_preview_and_thumbnail(str(alpha_path))
        assert p_alpha is None and t_alpha and t_alpha[:4] == b"RIFF" and t_alpha[8:12] == b"WEBP"
        import io

        with Image.open(io.BytesIO(t_alpha)) as im_alpha:
            r, g, b = im_alpha.getpixel((5, 5))
            assert r >= 250 and g >= 250 and b >= 250

        with patch("core_app.application.preview.image.viewer.Image.open", side_effect=RuntimeError("boom")):
            assert previewer.generate(large_path) is None
            assert ImagePreviewer.generate_preview_and_thumbnail(large_path) == (None, None)

        # In-memory cache helpers
        previewer.cache_preview(42, b"jpegdata")
        assert previewer.get_cached_preview_bytes(42) == b"jpegdata"
        assert previewer.get_cached_preview(42) == base64.b64encode(b"jpegdata").decode("utf-8")
        assert previewer.get_cached_preview(999) is None
        previewer.invalidate(42)
        assert previewer.get_cached_preview_bytes(42) is None
        previewer.cache_preview(43, b"x")
        assert previewer.evict_idle(0.0) == 1
        previewer.cache_preview(44, b"y")
        previewer.clear_cache()
        assert previewer.get_cached_preview_bytes(44) is None


class TestDocumentPreviewer:
    def test_generate_pdf_preview_small_large_password_and_empty(self, tmp_path):
        small_pdf = _create_pdf(tmp_path / "small.pdf", pages=2)
        prev, thumb, h = generate_pdf_preview(small_pdf, ".pdf", include_source_hash=True)
        assert prev is None and thumb[:4] == b"RIFF" and thumb[8:12] == b"WEBP" and h

        big_pdf = _create_pdf(tmp_path / "big.pdf", pages=12)
        with patch("core_app.application.preview.document.viewer.os.path.getsize", return_value=9 * 1024 * 1024):
            prev_big, thumb_big, h_empty = generate_pdf_preview(big_pdf, ".pdf", include_source_hash=False)
        assert prev_big and prev_big.startswith(b"%PDF")
        assert thumb_big[:4] == b"RIFF" and thumb_big[8:12] == b"WEBP" and h_empty == ""

        fake_pw = MagicMock(needs_pass=True)
        with patch.object(fitz, "open", return_value=fake_pw):
            with pytest.raises(ValueError, match="password"):
                generate_pdf_preview(small_pdf, ".pdf")
        fake_pw.close.assert_called_once()

        fake_empty = MagicMock(needs_pass=False)
        fake_empty.__len__.return_value = 0
        with patch.object(fitz, "open", return_value=fake_empty):
            with pytest.raises(ValueError, match="no pages"):
                generate_pdf_preview(small_pdf, ".pdf")
        fake_empty.close.assert_called_once()

    def test_cache_helpers_and_read_cache(self):
        raw = b"%PDF-1.7 test"
        gz = gzip.compress(raw)
        assert DocumentPreviewer._extract_cached_bytes(gz) == raw
        assert DocumentPreviewer._extract_cached_bytes({"data": gz, "is_compressed": True}) == raw
        assert DocumentPreviewer._extract_cached_bytes({"data": raw, "is_compressed": False}) == raw
        assert DocumentPreviewer._extract_cached_bytes({"data": raw, "decoded": True}) == raw
        assert DocumentPreviewer._decode_cache(gz) == base64.b64encode(raw).decode("utf-8")

        assert DocumentPreviewer._read_cache(SimpleNamespace(preview_cache=None), 1, "h", ("document_full",)) is None

        pc = MagicMock()
        pc.get.return_value = {"data": raw, "source_hash": "wrong", "content_type": "document_full"}
        assert (
            DocumentPreviewer._read_cache(SimpleNamespace(preview_cache=pc), 1, "expected", ("document_full",)) is None
        )
        pc.delete.assert_called_once_with(1)

        pc.get.return_value = {"data": raw, "source_hash": "expected", "content_type": "image_preview"}
        assert (
            DocumentPreviewer._read_cache(SimpleNamespace(preview_cache=pc), 1, "expected", ("document_full",)) is None
        )

        # Legacy 1-arg get fallback
        pc_legacy = MagicMock()
        pc_legacy.get.side_effect = [
            TypeError("unexpected kw"),
            {"data": raw, "source_hash": "h", "content_type": "document_full"},
        ]
        assert (
            DocumentPreviewer._read_cache(SimpleNamespace(preview_cache=pc_legacy), 2, "h", ("document_full",))
            is not None
        )

    def test_process_full_document_success_error_missing_output_and_timeout(self):
        def _popen_ok(cmd, **_kw):
            outdir = cmd[cmd.index("--outdir") + 1]
            (Path(outdir) / "input.pdf").write_bytes(b"%PDF-CONVERTED")
            p = MagicMock(returncode=0, pid=100)
            p.communicate.return_value = (b"", b"")
            return p

        with (
            patch("core_app.core.utils.ensure_extracted", return_value="C:/lo"),
            patch("subprocess.Popen", side_effect=_popen_ok),
        ):
            assert DocumentPreviewer._process_full_document(b"docx-data", ".docx") == b"%PDF-CONVERTED"

        def _popen_fail(*_a, **_kw):
            p = MagicMock(returncode=1, pid=101)
            p.communicate.return_value = (b"", b"convert error")
            return p

        with (
            patch("core_app.core.utils.ensure_extracted", return_value="C:/lo"),
            patch("subprocess.Popen", side_effect=_popen_fail),
        ):
            with pytest.raises(RuntimeError, match="convert error"):
                DocumentPreviewer._process_full_document(b"docx", ".docx")

        def _popen_empty_out(*_a, **_kw):
            p = MagicMock(returncode=0, pid=102)
            p.communicate.return_value = (b"", b"")
            return p

        with (
            patch("core_app.core.utils.ensure_extracted", return_value="C:/lo"),
            patch("subprocess.Popen", side_effect=_popen_empty_out),
        ):
            with pytest.raises(RuntimeError, match="valid PDF"):
                DocumentPreviewer._process_full_document(b"docx", ".docx")

        timeout_procs = []

        def _popen_timeout(*_a, **_kw):
            p = MagicMock(returncode=0, pid=103)
            p.communicate.side_effect = [subprocess.TimeoutExpired(cmd="soffice", timeout=90), (b"", b"")]
            timeout_procs.append(p)
            return p

        with (
            patch("core_app.core.utils.ensure_extracted", return_value="C:/lo"),
            patch("subprocess.Popen", side_effect=_popen_timeout),
            patch("subprocess.run") as run_mock,
        ):
            with pytest.raises(TimeoutError, match="timed out"):
                DocumentPreviewer._process_full_document(b"docx", ".docx")
            timeout_procs[0].kill.assert_called_once()
            if sys.platform.startswith("win"):
                run_mock.assert_called()

    @pytest.mark.asyncio
    async def test_get_preview_bytes_and_load_full_and_fallback(self, in_memory_db):
        main_db = in_memory_db["main_db"]
        pdf_raw = b"%PDF-1.4 payload"
        _, content_id, map_id = _seed_file_row(
            main_db,
            name="report.pdf",
            size=10 * 1024 * 1024,
            file_hash="hash_doc",
            preview_msg_id=encode_global_msg_id(1, 55),
            preview_hash="phash",
        )

        ss = SharedState()
        ss.group_id = -100111
        ss.active_group_index = 1
        ss.group_id_map = {1: -100111}

        pc = MagicMock()
        pc.get.return_value = None
        fs = SimpleNamespace(
            _get_file_info=AsyncMock(
                return_value={
                    "content_id": content_id,
                    "size": 10 * 1024 * 1024,
                    "file_hash": "hash_doc",
                    "name": "report.pdf",
                }
            ),
            _ensure_client=AsyncMock(return_value=MagicMock()),
            _download_full_file=AsyncMock(return_value=pdf_raw),
            preview_cache=pc,
            shared_state=ss,
            thumb_manager=MagicMock(),
            _active_doc_downloads={},
        )

        # Stored preview exists -> returns is_full=False
        with patch(
            "core_app.application.preview.document.viewer.download_data_as_bytes", AsyncMock(return_value=pdf_raw)
        ):
            res = await DocumentPreviewer.get_preview(map_id, fs)
        assert res["is_full"] is False
        assert base64.b64decode(res["base64_data"]) == pdf_raw

        # Stored preview download empty -> falls back to original + background persist
        with (
            patch("core_app.application.preview.document.viewer.download_data_as_bytes", AsyncMock(return_value=None)),
            patch.object(DocumentPreviewer, "_process_pdf_preview", return_value=(b"%PDF-10p", b"\xff\xd8thumb", "")),
            patch(
                "core_app.application.preview.document.viewer.upload_data_as_file", AsyncMock(return_value=[[(1, 77)]])
            ),
            patch.object(ss, "create_background_task", side_effect=lambda c: asyncio.create_task(c)),
        ):
            res_fb = await DocumentPreviewer.get_preview(map_id, fs)
            await asyncio.sleep(0)
        assert res_fb["is_full"] is True

        # get_preview_bytes cache hit
        pc.get.return_value = {
            "data": gzip.compress(pdf_raw),
            "source_hash": "hash_doc",
            "content_type": "document_full",
        }
        raw_out, is_full, fname = await DocumentPreviewer.get_preview_bytes(map_id, fs, full=True)
        assert (raw_out, is_full, fname) == (pdf_raw, True, "report.pdf")

        # Small .docx delegates to load_full
        pc.get.return_value = None
        fs._get_file_info = AsyncMock(
            return_value={"content_id": content_id, "size": 1000, "file_hash": "hash_doc", "name": "notes.docx"}
        )
        with patch.object(DocumentPreviewer, "_process_full_document", return_value=pdf_raw):
            res_doc = await DocumentPreviewer.get_preview(map_id, fs)
        assert res_doc["is_full"] is True

        # Missing client / empty download error propagation
        fs._ensure_client = AsyncMock(return_value=None)
        with pytest.raises(ConnectionError):
            await DocumentPreviewer.load_full(map_id, fs)

        fs._ensure_client = AsyncMock(return_value=MagicMock())
        fs._download_full_file = AsyncMock(return_value=b"")
        with pytest.raises(ValueError, match="empty"):
            await DocumentPreviewer.load_full(map_id, fs)

        # In-flight dedup awaits existing future
        fut = asyncio.get_running_loop().create_future()
        fut.set_result({"base64_data": base64.b64encode(pdf_raw).decode("utf-8"), "is_full": True, "file_name": "old"})
        fs._active_doc_downloads[(content_id, "full")] = fut
        dedup_res = await DocumentPreviewer.load_full(map_id, fs)
        assert dedup_res["file_name"] == "notes.docx"
        fs._active_doc_downloads.clear()


class TestVlcRuntime:
    def test_vlc_runtime_lifecycle_and_error_paths(self):
        orig_mod = vlc_runtime._vlc_module
        orig_inst = vlc_runtime._shared_video_instance
        orig_threads = list(vlc_runtime._pending_cleanup_threads)
        try:
            vlc_runtime._vlc_module = None
            vlc_runtime._shared_video_instance = None
            vlc_runtime._pending_cleanup_threads.clear()

            fake_vlc = MagicMock()
            fake_inst = MagicMock()
            fake_vlc.Instance.return_value = fake_inst

            with (
                patch("core_app.application.preview.vlc_runtime.ensure_extracted", return_value="C:/fake_vlc"),
                patch("os.add_dll_directory", side_effect=OSError("dll err"), create=True),
                patch.dict("sys.modules", {"vlc": fake_vlc}),
            ):
                assert vlc_runtime.load_vlc_module() is fake_vlc
                assert vlc_runtime.load_vlc_module() is fake_vlc  # cached hit

            shared = vlc_runtime.get_shared_video_instance(fake_vlc)
            assert shared is fake_inst
            fake_vlc.Instance.assert_called_with(*vlc_runtime.VLC_VIDEO_INSTANCE_ARGS)
            assert "--avcodec-hw=any" in vlc_runtime.VLC_VIDEO_INSTANCE_ARGS
            assert "--network-caching=250" in vlc_runtime.VLC_VIDEO_INSTANCE_ARGS
            assert vlc_runtime.is_shared_video_instance(shared) is True
            assert vlc_runtime.get_shared_video_instance(fake_vlc) is fake_inst

            other_vlc = MagicMock(Instance=MagicMock(return_value=MagicMock()))
            isolated = vlc_runtime.get_shared_video_instance(other_vlc)
            assert isolated is not fake_inst
            assert vlc_runtime.is_shared_video_instance(isolated) is False

            assert vlc_runtime.prewarm_vlc_runtime() is True
            with patch.object(vlc_runtime, "load_vlc_module", side_effect=RuntimeError("missing vlc")):
                assert vlc_runtime.prewarm_vlc_runtime() is False

            # Cleanup thread registration, join error, and timeout=0 break
            vlc_runtime.register_video_cleanup_thread(None)
            t = MagicMock()
            t.is_alive.return_value = True
            t.join.side_effect = RuntimeError("join fail")
            vlc_runtime.register_video_cleanup_thread(t)
            vlc_runtime.wait_for_video_cleanup_threads(timeout=0.5)
            vlc_runtime.wait_for_video_cleanup_threads(timeout=0.0)

            t.is_alive.return_value = False
            fake_inst.release.side_effect = RuntimeError("rel fail")
            vlc_runtime.release_shared_video_instance()
            assert vlc_runtime._shared_video_instance is None
        finally:
            vlc_runtime._vlc_module = orig_mod
            vlc_runtime._shared_video_instance = orig_inst
            vlc_runtime._pending_cleanup_threads[:] = orig_threads


class TestPreviewService:
    @pytest.mark.asyncio
    async def test_thumbnails_missing_package_and_mapping(self, in_memory_db):
        main_db = in_memory_db["main_db"]
        folder_id, content_id, map_id = _seed_file_row(main_db, name="img.jpg", has_thumb=1)
        with main_db.locked_connection() as conn:
            conn.execute(
                "UPDATE folders SET thumbs_db_msg_id = ?, thumbs_db_hash = 'thash' WHERE id = ?",
                (encode_global_msg_id(1, 300), folder_id),
            )
            conn.commit()

        ss = SharedState()
        ss.group_id = -100111
        ss.group_id_map = {1: -100111}
        tm = MagicMock()
        tm.get_thumbnails.side_effect = [{}, {str(content_id): "b64_ok"}]
        tm.get_existing_file_ids.side_effect = [set(), {content_id}]
        svc = PreviewService(ss, tm, preview_cache=MagicMock())

        # Empty folder
        with main_db.locked_connection() as conn:
            conn.execute("INSERT INTO folders (name, parent_id) VALUES ('Empty', ?)", (folder_id,))
            empty_id = int(conn.execute("SELECT id FROM folders WHERE name = 'Empty'").fetchone()[0])
            conn.commit()
        assert await svc.get_thumbnails(empty_id) == {"success": True, "thumbnails": {}}
        assert await svc.prepare_folder_thumbnail_map_ids(empty_id) == {}

        with (
            patch(
                "core_app.infrastructure.media_metadata_adapter.utils.ensure_client_connected",
                AsyncMock(return_value=MagicMock()),
            ),
            patch(
                "core_app.infrastructure.media_metadata_adapter.telegram_comms.download_data_as_bytes",
                AsyncMock(return_value=b"sqlite"),
            ),
        ):
            res = await svc.get_thumbnails(folder_id)
            assert res == {"success": True, "thumbnails": {str(map_id): "b64_ok"}}
            tm.import_package_bytes.assert_called_once_with(b"sqlite")

            prepared = await svc.prepare_folder_thumbnail_map_ids(folder_id)
            assert prepared == {map_id: content_id}

        # Scalar & invalid key mapping
        assert svc._map_thumbnails_to_map_ids({"bad": "x", str(content_id): "v"}, {content_id: map_id}) == {
            str(map_id): "v"
        }

    @pytest.mark.asyncio
    async def test_trashed_and_missing_files_rejected_and_preview_fallbacks(self, in_memory_db):
        main_db = in_memory_db["main_db"]
        root_id, cid_ok, mid_ok = _seed_file_row(
            main_db,
            name="ok.jpg",
            size=500,
            file_hash="h_ok",
            preview_msg_id=encode_global_msg_id(1, 10),
            preview_hash="ph_ok",
            map_msg_id=encode_global_msg_id(1, 20),
        )
        _, _, mid_trashed = _seed_file_row(main_db, name="trash.jpg", file_hash="h_t", trashed_file=True)
        _, _, mid_trashed_parent = _seed_file_row(
            main_db, name="nested.jpg", file_hash="h_n", folder_name="OldFolder", parent_id=root_id, trashed_folder=True
        )
        _, cid_fb, mid_fb = _seed_file_row(main_db, name="fb.jpg", size=500, file_hash="h_fb", preview_msg_id=None)

        ss = SharedState()
        ss.api_id = 1
        ss.group_id = -100111
        ss.group_id_map = {1: -100111}
        ss.metadata_manager = MagicMock()
        ss.metadata_manager.get_file_chunks = AsyncMock(return_value=[(1, encode_global_msg_id(1, 44))])
        ss.metadata_manager.fetch_map_file = AsyncMock(return_value={str(cid_ok): {"m": {"w": 100}}})

        pc = MagicMock()
        pc.get.return_value = None
        tm = MagicMock()
        buf = MagicMock()
        svc = PreviewService(ss, tm, buffer=buf, preview_cache=pc)

        # Missing & trashed files rejected without creating cache entries
        assert await svc.get_preview_bytes(999999) is None
        assert await svc.get_preview_bytes(mid_trashed) is None
        assert await svc.get_preview_bytes(mid_trashed_parent) is None
        with pytest.raises(FileNotFoundError):
            await svc.get_file_info(mid_trashed)
        pc.put.assert_not_called()

        # Disconnected client -> None
        with patch(
            "core_app.infrastructure.media_metadata_adapter.utils.ensure_client_connected",
            AsyncMock(return_value=None),
        ):
            assert await svc.get_preview_bytes(mid_ok) is None
            assert await svc.get_file_extended_details(mid_ok) == {"success": False}
            with pytest.raises(ConnectionError):
                await svc.download_full_file(cid_ok, 500, "h_ok")

        # Remote preview download populates memory & disk cache, then hits memory LRU
        with (
            patch(
                "core_app.infrastructure.media_metadata_adapter.utils.ensure_client_connected",
                AsyncMock(return_value=MagicMock()),
            ),
            patch(
                "core_app.infrastructure.media_metadata_adapter.telegram_comms.download_data_as_bytes",
                AsyncMock(return_value=b"IMG"),
            ),
        ):
            res_prev = await svc.get_preview(mid_ok)
            assert res_prev["success"] is True
            assert await svc.get_preview_bytes(mid_ok) == b"IMG"  # memory LRU hit
            await svc.preload_image(mid_ok)

            # Extended details happy path & missing map_msg_id
            assert await svc.get_file_extended_details(mid_ok) == {"success": True, "metadata": {"w": 100}}
            assert await svc.get_file_extended_details(mid_fb) == {"success": False}

            # Fallback single-chunk download when preview_msg_id is None
            assert await svc.get_preview_bytes(mid_fb) == b"IMG"

            # Multi-group download_full_file concatenation
            ss.group_id_map = {1: -100111, 2: -100222}
            ss.metadata_manager.get_file_chunks = AsyncMock(
                return_value=[(1, encode_global_msg_id(1, 1)), (2, encode_global_msg_id(2, 2))]
            )
            with patch(
                "core_app.infrastructure.media_metadata_adapter.telegram_comms.download_data_as_bytes",
                AsyncMock(side_effect=[b"AA", b"BB"]),
            ):
                assert await svc.download_full_file(cid_ok, 4, "h_ok") == b"AABB"

            # Empty chunks -> FileNotFoundError
            ss.metadata_manager.get_file_chunks = AsyncMock(return_value=[])
            with pytest.raises(FileNotFoundError):
                await svc.download_full_file(cid_ok, 4, "h_ok")

        # Disk cache hit populates memory LRU
        svc.clear_memory_caches()
        pc.get.return_value = {"data": b"DISK_IMG"}
        assert await svc.get_preview_bytes(mid_ok) == b"DISK_IMG"

        # Cache invalidation & idle eviction
        await svc.invalidate_deleted_caches([{"file_id": cid_ok, "orphan": True}, {"file_id": cid_fb, "orphan": False}])
        pc.delete_many.assert_called_once_with([cid_ok])
        tm.delete_thumbnails.assert_called_once_with([cid_ok])
        buf.invalidate_file.assert_called_once_with(cid_ok)
        svc.evict_idle_memory_caches(0.0)
        svc.clear_memory_caches()


class TestVideoPreviewBytesAndRefresh:
    @pytest.mark.asyncio
    async def test_get_video_preview_bytes_missing_legacy_cache_and_download(self, in_memory_db):
        main_db = in_memory_db["main_db"]
        _seed_file_row(main_db, name="legacy_no_preview.mp4", size=5000, file_hash="h_legacy")
        _, content_id, map_id = _seed_file_row(
            main_db,
            name="clip.mp4",
            size=5000,
            file_hash="h_clip",
            preview_msg_id=encode_global_msg_id(1, 55),
            preview_hash="ph_clip",
        )

        ss = SharedState()
        ss.group_id = -100111
        ss.group_id_map = {1: -100111}
        pc = MagicMock()
        pc.get.return_value = None
        svc = PreviewService(ss, MagicMock(), preview_cache=pc)

        # Missing map_id and legacy rows without preview metadata never download or touch cache.
        with (
            patch(
                "core_app.infrastructure.media_metadata_adapter.utils.ensure_client_connected",
                AsyncMock(),
            ) as mock_ensure,
            patch(
                "core_app.infrastructure.media_metadata_adapter.telegram_comms.download_data_as_bytes",
                AsyncMock(),
            ) as mock_dl,
        ):
            assert await svc.get_video_preview_bytes(999999) is None
            legacy_mid = int(
                main_db.locked_connection()
                .__enter__()
                .execute("SELECT id FROM file_folder_map WHERE name = 'legacy_no_preview.mp4'")
                .fetchone()[0]
            )
            assert await svc.get_video_preview_bytes(legacy_mid) is None
            mock_ensure.assert_not_awaited()
            mock_dl.assert_not_awaited()
            pc.get.assert_not_called()

        # Tier-2 cache hit returns cached bytes and skips Telegram entirely.
        pc.reset_mock()
        cached_webp = b"RIFF\x0c\x00\x00\x00WEBPCACHED"
        pc.get.return_value = {"data": cached_webp}
        with patch(
            "core_app.infrastructure.media_metadata_adapter.utils.ensure_client_connected",
            AsyncMock(),
        ) as mock_ensure:
            assert await svc.get_video_preview_bytes(map_id) == cached_webp
            mock_ensure.assert_not_awaited()
        pc.get.assert_called_once_with(content_id, "h_clip", ("video_preview",))
        pc.put.assert_not_called()

        # Cache miss downloads the stored preview WebP message, tracks in-flight download, caches result.
        pc.reset_mock()
        pc.get.return_value = None
        fake_client = MagicMock()
        fake_client.is_connected.return_value = True
        snapshots = []
        downloaded_webp = b"RIFF\x0c\x00\x00\x00WEBPDATA"

        async def _fake_download(client, group_id, ids, file_hash):
            snapshots.append((group_id, list(ids), file_hash, content_id in svc._active_video_preview_downloads))
            return downloaded_webp

        with (
            patch(
                "core_app.infrastructure.media_metadata_adapter.utils.ensure_client_connected",
                AsyncMock(return_value=fake_client),
            ),
            patch(
                "core_app.infrastructure.media_metadata_adapter.telegram_comms.download_data_as_bytes",
                side_effect=_fake_download,
            ) as mock_dl,
        ):
            result = await svc.get_video_preview_bytes(map_id)
        assert result == downloaded_webp
        assert snapshots == [(-100111, [55], "ph_clip", True)]
        mock_dl.assert_awaited_once()
        pc.put.assert_called_once_with(
            content_id, downloaded_webp, "video_preview", "h_clip", len(downloaded_webp), None, False
        )
        assert content_id not in svc._active_video_preview_downloads

        # Disconnected client and empty download return None without caching.
        pc.reset_mock()
        pc.put.reset_mock()
        with patch(
            "core_app.infrastructure.media_metadata_adapter.utils.ensure_client_connected",
            AsyncMock(return_value=None),
        ):
            assert await svc.get_video_preview_bytes(map_id) is None
            assert content_id not in svc._active_video_preview_downloads
        pc.put.assert_not_called()

        with (
            patch(
                "core_app.infrastructure.media_metadata_adapter.utils.ensure_client_connected",
                AsyncMock(return_value=fake_client),
            ),
            patch(
                "core_app.infrastructure.media_metadata_adapter.telegram_comms.download_data_as_bytes",
                AsyncMock(return_value=None),
            ),
        ):
            assert await svc.get_video_preview_bytes(map_id) is None
        pc.put.assert_not_called()
        assert content_id not in svc._active_video_preview_downloads

    @pytest.mark.asyncio
    async def test_refresh_video_thumbnail_validation_errors(self, in_memory_db):
        main_db = in_memory_db["main_db"]
        root_id, _, _ = _seed_file_row(main_db, name="root_anchor.mp4", size=100, file_hash="h_anchor")
        _seed_file_row(main_db, name="trashed.mp4", size=100, file_hash="h_trash", trashed_file=True)
        _seed_file_row(main_db, name="notes.txt", size=100, file_hash="h_txt")
        _seed_file_row(main_db, name="zero.mp4", size=0, file_hash="h_zero")
        shared_folder_id, _, _ = _seed_file_row(
            main_db, name="shared.mp4", size=100, file_hash="h_shared", folder_name="Shared Zone", parent_id=root_id
        )
        _seed_file_row(
            main_db,
            name="shared_child.mp4",
            size=100,
            file_hash="h_shared_child",
            folder_name="SharedChild",
            parent_id=shared_folder_id,
        )
        with main_db.locked_connection() as conn:
            conn.execute("UPDATE folders SET folder_type = 'shared_root' WHERE id = ?", (shared_folder_id,))
            conn.commit()
            mids = {row["name"]: int(row["id"]) for row in conn.execute("SELECT m.id, m.name FROM file_folder_map m")}

        ss = SharedState()
        ss.group_id = -100111
        ss.group_id_map = {1: -100111}
        ss.metadata_manager = MagicMock()
        ss.metadata_manager.update_folder_thumbnails = AsyncMock()
        tm = MagicMock()
        svc = PreviewService(ss, tm)

        with (
            patch(
                "core_app.application.file_system.preview_service.VideoThumbnailGenerator.generate_at_ratio"
            ) as mock_gen,
            patch(
                "core_app.infrastructure.media_metadata_adapter.utils.ensure_client_connected",
                AsyncMock(),
            ) as mock_ensure,
        ):
            assert await svc.refresh_video_thumbnail(999999, "http://stream") == {
                "success": False,
                "error_code": ErrorCode.PATH_NOT_FOUND,
            }
            assert await svc.refresh_video_thumbnail(mids["trashed.mp4"], "http://stream") == {
                "success": False,
                "error_code": ErrorCode.PATH_NOT_FOUND,
            }
            for invalid_name in ("notes.txt", "zero.mp4", "shared.mp4", "shared_child.mp4"):
                res = await svc.refresh_video_thumbnail(mids[invalid_name], "http://stream")
                assert res == {"success": False, "error_code": ErrorCode.INVALID_OPERATION}, invalid_name
            mock_gen.assert_not_called()
            mock_ensure.assert_not_awaited()
            tm.save_thumbnails.assert_not_called()

    @pytest.mark.asyncio
    async def test_refresh_video_thumbnail_random_ratio_local_save_cloud_sync_and_cancel(self, in_memory_db):
        main_db = in_memory_db["main_db"]
        folder_id, content_id, map_id = _seed_file_row(
            main_db, name="clip.mp4", size=5000, file_hash="h_clip", has_thumb=0
        )
        stream_url = "http://127.0.0.1:9000/stream/1?token=t"
        ss = SharedState()
        ss.api_id = 1
        ss.group_id = -100111
        ss.group_id_map = {1: -100111}
        tm = MagicMock()
        mm = MagicMock()
        mm.update_folder_thumbnails = AsyncMock(return_value=True)
        ss.metadata_manager = mm
        svc = PreviewService(ss, tm)
        client = MagicMock()
        client.is_connected.return_value = True

        def _has_thumb() -> int:
            with main_db.locked_connection() as conn:
                return int(conn.execute("SELECT has_thumb FROM files WHERE id = ?", (content_id,)).fetchone()[0])

        # Missing metadata_manager -> INTERNAL_ERROR before capture or local write.
        ss.metadata_manager = None
        with (
            patch(
                "core_app.infrastructure.media_metadata_adapter.utils.ensure_client_connected",
                AsyncMock(return_value=client),
            ) as mock_ensure,
            patch(
                "core_app.application.file_system.preview_service.VideoThumbnailGenerator.generate_at_ratio"
            ) as mock_gen,
        ):
            res = await svc.refresh_video_thumbnail(map_id, stream_url)
        assert res == {"success": False, "error_code": ErrorCode.INTERNAL_ERROR}
        mock_ensure.assert_not_awaited()
        mock_gen.assert_not_called()
        tm.save_thumbnails.assert_not_called()
        assert _has_thumb() == 0
        ss.metadata_manager = mm

        # Offline check happens before capture and local writes.
        with (
            patch(
                "core_app.infrastructure.media_metadata_adapter.utils.ensure_client_connected",
                AsyncMock(return_value=None),
            ) as mock_ensure,
            patch(
                "core_app.application.file_system.preview_service.VideoThumbnailGenerator.generate_at_ratio"
            ) as mock_gen,
        ):
            res = await svc.refresh_video_thumbnail(map_id, stream_url)
        assert res == {"success": False, "error_code": ErrorCode.CLIENT_NOT_CONNECTED}
        mock_ensure.assert_awaited_once_with(ss)
        mock_gen.assert_not_called()
        tm.save_thumbnails.assert_not_called()
        mm.update_folder_thumbnails.assert_not_awaited()
        assert _has_thumb() == 0

        # Capture failure -> TASK_FAILED.
        with (
            patch("core_app.application.file_system.preview_service.random.uniform", return_value=0.6) as mock_uniform,
            patch(
                "core_app.infrastructure.media_metadata_adapter.utils.ensure_client_connected",
                AsyncMock(return_value=client),
            ),
            patch(
                "core_app.application.file_system.preview_service.VideoThumbnailGenerator.generate_at_ratio",
                return_value=None,
            ) as mock_gen,
        ):
            res = await svc.refresh_video_thumbnail(map_id, stream_url)
        assert res == {"success": False, "error_code": ErrorCode.TASK_FAILED}
        mock_uniform.assert_called_once_with(0.15, 0.85)
        mock_gen.assert_called_once_with(stream_url, 0.6)
        tm.save_thumbnails.assert_not_called()
        assert _has_thumb() == 0

        # Cloud sync returning False rolls back the previous local thumbnail bytes.
        tm.reset_mock()
        tm.get_thumbnail_bytes.return_value = b"prev_thumb_bytes"
        mm.update_folder_thumbnails = AsyncMock(return_value=False)
        thumb_rollback = b"thumb_sync_false"
        with (
            patch("core_app.application.file_system.preview_service.random.uniform", return_value=0.42),
            patch(
                "core_app.infrastructure.media_metadata_adapter.utils.ensure_client_connected",
                AsyncMock(return_value=client),
            ),
            patch(
                "core_app.application.file_system.preview_service.VideoThumbnailGenerator.generate_at_ratio",
                return_value=thumb_rollback,
            ) as mock_gen,
        ):
            res = await svc.refresh_video_thumbnail(map_id, stream_url)
        assert res == {"success": False, "error_code": ErrorCode.CONNECTION_FAILED}
        mock_gen.assert_called_once_with(stream_url, 0.42)
        tm.get_thumbnail_bytes.assert_called_once_with(content_id)
        assert tm.save_thumbnails.call_args_list == [
            call({content_id: thumb_rollback}),
            call({content_id: b"prev_thumb_bytes"}),
        ]
        tm.delete_thumbnails.assert_not_called()
        mm.update_folder_thumbnails.assert_awaited_once_with(
            client,
            -100111,
            folder_id,
            {content_id: thumb_rollback},
            tm,
            updated_file_ids=[content_id],
        )
        assert _has_thumb() == 0

        # Cloud sync exception with no previous local thumbnail rolls back by deleting the row.
        tm.reset_mock()
        tm.get_thumbnail_bytes.return_value = None
        mm.update_folder_thumbnails = AsyncMock(side_effect=RuntimeError("cloud down"))
        thumb_cloud_fail = b"thumb_cloud_fail"
        with (
            patch(
                "core_app.infrastructure.media_metadata_adapter.utils.ensure_client_connected",
                AsyncMock(return_value=client),
            ),
            patch(
                "core_app.application.file_system.preview_service.VideoThumbnailGenerator.generate_at_ratio",
                return_value=thumb_cloud_fail,
            ),
        ):
            res = await svc.refresh_video_thumbnail(map_id, stream_url)
        assert res == {"success": False, "error_code": ErrorCode.CONNECTION_FAILED}
        assert tm.save_thumbnails.call_args_list == [call({content_id: thumb_cloud_fail})]
        tm.delete_thumbnails.assert_called_once_with([content_id])
        assert _has_thumb() == 0

        # Cancellation during cloud upload restores the previous thumbnail and re-raises.
        tm.reset_mock()
        tm.get_thumbnail_bytes.return_value = b"prev_cancel_bytes"
        mm.update_folder_thumbnails = AsyncMock(side_effect=asyncio.CancelledError())
        thumb_cancel = b"thumb_cancel"
        with (
            patch(
                "core_app.infrastructure.media_metadata_adapter.utils.ensure_client_connected",
                AsyncMock(return_value=client),
            ),
            patch(
                "core_app.application.file_system.preview_service.VideoThumbnailGenerator.generate_at_ratio",
                return_value=thumb_cancel,
            ),
        ):
            with pytest.raises(asyncio.CancelledError):
                await svc.refresh_video_thumbnail(map_id, stream_url)
        assert tm.save_thumbnails.call_args_list == [
            call({content_id: thumb_cancel}),
            call({content_id: b"prev_cancel_bytes"}),
        ]
        tm.delete_thumbnails.assert_not_called()
        assert _has_thumb() == 0

        # Success uses thumb_src_folder_id when present, marks has_thumb=1, and skips rollback.
        src_folder_id, _, _ = _seed_file_row(
            main_db,
            name="src_folder_anchor.png",
            size=100,
            file_hash="h_src",
            folder_name="SrcFolder",
            parent_id=folder_id,
        )
        with main_db.batch_write():
            with main_db.transaction() as conn:
                conn.execute("UPDATE files SET thumb_src_folder_id = ? WHERE id = ?", (src_folder_id, content_id))
        mm.update_folder_thumbnails = AsyncMock(return_value=True)
        tm.reset_mock()
        tm.get_thumbnail_bytes.return_value = b"prev_ok_bytes"
        thumb_ok = b"thumb_ok"
        with (
            patch("core_app.application.file_system.preview_service.random.uniform", return_value=0.37) as mock_uniform,
            patch(
                "core_app.infrastructure.media_metadata_adapter.utils.ensure_client_connected",
                AsyncMock(return_value=client),
            ),
            patch(
                "core_app.application.file_system.preview_service.VideoThumbnailGenerator.generate_at_ratio",
                return_value=thumb_ok,
            ) as mock_gen,
        ):
            res = await svc.refresh_video_thumbnail(map_id, stream_url)
        assert res["success"] is True
        assert res["map_id"] == map_id
        assert res["content_id"] == content_id
        assert isinstance(res["version"], int)
        mock_uniform.assert_called_once_with(0.15, 0.85)
        mock_gen.assert_called_once_with(stream_url, 0.37)
        assert tm.save_thumbnails.call_args_list == [call({content_id: thumb_ok})]
        tm.delete_thumbnails.assert_not_called()
        mm.update_folder_thumbnails.assert_awaited_once_with(
            client,
            -100111,
            src_folder_id,
            {content_id: thumb_ok},
            tm,
            updated_file_ids=[content_id],
        )
        assert _has_thumb() == 1

        # Unexpected exception -> TASK_FAILED; cancellation propagates.
        with (
            patch(
                "core_app.infrastructure.media_metadata_adapter.utils.ensure_client_connected",
                AsyncMock(return_value=client),
            ),
            patch(
                "core_app.application.file_system.preview_service.VideoThumbnailGenerator.generate_at_ratio",
                side_effect=RuntimeError("boom"),
            ),
        ):
            assert await svc.refresh_video_thumbnail(map_id, stream_url) == {
                "success": False,
                "error_code": ErrorCode.TASK_FAILED,
            }
        with (
            patch(
                "core_app.infrastructure.media_metadata_adapter.utils.ensure_client_connected",
                AsyncMock(return_value=client),
            ),
            patch(
                "core_app.application.file_system.preview_service.VideoThumbnailGenerator.generate_at_ratio",
                side_effect=asyncio.CancelledError(),
            ),
        ):
            with pytest.raises(asyncio.CancelledError):
                await svc.refresh_video_thumbnail(map_id, stream_url)

    @pytest.mark.asyncio
    async def test_prepare_and_get_thumbnails_redownload_when_cloud_version_changes(self, in_memory_db, tmp_path):
        main_db = in_memory_db["main_db"]
        folder_id, content_id, map_id = _seed_file_row(main_db, name="stale.mp4", has_thumb=1)

        def _build_package(blob: bytes, name: str) -> bytes:
            pkg_mgr = ThumbnailManager(db_path=str(tmp_path / f"{name}.db"))
            try:
                pkg_mgr.save_thumbnails({content_id: blob})
                pkg = pkg_mgr.build_package_bytes([content_id])
                assert pkg is not None
                return pkg
            finally:
                pkg_mgr.close()

        tm = ThumbnailManager(db_path=str(tmp_path / "local_thumbs.db"))
        try:
            tm.save_thumbnails({content_id: b"old_thumb_bytes"})

            ss = SharedState()
            ss.group_id = -100111
            ss.group_id_map = {1: -100111}
            svc = PreviewService(ss, tm, preview_cache=MagicMock())
            client = MagicMock()

            first_msg_id = encode_global_msg_id(1, 300)
            with main_db.locked_connection() as conn:
                conn.execute(
                    "UPDATE folders SET thumbs_db_msg_id = ?, thumbs_db_hash = ? WHERE id = ?",
                    (first_msg_id, "hash_300", folder_id),
                )
                conn.commit()

            first_pkg = _build_package(b"first_new_thumb", "pkg300")
            with (
                patch(
                    "core_app.infrastructure.media_metadata_adapter.utils.ensure_client_connected",
                    AsyncMock(return_value=client),
                ),
                patch(
                    "core_app.infrastructure.media_metadata_adapter.telegram_comms.download_data_as_bytes",
                    AsyncMock(return_value=first_pkg),
                ) as mock_download,
            ):
                assert await svc.prepare_folder_thumbnail_map_ids(folder_id) == {map_id: content_id}
                assert mock_download.await_count == 1
                mock_download.assert_awaited_once_with(client, -100111, [300], "hash_300")
                assert tm.get_folder_thumbs_versions([folder_id]) == {folder_id: first_msg_id}
                assert tm.get_thumbnail_bytes(content_id) == b"first_new_thumb"

                # Local thumbnail is cached and cloud version matches -> no second download.
                assert await svc.prepare_folder_thumbnail_map_ids(folder_id) == {map_id: content_id}
                assert mock_download.await_count == 1

            second_msg_id = encode_global_msg_id(1, 400)
            with main_db.locked_connection() as conn:
                conn.execute(
                    "UPDATE folders SET thumbs_db_msg_id = ?, thumbs_db_hash = ? WHERE id = ?",
                    (second_msg_id, "hash_400", folder_id),
                )
                conn.commit()
            second_pkg = _build_package(b"second_new_thumb", "pkg400")
            with (
                patch(
                    "core_app.infrastructure.media_metadata_adapter.utils.ensure_client_connected",
                    AsyncMock(return_value=client),
                ),
                patch(
                    "core_app.infrastructure.media_metadata_adapter.telegram_comms.download_data_as_bytes",
                    AsyncMock(return_value=second_pkg),
                ) as mock_download,
            ):
                res = await svc.get_thumbnails(folder_id)
                assert res == {
                    "success": True,
                    "thumbnails": {str(map_id): base64.b64encode(b"second_new_thumb").decode("utf-8")},
                }
                assert mock_download.await_count == 1
                assert tm.get_folder_thumbs_versions([folder_id]) == {folder_id: second_msg_id}
                assert tm.get_thumbnail_bytes(content_id) == b"second_new_thumb"

                res_again = await svc.get_thumbnails(folder_id)
                assert res_again == res
                assert mock_download.await_count == 1

            # Failed download leaves the version marker untouched and keeps serving local bytes.
            failed_msg_id = encode_global_msg_id(1, 500)
            with main_db.locked_connection() as conn:
                conn.execute(
                    "UPDATE folders SET thumbs_db_msg_id = ?, thumbs_db_hash = ? WHERE id = ?",
                    (failed_msg_id, "hash_500", folder_id),
                )
                conn.commit()
            with (
                patch(
                    "core_app.infrastructure.media_metadata_adapter.utils.ensure_client_connected",
                    AsyncMock(return_value=client),
                ),
                patch(
                    "core_app.infrastructure.media_metadata_adapter.telegram_comms.download_data_as_bytes",
                    AsyncMock(return_value=None),
                ) as mock_download,
            ):
                res_failed = await svc.get_thumbnails(folder_id)
                assert mock_download.await_count == 1
                assert res_failed == {
                    "success": True,
                    "thumbnails": {str(map_id): base64.b64encode(b"second_new_thumb").decode("utf-8")},
                }
                assert tm.get_folder_thumbs_versions([folder_id]) == {folder_id: second_msg_id}
                assert tm.get_thumbnail_bytes(content_id) == b"second_new_thumb"
        finally:
            tm.close()


class TestVideoPreviewRoute:
    @pytest.mark.asyncio
    async def test_video_streamer_preview_video_route_and_url(self):
        from aiohttp.test_utils import make_mocked_request
        from core_app.application.preview.video.player import VideoStreamer

        streamer = VideoStreamer(MagicMock(), db_handler=MagicMock())
        streamer.session_token = "tok_ok"
        webp_bytes = b"RIFF\x10\x00\x00\x00WEBP"

        bad_req = make_mocked_request("GET", "/preview/video/1?token=wrong", match_info={"map_id": "1"})
        assert (await streamer.handle_preview_video(bad_req)).status == 403

        ok_req = make_mocked_request("GET", "/preview/video/1?token=tok_ok", match_info={"map_id": "1"})
        assert (await streamer.handle_preview_video(ok_req)).status == 503

        get_video_preview_bytes = AsyncMock(return_value=webp_bytes)
        streamer._file_service = SimpleNamespace(
            preview_service=SimpleNamespace(get_video_preview_bytes=get_video_preview_bytes)
        )
        resp = await streamer.handle_preview_video(ok_req)
        assert resp.status == 200
        assert resp.headers["Content-Type"] == "image/webp"
        assert resp.headers["Cache-Control"] == "private, max-age=86400"
        assert resp.headers["Access-Control-Allow-Origin"] == "*"
        assert resp.body == webp_bytes
        get_video_preview_bytes.assert_awaited_once_with(1)

        get_video_preview_bytes.return_value = None
        assert (await streamer.handle_preview_video(ok_req)).status == 404
        bad_id_req = make_mocked_request("GET", "/preview/video/abc?token=tok_ok", match_info={"map_id": "abc"})
        assert (await streamer.handle_preview_video(bad_id_req)).status == 404

        streamer.port = None
        assert streamer.get_video_preview_url(1) == ""
        streamer.port = 54321
        assert streamer.get_video_preview_url(7) == "http://127.0.0.1:54321/preview/video/7?token=tok_ok"


@pytest.mark.asyncio
async def test_preview_service_uses_injected_metadata_port_only():
    fake_port = MagicMock()
    fake_port.get_active_file_info.return_value = {
        "content_id": 77,
        "size": 123,
        "file_hash": "h77",
        "name": "doc.txt",
        "forward_key": None,
    }
    fake_port.get_file_forward_key.return_value = None
    fake_port.ensure_client_connected = AsyncMock(return_value=MagicMock())
    fake_port.download_data_as_bytes = AsyncMock(return_value=b"hello-port")

    state = SharedState()
    state.metadata_manager = MagicMock()
    state.metadata_manager.get_file_chunks = AsyncMock(return_value=[(1, encode_global_msg_id(1, 55), "ch")])
    state.get_telegram_group_id = lambda _idx: -100999

    svc = PreviewService(state, MagicMock(), preview_cache=None, metadata_port=fake_port)
    info = await svc.get_file_info(9)
    assert info["content_id"] == 77
    data = await svc.download_full_file(77, 123, "h77")
    assert data == b"hello-port"
    fake_port.get_active_file_info.assert_called_once_with(9)
    fake_port.download_data_as_bytes.assert_awaited_once()
