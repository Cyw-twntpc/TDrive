"""
Tests for VideoStreamer.handle_stream HTTP handler.

Covers: token auth, Range header parsing, streaming loop, error handling.
Source: core_app/application/preview/video/player.py:48-134
"""

import asyncio
import logging
import time

import pytest
from unittest.mock import AsyncMock, MagicMock, patch
from aiohttp import web

from core_app.application.preview.video.player import VideoStreamer


# ─── Helpers ──────────────────────────────────────────────────────────────────


def _make_streamer(token="test_token_123", file_info=None):
    """Build a VideoStreamer with mocked internals."""
    buffer = AsyncMock()
    db = MagicMock()
    streamer = VideoStreamer.__new__(VideoStreamer)
    streamer.buffer = buffer
    streamer.db = db
    streamer.app = web.Application()
    streamer.runner = None
    streamer.site = None
    streamer.port = 9999
    streamer.session_token = token

    async def fake_get_file_info(map_id):
        return file_info

    streamer._get_file_info = fake_get_file_info
    return streamer, buffer


def _make_request(token="test_token_123", file_id=42, headers=None):
    """Build a manual mock aiohttp Request."""
    hdrs = dict(headers) if headers else {}
    transport = MagicMock()
    transport.is_closing.return_value = False

    req = MagicMock()
    req.method = "GET"
    req.match_info = {"file_id": str(file_id)}
    req.headers = hdrs
    req.query = {"token": token}
    req.transport = transport
    return req


class _FakeStreamResponse:
    """Captures StreamResponse(status=..., headers=...) constructor args."""

    def __init__(self, status=200, headers=None):
        self.status = status
        self.headers = dict(headers) if headers else {}
        self.prepare = AsyncMock()
        self.write = AsyncMock()
        self.write_eof = AsyncMock()


def _patch_stream_response():
    """Return a patch context that replaces web.StreamResponse with _FakeStreamResponse."""
    return patch(
        "core_app.application.preview.video.player.web.StreamResponse",
        _FakeStreamResponse,
    )


FILE_INFO = {
    "content_id": 100,
    "size": 1024,
    "hash": "abc123",
    "name": "test_video.mp4",
}

FILE_INFO_SMALL = {
    "content_id": 200,
    "size": 50,
    "hash": "def456",
    "name": "small.txt",
}


# ─── Tests ────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_invalid_token_returns_403():
    streamer, _ = _make_streamer(token="correct_token", file_info=FILE_INFO)
    req = _make_request(token="wrong_token", file_id=42)

    resp = await streamer.handle_stream(req)
    assert resp.status == 403
    assert "Forbidden" in resp.text


@pytest.mark.asyncio
async def test_no_range_header_returns_200():
    streamer, buffer = _make_streamer(file_info=FILE_INFO)
    buffer.read = AsyncMock(return_value=b"x" * 1024)
    req = _make_request(file_id=42)

    with _patch_stream_response():
        resp = await streamer.handle_stream(req)

    assert resp.status == 200
    assert resp.headers["Accept-Ranges"] == "bytes"
    assert resp.headers["Content-Length"] == "1024"
    assert resp.headers["Content-Type"] == "video/mp4"
    assert resp.headers.get("Content-Range") is None


@pytest.mark.asyncio
async def test_range_start_end_returns_206():
    streamer, buffer = _make_streamer(file_info=FILE_INFO)
    buffer.read = AsyncMock(return_value=b"x" * 101)
    req = _make_request(file_id=42, headers={"Range": "bytes=100-200"})

    with _patch_stream_response():
        resp = await streamer.handle_stream(req)

    assert resp.status == 206
    assert resp.headers["Content-Range"] == "bytes 100-200/1024"
    assert resp.headers["Content-Length"] == "101"


@pytest.mark.asyncio
async def test_range_open_ended_returns_206():
    streamer, buffer = _make_streamer(file_info=FILE_INFO)
    buffer.read = AsyncMock(return_value=b"x" * 524)
    req = _make_request(file_id=42, headers={"Range": "bytes=500-"})

    with _patch_stream_response():
        resp = await streamer.handle_stream(req)

    assert resp.status == 206
    assert resp.headers["Content-Range"] == "bytes 500-1023/1024"
    assert resp.headers["Content-Length"] == "524"


