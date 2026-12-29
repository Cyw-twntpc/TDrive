"""Unit tests for UpdateManager and TDriveService runtime component guards."""

import hashlib
from unittest.mock import patch

import pytest

from core_app.application.system.update_manager import UpdateManager, parse_semver
from core_app.core.errors import ErrorCode
from core_app.core.settings_manager import SettingsManager
from core_app.presentation.web_bridge.app_service import TDriveService


class _FakeResponse:
    def __init__(
        self, status: int, json_data=None, body: bytes = b"", text_body: str = "", headers: dict | None = None
    ):
        self.status = status
        self._json_data = json_data
        self._text_body = text_body
        self.headers = headers or {}
        self.request_info = None
        self.history = ()
        self._body = body
        self.content = self

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def json(self):
        return self._json_data

    async def text(self, encoding="utf-8", errors="replace"):
        return self._text_body

    async def iter_chunked(self, _n: int):
        if self._body:
            yield self._body


class _FakeSession:
    def __init__(self, handler):
        self._handler = handler

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def get(self, url, **kwargs):
        return self._handler(url, kwargs)


class TestParseSemver:
    def test_valid_and_invalid_tags(self):
        assert parse_semver("1.0.0") == (1, 0, 0)
        assert parse_semver("v1.2.3") == (1, 2, 3)
        assert parse_semver("V2.10.4") == (2, 10, 4)
        assert parse_semver("runtime-assets") is None
        assert parse_semver("v1.2.0-beta.1") is None
        assert parse_semver("") is None
        assert parse_semver(None) is None


