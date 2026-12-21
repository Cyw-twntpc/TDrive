"""
Unit tests for TextPreviewer and module-level helpers in text/viewer.py:
- _detect_language: extension → language mapping
- _decode_window: chardet-based byte decoding
- TextPreviewer: memory cache, three-tier _get_file_bytes, _build_page_index,
  get_preview (code vs text), get_text_page (pagination)
"""

import gzip
import asyncio
import pytest
from unittest.mock import MagicMock, AsyncMock

from core_app.application.preview.text.viewer import (
    _detect_language,
    _decode_window,
    TextPreviewer,
)


# ──────────────────────────────────────────────────────────────────────────────
# _detect_language
# ──────────────────────────────────────────────────────────────────────────────


class TestDetectLanguage:
    def test_python_extension(self):
        assert _detect_language("main.py") == "python"

    def test_javascript_extension(self):
        assert _detect_language("app.js") == "javascript"

    def test_unknown_extension(self):
        assert _detect_language("file.xyz") == "plaintext"

    def test_no_dot_in_name(self):
        assert _detect_language("Makefile") == "plaintext"

    def test_case_insensitive(self):
        assert _detect_language("Script.PY") == "python"

    def test_yaml_aliases(self):
        assert _detect_language("config.yaml") == "yaml"
        assert _detect_language("config.yml") == "yaml"

    def test_txt_is_plaintext(self):
        assert _detect_language("notes.txt") == "plaintext"

    def test_dockerfile_extension(self):
        assert _detect_language("app.dockerfile") == "dockerfile"


# ──────────────────────────────────────────────────────────────────────────────
# _decode_window
# ──────────────────────────────────────────────────────────────────────────────


class TestDecodeWindow:
    def test_utf8_bytes(self):
        data = "Hello, 世界".encode("utf-8")
        assert _decode_window(data) == "Hello, 世界"

    def test_invalid_bytes_replace(self):
        data = b"\xff\xfe\x00\x41"
        result = _decode_window(data)
        assert isinstance(result, str)
        assert len(result) > 0


# ──────────────────────────────────────────────────────────────────────────────
# TextPreviewer._add_to_memory_cache
# ──────────────────────────────────────────────────────────────────────────────


class TestMemoryCache:
    @pytest.fixture
    def previewer(self):
        cache = MagicMock()
        cache.get.return_value = None
        return TextPreviewer(preview_cache=cache, download_full_file=AsyncMock())

    def test_add_and_retrieve(self, previewer):
        previewer._add_to_memory_cache(1, b"hello")
        assert 1 in previewer._memory_cache
        assert previewer._memory_cache[1] == b"hello"

    def test_lru_eviction(self, previewer):
        previewer._memory_cache_max_bytes = 100
        previewer._add_to_memory_cache(1, b"a" * 60)
        previewer._add_to_memory_cache(2, b"b" * 60)
        assert 1 not in previewer._memory_cache
        assert 2 in previewer._memory_cache

    def test_update_existing_moves_to_end(self, previewer):
        previewer._add_to_memory_cache(1, b"old")
        previewer._add_to_memory_cache(2, b"second")
        previewer._add_to_memory_cache(1, b"new")
        assert previewer._memory_cache[1] == b"new"
        keys = list(previewer._memory_cache.keys())
        assert keys == [2, 1]

    def test_bytes_tracking(self, previewer):
        previewer._add_to_memory_cache(1, b"abc")
        assert previewer._memory_cache_bytes == 3
        previewer._add_to_memory_cache(1, b"abcdef")
        assert previewer._memory_cache_bytes == 6


# ──────────────────────────────────────────────────────────────────────────────
# TextPreviewer._get_file_bytes (three-tier)
# ──────────────────────────────────────────────────────────────────────────────


