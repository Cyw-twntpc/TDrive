"""Regression tests covering web ingest, SOCKS5 proxy, Telegram browser, and forwarded preview fixes."""

import asyncio
import os
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from telethon.tl.types import (
    InputMessagesFilterDocument,
    InputMessagesFilterMusic,
    InputMessagesFilterPhotos,
    InputMessagesFilterVideo,
    InputMessagesFilterVoice,
)

from core_app.application.file_system.preview_service import PreviewService
from core_app.application.ingest.ingest_service import IngestService
from core_app.application.ingest.proxy_utils import (
    create_aiohttp_session,
    http_proxy_kwargs,
    is_socks_proxy,
    normalize_socks_url,
)
from core_app.application.ingest.telegram_browser_service import TelegramBrowserService
from core_app.application.ingest.web_ingest_runner import WebIngestRunnerMixin
from core_app.application.transfer.strategies.download_strategy import DownloadStrategy
from core_app.core.errors import ErrorCode
from core_app.core.settings_manager import SettingsManager
from core_app.core.shared_state import SharedState
from core_app.infrastructure.database.forward_db import ForwardRepository
from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository
from core_app.infrastructure.database.transfer_db.queue_repository import QueueRepository
from core_app.presentation.web_bridge.media_playback_coordinator import MediaPlaybackCoordinator


async def _aiter(items):
    for item in items:
        yield item


def _make_ingest_service(tmp_path: Path, in_memory_db, transfer_db, transfer_service=None):
    state = SharedState()
    state.api_id = 12345
    state.group_id = -100111
    state.is_logged_in = True
    settings = SettingsManager(settings_dir=str(tmp_path), settings_filename="settings.json")
    settings.set("ingestTempDir", str(tmp_path / "ingest_temp"))
    vendor_mgr = MagicMock()
    vendor_mgr.is_installed.return_value = True
    vendor_mgr.get_component_path.return_value = str(tmp_path / "ffmpeg")
    svc = IngestService(
        shared_state=state,
        main_db=in_memory_db["main_db"],
        forward_db=in_memory_db["forward_db"],
        transfer_db=transfer_db,
        transfer_service=transfer_service,
        vendor_manager=vendor_mgr,
        metadata_manager=MagicMock(),
        settings_manager=settings,
    )
    return svc, state


class TestSocksProxyHelpers:
    def test_scheme_detection_and_normalization(self):
        assert is_socks_proxy("socks5://127.0.0.1:1080") is True
        assert is_socks_proxy("socks5h://user:pw@127.0.0.1:1080") is True
        assert is_socks_proxy("socks4a://127.0.0.1:1080") is True
        assert is_socks_proxy("http://127.0.0.1:8080") is False
        assert is_socks_proxy("") is False

        assert normalize_socks_url("socks5h://user:pw@127.0.0.1:1080") == (
            "socks5://user:pw@127.0.0.1:1080",
            True,
        )
        assert normalize_socks_url("socks4a://127.0.0.1:1080") == ("socks4://127.0.0.1:1080", True)
        assert normalize_socks_url("socks5://127.0.0.1:1080") == ("socks5://127.0.0.1:1080", False)

        assert http_proxy_kwargs("socks5h://127.0.0.1:1080") == {}
        assert http_proxy_kwargs("http://127.0.0.1:8080") == {"proxy": "http://127.0.0.1:8080"}

    @pytest.mark.asyncio
    async def test_create_aiohttp_session_uses_proxy_connector_for_socks5h(self):
        session, eff_proxy = create_aiohttp_session(
            "socks5h://127.0.0.1:1080",
            timeout=aiohttp.ClientTimeout(total=10),
        )
        try:
            assert eff_proxy == ""
            assert session.connector is not None
            assert session.connector.__class__.__name__ == "ProxyConnector"
        finally:
            await session.close()


