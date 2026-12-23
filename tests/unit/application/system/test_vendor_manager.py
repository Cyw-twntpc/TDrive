"""Unit tests for vendor extraction utilities and VendorComponentManager."""

import asyncio
import hashlib
import io
import zipfile
from unittest.mock import patch

import aiohttp
import pytest

from core_app.application.system.vendor_manager import VendorComponentManager
from core_app.core.app_info import VENDOR_COMPONENTS
from core_app.core.errors import ErrorCode
from core_app.core.utils import (
    ensure_extracted,
    extract_zip_safely,
    invalidate_vendor_cache,
    is_vendor_dir_valid,
)


def _build_vlc_zip_bytes(wrapped: bool = False) -> bytes:
    """Create a minimal valid vlc.zip archive matching required marker files."""
    buf = io.BytesIO()
    prefix = "vlc-3.0.21/" if wrapped else ""
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"{prefix}libvlc.dll", b"MZ_VLC_DLL")
        zf.writestr(f"{prefix}libvlccore.dll", b"MZ_VLCCORE_DLL")
        zf.writestr(f"{prefix}plugins/dummy.dll", b"PLUGIN")
    return buf.getvalue()


class _FakeStreamContent:
    def __init__(self, payload: bytes, chunk_size: int = 8, fail_after: int | None = None):
        self._payload = payload
        self._chunk_size = chunk_size
        self._fail_after = fail_after

    async def iter_chunked(self, _n: int):
        sent = 0
        for i in range(0, len(self._payload), self._chunk_size):
            if self._fail_after is not None and sent >= self._fail_after:
                raise aiohttp.ClientPayloadError("Simulated mid-stream network drop")
            piece = self._payload[i : i + self._chunk_size]
            sent += len(piece)
            yield piece


class _FakeResponse:
    def __init__(
        self,
        status: int,
        body: bytes = b"",
        text_body: str = "",
        json_data=None,
        headers: dict | None = None,
        fail_after: int | None = None,
    ):
        self.status = status
        self.headers = headers or {}
        self.request_info = None
        self.history = ()
        self._text_body = text_body
        self._json_data = json_data
        self.content = _FakeStreamContent(body, chunk_size=16, fail_after=fail_after)

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def text(self, encoding="utf-8", errors="replace"):
        return self._text_body

    async def json(self):
        return self._json_data


class _FakeSession:
    def __init__(self, handler):
        self._handler = handler

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def get(self, url, **kwargs):
        return self._handler(url, kwargs)


class TestVendorExtractionUtils:
    def test_extract_zip_safely_flattens_wrapper_and_validates_markers(self, tmp_path):
        zip_path = tmp_path / "vlc.zip"
        zip_path.write_bytes(_build_vlc_zip_bytes(wrapped=True))
        target = tmp_path / "vendor" / "vlc"

        extract_zip_safely(zip_path, target, component_name="vlc")

        assert is_vendor_dir_valid("vlc", target)
        assert (target / "libvlc.dll").read_bytes() == b"MZ_VLC_DLL"
        assert (target / "plugins" / "dummy.dll").is_file()

    def test_extract_zip_safely_rejects_zip_slip(self, tmp_path):
        evil_zip = tmp_path / "evil.zip"
        with zipfile.ZipFile(evil_zip, "w") as zf:
            zf.writestr("../../outside.txt", b"pwned")
            zf.writestr("libvlc.dll", b"x")
            zf.writestr("libvlccore.dll", b"y")

        target = tmp_path / "vendor" / "vlc"
        with pytest.raises(ValueError, match="Unsafe zip entry path rejected"):
            extract_zip_safely(evil_zip, target, component_name="vlc")
        assert not (tmp_path / "outside.txt").exists()

    def test_ensure_extracted_does_not_cache_missing_dir(self, tmp_path):
        invalidate_vendor_cache("vlc")
        vendor_root = tmp_path / "vendor"
        vendor_root.mkdir()

        with (
            patch("core_app.core.utils.get_writable_vendor_dir", return_value=vendor_root),
            patch("core_app.core.utils.get_vendor_search_dirs", return_value=[vendor_root]),
        ):
            missing_target = ensure_extracted("vlc")
            assert not is_vendor_dir_valid("vlc", missing_target)

            # Now place a valid zip and verify ensure_extracted picks it up without stale cache
            (vendor_root / "vlc.zip").write_bytes(_build_vlc_zip_bytes(wrapped=False))
            extracted = ensure_extracted("vlc")
            assert is_vendor_dir_valid("vlc", extracted)
        invalidate_vendor_cache("vlc")


