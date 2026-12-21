"""Contract tests for web/locales i18n parity, HTML data-i18n attributes, and JS <-> Python Bridge slots."""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[4]
WEB_DIR = ROOT_DIR / "web"
LOCALES_DIR = WEB_DIR / "locales"
API_BRIDGE_DIR = ROOT_DIR / "core_app" / "presentation" / "web_bridge"
API_BRIDGE_PATH = API_BRIDGE_DIR / "api_bridge.py"
API_BRIDGE_MIXINS_DIR = API_BRIDGE_DIR / "bridge_mixins"
API_SERVICE_JS_PATH = WEB_DIR / "js" / "core" / "api_service.js"

_PLACEHOLDER_RE = re.compile(r"\{\{?\s*([a-zA-Z0-9_.-]+)\s*\}?\}")
_DATA_I18N_RE = re.compile(r'data-i18n(?:-(?:placeholder|title|aria-label))?="([^"]+)"')
_JS_BRIDGE_HELPER_RE = re.compile(
    r"""_(?:callBridge|callBridgeSignal|callBridgeSignalWithTimeout|fireAndForget)\(\s*['"]([a-zA-Z_][a-zA-Z0-9_]*)['"]"""
)
_JS_PREFER_SIGNAL_RE = re.compile(
    r"""_callBridgePreferSignal\(\s*['"]([a-zA-Z_][a-zA-Z0-9_]*)['"]\s*,\s*['"]([a-zA-Z_][a-zA-Z0-9_]*)['"]"""
)


def _flatten_dict(data: dict, prefix: str = "") -> dict[str, str]:
    flat: dict[str, str] = {}
    for key, val in data.items():
        full = f"{prefix}.{key}" if prefix else key
        if isinstance(val, dict):
            flat.update(_flatten_dict(val, full))
        else:
            flat[full] = val
    return flat


def _extract_python_bridge_slots() -> set[str]:
    paths = [API_BRIDGE_PATH, *sorted(API_BRIDGE_MIXINS_DIR.glob("*.py"))]
    slots: set[str] = set()
    for path in paths:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for dec in node.decorator_list:
                    dec_name = None
                    if isinstance(dec, ast.Name):
                        dec_name = dec.id
                    elif isinstance(dec, ast.Call) and isinstance(dec.func, ast.Name):
                        dec_name = dec.func.id
                    if dec_name == "Slot":
                        slots.add(node.name)
    return slots


class TestLocaleContracts:
    """Ensure zh-TW.json and en-US.json stay structurally identical with matching placeholders."""

    def test_locales_have_identical_keys_and_placeholders(self):
        # Arrange
        zh = _flatten_dict(json.loads((LOCALES_DIR / "zh-TW.json").read_text(encoding="utf-8")))
        en = _flatten_dict(json.loads((LOCALES_DIR / "en-US.json").read_text(encoding="utf-8")))

        # Assert: identical key sets
        missing_in_en = sorted(set(zh) - set(en))
        extra_in_en = sorted(set(en) - set(zh))
        assert missing_in_en == [], f"Keys missing in en-US.json: {missing_in_en[:20]}"
        assert extra_in_en == [], f"Keys missing in zh-TW.json: {extra_in_en[:20]}"

        # Assert: non-empty string values and identical interpolation placeholders
        empty_keys = [k for k in zh if not str(zh[k]).strip() or not str(en[k]).strip()]
        assert empty_keys == [], f"Empty locale values: {empty_keys[:20]}"

        mismatched = []
        for key in sorted(zh):
            zh_tokens = set(_PLACEHOLDER_RE.findall(str(zh[key])))
            en_tokens = set(_PLACEHOLDER_RE.findall(str(en[key])))
            if zh_tokens != en_tokens:
                mismatched.append((key, sorted(zh_tokens), sorted(en_tokens)))
        assert mismatched == [], f"Placeholder mismatches: {mismatched[:20]}"

    def test_html_data_i18n_keys_exist_in_all_locales(self):
        # Arrange
        zh = _flatten_dict(json.loads((LOCALES_DIR / "zh-TW.json").read_text(encoding="utf-8")))
        en = _flatten_dict(json.loads((LOCALES_DIR / "en-US.json").read_text(encoding="utf-8")))
        html_files = sorted(WEB_DIR.glob("*.html"))
        assert html_files

        # Act
        missing: list[tuple[str, str]] = []
        for html_path in html_files:
            text = html_path.read_text(encoding="utf-8")
            for key in _DATA_I18N_RE.findall(text):
                if key not in zh or key not in en:
                    missing.append((html_path.name, key))

        # Assert
        assert missing == [], f"HTML data-i18n keys missing from locales: {missing[:30]}"


class TestBridgeApiContracts:
    """Ensure every method invoked by web/js/core/api_service.js maps to a real @Slot on Bridge."""

    def test_all_js_api_service_bridge_calls_exist_in_python(self):
        # Arrange
        py_slots = _extract_python_bridge_slots()
        js_text = API_SERVICE_JS_PATH.read_text(encoding="utf-8")

        invoked: set[str] = set(_JS_BRIDGE_HELPER_RE.findall(js_text))
        for async_name, sync_name in _JS_PREFER_SIGNAL_RE.findall(js_text):
            invoked.add(async_name)
            invoked.add(sync_name)

        # Assert
        assert len(py_slots) > 20
        assert len(invoked) > 20
        missing_slots = sorted(invoked - py_slots)
        assert missing_slots == [], f"JS api_service invokes missing Python @Slot methods: {missing_slots}"