class TestTelegramBrowserFiltersAndJump:
    @pytest.mark.asyncio
    async def test_server_side_filters_audio_merge_and_around_msg_id(self, in_memory_db):
        svc = TelegramBrowserService(
            SharedState(), main_db=in_memory_db["main_db"], forward_db=in_memory_db["forward_db"]
        )
        now = time.time()
        calls = []

        def _fake_iter_messages(chat_id, **kwargs):
            calls.append((chat_id, kwargs))
            flt = kwargs.get("filter")
            if isinstance(flt, InputMessagesFilterMusic):
                return _aiter(
                    [
                        SimpleNamespace(
                            id=50,
                            message="song",
                            date=now,
                            media=object(),
                            video=None,
                            audio=object(),
                            voice=None,
                            photo=None,
                            document=None,
                            file=SimpleNamespace(name="song.mp3", size=10, mime_type="audio/mpeg"),
                        ),
                        SimpleNamespace(
                            id=40,
                            message="song2",
                            date=now,
                            media=object(),
                            video=None,
                            audio=object(),
                            voice=None,
                            photo=None,
                            document=None,
                            file=SimpleNamespace(name="song2.mp3", size=10, mime_type="audio/mpeg"),
                        ),
                    ]
                )
            if isinstance(flt, InputMessagesFilterVoice):
                return _aiter(
                    [
                        SimpleNamespace(
                            id=45,
                            message="voice",
                            date=now,
                            media=object(),
                            video=None,
                            audio=None,
                            voice=object(),
                            photo=None,
                            document=None,
                            file=SimpleNamespace(name="voice.ogg", size=5, mime_type="audio/ogg"),
                        ),
                        SimpleNamespace(
                            id=40,
                            message="dup",
                            date=now,
                            media=object(),
                            video=None,
                            audio=object(),
                            voice=None,
                            photo=None,
                            document=None,
                            file=SimpleNamespace(name="song2.mp3", size=10, mime_type="audio/mpeg"),
                        ),
                    ]
                )
            if isinstance(flt, InputMessagesFilterVideo):
                return _aiter(
                    [
                        SimpleNamespace(
                            id=30,
                            message="vid",
                            date=now,
                            media=object(),
                            video=object(),
                            audio=None,
                            voice=None,
                            photo=None,
                            document=None,
                            file=SimpleNamespace(name="v.mp4", size=20, mime_type="video/mp4"),
                        )
                    ]
                )
            if isinstance(flt, InputMessagesFilterPhotos):
                return _aiter(
                    [
                        SimpleNamespace(
                            id=20,
                            message="pic",
                            date=now,
                            media=object(),
                            video=None,
                            audio=None,
                            voice=None,
                            photo=object(),
                            document=None,
                            file=SimpleNamespace(name="p.jpg", size=8, mime_type="image/jpeg"),
                        )
                    ]
                )
            if isinstance(flt, InputMessagesFilterDocument):
                return _aiter(
                    [
                        SimpleNamespace(
                            id=10,
                            message="doc",
                            date=now,
                            media=object(),
                            video=None,
                            audio=None,
                            voice=None,
                            photo=None,
                            document=object(),
                            file=SimpleNamespace(name="d.pdf", size=12, mime_type="application/pdf"),
                        )
                    ]
                )
            return _aiter([SimpleNamespace(id=11, message="near", date=now, media=None, file=None)])

        client = SimpleNamespace(
            iter_messages=MagicMock(side_effect=_fake_iter_messages),
            get_messages=AsyncMock(
                return_value=SimpleNamespace(id=12, message="exact", date=now, media=None, file=None)
            ),
        )

        audio_res = await svc.list_messages(client, -10099, media_filter="audio", limit=10)
        assert [m["msg_id"] for m in audio_res["messages"]] == [50, 45, 40]

        await svc.list_messages(client, -10099, media_filter="video", limit=10)
        await svc.list_messages(client, -10099, media_filter="photo", limit=10)
        await svc.list_messages(client, -10099, media_filter="document", limit=10)

        jump_res = await svc.list_messages(client, -10099, around_msg_id=12, limit=10)
        assert calls[-1][1]["offset_id"] == 13
        assert [m["msg_id"] for m in jump_res["messages"]] == [12, 11]
        client.get_messages.assert_awaited_once_with(-10099, ids=12)


