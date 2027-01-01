"""Unit tests for ingest proxy credential redaction and async MSE capture persistence."""

import base64
import logging
import pytest

from core_app.application.ingest.mse_capture import MseCaptureSession
from core_app.presentation.native_ui.workspace.isolated_profile import (
    _redact_proxy_url_for_log,
    apply_ingest_proxy,
)


def test_redact_proxy_url_masks_credentials_and_handles_invalid_port():
    assert _redact_proxy_url_for_log("http://alice:supersecret@proxy.example:99999") == "http://***@proxy.example:99999"
    assert _redact_proxy_url_for_log("socks5://user:p@ss@host.local:1080/path") == "socks5://***@host.local:1080/path"
    assert _redact_proxy_url_for_log("http://plain.example:8080") == "http://plain.example:8080"


def test_apply_ingest_proxy_redacts_credentials_in_warning_log(caplog):
    caplog.set_level(logging.WARNING)
    proxy = apply_ingest_proxy("http://alice:supersecret@proxy.example:99999")
    try:
        assert proxy.type() == proxy.ProxyType.NoProxy
        warning_text = "\n".join(r.getMessage() for r in caplog.records)
        assert "alice" not in warning_text
        assert "supersecret" not in warning_text
        assert "***@proxy.example:99999" in warning_text
    finally:
        apply_ingest_proxy("")


@pytest.mark.asyncio
async def test_mse_session_enqueue_b64_batch_preserves_order_and_acleanup(tmp_path):
    sess = MseCaptureSession("ord1", tmp_path, page_url="https://example.com", title="demo")
    seen_stats = []
    p1 = b"FIRST-SEGMENT-"
    p2 = b"SECOND-SEGMENT-"
    p3 = b"THIRD-SEGMENT"

    assert sess.enqueue_b64_batch(
        [{"trackId": "t_1", "mime": "video/mp4", "b64": base64.b64encode(p1).decode()}],
        on_written=seen_stats.append,
    )
    assert sess.enqueue_b64_batch(
        [
            {"trackId": "t_1", "mime": "video/mp4", "b64": base64.b64encode(p2).decode()},
            {"trackId": "t_1", "mime": "video/mp4", "b64": base64.b64encode(p3).decode()},
        ],
        on_written=seen_stats.append,
    )
    await sess.flush_pending_writes()

    track_path = sess.tracks["t_1"]["path"]
    assert track_path.read_bytes() == p1 + p2 + p3
    assert len(seen_stats) == 2
    assert seen_stats[-1]["total_bytes"] == len(p1 + p2 + p3)

    await sess.acleanup()
    assert not sess.session_dir.exists()


def test_stream_progress_adapter_normalizes_encrypting_stage_to_uploading():
    from core_app.application.ingest.ingest_service import IngestService

    svc = IngestService.__new__(IngestService)
    events = []
    svc._progress_callback = events.append
    cb = svc._make_stream_progress_adapter(
        task_id="ing_norm_1",
        domain="example.com",
        file_name="clip.mp4",
        estimated_bytes=100,
    )
    cb("ing_norm_1", 50, 100, "encrypting")
    assert len(events) == 1
    assert events[0]["stage"] == "uploading"
    assert events[0]["stage_progress"] == 50


@pytest.mark.asyncio
async def test_enqueue_mse_mux_ingest_awaits_acleanup_on_empty_session(tmp_path):
    from unittest.mock import AsyncMock, MagicMock
    from core_app.application.ingest.mse_mux_runner import MseMuxRunnerMixin

    class _DummyRunner(MseMuxRunnerMixin):
        pass

    runner = _DummyRunner()
    sess = MseCaptureSession("empty1", tmp_path, page_url="https://example.com", title="empty")
    sess.enqueue_b64_batch(
        [{"trackId": "t_1", "mime": "video/mp4", "b64": base64.b64encode(b"DATA").decode()}],
    )
    sess.get_stats = MagicMock(return_value={"total_bytes": 0})
    sess.acleanup = AsyncMock(wraps=sess.acleanup)

    res = await runner.enqueue_mse_mux_ingest(sess, save_mode="local", local_dir=str(tmp_path))
    assert res["success"] is False
    sess.acleanup.assert_awaited_once()
    assert sess._writer_task is None


def test_media_hooks_avoid_full_clone_and_idle_slice_copy():
    from core_app.presentation.native_ui.workspace.isolated_profile import (
        _MSE_CAPTURE_HOOK_JS,
        _RESPONSE_SNIFF_HOOK_JS,
    )

    assert "resp.body.getReader" in _RESPONSE_SNIFF_HOOK_JS
    assert "reader.cancel()" in _RESPONSE_SNIFF_HOOK_JS
    assert "if (state.enabled || needInit)" in _MSE_CAPTURE_HOOK_JS


@pytest.mark.asyncio
async def test_sniff_worker_size_probe_and_manifest_estimate():
    from unittest.mock import MagicMock
    from core_app.application.ingest.sniff_worker import SniffWorker, _estimate_manifest_bytes

    hls = "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=2000000\n#EXTINF:10.0,\nseg1.ts\n#EXTINF:20.0,\nseg2.ts\n"
    assert _estimate_manifest_bytes(hls, is_hls=True) == int((2000000 / 8.0) * 30.0)

    dash = '<MPD mediaPresentationDuration="PT1M30S"><Representation bandwidth="4000000"/></MPD>'
    assert _estimate_manifest_bytes(dash, is_hls=False) == int((4000000 / 8.0) * 90.0)

    class _FakeResp:
        def __init__(self, status, headers):
            self.status = status
            self.headers = headers

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

    fake_session = MagicMock()
    fake_session.head = MagicMock(
        return_value=_FakeResp(200, {"Content-Type": "video/mp4", "Content-Length": "12345678"})
    )
    worker = SniffWorker()
    res = await worker.inspect_candidate("https://cdn.example/video.mp4", session=fake_session)
    assert res["valid"] is True
    assert res["content_length"] == 12345678
    assert res["is_size_estimated"] is False
    fake_session.head.assert_called_once()

    fake_session_range = MagicMock()
    fake_session_range.head = MagicMock(return_value=_FakeResp(405, {}))
    fake_session_range.get = MagicMock(
        return_value=_FakeResp(206, {"Content-Type": "video/mp4", "Content-Range": "bytes 0-0/9876543"})
    )
    res_range = await worker.inspect_candidate("https://cdn.example/video2.mp4", session=fake_session_range)
    assert res_range["valid"] is True
    assert res_range["content_length"] == 9876543
    assert res_range["is_size_estimated"] is False
