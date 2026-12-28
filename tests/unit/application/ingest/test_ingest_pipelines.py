"""Phase 3 tests: IngestUrlRouter, EphemeralCookieFile, YtDlpManager, Strategy 1-3 pipelines, and VLC track menus."""

import asyncio
import hashlib
import io
import json
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
from aiohttp import web
from PIL import Image
import pytest

from core_app.application.ingest import (
    EphemeralCookieFile,
    IngestService,
    IngestUrlRouter,
    SniffWorker,
    StreamIngestPipeline,
    YtDlpIngestPipeline,
    YtDlpManager,
    sweep_stale_cookie_files,
)
from core_app.application.transfer.strategies.upload_strategy import UploadStrategy
from core_app.core.errors import ErrorCode
from core_app.core.settings_manager import SettingsManager
from core_app.core.shared_state import SharedState
from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository
from core_app.infrastructure.database.transfer_db.queue_repository import QueueRepository
from core_app.infrastructure.local_fs import file_processor as fp


def _make_jpeg_bytes(width: int = 120, height: int = 80) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color=(37, 99, 235)).save(buf, format="JPEG")
    return buf.getvalue()


class TestUrlRouterAndEphemeralCookies:
    def test_url_router_classification_performance_and_batch(self):
        t0 = time.perf_counter()
        res_search = IngestUrlRouter.classify("python asyncio tutorial")
        res_tg = IngestUrlRouter.classify("https://t.me/c/123456/78")
        res_yt = IngestUrlRouter.classify("https://www.youtube.com/watch?v=abc123&utm_source=x&si=foo")
        res_shorts = IngestUrlRouter.classify("https://www.youtube.com/shorts/nXflhOaqEps")
        res_yt_home = IngestUrlRouter.classify("https://www.youtube.com/")
        res_direct = IngestUrlRouter.classify("https://cdn.example.com/movie.mp4?token=1")
        res_web = IngestUrlRouter.classify("https://example.com/members/course")
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

        assert elapsed_ms < 50.0
        assert res_search["route"] == "search"
        assert res_tg["route"] == "telegram"
        assert res_tg["tg_target"]["chat_id"] == -100123456
        assert res_yt["route"] == "direct_ingest"
        assert res_shorts["route"] == "direct_ingest"
        assert res_yt_home["route"] == "web_browse"
        assert IngestUrlRouter.is_playable_platform_page("https://youtu.be/abc12345") is True
        assert IngestUrlRouter.is_playable_platform_page("https://www.bilibili.com/video/BV1xx411c7mD") is True
        assert IngestUrlRouter.is_playable_platform_page("https://www.youtube.com/") is False
        assert "utm_source" not in res_yt["normalized_url"]
        assert "si=" not in res_yt["normalized_url"]
        assert "v=abc123" in res_yt["normalized_url"]
        assert res_direct["route"] == "direct_ingest"
        assert res_direct["is_direct_file"] is True
        assert res_web["route"] == "web_browse"

        batch = IngestUrlRouter.parse_batch_urls(
            "https://example.com/1.mp4\n\nnot a url\nhttps://example.com/1.mp4\nhttps://youtu.be/xyz"
        )
        assert batch == ["https://example.com/1.mp4", "https://youtu.be/xyz"]

    def test_ephemeral_cookie_file_zero_overwrites_and_sweeps_stale(self, tmp_path):
        cookies = [
            {
                "domain": ".example.com",
                "path": "/",
                "secure": True,
                "expiry": 1999999999,
                "name": "session_id",
                "value": "secret_val\nINJECTED",
                "http_only": True,
            }
        ]
        with EphemeralCookieFile(cookies, staging_dir=tmp_path) as ctx:
            assert ctx.cookie_path is not None and ctx.cookie_path.is_file()
            assert ctx.config_path is not None and ctx.config_path.is_file()
            cookie_text = ctx.cookie_path.read_text(encoding="utf-8")
            assert "#HttpOnly_.example.com" in cookie_text
            assert "INJECTED" in cookie_text
            # Ensure injected newline did not spawn a raw extra cookie line
            data_lines = [
                ln
                for ln in cookie_text.splitlines()
                if ln and not ln.startswith("# ") and not ln.startswith("# Netscape")
            ]
            assert len(data_lines) == 1
            cfg_text = ctx.config_path.read_text(encoding="utf-8")
            assert "--cookies" in cfg_text
            saved_cookie_path = ctx.cookie_path
            saved_cfg_path = ctx.config_path

        assert not saved_cookie_path.exists()
        assert not saved_cfg_path.exists()

        # Stale sweep removes leftover files
        stale1 = tmp_path / "cookies_old.txt"
        stale2 = tmp_path / "ytdlp_cfg_old.conf"
        stale1.write_text("stale", encoding="utf-8")
        stale2.write_text("stale", encoding="utf-8")
        assert sweep_stale_cookie_files(tmp_path) == 2
        assert not stale1.exists()
        assert not stale2.exists()


