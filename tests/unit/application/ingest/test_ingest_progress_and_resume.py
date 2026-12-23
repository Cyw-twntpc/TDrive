"""Regression tests for IngestService, StreamIngestPipeline, and ForwardIngestService (Findings #1-#8)."""

import asyncio
import io
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp import web
from PIL import Image
import pytest
from telethon import errors as telethon_errors

from core_app.application.ingest import ForwardIngestService, IngestService, StreamIngestPipeline
from core_app.core import crypto_handler
from core_app.core.errors import ErrorCode
from core_app.core.settings_manager import SettingsManager
from core_app.core.shared_state import SharedState
from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository
from core_app.infrastructure.database.transfer_db.queue_repository import QueueRepository
from core_app.infrastructure.local_fs import file_processor as fp


def _make_jpeg_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (64, 48), color=(37, 99, 235)).save(buf, format="JPEG")
    return buf.getvalue()


def _make_ingest_env(in_memory_db, tmp_path: Path, client=None):
    main_db = in_memory_db.main_db
    transfer_db = in_memory_db.transfer_db
    forward_db = in_memory_db.forward_db
    with main_db.locked_connection() as conn:
        root_id = int(conn.execute("SELECT id FROM folders WHERE name = 'TDrive' LIMIT 1").fetchone()[0])

    state = SharedState()
    state.api_id = 12345
    state.group_id = -100111
    state.current_group_index = 1
    state.group_id_map = {1: -100111}
    state.clients_pool = []
    if client is None:
        client = AsyncMock()
        client.is_connected = MagicMock(return_value=True)
    state.client = client
    state.metadata_manager = MagicMock()
    state.metadata_manager.process_file_transfer = AsyncMock()
    state.metadata_manager.sync_db_to_cloud = AsyncMock()
    state.forward_metadata_manager = MagicMock()
    state.forward_metadata_manager.sync_db_to_cloud = AsyncMock()

    sm = SettingsManager(settings_dir=str(tmp_path), settings_filename="settings.json")
    sm.set("lastIngestFolderId", root_id)

    upload_strategy = MagicMock()
    upload_strategy.delete_orphan_messages = AsyncMock(return_value=True)
    upload_strategy._generate_upload_previews = AsyncMock(return_value=(_make_jpeg_bytes(), None, None))
    upload_strategy._upload_preview_payload = AsyncMock(return_value=((1 << 32) | 901, "previewhash123"))

    async def _fake_upload_single(
        _client, main_tid, sub_tid, file_path, parent_id, progress_cb, is_new_task=True, external_thumb_bytes=None
    ):
        progress_cb(main_tid, Path(file_path).name, -1, -1, "transferring", 0, is_folder=False)
        progress_cb(main_tid, 128, 64.0)
        progress_cb(main_tid, Path(file_path).name, 128, 128, "completed", 0)

    upload_strategy._upload_single_file = AsyncMock(side_effect=_fake_upload_single)

    transfer_svc = MagicMock()
    transfer_svc.upload_strategy = upload_strategy
    transfer_svc.uploader = upload_strategy

    events = []
    svc = IngestService(
        shared_state=state,
        main_db=main_db,
        forward_db=forward_db,
        transfer_db=transfer_db,
        transfer_service=transfer_svc,
        vendor_manager=MagicMock(),
        metadata_manager=state.metadata_manager,
        settings_manager=sm,
    )
    svc._progress_callback = events.append
    svc.ytdlp_manager.is_ready = MagicMock(return_value=True)
    svc.ytdlp_pipeline.get_ffmpeg_exe = MagicMock(return_value=str(tmp_path / "ffmpeg"))
    svc.ensure_ingest_tools = AsyncMock(return_value={"success": True})
    qrepo = QueueRepository(transfer_db)
    file_repo = FileRepository(main_db)
    return state, root_id, sm, upload_strategy, qrepo, file_repo, events, svc