class TestUpdateManager:
    @pytest.mark.asyncio
    async def test_check_for_updates_filters_non_release_tags_and_never_downloads(self, tmp_path):
        downloaded_urls = []
        releases_payload = [
            {"tag_name": "runtime-assets", "draft": False, "prerelease": False, "assets": []},
            {"tag_name": "v2.0.0", "draft": True, "prerelease": False, "assets": []},
            {"tag_name": "v1.3.0-rc1", "draft": False, "prerelease": True, "assets": []},
            {"tag_name": "v1.0.0", "draft": False, "prerelease": False, "body": "Initial release", "assets": []},
            {
                "tag_name": "v1.2.0",
                "name": "TDrive v1.2.0",
                "draft": False,
                "prerelease": False,
                "published_at": "2026-12-01T10:00:00Z",
                "html_url": "https://github.com/Cyw-twntpc/TDrive/releases/tag/v1.2.0",
                "body": "### Highlights\n- Added feature A\n- Fixed bug B",
                "assets": [
                    {
                        "name": "TDrive-Setup-1.2.0.exe",
                        "size": 123456,
                        "browser_download_url": "https://github.com/Cyw-twntpc/TDrive/releases/download/v1.2.0/TDrive-Setup-1.2.0.exe",
                    },
                ],
            },
        ]

        def handler(url, kwargs):
            downloaded_urls.append(url)
            return _FakeResponse(200, json_data=releases_payload)

        settings = SettingsManager(settings_dir=str(tmp_path / "settings"))
        mgr = UpdateManager(
            current_version="1.1.0",
            updates_dir=tmp_path / "updates",
            settings_manager=settings,
            session_factory=lambda: _FakeSession(handler),
        )
        res = await mgr.check_for_updates(force=False)

        assert res["success"] is True
        assert res["update_available"] is True
        assert res["latest_version"] == "1.2.0"
        assert res["is_skipped"] is False
        assert "Added feature A" in res["release_notes"]
        assert res["asset_name"] == "TDrive-Setup-1.2.0.exe"
        # Ensure check_for_updates ONLY hits releases API and never downloads installer bytes
        assert len(downloaded_urls) == 1
        assert not (tmp_path / "updates" / "TDrive-Setup-1.2.0.exe").exists()

    @pytest.mark.asyncio
    async def test_skip_version_behaviour(self, tmp_path):
        releases_payload = [{"tag_name": "v1.2.0", "draft": False, "prerelease": False, "body": "Notes", "assets": []}]

        settings = SettingsManager(settings_dir=str(tmp_path / "settings"))
        mgr = UpdateManager(
            current_version="1.1.0",
            updates_dir=tmp_path / "updates",
            settings_manager=settings,
            session_factory=lambda: _FakeSession(lambda u, k: _FakeResponse(200, json_data=releases_payload)),
        )
        mgr.skip_version("v1.2.0")

        bg_res = await mgr.check_for_updates(force=False)
        assert bg_res["update_available"] is True
        assert bg_res["is_skipped"] is True

        manual_res = await mgr.check_for_updates(force=True)
        assert manual_res["is_skipped"] is False

    @pytest.mark.asyncio
    async def test_download_update_verifies_sha256_and_rejects_mismatch(self, tmp_path):
        installer_bytes = b"MZ_SETUP_PAYLOAD"
        good_sha = hashlib.sha256(installer_bytes).hexdigest()
        bad_sha = "f" * 64

        def handler(url, kwargs):
            return _FakeResponse(
                200,
                body=installer_bytes,
                headers={"Content-Length": str(len(installer_bytes))},
            )

        settings = SettingsManager(settings_dir=str(tmp_path / "settings"))
        mgr = UpdateManager(
            current_version="1.1.0",
            updates_dir=tmp_path / "updates",
            settings_manager=settings,
            session_factory=lambda: _FakeSession(handler),
        )
        fail_res = await mgr.download_update(
            download_url="https://github.com/Cyw-twntpc/TDrive/releases/download/v1.2.0/TDrive-Setup-1.2.0.exe",
            asset_name="TDrive-Setup-1.2.0.exe",
            expected_sha256=bad_sha,
        )
        assert fail_res["success"] is False
        assert fail_res["error_code"] == ErrorCode.UPDATE_VERIFY_FAILED
        assert not (tmp_path / "updates" / "TDrive-Setup-1.2.0.exe").exists()

        ok_res = await mgr.download_update(
            download_url="https://github.com/Cyw-twntpc/TDrive/releases/download/v1.2.0/TDrive-Setup-1.2.0.exe",
            asset_name="TDrive-Setup-1.2.0.exe",
            expected_sha256=good_sha,
        )
        assert ok_res["success"] is True
        assert (tmp_path / "updates" / "TDrive-Setup-1.2.0.exe").read_bytes() == installer_bytes

    @pytest.mark.asyncio
    async def test_download_update_uses_github_native_asset_digest(self, tmp_path):
        installer_bytes = b"MZ_NATIVE_DIGEST_SETUP"
        good_sha = hashlib.sha256(installer_bytes).hexdigest()
        bad_sha = "a" * 64

        def make_handler(digest_value):
            releases_payload = [
                {
                    "tag_name": "v2.1.0",
                    "draft": False,
                    "prerelease": False,
                    "body": "- Native digest check",
                    "assets": [
                        {
                            "name": "TDrive-Setup-2.1.0.exe",
                            "size": len(installer_bytes),
                            "digest": f"sha256:{digest_value}",
                            "browser_download_url": "https://github.com/Cyw-twntpc/TDrive/releases/download/v2.1.0/TDrive-Setup-2.1.0.exe",
                        }
                    ],
                }
            ]

            def handler(url, kwargs):
                if url.endswith("TDrive-Setup-2.1.0.exe"):
                    return _FakeResponse(
                        200,
                        body=installer_bytes,
                        headers={"Content-Length": str(len(installer_bytes))},
                    )
                return _FakeResponse(200, json_data=releases_payload)

            return handler

        settings = SettingsManager(settings_dir=str(tmp_path / "settings"))
        mgr = UpdateManager(
            current_version="2.0.0",
            updates_dir=tmp_path / "updates",
            settings_manager=settings,
            session_factory=lambda: _FakeSession(make_handler(bad_sha)),
        )
        check_bad = await mgr.check_for_updates(force=True)
        assert check_bad["asset_sha256"] == bad_sha
        fail_res = await mgr.download_update()
        assert fail_res["success"] is False
        assert fail_res["error_code"] == ErrorCode.UPDATE_VERIFY_FAILED

        mgr._session_factory = lambda: _FakeSession(make_handler(good_sha))
        check_ok = await mgr.check_for_updates(force=True)
        assert check_ok["asset_sha256"] == good_sha
        ok_res = await mgr.download_update()
        assert ok_res["success"] is True
        assert (tmp_path / "updates" / "TDrive-Setup-2.1.0.exe").read_bytes() == installer_bytes