class TestYtDlpManagerAndStrategy1:
    @pytest.mark.asyncio
    async def test_ytdlp_manager_versioned_update_throttle_and_cleanup(self, tmp_path):
        binary_payload = b"MZ_FAKE_YTDLP_BINARY_V1"
        sha = hashlib.sha256(binary_payload).hexdigest()
        sums_body = f"{sha}  yt-dlp.exe\n"

        async def _sums(_r):
            return web.Response(text=sums_body)

        async def _bin(_r):
            return web.Response(body=binary_payload)

        app = web.Application()
        app.router.add_get("/SHA2-256SUMS", _sums)
        app.router.add_get("/yt-dlp.exe", _bin)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]

        try:
            mgr = YtDlpManager(vendor_dir=tmp_path)
            # Create stale version dir first
            stale_dir = mgr.versions_dir / "2025.01.01"
            stale_dir.mkdir(parents=True)
            (stale_dir / "yt-dlp.exe").write_bytes(b"old")

            # Untrusted host rejected
            bad = await mgr.install_or_update_ytdlp(
                "2026.12.14",
                "https://evil.example.com/yt-dlp.exe",
                "https://evil.example.com/SHA2-256SUMS",
            )
            assert bad["success"] is False

            res = await mgr.install_or_update_ytdlp(
                "2026.12.14",
                f"http://127.0.0.1:{port}/yt-dlp.exe",
                f"http://127.0.0.1:{port}/SHA2-256SUMS",
            )
            assert res["success"] is True
            assert mgr.get_active_version() == "2026.12.14"
            assert Path(mgr.get_ytdlp_path()).read_bytes() == binary_payload
            assert mgr.should_check_for_update() is False
            assert mgr.cleanup_unused_versions() == 1
            assert not stale_dir.exists()
        finally:
            await runner.cleanup()

    @pytest.mark.asyncio
    async def test_ytdlp_manager_github_update_deno_and_forced_ingest_ensure(self, in_memory_db, tmp_path, monkeypatch):
        import zipfile
        from core_app.application.system.vendor_manager import VendorComponentManager

        ytdlp_bytes = b"MZ_YTDLP_LATEST_V2"
        ytdlp_sha = hashlib.sha256(ytdlp_bytes).hexdigest()
        deno_buf = io.BytesIO()
        with zipfile.ZipFile(deno_buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("deno.exe", b"MZ_DENO_V2")
        deno_zip = deno_buf.getvalue()
        deno_sha = hashlib.sha256(deno_zip).hexdigest()

        ff_buf = io.BytesIO()
        with zipfile.ZipFile(ff_buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("ffmpeg.exe", b"MZ_FFMPEG")
            zf.writestr("ffprobe.exe", b"MZ_FFPROBE")
        ff_zip = ff_buf.getvalue()
        ff_sha = hashlib.sha256(ff_zip).hexdigest()

        app = web.Application()
        port_holder = [0]

        def base():
            return f"http://127.0.0.1:{port_holder[0]}"

        async def _ytdlp_latest(_r):
            return web.Response(
                text=json.dumps(
                    {
                        "tag_name": "2026.12.15",
                        "assets": [
                            {"name": "yt-dlp.exe", "browser_download_url": f"{base()}/ytdlp/yt-dlp.exe"},
                            {"name": "SHA2-256SUMS", "browser_download_url": f"{base()}/ytdlp/SHA2-256SUMS"},
                        ],
                    }
                )
            )

        async def _ytdlp_sums(_r):
            return web.Response(text=f"{ytdlp_sha}  yt-dlp.exe\n")

        async def _ytdlp_bin(_r):
            return web.Response(body=ytdlp_bytes)

        async def _deno_latest(_r):
            return web.Response(
                text=json.dumps(
                    {
                        "tag_name": "v2.3.1",
                        "assets": [
                            {
                                "name": "deno-x86_64-pc-windows-msvc.zip",
                                "browser_download_url": f"{base()}/deno/deno-x86_64-pc-windows-msvc.zip",
                            },
                            {
                                "name": "deno-x86_64-pc-windows-msvc.zip.sha256sum",
                                "browser_download_url": f"{base()}/deno/deno-x86_64-pc-windows-msvc.zip.sha256sum",
                            },
                        ],
                    }
                )
            )

        async def _deno_sums(_r):
            return web.Response(text=f"{deno_sha}  deno-x86_64-pc-windows-msvc.zip\n")

        async def _deno_bin(_r):
            return web.Response(body=deno_zip)

        async def _ffmpeg_bin(_r):
            return web.Response(body=ff_zip)

        app.router.add_get("/ytdlp/latest", _ytdlp_latest)
        app.router.add_get("/ytdlp/SHA2-256SUMS", _ytdlp_sums)
        app.router.add_get("/ytdlp/yt-dlp.exe", _ytdlp_bin)
        app.router.add_get("/deno/latest", _deno_latest)
        app.router.add_get("/deno/deno-x86_64-pc-windows-msvc.zip.sha256sum", _deno_sums)
        app.router.add_get("/deno/deno-x86_64-pc-windows-msvc.zip", _deno_bin)
        app.router.add_get("/vendor/ffmpeg.zip", _ffmpeg_bin)

        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port_holder[0] = site._server.sockets[0].getsockname()[1]

        try:
            monkeypatch.setenv("TDRIVE_YTDLP_API_URL", f"{base()}/ytdlp/latest")
            monkeypatch.setenv("TDRIVE_DENO_API_URL", f"{base()}/deno/latest")
            monkeypatch.setenv("TDRIVE_VENDOR_BASE_URL", f"{base()}/vendor")

            vendor_dir = tmp_path / "vendor"
            vm = VendorComponentManager(vendor_dir=vendor_dir)
            from core_app.core import app_info

            orig_ff_spec = dict(app_info.VENDOR_COMPONENTS["ffmpeg"])
            monkeypatch.setitem(
                app_info.VENDOR_COMPONENTS,
                "ffmpeg",
                {**orig_ff_spec, "sha256": ff_sha, "approx_size_bytes": len(ff_zip)},
            )

            settings = SettingsManager(settings_dir=str(tmp_path / "cfg"))
            svc = IngestService(
                shared_state=SharedState(),
                main_db=in_memory_db.main_db,
                forward_db=MagicMock(),
                transfer_db=in_memory_db.transfer_db,
                transfer_service=None,
                vendor_manager=vm,
                metadata_manager=None,
                settings_manager=settings,
            )
            svc.ytdlp_manager = YtDlpManager(vendor_dir=vendor_dir)
            svc.ytdlp_pipeline.ytdlp_manager = svc.ytdlp_manager

            # System PATH must NEVER be used as fallback when managed ffmpeg is missing
            with patch("shutil.which", return_value="C:\\system\\ffmpeg.exe"):
                assert svc.ytdlp_pipeline.get_ffmpeg_exe() is None

            # Before parse_url: neither yt-dlp nor ffmpeg exists; parse_url forces both to download!
            async def _fake_parse_meta(url, **_kw):
                return {"success": True, "title": "Auto Fetched", "formats": [], "entries": []}

            svc.ytdlp_pipeline.parse_metadata = _fake_parse_meta
            parsed = await svc.parse_url("https://www.youtube.com/watch?v=demo1234")
            assert parsed["success"] is True
            assert svc.ytdlp_manager.is_ready() is True
            assert Path(svc.ytdlp_manager.get_ytdlp_path()).read_bytes() == ytdlp_bytes
            assert Path(svc.ytdlp_manager.get_deno_path()).read_bytes() == b"MZ_DENO_V2"
            assert vm.is_installed("ffmpeg") is True
            assert Path(svc.ytdlp_pipeline.get_ffmpeg_exe()).read_bytes() == b"MZ_FFMPEG"

            # Calling update_ytdlp again skips redundant download cleanly
            again = await svc.ytdlp_manager.update_ytdlp(force=False)
            assert again["success"] is True
            assert again["up_to_date"] is True
        finally:
            await runner.cleanup()

    @pytest.mark.asyncio
    async def test_ytdlp_pipeline_container_precheck_fake_exec_and_external_thumb(self, tmp_path):
        mgr = YtDlpManager(vendor_dir=tmp_path)
        ver_dir = mgr.versions_dir / "2026.12.14"
        ver_dir.mkdir(parents=True)
        deno_dir = mgr.base_dir / "deno"
        deno_dir.mkdir(parents=True)
        (deno_dir / "deno.exe").write_bytes(b"fake")

        # Fake yt-dlp python script invoked via .bat shim
        fake_ytdlp_py = tmp_path / "fake_ytdlp.py"
        fake_ytdlp_py.write_text(
            "import json, pathlib, sys\n"
            "args = sys.argv[1:]\n"
            "if '--dump-single-json' in args:\n"
            "    print(json.dumps({'title': 'Demo Video', 'webpage_url': 'https://youtube.com/watch?v=1', 'duration': 42, 'filesize': 1024, 'formats': [{'format_id': '137', 'ext': 'mp4', 'height': 1080, 'vcodec': 'avc1', 'acodec': 'mp4a', 'filesize': 1024}]}))\n"
            "    sys.exit(0)\n"
            "if '-o' in args:\n"
            "    out_tpl = args[args.index('-o') + 1]\n"
            "    out_file = pathlib.Path(out_tpl.replace('%(title).120B', 'Demo').replace('%(ext)s', 'mp4'))\n"
            "    out_file.parent.mkdir(parents=True, exist_ok=True)\n"
            "    out_file.write_bytes(b'FAKE_MP4_STREAM')\n"
            "    sys.exit(0)\n",
            encoding="utf-8",
        )
        ytdlp_bat = ver_dir / "yt-dlp.exe"
        # Use cmd script if non-exe, or patch _run_subprocess in test for cross-safety:
        # Let's verify container selection, command construction, 2.2x disk precheck, and subprocess execution via mock
        ytdlp_bat.write_bytes(b"fake")
        mgr.set_active_version("2026.12.14")

        ffmpeg_dir = tmp_path / "ffmpeg"
        ffmpeg_dir.mkdir()
        (ffmpeg_dir / "ffmpeg.exe").write_bytes(b"fake")
        (ffmpeg_dir / "ffprobe.exe").write_bytes(b"fake")

        vendor_mgr = MagicMock()
        vendor_mgr.get_component_path = MagicMock(return_value=str(ffmpeg_dir))
        settings = SettingsManager(settings_dir=str(tmp_path / "cfg"))
        settings.set("ingestTempDir", str(tmp_path / "ingest_temp"))

        pipeline = YtDlpIngestPipeline(ytdlp_manager=mgr, vendor_manager=vendor_mgr, settings_manager=settings)

        # Container & lossless command selection
        assert pipeline.select_container("avc1.640028", "mp4a.40.2", False) == "mp4"
        assert pipeline.select_container("vp9", "opus", False) == "mkv"
        assert pipeline.select_container("avc1", "mp4a", True) == "mkv"
        cmd_mp4 = pipeline.build_ffmpeg_mux_command("ffmpeg.exe", ["in.ts"], "out.mp4", "mp4")
        assert "-c:v" in cmd_mp4 and "copy" in cmd_mp4 and "-movflags" in cmd_mp4 and "+faststart" in cmd_mp4

        # 2.2x free space precheck rejection
        with patch("shutil.disk_usage", return_value=SimpleNamespace(total=1000, used=900, free=2000)):
            ok_space, free_b, req_b = pipeline.check_free_space(1000)
            assert ok_space is False and free_b == 2000 and req_b == 2200

        # Metadata + download execution using real python script via _run_subprocess shim
        async def exec_py_shim(cmd, cwd=None):
            if Path(cmd[0]).name.startswith("yt-dlp"):
                proc = await asyncio.create_subprocess_exec(
                    sys.executable,
                    str(fake_ytdlp_py),
                    *cmd[1:],
                    cwd=str(cwd) if cwd else None,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                out_b, err_b = await proc.communicate()
                return proc.returncode, out_b.decode(), err_b.decode()
            return 0, "", ""

        pipeline._run_subprocess = exec_py_shim
        meta = await pipeline.parse_metadata(
            "https://youtube.com/watch?v=1", cookies=[{"domain": ".youtube.com", "name": "k", "value": "v"}]
        )
        assert meta["success"] is True
        assert meta["title"] == "Demo Video"

        stages = []
        dl = await pipeline.download_and_mux(
            "task_s1",
            "https://youtube.com/watch?v=1",
            estimated_bytes=1024,
            stage_callback=lambda st, msg: stages.append(st),
        )
        assert dl["success"] is True
        assert Path(dl["output_path"]).read_bytes() == b"FAKE_MP4_STREAM"
        assert "fetching" in stages
        pipeline.cleanup_task_dir("task_s1")
        assert not (tmp_path / "ingest_temp" / "task_s1").exists()

        dl_custom = await pipeline.download_and_mux(
            "task_s1_custom",
            "https://youtube.com/watch?v=1",
            estimated_bytes=1024,
            output_stem="Custom Clip",
        )
        assert dl_custom["success"] is True
        assert Path(dl_custom["output_path"]).name == "Custom Clip.mp4"
        assert Path(dl_custom["output_path"]).read_bytes() == b"FAKE_MP4_STREAM"
        pipeline.cleanup_task_dir("task_s1_custom")

        # UploadStrategy external_thumb_bytes skips VideoThumbnailGenerator
        us = UploadStrategy(MagicMock())
        ext_thumb = _make_jpeg_bytes(600, 400)
        with patch(
            "core_app.application.file_system.thumbnail.video_generator.VideoThumbnailGenerator.generate"
        ) as gen_mock:
            thumb, prev, doc_task = await us._generate_upload_previews("video.mp4", external_thumb_bytes=ext_thumb)
        gen_mock.assert_not_called()
        assert thumb is not None and thumb[:4] == b"RIFF" and thumb[8:12] == b"WEBP"
        assert prev is None and doc_task is None

        # Invalid non-empty external_thumb_bytes with external_only=True never falls back to local paths or leaks PDF tasks
        with (
            patch(
                "core_app.application.file_system.thumbnail.video_generator.VideoThumbnailGenerator.generate"
            ) as vid_gen,
            patch("core_app.application.preview.image.viewer.ImagePreviewer.generate_preview_and_thumbnail") as img_gen,
            patch.object(UploadStrategy, "_generate_pdf_preview_async", new_callable=AsyncMock) as pdf_gen,
        ):
            for fname in ("clip.mp4", "photo.jpg", "doc.pdf"):
                res_tuple = await us._generate_upload_previews(
                    fname,
                    external_thumb_bytes=b"NOT_A_VALID_IMAGE",
                    external_only=True,
                )
                assert res_tuple == (None, None, None)
        vid_gen.assert_not_called()
        img_gen.assert_not_called()
        pdf_gen.assert_not_called()


class TestStrategy2StreamIngest:
    @pytest.mark.asyncio
    async def test_stream_ingest_range_resume_etag_reset_cancel_and_dedup(self, in_memory_db):
        main_db = in_memory_db.main_db
        tdb = in_memory_db.transfer_db
        root_id = (
            main_db._get_conn()
            .execute("SELECT id FROM folders WHERE parent_id IS NULL AND name = 'TDrive'")
            .fetchone()["id"]
        )

        # 2.5 chunks (20 MB total? Use smaller fp.CHUNK_SIZE patched to 64 KB so tests run in milliseconds!)
        test_chunk_size = 64 * 1024
        payload_v1 = (b"A" * test_chunk_size) + (b"B" * test_chunk_size) + (b"C" * 10000)
        payload_v2 = (b"X" * test_chunk_size) + (b"Y" * test_chunk_size) + (b"Z" * 10000)
        server_state = {"payload": payload_v1, "etag": '"v1"', "range_seen": []}

        async def handle_file(request: web.Request):
            data = server_state["payload"]
            etag = server_state["etag"]
            if request.method == "HEAD":
                return web.Response(
                    status=200,
                    headers={"Content-Length": str(len(data)), "Accept-Ranges": "bytes", "ETag": etag},
                )
            rng = request.headers.get("Range")
            if_rng = request.headers.get("If-Range")
            if rng:
                server_state["range_seen"].append((rng, if_rng))
                if if_rng and if_rng != etag:
                    return web.Response(
                        status=200,
                        body=data,
                        headers={"Content-Length": str(len(data)), "Accept-Ranges": "bytes", "ETag": etag},
                    )
                start = int(rng.replace("bytes=", "").rstrip("-"))
                body = data[start:]
                return web.Response(
                    status=206,
                    body=body,
                    headers={
                        "Content-Range": f"bytes {start}-{len(data) - 1}/{len(data)}",
                        "Content-Length": str(len(body)),
                        "ETag": etag,
                    },
                )
            return web.Response(
                status=200,
                body=data,
                headers={"Content-Length": str(len(data)), "Accept-Ranges": "bytes", "ETag": etag},
            )

        app = web.Application()
        app.router.add_route("*", "/media.mp4", handle_file)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        url = f"http://127.0.0.1:{port}/media.mp4?utm_source=test"

        try:
            state = SharedState()
            state.api_id = 1
            state.group_id = -100111
            state.active_group_index = 1
            state.group_id_map = {1: -100111}
            state.client = MagicMock(is_connected=MagicMock(return_value=True))

            uploaded_blobs: dict[int, bytes] = {}
            next_mid = [100]

            async def fake_upload_chunk(client, target_gid, part_bytes, part_hash, progress_cb=None):
                mid = next_mid[0]
                next_mid[0] += 1
                uploaded_blobs[mid] = part_bytes
                return SimpleNamespace(id=mid)

            mm = MagicMock()
            mm.process_file_transfer = AsyncMock()
            upload_strategy = MagicMock()
            upload_strategy.delete_orphan_messages = AsyncMock(return_value=True)
            upload_strategy._generate_upload_previews = AsyncMock(return_value=(None, None, None))

            pipeline = StreamIngestPipeline(state, main_db, tdb, upload_strategy, mm)
            qrepo = QueueRepository(tdb)
            loop_thread_id = threading.get_ident()
            progress_write_threads: list[int] = []
            orig_add_progress_part = pipeline.queue_repo.add_progress_part

            def _record_progress_part(*args, **kwargs):
                progress_write_threads.append(threading.get_ident())
                return orig_add_progress_part(*args, **kwargs)

            pipeline.queue_repo.add_progress_part = _record_progress_part

            with (
                patch.object(fp, "CHUNK_SIZE", test_chunk_size),
                patch(
                    "core_app.infrastructure.telegram.telegram_comms.upload_single_chunk", side_effect=fake_upload_chunk
                ),
            ):
                # 1. Seed partial resume state: part 1 already uploaded, plus stray part 3 (non-contiguous -> cleaned!)
                qrepo.create_main_task(
                    {
                        "task_id": "stream_resume_1",
                        "type": "web_ingest",
                        "is_folder": False,
                        "status": "paused",
                        "total_size": len(payload_v1),
                        "created_at": 1.0,
                        "updated_at": 1.0,
                        "local_path": "stream://stream_resume_1",
                        "remote_id": root_id,
                    }
                )
                qrepo.create_sub_tasks_bulk(
                    [
                        {
                            "sub_task_id": "stream_resume_1",
                            "main_task_id": "stream_resume_1",
                            "status": "paused",
                            "local_path": "stream://stream_resume_1",
                            "remote_id": root_id,
                            "total_size": len(payload_v1),
                            "file_hash": "a" * 64,
                        }
                    ]
                )
                qrepo.add_progress_part("stream_resume_1", 1, (1 << 32) | 50, "h1")
                qrepo.add_progress_part("stream_resume_1", 3, (1 << 32) | 99, "h3")  # non-contiguous stray

                res = await pipeline.run_stream_ingest(
                    "stream_resume_1",
                    url,
                    root_id,
                    "media.mp4",
                    resume_state={
                        "virtual_hash": "a" * 64,
                        "resume_etag": '"v1"',
                        "resume_content_length": len(payload_v1),
                    },
                )
                assert res["success"] is True
                assert server_state["range_seen"][0] == (f"bytes={test_chunk_size}-", '"v1"')
                assert [p[0] for p in res["parts"]] == [1, 2, 3]
                assert progress_write_threads
                assert all(tid != loop_thread_id for tid in progress_write_threads)
                # Stray part 3 (mid 99) was cleaned up before resuming
                upload_strategy.delete_orphan_messages.assert_awaited()

                # Duplicate check finds ingested URL
                ingest_svc = IngestService(state, main_db, in_memory_db.forward_db, tdb, None, None, mm)
                dup = ingest_svc.check_duplicate_url(url)
                assert dup is not None and dup["file_name"] == "media.mp4"

                # 2. ETag mismatch on resume triggers orphan cleanup & clean restart from byte 0
                upload_strategy.delete_orphan_messages.reset_mock()
                server_state["payload"] = payload_v2
                server_state["etag"] = '"v2"'
                qrepo.create_main_task(
                    {
                        "task_id": "stream_etag_reset",
                        "type": "web_ingest",
                        "is_folder": False,
                        "status": "paused",
                        "total_size": len(payload_v1),
                        "created_at": 1.0,
                        "updated_at": 1.0,
                        "local_path": "stream://stream_etag_reset",
                        "remote_id": root_id,
                    }
                )
                qrepo.create_sub_tasks_bulk(
                    [
                        {
                            "sub_task_id": "stream_etag_reset",
                            "main_task_id": "stream_etag_reset",
                            "status": "paused",
                            "local_path": "stream://stream_etag_reset",
                            "remote_id": root_id,
                            "total_size": len(payload_v1),
                            "file_hash": "b" * 64,
                        }
                    ]
                )
                qrepo.add_progress_part("stream_etag_reset", 1, (1 << 32) | 51, "old1")

                res_reset = await pipeline.run_stream_ingest(
                    "stream_etag_reset",
                    url,
                    root_id,
                    "media_v2.mp4",
                    resume_state={
                        "virtual_hash": "b" * 64,
                        "resume_etag": '"v1"',
                        "resume_content_length": len(payload_v1),
                    },
                )
                assert res_reset["success"] is True
                assert res_reset["file_hash"] != "b" * 64
                upload_strategy.delete_orphan_messages.assert_awaited_with(state.client, [(1 << 32) | 51])

                # 3. Cancellation keeps uploaded chunks (pause semantics); discard_task_chunks releases them.
                upload_strategy.delete_orphan_messages.reset_mock()
                cancel_after_part_1 = [0]

                async def slow_upload(client, target_gid, part_bytes, part_hash, progress_cb=None):
                    cancel_after_part_1[0] += 1
                    if cancel_after_part_1[0] == 1:
                        return SimpleNamespace(id=777)
                    raise asyncio.CancelledError()

                with patch(
                    "core_app.infrastructure.telegram.telegram_comms.upload_single_chunk", side_effect=slow_upload
                ):
                    with pytest.raises(asyncio.CancelledError):
                        await pipeline.run_stream_ingest("stream_cancel", url, root_id, "cancel.mp4")
                upload_strategy.delete_orphan_messages.assert_not_awaited()
                assert [p[1] for p in qrepo.get_completed_parts_details("stream_cancel")] == [(1 << 32) | 777]

                await pipeline.discard_task_chunks("stream_cancel")
                upload_strategy.delete_orphan_messages.assert_awaited_with(state.client, [(1 << 32) | 777])
                assert qrepo.get_completed_parts_details("stream_cancel") == []
        finally:
            await runner.cleanup()


class TestSniffWorkerAndVlcTrackMenus:
    @pytest.mark.asyncio
    async def test_sniff_worker_filters_segments_and_detects_drm(self):
        assert SniffWorker.is_candidate_url("https://cdn.example.com/master.m3u8?token=abc") is True
        assert SniffWorker.is_candidate_url("https://cdn.example.com/seg_001.ts") is False
        assert SniffWorker.is_candidate_url("https://cdn.example.com/chunk.m4s") is False

        hls_clear = "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=800000\nlow.m3u8\n"
        hls_drm = '#EXTM3U\n#EXT-X-KEY:METHOD=SAMPLE-AES,URI="skd://key"\n'
        dash_drm = '<MPD><Period><AdaptationSet><ContentProtection schemeIdUri="urn:uuid:edef8ba9"/></AdaptationSet></Period></MPD>'

        async def _clear_m3u8(_r):
            return web.Response(text=hls_clear, content_type="application/vnd.apple.mpegurl")

        async def _drm_m3u8(_r):
            return web.Response(text=hls_drm, content_type="application/vnd.apple.mpegurl")

        async def _drm_mpd(_r):
            return web.Response(text=dash_drm, content_type="application/dash+xml")

        app = web.Application()
        app.router.add_get("/clear.m3u8", _clear_m3u8)
        app.router.add_get("/drm.m3u8", _drm_m3u8)
        app.router.add_get("/drm.mpd", _drm_mpd)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]

        try:
            worker = SniffWorker()
            clear_res = await worker.inspect_candidate(f"http://127.0.0.1:{port}/clear.m3u8")
            assert clear_res["valid"] is True and clear_res["is_drm"] is False
            worker.record_verified_candidate("tab1", clear_res)
            assert len(worker.get_tab_candidates("tab1")) == 1

            drm_hls = await worker.inspect_candidate(f"http://127.0.0.1:{port}/drm.m3u8")
            assert drm_hls["valid"] is True and drm_hls["is_drm"] is True
            worker.record_verified_candidate("tab1", drm_hls)
            assert "SAMPLE-AES" in (worker.get_tab_drm_status("tab1") or "")

            drm_mpd = await worker.inspect_candidate(f"http://127.0.0.1:{port}/drm.mpd")
            assert drm_mpd["valid"] is True and drm_mpd["is_drm"] is True
        finally:
            await runner.cleanup()

    @pytest.mark.asyncio
    async def test_sniff_worker_classify_and_log_url_redaction(self, caplog):
        import logging
        from core_app.application.ingest.sniff_worker import SniffWorker, _sanitize_url_for_log

        clear_hls = SniffWorker._classify_candidate_response(
            "https://cdn.example.com/v.m3u8", "application/vnd.apple.mpegurl", 100, "#EXTM3U\n", {}
        )
        assert clear_hls["valid"] is True and clear_hls["media_kind"] == "hls" and clear_hls["is_drm"] is False

        drm_hls = SniffWorker._classify_candidate_response(
            "https://cdn.example.com/drm.m3u8",
            "application/vnd.apple.mpegurl",
            100,
            "#EXTM3U\n#EXT-X-KEY:METHOD=SAMPLE-AES\n",
            {},
        )
        assert drm_hls["valid"] is True and drm_hls["media_kind"] == "hls" and drm_hls["is_drm"] is True

        drm_dash = SniffWorker._classify_candidate_response(
            "https://cdn.example.com/drm.mpd", "application/dash+xml", 100, "<MPD><ContentProtection/></MPD>", {}
        )
        assert drm_dash["valid"] is True and drm_dash["media_kind"] == "dash" and drm_dash["is_drm"] is True

        direct = SniffWorker._classify_candidate_response("https://cdn.example.com/file", "video/mp4", 512, "", {})
        assert direct["valid"] is True and direct["media_kind"] == "direct"

        non_media = SniffWorker._classify_candidate_response(
            "https://cdn.example.com/index.html", "text/html", 512, "<html></html>", {}
        )
        assert non_media["valid"] is False

        assert _sanitize_url_for_log("https://alice:hunter2@cdn.example.com/live.m3u8?token=secret&sig=123#frag") == (
            "https://cdn.example.com/live.m3u8"
        )
        assert _sanitize_url_for_log("https://alice:hunter2@[::1]:8080/a.m3u8?token=x") == "https://[::1]:8080/a.m3u8"
        assert _sanitize_url_for_log("https://user:pass@host:badport/a.m3u8?sig=secret") == "<redacted-url>"

        fake_session = MagicMock()
        fake_session.get.side_effect = RuntimeError("network boom")
        worker = SniffWorker()
        secret_url = "https://alice:hunter2@cdn.example.com/live.m3u8?token=secret&sig=123"
        with caplog.at_level(logging.DEBUG, logger="core_app.application.ingest.sniff_worker"):
            res = await worker.inspect_candidate(secret_url, session=fake_session)
        assert res["valid"] is False
        assert "hunter2" not in caplog.text
        assert "token=secret" not in caplog.text
        assert "sig=123" not in caplog.text
        assert "https://cdn.example.com/live.m3u8" in caplog.text

    def test_video_player_widget_audio_and_subtitle_track_menus(self, qapp):
        from core_app.presentation.native_ui.widgets.video_player_widget import VideoPlayerWidget

        fake_player = MagicMock()
        fake_player.audio_get_track_description.return_value = [(-1, b"Disable"), (1, b"English"), (2, b"Japanese")]
        fake_player.video_get_spu_description.return_value = [(-1, b"Disable"), (3, b"Traditional Chinese")]
        fake_player.audio_get_track.return_value = 1
        fake_player.video_get_spu.return_value = -1

        fake_vlc = MagicMock()
        fake_vlc.MediaPlayer = MagicMock()
        fake_instance = MagicMock()
        fake_instance.media_player_new.return_value = fake_player
        fake_instance.media_new.return_value = MagicMock()

        with (
            patch(
                "core_app.presentation.native_ui.widgets.video_player_widget._load_vlc_module", return_value=fake_vlc
            ),
            patch("core_app.application.preview.vlc_runtime.get_shared_video_instance", return_value=fake_instance),
        ):
            widget = VideoPlayerWidget("http://127.0.0.1:9999/stream/1?token=t", "demo.mkv", auto_start=False)
            try:
                widget.refresh_track_menus()
                assert widget.audio_track_button.isHidden() is False
                assert widget.subtitle_track_button.isHidden() is False

                widget.select_audio_track(2)
                fake_player.audio_set_track.assert_called_once_with(2)

                widget.select_subtitle_track(3)
                fake_player.video_set_spu.assert_called_once_with(3)

                # Single audio track hides audio button; subtitle button stays visible for external imports
                fake_player.audio_get_track_description.return_value = [(-1, b"Disable"), (1, b"Default")]
                fake_player.video_get_spu_description.return_value = [(-1, b"Disable")]
                widget.refresh_track_menus()
                assert widget.audio_track_button.isHidden() is True
                assert widget.subtitle_track_button.isHidden() is False
            finally:
                widget.close_player()
                widget.deleteLater()

    @pytest.mark.asyncio
    async def test_ingest_service_local_save_stream_and_ytdlp_with_custom_filename(self, in_memory_db, tmp_path):
        main_db = in_memory_db.main_db
        tdb = in_memory_db.transfer_db

        async def handle_clip(_request: web.Request):
            return web.Response(status=200, body=b"LOCAL_CLIP_BYTES", headers={"Content-Length": "16"})

        app = web.Application()
        app.router.add_get("/clip.mp4", handle_clip)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]

        try:
            state = SharedState()
            settings = SettingsManager(settings_dir=str(tmp_path / "cfg"))
            settings.set("ingestTempDir", str(tmp_path / "ingest_temp"))
            svc = IngestService(
                shared_state=state,
                main_db=main_db,
                forward_db=MagicMock(),
                transfer_db=tdb,
                transfer_service=None,
                vendor_manager=None,
                metadata_manager=None,
                settings_manager=settings,
            )

            events = []
            svc.set_progress_callback(events.append)

            local_dir = tmp_path / "saved_videos"
            # 1. Direct memory_stream URL saved locally with custom filename + collision numbering
            res1 = await svc.enqueue_web_ingest(
                url=f"http://127.0.0.1:{port}/clip.mp4",
                strategy="memory_stream",
                title="My Clip",
                save_mode="local",
                local_dir=str(local_dir),
            )
            assert res1["success"] is True
            assert res1["save_mode"] == "local"
            t1 = svc._active_ingest_tasks.get(res1["task_id"])
            if t1 is not None:
                await t1

            first_saved = local_dir / "My Clip.mp4"
            assert first_saved.is_file() and first_saved.read_bytes() == b"LOCAL_CLIP_BYTES"

            res2 = await svc.enqueue_web_ingest(
                url=f"http://127.0.0.1:{port}/clip.mp4",
                strategy="memory_stream",
                title="My Clip",
                save_mode="local",
                local_dir=str(local_dir),
            )
            t2 = svc._active_ingest_tasks.get(res2["task_id"])
            if t2 is not None:
                await t2
            dup_saved = local_dir / "My Clip (1).mp4"
            assert dup_saved.is_file() and dup_saved.read_bytes() == b"LOCAL_CLIP_BYTES"

            # 2. ytdlp_mux saved locally moves primary file + SRT sidecar cleanly and cleans task temp dir
            async def fake_download_and_mux(**kwargs):
                tid = kwargs["task_id"]
                tdir = tmp_path / "ingest_temp" / tid
                tdir.mkdir(parents=True, exist_ok=True)
                stem = kwargs.get("output_stem") or "video"
                vid = tdir / f"{stem}.mp4"
                srt = tdir / f"{stem}.srt"
                vid.write_bytes(b"MUXED_LOCAL_MP4")
                srt.write_text("1\n00:00:00,000 --> 00:00:01,000\nhi\n", encoding="utf-8")
                return {
                    "success": True,
                    "task_dir": str(tdir),
                    "output_path": str(vid),
                    "container": "mp4",
                    "external_srt_paths": [str(srt)],
                }

            svc.ytdlp_manager.is_ready = lambda: True
            svc.ytdlp_pipeline.get_ffmpeg_exe = lambda: "ffmpeg.exe"
            svc.ytdlp_pipeline.download_and_mux = fake_download_and_mux
            res3 = await svc.enqueue_web_ingest(
                url="https://www.youtube.com/shorts/nXflhOaqEps",
                strategy="ytdlp_mux",
                title="Custom Shorts",
                subtitle_mode="external_srt",
                save_mode="local",
                local_dir=str(local_dir),
            )
            t3 = svc._active_ingest_tasks.get(res3["task_id"])
            if t3 is not None:
                await t3

            assert (local_dir / "Custom Shorts.mp4").read_bytes() == b"MUXED_LOCAL_MP4"
            assert (local_dir / "Custom Shorts.srt").is_file()
            assert not (tmp_path / "ingest_temp" / res3["task_id"]).exists()
            assert any(e.get("status") == "completed" and e.get("save_mode") == "local" for e in events)
        finally:
            await runner.cleanup()

    @pytest.mark.asyncio
    async def test_ytdlp_track_modes_storyboard_filter_and_audio_preservation(self, in_memory_db, tmp_path):
        mgr = YtDlpManager(vendor_dir=tmp_path)
        ver_dir = mgr.versions_dir / "2026.12.15"
        ver_dir.mkdir(parents=True)
        (ver_dir / "yt-dlp.exe").write_bytes(b"fake")
        mgr.set_active_version("2026.12.15")

        ffmpeg_dir = tmp_path / "ffmpeg"
        ffmpeg_dir.mkdir()
        (ffmpeg_dir / "ffmpeg.exe").write_bytes(b"fake")
        vendor_mgr = MagicMock()
        vendor_mgr.get_component_path = MagicMock(return_value=str(ffmpeg_dir))
        settings = SettingsManager(settings_dir=str(tmp_path / "cfg"))
        settings.set("ingestTempDir", str(tmp_path / "ingest_temp"))

        pipeline = YtDlpIngestPipeline(ytdlp_manager=mgr, vendor_manager=vendor_mgr, settings_manager=settings)
        seen_cmds = []

        async def _fake_subproc(cmd, cwd=None):
            seen_cmds.append(list(cmd))
            if "--dump-single-json" in cmd:
                payload = {
                    "title": "Sample Tracked Video",
                    "webpage_url": "https://www.youtube.com/watch?v=tracks",
                    "duration": 180,
                    "formats": [
                        {"format_id": "sb0", "ext": "mhtml", "protocol": "mhtml", "vcodec": "none", "acodec": "none"},
                        {"format_id": "sb1", "ext": "mhtml", "vcodec": "none", "acodec": "none"},
                        {
                            "format_id": "137",
                            "ext": "mp4",
                            "width": 1920,
                            "height": 1080,
                            "fps": 60,
                            "vcodec": "avc1.64002a",
                            "acodec": "none",
                            "tbr": 4200,
                            "filesize": 40_000_000,
                            "format_note": "1080p60",
                        },
                        {
                            "format_id": "140",
                            "ext": "m4a",
                            "vcodec": "none",
                            "acodec": "mp4a.40.2",
                            "abr": 128,
                            "tbr": 130,
                            "filesize": 3_000_000,
                            "format_note": "medium",
                        },
                        {
                            "format_id": "251",
                            "ext": "webm",
                            "vcodec": "none",
                            "acodec": "opus",
                            "abr": 160,
                            "tbr": 160,
                            "filesize": 3_600_000,
                            "format_note": "medium",
                        },
                    ],
                }
                return 0, json.dumps(payload), ""
            if "-o" in cmd:
                out_tpl = cmd[cmd.index("-o") + 1]
                fid = cmd[cmd.index("-f") + 1]
                ext = "opus" if fid == "251" else ("m4a" if fid == "140" else "mp4")
                out_file = Path(out_tpl.replace("%(title).120B", "Sample Tracked Video").replace("%(ext)s", ext))
                out_file.parent.mkdir(parents=True, exist_ok=True)
                out_file.write_bytes(b"RAW_TRACK_DATA")
                return 0, "", ""
            # FFmpeg should NOT be called for audio-only preservation!
            raise AssertionError(f"Unexpected subprocess command: {cmd}")

        pipeline._run_subprocess = _fake_subproc

        # 1. parse_metadata filters storyboard/mhtml and retains fps, width, abr, tbr, format_note
        meta = await pipeline.parse_metadata("https://www.youtube.com/watch?v=tracks")
        assert meta["success"] is True
        fids = [f["format_id"] for f in meta["formats"]]
        assert "sb0" not in fids and "sb1" not in fids
        assert fids == ["137", "140", "251"]
        f137 = next(f for f in meta["formats"] if f["format_id"] == "137")
        assert f137["width"] == 1920 and f137["fps"] == 60.0 and f137["tbr"] == 4200.0
        f251 = next(f for f in meta["formats"] if f["format_id"] == "251")
        assert f251["abr"] == 160.0 and f251["acodec"] == "opus"

        # 2. Audio-only download omits --merge-output-format / --write-subs and preserves .m4a and .opus losslessly
        seen_cmds.clear()
        audio_m4a = await pipeline.download_and_mux(
            "t_aud_m4a",
            "https://www.youtube.com/watch?v=tracks",
            format_id="140",
            vcodec="none",
            acodec="mp4a.40.2",
            subtitle_mode="embed",
            subtitle_langs=["en"],
            output_stem="Audio Clip",
            track_mode="audio",
        )
        assert audio_m4a["success"] is True
        assert audio_m4a["container"] == "m4a"
        assert Path(audio_m4a["output_path"]).name == "Audio Clip.m4a"
        assert audio_m4a["external_srt_paths"] == []
        assert "--merge-output-format" not in seen_cmds[0]
        assert "--write-subs" not in seen_cmds[0]
        assert "--embed-subs" not in seen_cmds[0]
        pipeline.cleanup_task_dir("t_aud_m4a")

        seen_cmds.clear()
        audio_opus = await pipeline.download_and_mux(
            "t_aud_opus",
            "https://www.youtube.com/watch?v=tracks",
            format_id="251",
            vcodec="none",
            acodec="opus",
            track_mode="audio",
        )
        assert audio_opus["success"] is True
        assert audio_opus["container"] == "opus"
        assert Path(audio_opus["output_path"]).suffix == ".opus"
        pipeline.cleanup_task_dir("t_aud_opus")

        # 3. Video-only download omits subtitles and selects muted video container
        seen_cmds.clear()
        vid_only = await pipeline.download_and_mux(
            "t_vid_only",
            "https://www.youtube.com/watch?v=tracks",
            format_id="137",
            vcodec="avc1.64002a",
            acodec="none",
            subtitle_mode="embed",
            subtitle_langs=["en"],
            track_mode="video",
        )
        assert vid_only["success"] is True
        assert vid_only["container"] == "mp4"
        assert vid_only["external_srt_paths"] == []
        assert "--write-subs" not in seen_cmds[0]
        assert seen_cmds[0][seen_cmds[0].index("--merge-output-format") + 1] == "mp4"
        pipeline.cleanup_task_dir("t_vid_only")

        # 4. IngestService.enqueue_web_ingest forwards track_mode="audio" and forces subtitle_mode="none"
        captured_kwargs = []

        async def fake_service_mux(**kwargs):
            captured_kwargs.append(kwargs)
            tdir = tmp_path / "ingest_temp" / kwargs["task_id"]
            tdir.mkdir(parents=True, exist_ok=True)
            out_m4a = tdir / f"{kwargs.get('output_stem') or 'audio'}.m4a"
            out_m4a.write_bytes(b"AUDIO_BYTES")
            return {
                "success": True,
                "task_dir": str(tdir),
                "output_path": str(out_m4a),
                "container": "m4a",
                "external_srt_paths": [],
            }

        svc = IngestService(
            shared_state=SharedState(),
            main_db=in_memory_db.main_db,
            forward_db=MagicMock(),
            transfer_db=in_memory_db.transfer_db,
            transfer_service=None,
            vendor_manager=vendor_mgr,
            metadata_manager=None,
            settings_manager=settings,
        )
        svc.ytdlp_manager = mgr
        svc.ytdlp_pipeline.ytdlp_manager = mgr
        svc.ytdlp_pipeline.get_ffmpeg_exe = lambda: str(ffmpeg_dir / "ffmpeg.exe")
        svc.ytdlp_pipeline.download_and_mux = fake_service_mux
        local_dir = tmp_path / "aud_out"
        res_aud = await svc.enqueue_web_ingest(
            url="https://www.youtube.com/watch?v=tracks",
            format_id="140",
            vcodec="none",
            acodec="mp4a.40.2",
            subtitle_mode="embed",
            title="Song Track",
            save_mode="local",
            local_dir=str(local_dir),
            track_mode="audio",
        )
        task = svc._active_ingest_tasks.get(res_aud["task_id"])
        if task is not None:
            await task
        assert len(captured_kwargs) == 1
        assert captured_kwargs[0]["track_mode"] == "audio"
        assert captured_kwargs[0]["subtitle_mode"] == "none"
        assert (local_dir / "Song Track.m4a").read_bytes() == b"AUDIO_BYTES"

    def test_bridge_broadcasts_forced_ingest_tool_progress_and_diagnostics_include_all_engines(
        self, web_bridge, monkeypatch, tmp_path
    ):
        service = web_bridge.service
        bridge = web_bridge.bridge
        ing = service.ingest_service

        # Verify diagnostics payload includes all vendor components (incl. ffmpeg) + ingest_tools
        diag = service.get_system_diagnostics()
        assert diag["success"] is True
        assert "ffmpeg" in (diag.get("components") or {})
        assert "ingest_tools" in diag
        assert "ytdlp" in diag["ingest_tools"] and "deno" in diag["ingest_tools"]

        # Simulate forced download progress on both vendor_manager (ffmpeg) and ytdlp_manager (yt-dlp, deno)
        emitted = []
        bridge.component_progress_updated.connect(emitted.append)

        async def _fake_run():
            service.vendor_manager._emit_state(
                {
                    "component": "ffmpeg",
                    "status": "downloading",
                    "progress": 42.0,
                    "downloaded_bytes": 420,
                    "total_bytes": 1000,
                    "speed_bps": 100,
                }
            )
            ing.ytdlp_manager._emit_state(
                {
                    "component": "yt-dlp",
                    "status": "downloading",
                    "progress": 64.0,
                    "downloaded_bytes": 640,
                    "total_bytes": 1000,
                    "speed_bps": 200,
                    "version": "2026.12.15",
                }
            )
            ing.ytdlp_manager._emit_state(
                {
                    "component": "deno",
                    "status": "extracting",
                    "progress": 100.0,
                }
            )

        bridge._loop.run_until_complete(_fake_run())
        comps = {e["component"]: e for e in emitted}
        assert comps["ffmpeg"]["status"] == "downloading" and comps["ffmpeg"]["progress"] == 42.0
        assert comps["yt-dlp"]["status"] == "downloading" and comps["yt-dlp"]["progress"] == 64.0
        assert comps["deno"]["status"] == "extracting"

        # After detach(), global listeners are unregistered cleanly
        bridge.detach()
        assert bridge._emit_component_progress not in service.vendor_manager._progress_listeners
        assert bridge._emit_component_progress not in ing.ytdlp_manager._progress_listeners

    @pytest.mark.asyncio
    async def test_ytdlp_subprocess_killed_on_cancel_and_ingest_service_cancel_all(self, in_memory_db, tmp_path):
        mgr = YtDlpManager(vendor_dir=tmp_path)
        settings = SettingsManager(settings_dir=str(tmp_path / "cfg"))
        svc = IngestService(
            shared_state=SharedState(),
            main_db=in_memory_db.main_db,
            forward_db=MagicMock(),
            transfer_db=in_memory_db.transfer_db,
            transfer_service=None,
            vendor_manager=None,
            metadata_manager=None,
            settings_manager=settings,
        )
        svc.ytdlp_pipeline.ytdlp_manager = mgr

        # Spawn a long-sleeping child Python process through _run_subprocess
        sub_task = asyncio.create_task(
            svc.ytdlp_pipeline._run_subprocess([sys.executable, "-c", "import time; time.sleep(30)"])
        )
        for _ in range(40):
            if svc.ytdlp_pipeline._active_procs:
                break
            await asyncio.sleep(0.02)
        assert len(svc.ytdlp_pipeline._active_procs) == 1
        proc = next(iter(svc.ytdlp_pipeline._active_procs))
        assert proc.returncode is None

        # Register as an active ingest task and call cancel_all_tasks()
        svc._active_ingest_tasks["task_hang"] = sub_task
        cancelled = svc.cancel_all_tasks()
        assert sub_task in cancelled
        await asyncio.gather(sub_task, return_exceptions=True)

        assert sub_task.cancelled() is True
        assert proc.returncode is not None
        assert len(svc.ytdlp_pipeline._active_procs) == 0
        assert len(svc._active_ingest_tasks) == 0

    @pytest.mark.asyncio
    async def test_ingest_service_contracts_duplicates_missing_tools_and_worker_cancellation(
        self, in_memory_db, tmp_path
    ):
        main_db = in_memory_db.main_db
        fwd_db = in_memory_db.forward_db
        tdb = in_memory_db.transfer_db
        root_id = (
            main_db._get_conn()
            .execute("SELECT id FROM folders WHERE parent_id IS NULL AND name = 'TDrive'")
            .fetchone()["id"]
        )
        settings = SettingsManager(settings_dir=str(tmp_path / "cfg"))
        settings.set("ingestTempDir", str(tmp_path / "ingest_temp"))

        svc = IngestService(
            shared_state=SharedState(),
            main_db=main_db,
            forward_db=fwd_db,
            transfer_db=tdb,
            transfer_service=None,
            vendor_manager=None,
            metadata_manager=None,
            settings_manager=settings,
        )
        svc.ytdlp_manager = YtDlpManager(vendor_dir=tmp_path)
        svc.ytdlp_pipeline.ytdlp_manager = svc.ytdlp_manager

        events = []
        svc.set_progress_callback(events.append)

        # 1. Duplicate URL rejected on cloud mode, allowed when allow_duplicate=True
        url_dup = "https://cdn.example.com/dup_demo.mp4?utm_source=x"
        norm_dup = svc.url_router.normalize_url(url_dup)
        FileRepository(main_db).add_file(root_id, "dup_demo.mp4", 100.0, file_hash="h_dup", size=128.0)
        svc.queue_repo.add_ingest_history(norm_dup, "h_dup", "dup_demo.mp4", int(root_id))

        rej = await svc.enqueue_web_ingest(url=url_dup, target_folder_id=root_id, save_mode="cloud")
        assert rej["success"] is False
        assert rej["error_code"] == ErrorCode.ITEM_ALREADY_EXISTS

        svc.stream_pipeline.run_stream_ingest = AsyncMock(return_value={"success": True, "map_id": 1})
        allow_res = await svc.enqueue_web_ingest(
            url=url_dup,
            target_folder_id=root_id,
            strategy="memory_stream",
            save_mode="cloud",
            allow_duplicate=True,
        )
        assert allow_res["success"] is True
        allow_task = svc._active_ingest_tasks.get(allow_res["task_id"])
        if allow_task is not None:
            await allow_task

        # 2. Missing tool bootstrap failure propagates COMPONENT_DOWNLOAD_FAILED into DB/progress
        svc.ytdlp_manager.is_ready = lambda: False
        svc.ensure_ingest_tools = AsyncMock(
            return_value={"success": False, "error_code": ErrorCode.COMPONENT_DOWNLOAD_FAILED}
        )
        fail_res = await svc.enqueue_web_ingest(
            url="https://www.youtube.com/watch?v=missingtool",
            target_folder_id=root_id,
            strategy="ytdlp_mux",
            save_mode="local",
            local_dir=str(tmp_path / "out_fail"),
            allow_duplicate=True,
        )
        fail_task = svc._active_ingest_tasks.get(fail_res["task_id"])
        if fail_task is not None:
            await fail_task
        fail_row = svc.queue_repo.get_task(fail_res["task_id"])
        assert fail_row["status"] == "failed"
        assert fail_row["error_message"] == ErrorCode.COMPONENT_DOWNLOAD_FAILED
        assert any(e.get("task_id") == fail_res["task_id"] and e.get("status") == "failed" for e in events)

        # 3. Cancelling mid-flight _worker() updates DB to 'cancelled', emits event, and drains stage tasks
        svc.ytdlp_manager.is_ready = lambda: True
        svc.ytdlp_pipeline.get_ffmpeg_exe = lambda: "ffmpeg.exe"
        started = asyncio.Event()
        gate = asyncio.Event()

        async def _blocking_mux(**kwargs):
            cb = kwargs.get("stage_callback")
            if cb:
                cb("fetching", "Downloading")
            started.set()
            await gate.wait()
            return {"success": True, "output_path": str(tmp_path / "never.mp4")}

        svc.ytdlp_pipeline.download_and_mux = _blocking_mux
        c_res = await svc.enqueue_web_ingest(
            url="https://www.youtube.com/watch?v=cancelme",
            target_folder_id=root_id,
            strategy="ytdlp_mux",
            save_mode="local",
            local_dir=str(tmp_path / "out_cancel"),
            allow_duplicate=True,
        )
        await started.wait()
        c_task = svc._active_ingest_tasks[c_res["task_id"]]
        c_task.cancel()
        await asyncio.gather(c_task, return_exceptions=True)

        assert c_task.cancelled() is True
        c_row = svc.queue_repo.get_task(c_res["task_id"])
        assert c_row["status"] == "cancelled"
        assert len(svc._stage_update_tasks) == 0
        assert any(e.get("task_id") == c_res["task_id"] and e.get("status") == "cancelled" for e in events)

        # 4. Cancelling mid-flight _tg_worker() also persists 'cancelled' DB state and re-raises
        tg_started = asyncio.Event()
        tg_gate = asyncio.Event()

        async def _blocking_tg_forward(*_a, **_kw):
            tg_started.set()
            await tg_gate.wait()
            return {"success": True}

        svc.forward_service.ingest_telegram_message = _blocking_tg_forward
        fake_client = MagicMock()
        fake_client.is_connected.return_value = True
        svc.shared_state.client = fake_client
        with patch("core_app.core.utils.ensure_client_connected", AsyncMock(return_value=fake_client)):
            tg_res = await svc.enqueue_telegram_ingest(
                items=[{"chat_id": -1001, "msg_id": 10, "file_name": "tg_cancel.mp4", "file_size": 100}],
                target_folder_id=root_id,
                mode="forward",
            )
        await tg_started.wait()
        tg_task = svc._active_ingest_tasks[tg_res["task_id"]]
        tg_task.cancel()
        await asyncio.gather(tg_task, return_exceptions=True)
        assert tg_task.cancelled() is True
        tg_row = svc.queue_repo.get_task(tg_res["task_id"])
        assert tg_row["status"] == "cancelled"
        assert any(e.get("task_id") == tg_res["task_id"] and e.get("status") == "cancelled" for e in events)


class TestParabolicEnhancements:
    def test_process_utils_progress_sleep_filepath_and_timeframe(self, tmp_path):
        from core_app.application.ingest.process_utils import (
            YTDLP_PROGRESS_PREFIX,
            extract_after_move_filepath,
            format_seconds_hms,
            parse_time_frame,
            parse_ytdlp_progress_line,
            terminate_process_tree_sync,
        )

        # Structured progress template parsing
        p_evt = parse_ytdlp_progress_line(f"{YTDLP_PROGRESS_PREFIX}downloading;524288;1048576;NA;131072.5;4.0")
        assert p_evt == {
            "kind": "progress",
            "status": "downloading",
            "downloaded_bytes": 524288,
            "total_bytes": 1048576,
            "percent": 50.0,
            "speed": 131072.5,
            "eta": 4.0,
        }

        # Sleeping countdown detection
        s_evt = parse_ytdlp_progress_line("[download] Sleeping 12.5 seconds...")
        assert s_evt == {"kind": "sleeping", "sleep_seconds": 12.5}
        assert parse_ytdlp_progress_line("unrelated log output") is None

        # Exact after_move filepath resolution ignores noisy lines and picks real file
        actual = tmp_path / "final_clip.mp4"
        actual.write_bytes(b"OK")
        resolved = extract_after_move_filepath(
            [
                "[download] Destination: tmp.f137.mp4",
                f"{YTDLP_PROGRESS_PREFIX}finished;10;10;NA;0;0",
                str(actual),
                "ERROR: ignorable trailing empty",
            ]
        )
        assert resolved == actual

        # Timeframe parsing & formatting
        assert parse_time_frame("15", "01:30") == (15.0, 90.0)
        assert parse_time_frame("01:02:03", "", total_duration=4000.0) == (3723.0, 4000.0)
        assert parse_time_frame("90", "30") is None
        assert parse_time_frame("", "") is None
        assert format_seconds_hms(3723) == "01:02:03"

        # Process tree kill fallback with mock proc
        fake_proc = MagicMock(pid=999999, returncode=None)
        with patch("subprocess.run") as mock_subproc_run:
            killed = terminate_process_tree_sync(fake_proc)
        assert killed is True
        fake_proc.kill.assert_called_once()
        if sys.platform == "win32":
            mock_subproc_run.assert_called()

    def test_srt_cleaner_dedup_and_plugin_dir_generation(self, tmp_path):
        from core_app.application.ingest.srt_cleaner import (
            clean_srt_file,
            clean_srt_text,
            ensure_srt_fix_plugin_dir,
        )

        rolling_srt = (
            "1\n00:00:01,000 --> 00:00:03,000\nhello world\nthis is line two\n\n"
            "2\n00:00:02,800 --> 00:00:05,000\nthis is line two\nand line three\n\n"
            "3\n00:00:05,000 --> 00:00:05,100\nand line three\n\n"
        )
        cleaned = clean_srt_text(rolling_srt)
        assert "00:00:01,000 --> 00:00:02,799" in cleaned
        assert cleaned.count("this is line two") == 1
        assert "and line three" in cleaned

        srt_path = tmp_path / "sample.srt"
        srt_path.write_text(rolling_srt, encoding="utf-8")
        assert clean_srt_file(srt_path) is True
        assert clean_srt_file(srt_path) is False  # Idempotent once cleaned

        plugin_dir = ensure_srt_fix_plugin_dir(tmp_path / "plugins" / "srt_fix")
        pp_file = plugin_dir / "yt_dlp_plugins" / "postprocessor" / "srt_fix.py"
        assert pp_file.is_file()
        assert "class srt_fixPP" in pp_file.read_text(encoding="utf-8")

    def test_url_router_pipe_batch_syntax(self):
        entries = IngestUrlRouter.parse_batch_entries(
            "https://example.com/v1 | Podcasts | Ep 1\n"
            "https://example.com/v2 | Music\n"
            "https://example.com/v1 | Duplicate | Ignored\n"
            "invalid line without url\n"
            "https://bad.com/a|b|c|d\n"
            "example.com/v3\n"
        )
        assert entries == [
            {"url": "https://example.com/v1", "folder": "Podcasts", "filename": "Ep 1"},
            {"url": "https://example.com/v2", "folder": "Music", "filename": ""},
            {"url": "https://example.com/v3", "folder": "", "filename": ""},
        ]

    @pytest.mark.asyncio
    async def test_ytdlp_pipeline_parabolic_flags_sections_chapters_plugins_and_privacy(self, tmp_path):
        mgr = YtDlpManager(vendor_dir=tmp_path)
        ver_dir = mgr.versions_dir / "2026.12.15"
        ver_dir.mkdir(parents=True)
        (ver_dir / "yt-dlp.exe").write_bytes(b"fake")
        mgr.set_active_version("2026.12.15")

        ffmpeg_dir = tmp_path / "ffmpeg"
        ffmpeg_dir.mkdir()
        (ffmpeg_dir / "ffmpeg.exe").write_bytes(b"fake")
        vendor_mgr = MagicMock()
        vendor_mgr.get_component_path = MagicMock(return_value=str(ffmpeg_dir))
        settings = SettingsManager(settings_dir=str(tmp_path / "cfg"))
        settings.set("ingestTempDir", str(tmp_path / "ingest_temp"))

        pipeline = YtDlpIngestPipeline(ytdlp_manager=mgr, vendor_manager=vendor_mgr, settings_manager=settings)
        seen_cmds = []

        async def _fake_subproc(cmd, cwd=None):
            seen_cmds.append(list(cmd))
            if "--dump-single-json" in cmd:
                payload = {
                    "title": "Playlist Root",
                    "webpage_url": "https://www.youtube.com/playlist?list=PL1",
                    "formats": [
                        {"format_id": "270-sr", "ext": "mp4", "height": 2160, "vcodec": "avc1", "acodec": "none"},
                        {"format_id": "137", "ext": "mp4", "height": 1080, "vcodec": "avc1", "acodec": "none"},
                        {
                            "format_id": "140-en",
                            "ext": "m4a",
                            "vcodec": "none",
                            "acodec": "mp4a.40.2",
                            "language": "en",
                            "abr": 128,
                        },
                        {
                            "format_id": "140-ja-audiodesc",
                            "ext": "m4a",
                            "vcodec": "none",
                            "acodec": "mp4a.40.2",
                            "language": "ja",
                            "abr": 128,
                        },
                    ],
                    "subtitles": {"en": [], "live_chat": []},
                    "automatic_captions": {"en": [], "zh-Hant": [], "live_chat": []},
                    "entries": [
                        {"id": "1", "title": "Part 1", "url": "https://example.com/shared", "playlist_index": 1},
                        {"id": "2", "title": "Part 2", "url": "https://example.com/shared", "playlist_index": 2},
                    ],
                }
                return 0, json.dumps(payload), ""
            if cmd[0].endswith("ffmpeg.exe"):
                clean_tmp = Path(cmd[-1])
                clean_tmp.write_bytes(b"CLEANED_MEDIA")
                return 0, "", ""
            # Seed a partial file test or output chapter files
            if "--split-chapters" in cmd:
                out_dir = Path(cwd)
                (out_dir / "MyClip - 001.mp4").write_bytes(b"CH1")
                (out_dir / "MyClip - 002.mp4").write_bytes(b"CH2")
                return 0, "[TDrive] Progress;finished;100;100;NA;50;0\n", ""
            out_tpl = cmd[cmd.index("-o") + 1]
            out_file = Path(out_tpl.replace("%(ext)s", "m4a"))
            out_file.parent.mkdir(parents=True, exist_ok=True)
            out_file.write_bytes(b"RAW_AUDIO_WITH_META")
            return (
                0,
                f"[TDrive] Progress;downloading;50;100;NA;25;2\n[download] Sleeping 3 seconds...\n{out_file}\n",
                "",
            )

        pipeline._run_subprocess = _fake_subproc

        meta = await pipeline.parse_metadata("https://www.youtube.com/playlist?list=PL1")
        assert meta["success"] is True
        fids = [f["format_id"] for f in meta["formats"]]
        assert "270-sr" not in fids
        ad_fmt = next(f for f in meta["formats"] if f["format_id"] == "140-ja-audiodesc")
        assert ad_fmt["language"] == "ja" and ad_fmt["has_audio_desc"] is True
        assert meta["subtitles"] == ["en"]
        assert meta["auto_subtitles"] == ["zh-Hant"]
        assert meta["entries"][1]["requires_playlist_items"] is True
        assert meta["entries"][1]["playlist_position"] == 2

        # Seed existing .part file to verify --no-force-overwrites + audio crop + privacy strip + sponsorblock + rate
        partial_dir = tmp_path / "ingest_temp" / "t_adv_1"
        partial_dir.mkdir(parents=True, exist_ok=True)
        (partial_dir / "clip.f140.part").write_bytes(b"PART")
        seen_cmds.clear()
        progress_events = []
        res = await pipeline.download_and_mux(
            task_id="t_adv_1",
            url="https://www.youtube.com/watch?v=demo",
            format_id="140-en",
            vcodec="none",
            acodec="mp4a.40.2",
            track_mode="audio",
            output_stem="Clean Track",
            progress_callback=progress_events.append,
            embed_metadata=True,
            embed_chapters=True,
            embed_thumbnail=True,
            crop_audio_thumbnail=True,
            remove_source_data=True,
            sponsorblock=True,
            speed_limit_kbps=512,
        )
        assert res["success"] is True
        assert Path(res["output_path"]).read_bytes() == b"CLEANED_MEDIA"
        yt_cmd = seen_cmds[0]
        assert "--ignore-config" in yt_cmd
        assert "--no-force-overwrites" in yt_cmd
        assert "--embed-metadata" in yt_cmd
        assert "--embed-chapters" in yt_cmd
        assert "--embed-thumbnail" in yt_cmd
        assert any("crop='min(iw,ih)':'min(iw,ih)'" in a for a in yt_cmd)
        assert "--sponsorblock-remove" in yt_cmd
        assert "--limit-rate" in yt_cmd and "512K" in yt_cmd
        assert any(e.get("kind") == "progress" for e in progress_events)
        assert any(e.get("kind") == "sleeping" and e.get("sleep_seconds") == 3.0 for e in progress_events)

        # Split chapters + TimeFrame + YouTube subs + playlist items + Win32 avoidOpus
        seen_cmds.clear()
        res_ch = await pipeline.download_and_mux(
            task_id="t_adv_ch",
            url="https://www.youtube.com/watch?v=demo",
            subtitle_mode="embed",
            subtitle_langs=["en"],
            include_auto_subs=True,
            split_chapters=True,
            time_frame=(10.0, 45.0),
            playlist_position=2,
            requires_playlist_items=True,
            embed_metadata=False,
            embed_chapters=False,
            embed_thumbnail=False,
            remove_source_data=False,
        )
        assert res_ch["success"] is True
        assert len(res_ch["output_paths"]) == 2
        ch_cmd = seen_cmds[0]
        assert "--download-sections" in ch_cmd and "*10.000-45.000" in ch_cmd
        assert "--split-chapters" in ch_cmd
        assert "--playlist-items" in ch_cmd and "2" in ch_cmd
        assert "--sleep-subtitles" in ch_cmd and "30" in ch_cmd
        assert "en,-live_chat" in ch_cmd
        assert "--write-auto-subs" in ch_cmd
        assert "--use-postprocessor" in ch_cmd and "srt_fix" in ch_cmd
        if sys.platform == "win32":
            assert "bestvideo+(bestaudio[acodec!=opus]/bestaudio)/best" in ch_cmd

    @pytest.mark.asyncio
    async def test_ingest_service_pause_preserve_part_resume_recovery_and_failure_log(self, in_memory_db, tmp_path):
        settings = SettingsManager(settings_dir=str(tmp_path / "cfg"))
        settings.set("ingestTempDir", str(tmp_path / "ingest_temp"))
        svc = IngestService(
            shared_state=SharedState(),
            main_db=in_memory_db.main_db,
            forward_db=MagicMock(),
            transfer_db=in_memory_db.transfer_db,
            transfer_service=None,
            vendor_manager=None,
            metadata_manager=None,
            settings_manager=settings,
        )
        svc.ytdlp_manager.is_ready = lambda: True
        svc.ytdlp_pipeline.get_ffmpeg_exe = lambda: "ffmpeg.exe"

        events = []
        svc.set_progress_callback(events.append)

        local_dir = tmp_path / "downloads"
        started = asyncio.Event()
        gate = asyncio.Event()
        call_count = [0]

        async def _mux_with_pause(**kwargs):
            tid = kwargs["task_id"]
            tdir = tmp_path / "ingest_temp" / tid
            tdir.mkdir(parents=True, exist_ok=True)
            call_count[0] += 1
            if call_count[0] == 1:
                (tdir / "video.part").write_bytes(b"HALF_DONE")
                started.set()
                await gate.wait()
            out_file = tdir / "Resumed Clip.mp4"
            # Verify .part from paused run survived!
            assert (tdir / "video.part").is_file()
            out_file.write_bytes(b"COMPLETED_MP4")
            return {
                "success": True,
                "task_dir": str(tdir),
                "output_path": str(out_file),
                "output_paths": [str(out_file)],
                "container": "mp4",
                "external_srt_paths": [],
            }

        svc.ytdlp_pipeline.download_and_mux = _mux_with_pause
        res = await svc.enqueue_web_ingest(
            url="https://www.youtube.com/watch?v=resumable",
            strategy="ytdlp_mux",
            title="Resumed Clip",
            save_mode="local",
            local_dir=str(local_dir),
            allow_duplicate=True,
        )
        tid = res["task_id"]
        await started.wait()

        # Pause preserves .part files and keeps task recoverable
        await svc.pause_ingest_task(tid)
        paused_task = svc._active_ingest_tasks.get(tid)
        if paused_task is not None:
            await asyncio.gather(paused_task, return_exceptions=True)

        assert svc.queue_repo.get_main_task_status(tid) == "paused"
        assert (tmp_path / "ingest_temp" / tid / "video.part").is_file()

        # Seed a dead orphan folder + verify startup_cleanup preserves paused task dir
        orphan = tmp_path / "ingest_temp" / "ingest_orphan_dead"
        orphan.mkdir(parents=True, exist_ok=True)
        cleanup_res = svc.startup_cleanup()
        assert cleanup_res["temp_dirs_removed"] == 1
        assert not orphan.exists()
        assert (tmp_path / "ingest_temp" / tid / "video.part").is_file()

        # Resume reuses the same task_id and succeeds
        resumed = await svc.resume_or_retry_ingest_task(tid)
        assert resumed["success"] is True and resumed["task_id"] == tid
        await svc._active_ingest_tasks[tid]
        assert (local_dir / "Resumed Clip.mp4").read_bytes() == b"COMPLETED_MP4"
        assert svc.queue_repo.get_main_task_status(tid) == "completed"

        # Failure persists diagnostic log_tail & preserves partial files for retry
        async def _failing_mux(**kwargs):
            tdir = tmp_path / "ingest_temp" / kwargs["task_id"]
            tdir.mkdir(parents=True, exist_ok=True)
            (tdir / "failed.part").write_bytes(b"PARTIAL")
            return {
                "success": False,
                "error_code": ErrorCode.TASK_FAILED,
                "detail": "HTTP Error 429",
                "log_tail": "ERROR: HTTP Error 429: Too Many Requests",
            }

        svc.ytdlp_pipeline.download_and_mux = _failing_mux
        f_res = await svc.enqueue_web_ingest(
            url="https://www.youtube.com/watch?v=failme",
            strategy="ytdlp_mux",
            title="Fail Me",
            save_mode="local",
            local_dir=str(local_dir),
            allow_duplicate=True,
        )
        f_tid = f_res["task_id"]
        await svc._active_ingest_tasks[f_tid]
        assert svc.queue_repo.get_main_task_status(f_tid) == "failed"
        assert (tmp_path / "ingest_temp" / f_tid / "failed.part").is_file()
        log_res = svc.get_ingest_task_log(f_tid)
        assert log_res["success"] is True
        assert "HTTP Error 429" in log_res["log"]


class TestYtDlpLargeMetadataAndPlaylistFlags:
    @pytest.mark.asyncio
    async def test_run_subprocess_handles_single_line_over_150kib(self):
        """Real subprocess stdout lines >64 KiB must decode cleanly without StreamReader ValueError."""
        pipeline = YtDlpIngestPipeline(ytdlp_manager=YtDlpManager())
        script = "import json; print(json.dumps({'title': 'BigVideo', 'blob': 'x' * 160000, 'formats': []}))"

        rc, out_txt, err_txt = await pipeline._run_subprocess([sys.executable, "-c", script])
        assert rc == 0
        assert err_txt == ""
        parsed = json.loads(out_txt)
        assert len(parsed["blob"]) == 160_000

        seen_lines = []
        rc2, out_txt2, _ = await pipeline._run_subprocess_streaming(
            [sys.executable, "-c", script],
            line_callback=seen_lines.append,
        )
        assert rc2 == 0
        assert len(seen_lines) == 1
        assert len(json.loads(out_txt2)["blob"]) == 160_000

    @pytest.mark.asyncio
    async def test_parse_metadata_prefers_no_playlist_for_watch_and_mix_urls(self, tmp_path):
        ytdlp_fake = tmp_path / "yt-dlp.exe"
        ytdlp_fake.write_bytes(b"MZ")
        mgr = YtDlpManager()
        mgr.get_ytdlp_path = lambda: str(ytdlp_fake)
        mgr.get_deno_path = lambda: None
        pipeline = YtDlpIngestPipeline(ytdlp_manager=mgr)

        recorded_cmds = []

        async def _capture(cmd, cwd=None):
            recorded_cmds.append(list(cmd))
            return (
                0,
                json.dumps(
                    {
                        "title": "Demo",
                        "formats": [
                            {"format_id": "18", "ext": "mp4", "vcodec": "avc1", "acodec": "mp4a", "height": 360}
                        ],
                    }
                ),
                "",
            )

        pipeline._run_subprocess = _capture

        for single_url in (
            "https://www.youtube.com/watch?v=xYmwCRrMLSI&list=RDxYmwCRrMLSI&start_radio=1",
            "https://www.youtube.com/shorts/xYmwCRrMLSI",
            "https://youtu.be/xYmwCRrMLSI?list=PL123",
        ):
            res = await pipeline.parse_metadata(single_url)
            assert res["success"] is True
            assert len(res["formats"]) == 1
            cmd = recorded_cmds[-1]
            assert "--no-playlist" in cmd
            assert "--flat-playlist" not in cmd

        res_pl = await pipeline.parse_metadata("https://www.youtube.com/playlist?list=PL123")
        assert res_pl["success"] is True
        cmd_pl = recorded_cmds[-1]
        assert "--flat-playlist" in cmd_pl
        assert "--no-playlist" not in cmd_pl

    @pytest.mark.asyncio
    async def test_parse_metadata_timeout_terminates_subprocess_cleanly(self, tmp_path):
        ytdlp_fake = tmp_path / "yt-dlp.exe"
        ytdlp_fake.write_bytes(b"MZ")
        mgr = YtDlpManager()
        mgr.get_ytdlp_path = lambda: str(ytdlp_fake)
        mgr.get_deno_path = lambda: None
        pipeline = YtDlpIngestPipeline(ytdlp_manager=mgr)
        pipeline.METADATA_PARSE_TIMEOUT_SEC = 0.2

        orig_build = pipeline._build_ytdlp_base_cmd
        pipeline._build_ytdlp_base_cmd = lambda *_a, **_kw: [sys.executable, "-c", "import time; time.sleep(10)"]
        try:
            res = await pipeline.parse_metadata("https://www.youtube.com/watch?v=slow")
        finally:
            pipeline._build_ytdlp_base_cmd = orig_build

        assert res["success"] is False
        assert res["error_code"] == ErrorCode.INGEST_PARSE_FAILED
        assert res["detail"] == "timeout"
        assert len(pipeline._active_procs) == 0


class TestAllSiteParsingAndRoutingRules:
    def test_manifest_classification_and_expanded_platform_coverage(self):
        hls = IngestUrlRouter.classify("https://cdn.example.com/hls/master.m3u8?token=1")
        mpd = IngestUrlRouter.classify("https://cdn.example.com/dash/stream.mpd")
        mp4 = IngestUrlRouter.classify("https://cdn.example.com/movie.mp4?token=1")
        assert hls["route"] == "direct_ingest"
        assert hls["is_direct_file"] is False and hls["is_stream_manifest"] is True
        assert mpd["route"] == "direct_ingest"
        assert mpd["is_direct_file"] is False and mpd["is_stream_manifest"] is True
        assert mp4["route"] == "direct_ingest"
        assert mp4["is_direct_file"] is True and mp4["is_stream_manifest"] is False

        playable_urls = [
            "https://www.instagram.com/reel/Cxyz123/",
            "https://www.instagram.com/p/Cxyz123/",
            "https://fb.watch/abc123/",
            "https://www.facebook.com/watch/?v=123456",
            "https://www.reddit.com/r/videos/comments/abc123/demo/",
            "https://v.redd.it/xyz123",
            "https://www.threads.net/@user/post/Cxyz",
            "https://vm.tiktok.com/ZM12345/",
            "https://vt.tiktok.com/ZS12345/",
            "https://www.twitch.tv/shroud",
            "https://kick.com/xqc",
            "https://www.bilibili.com/cheese/play/ep12345",
            "https://live.bilibili.com/21452505",
            "https://vimeo.com/channels/staffpicks/1234567",
            "https://nico.ms/sm9",
            "https://ani.gamer.com.tw/animevideo.php?sn=12345",
            "https://www.ted.com/talks/example_talk",
            "https://v.douyin.com/iRNabc/",
            "https://weibo.com/tv/show/1034:123456",
            "https://soundcloud.com/artist/track-name",
            "https://on.soundcloud.com/abcde",
        ]
        for url in playable_urls:
            assert IngestUrlRouter.is_playable_platform_page(url) is True, f"Expected playable: {url}"

        non_playable_urls = [
            "https://www.twitch.tv/directory",
            "https://soundcloud.com/discover/sets",
            "https://soundcloud.com/you/likes",
            "https://kick.com/browse",
            "https://www.instagram.com/",
            "https://www.reddit.com/",
        ]
        for url in non_playable_urls:
            assert IngestUrlRouter.is_playable_platform_page(url) is False, f"Expected non-playable: {url}"

    def test_normalize_url_strips_mix_radio_and_social_tracking_params(self):
        yt_mix = IngestUrlRouter.normalize_url(
            "https://www.youtube.com/watch?v=xYmwCRrMLSI&list=RDxYmwCRrMLSI&start_radio=1&pp=oAcB&feature=youtu.be"
        )
        assert yt_mix == "https://www.youtube.com/watch?v=xYmwCRrMLSI"

        yt_pl = IngestUrlRouter.normalize_url("https://www.youtube.com/watch?v=abc&list=PL999&si=track")
        assert "v=abc" in yt_pl and "list=PL999" in yt_pl and "si=" not in yt_pl

        x_url = IngestUrlRouter.normalize_url("https://x.com/user/status/123456?s=20&t=abcdef")
        assert x_url == "https://x.com/user/status/123456"

        bili_url = IngestUrlRouter.normalize_url("https://www.bilibili.com/video/BV1xx?p=2&buvid=xyz&share_source=copy")
        assert bili_url == "https://www.bilibili.com/video/BV1xx?p=2"

    @pytest.mark.asyncio
    async def test_m3u8_parse_url_routes_to_ytdlp_and_download_adds_no_playlist(self, in_memory_db, tmp_path):
        settings = SettingsManager(settings_dir=str(tmp_path / "cfg"))
        settings.set("ingestTempDir", str(tmp_path / "ingest_temp"))
        svc = IngestService(
            shared_state=SharedState(),
            main_db=in_memory_db.main_db,
            forward_db=in_memory_db.forward_db,
            transfer_db=in_memory_db.transfer_db,
            transfer_service=None,
            vendor_manager=None,
            metadata_manager=None,
            settings_manager=settings,
        )
        fake_bin = tmp_path / "yt-dlp.exe"
        fake_bin.write_bytes(b"MZ")
        svc.ytdlp_manager.get_ytdlp_path = lambda: str(fake_bin)
        svc.ytdlp_manager.get_deno_path = lambda: None

        preflight_called = []
        svc.stream_pipeline.preflight = AsyncMock(side_effect=lambda *a, **kw: preflight_called.append(True))
        svc.ytdlp_pipeline.parse_metadata = AsyncMock(
            return_value={
                "success": True,
                "title": "HLS Stream",
                "formats": [{"format_id": "1080p", "ext": "mp4", "height": 1080, "vcodec": "avc1", "acodec": "mp4a"}],
            }
        )

        res = await svc.parse_url("https://cdn.example.com/live/master.m3u8?token=abc")
        assert res["success"] is True
        assert res["strategy"] == "sniffed_hls"
        assert not preflight_called

        # Verify download_and_mux attaches --no-playlist for single watch/bili URLs unless requires_playlist_items=True
        fake_ff = tmp_path / "ffmpeg.exe"
        fake_ff.write_bytes(b"MZ")
        svc.ytdlp_pipeline.get_ffmpeg_exe = lambda: str(fake_ff)
        seen_dl_cmds = []

        async def _fake_stream(cmd, cwd=None, line_callback=None):
            seen_dl_cmds.append(list(cmd))
            out_tpl = cmd[cmd.index("-o") + 1]
            out_f = Path(out_tpl.replace("%(ext)s", "mp4"))
            out_f.parent.mkdir(parents=True, exist_ok=True)
            out_f.write_bytes(b"MP4")
            return 0, f"{out_f}\n", ""

        svc.ytdlp_pipeline._run_subprocess_streaming = _fake_stream
        await svc.ytdlp_pipeline.download_and_mux(
            task_id="dl_mix",
            url="https://www.youtube.com/watch?v=xYmwCRrMLSI&list=RDxYmwCRrMLSI&start_radio=1",
        )
        assert "--no-playlist" in seen_dl_cmds[-1]
        await svc.ytdlp_pipeline.download_and_mux(
            task_id="dl_pl_item",
            url="https://www.youtube.com/watch?v=xYmwCRrMLSI&list=PL123",
            playlist_position=2,
            requires_playlist_items=True,
        )
        assert "--playlist-items" in seen_dl_cmds[-1]
        assert "--no-playlist" not in seen_dl_cmds[-1]

    @pytest.mark.asyncio
    async def test_stream_preflight_head_error_falls_back_to_range_get(self):
        async def _range_get(request):
            return web.Response(
                status=206,
                body=b"A",
                headers={"Content-Range": "bytes 0-0/4096", "Accept-Ranges": "bytes"},
            )

        async def _reset_head(request):
            raise web.HTTPMethodNotAllowed(method="HEAD", allowed_methods=["GET"])

        app = web.Application()
        app.router.add_get("/file.mp4", _range_get)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]

        pipe = StreamIngestPipeline(
            shared_state=SharedState(), main_db=None, transfer_db=None, upload_strategy=None, metadata_manager=None
        )
        try:
            async with aiohttp.ClientSession() as sess:
                orig_head = sess.head
                sess.head = MagicMock(side_effect=aiohttp.ClientConnectionError("HEAD reset"))
                try:
                    pre = await pipe.preflight(f"http://127.0.0.1:{port}/file.mp4", session=sess)
                finally:
                    sess.head = orig_head
            assert pre["eligible"] is True
            assert pre["content_length"] == 4096
            assert pre["accept_ranges"] is True
        finally:
            await runner.cleanup()

    def test_format_catalog_audio_only_site_and_no_audio_track_fallback(self):
        from core_app.presentation.native_ui.workspace.format_catalog import build_format_options

        sc_opts = build_format_options(
            [{"format_id": "hls_opus_128", "ext": "opus", "vcodec": "none", "acodec": "opus", "abr": 128}],
            track_mode="av",
        )
        assert len(sc_opts) >= 2
        assert all(opt["track_mode"] == "audio" and opt["vcodec"] == "none" for opt in sc_opts)

        no_audio_site_opts = build_format_options(
            [{"format_id": "v720", "ext": "mp4", "height": 720, "vcodec": "avc1", "acodec": "none"}],
            track_mode="av",
        )
        custom_opt = next(o for o in no_audio_site_opts if "720p" in o["label"])
        assert custom_opt["format_id"] == "v720+bestaudio/v720"
        assert "/best" not in custom_opt["format_id"]