class TestForwardedPreviewsAndResumableDownload:
    @pytest.mark.asyncio
    async def test_preview_service_and_audio_preload_support_forward_key(self, in_memory_db):
        main_db = in_memory_db["main_db"]
        fwd_db = in_memory_db["forward_db"]
        fwd_repo = ForwardRepository(fwd_db)
        fwd_repo.rotate_active_channel(-100777, "TDrive_Forward_Vault_test")
        fwd_key = fwd_repo.add_forwarded_media(1, 55, -100222, 99, "document", 128, tg_file_unique_id="u:1")

        file_repo = FileRepository(main_db)
        root_id = (
            main_db.locked_connection()
            .__enter__()
            .execute("SELECT id FROM folders WHERE parent_id IS NULL AND name = 'TDrive' LIMIT 1")
            .fetchone()[0]
        )
        fid, map_id = file_repo.add_file(
            root_id, "notes.txt", time.time(), file_hash="h_fwd_txt", size=128.0, forward_key=fwd_key
        )

        fake_msg = SimpleNamespace(id=55, media=object())
        client = SimpleNamespace(
            is_connected=lambda: True,
            get_messages=AsyncMock(return_value=fake_msg),
            download_media=AsyncMock(return_value=b"forwarded-payload"),
        )
        state = SharedState()
        state.client = client
        state.is_logged_in = True

        preview_svc = PreviewService(state, MagicMock(), preview_cache=None)
        with (
            patch("core_app.application.file_system.preview_service.DatabaseConnection", return_value=main_db),
            patch("core_app.infrastructure.database.forward_db.ForwardRepository", return_value=fwd_repo),
        ):
            raw_preview = await preview_svc.get_preview_bytes(map_id)
            raw_full = await preview_svc.download_full_file(fid, 128, "h_fwd_txt")
        assert raw_preview == b"forwarded-payload"
        assert raw_full == b"forwarded-payload"

        # Verify MediaPlaybackCoordinator passes forward_key and skips prewarm_stream.
        buf = MagicMock()
        buf.read = AsyncMock(return_value=b"x")
        buf.prewarm_stream = AsyncMock()
        fake_svc = SimpleNamespace(
            vendor_manager=None,
            db_handler=main_db,
            buffer=buf,
            video_player=SimpleNamespace(runner=object(), get_stream_url=lambda _id: "http://127.0.0.1:1/stream/1"),
            audio_player=SimpleNamespace(
                get_state=lambda: {"state": "stopped"},
                vlc_executor=None,
                play_url=lambda *_a, **_k: {"success": True, "state": {"state": "playing"}},
            ),
            _video_play_seq=0,
            _audio_play_seq=0,
            _active_video_content_id=None,
            _active_audio_content_id=None,
            _video_prewarm_task=None,
            _audio_prewarm_task=None,
            _schedule_background_task=lambda coro: coro,
        )
        coord = MediaPlaybackCoordinator(fake_svc)
        with patch(
            "core_app.presentation.web_bridge.media_playback_coordinator.FileRepository", return_value=file_repo
        ):
            await coord.preload_audio(map_id)
            await coord.play_video(map_id)
        assert buf.read.call_args.kwargs["forward_key"] == fwd_key
        buf.prewarm_stream.assert_not_called()

    @pytest.mark.asyncio
    async def test_download_forwarded_item_preserves_part_on_pause_and_resumes_aligned(self, tmp_path, in_memory_db):
        transfer_db = in_memory_db["transfer_db"]
        fwd_db = in_memory_db["forward_db"]
        fwd_repo = ForwardRepository(fwd_db)
        fwd_repo.rotate_active_channel(-100888, "TDrive_Forward_Vault_dl")
        fwd_key = fwd_repo.add_forwarded_media(1, 77, -100333, 88, "video", 10000, tg_file_unique_id="u:dl")

        save_path = str(tmp_path / "video.mp4")
        part_path = f"{save_path}.tdrive.part"
        full_data = os.urandom(10000)
        # Seed partial file with unaligned 5000 bytes -> must resume from 4096.
        Path(part_path).write_bytes(full_data[:5000])

        seen_offsets = []

        async def _iter_download(_media, offset=0):
            seen_offsets.append(offset)
            yield full_data[offset:]

        client = SimpleNamespace(
            get_messages=AsyncMock(return_value=SimpleNamespace(id=77, media=object())),
            iter_download=_iter_download,
        )
        queue_repo = QueueRepository(transfer_db)
        controller = SimpleNamespace(
            queue_repo=queue_repo,
            mark_sub_task_completed_async=AsyncMock(),
        )
        ctx = SimpleNamespace(
            shared_state=SharedState(),
            controller=controller,
            watcher=MagicMock(),
            _cancelled_task_ids=set(),
        )
        strategy = DownloadStrategy(ctx)
        with patch("core_app.infrastructure.database.forward_db.ForwardRepository", return_value=fwd_repo):
            await strategy._download_forwarded_item(
                client,
                "t_fwd",
                "t_fwd",
                save_path,
                {"name": "video.mp4", "size": 10000, "forward_key": fwd_key},
                lambda *_a: None,
                lambda *_a, **_k: None,
            )
        assert seen_offsets == [4096]
        assert Path(save_path).read_bytes() == full_data
        assert not Path(part_path).exists()

        # Pause (not in _cancelled_task_ids) must keep .tdrive.part intact.
        Path(part_path).write_bytes(full_data[:4096])

        async def _failing_stream(_media, offset=0):
            yield full_data[offset : offset + 100]
            raise asyncio.CancelledError()

        client_pause = SimpleNamespace(
            get_messages=AsyncMock(return_value=SimpleNamespace(id=77, media=object())),
            iter_download=_failing_stream,
        )
        with patch("core_app.infrastructure.database.forward_db.ForwardRepository", return_value=fwd_repo):
            with pytest.raises(asyncio.CancelledError):
                await strategy._download_forwarded_item(
                    client_pause,
                    "t_pause",
                    "t_pause",
                    save_path,
                    {"name": "video.mp4", "size": 10000, "forward_key": fwd_key},
                    lambda *_a: None,
                    lambda *_a, **_k: None,
                )
        assert Path(part_path).exists()


