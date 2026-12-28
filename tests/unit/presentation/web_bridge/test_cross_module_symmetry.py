"""Cross-module symmetry and divergence detection contracts between Python and web/js/."""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path

from core_app.application.preview.document.viewer import EXTENSIONS as DOC_PREVIEW_EXTENSIONS
from core_app.core.errors import ErrorCode
from core_app.infrastructure.local_fs.file_processor import CHUNK_SIZE
from core_app.migrations.thumbnail_compat import IMAGE_THUMBNAIL_EXTENSIONS, VIDEO_THUMBNAIL_EXTENSIONS

REPO_ROOT = Path(__file__).resolve().parents[4]
FILE_LIST_VIEW_JS = REPO_ROOT / "web" / "js" / "modules" / "file_system" / "file_list_view.js"
TRANSFER_MODEL_JS = REPO_ROOT / "web" / "js" / "modules" / "transfer" / "transfer_model.js"
LOCALES_DIR = REPO_ROOT / "web" / "locales"
WEB_JS_DIR = REPO_ROOT / "web" / "js"


def _parse_js_preview_extensions(category: str) -> set[str]:
    source = FILE_LIST_VIEW_JS.read_text(encoding="utf-8")
    match = re.search(r"PREVIEW_EXTENSIONS\s*:\s*\{(.*?)\}", source, flags=re.DOTALL)
    assert match, "Could not locate PREVIEW_EXTENSIONS in file_list_view.js"
    block = match.group(1)
    cat_match = re.search(rf"\b{category}\s*:\s*\[(.*?)\]", block, flags=re.DOTALL)
    assert cat_match, f"Could not locate PREVIEW_EXTENSIONS.{category} in file_list_view.js"
    return {f".{ext.lower()}" for ext in re.findall(r"'([^']+)'", cat_match.group(1))}


class TestCrossModuleExtensionSymmetry:
    """Detect silent drift between backend extension sets and frontend preview dispatch tables."""

    def test_image_extensions_match_exactly(self):
        js_images = _parse_js_preview_extensions("image")
        assert js_images == set(IMAGE_THUMBNAIL_EXTENSIONS)

    def test_video_extensions_divergence_is_explicitly_tracked(self):
        js_videos = _parse_js_preview_extensions("video")
        backend_videos = set(VIDEO_THUMBNAIL_EXTENSIONS)
        # Frontend must never advertise a video preview container unsupported by backend thumbnails.
        assert js_videos - backend_videos == set()
        # Explicitly track known backend-only thumbnail extensions pending frontend playback review.
        assert backend_videos - js_videos == {".mpg", ".mpeg", ".3gp"}

    def test_document_preview_extensions_match_exactly(self):
        js_docs = _parse_js_preview_extensions("document")
        assert js_docs == {e.lower() for e in DOC_PREVIEW_EXTENSIONS}


class TestCrossModuleConstantSymmetry:
    """Ensure shared transfer constants and JS-referenced ErrorCode translations stay aligned."""

    def test_transfer_chunk_size_matches_frontend_model(self):
        source = TRANSFER_MODEL_JS.read_text(encoding="utf-8")
        match = re.search(r"chunkSize\s*:\s*(\d+)", source)
        assert match, "Could not locate chunkSize in transfer_model.js"
        assert int(match.group(1)) == CHUNK_SIZE

    def test_js_referenced_error_codes_exist_in_all_locales(self):
        known_codes = {value for name, value in vars(ErrorCode).items() if name.isupper() and isinstance(value, str)}
        referenced: set[str] = set()
        for js_file in WEB_JS_DIR.rglob("*.js"):
            text = js_file.read_text(encoding="utf-8")
            for match in re.finditer(r"errors\.([A-Z0-9_]+)", text):
                referenced.add(match.group(1))
            for match in re.finditer(r"error_code\s*[:=]\s*['\"]([A-Z0-9_]+)['\"]", text):
                referenced.add(match.group(1))

        # Keep check meaningful: ignore UI-only pseudo codes like TRANSFER_FAILED if not in ErrorCode.
        shared_codes = referenced & known_codes
        assert shared_codes, "Expected at least one shared ErrorCode reference in web/js/"

        locale_files = sorted(LOCALES_DIR.glob("*.json"))
        assert len(locale_files) >= 11
        for locale_path in locale_files:
            data = json.loads(locale_path.read_text(encoding="utf-8"))
            locale_errors = data.get("errors", {})
            missing = sorted(code for code in shared_codes if code not in locale_errors)
            assert not missing, f"Missing JS-referenced ErrorCode keys in {locale_path.name}: {missing}"

    def test_no_duplicate_top_level_error_code_values(self):
        tree = ast.parse((REPO_ROOT / "core_app" / "core" / "errors.py").read_text(encoding="utf-8"))
        values: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef) and node.name == "ErrorCode":
                for stmt in node.body:
                    if isinstance(stmt, ast.Assign) and isinstance(stmt.value, ast.Constant):
                        if isinstance(stmt.value.value, str):
                            values.append(stmt.value.value)
        assert len(values) == len(set(values)), "Duplicate ErrorCode string values detected"