class TestMseCaptureAndMuxPipeline:
    def test_parse_mse_mime_and_session_track_selection_and_drm_abort(self, tmp_path):
        from core_app.application.ingest import MseCaptureSession, parse_mse_mime

        assert parse_mse_mime('video/mp4; codecs="avc1.640028"') == ("video", ".mp4", "avc1.640028")
        assert parse_mse_mime('audio/mp4; codecs="mp4a.40.2"') == ("audio", ".m4a", "mp4a.40.2")
        assert parse_mse_mime('video/webm; codecs="vp9"') == ("video", ".webm", "vp9")
        assert parse_mse_mime('audio/webm; codecs="opus"') == ("audio", ".webm", "opus")

        sess = MseCaptureSession("s1", tmp_path, page_url="https://stream.example.com/live", title="Live Clip")
        assert sess.append_chunk("t_1", 'video/mp4; codecs="avc1.4d401f"', b"V1" * 100) is True
        assert sess.append_chunk("t_2", 'audio/mp4; codecs="mp4a.40.2"', b"A1" * 40) is True
        st = sess.get_stats()
        assert st["video_bytes"] == 200
        assert st["audio_bytes"] == 80
        assert st["total_bytes"] == 280

        inputs, vc, ac = sess.select_tracks_for_mux()
        assert len(inputs) == 2
        assert vc == "avc1.4d401f" and ac == "mp4a.40.2"

        # MAX_TOTAL_BYTES cap prevents oversized append
        sess.MAX_TOTAL_BYTES = 300
        assert sess.append_chunk("t_1", 'video/mp4; codecs="avc1.4d401f"', b"Z" * 50) is False

        # DRM abort wipes staged temp directory and rejects subsequent chunks
        assert sess.session_dir.is_dir()
        sess.abort_for_drm("widevine")
        assert sess.drm_aborted is True
        assert not sess.session_dir.exists()
        assert sess.append_chunk("t_1", 'video/mp4; codecs="avc1.4d401f"', b"NEW") is False

    @pytest.mark.asyncio
    async def test_mux_mse_session_and_ingest_service_local_save_cleanup(self, in_memory_db, tmp_path):
        from core_app.application.ingest import MseCaptureSession, mux_mse_session

        settings = SettingsManager(settings_dir=str(tmp_path / "cfg"))
        settings.set("ingestTempDir", str(tmp_path / "ingest_temp"))
        svc = IngestService(
            shared_state=SharedState(),
            main_db=in_memory_db.main_db,
            forward_db=in_memory_db.forward_db,
            transfer_db=in_memory_db.transfer_db,
            transfer_service=None,
            vendor_manager=None,
            metadata_manager=None,
            settings_manager=settings,
        )
        fake_ff = tmp_path / "ffmpeg.exe"
        fake_ff.write_bytes(b"MZ")
        svc.ytdlp_pipeline.get_ffmpeg_exe = lambda: str(fake_ff)

        seen_cmds = []

        async def _fake_ff_stream(cmd, cwd=None, line_callback=None):
            seen_cmds.append(list(cmd))
            out_path = Path(cmd[-1])
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(b"MUXED_LOSSLESS_OUT")
            return 0, "", ""

        svc.ytdlp_pipeline._run_subprocess_streaming = _fake_ff_stream

        # VP9 + Opus chooses .mkv lossless container
        sess_mkv = MseCaptureSession(
            "s_mkv", tmp_path / "ingest_temp", page_url="https://v.example.com/1", title="VP9 Test"
        )
        sess_mkv.append_chunk("t_1", 'video/webm; codecs="vp9"', b"VP9DATA")
        sess_mkv.append_chunk("t_2", 'audio/webm; codecs="opus"', b"OPUSDATA")
        res_mkv = await mux_mse_session(sess_mkv, svc.ytdlp_pipeline, output_stem="VP9 Test")
        assert res_mkv["success"] is True and res_mkv["container"] == "mkv"
        assert "-c:v" in seen_cmds[-1] and "copy" in seen_cmds[-1]
        sess_mkv.cleanup()

        # Full enqueue_mse_mux_ingest saves lossless .mp4 locally and cleans up staging dir
        local_dir = tmp_path / "downloads"
        sess_mp4 = MseCaptureSession(
            "s_mp4", tmp_path / "ingest_temp", page_url="https://v.example.com/2", title="MP4 Capture"
        )
        sess_mp4.append_chunk("t_1", 'video/mp4; codecs="avc1.640028"', b"AVC1")
        sess_mp4.append_chunk("t_2", 'audio/mp4; codecs="mp4a.40.2"', b"AAC1")
        enq = await svc.enqueue_mse_mux_ingest(
            sess_mp4,
            save_mode="local",
            local_dir=str(local_dir),
            title="My MSE Movie",
        )
        assert enq["success"] is True and enq["strategy"] == "mse_capture"
        await svc._active_ingest_tasks[enq["task_id"]]
        assert (local_dir / "My MSE Movie.mp4").read_bytes() == b"MUXED_LOSSLESS_OUT"
        assert not sess_mp4.session_dir.exists()

        # DRM-aborted session must be refused immediately
        sess_drm = MseCaptureSession("s_drm", tmp_path / "ingest_temp")
        sess_drm.abort_for_drm("widevine")
        res_drm = await svc.enqueue_mse_mux_ingest(sess_drm, save_mode="local", local_dir=str(local_dir))
        assert res_drm["success"] is False and res_drm["error_code"] == ErrorCode.INGEST_DRM_UNSUPPORTED