async def _wait_for_task(svc: IngestService, task_id: str, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        t = svc._active_ingest_tasks.get(task_id)
        if t is None or t.done():
            await asyncio.sleep(0.05)
            return
        await asyncio.sleep(0.02)


@pytest.mark.asyncio
async def test_finding1_cloud_progress_callback_adapters_for_all_strategies(in_memory_db, tmp_path):
    state, root_id, _sm, upload_strategy, qrepo, _file_repo, events, svc = _make_ingest_env(in_memory_db, tmp_path)
    payload = b"A" * 160

    async def _head_v(_r):
        return web.Response(headers={"Content-Length": str(len(payload)), "Accept-Ranges": "bytes", "ETag": '"e1"'})

    async def _get_v(_r):
        return web.Response(body=payload, headers={"Content-Length": str(len(payload)), "ETag": '"e1"'})

    app = web.Application()
    app.router.add_head("/v.mp4", _head_v)
    app.router.add_get("/v.mp4", _get_v, allow_head=False)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]

    try:
        # Strategy 2 (memory_stream): progress_cb fires (task_id, current, total, "encrypting").
        next_mid = [100]

        async def _fake_chunk(_client, _gid, _bytes, _hash, progress_cb=None):
            if progress_cb:
                progress_cb(64, len(payload))
            next_mid[0] += 1
            return SimpleNamespace(id=next_mid[0])

        with (
            patch.object(fp, "CHUNK_SIZE", 64),
            patch("core_app.infrastructure.telegram.telegram_comms.upload_single_chunk", side_effect=_fake_chunk),
        ):
            r2 = await svc.enqueue_web_ingest(
                url=f"http://127.0.0.1:{port}/v.mp4",
                target_folder_id=root_id,
                strategy="memory_stream",
                title="stream.mp4",
                allow_duplicate=True,
            )
            await _wait_for_task(svc, r2["task_id"])
            assert qrepo.get_task(r2["task_id"])["status"] == "completed"

        # Strategy 1 (ytdlp_mux) & Strategy 3 (sniffed_hls): UploadStrategy emits 2-arg delta and kwarg state events.
        fake_vid = tmp_path / "vid.mp4"
        fake_vid.write_bytes(b"V" * 128)
        svc.ytdlp_pipeline.download_and_mux = AsyncMock(
            return_value={"success": True, "output_path": str(fake_vid), "output_paths": [str(fake_vid)]}
        )
        svc.ytdlp_pipeline.download_thumbnail_bytes = AsyncMock(return_value=None)
        svc.ytdlp_pipeline.cleanup_task_dir = MagicMock()

        for strat in ("ytdlp_mux", "sniffed_hls"):
            res = await svc.enqueue_web_ingest(
                url="https://example.com/watch?v=1",
                target_folder_id=root_id,
                strategy=strat,
                title="vid.mp4",
                allow_duplicate=True,
            )
            await _wait_for_task(svc, res["task_id"])
            assert qrepo.get_task(res["task_id"])["status"] == "completed"

        # Strategy 4 encrypted fallback: adapter propagates error_code when UploadStrategy reports failure.
        async def _failing_upload(
            _client, main_tid, _sub_tid, file_path, _parent_id, progress_cb, is_new_task=True, external_thumb_bytes=None
        ):
            progress_cb(main_tid, Path(file_path).name, 0, 128, "failed", 0, error_code=ErrorCode.ITEM_ALREADY_EXISTS)

        upload_strategy._upload_single_file = AsyncMock(side_effect=_failing_upload)
        r_fail = await svc.enqueue_web_ingest(
            url="https://example.com/watch?v=fail",
            target_folder_id=root_id,
            strategy="ytdlp_mux",
            title="fail.mp4",
            allow_duplicate=True,
        )
        await _wait_for_task(svc, r_fail["task_id"])
        task_fail = qrepo.get_task(r_fail["task_id"])
        assert task_fail["status"] == "failed"
        assert task_fail["error_message"] == ErrorCode.ITEM_ALREADY_EXISTS
    finally:
        await runner.cleanup()


