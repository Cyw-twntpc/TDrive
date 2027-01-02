"""External dependency degradation matrix for Telegram, yt-dlp, FFmpeg, VLC, and LibreOffice."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest

from core_app.application.ingest.ytdlp_manager import YtDlpManager
from core_app.application.system.vendor_manager import VendorComponentManager
from core_app.core.errors import ErrorCode


def _make_offline_session_factory(error_msg: str = "offline"):
    """Create a fake aiohttp.ClientSession factory whose GET calls raise ClientError."""

    class _FailingCtx:
        async def __aenter__(self):
            raise aiohttp.ClientError(error_msg)

        async def __aexit__(self, *_args):
            return False

    class _FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        def get(self, *_args, **_kwargs):
            return _FailingCtx()

    return lambda: _FakeSession()


class TestExternalDependencyDegradationMatrix:
    """Verify graceful error codes and safe fallback when external runtimes or networks fail."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("component", ["vlc", "LibreOffice", "ffmpeg"])
    async def test_vendor_missing_returns_not_installed_and_handles_download_failure(
        self, tmp_path: Path, component: str, monkeypatch
    ):
        from core_app.application.system import resumable_download

        monkeypatch.setattr(resumable_download.asyncio, "sleep", AsyncMock())
        manager = VendorComponentManager(
            vendor_dir=tmp_path / "vendor",
            search_dirs=[tmp_path / "vendor"],
            session_factory=_make_offline_session_factory("network unreachable"),
        )
        assert manager.is_installed(component) is False

        status = manager.get_component_status(component)
        assert status["installed"] is False

        result = await manager.ensure_component(component)
        assert result["success"] is False
        assert result["error_code"] in (
            ErrorCode.COMPONENT_DOWNLOAD_FAILED,
            ErrorCode.COMPONENT_VERIFY_FAILED,
            ErrorCode.INVALID_OPERATION,
        )

    @pytest.mark.asyncio
    async def test_ytdlp_missing_and_network_failure_degrades_gracefully(self, tmp_path: Path):
        manager = YtDlpManager(
            vendor_dir=tmp_path / "vendor",
            session_factory=_make_offline_session_factory("offline"),
        )
        assert manager.is_ready() is False
        assert manager.get_ytdlp_path() is None
        assert manager.get_deno_path() is None

        res = await manager.update_ytdlp(force=True)
        assert res["success"] is False
        assert res["error_code"] in (
            ErrorCode.COMPONENT_DOWNLOAD_FAILED,
            ErrorCode.COMPONENT_VERIFY_FAILED,
        )

    def test_libreoffice_missing_reports_missing_component_error(self, tmp_path: Path, monkeypatch):
        from core_app.application.preview.document import viewer as doc_viewer

        monkeypatch.setattr(doc_viewer.shutil, "which", lambda _cmd: None)
        monkeypatch.setattr(doc_viewer.utils, "find_installed_vendor_dir", lambda _name: None)

        fake_doc = tmp_path / "report.docx"
        fake_doc.write_bytes(b"fake-docx")
        with pytest.raises((FileNotFoundError, RuntimeError)):
            doc_viewer.generate_pdf_preview(str(fake_doc), ".docx")

    @pytest.mark.asyncio
    async def test_telegram_rpc_offline_degrades_without_crash(self, monkeypatch):
        from core_app.core import utils

        events: list[str] = []
        disconnected = MagicMock()
        disconnected.is_connected.return_value = False
        disconnected.disconnect = AsyncMock()
        state_no_creds = SimpleNamespace(
            client=disconnected,
            connection_emitter=events.append,
            api_id=None,
            api_hash=None,
        )

        result = await utils.ensure_client_connected(state_no_creds)
        assert result is None
        assert events == ["lost", "restored"]

        # Verify offline connect failure triggers retry backoff and restores UI lock on cancel.
        events.clear()
        fake_client = MagicMock()
        fake_client.connect = AsyncMock(side_effect=OSError("MTProto unreachable"))
        fake_client.disconnect = AsyncMock()
        monkeypatch.setattr(utils, "TelegramClient", lambda *_args, **_kwargs: fake_client)
        monkeypatch.setattr(
            "core_app.application.auth.session_manager.SessionManager.load_session",
            lambda _api_id: "synthetic_session",
        )

        async def _cancel_sleep(_delay: float):
            raise __import__("asyncio").CancelledError()

        monkeypatch.setattr(utils.asyncio, "sleep", _cancel_sleep)

        state_offline = SimpleNamespace(
            client=disconnected,
            connection_emitter=events.append,
            api_id=12345,
            api_hash="synthetic_hash",
        )
        with pytest.raises(__import__("asyncio").CancelledError):
            await utils.ensure_client_connected(state_offline)
        assert events == ["lost", "restored"]

    def test_ffmpeg_missing_returns_none_from_video_thumbnail_generator(self, tmp_path: Path, monkeypatch):
        from core_app.application.file_system.thumbnail.video_generator import VideoThumbnailGenerator

        fake_video = tmp_path / "clip.mp4"
        fake_video.write_bytes(b"not-a-real-mp4")
        monkeypatch.setattr(
            "core_app.application.file_system.thumbnail.video_generator.cv2",
            None,
            raising=False,
        )
        result = VideoThumbnailGenerator.generate(str(fake_video))
        assert result is None