class TestMissingComponentGuards:
    @pytest.mark.asyncio
    async def test_media_and_office_guards_return_component_missing(self, in_memory_db, tmp_path):
        import asyncio

        service = TDriveService(loop=asyncio.get_running_loop())
        try:
            # Isolate vendor_manager to an empty directory so both vlc and LibreOffice are missing
            empty_vendor = tmp_path / "empty_vendor"
            empty_vendor.mkdir()
            service.vendor_manager._custom_vendor_dir = empty_vendor
            service.vendor_manager._custom_search_dirs = [empty_vendor]

            v_res = await service.play_video(1)
            assert v_res == {"success": False, "error_code": ErrorCode.COMPONENT_MISSING, "missing_component": "vlc"}

            a_res = await service.play_audio(1)
            assert a_res == {"success": False, "error_code": ErrorCode.COMPONENT_MISSING, "missing_component": "vlc"}

            with patch.object(service, "_get_file_name_by_id", return_value="report.docx"):
                doc_res = await service.get_preview_file(1)
                assert doc_res["success"] is False
                assert doc_res["error_code"] == ErrorCode.COMPONENT_MISSING
                assert doc_res["missing_component"] == "LibreOffice"

            # PDF files must NOT require LibreOffice
            with patch.object(service, "_get_file_name_by_id", return_value="manual.pdf"):
                missing_pdf = await service._check_document_runtime_ready(1)
                assert missing_pdf is None
        finally:
            dw = getattr(getattr(service, "_file_service", None), "defrag_worker", None)
            tasks = []
            if dw is not None:
                tasks = [
                    t for t in (getattr(dw, "worker_task", None), getattr(dw, "timer_task", None)) if t is not None
                ]
                dw.stop()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            await service.close()


class TestAppVersionResolution:
    def test_app_version_matches_root_version_file(self):
        from pathlib import Path
        from core_app.core.app_info import APP_VERSION, get_app_version_tuple

        root_version = (
            (Path(__file__).resolve().parents[4] / "VERSION").read_text(encoding="utf-8").strip().lstrip("vV")
        )
        assert APP_VERSION == root_version
        parts = tuple(int(x) for x in root_version.split(".")[:3]) + (0,)
        assert get_app_version_tuple(APP_VERSION) == parts

    def test_load_app_version_frozen_and_error_cases(self, tmp_path, monkeypatch):
        import sys
        from core_app.core.app_info import load_app_version

        bundle_dir = tmp_path / "bundle"
        bundle_dir.mkdir()
        (bundle_dir / "VERSION").write_text("  v2.1.0\n", encoding="utf-8")

        monkeypatch.setattr(sys, "frozen", True, raising=False)
        monkeypatch.setattr(sys, "_MEIPASS", str(bundle_dir), raising=False)
        monkeypatch.setattr(sys, "executable", str(tmp_path / "TDrive.exe"))
        assert load_app_version() == "2.1.0"

        (bundle_dir / "VERSION").write_text("   \n", encoding="utf-8")
        with pytest.raises(RuntimeError, match="empty"):
            load_app_version()

        (bundle_dir / "VERSION").unlink()
        with pytest.raises(RuntimeError, match="not found"):
            load_app_version()