@pytest.mark.asyncio
async def test_finding2_and_3_strategy2_pause_preserves_checkpoint_and_resume_keeps_key(in_memory_db, tmp_path):
    _state, root_id, _sm, upload_strategy, qrepo, file_repo, _events, svc = _make_ingest_env(in_memory_db, tmp_path)
    payload = b"0123456789ABCDEF" * 10  # 160 bytes -> 64 + 64 + 32 chunks
    range_headers = []
    sent_chunks: dict[int, tuple[bytes, str]] = {}
    pause_gate = asyncio.Event()
    part1_uploaded = asyncio.Event()

    async def _handle_head(_r):
        return web.Response(headers={"Content-Length": str(len(payload)), "Accept-Ranges": "bytes", "ETag": '"v1"'})

    async def _handle_get(req):
        rng = req.headers.get("Range")
        range_headers.append(rng)
        if rng and rng.startswith("bytes="):
            start = int(rng.split("=", 1)[1].split("-", 1)[0])
            body = payload[start:]
            return web.Response(
                status=206,
                body=body,
                headers={
                    "Content-Length": str(len(body)),
                    "Content-Range": f"bytes {start}-{len(payload) - 1}/{len(payload)}",
                    "ETag": '"v1"',
                },
            )
        return web.Response(body=payload, headers={"Content-Length": str(len(payload)), "ETag": '"v1"'})

    app = web.Application()
    app.router.add_head("/movie.mp4", _handle_head)
    app.router.add_get("/movie.mp4", _handle_get, allow_head=False)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]

    mid_counter = [500]

    async def _upload_chunk(_client, _gid, part_bytes, _part_hash, progress_cb=None):
        mid_counter[0] += 1
        mid = mid_counter[0]
        sent_chunks[mid] = (part_bytes, _part_hash)
        if mid == 501:
            part1_uploaded.set()
            return SimpleNamespace(id=mid)
        if not pause_gate.is_set():
            await asyncio.sleep(5.0)
        return SimpleNamespace(id=mid)

    try:
        with (
            patch.object(fp, "CHUNK_SIZE", 64),
            patch("core_app.infrastructure.telegram.telegram_comms.upload_single_chunk", side_effect=_upload_chunk),
        ):
            enq = await svc.enqueue_web_ingest(
                url=f"http://127.0.0.1:{port}/movie.mp4",
                target_folder_id=root_id,
                strategy="memory_stream",
                title="movie.mp4",
                allow_duplicate=True,
            )
            tid = enq["task_id"]
            await asyncio.wait_for(part1_uploaded.wait(), timeout=3.0)
            await asyncio.sleep(0.05)

            pause_res = await svc.pause_ingest_task(tid)
            assert pause_res["success"] is True
            await _wait_for_task(svc, tid)

            # Pause must keep chunks, keep ingest_options, and list task as recoverable.
            assert qrepo.get_task(tid)["status"] == "paused"
            parts_after_pause = qrepo.get_completed_parts_details(tid)
            assert len(parts_after_pause) == 1
            upload_strategy.delete_orphan_messages.assert_not_awaited()
            details = qrepo.get_sub_task_file_details(tid)
            assert isinstance(details.get("ingest_options"), dict)
            vhash_before = details["virtual_hash"]
            assert any(item["task_id"] == tid for item in svc.get_recoverable_ingest_tasks())

            # Resume reuses virtual_hash so every chunk decrypts with the final file_hash.
            pause_gate.set()
            resumed = await svc.resume_or_retry_ingest_task(tid)
            assert resumed["success"] is True
            await _wait_for_task(svc, tid)

            assert qrepo.get_task(tid)["status"] == "completed"
            assert any(r == "bytes=64-" for r in range_headers)

            with in_memory_db.main_db.locked_connection() as conn:
                frow = dict(conn.execute("SELECT id, hash, size FROM files LIMIT 1").fetchone())
            assert frow["hash"] == vhash_before
            assert frow["size"] == float(len(payload))

            # Decrypt every chunk recorded in the final metadata transfer using the single final virtual_hash.
            recorded_parts = _state.metadata_manager.process_file_transfer.call_args.args[4]
            assert len(recorded_parts) == 3
            key = crypto_handler.generate_key(frow["hash"][:32], frow["hash"][-32:])
            out_file = tmp_path / "reassembled.mp4"
            out_file.write_bytes(b"\x00" * len(payload))
            for part_num, gid, _ph in sorted(recorded_parts, key=lambda p: p[0]):
                raw_mid = gid & 0xFFFFFFFF
                enc_bytes, _stored_hash = sent_chunks[raw_mid]
                fp.decrypt_bytes_and_write(enc_bytes, str(out_file), key, (part_num - 1) * 64, file_hash=frow["hash"])
            assert out_file.read_bytes() == payload

            # Real cancel on a paused task must release its chunks.
            tid_cancel = "stream_cancel_after_pause"
            qrepo.create_main_task(
                {
                    "task_id": tid_cancel,
                    "type": "web_ingest",
                    "is_folder": False,
                    "status": "paused",
                    "total_size": 160,
                    "created_at": time.time(),
                    "updated_at": time.time(),
                    "local_path": f"stream://{tid_cancel}",
                    "remote_id": root_id,
                }
            )
            qrepo.create_sub_tasks_bulk(
                [
                    {
                        "sub_task_id": tid_cancel,
                        "main_task_id": tid_cancel,
                        "status": "paused",
                        "local_path": f"stream://{tid_cancel}",
                        "remote_id": root_id,
                        "total_size": 160,
                        "file_hash": "a" * 64,
                        "file_details": {"ingest_strategy": "memory_stream"},
                    }
                ]
            )
            qrepo.add_progress_part(tid_cancel, 1, (1 << 32) | 888, "h1")
            await svc.cancel_ingest_task(tid_cancel)
            upload_strategy.delete_orphan_messages.assert_awaited()
            assert qrepo.get_completed_parts_details(tid_cancel) == []
    finally:
        await runner.cleanup()


