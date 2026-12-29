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
