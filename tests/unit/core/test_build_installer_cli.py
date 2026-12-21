"""Phase 7 unit tests for scripts/build_installer.py CLI, pinning, and checksum generation."""

import hashlib
from pathlib import Path
from unittest.mock import patch

import pytest

from scripts import build_installer


class TestBuildInstallerHelpers:
    def test_compute_sha256_and_find_iscc(self, tmp_path):
        sample = tmp_path / "payload.bin"
        sample.write_bytes(b"tdrive-test-payload")
        expected = hashlib.sha256(b"tdrive-test-payload").hexdigest().lower()
        assert build_installer.compute_sha256(sample) == expected

        fake_iscc = tmp_path / "ISCC.exe"
        fake_iscc.write_bytes(b"mz")
        assert build_installer.find_iscc(str(fake_iscc)) == fake_iscc
        assert build_installer.find_iscc(str(tmp_path / "missing.exe")) is None

        with patch.object(build_installer.shutil, "which", return_value=str(fake_iscc)):
            assert build_installer.find_iscc("") == fake_iscc

    def test_run_pyinstaller_success_missing_exe_and_leaked_vendor(self, tmp_path):
        with (
            patch.object(build_installer, "ROOT_DIR", tmp_path),
            patch.object(build_installer.subprocess, "run") as run_mock,
        ):
            # Missing TDrive.exe
            with pytest.raises(FileNotFoundError, match="TDrive.exe"):
                build_installer.run_pyinstaller()
            run_mock.assert_called_once()

            # Success without leaked vendor files
            exe = tmp_path / "dist" / "TDrive" / "TDrive.exe"
            exe.parent.mkdir(parents=True, exist_ok=True)
            exe.write_bytes(b"exe")
            assert build_installer.run_pyinstaller() == tmp_path / "dist" / "TDrive"

            # Leaked vendor file rejected
            leaked = tmp_path / "dist" / "TDrive" / "_internal" / "core_app" / "vendor" / "vlc.zip"
            leaked.parent.mkdir(parents=True, exist_ok=True)
            leaked.write_bytes(b"zip")
            with pytest.raises(RuntimeError, match="vendor payloads"):
                build_installer.run_pyinstaller()

    def test_generate_vendor_checksums_and_inno_defines(self, tmp_path):
        out_dir = tmp_path / "dist" / "installer"
        with patch.object(build_installer, "ROOT_DIR", tmp_path):
            assert build_installer.generate_vendor_checksums(out_dir) is None

            vendor_dir = tmp_path / "core_app" / "vendor"
            vendor_dir.mkdir(parents=True, exist_ok=True)
            (vendor_dir / "vlc.zip").write_bytes(b"vlc-bytes")
            sums = build_installer.generate_vendor_checksums(out_dir)
            assert sums is not None and sums.is_file()
            txt = sums.read_text(encoding="utf-8")
            assert hashlib.sha256(b"vlc-bytes").hexdigest() in txt and "vlc.zip" in txt

        defines = build_installer.get_inno_vendor_defines()
        assert len(defines) == 6
        assert any(d.startswith("/DVlcSha256=") for d in defines)
        assert any(d.startswith("/DFfmpegUrl=") for d in defines)
        assert any(d.startswith("/DFfmpegSha256=") for d in defines)
        assert any(d.startswith("/DLibreOfficeSha256=") for d in defines)

        with patch.dict(build_installer.VENDOR_COMPONENTS, {"vlc": {"sha256": "BAD"}}, clear=True):
            with pytest.raises(ValueError, match="Invalid SHA-256"):
                build_installer.get_inno_vendor_defines()

        with patch.dict(build_installer.VENDOR_COMPONENTS, {}, clear=True):
            with pytest.raises(ValueError, match="Missing vendor component"):
                build_installer.get_inno_vendor_defines()

    def test_run_inno_setup_and_cli_main(self, tmp_path):
        setup_exe = tmp_path / "dist" / "installer" / f"TDrive-Setup-{build_installer.APP_VERSION}.exe"
        with (
            patch.object(build_installer, "ROOT_DIR", tmp_path),
            patch.object(build_installer.subprocess, "run"),
        ):
            with pytest.raises(FileNotFoundError, match="Inno Setup output"):
                build_installer.run_inno_setup(Path("C:/ISCC.exe"))

            setup_exe.parent.mkdir(parents=True, exist_ok=True)
            setup_exe.write_bytes(b"installer-binary")
            out = build_installer.run_inno_setup(Path("C:/ISCC.exe"))
            assert out == setup_exe
            sums = (setup_exe.parent / "SHA256SUMS.txt").read_text(encoding="utf-8")
            assert hashlib.sha256(b"installer-binary").hexdigest() in sums

        with (
            patch.object(build_installer, "ROOT_DIR", tmp_path),
            patch("sys.argv", ["build_installer.py", "--skip-pyinstaller", "--skip-inno"]),
        ):
            assert build_installer.main() == 0

        with (
            patch.object(build_installer, "ROOT_DIR", tmp_path),
            patch.object(build_installer, "generate_vendor_checksums") as gen_mock,
            patch(
                "sys.argv", ["build_installer.py", "--skip-pyinstaller", "--skip-inno", "--generate-vendor-checksums"]
            ),
        ):
            assert build_installer.main() == 0
            gen_mock.assert_called_once()

        with (
            patch.object(build_installer, "ROOT_DIR", tmp_path),
            patch.object(build_installer, "find_iscc", return_value=None),
            patch("sys.argv", ["build_installer.py", "--skip-pyinstaller"]),
        ):
            assert build_installer.main() == 2

        with (
            patch.object(build_installer, "ROOT_DIR", tmp_path),
            patch.object(build_installer, "run_pyinstaller") as py_mock,
            patch.object(build_installer, "find_iscc", return_value=Path("C:/ISCC.exe")),
            patch.object(build_installer, "run_inno_setup") as inno_mock,
            patch("sys.argv", ["build_installer.py"]),
        ):
            assert build_installer.main() == 0
            py_mock.assert_called_once()
            inno_mock.assert_called_once_with(Path("C:/ISCC.exe"))