@pytest.mark.asyncio
async def test_finding3_safety_invariant_restarts_when_chunks_exist_without_virtual_hash(in_memory_db, tmp_path):
    state, root_id, _sm, upload_strategy, qrepo, _file_repo, _events, _svc = _make_ingest_env(in_memory_db, tmp_path)
    payload = b"X" * 128

    async def _head_s(_r):
        return web.Response(headers={"Content-Length": str(len(payload)), "Accept-Ranges": "bytes"})

    async def _get_s(_r):
        return web.Response(body=payload, headers={"Content-Length": str(len(payload))})

    app = web.Application()
    app.router.add_head("/s.mp4", _head_s)
    app.router.add_get("/s.mp4", _get_s, allow_head=False)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]

    try:
        tid = "task_orphan_no_vhash"
        qrepo.create_main_task(
            {
                "task_id": tid,
                "type": "web_ingest",
                "is_folder": False,
                "status": "paused",
                "total_size": len(payload),
                "created_at": time.time(),
                "updated_at": time.time(),
                "local_path": f"stream://{tid}",
                "remote_id": root_id,
            }
        )
        qrepo.create_sub_tasks_bulk(
            [
                {
                    "sub_task_id": tid,
                    "main_task_id": tid,
                    "status": "paused",
                    "local_path": f"stream://{tid}",
                    "remote_id": root_id,
                    "total_size": len(payload),
                    "file_hash": None,
                    "file_details": {"ingest_strategy": "memory_stream"},
                }
            ]
        )
        stale_gid = (1 << 32) | 404
        qrepo.add_progress_part(tid, 1, stale_gid, "stale")

        pipe = StreamIngestPipeline(
            state, in_memory_db.main_db, in_memory_db.transfer_db, upload_strategy, state.metadata_manager
        )
        mid = [700]

        async def _upload(_client, _gid, _bytes, _hash, progress_cb=None):
            mid[0] += 1
            return SimpleNamespace(id=mid[0])

        with (
            patch.object(fp, "CHUNK_SIZE", 64),
            patch("core_app.infrastructure.telegram.telegram_comms.upload_single_chunk", side_effect=_upload),
        ):
            res = await pipe.run_stream_ingest(tid, f"http://127.0.0.1:{port}/s.mp4", root_id, "s.mp4")

        assert res["success"] is True
        upload_strategy.delete_orphan_messages.assert_awaited_with(state.client, [stale_gid])
        assert [p[1] for p in res["parts"]] == [(1 << 32) | 701, (1 << 32) | 702]
    finally:
        await runner.cleanup()