class TestGetFileBytes:
    @pytest.fixture
    def previewer_with_download(self):
        cache = MagicMock()
        cache.get.return_value = None
        downloaded = b"downloaded content"

        async def fake_download(cid, size, h):
            return downloaded

        pv = TextPreviewer(preview_cache=cache, download_full_file=fake_download)
        return pv, cache, downloaded

    @pytest.mark.asyncio
    async def test_memory_cache_hit(self):
        cache = MagicMock()
        pv = TextPreviewer(preview_cache=cache, download_full_file=AsyncMock())
        pv._memory_cache[42] = b"cached"
        result = await pv._get_file_bytes(42, 100, "hash")
        assert result == b"cached"

    @pytest.mark.asyncio
    async def test_sqlite_cache_hit(self):
        cache = MagicMock()
        raw = b"sqlite cached data"
        cache.get.return_value = {"data": gzip.compress(raw)}
        pv = TextPreviewer(preview_cache=cache, download_full_file=AsyncMock())
        result = await pv._get_file_bytes(10, 100, "hash")
        assert result == raw
        assert 10 in pv._memory_cache

    @pytest.mark.asyncio
    async def test_download_fallback(self, previewer_with_download):
        pv, cache, downloaded = previewer_with_download
        result = await pv._get_file_bytes(99, 100, "hash")
        assert result == downloaded
        cache.put.assert_called_once()

    @pytest.mark.asyncio
    async def test_sqlite_hash_mismatch_and_type_filter(self):
        cache = MagicMock()
        cache.get.return_value = {
            "data": gzip.compress(b"stale"),
            "content_type": "text",
            "source_hash": "old_hash",
        }
        download_mock = AsyncMock(return_value=b"fresh_data")
        pv = TextPreviewer(preview_cache=cache, download_full_file=download_mock)

        res = await pv._get_file_bytes(7, 10, "new_hash")
        assert res == b"fresh_data"
        cache.delete.assert_called_once_with(7)
        download_mock.assert_awaited_once()

        # Wrong content_type in SQLite cache should also fall back to download
        cache2 = MagicMock()
        cache2.get.return_value = {
            "data": gzip.compress(b"pdf"),
            "content_type": "document_full",
            "source_hash": "h",
        }
        download_mock2 = AsyncMock(return_value=b"text_data")
        pv2 = TextPreviewer(preview_cache=cache2, download_full_file=download_mock2)
        res2 = await pv2._get_file_bytes(8, 9, "h")
        assert res2 == b"text_data"
        download_mock2.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_concurrent_get_file_bytes_deduplicated(self):
        cache = MagicMock()
        cache.get.return_value = None
        calls = 0

        async def slow_download(cid, size, h):
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.02)
            return b"shared_text_payload"

        pv = TextPreviewer(preview_cache=cache, download_full_file=slow_download)
        r1, r2 = await asyncio.gather(
            pv._get_file_bytes(12, 19, "h12"),
            pv._get_file_bytes(12, 19, "h12"),
        )
        assert r1 == b"shared_text_payload"
        assert r2 == b"shared_text_payload"
        assert calls == 1

        pv.invalidate(12)
        assert 12 not in pv._memory_cache
        assert pv._memory_cache_bytes == 0

        pv._add_to_memory_cache(13, b"abc", "h13")
        pv.clear_cache()
        assert pv._memory_cache_bytes == 0
        assert len(pv._memory_cache) == 0


# ──────────────────────────────────────────────────────────────────────────────
# TextPreviewer._build_page_index
# ──────────────────────────────────────────────────────────────────────────────


class TestBuildPageIndex:
    @pytest.fixture
    def previewer(self):
        cache = MagicMock()
        cache.get.return_value = None
        return TextPreviewer(preview_cache=cache, download_full_file=AsyncMock())

    @pytest.mark.asyncio
    async def test_single_page(self, previewer):
        data = b"short text"
        await previewer._build_page_index(1, data)
        assert 1 in previewer._page_indexes
        assert previewer._page_indexes[1][0] == 0

    @pytest.mark.asyncio
    async def test_multi_page(self, previewer):
        data = ("line\n" * 250).encode("utf-8")
        await previewer._build_page_index(2, data)
        assert len(previewer._page_indexes[2]) > 1

    @pytest.mark.asyncio
    async def test_already_indexed_skips(self, previewer):
        previewer._page_indexes[5] = [0, 100]
        previewer._encodings[5] = "utf-8"
        await previewer._build_page_index(5, b"anything")
        assert previewer._page_indexes[5] == [0, 100]


# ──────────────────────────────────────────────────────────────────────────────
# TextPreviewer.get_preview
# ──────────────────────────────────────────────────────────────────────────────


class TestGetPreview:
    @pytest.fixture
    def code_previewer(self):
        cache = MagicMock()
        cache.get.return_value = None
        data = b"print('hello')\n" * 100

        async def fake_download(cid, size, h):
            return data

        return TextPreviewer(preview_cache=cache, download_full_file=fake_download)

    @pytest.mark.asyncio
    async def test_code_file_small(self, code_previewer):
        info = {"content_id": 1, "size": 500, "file_hash": "h", "name": "main.py"}
        result = await code_previewer.get_preview(info)
        assert result["is_code"] is True
        assert result["language"] == "python"
        assert result["total_pages"] == 1

    @pytest.mark.asyncio
    async def test_code_file_large_truncated(self):
        cache = MagicMock()
        cache.get.return_value = None
        data = b"code\n" * 300000

        async def fake_download(cid, size, h):
            return data

        pv = TextPreviewer(preview_cache=cache, download_full_file=fake_download)
        info = {"content_id": 2, "size": len(data), "file_hash": "h", "name": "big.py"}
        result = await pv.get_preview(info)
        assert result["is_code"] is True
        assert len(result["content"]) <= len(data)

    @pytest.mark.asyncio
    async def test_text_file_multipage(self):
        cache = MagicMock()
        cache.get.return_value = None
        data = ("word " * 20 + "\n").encode("utf-8") * 300

        async def fake_download(cid, size, h):
            return data

        pv = TextPreviewer(preview_cache=cache, download_full_file=fake_download)
        info = {"content_id": 3, "size": len(data), "file_hash": "h", "name": "novel.txt"}
        result = await pv.get_preview(info)
        assert result["is_code"] is False
        assert result["total_pages"] >= 1