class TestVendorComponentManager:
    @pytest.mark.asyncio
    async def test_download_verify_and_extract_success(self, tmp_path, monkeypatch):
        payload = _build_vlc_zip_bytes()
        expected_sha = hashlib.sha256(payload).hexdigest()
        monkeypatch.setitem(VENDOR_COMPONENTS["vlc"], "sha256", expected_sha)

        def handler(url, kwargs):
            return _FakeResponse(
                200,
                body=payload,
                headers={"Content-Length": str(len(payload)), "ETag": '"v1"'},
            )

        mgr = VendorComponentManager(vendor_dir=tmp_path, session_factory=lambda: _FakeSession(handler))
        events = []
        res = await mgr.ensure_component("vlc", progress_callback=events.append)

        assert res["success"] is True
        assert mgr.is_installed("vlc")
        assert any(e["status"] == "verifying" for e in events)
        assert any(e["status"] == "extracting" for e in events)
        assert events[-1]["status"] == "installed"
        assert not (tmp_path / ".downloads" / "vlc.zip.part").exists()

    @pytest.mark.asyncio
    async def test_resumable_download_after_network_drop(self, tmp_path, monkeypatch):
        payload = _build_vlc_zip_bytes() * 5  # larger payload -> multiple chunks
        # Wait: ensure_component validates marker files on extracted zip, so keep valid zip bytes
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("libvlc.dll", b"A" * 200)
            zf.writestr("libvlccore.dll", b"B" * 200)
        payload = buf.getvalue()
        expected_sha = hashlib.sha256(payload).hexdigest()
        monkeypatch.setitem(VENDOR_COMPONENTS["vlc"], "sha256", expected_sha)
        cut_at = len(payload) // 2
        range_headers_seen = []

        # Attempt 1: drop mid-stream on every retry
        def failing_handler(url, kwargs):
            req_headers = kwargs.get("headers") or {}
            range_headers_seen.append(req_headers.get("Range"))
            if "Range" in req_headers:
                start = int(req_headers["Range"].split("=")[1].rstrip("-"))
                return _FakeResponse(
                    206,
                    body=payload[start:],
                    headers={
                        "Content-Range": f"bytes {start}-{len(payload) - 1}/{len(payload)}",
                        "Content-Length": str(len(payload) - start),
                        "ETag": '"etag1"',
                    },
                    fail_after=0,  # fail immediately on retries in phase 1
                )
            return _FakeResponse(
                200,
                body=payload,
                headers={"Content-Length": str(len(payload)), "ETag": '"etag1"'},
                fail_after=cut_at,
            )

        mgr = VendorComponentManager(vendor_dir=tmp_path, session_factory=lambda: _FakeSession(failing_handler))
        with patch("core_app.application.system.resumable_download.asyncio.sleep", return_value=None):
            res1 = await mgr.ensure_component("vlc")

        assert res1["success"] is False
        assert res1["error_code"] == ErrorCode.COMPONENT_DOWNLOAD_FAILED
        assert res1["resumable"] is True
        part_file = tmp_path / ".downloads" / "vlc.zip.part"
        assert part_file.is_file()
        saved_bytes = part_file.stat().st_size
        assert 0 < saved_bytes < len(payload)

        # Attempt 2: server honors Range and returns remaining bytes via 206
        observed_resume_ranges = []

        def resume_handler(url, kwargs):
            req_headers = kwargs.get("headers") or {}
            observed_resume_ranges.append(req_headers.get("Range"))
            start = int(req_headers["Range"].split("=")[1].rstrip("-"))
            return _FakeResponse(
                206,
                body=payload[start:],
                headers={
                    "Content-Range": f"bytes {start}-{len(payload) - 1}/{len(payload)}",
                    "Content-Length": str(len(payload) - start),
                    "ETag": '"etag1"',
                },
            )

        mgr._session_factory = lambda: _FakeSession(resume_handler)
        res2 = await mgr.ensure_component("vlc")

        assert res2["success"] is True
        assert observed_resume_ranges == [f"bytes={saved_bytes}-"]
        assert mgr.is_installed("vlc")

    @pytest.mark.asyncio
    async def test_416_already_complete_proceeds_to_verify_and_extract(self, tmp_path, monkeypatch):
        payload = _build_vlc_zip_bytes()
        expected_sha = hashlib.sha256(payload).hexdigest()
        monkeypatch.setitem(VENDOR_COMPONENTS["vlc"], "sha256", expected_sha)

        downloads_dir = tmp_path / ".downloads"
        downloads_dir.mkdir(parents=True)
        (downloads_dir / "vlc.zip.part").write_bytes(payload)

        def handler(url, kwargs):
            return _FakeResponse(416, headers={"Content-Range": f"bytes */{len(payload)}"})

        mgr = VendorComponentManager(vendor_dir=tmp_path, session_factory=lambda: _FakeSession(handler))
        res = await mgr.ensure_component("vlc")
        assert res["success"] is True
        assert mgr.is_installed("vlc")

    @pytest.mark.asyncio
    async def test_sha256_mismatch_deletes_corrupt_archive(self, tmp_path, monkeypatch):
        payload = _build_vlc_zip_bytes()
        wrong_sha = "0" * 64
        monkeypatch.setitem(VENDOR_COMPONENTS["vlc"], "sha256", wrong_sha)

        def handler(url, kwargs):
            return _FakeResponse(200, body=payload, headers={"Content-Length": str(len(payload))})

        mgr = VendorComponentManager(vendor_dir=tmp_path, session_factory=lambda: _FakeSession(handler))
        res = await mgr.ensure_component("vlc")

        assert res["success"] is False
        assert res["error_code"] == ErrorCode.COMPONENT_VERIFY_FAILED
        assert not mgr.is_installed("vlc")
        assert not (tmp_path / ".downloads" / "vlc.zip.part").exists()

    @pytest.mark.asyncio
    async def test_cancel_download_preserves_partial_progress(self, tmp_path):
        payload = _build_vlc_zip_bytes() * 4
        started = asyncio.Event()

        class _SlowContent:
            async def iter_chunked(self, _n):
                yield payload[:16]
                started.set()
                await asyncio.sleep(5)

        class _SlowResp(_FakeResponse):
            def __init__(self):
                super().__init__(200, body=payload, headers={"Content-Length": str(len(payload))})
                self.content = _SlowContent()

        def handler(url, kwargs):
            return _SlowResp()

        mgr = VendorComponentManager(vendor_dir=tmp_path, session_factory=lambda: _FakeSession(handler))
        task = asyncio.create_task(mgr.ensure_component("vlc"))
        await asyncio.wait_for(started.wait(), timeout=2.0)
        assert mgr.cancel_download("vlc") is True
        res = await task

        assert res["success"] is False
        assert res["error_code"] == ErrorCode.CANCELLED
        assert res["resumable"] is True
        assert (tmp_path / ".downloads" / "vlc.zip.part").stat().st_size == 16

    @pytest.mark.asyncio
    async def test_concurrent_listener_cleanup_and_permission_error_handling(self, tmp_path, monkeypatch):
        """P1 2.6: Concurrent joiner listener must be removed on completion and PermissionError returns actionable error."""
        payload = _build_vlc_zip_bytes()
        expected_sha = hashlib.sha256(payload).hexdigest()
        monkeypatch.setitem(VENDOR_COMPONENTS["vlc"], "sha256", expected_sha)
        entered_dl = asyncio.Event()
        release_dl = asyncio.Event()

        class _GatedResp(_FakeResponse):
            async def _slow_chunks(self):
                entered_dl.set()
                await release_dl.wait()
                yield payload

            def __init__(self):
                super().__init__(200, body=payload, headers={"Content-Length": str(len(payload))})
                self.content = type("C", (), {"iter_chunked": lambda _s, _n: self._slow_chunks()})()

        def handler(url, kwargs):
            return _GatedResp()

        mgr = VendorComponentManager(vendor_dir=tmp_path, session_factory=lambda: _FakeSession(handler))

        def cb_primary(_p):
            return None

        def cb_joiner(_p):
            return None

        t1 = asyncio.create_task(mgr.ensure_component("vlc", progress_callback=cb_primary))
        await asyncio.wait_for(entered_dl.wait(), timeout=2.0)
        t2 = asyncio.create_task(mgr.ensure_component("vlc", progress_callback=cb_joiner))
        await asyncio.sleep(0.02)
        assert cb_joiner in mgr._progress_listeners
        release_dl.set()
        res1, res2 = await asyncio.gather(t1, t2)
        assert res1["success"] is True and res2["success"] is True
        assert cb_joiner not in mgr._progress_listeners

        # PermissionError during extraction returns COMPONENT_EXTRACT_FAILED with resumable hint
        with patch(
            "core_app.application.system.vendor_manager.extract_zip_safely", side_effect=PermissionError("dll locked")
        ):
            perm_res = await mgr.ensure_component("vlc", reinstall=True)
        assert perm_res["success"] is False
        assert perm_res["error_code"] == ErrorCode.COMPONENT_EXTRACT_FAILED
        assert "in use" in perm_res["error_message"]

    @pytest.mark.asyncio
    async def test_p2_resumable_download_restarts_cleanly_on_invalid_206_content_range(self, tmp_path):
        """P2 3.4: Invalid/mismatched 206 Content-Range clears corrupt .part and retries a clean GET from byte 0."""
        from core_app.application.system.resumable_download import download_with_resume

        part_path = tmp_path / "payload.bin.part"
        meta_path = tmp_path / "payload.bin.meta.json"
        part_path.write_bytes(b"STALE_PART_")
        full_payload = b"CLEAN_FULL_FILE_CONTENT"
        seen_ranges = []

        def handler(url, kwargs):
            req_headers = kwargs.get("headers") or {}
            seen_ranges.append(req_headers.get("Range"))
            if len(seen_ranges) == 1:
                return _FakeResponse(
                    206,
                    body=b"WRONG_SLICE",
                    headers={"Content-Range": "bytes 999-1009/2000", "Content-Length": "11"},
                )
            return _FakeResponse(
                200,
                body=full_payload,
                headers={"Content-Length": str(len(full_payload))},
            )

        session = _FakeSession(handler)
        res = await download_with_resume(session, "https://example.com/payload.bin", part_path, meta_path)
        assert res["success"] is True
        assert res["resumed"] is False
        assert part_path.read_bytes() == full_payload
        assert seen_ranges[0] == "bytes=11-"
        assert seen_ranges[1] is None

    @pytest.mark.asyncio
    async def test_pinned_sha256_is_the_only_expected_digest(self, tmp_path, monkeypatch):
        """Security: pinned VENDOR_COMPONENTS hash is authoritative and no remote digest manifest is fetched."""
        rogue_payload = _build_vlc_zip_bytes()
        pinned_sha = "b" * 64
        monkeypatch.setitem(VENDOR_COMPONENTS["vlc"], "sha256", pinned_sha)
        requested_urls = []

        def handler(url, kwargs):
            requested_urls.append(url)
            return _FakeResponse(200, body=rogue_payload, headers={"Content-Length": str(len(rogue_payload))})

        mgr = VendorComponentManager(vendor_dir=tmp_path, session_factory=lambda: _FakeSession(handler))
        res = await mgr.ensure_component("vlc")
        assert res["success"] is False
        assert res["error_code"] == ErrorCode.COMPONENT_VERIFY_FAILED
        assert not mgr.is_installed("vlc")
        assert len(requested_urls) == 1

    @pytest.mark.asyncio
    async def test_github_release_asset_digest_fallback_when_pinned_missing(self, tmp_path, monkeypatch):
        """When pinned sha256 is empty, resolve expected SHA-256 from GitHub runtime-assets release asset.digest."""
        payload = _build_vlc_zip_bytes()
        expected_sha = hashlib.sha256(payload).hexdigest()
        monkeypatch.setitem(VENDOR_COMPONENTS["vlc"], "sha256", "")
        requested_urls = []

        def handler(url, kwargs):
            requested_urls.append(url)
            if "api.github.com/repos/" in url and "/releases/tags/runtime-assets" in url:
                return _FakeResponse(
                    200,
                    json_data={
                        "tag_name": "runtime-assets",
                        "assets": [
                            {"name": "vlc.zip", "digest": f"sha256:{expected_sha}"},
                        ],
                    },
                )
            return _FakeResponse(200, body=payload, headers={"Content-Length": str(len(payload))})

        mgr = VendorComponentManager(vendor_dir=tmp_path, session_factory=lambda: _FakeSession(handler))
        res = await mgr.ensure_component("vlc")
        assert res["success"] is True
        assert mgr.is_installed("vlc")
        assert any("/releases/tags/runtime-assets" in u for u in requested_urls)

    @pytest.mark.asyncio
    async def test_missing_sha256_fails_closed(self, tmp_path, monkeypatch):
        """Security: if neither pinned nor GitHub release asset.digest exists, fail closed without downloading."""
        payload = _build_vlc_zip_bytes()
        monkeypatch.setitem(VENDOR_COMPONENTS["vlc"], "sha256", "")
        requested_urls = []

        def handler(url, kwargs):
            requested_urls.append(url)
            if "api.github.com/repos/" in url:
                return _FakeResponse(404)
            return _FakeResponse(200, body=payload, headers={"Content-Length": str(len(payload))})

        mgr = VendorComponentManager(vendor_dir=tmp_path, session_factory=lambda: _FakeSession(handler))
        res = await mgr.ensure_component("vlc")
        assert res["success"] is False
        assert res["error_code"] == ErrorCode.COMPONENT_VERIFY_FAILED
        assert not mgr.is_installed("vlc")
        assert all(not u.endswith("vlc.zip") for u in requested_urls)