@pytest.mark.asyncio
async def test_suffix_range_returns_206():
    streamer, buffer = _make_streamer(file_info=FILE_INFO)
    buffer.read = AsyncMock(return_value=b"x" * 200)
    req = _make_request(file_id=42, headers={"Range": "bytes=-200"})

    with _patch_stream_response():
        resp = await streamer.handle_stream(req)

    assert resp.status == 206
    assert resp.headers["Content-Range"] == "bytes 824-1023/1024"
    assert resp.headers["Content-Length"] == "200"


@pytest.mark.asyncio
async def test_file_not_found_returns_404():
    streamer, _ = _make_streamer(file_info=None)
    req = _make_request(file_id=999)

    resp = await streamer.handle_stream(req)
    assert resp.status == 404
    assert "File not found" in resp.text


@pytest.mark.asyncio
async def test_buffer_read_returns_empty_breaks_streaming():
    streamer, buffer = _make_streamer(file_info=FILE_INFO)
    buffer.read = AsyncMock(return_value=b"")
    req = _make_request(file_id=42, headers={"Range": "bytes=0-100"})

    with _patch_stream_response():
        resp = await streamer.handle_stream(req)

    assert resp.status == 206
    assert buffer.read.call_count == 1


@pytest.mark.asyncio
async def test_normal_streaming_complete():
    streamer, buffer = _make_streamer(file_info=FILE_INFO_SMALL)
    buffer.read = AsyncMock(return_value=b"y" * 50)
    req = _make_request(file_id=200)

    with _patch_stream_response():
        resp = await streamer.handle_stream(req)

    resp.write.assert_awaited_once_with(b"y" * 50)
    call_args = buffer.read.call_args[0]
    assert call_args[0] == 200  # content_id
    assert call_args[1] == 0  # offset
    assert call_args[4] == "def456"  # file_hash


@pytest.mark.asyncio
async def test_connection_error_returns_empty_response():
    streamer, buffer = _make_streamer(file_info=FILE_INFO)
    buffer.read = AsyncMock(side_effect=ConnectionResetError("peer reset"))
    req = _make_request(file_id=42)

    with _patch_stream_response():
        resp = await streamer.handle_stream(req)

    assert resp.status == 200
    assert getattr(resp, "body", None) is None


@pytest.mark.asyncio
async def test_malformed_range_falls_back_to_200():
    """Malformed Range header triggers ValueError; parsing falls back,
    but since range_header is truthy, status is still 206 with full range."""
    streamer, buffer = _make_streamer(file_info=FILE_INFO)
    buffer.read = AsyncMock(return_value=b"x" * 1024)
    req = _make_request(file_id=42, headers={"Range": "invalid"})

    with _patch_stream_response():
        resp = await streamer.handle_stream(req)

    # range_header is truthy → status=206, but parsing failed so it falls back to full range
    assert resp.status == 206
    assert resp.headers["Content-Range"] == "bytes 0-1023/1024"
    assert resp.headers["Content-Length"] == "1024"


@pytest.mark.asyncio
async def test_range_clamped_to_file_size():
    streamer, buffer = _make_streamer(file_info=FILE_INFO)
    buffer.read = AsyncMock(return_value=b"x" * 1024)
    req = _make_request(file_id=42, headers={"Range": "bytes=0-9999"})

    with _patch_stream_response():
        resp = await streamer.handle_stream(req)

    assert resp.status == 206
    assert resp.headers["Content-Range"] == "bytes 0-1023/1024"
    assert resp.headers["Content-Length"] == "1024"


@pytest.mark.asyncio
async def test_unknown_mime_type_defaults_to_octet_stream():
    file_info = {
        "content_id": 300,
        "size": 100,
        "hash": "ghi",
        "name": "data.xyzunknown",
    }
    streamer, buffer = _make_streamer(file_info=file_info)
    buffer.read = AsyncMock(return_value=b"z" * 100)
    req = _make_request(file_id=300)

    with _patch_stream_response():
        resp = await streamer.handle_stream(req)

    assert resp.status == 200
    assert resp.headers["Content-Type"] == "application/octet-stream"