@pytest.mark.asyncio
async def test_finding4_missing_or_empty_inputs_return_valid_error_codes(in_memory_db, tmp_path):
    _state, _root_id, _sm, _upload_strategy, _qrepo, _file_repo, _events, svc = _make_ingest_env(in_memory_db, tmp_path)

    r_log = svc.get_ingest_task_log("nonexistent_task")
    assert r_log == {"success": False, "error_code": ErrorCode.PATH_NOT_FOUND}

    r_resume = await svc.resume_or_retry_ingest_task("nonexistent_task")
    assert r_resume == {"success": False, "error_code": ErrorCode.PATH_NOT_FOUND}

    r_pause = await svc.pause_ingest_task("")
    assert r_pause == {"success": False, "error_code": ErrorCode.INVALID_OPERATION}

    r_tg = await svc.enqueue_telegram_ingest([])
    assert r_tg == {"success": False, "error_code": ErrorCode.INVALID_OPERATION}


@pytest.mark.asyncio
async def test_finding5_and_6_stream_206_etag_reset_size_and_thumbnail_upload(in_memory_db, tmp_path):
    state, root_id, _sm, upload_strategy, qrepo, _file_repo, _events, _svc = _make_ingest_env(in_memory_db, tmp_path)
    payload = b"Z" * 160

    async def _handle_head(_r):
        return web.Response(headers={"Content-Length": str(len(payload)), "Accept-Ranges": "bytes", "ETag": '"v2"'})

    async def _handle_get(req):
        if req.headers.get("Range"):
            slice_body = payload[64:]
            return web.Response(
                status=206,
                body=slice_body,
                headers={
                    "Content-Length": str(len(slice_body)),
                    "Content-Range": f"bytes 64-{len(payload) - 1}/{len(payload)}",
                    "ETag": '"v2"',
                },
            )
        return web.Response(body=payload, headers={"Content-Length": str(len(payload)), "ETag": '"v2"'})

    app = web.Application()
    app.router.add_head("/chg.mp4", _handle_head)
    app.router.add_get("/chg.mp4", _handle_get, allow_head=False)
    app.router.add_head("/chg.jpg", _handle_head)
    app.router.add_get("/chg.jpg", _handle_get, allow_head=False)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]

    try:
        tid = "task_206_etag_size"
        qrepo.create_main_task(
            {
                "task_id": tid,
                "type": "web_ingest",
                "is_folder": False,
                "status": "paused",
                "total_size": len(payload),
                "created_at": time.time(),
                "updated_at": time.time(),
                "local_path": f"stream://{tid}",
                "remote_id": root_id,
            }
        )
        qrepo.create_sub_tasks_bulk(
            [
                {
                    "sub_task_id": tid,
                    "main_task_id": tid,
                    "status": "paused",
                    "local_path": f"stream://{tid}",
                    "remote_id": root_id,
                    "total_size": len(payload),
                    "file_hash": "1" * 64,
                    "file_details": {"ingest_strategy": "memory_stream"},
                }
            ]
        )
        qrepo.add_progress_part(tid, 1, (1 << 32) | 55, "old")

        pipe = StreamIngestPipeline(
            state, in_memory_db.main_db, in_memory_db.transfer_db, upload_strategy, state.metadata_manager
        )
        mid = [800]

        async def _upload(_client, _gid, _bytes, _hash, progress_cb=None):
            mid[0] += 1
            return SimpleNamespace(id=mid[0])

        # Video stream must NOT store a static JPEG in preview_msg_id; it saves the cover thumbnail locally instead.
        thumb_mgr = MagicMock()
        upload_strategy.context.thumb_manager = thumb_mgr
        state.metadata_manager.update_folder_thumbnails = AsyncMock()
        upload_strategy._upload_preview_payload = AsyncMock(return_value=((1 << 32) | 901, "phash_img"))
        with (
            patch.object(fp, "CHUNK_SIZE", 64),
            patch("core_app.infrastructure.telegram.telegram_comms.upload_single_chunk", side_effect=_upload),
        ):
            res = await pipe.run_stream_ingest(
                tid,
                f"http://127.0.0.1:{port}/chg.mp4",
                root_id,
                "chg.mp4",
                resume_state={"virtual_hash": "1" * 64, "resume_etag": '"v1"', "resume_content_length": len(payload)},
                external_thumb_bytes=_make_jpeg_bytes(),
            )

        assert res["success"] is True
        assert res["file_size"] == len(payload)
        with in_memory_db.main_db.locked_connection() as conn:
            row = dict(
                conn.execute(
                    "SELECT size, preview_msg_id, preview_hash, has_thumb FROM files WHERE id = ?", (res["file_id"],)
                ).fetchone()
            )
        assert row["size"] == float(len(payload))
        assert row["preview_msg_id"] is None
        assert row["has_thumb"] == 1
        upload_strategy._upload_preview_payload.assert_not_awaited()
        thumb_mgr.save_thumbnails.assert_called_once()

        # Non-video (image) stream preserves uploading external_thumb_bytes into preview_msg_id.
        with (
            patch.object(fp, "CHUNK_SIZE", 64),
            patch("core_app.infrastructure.telegram.telegram_comms.upload_single_chunk", side_effect=_upload),
        ):
            res_img = await pipe.run_stream_ingest(
                "task_img_thumb_ok",
                f"http://127.0.0.1:{port}/chg.jpg",
                root_id,
                "chg.jpg",
                external_thumb_bytes=_make_jpeg_bytes(),
            )
        assert res_img["success"] is True
        with in_memory_db.main_db.locked_connection() as conn:
            row_img = dict(
                conn.execute(
                    "SELECT preview_msg_id, has_thumb FROM files WHERE id = ?", (res_img["file_id"],)
                ).fetchone()
            )
        assert row_img["preview_msg_id"] == (1 << 32) | 901
        assert row_img["has_thumb"] == 1

        # If image thumbnail upload fails, has_thumb must remain 0 and preview_msg_id None.
        upload_strategy._upload_preview_payload = AsyncMock(side_effect=RuntimeError("thumb upload boom"))
        with (
            patch.object(fp, "CHUNK_SIZE", 64),
            patch("core_app.infrastructure.telegram.telegram_comms.upload_single_chunk", side_effect=_upload),
        ):
            res2 = await pipe.run_stream_ingest(
                "task_thumb_fail",
                f"http://127.0.0.1:{port}/chg.jpg",
                root_id,
                "chg2.jpg",
                external_thumb_bytes=_make_jpeg_bytes(),
            )
        assert res2["success"] is True
        with in_memory_db.main_db.locked_connection() as conn:
            row2 = dict(
                conn.execute("SELECT preview_msg_id, has_thumb FROM files WHERE id = ?", (res2["file_id"],)).fetchone()
            )
        assert row2["preview_msg_id"] is None
        assert row2["has_thumb"] == 0
    finally:
        await runner.cleanup()