class TestQueueRoutingExternalSrtAndTelegramLifecycle:
    def test_queue_repo_routes_local_web_ingest_to_downloads_and_ignores_child_details(self, in_memory_db):
        repo = QueueRepository(in_memory_db["transfer_db"])
        now = time.time()
        repo.create_main_task(
            {
                "task_id": "ing_local_1",
                "type": "web_ingest",
                "is_folder": False,
                "status": "completed",
                "total_size": 100,
                "created_at": now,
                "updated_at": now,
                "local_path": "C:/Downloads/a.mp4",
                "remote_id": 0,
            }
        )
        repo.create_sub_tasks_bulk(
            [
                {
                    "sub_task_id": "ing_local_1",
                    "main_task_id": "ing_local_1",
                    "status": "completed",
                    "local_path": "C:/Downloads/a.mp4",
                    "remote_id": 0,
                    "total_size": 100,
                    "file_details": {"save_mode": "local", "ingest_strategy": "ytdlp_mux", "title": "a.mp4"},
                },
                {
                    "sub_task_id": "ing_local_1_srt_1",
                    "main_task_id": "ing_local_1",
                    "status": "completed",
                    "local_path": "C:/Downloads/a.en.srt",
                    "remote_id": 0,
                    "total_size": 10,
                    "file_details": {"other": True},
                },
            ]
        )
        repo.update_task_local_path("ing_local_1", "C:/Downloads/renamed.mp4", total_size=222)
        all_tasks = repo.get_all_tasks()
        assert "ing_local_1" in all_tasks["downloads"]
        assert "ing_local_1" not in all_tasks["uploads"]
        entry = all_tasks["downloads"]["ing_local_1"]
        assert entry["save_path"] == "C:/Downloads/renamed.mp4"
        assert entry["total_size"] == 222
        assert entry["file_details"]["save_mode"] == "local"

    def test_build_external_srt_filename_preserves_language_suffix(self):
        assert (
            WebIngestRunnerMixin._build_external_srt_filename("My Video", Path("raw_name.zh-TW.srt"), "raw_name")
            == "My Video.zh-TW.srt"
        )
        assert (
            WebIngestRunnerMixin._build_external_srt_filename("My Video", Path("anything.en.srt"), "other")
            == "My Video.en.srt"
        )

    @pytest.mark.asyncio
    async def test_cloud_ingest_uploads_external_srt_without_duplicate_main_tasks(self, tmp_path, in_memory_db):
        transfer_db = in_memory_db["transfer_db"]
        uploaded = []

        async def _fake_upload(_client, main_id, sub_id, path, folder_id, cb, **_kwargs):
            uploaded.append((main_id, sub_id, Path(path).name, folder_id))
            cb(main_id, 10, 100.0)

        fake_uploader = SimpleNamespace(_upload_single_file=_fake_upload, _finalize_thumbnails=AsyncMock())
        fake_transfer = SimpleNamespace(uploader=fake_uploader, thumb_manager=None, watcher=MagicMock())
        svc, state = _make_ingest_service(tmp_path, in_memory_db, transfer_db, transfer_service=fake_transfer)
        state.client = MagicMock(is_connected=lambda: True)

        task_dir = tmp_path / "ingest_temp" / "t_srt"
        task_dir.mkdir(parents=True, exist_ok=True)
        video_file = task_dir / "clip.mp4"
        srt_file = task_dir / "clip.zh-TW.srt"
        video_file.write_bytes(b"video-data")
        srt_file.write_bytes(b"1\n00:00:00,000 --> 00:00:01,000\nhi\n")

        svc.ytdlp_pipeline.download_and_mux = AsyncMock(
            return_value={
                "success": True,
                "output_path": str(video_file),
                "output_paths": [str(video_file)],
                "external_srt_paths": [str(srt_file)],
            }
        )
        svc.ytdlp_pipeline.download_thumbnail_bytes = AsyncMock(return_value=None)
        svc.queue_repo.create_main_task(
            {
                "task_id": "t_srt",
                "type": "web_ingest",
                "is_folder": False,
                "status": "transferring",
                "total_size": 10,
                "created_at": time.time(),
                "updated_at": time.time(),
                "local_path": "clip.mp4",
                "remote_id": 1,
            }
        )
        svc.queue_repo.create_sub_tasks_bulk(
            [
                {
                    "sub_task_id": "t_srt",
                    "main_task_id": "t_srt",
                    "status": "transferring",
                    "local_path": "clip.mp4",
                    "remote_id": 1,
                    "total_size": 10,
                    "file_details": {"save_mode": "cloud"},
                }
            ]
        )

        await svc._run_cloud_web_ingest(
            task_id="t_srt",
            target_url="https://example.com/v",
            normalized_url="https://example.com/v",
            domain="example.com",
            folder_id=1,
            chosen_strategy="ytdlp_mux",
            safe_title="clip.mp4",
            output_stem="clip",
            format_id="best",
            vcodec="avc1",
            acodec="mp4a",
            estimated_bytes=10,
            resolved_sub_mode="external_srt",
            subtitle_langs=["zh-TW"],
            resolved_track_mode="av",
            thumbnail_url=None,
            proxy="",
            cookies=None,
            headers=None,
        )
        assert uploaded == [
            ("t_srt", "t_srt", "clip.mp4", 1),
            ("t_srt", "t_srt_srt_1", "clip.zh-TW.srt", 1),
        ]
        all_tasks = svc.queue_repo.get_all_tasks()
        assert list(all_tasks["uploads"].keys()) == ["t_srt"]

    @pytest.mark.asyncio
    async def test_tg_local_download_resume_and_encrypted_no_duplicate_and_retry_context(self, tmp_path, in_memory_db):
        transfer_db = in_memory_db["transfer_db"]
        uploaded_pairs = []

        async def _fake_upload(_client, main_id, sub_id, path, folder_id, _cb, **_kwargs):
            uploaded_pairs.append((main_id, sub_id, Path(path).name))

        fake_transfer = SimpleNamespace(
            uploader=SimpleNamespace(_upload_single_file=_fake_upload, _finalize_thumbnails=AsyncMock()),
            thumb_manager=None,
            watcher=MagicMock(),
        )
        svc, state = _make_ingest_service(tmp_path, in_memory_db, transfer_db, transfer_service=fake_transfer)

        payload = os.urandom(9000)
        seen_offsets = []

        async def _iter_dl(_media, offset=0):
            seen_offsets.append(offset)
            yield payload[offset:]

        async def _dl_media(_msg, file=None):
            Path(file).write_bytes(b"enc-data")
            return file

        state.client = SimpleNamespace(
            is_connected=lambda: True,
            get_messages=AsyncMock(
                return_value=SimpleNamespace(
                    id=101, media=object(), file=SimpleNamespace(name="doc.bin", size=len(payload))
                )
            ),
            iter_download=_iter_dl,
            download_media=_dl_media,
        )

        # 1. Encrypted mode creates only ONE main task (no duplicate upload history row).
        enc_res = await svc.enqueue_telegram_ingest(
            [{"chat_id": -1005, "msg_id": 101, "file_name": "secret.bin", "file_size": 8}],
            target_folder_id=1,
            mode="encrypted",
        )
        assert enc_res["success"] is True
        await svc._active_ingest_tasks[enc_res["task_id"]]
        assert uploaded_pairs == [(enc_res["task_id"], f"{enc_res['task_id']}_enc_101", "secret.bin")]
        assert list(svc.queue_repo.get_all_tasks()["uploads"].keys()) == [enc_res["task_id"]]

        # 2. Local mode supports 4096-byte aligned .part resume and routes to downloads.
        dest = tmp_path / "tg_dl"
        dest.mkdir()
        local_res = await svc.enqueue_telegram_ingest(
            [{"chat_id": -1005, "msg_id": 101, "file_name": "doc.bin", "file_size": len(payload)}],
            mode="local",
            local_dir=str(dest),
        )
        assert local_res["strategy"] == "tg_local"
        assert local_res["save_mode"] == "local"
        tid = local_res["task_id"]
        # Wait for worker completion
        await svc._active_ingest_tasks[tid]
        assert tid in svc.queue_repo.get_all_tasks()["downloads"]
        assert (dest / "doc.bin").read_bytes() == payload

        # Resume test: pre-seed partial file with 5000 bytes on reuse_task_id
        reuse_id = "tg_ingest_resume_test"
        part_file = dest / f".tdrive_{reuse_id}_101.part"
        part_file.write_bytes(payload[:5000])
        svc.queue_repo.create_main_task(
            {
                "task_id": reuse_id,
                "type": "web_ingest",
                "is_folder": False,
                "status": "paused",
                "total_size": len(payload),
                "created_at": time.time(),
                "updated_at": time.time(),
                "local_path": str(dest / "doc2.bin"),
                "remote_id": 0,
            }
        )
        svc.queue_repo.create_sub_tasks_bulk(
            [
                {
                    "sub_task_id": reuse_id,
                    "main_task_id": reuse_id,
                    "status": "paused",
                    "local_path": str(dest / "doc2.bin"),
                    "remote_id": 0,
                    "total_size": len(payload),
                    "file_details": {
                        "save_mode": "local",
                        "ingest_strategy": "tg_local",
                        "source_domain": "t.me",
                        "title": "doc2.bin",
                        "tg_ingest_options": {
                            "items": [
                                {"chat_id": -1005, "msg_id": 101, "file_name": "doc2.bin", "file_size": len(payload)}
                            ],
                            "target_folder_id": None,
                            "mode": "local",
                            "local_dir": str(dest),
                            "completed_keys": [],
                        },
                    },
                }
            ]
        )
        seen_offsets.clear()
        r_res = await svc.resume_or_retry_ingest_task(reuse_id)
        assert r_res["success"] is True
        await svc._active_ingest_tasks[reuse_id]
        assert seen_offsets == [4096]
        assert (dest / "doc2.bin").read_bytes() == payload

        # 3. Missing options on retry emits failed progress event (never stuck in queued).
        events = []
        svc.set_progress_callback(events.append)
        svc.queue_repo.create_main_task(
            {
                "task_id": "tg_no_opts",
                "type": "web_ingest",
                "is_folder": False,
                "status": "failed",
                "total_size": 0,
                "created_at": time.time(),
                "updated_at": time.time(),
                "local_path": "x",
                "remote_id": 1,
            }
        )
        svc.queue_repo.create_sub_tasks_bulk(
            [
                {
                    "sub_task_id": "tg_no_opts",
                    "main_task_id": "tg_no_opts",
                    "status": "failed",
                    "local_path": "x",
                    "remote_id": 1,
                    "total_size": 0,
                    "file_details": {"save_mode": "cloud"},
                }
            ]
        )
        bad_retry = await svc.resume_or_retry_ingest_task("tg_no_opts")
        assert bad_retry["error_code"] == ErrorCode.PATH_NOT_FOUND
        assert any(e["task_id"] == "tg_no_opts" and e["status"] == "failed" for e in events)

        # 4. Web ingest retry pulls live cookies & headers from request_context_provider.
        captured_ctx = {}
        svc.set_request_context_provider(lambda _url: ([{"name": "sid", "value": "abc"}], {"Referer": "https://site/"}))
        svc.enqueue_web_ingest = AsyncMock(side_effect=lambda **kw: (captured_ctx.update(kw), {"success": True})[1])
        svc.queue_repo.create_main_task(
            {
                "task_id": "web_ctx_retry",
                "type": "web_ingest",
                "is_folder": False,
                "status": "paused",
                "total_size": 0,
                "created_at": time.time(),
                "updated_at": time.time(),
                "local_path": "v.mp4",
                "remote_id": 1,
            }
        )
        svc.queue_repo.create_sub_tasks_bulk(
            [
                {
                    "sub_task_id": "web_ctx_retry",
                    "main_task_id": "web_ctx_retry",
                    "status": "paused",
                    "local_path": "v.mp4",
                    "remote_id": 1,
                    "total_size": 0,
                    "file_details": {
                        "save_mode": "cloud",
                        "ingest_options": {"url": "https://site/v.mp4", "target_folder_id": 1, "save_mode": "cloud"},
                    },
                }
            ]
        )
        await svc.resume_or_retry_ingest_task("web_ctx_retry")
        assert captured_ctx["cookies"] == [{"name": "sid", "value": "abc"}]
        assert captured_ctx["headers"] == {"Referer": "https://site/"}