@pytest.mark.asyncio
async def test_stream_routes_audio_and_video_to_separate_cache_categories():
    audio_info = {"content_id": 401, "size": 64, "hash": "h_a", "name": "song.mp3"}
    video_info = {"content_id": 402, "size": 64, "hash": "h_v", "name": "clip.mp4"}

    audio_streamer, audio_buf = _make_streamer(file_info=audio_info)
    audio_buf.read = AsyncMock(return_value=b"a" * 64)
    with _patch_stream_response():
        await audio_streamer.handle_stream(_make_request(file_id=401))
    assert audio_buf.read.call_args.kwargs["category"] == "audio_chunk"

    video_streamer, video_buf = _make_streamer(file_info=video_info)
    video_buf.read = AsyncMock(return_value=b"v" * 64)
    with _patch_stream_response():
        await video_streamer.handle_stream(_make_request(file_id=402))
    assert video_buf.read.call_args.kwargs["category"] == "video_chunk"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "filename,expected_mime",
    [
        ("song.flac", "audio/flac"),
        ("track.ogg", "audio/ogg"),
        ("note.opus", "audio/ogg"),
        ("album.m4a", "audio/mp4"),
    ],
)
async def test_audio_explicit_mime_types(filename, expected_mime):
    info = {"content_id": 500, "size": 32, "hash": "h", "name": filename}
    streamer, buf = _make_streamer(file_info=info)
    buf.read = AsyncMock(return_value=b"x" * 32)
    with _patch_stream_response():
        resp = await streamer.handle_stream(_make_request(file_id=500))
    assert resp.status == 200
    assert resp.headers["Content-Type"] == expected_mime


@pytest.mark.asyncio
async def test_range_out_of_bounds_and_zero_size_handling():
    streamer, _ = _make_streamer(file_info=FILE_INFO)
    resp_oob = await streamer.handle_stream(_make_request(file_id=42, headers={"Range": "bytes=2000-2500"}))
    assert resp_oob.status == 416
    assert resp_oob.headers["Content-Range"] == "bytes */1024"

    resp_zero_suffix = await streamer.handle_stream(_make_request(file_id=42, headers={"Range": "bytes=-0"}))
    assert resp_zero_suffix.status == 416

    zero_info = {"content_id": 600, "size": 0, "hash": "h0", "name": "empty.mp3"}
    zero_streamer, _ = _make_streamer(file_info=zero_info)
    resp_zero_full = await zero_streamer.handle_stream(_make_request(file_id=600))
    assert resp_zero_full.status == 200
    assert resp_zero_full.headers["Content-Length"] == "0"
    assert resp_zero_full.headers["Content-Type"] == "audio/mpeg"

    resp_zero_range = await zero_streamer.handle_stream(_make_request(file_id=600, headers={"Range": "bytes=0-10"}))
    assert resp_zero_range.status == 416
    assert resp_zero_range.headers["Content-Range"] == "bytes */0"


@pytest.mark.asyncio
async def test_get_file_info_rejects_trashed_files(in_memory_db):
    import time
    from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository
    from core_app.infrastructure.database.main_db.repositories.trash_repository import TrashRepository

    cur = in_memory_db.main_db._get_conn().cursor()
    cur.execute("SELECT id FROM folders WHERE parent_id IS NULL AND name = 'TDrive'")
    root_id = cur.fetchone()["id"]
    file_repo = FileRepository(in_memory_db.main_db)
    _, active_map = file_repo.add_file(root_id, "active.mp3", time.time(), file_hash="h_act", size=1024)
    _, trashed_map = file_repo.add_file(root_id, "deleted.mp3", time.time(), file_hash="h_del", size=1024)
    TrashRepository(in_memory_db.main_db).soft_delete_item(trashed_map, "file")

    streamer = VideoStreamer(AsyncMock(), in_memory_db.main_db)
    assert await streamer._get_file_info(active_map) is not None
    assert await streamer._get_file_info(trashed_map) is None