class TestUploadReviewFixes:
    @pytest.mark.asyncio
    async def test_stream_dispatch_offloads_add_progress_part_and_drains(self, in_memory_db):
        import threading

        state = SharedState()
        state.api_id = 1
        state.group_id = -100111
        state.active_group_index = 1
        state.group_id_map = {1: -100111}
        state.client = MagicMock(is_connected=MagicMock(return_value=True))

        pipeline = StreamIngestPipeline(state, in_memory_db.main_db, in_memory_db.transfer_db, MagicMock(), MagicMock())
        loop_thread_id = threading.get_ident()
        observed_threads: list[int] = []
        recorded_parts: list[tuple[str, int, int, str]] = []

        def _spy_add(task_id, part_num, msg_id, part_hash):
            observed_threads.append(threading.get_ident())
            recorded_parts.append((task_id, part_num, msg_id, part_hash))

        pipeline.queue_repo.add_progress_part = _spy_add

        async def _fake_dispatch(*_args, chunk_callback=None, **_kwargs):
            chunk_callback(1, (1 << 32) | 10, "hash_1")
            chunk_callback(2, (1 << 32) | 11, "hash_2")
            return [[1, (1 << 32) | 10, "hash_1"], [2, (1 << 32) | 11, "hash_2"]]

        uploaded_parts: list[list] = []
        with patch(
            "core_app.application.transfer.dispatcher.TransferDispatcher.dispatch_upload_stream",
            side_effect=_fake_dispatch,
        ):
            res = await pipeline._dispatch_response_stream(
                task_id="stream_offload_test",
                response=MagicMock(),
                virtual_hash="a" * 64,
                total_size=16,
                start_part_num=1,
                resume_context=[],
                progress_callback=None,
                uploaded_parts=uploaded_parts,
            )

        assert len(res) == 2
        assert len(uploaded_parts) == 2
        # All DB writes must have completed on a worker thread before returning.
        assert len(recorded_parts) == 2
        assert all(tid != loop_thread_id for tid in observed_threads)

    @pytest.mark.asyncio
    async def test_external_only_invalid_thumbnail_skips_local_fallbacks(self):
        us = UploadStrategy(MagicMock())
        with (
            patch(
                "core_app.application.preview.image.viewer.ImagePreviewer.generate_preview_and_thumbnail"
            ) as img_mock,
            patch(
                "core_app.application.file_system.thumbnail.video_generator.VideoThumbnailGenerator.generate"
            ) as vid_mock,
            patch.object(UploadStrategy, "_generate_pdf_preview_async", new_callable=AsyncMock) as pdf_mock,
        ):
            for name in ("photo.jpg", "video.mp4", "doc.pdf"):
                thumb, prev, doc_task = await us._generate_upload_previews(
                    name,
                    external_thumb_bytes=b"not-a-valid-image",
                    external_only=True,
                )
                assert (thumb, prev, doc_task) == (None, None, None)

        img_mock.assert_not_called()
        vid_mock.assert_not_called()
        pdf_mock.assert_not_called()

    @pytest.mark.asyncio
    async def test_thumbnail_prefetch_redacts_url_credentials_and_query_tokens(self, caplog):
        import logging
        from core_app.core.utils import sanitize_url_for_log

        assert sanitize_url_for_log("https://user:secret@cdn.example.com:8443/thumb.jpg?token=abc123#frag") == (
            "https://cdn.example.com:8443/thumb.jpg"
        )
        assert sanitize_url_for_log("not-a-valid-url") == "<redacted-url>"

        pipeline = YtDlpIngestPipeline(MagicMock())
        fake_session = MagicMock()
        fake_session.get = MagicMock(side_effect=RuntimeError("boom"))
        with caplog.at_level(logging.DEBUG, logger="core_app.application.ingest.ytdlp_ingest"):
            result = await pipeline.download_thumbnail_bytes(
                "https://alice:hunter2@media.example.com/img.webp?sig=TOPSECRET",
                session=fake_session,
            )
        assert result is None
        log_text = caplog.text
        assert "https://media.example.com/img.webp" in log_text
        assert "TOPSECRET" not in log_text
        assert "hunter2" not in log_text