class TestP1FailClosedUpdateVerification:
    @pytest.mark.windows_only
    @pytest.mark.asyncio
    async def test_fail_closed_cached_check_download_and_launch_validation(self, tmp_path):
        """P1 2.5: Refuse unverified/corrupted installers on check, download, and launch (fail-closed)."""
        updates_dir = tmp_path / "updates"
        updates_dir.mkdir()
        corrupt_exe = updates_dir / "TDrive-Setup-2.3.0.exe"
        corrupt_exe.write_bytes(b"TAMPERED_EXE")

        good_bytes = b"VALID_EXE_PAYLOAD"
        good_sha = hashlib.sha256(good_bytes).hexdigest()

        releases_no_sha = [
            {
                "tag_name": "v2.3.0",
                "draft": False,
                "prerelease": False,
                "assets": [
                    {
                        "name": "TDrive-Setup-2.3.0.exe",
                        "size": len(corrupt_exe.read_bytes()),
                        "browser_download_url": "https://github.com/Cyw-twntpc/TDrive/releases/download/v2.3.0/TDrive-Setup-2.3.0.exe",
                    }
                ],
            }
        ]
        settings = SettingsManager(settings_dir=str(tmp_path / "settings"))
        mgr = UpdateManager(
            current_version="2.2.1",
            updates_dir=updates_dir,
            settings_manager=settings,
            session_factory=lambda: _FakeSession(lambda u, k: _FakeResponse(200, json_data=releases_no_sha)),
        )
        res_no_sha = await mgr.check_for_updates(force=True)
        assert res_no_sha["downloaded_installer_path"] == ""
        dl_no_sha = await mgr.download_update()
        assert dl_no_sha["success"] is False
        assert dl_no_sha["error_code"] == ErrorCode.UPDATE_VERIFY_FAILED

        # Now provide expected SHA matching good_bytes -> stale corrupt_exe must be rejected and unlinked
        releases_with_sha = [
            {
                "tag_name": "v2.3.0",
                "draft": False,
                "prerelease": False,
                "assets": [
                    {
                        "name": "TDrive-Setup-2.3.0.exe",
                        "size": len(corrupt_exe.read_bytes()),
                        "digest": f"sha256:{good_sha}",
                        "browser_download_url": "https://github.com/Cyw-twntpc/TDrive/releases/download/v2.3.0/TDrive-Setup-2.3.0.exe",
                    }
                ],
            }
        ]
        mgr._session_factory = lambda: _FakeSession(lambda u, k: _FakeResponse(200, json_data=releases_with_sha))
        res_corrupt = await mgr.check_for_updates(force=True)
        assert res_corrupt["downloaded_installer_path"] == ""
        assert not corrupt_exe.exists()

        # validate_installer fails closed if staged file is modified prior to launch
        corrupt_exe.write_bytes(b"TAMPERED_AFTER_DL")
        mgr._downloaded_installer_path = corrupt_exe
        mgr._expected_installer_sha256 = good_sha
        val_bad = mgr.validate_installer()
        assert val_bad["success"] is False
        assert val_bad["error_code"] == ErrorCode.UPDATE_VERIFY_FAILED

        corrupt_exe.write_bytes(good_bytes)
        with patch(
            "core_app.application.system.update_manager.ctypes.windll.shell32.ShellExecuteW", return_value=42
        ) as mock_exec:
            launch_res = mgr.launch_installer()
        assert launch_res["success"] is True
        args_passed = mock_exec.call_args.args[3]
        assert "/RESTARTAPPLICATIONS" not in args_passed
        assert "/LAUNCHAFTER" in args_passed

    @pytest.mark.windows_only
    @pytest.mark.asyncio
    async def test_rejects_untrusted_and_http_urls_and_handles_64bit_hinstance(self, tmp_path, monkeypatch):
        """Security & Win64 fix: updater rejects HTTP/untrusted hosts and handles HINSTANCE > 2**31."""
        monkeypatch.delenv("TDRIVE_UPDATE_API_URL", raising=False)
        settings = SettingsManager(settings_dir=str(tmp_path / "settings"))
        mgr = UpdateManager(
            current_version="2.2.1",
            updates_dir=tmp_path / "updates",
            settings_manager=settings,
            session_factory=lambda: _FakeSession(lambda u, k: _FakeResponse(200)),
        )
        bad_http = await mgr.download_update(
            download_url="http://github.com/Cyw-twntpc/TDrive/releases/download/v2.3.0/TDrive-Setup-2.3.0.exe",
            asset_name="TDrive-Setup-2.3.0.exe",
            expected_sha256="a" * 64,
        )
        assert bad_http["success"] is False
        assert bad_http["error_code"] == ErrorCode.UPDATE_DOWNLOAD_FAILED

        bad_host = await mgr.download_update(
            download_url="https://evil.example/TDrive-Setup-2.3.0.exe",
            asset_name="TDrive-Setup-2.3.0.exe",
            expected_sha256="a" * 64,
        )
        assert bad_host["success"] is False
        assert bad_host["error_code"] == ErrorCode.UPDATE_DOWNLOAD_FAILED

        updates_dir = tmp_path / "updates"
        updates_dir.mkdir(exist_ok=True)
        exe = updates_dir / "TDrive-Setup-2.3.0.exe"
        payload = b"MZ_WIN64_SETUP"
        exe.write_bytes(payload)
        mgr._downloaded_installer_path = exe
        mgr._expected_installer_sha256 = hashlib.sha256(payload).hexdigest()

        # Simulate 64-bit HINSTANCE with bit 31 set (which previously sign-extended to negative c_int)
        with patch(
            "core_app.application.system.update_manager.ctypes.windll.shell32.ShellExecuteW", return_value=0x80000042
        ):
            res = mgr.launch_installer()
        assert res["success"] is True