@pytest.mark.asyncio
async def test_finding7_and_8_tg_noforwards_passes_client_and_batch_reports_failure(in_memory_db, tmp_path):
    client = AsyncMock()
    client.is_connected = MagicMock(return_value=True)
    msg_restricted = SimpleNamespace(
        id=42,
        noforwards=True,
        video=SimpleNamespace(id=1, dc_id=1, size=100, mime_type="video/mp4"),
        document=SimpleNamespace(id=1, dc_id=1, size=100, mime_type="video/mp4"),
        audio=None,
        voice=None,
        photo=None,
        media=object(),
        file=SimpleNamespace(name="secret.mp4", size=100, mime_type="video/mp4", duration=1.0, width=10, height=10),
    )
    chat_restricted = SimpleNamespace(id=-100500, noforwards=True)
    client.get_messages = AsyncMock(return_value=msg_restricted)
    client.get_entity = AsyncMock(return_value=chat_restricted)
    client.download_media = AsyncMock(side_effect=lambda _m, file: Path(file).write_bytes(b"M" * 64))

    state, root_id, _sm, _upload_strategy, qrepo, _file_repo, events, svc = _make_ingest_env(
        in_memory_db, tmp_path, client=client
    )

    # Finding #7a: entity/msg noforwards passes client (not chat) to fallback_encrypt_cb.
    seen_first_args = []

    async def _cb(c, _m, _meta):
        seen_first_args.append(c)
        return {"success": True, "encrypted": True}

    fwd = ForwardIngestService(state, in_memory_db.main_db, in_memory_db.forward_db)
    await fwd.ingest_telegram_message(client, -100500, 42, root_id, fallback_encrypt_cb=_cb)
    assert seen_first_args == [client]

    # Finding #7b: ChatForwardsRestrictedError also passes client.
    seen_first_args.clear()
    msg_restricted.noforwards = False
    chat_restricted.noforwards = False
    client.forward_messages = AsyncMock(side_effect=telethon_errors.ChatForwardsRestrictedError(request=None))
    fwd.ensure_active_forward_channel = AsyncMock(return_value={"channel_index": 1, "telegram_channel_id": -100777})
    await fwd.ingest_telegram_message(client, -100500, 42, root_id, fallback_encrypt_cb=_cb)
    assert seen_first_args == [client]

    # Finding #8a: All-failed batch reports status == "failed" (never "completed" 100%).
    client.get_messages = AsyncMock(return_value=None)
    enq_all_fail = await svc.enqueue_telegram_ingest(
        [{"chat_id": -100500, "msg_id": 1, "file_name": "m1.mp4"}],
        target_folder_id=root_id,
        mode="encrypted",
    )
    await _wait_for_task(svc, enq_all_fail["task_id"])
    assert qrepo.get_task(enq_all_fail["task_id"])["status"] == "failed"
    task_events = [e for e in events if e.get("task_id") == enq_all_fail["task_id"]]
    assert task_events[-1]["status"] == "failed"
    assert task_events[-1]["progress"] == 0

    # Finding #8b: Partial batch failure completes with failed_count == 1.
    async def _partial_get(_cid, ids):
        return msg_restricted if ids == 2 else None

    client.get_messages = AsyncMock(side_effect=_partial_get)
    enq_partial = await svc.enqueue_telegram_ingest(
        [
            {"chat_id": -100500, "msg_id": 1, "file_name": "missing.mp4"},
            {"chat_id": -100500, "msg_id": 2, "file_name": "ok.mp4"},
        ],
        target_folder_id=root_id,
        mode="encrypted",
    )
    await _wait_for_task(svc, enq_partial["task_id"])
    assert qrepo.get_task(enq_partial["task_id"])["status"] == "completed"
    partial_details = qrepo.get_sub_task_file_details(enq_partial["task_id"])
    assert partial_details.get("failed_count") == 1