class TestStreamAndForwardIngestFormatVer:
    @staticmethod
    def _make_box(box_type: bytes, payload: bytes) -> bytes:
        import struct

        return struct.pack(">I", 8 + len(payload)) + box_type + payload

    @pytest.mark.asyncio
    async def test_stream_ingest_subblock_faststart_moov_after_mdat_single_and_non_video(self, in_memory_db):
        from core_app.core import crypto_handler as cr
        from core_app.core.app_info import APP_VERSION

        main_db = in_memory_db.main_db
        tdb = in_memory_db.transfer_db
        root_id = (
            main_db._get_conn()
            .execute("SELECT id FROM folders WHERE parent_id IS NULL AND name = 'TDrive'")
            .fetchone()["id"]
        )
        test_chunk_size = 64 * 1024
        fast_head = self._make_box(b"ftyp", b"isom\x00\x00\x00\x00isom") + self._make_box(b"moov", b"m" * 32)
        fast_payload = fast_head + b"d" * (test_chunk_size * 2 + 128 - len(fast_head))
        slow_head = self._make_box(b"ftyp", b"isom\x00\x00\x00\x00isom") + self._make_box(b"mdat", b"d" * 64)
        slow_payload = slow_head + b"e" * (test_chunk_size * 2 + 128 - len(slow_head))
        single_payload = fast_head + b"s" * 128
        doc_payload = b"PDFDATA" * 1024

        files = {
            "/fast.mp4": fast_payload,
            "/slow.mp4": slow_payload,
            "/single.mp4": single_payload,
            "/notes.pdf": doc_payload,
        }

        async def handle_req(request: web.Request):
            body = files[request.path]
            if request.method == "HEAD":
                return web.Response(
                    status=200,
                    headers={"Content-Length": str(len(body)), "Accept-Ranges": "bytes", "ETag": '"e1"'},
                )
            rng = request.headers.get("Range")
            if rng:
                start = int(rng.replace("bytes=", "").rstrip("-"))
                slice_body = body[start:]
                return web.Response(
                    status=206,
                    body=slice_body,
                    headers={
                        "Content-Range": f"bytes {start}-{len(body) - 1}/{len(body)}",
                        "Content-Length": str(len(slice_body)),
                        "ETag": '"e1"',
                    },
                )
            return web.Response(
                status=200,
                body=body,
                headers={"Content-Length": str(len(body)), "Accept-Ranges": "bytes", "ETag": '"e1"'},
            )

        app = web.Application()
        for path in files:
            app.router.add_route("*", path, handle_req)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]

        try:
            state = SharedState()
            state.api_id = 1
            state.group_id = -100111
            state.active_group_index = 1
            state.group_id_map = {1: -100111}
            state.client = MagicMock(is_connected=MagicMock(return_value=True))

            uploaded_by_mid: dict[int, bytes] = {}
            next_mid = [1000]

            async def fake_upload_chunk(_client, _gid, part_bytes, _part_hash, progress_cb=None):
                mid = next_mid[0]
                next_mid[0] += 1
                uploaded_by_mid[mid] = part_bytes
                return SimpleNamespace(id=mid)

            mm = MagicMock()
            mm.process_file_transfer = AsyncMock()
            upload_strategy = MagicMock()
            upload_strategy.delete_orphan_messages = AsyncMock(return_value=True)
            upload_strategy._generate_upload_previews = AsyncMock(return_value=(None, None, None))
            pipeline = StreamIngestPipeline(state, main_db, tdb, upload_strategy, mm)

            def _get_ver(fid: int):
                return (
                    main_db._get_conn()
                    .execute("SELECT format_ver FROM files WHERE id = ?", (fid,))
                    .fetchone()["format_ver"]
                )

            with (
                patch.object(fp, "CHUNK_SIZE", test_chunk_size),
                patch(
                    "core_app.infrastructure.telegram.telegram_comms.upload_single_chunk",
                    side_effect=fake_upload_chunk,
                ),
            ):
                # faststart multi-chunk MP4
                res_fast = await pipeline.run_stream_ingest(
                    "t_fast", f"http://127.0.0.1:{port}/fast.mp4", root_id, "fast.mp4"
                )
                assert res_fast["success"] is True
                assert _get_ver(res_fast["file_id"]) == APP_VERSION
                meta_fast = mm.process_file_transfer.call_args.kwargs["metadata"]
                assert meta_fast["moov"] == "faststart"
                assert meta_fast["sb_parts"] == [1]
                assert "sb_v" not in meta_fast
                part_to_bytes = {p[0]: uploaded_by_mid[p[1] & 0xFFFFFFFF] for p in res_fast["parts"]}
                assert cr.is_subblocked_payload(part_to_bytes[1]) is True
                assert cr.is_subblocked_payload(part_to_bytes[2]) is False
                assert cr.is_subblocked_payload(part_to_bytes[3]) is False

                # moov_after_mdat multi-chunk MP4
                res_slow = await pipeline.run_stream_ingest(
                    "t_slow", f"http://127.0.0.1:{port}/slow.mp4", root_id, "slow.mp4"
                )
                assert res_slow["success"] is True
                assert _get_ver(res_slow["file_id"]) == APP_VERSION
                meta_slow = mm.process_file_transfer.call_args.kwargs["metadata"]
                assert meta_slow["moov"] == "moov_after_mdat"
                assert meta_slow["sb_parts"] == [1, 3]
                assert "sb_v" not in meta_slow
                part_to_bytes_slow = {p[0]: uploaded_by_mid[p[1] & 0xFFFFFFFF] for p in res_slow["parts"]}
                assert cr.is_subblocked_payload(part_to_bytes_slow[1]) is True
                assert cr.is_subblocked_payload(part_to_bytes_slow[2]) is False
                assert cr.is_subblocked_payload(part_to_bytes_slow[3]) is True

                # Single-chunk MP4
                res_single = await pipeline.run_stream_ingest(
                    "t_single", f"http://127.0.0.1:{port}/single.mp4", root_id, "single.mp4"
                )
                assert res_single["success"] is True
                assert _get_ver(res_single["file_id"]) == APP_VERSION
                meta_single = mm.process_file_transfer.call_args.kwargs["metadata"]
                assert meta_single["sb_parts"] == [1]
                assert "sb_v" not in meta_single

                # Non-video stream ingest
                res_doc = await pipeline.run_stream_ingest(
                    "t_doc", f"http://127.0.0.1:{port}/notes.pdf", root_id, "notes.pdf"
                )
                assert res_doc["success"] is True
                assert _get_ver(res_doc["file_id"]) == APP_VERSION
                meta_doc = mm.process_file_transfer.call_args.kwargs["metadata"]
                assert "sb_parts" not in meta_doc
                assert "sb_v" not in meta_doc

                # Resume with persisted moov & sb_parts preserves format_ver=APP_VERSION
                qrepo = QueueRepository(tdb)
                qrepo.create_main_task(
                    {
                        "task_id": "t_res_ok",
                        "type": "web_ingest",
                        "is_folder": False,
                        "status": "paused",
                        "total_size": len(fast_payload),
                        "created_at": 1.0,
                        "updated_at": 1.0,
                        "local_path": "stream://t_res_ok",
                        "remote_id": root_id,
                    }
                )
                qrepo.create_sub_tasks_bulk(
                    [
                        {
                            "sub_task_id": "t_res_ok",
                            "main_task_id": "t_res_ok",
                            "status": "paused",
                            "local_path": "stream://t_res_ok",
                            "remote_id": root_id,
                            "total_size": len(fast_payload),
                            "file_hash": "a" * 64,
                            "file_details": {
                                "virtual_hash": "a" * 64,
                                "resume_etag": '"e1"',
                                "resume_content_length": len(fast_payload),
                                "moov": "faststart",
                                "sb_parts": [1],
                            },
                        }
                    ]
                )
                qrepo.add_progress_part("t_res_ok", 1, (1 << 32) | 50, "h1")
                res_ok = await pipeline.run_stream_ingest(
                    "t_res_ok", f"http://127.0.0.1:{port}/fast.mp4", root_id, "fast_resumed.mp4"
                )
                assert res_ok["success"] is True
                assert _get_ver(res_ok["file_id"]) == APP_VERSION
                meta_res_ok = mm.process_file_transfer.call_args.kwargs["metadata"]
                assert meta_res_ok["moov"] == "faststart"
                assert meta_res_ok["sb_parts"] == [1]

                # Resume of legacy paused task without chunk 1 provenance leaves format_ver=None
                qrepo.create_main_task(
                    {
                        "task_id": "t_res_legacy",
                        "type": "web_ingest",
                        "is_folder": False,
                        "status": "paused",
                        "total_size": len(fast_payload),
                        "created_at": 1.0,
                        "updated_at": 1.0,
                        "local_path": "stream://t_res_legacy",
                        "remote_id": root_id,
                    }
                )
                qrepo.create_sub_tasks_bulk(
                    [
                        {
                            "sub_task_id": "t_res_legacy",
                            "main_task_id": "t_res_legacy",
                            "status": "paused",
                            "local_path": "stream://t_res_legacy",
                            "remote_id": root_id,
                            "total_size": len(fast_payload),
                            "file_hash": "b" * 64,
                            "file_details": {
                                "virtual_hash": "b" * 64,
                                "resume_etag": '"e1"',
                                "resume_content_length": len(fast_payload),
                            },
                        }
                    ]
                )
                qrepo.add_progress_part("t_res_legacy", 1, (1 << 32) | 51, "h1")
                res_legacy = await pipeline.run_stream_ingest(
                    "t_res_legacy", f"http://127.0.0.1:{port}/fast.mp4", root_id, "fast_legacy.mp4"
                )
                assert res_legacy["success"] is True
                assert _get_ver(res_legacy["file_id"]) is None
        finally:
            await runner.cleanup()

    @pytest.mark.asyncio
    async def test_forward_ingest_stamps_format_ver(self, in_memory_db):
        from core_app.application.ingest.forward_ingest_service import ForwardIngestService
        from core_app.core.app_info import APP_VERSION

        main_db = in_memory_db.main_db
        fwd_db = in_memory_db.forward_db
        root_id = (
            main_db._get_conn()
            .execute("SELECT id FROM folders WHERE parent_id IS NULL AND name = 'TDrive'")
            .fetchone()["id"]
        )
        state = SharedState()
        state.client = MagicMock(is_connected=MagicMock(return_value=True))
        fake_msg = SimpleNamespace(
            id=42,
            chat_id=-100999,
            media=object(),
            chat=SimpleNamespace(noforwards=False),
            noforwards=False,
        )
        state.client.get_messages = AsyncMock(return_value=[fake_msg])
        state.client.forward_messages = AsyncMock(return_value=[SimpleNamespace(id=77)])
        svc = ForwardIngestService(state, main_db=main_db, forward_db=fwd_db)
        svc.forward_repo.register_channel(
            telegram_channel_id=-100888,
            channel_title="TDrive_Forward_Vault_1",
            channel_index=1,
            make_active=True,
        )

        meta = {
            "file_name": "fwd.mp4",
            "file_size": 1234,
            "media_type": "video",
            "tg_file_unique_id": "uniq_fwd_ver",
            "mime_type": "video/mp4",
            "duration_sec": 10.0,
            "width": 640,
            "height": 360,
        }
        with (
            patch.object(svc, "extract_media_metadata", return_value=meta),
            patch.object(svc, "_fetch_normalized_tg_thumbnail", AsyncMock(return_value=None)),
            patch.object(
                svc,
                "ensure_active_forward_channel",
                AsyncMock(return_value={"channel_index": 1, "telegram_channel_id": -100888}),
            ),
        ):
            res = await svc.ingest_telegram_message(state.client, -100999, 42, root_id)

        assert res["success"] is True
        row = main_db._get_conn().execute("SELECT format_ver FROM files WHERE id = ?", (res["file_id"],)).fetchone()
        assert row["format_ver"] == APP_VERSION