class TestDeltaUpdateAssetSelection:
    """Verify adjacent-version delta selection and fail-closed fallback to full installer."""

    def test_parse_delta_update_asset(self):
        from core_app.application.system.update_manager import parse_delta_update_asset, _select_installer_assets

        assert parse_delta_update_asset("TDrive-Update-2.4.2-to-2.4.3.exe") == ("2.4.2", "2.4.3")
        assert parse_delta_update_asset("tdrive-update-2.4.2-to-2.4.3.exe") == ("2.4.2", "2.4.3")
        assert parse_delta_update_asset("TDrive-Setup-2.4.3.exe") is None
        assert parse_delta_update_asset("TDrive-Update-bad-to-2.4.3.exe") is None

        # _select_installer_assets must NEVER return a delta package as a full fallback.
        only_delta = [{"name": "TDrive-Update-2.4.2-to-2.4.3.exe", "size": 100}]
        assert _select_installer_assets(only_delta) is None

    @pytest.mark.asyncio
    async def test_delta_selected_only_for_adjacent_verified_release(self, tmp_path):
        delta_sha = "a" * 64
        full_sha = "b" * 64
        payload = [
            {
                "tag_name": "v2.4.3",
                "draft": False,
                "prerelease": False,
                "assets": [
                    {
                        "name": "TDrive-Update-2.4.2-to-2.4.3.exe",
                        "size": 1234,
                        "digest": f"sha256:{delta_sha}",
                        "browser_download_url": "https://github.com/Cyw-twntpc/TDrive/releases/download/v2.4.3/TDrive-Update-2.4.2-to-2.4.3.exe",
                    },
                    {
                        "name": "TDrive-Setup-2.4.3.exe",
                        "size": 99999,
                        "digest": f"sha256:{full_sha}",
                        "browser_download_url": "https://github.com/Cyw-twntpc/TDrive/releases/download/v2.4.3/TDrive-Setup-2.4.3.exe",
                    },
                ],
            }
        ]
        settings = SettingsManager(settings_dir=str(tmp_path / "settings"))

        # Adjacent version with valid SHA-256 selects delta
        mgr_adj = UpdateManager(
            current_version="2.4.2",
            updates_dir=tmp_path / "u1",
            settings_manager=settings,
            session_factory=lambda: _FakeSession(lambda u, k: _FakeResponse(200, json_data=payload)),
        )
        res_adj = await mgr_adj.check_for_updates(force=True)
        assert res_adj["update_package_type"] == "delta"
        assert res_adj["asset_name"] == "TDrive-Update-2.4.2-to-2.4.3.exe"
        assert res_adj["asset_sha256"] == delta_sha
        assert res_adj["full_installer_name"] == "TDrive-Setup-2.4.3.exe"

        # Non-adjacent version falls back to full installer
        mgr_jump = UpdateManager(
            current_version="2.4.0",
            updates_dir=tmp_path / "u2",
            settings_manager=settings,
            session_factory=lambda: _FakeSession(lambda u, k: _FakeResponse(200, json_data=payload)),
        )
        res_jump = await mgr_jump.check_for_updates(force=True)
        assert res_jump["update_package_type"] == "full"
        assert res_jump["asset_name"] == "TDrive-Setup-2.4.3.exe"
        assert res_jump["asset_sha256"] == full_sha

        # Missing digest on delta falls back to full installer
        payload_no_digest = [
            {
                **payload[0],
                "assets": [
                    {k: v for k, v in payload[0]["assets"][0].items() if k != "digest"},
                    payload[0]["assets"][1],
                ],
            }
        ]
        mgr_nodig = UpdateManager(
            current_version="2.4.2",
            updates_dir=tmp_path / "u3",
            settings_manager=settings,
            session_factory=lambda: _FakeSession(lambda u, k: _FakeResponse(200, json_data=payload_no_digest)),
        )
        res_nodig = await mgr_nodig.check_for_updates(force=True)
        assert res_nodig["update_package_type"] == "full"
        assert res_nodig["asset_name"] == "TDrive-Setup-2.4.3.exe"

    def test_launch_prepared_installer_skips_rehash_and_enforces_path_guard(self, tmp_path, monkeypatch):
        updates_dir = tmp_path / "updates"
        updates_dir.mkdir()
        installer = updates_dir / "TDrive-Setup-2.6.0.exe"
        installer.write_bytes(b"fake-exe")
        outside = tmp_path / "evil.exe"
        outside.write_bytes(b"nope")

        mgr = UpdateManager(current_version="2.5.0", updates_dir=updates_dir)

        called_exec = []
        monkeypatch.setattr(
            mgr, "_execute_installer", lambda p: called_exec.append(p) or {"success": True, "installer_path": str(p)}
        )
        monkeypatch.setattr(
            mgr, "validate_installer", lambda *a, **kw: pytest.fail("validate_installer should not be called")
        )

        # Outside updates_dir must be rejected.
        bad = mgr.launch_prepared_installer(str(outside))
        assert bad["success"] is False
        assert bad["error_code"] == ErrorCode.INVALID_OPERATION

        # Missing file must be rejected.
        missing = mgr.launch_prepared_installer(str(updates_dir / "missing.exe"))
        assert missing["success"] is False
        assert missing["error_code"] == ErrorCode.UPDATE_LAUNCH_FAILED

        # Valid file inside updates_dir launches without re-hashing.
        ok = mgr.launch_prepared_installer(str(installer))
        assert ok["success"] is True
        assert called_exec == [installer.resolve()]

    @pytest.mark.asyncio
    async def test_check_for_updates_uses_etag_and_handles_304(self, tmp_path):
        seen_headers: list[dict] = []
        payload = [
            {
                "tag_name": "v2.11.0",
                "draft": False,
                "prerelease": False,
                "body": "Notes",
                "assets": [
                    {
                        "name": "TDrive-Setup-2.11.0.exe",
                        "size": 100,
                        "browser_download_url": "https://github.com/Cyw-twntpc/TDrive/releases/download/v2.11.0/TDrive-Setup-2.11.0.exe",
                    }
                ],
            }
        ]
        responses = [
            _FakeResponse(200, json_data=payload, headers={"ETag": '"abc123"'}),
            _FakeResponse(304, headers={"ETag": '"abc123"'}),
            _FakeResponse(200, json_data=payload, headers={"ETag": '"def456"'}),
        ]

        def handler(_url, kwargs):
            seen_headers.append(dict(kwargs.get("headers") or {}))
            return responses.pop(0)

        settings = SettingsManager(settings_dir=str(tmp_path / "settings"))
        mgr = UpdateManager(
            current_version="2.10.0",
            updates_dir=tmp_path / "updates",
            settings_manager=settings,
            session_factory=lambda: _FakeSession(handler),
        )

        first = await mgr.check_for_updates(force=False)
        assert first["success"] is True
        assert first["latest_version"] == "2.11.0"
        assert first["is_skipped"] is False
        assert seen_headers[0] == {}

        mgr.skip_version("2.11.0")
        second = await mgr.check_for_updates(force=False)
        assert seen_headers[1] == {"If-None-Match": '"abc123"'}
        assert second["success"] is True
        assert second["latest_version"] == "2.11.0"
        assert second["is_skipped"] is True

        # Manual check bypasses ETag cache and fetches fresh metadata.
        third = await mgr.check_for_updates(force=True)
        assert seen_headers[2] == {}
        assert third["success"] is True
        assert third["is_skipped"] is False

    @pytest.mark.asyncio
    async def test_check_for_updates_respects_retry_after_on_auto_check(self, tmp_path):
        calls = 0

        def handler(_url, _kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                return _FakeResponse(429, headers={"Retry-After": "120"})
            return _FakeResponse(200, json_data=[])

        settings = SettingsManager(settings_dir=str(tmp_path / "settings"))
        mgr = UpdateManager(
            current_version="2.10.0",
            updates_dir=tmp_path / "updates",
            settings_manager=settings,
            session_factory=lambda: _FakeSession(handler),
        )

        first = await mgr.check_for_updates(force=False)
        assert first["success"] is False
        assert calls == 1

        # Background check during backoff skips HTTP request.
        skipped = await mgr.check_for_updates(force=False)
        assert skipped["success"] is False
        assert calls == 1

        # Manual check ignores backoff.
        manual = await mgr.check_for_updates(force=True)
        assert manual["success"] is True
        assert calls == 2
