import logging
import gzip
import asyncio
import os
import time
from collections import OrderedDict

from core_app.application.preview.text.paginator import (
    compute_page_offsets,
    decode_window,
    detect_text_encoding,
    trim_utf8_boundary,
)

logger = logging.getLogger(__name__)

LANGUAGE_MAP = {
    'py': 'python', 'js': 'javascript', 'ts': 'typescript',
    'html': 'html', 'css': 'css', 'json': 'json', 'xml': 'xml',
    'yaml': 'yaml', 'yml': 'yaml', 'ini': 'ini', 'md': 'markdown',
    'sh': 'bash', 'bat': 'dos', 'ps1': 'powershell', 'sql': 'sql',
    'c': 'c', 'cpp': 'cpp', 'h': 'c', 'java': 'java', 'go': 'go',
    'rs': 'rust', 'rb': 'ruby', 'php': 'php', 'r': 'r', 'swift': 'swift',
    'kt': 'kotlin', 'scala': 'scala', 'lua': 'lua', 'pl': 'perl',
    'perl': 'perl', 'tex': 'latex', 'txt': 'plaintext', 'log': 'plaintext',
    'cfg': 'ini', 'conf': 'ini', 'env': 'plaintext', 'gitignore': 'plaintext',
    'dockerfile': 'dockerfile',
}

TEXT_EXTENSIONS = set(LANGUAGE_MAP.keys()) | {'dockerfile'}

WINDOW_SIZE = 256 * 1024       # 256 KB per window


def _detect_language(file_name: str) -> str:
    base_lower = os.path.basename(file_name or '').lower()
    if base_lower in LANGUAGE_MAP:
        return LANGUAGE_MAP[base_lower]
    ext = base_lower.rsplit('.', 1)[-1] if '.' in base_lower else ''
    return LANGUAGE_MAP.get(ext, 'plaintext')


# Backward-compatible module aliases used by existing tests.
_trim_utf8_boundary = trim_utf8_boundary
_decode_window = decode_window


