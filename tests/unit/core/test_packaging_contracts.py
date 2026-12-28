"""Packaging, version consistency, Qt6 pruning, and vendor isolation contract tests."""

from __future__ import annotations

import ast
import re
import tomllib
from pathlib import Path

import pytest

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
        assert keep(("PySide6/translations/qtwebengine_locales/fr.pak", "", "")) is True
        assert keep(("PySide6/translations/qtwebengine_locales/ar.pak", "", "")) is False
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


class TestDeltaUpdateAndChangelogContracts:
    """Verify manifest generation/diffing, delta staging, TDrive-Update.iss, and changelog extraction."""

    def test_generate_manifest_and_diff_and_traversal_guard(self, tmp_path):
        import json

        dist_prev = tmp_path / "dist_prev"
        dist_curr = tmp_path / "dist_curr"
        (dist_prev / "_internal").mkdir(parents=True)
        (dist_curr / "_internal").mkdir(parents=True)
        (dist_prev / "_internal" / "VERSION").write_text("2.4.1", encoding="utf-8")
        (dist_prev / "same.dll").write_bytes(b"SAME")
        (dist_prev / "removed.dll").write_bytes(b"OLD")

        (dist_curr / "_internal" / "VERSION").write_text("2.4.2", encoding="utf-8")
        (dist_curr / "same.dll").write_bytes(b"SAME")
        (dist_curr / "added.dll").write_bytes(b"NEW")

        prev_path = build_installer.generate_build_manifest(dist_prev, "2.4.1", tmp_path / "prev.json")
        curr_path = build_installer.generate_build_manifest(dist_curr, "2.4.2", tmp_path / "curr.json")

        prev_data = json.loads(prev_path.read_text(encoding="utf-8"))
        curr_data = json.loads(curr_path.read_text(encoding="utf-8"))
        changed, removed = build_installer.compute_manifest_diff(prev_data, curr_data)
        assert changed == ["_internal/VERSION", "added.dll"]
        assert removed == ["removed.dll"]

        stage_dir = tmp_path / "stage"
        del_file = tmp_path / "delete.iss"
        build_installer.stage_delta_payload(dist_curr, changed, removed, stage_dir, del_file)
        assert (stage_dir / "_internal" / "VERSION").read_text(encoding="utf-8") == "2.4.2"
        assert (stage_dir / "added.dll").read_bytes() == b"NEW"
        assert not (stage_dir / "same.dll").exists()
        del_text = del_file.read_text(encoding="utf-8")
        assert 'Type: files; Name: "{app}\\removed.dll"' in del_text

        with pytest.raises(ValueError, match="Unsafe"):
            build_installer.compute_manifest_diff(
                {"files": {"../evil.exe": {"sha256": "0" * 64, "size": 1}}},
                {"files": {}},
            )

        for unsafe_removed in (
            "../evil.exe",
            "sub/../../evil.dll",
            "/etc/passwd",
            "\\Windows\\cmd.exe",
            "C:\\evil.dll",
        ):
            with pytest.raises(ValueError, match="Unsafe"):
                build_installer.stage_delta_payload(dist_curr, [], [unsafe_removed], stage_dir, del_file)

    def test_manifest_rejects_leaked_vendor_files(self, tmp_path):
        dist = tmp_path / "dist"
        vendor = dist / "_internal" / "core_app" / "vendor" / "vlc"
        vendor.mkdir(parents=True)
        (vendor / "libvlc.dll").write_bytes(b"NO")
        with pytest.raises(RuntimeError, match="vendor"):
            build_installer.generate_build_manifest(dist, "2.4.2", tmp_path / "m.json")

    def test_tdrive_update_iss_invariants(self):
        iss_text = (ROOT_DIR / "installer" / "TDrive-Update.iss").read_text(encoding="utf-8")
        main_iss_text = (ROOT_DIR / "installer" / "TDrive.iss").read_text(encoding="utf-8")
        app_id_re = re.compile(r'^#define\s+MyAppId\s+"([^"]+)"', re.MULTILINE)
        update_match = app_id_re.search(iss_text)
        main_match = app_id_re.search(main_iss_text)
        assert update_match is not None and main_match is not None
        assert update_match.group(1).strip()
        assert update_match.group(1) == main_match.group(1)
        # Delta updater must NEVER wipe _internal wholesale.
        assert 'Name: "{app}\\_internal"' not in iss_text
        assert "{#PrevAppVersion}" in iss_text
        assert "/LAUNCHAFTER" in iss_text
        assert "#include DeltaDeleteListFile" in iss_text

    def test_extract_changelog_script(self, tmp_path):
        from scripts import extract_changelog

        sample = (
            "# Changelog\n\n"
            "## [Unreleased]\n\n- draft\n\n"
            "## [2.4.3] - 2026-12-25\n\n### New Features\n- **Test**: Works\n\n"
            "## [2.4.2] - 2026-12-23\n\n- older\n"
        )
        cl = tmp_path / "CHANGELOG.md"
        cl.write_text(sample, encoding="utf-8")

        notes = extract_changelog.build_release_notes(cl, "v2.4.3", prev_tag="v2.4.2")
        assert "**Test**: Works" in notes
        assert "draft" not in notes
        assert "older" not in notes
        assert "compare/v2.4.2...v2.4.3" in notes

        with pytest.raises(ValueError, match="not found"):
            extract_changelog.extract_version_section(sample, "9.9.9")

        empty_sample = "## [1.0.0] - 2026-01-01\n\n## [0.9.0]\n- old\n"
        with pytest.raises(ValueError, match="empty"):
            extract_changelog.extract_version_section(empty_sample, "1.0.0")

        assert (
            extract_changelog.main(["--version", "2.4.2", "--changelog", str(ROOT_DIR / "docs" / "CHANGELOG.md")]) == 0
        )

    def test_release_workflows_valid_yaml(self):
        import yaml

        sha_pin_re = re.compile(r"^[^@\s]+@[0-9a-f]{40}$")
        for wf_name in ("ci.yml", "release.yml", "release-verify.yml"):
            wf_path = ROOT_DIR / ".github" / "workflows" / wf_name
            parsed = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
            assert isinstance(parsed, dict)
            assert "jobs" in parsed

            # Enforce full 40-char commit SHA pinning for all external GitHub Actions
            for job_name, job in (parsed.get("jobs") or {}).items():
                if not isinstance(job, dict):
                    continue
                job_uses = job.get("uses")
                if isinstance(job_uses, str) and not job_uses.startswith("./"):
                    assert sha_pin_re.fullmatch(job_uses), f"Unpinned job uses in {wf_name}:{job_name}: {job_uses}"
                for step in job.get("steps") or []:
                    if not isinstance(step, dict):
                        continue
                    uses = step.get("uses")
                    if isinstance(uses, str) and not uses.startswith("./"):
                        assert sha_pin_re.fullmatch(uses), f"Unpinned step uses in {wf_name}:{job_name}: {uses}"