# ──────────────────────────────────────────────────────────────────────────────
# TextPreviewer.get_text_page
# ──────────────────────────────────────────────────────────────────────────────


class TestGetTextPage:
    @pytest.fixture
    def multipage_previewer(self):
        cache = MagicMock()
        cache.get.return_value = None
        data = ("line content here\n" * 500).encode("utf-8")

        async def fake_download(cid, size, h):
            return data

        return TextPreviewer(preview_cache=cache, download_full_file=fake_download), data

    @pytest.mark.asyncio
    async def test_pagination(self, multipage_previewer):
        pv, data = multipage_previewer
        info = {"content_id": 10, "size": len(data), "file_hash": "h", "name": "big.txt"}
        first = await pv.get_text_page(0, info)
        assert "content" in first
        assert first["is_last"] is False or first["page_index"] == 0

    @pytest.mark.asyncio
    async def test_out_of_range_page(self, multipage_previewer):
        pv, data = multipage_previewer
        info = {"content_id": 10, "size": len(data), "file_hash": "h", "name": "big.txt"}
        result = await pv.get_text_page(9999, info)
        assert result["content"] == ""
        assert result["is_last"] is True

    @pytest.mark.asyncio
    async def test_negative_page(self, multipage_previewer):
        pv, data = multipage_previewer
        info = {"content_id": 10, "size": len(data), "file_hash": "h", "name": "big.txt"}
        result = await pv.get_text_page(-1, info)
        assert result["content"] == ""

    @pytest.mark.asyncio
    async def test_150_line_file_final_page_complete(self):
        """P0 1.5: 150-line file must expose 2 pages and return lines 101..150 on final page."""
        cache = MagicMock()
        cache.get.return_value = None
        lines = [f"line_{i:03d}\n" for i in range(1, 151)]
        data = "".join(lines).encode("utf-8")
        pv = TextPreviewer(preview_cache=cache, download_full_file=AsyncMock(return_value=data))
        info = {"content_id": 21, "size": len(data), "file_hash": "h21", "name": "notes150.txt"}

        first = await pv.get_preview(info)
        assert first["total_pages"] == 2
        assert "line_100" in first["content"]
        assert "line_101" not in first["content"]

        second = await pv.get_text_page(1, info)
        assert second["is_last"] is True
        assert "line_101" in second["content"]
        assert "line_150" in second["content"]

    @pytest.mark.asyncio
    async def test_long_multibyte_utf8_and_utf32be_pagination_no_corruption(self):
        """P0 1.5: Splitting >512KB UTF-8 line preserves character boundaries and UTF-32BE paginates cleanly."""
        cache = MagicMock()
        cache.get.return_value = None
        # Single long line slightly above 512KB with 3-byte UTF-8 characters so raw 512KB lands mid-char
        text_long = "測" * 200000
        data_long = text_long.encode("utf-8")
        pv = TextPreviewer(preview_cache=cache, download_full_file=AsyncMock(return_value=data_long))
        info_long = {"content_id": 22, "size": len(data_long), "file_hash": "h22", "name": "long.txt"}

        p0 = await pv.get_preview(info_long)
        assert p0["total_pages"] == 2
        p1 = await pv.get_text_page(1, info_long)
        assert p1["is_last"] is True
        assert "\ufffd" not in p0["content"]
        assert "\ufffd" not in p1["content"]
        assert p0["content"] + p1["content"] == text_long

        utf32_text = "".join(f"row_{i}\n" for i in range(1, 151))
        data_u32 = b"\x00\x00\xfe\xff" + utf32_text.encode("utf-32be")
        pv32 = TextPreviewer(preview_cache=cache, download_full_file=AsyncMock(return_value=data_u32))
        info_u32 = {"content_id": 23, "size": len(data_u32), "file_hash": "h23", "name": "u32.txt"}
        res32 = await pv32.get_preview(info_u32)
        assert res32["total_pages"] == 2
        tail32 = await pv32.get_text_page(1, info_u32)
        assert "row_150" in tail32["content"]