class TextPreviewer:
    """Two-tier text preview provider.

    Tier 1: In-memory LRU (128 MB) — full file bytes, uncompressed.
    Tier 2: PreviewCacheManager (SQLite) — full file bytes, gzip compressed.

    Each window request reads from the full file bytes and decodes independently.
    """

    def __init__(self, preview_cache, download_full_file):
        self._memory_cache: OrderedDict[int, bytes] = OrderedDict()
        self._memory_hashes: dict[int, str] = {}
        self._memory_timestamps: dict[int, float] = {}
        self._memory_cache_max_bytes = 128 * 1024 * 1024
        self._memory_cache_bytes = 0
        self._preview_cache = preview_cache
        self._download_full_file = download_full_file
        self._page_indexes: dict[int, list[int]] = {}
        self._encodings: dict[int, str] = {}
        self._active_downloads: dict[int, asyncio.Future] = {}

    def _add_to_memory_cache(self, content_id: int, data: bytes, file_hash: str | None = None):
        size = len(data)
        if size > self._memory_cache_max_bytes:
            return
        if content_id in self._memory_cache:
            self._memory_cache_bytes -= len(self._memory_cache[content_id])

        while self._memory_cache_bytes + size > self._memory_cache_max_bytes and self._memory_cache:
            oldest_id, oldest_data = self._memory_cache.popitem(last=False)
            self._memory_cache_bytes -= len(oldest_data)
            self._page_indexes.pop(oldest_id, None)
            self._encodings.pop(oldest_id, None)
            self._memory_hashes.pop(oldest_id, None)
            self._memory_timestamps.pop(oldest_id, None)
            logger.debug(f"Evicted content_id={oldest_id} from memory cache ({len(oldest_data)} bytes)")
        self._memory_cache[content_id] = data
        self._memory_cache.move_to_end(content_id)
        self._memory_timestamps[content_id] = time.monotonic()
        self._memory_cache_bytes += size
        if file_hash:
            self._memory_hashes[content_id] = file_hash

    def invalidate(self, content_id: int):
        """Remove a single file from the in-memory text cache and pagination indexes."""
        removed = self._memory_cache.pop(content_id, None)
        if removed is not None:
            self._memory_cache_bytes = max(0, self._memory_cache_bytes - len(removed))
        self._memory_hashes.pop(content_id, None)
        self._memory_timestamps.pop(content_id, None)
        self._page_indexes.pop(content_id, None)
        self._encodings.pop(content_id, None)

    def evict_idle(self, max_idle_seconds: float = 300.0) -> int:
        """Evict cached text files not accessed within max_idle_seconds from memory."""
        now = time.monotonic()
        stale_ids = [
            cid for cid, ts in self._memory_timestamps.items()
            if (now - ts) >= max_idle_seconds
        ]
        for cid in stale_ids:
            self.invalidate(cid)
        return len(stale_ids)

    def clear_cache(self):
        """Release all cached text payloads and pagination metadata from memory."""
        self._memory_cache.clear()
        self._memory_hashes.clear()
        self._memory_timestamps.clear()
        self._page_indexes.clear()
        self._encodings.clear()
        self._memory_cache_bytes = 0

    def _read_sqlite_cache(self, content_id: int, file_hash: str) -> bytes | None:
        """Read and decode cached text payload from disk cache after validating type and hash."""
        if not self._preview_cache:
            return None
        try:
            row = self._preview_cache.get(
                content_id, expected_hash=file_hash, expected_types=('text',)
            )
        except TypeError:
            row = self._preview_cache.get(content_id)
        if not row:
            return None
        if row.get('decoded'):
            return row['data']
        row_type = row.get('content_type')
        row_hash = row.get('source_hash')
        if row_type is not None and row_type != 'text':
            return None
        if row_hash and file_hash and row_hash != file_hash:
            self._preview_cache.delete(content_id)
            return None
        return gzip.decompress(row['data'])

    async def _get_file_bytes(self, content_id: int, file_size: int, file_hash: str) -> bytes:
        # Tier 1: Memory cache
        if content_id in self._memory_cache:
            stored_hash = self._memory_hashes.get(content_id)
            if stored_hash and file_hash and stored_hash != file_hash:
                self.invalidate(content_id)
            else:
                self._memory_cache.move_to_end(content_id)
                self._memory_timestamps[content_id] = time.monotonic()
                return self._memory_cache[content_id]

        # Tier 2: SQLite cache (offloaded to thread to avoid blocking event loop)
        data = await asyncio.to_thread(self._read_sqlite_cache, content_id, file_hash)
        if data is not None:
            logger.debug(f"SQLite cache hit for content_id={content_id} ({len(data)} bytes)")
            self._add_to_memory_cache(content_id, data, file_hash)
            return data

        # Tier 3: Download full file from Telegram with in-flight deduplication
        while content_id in self._active_downloads:
            existing_fut = self._active_downloads[content_id]
            try:
                existing_data = await existing_fut
                if existing_data is not None:
                    return existing_data
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.debug(f"In-flight text download wait failed for content_id={content_id}: {e}")
                if existing_fut.done():
                    break

        loop = asyncio.get_running_loop()
        download_future = loop.create_future()
        download_future.add_done_callback(lambda f: f.exception() if not f.cancelled() else None)
        self._active_downloads[content_id] = download_future
        try:
            logger.info(f"Downloading full file content_id={content_id} from Telegram")
            data = await self._download_full_file(content_id, file_size, file_hash)
            if self._preview_cache:
                await asyncio.to_thread(
                    self._preview_cache.put, content_id, data, 'text', file_hash, file_size
                )
            self._add_to_memory_cache(content_id, data, file_hash)
            if not download_future.done():
                download_future.set_result(data)
            return data
        except asyncio.CancelledError:
            if not download_future.done():
                download_future.set_exception(RuntimeError(f"In-flight text download cancelled for content_id={content_id}"))
            raise
        except Exception as exc:
            if not download_future.done():
                download_future.set_exception(exc)
            raise
        finally:
            if self._active_downloads.get(content_id) is download_future:
                self._active_downloads.pop(content_id, None)

    async def _build_page_index(self, content_id: int, data: bytes):
        if content_id in self._page_indexes and content_id in self._encodings:
            return

        def _compute():
            enc = detect_text_encoding(data)
            offsets = compute_page_offsets(data, enc)
            return enc, offsets

        enc, offsets = await asyncio.to_thread(_compute)
        self._encodings[content_id] = enc
        self._page_indexes[content_id] = offsets

    async def get_preview(self, file_info: dict) -> dict:
        content_id = file_info['content_id']
        file_size = int(file_info['size'])
        file_hash = file_info['file_hash']
        lang = _detect_language(file_info['name'])

        full_data = await self._get_file_bytes(content_id, file_size, file_hash)
        
        is_code = lang != 'plaintext'
        MB = 1024 * 1024
        
        if is_code and file_size > MB:
            pos = full_data.rfind(b'\n', 0, MB)
            if pos == -1:
                window_data = _trim_utf8_boundary(full_data[:MB])
            else:
                window_data = full_data[:pos + 1]
            text = await asyncio.to_thread(_decode_window, window_data)
            return {
                'url': None,
                'content': text,
                'total_pages': 1,
                'language': lang,
                'file_name': file_info['name'],
                'is_code': True
            }
        elif is_code and file_size <= MB:
            window_data = full_data
            text = await asyncio.to_thread(_decode_window, window_data)
            return {
                'url': None,
                'content': text,
                'total_pages': 1,
                'language': lang,
                'file_name': file_info['name'],
                'is_code': True
            }
            
        await self._build_page_index(content_id, full_data)
        
        total_pages = max(1, len(self._page_indexes[content_id]) - 1)
        start_byte = self._page_indexes[content_id][0]
        end_byte = self._page_indexes[content_id][1] if len(self._page_indexes[content_id]) > 1 else len(full_data)
        
        window_data = full_data[start_byte:end_byte]
        enc = self._encodings.get(content_id, 'utf-8')
        text = window_data.decode(enc, errors='replace')
        
        return {
            'url': None,
            'content': text,
            'total_pages': total_pages,
            'language': lang,
            'file_name': file_info['name'],
            'is_code': False
        }

    async def get_text_page(self, page_index: int, file_info: dict) -> dict:
        content_id = file_info['content_id']
        file_size = int(file_info['size'])
        file_hash = file_info['file_hash']

        full_data = await self._get_file_bytes(content_id, file_size, file_hash)
        
        if content_id not in self._page_indexes or content_id not in self._encodings:
            await self._build_page_index(content_id, full_data)
            
        offsets = self._page_indexes[content_id]
        if page_index < 0 or page_index >= len(offsets) - 1:
            return {'content': '', 'page_index': page_index, 'is_last': True}
            
        start_byte = offsets[page_index]
        end_byte = offsets[page_index + 1]
        window_data = full_data[start_byte:end_byte]
        enc = self._encodings.get(content_id, 'utf-8')
        text = window_data.decode(enc, errors='replace')
        
        is_last = (page_index >= len(offsets) - 2)
        
        return {
            'content': text,
            'page_index': page_index,
            'is_last': is_last
        }