@pytest.mark.asyncio
async def test_p1_video_streamer_stop_restart_and_image_mime():
    """P1 2.3 & 2.4: stop() resets runner/site/port & caches for clean restart and detects PNG/WEBP/GIF MIMEs."""
    preview_svc = MagicMock()
    preview_svc.get_preview_bytes = AsyncMock(
        side_effect=[
            b"\x89PNG\r\n\x1a\n" + b"\x00" * 10,
            b"GIF89a" + b"\x00" * 10,
            b"RIFF\x12\x00\x00\x00WEBP" + b"\x00" * 10,
        ]
    )
    fs = MagicMock()
    fs.preview_service = preview_svc

    streamer = VideoStreamer(AsyncMock(), MagicMock())
    streamer.attach_file_service(fs)
    streamer.cache_doc_bytes(1, False, b"%PDF-1.4")
    streamer._file_info_cache[1] = (999999.0, {"id": 1})

    await streamer.start()
    first_port = streamer.port
    assert isinstance(first_port, int) and first_port > 0

    for idx, expected_mime in enumerate(["image/png", "image/gif", "image/webp"], start=1):
        req = MagicMock()
        req.query = {"token": streamer.session_token}
        req.match_info = {"map_id": str(idx)}
        resp = await streamer.handle_preview_image(req)
        assert resp.status == 200
        assert resp.headers["Content-Type"] == expected_mime

    await streamer.stop()
    assert streamer.runner is None
    assert streamer.site is None
    assert streamer.port is None
    assert len(streamer._doc_bytes_cache) == 0
    assert len(streamer._file_info_cache) == 0

    await streamer.start()
    try:
        assert isinstance(streamer.port, int) and streamer.port > 0
    finally:
        await streamer.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "filename,expected_mime",
    [
        ("movie.mkv", "video/x-matroska"),
        ("clip.ts", "video/mp2t"),
        ("camera.m2ts", "video/mp2t"),
        ("stream.flv", "video/x-flv"),
        ("mobile.m4v", "video/mp4"),
    ],
)
async def test_video_explicit_mime_types_and_write_eof(filename, expected_mime):
    info = {"content_id": 700, "size": 64, "hash": "hv", "name": filename}
    streamer, buf = _make_streamer(file_info=info)
    buf.read = AsyncMock(return_value=b"v" * 64)
    with _patch_stream_response():
        resp = await streamer.handle_stream(_make_request(file_id=700))
    assert resp.status == 200
    assert resp.headers["Content-Type"] == expected_mime
    resp.write_eof.assert_awaited_once()


@pytest.mark.asyncio
async def test_mid_stream_backend_error_closes_transport_and_returns_prepared_response():
    """Errors after prepare() must close transport rather than returning a second web.Response."""
    streamer, buf = _make_streamer(file_info=FILE_INFO)
    buf.read = AsyncMock(side_effect=ConnectionError("Telegram client not connected"))
    req = _make_request(file_id=42)

    with _patch_stream_response():
        resp = await streamer.handle_stream(req)

    assert isinstance(resp, _FakeStreamResponse)
    req.transport.close.assert_called_once()
    resp.write_eof.assert_not_awaited()


@pytest.mark.asyncio
async def test_handle_stream_write_base_connection_error_silenced_without_error_log(caplog):
    """Client disconnects during response.write() are quiet debug events, not ERROR tracebacks."""
    streamer, buf = _make_streamer(file_info=FILE_INFO)
    buf.read = AsyncMock(return_value=b"x" * 1024)
    req = _make_request(file_id=42)
    created_responses = []

    class WriteConnectionErrorResponse(_FakeStreamResponse):
        def __init__(self, status=200, headers=None):
            super().__init__(status=status, headers=headers)
            created_responses.append(self)
            self.write = AsyncMock(side_effect=ConnectionError("Connection lost"))

    with (
        caplog.at_level(logging.ERROR, logger="core_app.application.preview.video.player"),
        patch(
            "core_app.application.preview.video.player.web.StreamResponse",
            WriteConnectionErrorResponse,
        ),
    ):
        resp = await streamer.handle_stream(req)

    assert created_responses and resp is created_responses[0]
    assert resp.status == 200
    resp.write_eof.assert_not_awaited()
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


@pytest.mark.asyncio
async def test_handle_stream_buffer_read_base_connection_error_logged_and_transport_closed(caplog):
    """A non-ConnectionResetError backend error from buffer.read() must still be reported."""
    streamer, buf = _make_streamer(file_info=FILE_INFO)
    buf.read = AsyncMock(side_effect=ConnectionError("Telegram client not connected"))
    req = _make_request(file_id=42)

    with (
        caplog.at_level(logging.ERROR, logger="core_app.application.preview.video.player"),
        _patch_stream_response(),
    ):
        resp = await streamer.handle_stream(req)

    assert isinstance(resp, _FakeStreamResponse)
    assert resp.status == 200
    req.transport.close.assert_called_once()
    assert any("Streaming error" in record.getMessage() for record in caplog.records)


