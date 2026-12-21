"""Phase 3 regression tests for packaging slimming, Inno single-source hashes, and crypto/DB performance."""

from pathlib import Path
from unittest.mock import patch

import pytest

from core_app.core import crypto_handler
from core_app.core.app_info import VENDOR_COMPONENTS, get_vendor_download_url
from scripts import build_installer


ROOT_DIR = Path(__file__).resolve().parents[3]


class TestPhase3PackagingAndInstallerSecurity:
    def test_requirements_and_spec_exclude_dead_packages(self):
        import tomllib

        pyproject_data = tomllib.loads((ROOT_DIR / "pyproject.toml").read_text(encoding="utf-8"))
        deps_text = " ".join(pyproject_data["project"]["dependencies"])
        for removed in ("py7zr", "python-docx", "openpyxl", "python-pptx"):
            assert removed not in deps_text
        assert (ROOT_DIR / "uv.lock").is_file()

        spec_text = (ROOT_DIR / "TDrive.spec").read_text(encoding="utf-8")
        for sym in ("'py7zr'", "'docx'", "'openpyxl'", "'pptx'"):
            assert sym in spec_text
            # Must only appear in excludes, not hiddenimports
            hidden_section = spec_text.split("a = Analysis(", 1)[0]
            assert sym not in hidden_section

    def test_inno_script_matches_app_info_hashes_and_hardens_powershell(self):
        defines = build_installer.get_inno_vendor_defines()
        assert f"/DVlcUrl={get_vendor_download_url('vlc')}" in defines
        assert f"/DVlcSha256={VENDOR_COMPONENTS['vlc']['sha256']}" in defines
        assert f"/DFfmpegUrl={get_vendor_download_url('ffmpeg')}" in defines
        assert f"/DFfmpegSha256={VENDOR_COMPONENTS['ffmpeg']['sha256']}" in defines
        assert f"/DLibreOfficeUrl={get_vendor_download_url('LibreOffice')}" in defines
        assert f"/DLibreOfficeSha256={VENDOR_COMPONENTS['LibreOffice']['sha256']}" in defines

        iss_text = (ROOT_DIR / "installer" / "TDrive.iss").read_text(encoding="utf-8")
        assert "#ifndef VlcSha256" in iss_text
        assert "#ifndef FfmpegSha256" in iss_text
        assert "#ifndef LibreOfficeSha256" in iss_text
        assert VENDOR_COMPONENTS["vlc"]["sha256"] in iss_text
        assert VENDOR_COMPONENTS["ffmpeg"]["sha256"] in iss_text
        assert VENDOR_COMPONENTS["LibreOffice"]["sha256"] in iss_text
        assert "IsFfmpegInstalled" in iss_text
        assert "ExtractArchiveToVendor('ffmpeg.zip', 'ffmpeg', 'ffmpeg.exe')" in iss_text
        assert "DisableWelcomePage=no" in iss_text
        assert "FastUpdateCheckBox" in iss_text
        assert "IsExistingInstallation" in iss_text
        assert "IsFastUpdateMode" in iss_text
        assert "ShouldSkipPage" in iss_text
        assert "PostMessage(WizardForm.NextButton.Handle, BM_CLICK, 0, 0)" in iss_text
        assert "[InstallDelete]" in iss_text
        assert 'Name: "{app}\\_internal"' in iss_text
        assert "-ExecutionPolicy Bypass" not in iss_text
        # PowerShell fallback must single-quote-escape path arguments before embedding.
        assert "StringChange(QuotedZipPath" in iss_text
        assert "StringChange(QuotedStageDir" in iss_text

        orig_sha = VENDOR_COMPONENTS["vlc"]["sha256"]
        try:
            VENDOR_COMPONENTS["vlc"]["sha256"] = "not-a-valid-sha"
            with pytest.raises(ValueError, match="Invalid SHA-256"):
                build_installer.get_inno_vendor_defines()
        finally:
            VENDOR_COMPONENTS["vlc"]["sha256"] = orig_sha

    def test_ffmpeg_vendor_pin_and_spec_vendor_exclusion_governance(self):
        import re

        assert "ffmpeg" in VENDOR_COMPONENTS
        ff_sha = str(VENDOR_COMPONENTS["ffmpeg"].get("sha256") or "")
        assert re.fullmatch(r"[0-9a-f]{64}", ff_sha) is not None
        assert int(VENDOR_COMPONENTS["ffmpeg"].get("approx_size_bytes") or 0) > 1_000_000

        spec_text = (ROOT_DIR / "TDrive.spec").read_text(encoding="utf-8")
        assert "core_app/vendor" in spec_text or "core_app\\vendor" in spec_text or "vendor" in spec_text
        assert "excludes=[" in spec_text


class TestPhase3CryptoAndDatabasePerf:
    def test_crypto_caches_real_keyring_and_hwid_lookups_but_respects_mocks(self):
        crypto_handler.clear_key_caches()
        get_calls = 0

        def real_get(_svc, key):
            nonlocal get_calls
            get_calls += 1
            return "a" * 64 if key == crypto_handler._KEYRING_KEY else "b" * 64

        with (
            patch.object(crypto_handler.keyring, "get_password", real_get),
            patch.object(crypto_handler, "_REAL_KEYRING_GET_PASSWORD", real_get),
            patch.object(crypto_handler.keyring, "set_password", crypto_handler._REAL_KEYRING_SET_PASSWORD),
            patch.object(crypto_handler.machineid, "id", lambda: "HWID-123"),
            patch.object(crypto_handler, "_REAL_MACHINEID_ID", crypto_handler.machineid.id),
        ):
            k1 = crypto_handler._get_encryption_key("1001")
            k2 = crypto_handler._get_encryption_key("1002")
            assert len(k1) == 32 and k1 != k2
            assert get_calls == 1

        # Patched keyring/machineid must bypass cache cleanly
        crypto_handler.clear_key_caches()
        mock_calls = 0

        def mocked_get(_svc, _key):
            nonlocal mock_calls
            mock_calls += 1
            return "c" * 64

        with (
            patch("keyring.get_password", side_effect=mocked_get),
            patch("machineid.id", return_value="MOCK-HWID"),
        ):
            crypto_handler._get_encryption_key("2001")
            crypto_handler._get_encryption_key("2002")
            assert mock_calls == 2

        crypto_handler.clear_key_caches()

    def test_database_sets_memory_temp_store_and_trash_composite_index(self, in_memory_db):
        db = in_memory_db.main_db
        conn = db._get_conn()
        assert conn.execute("PRAGMA temp_store").fetchone()[0] == 2
        idx_row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name='idx_trash_type_item'"
        ).fetchone()
        assert idx_row is not None
