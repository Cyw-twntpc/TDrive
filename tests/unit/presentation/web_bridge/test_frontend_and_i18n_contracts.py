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
_DATA_I18N_RE = re.compile(r'data-i18n(?:-(?:html|placeholder|tooltip|title|aria-label))?="([^"]+)"')
_JS_BRIDGE_HELPER_RE = re.compile(
    r"""_(?:callBridge|callBridgeSignal|callBridgeSignalWithTimeout|callBridgeSignalWithOptions|fireAndForget)\(\s*['"]([a-zA-Z_][a-zA-Z0-9_]*)['"]"""
)
_JS_DIRECT_BRIDGE_ATTR_RE = re.compile(r"""window\.tdrive_bridge\??\.([a-zA-Z_][a-zA-Z0-9_]*)""")
_JS_TOKEN_RE = re.compile(
    r"""(?P<string>'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*"|`(?:\\.|[^`\\])*`)|(?P<comment>//[^\n]*|/\*[\s\S]*?\*/)"""
)


def _strip_js_comments(source: str) -> str:
    """Strip // and /* */ comments while preserving string literals such as https:// and tdrive://."""
    return _JS_TOKEN_RE.sub(lambda m: m.group("string") if m.group("string") is not None else "", source)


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


def _extract_python_bridge_signals() -> set[str]:
    """Extract all Qt Signal(...) attribute names declared on Bridge and its mixins."""
    paths = [API_BRIDGE_PATH, *sorted(API_BRIDGE_MIXINS_DIR.glob("*.py"))]
    signals: set[str] = set()
    for path in paths:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
                func = node.value.func
                func_name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
                if func_name == "Signal":
                    for target in node.targets:
                        if isinstance(target, ast.Name):
                            signals.add(target.id)
    return signals


class TestLocaleContracts:
    """Ensure all locale JSON files stay structurally identical to en-US.json with matching placeholders."""

    def test_locales_have_identical_keys_and_placeholders(self):
        # Arrange: scan all locale files dynamically using en-US.json as the baseline
        locale_files = sorted(LOCALES_DIR.glob("*.json"))
        assert len(locale_files) >= 11, f"Expected all shipped locales, found {[p.name for p in locale_files]}"
        en = _flatten_dict(json.loads((LOCALES_DIR / "en-US.json").read_text(encoding="utf-8")))
        assert en

        for locale_path in locale_files:
            loc = _flatten_dict(json.loads(locale_path.read_text(encoding="utf-8")))

            # Assert: identical key sets against en-US.json
            missing = sorted(set(en) - set(loc))
            extra = sorted(set(loc) - set(en))
            assert missing == [], f"Keys missing in {locale_path.name}: {missing[:20]}"
            assert extra == [], f"Extra keys in {locale_path.name}: {extra[:20]}"

            # Assert: non-empty values and identical interpolation placeholders
            empty_keys = [k for k in en if not str(loc[k]).strip()]
            assert empty_keys == [], f"Empty locale values in {locale_path.name}: {empty_keys[:20]}"

            mismatched = []
            for key in sorted(en):
                en_tokens = set(_PLACEHOLDER_RE.findall(str(en[key])))
                loc_tokens = set(_PLACEHOLDER_RE.findall(str(loc[key])))
                if en_tokens != loc_tokens:
                    mismatched.append((key, sorted(en_tokens), sorted(loc_tokens)))
            assert mismatched == [], f"Placeholder mismatches in {locale_path.name}: {mismatched[:20]}"

    def test_html_data_i18n_keys_exist_in_all_locales(self):
        # Arrange
        locale_files = sorted(LOCALES_DIR.glob("*.json"))
        assert len(locale_files) >= 11
        locales = {p.name: _flatten_dict(json.loads(p.read_text(encoding="utf-8"))) for p in locale_files}
        html_files = sorted(WEB_DIR.glob("*.html"))
        assert html_files

        # Act
        missing: list[tuple[str, str, str]] = []
        for html_path in html_files:
            text = html_path.read_text(encoding="utf-8")
            for key in _DATA_I18N_RE.findall(text):
                for loc_name, loc_map in locales.items():
                    if key not in loc_map:
                        missing.append((html_path.name, loc_name, key))

        # Assert
        assert missing == [], f"HTML data-i18n keys missing from locales: {missing[:30]}"


class TestBridgeApiContracts:
    """Ensure every method/signal invoked by web/js/**/*.js maps to a real @Slot or Signal on Bridge."""

    def test_all_js_api_service_bridge_calls_exist_in_python(self):
        # Arrange
        py_slots = _extract_python_bridge_slots()
        js_text = API_SERVICE_JS_PATH.read_text(encoding="utf-8")

        invoked: set[str] = set(_JS_BRIDGE_HELPER_RE.findall(js_text))

        # Assert legacy _callBridgePreferSignal wrapper has been completely retired
        assert "_callBridgePreferSignal" not in js_text
        # Assert: core write slots routed via _callBridgeSignalWithOptions must be captured
        assert "rename_item_async" in invoked
        assert "delete_items_async" in invoked
        assert "check_upload_conflicts_async" in invoked
        assert len(py_slots) > 20
        assert len(invoked) > 30
        missing_slots = sorted(invoked - py_slots)
        assert missing_slots == [], f"JS api_service invokes missing Python @Slot methods: {missing_slots}"

    def test_all_web_js_direct_bridge_references_exist_in_python(self):
        # Arrange: collect valid Python Bridge @Slots and Signal(...) declarations
        py_slots = _extract_python_bridge_slots()
        py_signals = _extract_python_bridge_signals()
        valid_members = py_slots | py_signals
        assert len(py_signals) >= 15

        js_files = sorted(p for p in (WEB_DIR / "js").rglob("*.js") if p.name != "qwebchannel.js")
        assert len(js_files) >= 40

        # Act: scan every web/js/**/*.js file (excluding comments) for direct window.tdrive_bridge.<member>
        missing: list[tuple[str, str]] = []
        seen_direct: set[str] = set()
        for js_path in js_files:
            raw = js_path.read_text(encoding="utf-8")
            stripped = _strip_js_comments(raw)
            for attr in _JS_DIRECT_BRIDGE_ATTR_RE.findall(stripped):
                seen_direct.add(attr)
                if attr not in valid_members:
                    rel = js_path.relative_to(ROOT_DIR).as_posix()
                    missing.append((rel, attr))

        # Assert
        assert "queryResultReady" in seen_direct
        assert "search_db_items" in seen_direct
        assert missing == [], f"web/js references missing Python Bridge slots/signals: {missing[:30]}"
