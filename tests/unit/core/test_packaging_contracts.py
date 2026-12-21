"""Packaging, version consistency, Qt6 pruning, and vendor isolation contract tests."""

from __future__ import annotations

import ast
import re
import tomllib
from pathlib import Path

from core_app.core.app_info import APP_VERSION, VENDOR_COMPONENTS, get_vendor_download_url
from scripts import build_installer

ROOT_DIR = Path(__file__).resolve().parents[3]
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def _load_spec_prune_helper():
    """Extract _should_keep_bundle_entry and constants from TDrive.spec without executing PyInstaller Analysis."""
    spec_src = (ROOT_DIR / "TDrive.spec").read_text(encoding="utf-8")
    tree = ast.parse(spec_src)
    wanted_names = {
        "_REQUIRED_QT6_DLLS",
        "_DROP_PLUGIN_DIRS",
        "_KEEP_WEBENGINE_LOCALES",
        "_KEEP_PDFJS_LOCALES",
        "_should_keep_bundle_entry",
    }
    ns: dict = {}
    selected = []
    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets = {t.id for t in node.targets if isinstance(t, ast.Name)}
            if targets & wanted_names:
                selected.append(node)
        elif isinstance(node, ast.FunctionDef) and node.name in wanted_names:
            selected.append(node)
    mod = ast.Module(body=selected, type_ignores=[])
    exec(compile(mod, "TDrive.spec", "exec"), ns)
    return ns


class TestVersionAndManifestContracts:
    """Ensure VERSION, app_info.APP_VERSION, and pyproject.toml stay strictly synchronized."""

    def test_single_source_version_matches_all_manifests(self):
        version_txt = (ROOT_DIR / "VERSION").read_text(encoding="utf-8").strip()
        pyproject = tomllib.loads((ROOT_DIR / "pyproject.toml").read_text(encoding="utf-8"))

        assert version_txt == APP_VERSION
        assert pyproject["project"]["version"] == APP_VERSION
        assert (ROOT_DIR / "uv.lock").is_file()
        assert not (ROOT_DIR / "requirements.txt").exists()

    def test_spec_excludes_pytest_and_vendor_payloads(self):
        spec_src = (ROOT_DIR / "TDrive.spec").read_text(encoding="utf-8")
        ast.parse(spec_src)
        assert "('VERSION', '.')" in spec_src
        assert "('web', 'web')" in spec_src
        assert "'pytest'" in spec_src
        # Vendor archives must never be added to datas
        datas_block = spec_src.split("datas = [", 1)[1].split("]", 1)[0]
        assert "vendor" not in datas_block

    def test_spec_prune_rules_keep_required_and_drop_unused(self):
        ns = _load_spec_prune_helper()
        keep = ns["_should_keep_bundle_entry"]

        assert keep(("PySide6/Qt6Core.dll", "", "")) is True
        assert keep(("PySide6/Qt6WebEngineCore.dll", "", "")) is True
        assert keep(("PySide6/Qt6Charts.dll", "", "")) is False
        assert keep(("PySide6/plugins/multimedia/ffmpegmediaplugin.dll", "", "")) is False
        assert keep(("PySide6/translations/qtwebengine_locales/zh-tw.pak", "", "")) is True
        assert keep(("PySide6/translations/qtwebengine_locales/fr.pak", "", "")) is False
        assert keep(("web/vendor/pdfjs/locale/en-us/viewer.ftl", "", "")) is True

    def test_inno_vendor_defines_emit_valid_sha256_hashes(self):
        defines = build_installer.get_inno_vendor_defines()
        for comp_id, url_key, sha_key in (
            ("vlc", "VlcUrl", "VlcSha256"),
            ("ffmpeg", "FfmpegUrl", "FfmpegSha256"),
            ("LibreOffice", "LibreOfficeUrl", "LibreOfficeSha256"),
        ):
            sha = VENDOR_COMPONENTS[comp_id]["sha256"].lower()
            assert _SHA256_RE.fullmatch(sha)
            assert f"/D{url_key}={get_vendor_download_url(comp_id)}" in defines
            assert f"/D{sha_key}={sha}" in defines

    def test_sanitize_telethon_cryptg_disables_namespace_stub_and_keeps_valid_module(self, monkeypatch):
        from types import SimpleNamespace
        from telethon.crypto import aes as telethon_aes
        import main as app_main

        # Incomplete PEP 420 namespace package stub must be cleared so AES falls back cleanly.
        monkeypatch.setattr(telethon_aes, "cryptg", SimpleNamespace(__file__=None))
        assert app_main._sanitize_telethon_cryptg() is True
        assert telethon_aes.cryptg is None

        plain = b"\x11" * 16
        key = b"\x22" * 32
        iv = b"\x33" * 32
        assert telethon_aes.AES.decrypt_ige(telethon_aes.AES.encrypt_ige(plain, key, iv), key, iv) == plain

        # Complete cryptg implementation must remain untouched.
        valid_stub = SimpleNamespace(encrypt_ige=lambda d, k, i: d, decrypt_ige=lambda d, k, i: d)
        monkeypatch.setattr(telethon_aes, "cryptg", valid_stub)
        assert app_main._sanitize_telethon_cryptg() is False
        assert telethon_aes.cryptg is valid_stub