@pytest.mark.asyncio
async def test_handle_stream_error_before_prepare_returns_500(caplog):
    """Errors raised before response.prepare() return an error response and log at ERROR."""
    streamer, _ = _make_streamer(file_info=FILE_INFO)
    streamer._get_file_info = AsyncMock(side_effect=ConnectionError("metadata lookup failed"))
    req = _make_request(file_id=42)

    with caplog.at_level(logging.ERROR, logger="core_app.application.preview.video.player"):
        resp = await streamer.handle_stream(req)

    assert isinstance(resp, web.Response)
    assert resp.status == 500
    assert any("Streaming error" in record.getMessage() for record in caplog.records)


@pytest.mark.asyncio
async def test_cancel_streams_targets_only_requested_content_id():
    streamer = VideoStreamer.__new__(VideoStreamer)
    streamer.db = MagicMock()
    streamer.app = web.Application()
    streamer.runner = None
    streamer.site = None
    streamer.port = 9999
    streamer.session_token = "tok_cancel"

    async def fake_get_file_info(map_id):
        if map_id == 1:
            return {"content_id": 100, "size": 1024, "hash": "h1", "name": "a.mp4"}
        return {"content_id": 200, "size": 1024, "hash": "h2", "name": "b.mp4"}

    streamer._get_file_info = fake_get_file_info
    started = {100: asyncio.Event(), 200: asyncio.Event()}
    read_cancelled = {100: False, 200: False}

    async def slow_read(content_id, offset, length, file_size, file_hash, **kwargs):
        started[content_id].set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            read_cancelled[content_id] = True
            raise

    buffer = MagicMock()
    buffer.read = AsyncMock(side_effect=slow_read)
    streamer.buffer = buffer

    task_a = asyncio.create_task(streamer.handle_stream(_make_request(token="tok_cancel", file_id=1)))
    task_b = asyncio.create_task(streamer.handle_stream(_make_request(token="tok_cancel", file_id=2)))
    try:
        with _patch_stream_response():
            await asyncio.wait_for(asyncio.gather(started[100].wait(), started[200].wait()), timeout=2.0)

            assert len(streamer._active_stream_tasks[100]) == 1
            assert len(streamer._active_stream_tasks[200]) == 1

            cancelled_count = streamer.cancel_streams(100)
            assert cancelled_count == 1

            await asyncio.wait_for(task_a, timeout=2.0)
            assert read_cancelled[100] is True
            assert read_cancelled[200] is False
            assert not task_b.done()
            assert 100 not in streamer._active_stream_tasks
            assert 200 in streamer._active_stream_tasks

            assert streamer.cancel_streams() == 1
            await asyncio.gather(task_b, return_exceptions=True)
            assert read_cancelled[200] is True
    finally:
        streamer.cancel_streams()
        await asyncio.gather(task_a, task_b, return_exceptions=True)


