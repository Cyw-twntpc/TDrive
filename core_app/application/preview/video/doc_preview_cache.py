"""Short-lived PDF bytes LRU cache and HTTP Range/CORS handler for /preview/doc."""

import hmac
import logging
import time
from collections import OrderedDict

from aiohttp import web

logger = logging.getLogger(__name__)


class DocumentRangeCache:
    """Caches converted/decrypted PDF bytes in RAM for rapid PDF.js Range requests."""

    MAX_ENTRIES = 4
    MAX_BYTES = 64 * 1024 * 1024
    TTL_SEC = 60.0

    def __init__(self, streamer):
        self._streamer = streamer
        self.cache: OrderedDict[tuple[int, bool], tuple[float, bytes]] = OrderedDict()
        self.cache_bytes: int = 0

    def cache_doc_bytes(self, map_id: int, full: bool, data: bytes) -> None:
        """Store PDF bytes in short-lived RAM LRU cache to serve rapid PDF.js Range requests."""
        if not data or len(data) > self.MAX_BYTES:
            return
        key = (int(map_id), bool(full))
        existing = self.cache.pop(key, None)
        if existing is not None:
            self.cache_bytes -= len(existing[1])
        while self.cache and (
            len(self.cache) >= self.MAX_ENTRIES or self.cache_bytes + len(data) > self.MAX_BYTES
        ):
            _old_key, (_ts, old_data) = self.cache.popitem(last=False)
            self.cache_bytes -= len(old_data)
        self.cache[key] = (time.monotonic(), data)
        self.cache_bytes += len(data)

    def get_cached_doc_bytes(self, map_id: int, full: bool) -> bytes | None:
        """Return unexpired cached PDF bytes for Range serving and refresh LRU order."""
        key = (int(map_id), bool(full))
        entry = self.cache.get(key)
        if entry is None:
            return None
        ts, data = entry
        if (time.monotonic() - ts) > self.TTL_SEC:
            self.cache.pop(key, None)
            self.cache_bytes = max(0, self.cache_bytes - len(data))
            return None
        self.cache.move_to_end(key)
        return data

    def invalidate(self, map_id: int | None = None) -> None:
        """Evict cached document bytes for a specific map_id or clear the entire cache."""
        if map_id is None:
            self.cache.clear()
            self.cache_bytes = 0
            return
        target_id = int(map_id)
        for key in [k for k in self.cache if k[0] == target_id]:
            _ts, old_data = self.cache.pop(key)
            self.cache_bytes = max(0, self.cache_bytes - len(old_data))

    async def handle_options(self, request: web.Request):
        """Respond to CORS preflight requests emitted by PDF.js when sending Range headers."""
        del request
        return web.Response(
            status=204,
            headers={
                "Access-Control-Allow-Origin": "*",
                "Access-Control-Allow-Methods": "GET, OPTIONS",
                "Access-Control-Allow-Headers": "Range",
                "Access-Control-Max-Age": "600",
            },
        )

    async def handle_get(self, request: web.Request):
        """Serve raw PDF preview/full document bytes with HTTP Range support for PDF.js."""
        token = request.query.get("token") or ""
        if not hmac.compare_digest(token, self._streamer.session_token):
            return web.Response(status=403, text="Forbidden")
        fs = getattr(self._streamer, "_file_service", None)
        if not fs:
            return web.Response(status=503, text="Document service unavailable")
        try:
            map_id = int(request.match_info["map_id"])
            full = request.query.get("full") == "1"
            pdf_bytes = self.get_cached_doc_bytes(map_id, full)
            if pdf_bytes is None:
                from core_app.application.preview.document.viewer import DocumentPreviewer

                pdf_bytes, actual_full, _fname = await DocumentPreviewer.get_preview_bytes(map_id, fs, full=full)
                self.cache_doc_bytes(map_id, full, pdf_bytes)
                if actual_full and not full:
                    self.cache_doc_bytes(map_id, True, pdf_bytes)
            total = len(pdf_bytes)
            range_header = request.headers.get("Range")
            cors_headers = {
                "Access-Control-Allow-Origin": "*",
                "Access-Control-Allow-Methods": "GET, OPTIONS",
                "Access-Control-Allow-Headers": "Range",
                "Access-Control-Expose-Headers": "Content-Range, Content-Length, Accept-Ranges",
                "Cache-Control": "private, max-age=3600",
                "Accept-Ranges": "bytes",
                "Content-Type": "application/pdf",
            }
            if range_header and total > 0:
                start_byte, end_byte, invalid = self._streamer._parse_range_header(range_header, total)
                if invalid:
                    return web.Response(status=416, headers={"Content-Range": f"bytes */{total}", **cors_headers})
                body = pdf_bytes[start_byte : end_byte + 1]
                return web.Response(
                    status=206,
                    body=body,
                    headers={
                        **cors_headers,
                        "Content-Range": f"bytes {start_byte}-{end_byte}/{total}",
                        "Content-Length": str(len(body)),
                    },
                )
            return web.Response(
                status=200,
                body=pdf_bytes,
                headers={**cors_headers, "Content-Length": str(total)},
            )
        except Exception as exc:
            logger.error("HTTP document preview error: %s", exc, exc_info=True)
            return web.Response(status=500)