@pytest.mark.asyncio
async def test_stop_bounded_cleanup_cancels_tasks_and_futures():
    streamer = VideoStreamer(AsyncMock(), MagicMock())
    streamer._STOP_CLEANUP_TIMEOUT_SEC = 0.05
    cleanup_started = asyncio.Event()

    class HangingRunner:
        async def cleanup(self):
            cleanup_started.set()
            await asyncio.sleep(60)

    streamer.runner = HangingRunner()

    async def never():
        await asyncio.sleep(60)

    request_task = asyncio.create_task(never())
    stream_task = asyncio.create_task(never())
    streamer._active_request_tasks.add(request_task)
    streamer._active_stream_tasks[7] = {stream_task}

    loop = asyncio.get_running_loop()
    thumb_future = loop.create_future()
    avatar_future = loop.create_future()
    streamer._tg_thumb_inflight[(1, 2, False)] = thumb_future
    streamer._tg_avatar_inflight[3] = avatar_future
    streamer._put_tg_thumb_neg_cache(1, 2, False)

    started_at = time.monotonic()
    await asyncio.wait_for(streamer.stop(), timeout=1.0)
    elapsed = time.monotonic() - started_at

    assert streamer._closing is True
    assert streamer.runner is None
    assert streamer.site is None
    assert streamer.port is None
    assert cleanup_started.is_set()
    assert elapsed < 1.0
    await asyncio.sleep(0)
    assert request_task.done()
    assert stream_task.done()
    assert thumb_future.cancelled()
    assert avatar_future.cancelled()
    assert len(streamer._tg_thumb_neg_cache) == 0
    assert streamer._active_stream_tasks == {}
    await asyncio.gather(request_task, stream_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_head_stream_returns_headers_without_calling_buffer_read():
    streamer, buffer = _make_streamer(file_info=FILE_INFO)
    buffer.read = AsyncMock(return_value=b"should-not-be-read")
    req = _make_request(file_id=42, headers={"Range": "bytes=100-200"})
    req.method = "HEAD"

    resp = await streamer.handle_stream(req)

    assert resp.status == 206
    assert resp.headers["Accept-Ranges"] == "bytes"
    assert resp.headers["Content-Length"] == "101"
    assert resp.headers["Content-Range"] == "bytes 100-200/1024"
    buffer.read.assert_not_awaited()


@pytest.mark.asyncio
async def test_seed_file_info_serves_head_without_db_query():
    streamer = VideoStreamer.__new__(VideoStreamer)
    streamer.buffer = AsyncMock()
    streamer.db = MagicMock()
    streamer.session_token = "test_token_123"
    streamer.seed_file_info(42, FILE_INFO)
    req = _make_request(file_id=42)
    req.method = "HEAD"

    mock_port = MagicMock()
    streamer._metadata_port = mock_port

    resp = await streamer.handle_stream(req)

    assert resp.status == 200
    assert resp.headers["Content-Length"] == "1024"
    mock_port.get_active_stream_file_info.assert_not_called()
    streamer.buffer.read.assert_not_awaited()


@pytest.mark.asyncio
async def test_handle_stream_query_flags_disable_readahead_and_realtime_demand():
    streamer, buffer = _make_streamer(file_info=FILE_INFO)
    buffer.read = AsyncMock(side_effect=[b"x" * 1024, b"x" * 1024, b"x" * 1024])

    req_bg_num = _make_request(file_id=42)
    req_bg_num.query = {"token": "test_token_123", "readahead": "0", "background": "1"}

    req_bg_word = _make_request(file_id=42)
    req_bg_word.query = {"token": "test_token_123", "readahead": "false", "background": "true"}

    req_default = _make_request(file_id=42)
    req_default.query = {"token": "test_token_123"}

    with _patch_stream_response():
        await streamer.handle_stream(req_bg_num)
        await streamer.handle_stream(req_bg_word)
        await streamer.handle_stream(req_default)

    assert buffer.read.await_count == 3
    kwargs_num = buffer.read.await_args_list[0].kwargs
    kwargs_word = buffer.read.await_args_list[1].kwargs
    kwargs_default = buffer.read.await_args_list[2].kwargs

    assert kwargs_num["readahead"] is False
    assert kwargs_num["realtime_demand"] is False
    assert kwargs_word["readahead"] is False
    assert kwargs_word["realtime_demand"] is False
    assert "readahead" not in kwargs_default
    assert "realtime_demand" not in kwargs_default


@pytest.mark.asyncio
async def test_handle_stream_aborts_before_write_when_transport_closes_during_read(caplog):
    streamer, buffer = _make_streamer(file_info=FILE_INFO)
    req = _make_request(file_id=42)
    req.transport.is_closing.return_value = False
    created_responses = []

    class _CapturingResponse(_FakeStreamResponse):
        def __init__(self, status=200, headers=None):
            super().__init__(status=status, headers=headers)
            created_responses.append(self)

    async def _slow_read(*_args, **_kwargs):
        req.transport.is_closing.return_value = True
        return b"x" * 1024

    buffer.read = AsyncMock(side_effect=_slow_read)

    with (
        caplog.at_level(logging.DEBUG, logger="core_app.application.preview.video.player"),
        patch("core_app.application.preview.video.player.web.StreamResponse", _CapturingResponse),
    ):
        resp = await streamer.handle_stream(req)

    assert resp is created_responses[0]
    resp.write.assert_not_awaited()
    assert not any(r.levelno >= logging.ERROR for r in caplog.records)
