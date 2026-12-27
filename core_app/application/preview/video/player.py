"""Local loopback HTTP media streaming proxy delegating Telegram and document routes."""

import asyncio
import hashlib
import hmac
import logging
import mimetypes
import os
import secrets
import time
from typing import Any, Optional, TYPE_CHECKING

from aiohttp import web

from core_app.application.preview.ports import MediaChunkMetadataPort
from core_app.application.preview.video.doc_preview_cache import DocumentRangeCache
from core_app.application.preview.video.tg_media_proxy import TelegramMediaProxyHandler

if TYPE_CHECKING:
    from core_app.application.preview.buffer import StreamBuffer
    from core_app.infrastructure.database.main_db.database import DatabaseConnection

logger = logging.getLogger(__name__)

# Explicit audio MIME mapping avoids OS registry gaps on Windows for FLAC/OGG/Opus/M4A.
AUDIO_MIME_TYPES = {
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".flac": "audio/flac",
    ".ogg": "audio/ogg",
    ".opus": "audio/ogg",
    ".m4a": "audio/mp4",
    ".wma": "audio/x-ms-wma",
    ".aac": "audio/aac",
}

_AUDIO_EXTENSIONS = tuple(AUDIO_MIME_TYPES.keys())

VIDEO_MIME_TYPES = {
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".mkv": "video/x-matroska",
    ".webm": "video/webm",
    ".avi": "video/x-msvideo",
    ".mov": "video/quicktime",
    ".wmv": "video/x-ms-wmv",
    ".flv": "video/x-flv",
    ".ts": "video/mp2t",
    ".mts": "video/mp2t",
    ".m2ts": "video/mp2t",
}


class VideoStreamer:
    """Loopback aiohttp server for encrypted media streams, thumbnails, images, PDFs, and TG proxy."""

    _TG_RPC_CONCURRENCY: int = 2
    _TG_AVATAR_TIMEOUT_SEC: float = 15.0
    _TG_THUMB_TIMEOUT_SEC: float = 20.0
    _TG_THUMB_NEG_TTL_SEC: float = 300.0
    _TG_THUMB_NEG_MAX_ENTRIES: int = 512
    _RUNNER_SHUTDOWN_TIMEOUT_SEC: float = 2.0
    _STOP_CLEANUP_TIMEOUT_SEC: float = 5.0

    def __init__(
        self,
        stream_buffer: "StreamBuffer",
        db_handler: "DatabaseConnection",
        *,
        metadata_port: Optional[MediaChunkMetadataPort] = None,
    ):
        self.buffer = stream_buffer
        self.db = db_handler
        self._metadata_port = metadata_port
        self._file_service = None
        self._closing: bool = False
        self._active_request_tasks: set[asyncio.Task] = set()
        self._active_stream_tasks: dict[int, set[asyncio.Task]] = {}
        self.runner: web.AppRunner | None = None
        self.site: web.TCPSite | None = None
        self.port: int | None = None
        self.session_token = secrets.token_urlsafe(16)
        self._file_info_cache: dict[int, tuple[float, object]] = {}

        self._doc_cache = DocumentRangeCache(self)
        self._tg_proxy = TelegramMediaProxyHandler(self)

        self.app = web.Application()
        self.app.router.add_get("/stream/{file_id}", self.handle_stream)
        self.app.router.add_get("/thumb/{file_id}", self.handle_thumb)
        self.app.router.add_get("/preview/img/{map_id}", self.handle_preview_image)
        self.app.router.add_get("/preview/video/{map_id}", self.handle_preview_video)
        self.app.router.add_get("/preview/doc/{map_id}", self.handle_preview_document)
        self.app.router.add_options("/preview/doc/{map_id}", self.handle_preview_document_options)
        self.app.router.add_get("/tg_thumb/{chat_id}/{msg_id}", self.handle_tg_thumb)
        self.app.router.add_get("/tg_avatar/{entity_id}", self.handle_tg_avatar)
        self.app.router.add_get("/tg_preview/{chat_id}/{msg_id}", self.handle_tg_preview)

    # --- Lazy collaborator getters for VideoStreamer.__new__ test stubs ---

    def _get_doc_cache(self) -> DocumentRangeCache:
        dc = getattr(self, "_doc_cache", None)
        if dc is None:
            dc = DocumentRangeCache(self)
            self._doc_cache = dc
        return dc

    def _get_tg_proxy(self) -> TelegramMediaProxyHandler:
        tp = getattr(self, "_tg_proxy", None)
        if tp is None:
            tp = TelegramMediaProxyHandler(self)
            self._tg_proxy = tp
        return tp

    def _get_metadata_port(self) -> MediaChunkMetadataPort:
        port = getattr(self, "_metadata_port", None)
        if port is None:
            from core_app.infrastructure.media_metadata_adapter import DefaultMediaChunkMetadataAdapter

            port = DefaultMediaChunkMetadataAdapter(getattr(self, "db", None))
            self._metadata_port = port
        return port

    # --- Test-compatibility properties ---

    @property
    def _doc_bytes_cache(self):
        return self._get_doc_cache().cache

    @property
    def _tg_thumb_cache(self):
        return self._get_tg_proxy().thumb_cache

    @property
    def _tg_thumb_cache_bytes(self) -> int:
        return self._get_tg_proxy().thumb_cache_bytes

    @_tg_thumb_cache_bytes.setter
    def _tg_thumb_cache_bytes(self, value: int) -> None:
        self._get_tg_proxy().thumb_cache_bytes = int(value)

    @property
    def _tg_avatar_cache(self):
        return self._get_tg_proxy().avatar_cache

    @property
    def _tg_thumb_neg_cache(self):
        return self._get_tg_proxy().thumb_neg_cache

    @property
    def _tg_thumb_inflight(self):
        return self._get_tg_proxy().thumb_inflight

    @property
    def _tg_avatar_inflight(self):
        return self._get_tg_proxy().avatar_inflight

    # --- Delegated cache & route methods ---

    def cache_doc_bytes(self, map_id: int, full: bool, data: bytes) -> None:
        self._get_doc_cache().cache_doc_bytes(map_id, full, data)

    def _get_cached_doc_bytes(self, map_id: int, full: bool) -> bytes | None:
        return self._get_doc_cache().get_cached_doc_bytes(map_id, full)

    def invalidate_doc_cache(self, map_id: int | None = None) -> None:
        self._get_doc_cache().invalidate(map_id)

    async def handle_preview_document_options(self, request: web.Request):
        return await self._get_doc_cache().handle_options(request)

    async def handle_preview_document(self, request: web.Request):
        return await self._get_doc_cache().handle_get(request)

    def _get_cached_tg_thumb(self, chat_id: int, msg_id: int, full: bool = False) -> bytes | None:
        return self._get_tg_proxy()._get_cached_tg_thumb(chat_id, msg_id, full=full)

    def _put_cached_tg_thumb(self, chat_id: int, msg_id: int, data: bytes, full: bool = False) -> None:
        self._get_tg_proxy()._put_cached_tg_thumb(chat_id, msg_id, data, full=full)

    def _is_tg_thumb_neg_cached(self, chat_id: int, msg_id: int, full: bool = False) -> bool:
        return self._get_tg_proxy().is_thumb_neg_cached(chat_id, msg_id, full=full)

    def _put_tg_thumb_neg_cache(self, chat_id: int, msg_id: int, full: bool = False) -> None:
        self._get_tg_proxy().put_thumb_neg_cache(chat_id, msg_id, full=full)

    def _get_cached_tg_avatar(self, entity_id: int) -> tuple[bool, bytes | None]:
        return self._get_tg_proxy().get_cached_tg_avatar(entity_id)

    def _put_cached_tg_avatar(self, entity_id: int, data: bytes | None) -> None:
        self._get_tg_proxy()._put_cached_tg_avatar(entity_id, data)

    @staticmethod
    def _extract_tg_media_info(msg) -> tuple[int, str]:
        file_obj = getattr(msg, "file", None)
        size = int(getattr(file_obj, "size", 0) or 0)
        mime_type = str(getattr(file_obj, "mime_type", "") or "")
        file_name = str(getattr(file_obj, "name", "") or "")
        if not size and getattr(msg, "document", None) is not None:
            size = int(getattr(msg.document, "size", 0) or 0)
            mime_type = mime_type or str(getattr(msg.document, "mime_type", "") or "")
        if not mime_type and file_name:
            mime_type = VideoStreamer._resolve_mime_type(file_name)
        return size, (mime_type or "application/octet-stream")

    async def handle_tg_thumb(self, request: web.Request):
        return await self._get_tg_proxy().handle_tg_thumb(request)

    async def handle_tg_avatar(self, request: web.Request):
        return await self._get_tg_proxy().handle_tg_avatar(request)

    async def handle_tg_preview(self, request: web.Request):
        return await self._get_tg_proxy().handle_tg_preview(request)

    # --- Metadata cache & service attachment ---

    def invalidate_file_info(self, map_id: int | None = None) -> None:
        """Evict cached stream/thumb file metadata for a specific map_id or clear all entries."""
        if map_id is None:
            self._file_info_cache.clear()
            return
        self._file_info_cache.pop(int(map_id), None)

    def seed_file_info(self, map_id: int, file_info: dict) -> None:
        """Seed stream file metadata cache so playback skips a redundant SQLite lookup."""
        if not isinstance(file_info, dict):
            return
        cache = getattr(self, "_file_info_cache", None)
        if not isinstance(cache, dict):
            cache = {}
            self._file_info_cache = cache
        if len(cache) >= 128 and int(map_id) not in cache:
            oldest_key = min(cache, key=lambda k: cache[k][0])
            cache.pop(oldest_key, None)
        cache[int(map_id)] = (time.monotonic(), file_info)

    def attach_file_service(self, file_service) -> None:
        """Attach FileService so local HTTP routes can serve cached thumbnails, images, and PDFs."""
        self._file_service = file_service

    # --- Server lifecycle ---

    async def start(self):
        self._closing = False
        runner = web.AppRunner(self.app, shutdown_timeout=self._RUNNER_SHUTDOWN_TIMEOUT_SEC)
        self.runner = runner
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        self.site = site
        await site.start()

        server = site._server
        sockets = getattr(server, "sockets", None) if server else None
        if sockets:
            self.port = sockets[0].getsockname()[1]
            logger.info("Streaming Proxy started on http://127.0.0.1:%s", self.port)
        else:
            logger.error("Failed to retrieve bound port for Streaming Proxy.")

    @staticmethod
    def _consume_future_exception(future: asyncio.Future) -> None:
        if future.cancelled():
            return
        try:
            future.exception()
        except Exception:
            pass

    def _get_active_request_tasks(self) -> set:
        tasks = getattr(self, "_active_request_tasks", None)
        if not isinstance(tasks, set):
            tasks = set()
            self._active_request_tasks = tasks
        return tasks

    @staticmethod
    def _is_request_closing(request: web.Request) -> bool:
        transport = getattr(request, "transport", None)
        if transport is None:
            return False
        is_closing = getattr(transport, "is_closing", None)
        if not callable(is_closing):
            return False
        try:
            return is_closing() is True
        except Exception:
            return False

    def cancel_streams(self, content_id: int | None = None) -> int:
        stream_tasks = getattr(self, "_active_stream_tasks", None)
        if not isinstance(stream_tasks, dict):
            return 0
        keys = list(stream_tasks.keys()) if content_id is None else (
            [int(content_id)] if int(content_id) in stream_tasks else []
        )
        cancelled = 0
        for key in keys:
            tasks = stream_tasks.get(key)
            if not isinstance(tasks, set):
                continue
            for task in list(tasks):
                if task is not None and not task.done():
                    task.cancel()
                    cancelled += 1
        return cancelled

    async def stop(self):
        self._closing = True
        self.cancel_streams(None)

        request_tasks = getattr(self, "_active_request_tasks", None)
        if isinstance(request_tasks, set):
            try:
                current_task = asyncio.current_task()
            except RuntimeError:
                current_task = None
            for task in list(request_tasks):
                if task is not None and task is not current_task and not task.done():
                    task.cancel()
            request_tasks.clear()

        self._get_tg_proxy().cancel_and_clear()
        self.invalidate_doc_cache()
        self.invalidate_file_info()
        stream_tasks = getattr(self, "_active_stream_tasks", None)
        if isinstance(stream_tasks, dict):
            stream_tasks.clear()

        runner = self.runner
        self.runner = None
        self.site = None
        self.port = None
        if runner:
            try:
                await asyncio.wait_for(runner.cleanup(), timeout=self._STOP_CLEANUP_TIMEOUT_SEC)
                logger.info("Streaming Proxy stopped.")
            except asyncio.TimeoutError:
                logger.warning("Timed out waiting %.1fs for Streaming Proxy cleanup.", self._STOP_CLEANUP_TIMEOUT_SEC)

    # --- URL builders ---

    def get_stream_url(self, file_id: int) -> str:
        return f"http://127.0.0.1:{self.port}/stream/{file_id}?token={self.session_token}" if self.port else ""

    def get_thumb_url(self, map_id: int) -> str:
        return f"http://127.0.0.1:{self.port}/thumb/{map_id}?token={self.session_token}" if self.port else ""

    def get_image_preview_url(self, map_id: int) -> str:
        return f"http://127.0.0.1:{self.port}/preview/img/{map_id}?token={self.session_token}" if self.port else ""

    def get_video_preview_url(self, map_id: int) -> str:
        return f"http://127.0.0.1:{self.port}/preview/video/{map_id}?token={self.session_token}" if self.port else ""

    def get_doc_preview_url(self, map_id: int, full: bool = False) -> str:
        if not self.port:
            return ""
        return f"http://127.0.0.1:{self.port}/preview/doc/{map_id}?full={1 if full else 0}&token={self.session_token}"

    def get_tg_thumb_url(self, chat_id: int, msg_id: int, full: bool = False) -> str:
        if not self.port:
            return ""
        url = f"http://127.0.0.1:{self.port}/tg_thumb/{int(chat_id)}/{int(msg_id)}?token={self.session_token}"
        return f"{url}&full=1" if full else url

    def get_tg_avatar_url(self, entity_id: int) -> str:
        if not self.port:
            return ""
        return f"http://127.0.0.1:{self.port}/tg_avatar/{int(entity_id)}?token={self.session_token}"

    def get_tg_preview_url(self, chat_id: int, msg_id: int) -> str:
        if not self.port:
            return ""
        return f"http://127.0.0.1:{self.port}/tg_preview/{int(chat_id)}/{int(msg_id)}?token={self.session_token}"

    def get_server_info(self) -> dict:
        if not self.port:
            return {"port": None, "token": None, "base_url": ""}
        return {"port": self.port, "token": self.session_token, "base_url": f"http://127.0.0.1:{self.port}"}

    # --- MIME & HTTP Range helpers ---

    @staticmethod
    def _resolve_mime_type(file_name: str | None) -> str:
        ext = os.path.splitext(file_name or "")[1].lower()
        mime_type = AUDIO_MIME_TYPES.get(ext) or VIDEO_MIME_TYPES.get(ext)
        if not mime_type:
            mime_type, _ = mimetypes.guess_type(file_name)  # type: ignore[arg-type]
        return mime_type or "application/octet-stream"

    @staticmethod
    def _parse_range_header(range_header: str | None, file_size: int) -> tuple[int, int, bool]:
        start_byte = 0
        end_byte = file_size - 1
        invalid_range = False
        if range_header:
            try:
                unit, ranges = range_header.split("=", 1)
                if unit.strip().lower() == "bytes":
                    if "-" not in ranges:
                        invalid_range = True
                    else:
                        r_start, r_end = (part.strip() for part in ranges.split("-", 1))
                        if r_start and r_end:
                            start_byte = int(r_start)
                            end_byte = min(int(r_end), file_size - 1)
                        elif r_start:
                            start_byte = int(r_start)
                            end_byte = file_size - 1
                        elif r_end:
                            suffix_length = int(r_end)
                            if suffix_length <= 0:
                                invalid_range = True
                            else:
                                start_byte = max(0, file_size - suffix_length)
                                end_byte = file_size - 1
                        else:
                            invalid_range = True
                        if not invalid_range and (start_byte < 0 or start_byte >= file_size or end_byte < start_byte):
                            invalid_range = True
            except ValueError as exc:
                logger.debug("Invalid HTTP Range header '%s': %s", range_header, exc)
                if range_header.strip().lower().startswith("bytes="):
                    invalid_range = True
        return start_byte, end_byte, invalid_range

    @staticmethod
    def _has_valid_thumb_magic(raw_bytes: bytes | None) -> bool:
        if not raw_bytes:
            return False
        if raw_bytes.startswith(b"\xff\xd8\xff") or raw_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
            return True
        return len(raw_bytes) >= 12 and raw_bytes[:4] == b"RIFF" and raw_bytes[8:12] == b"WEBP"

    @staticmethod
    def _detect_image_mime(data: bytes) -> str:
        if data.startswith(b"\x89PNG\r\n\x1a\n"):
            return "image/png"
        if data.startswith((b"GIF87a", b"GIF89a")):
            return "image/gif"
        if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            return "image/webp"
        if data.startswith(b"BM"):
            return "image/bmp"
        return "image/jpeg"

    # --- Core encrypted media routes ---

    async def _get_file_info(self, map_id: int):
        cache = getattr(self, "_file_info_cache", None)
        now = time.monotonic()
        if isinstance(cache, dict):
            entry = cache.get(map_id)
            if entry is not None and (now - entry[0]) < 5.0:
                return entry[1]

        port = self._get_metadata_port()
        loop = asyncio.get_running_loop()
        info = await loop.run_in_executor(None, port.get_active_stream_file_info, map_id)
        if isinstance(cache, dict) and info is not None:
            if len(cache) >= 128:
                oldest_key = min(cache, key=lambda k: cache[k][0])
                cache.pop(oldest_key, None)
            cache[map_id] = (now, info)
        return info

    async def handle_stream(self, request: web.Request):
        """Serve HTTP 200/206 byte-range media streams backed by encrypted StreamBuffer chunks."""
        token = request.query.get("token") or ""
        if not hmac.compare_digest(token, self.session_token):
            return web.Response(status=403, text="Forbidden")
        if getattr(self, "_closing", False):
            return web.Response(status=503, text="Proxy shutting down")

        active_request_tasks = self._get_active_request_tasks()
        stream_tasks = getattr(self, "_active_stream_tasks", None)
        if not isinstance(stream_tasks, dict):
            stream_tasks = {}
            self._active_stream_tasks = stream_tasks
        current_task = asyncio.current_task()
        if current_task is not None:
            active_request_tasks.add(current_task)
        registered_content_id = None

        response = None
        prepared = False
        try:
            map_id = int(request.match_info["file_id"])
            file_info = await self._get_file_info(map_id)
            if not file_info:
                return web.Response(status=404, text="File not found")

            content_id = file_info["content_id"]
            if current_task is not None:
                registered_content_id = int(content_id)
                stream_tasks.setdefault(registered_content_id, set()).add(current_task)
            file_size = int(file_info["size"])
            file_hash = file_info["hash"]
            file_name = file_info["name"]
            forward_key = file_info.get("forward_key")
            mime_type = self._resolve_mime_type(file_name)
            range_header = request.headers.get("Range")

            if file_size <= 0:
                if range_header:
                    return web.Response(status=416, headers={"Content-Range": "bytes */0"}, text="Range Not Satisfiable")
                return web.Response(
                    status=200,
                    headers={"Content-Type": mime_type, "Accept-Ranges": "bytes", "Content-Length": "0"},
                    body=b"",
                )

            start_byte, end_byte, invalid_range = self._parse_range_header(range_header, file_size)
            if invalid_range:
                return web.Response(
                    status=416, headers={"Content-Range": f"bytes */{file_size}"}, text="Range Not Satisfiable"
                )

            chunk_length = end_byte - start_byte + 1
            headers = {"Content-Type": mime_type, "Accept-Ranges": "bytes", "Content-Length": str(chunk_length)}
            status_code = 200
            if range_header:
                status_code = 206
                headers["Content-Range"] = f"bytes {start_byte}-{end_byte}/{file_size}"

            if request.method == "HEAD":
                return web.Response(status=status_code, headers=headers)

            response = web.StreamResponse(status=status_code, headers=headers)
            await response.prepare(request)
            prepared = True

            offset = start_byte
            remaining = chunk_length
            category = "audio_chunk" if (file_name and file_name.lower().endswith(_AUDIO_EXTENSIONS)) else "video_chunk"
            readahead_enabled = str(request.query.get("readahead", "1")).strip().lower() not in {"0", "false", "no"}
            is_background = str(request.query.get("background", "0")).strip().lower() in {"1", "true", "yes"}
            extra_read_kwargs: dict[str, Any] = {}
            if not readahead_enabled:
                extra_read_kwargs["readahead"] = False
            if is_background:
                extra_read_kwargs["realtime_demand"] = False
                extra_read_kwargs["use_health_lease"] = True
            if forward_key:
                extra_read_kwargs["forward_key"] = forward_key

            while remaining > 0:
                if self._is_request_closing(request):
                    break
                data = await self.buffer.read(
                    content_id,
                    offset,
                    min(remaining, 512 * 1024),
                    file_size,
                    file_hash,
                    category=category,
                    **extra_read_kwargs,
                )
                if self._is_request_closing(request):
                    logger.debug("Client disconnected before stream write; aborting remaining stream.")
                    return response
                if not data:
                    break
                try:
                    await response.write(data)
                except (ConnectionError, OSError) as write_exc:
                    logger.debug("Client disconnected during stream write: %s", write_exc)
                    return response
                offset += len(data)
                remaining -= len(data)

            if remaining <= 0 and hasattr(response, "write_eof"):
                try:
                    await response.write_eof()
                except (ConnectionError, OSError) as write_exc:
                    logger.debug("Client disconnected during stream write: %s", write_exc)
                    return response
            return response

        except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError, asyncio.CancelledError):
            return response if prepared else web.Response()
        except Exception as exc:
            logger.error("Streaming error: %s", exc, exc_info=True)
            if prepared:
                if request.transport and not request.transport.is_closing():
                    request.transport.close()
                return response
            return web.Response(status=500)
        finally:
            if current_task is not None:
                active_request_tasks.discard(current_task)
                if registered_content_id is not None:
                    registered_tasks = stream_tasks.get(registered_content_id)
                    if isinstance(registered_tasks, set):
                        registered_tasks.discard(current_task)
                        if not registered_tasks:
                            stream_tasks.pop(registered_content_id, None)

    async def handle_thumb(self, request: web.Request):
        """Serve raw WebP/JPEG thumbnail bytes for map_id with ETag revalidation support."""
        token = request.query.get("token") or ""
        if not hmac.compare_digest(token, self.session_token):
            return web.Response(status=403, text="Forbidden")
        fs = getattr(self, "_file_service", None)
        thumb_mgr = getattr(fs, "thumb_manager", None) if fs else None
        if not thumb_mgr:
            return web.Response(status=503, text="Thumbnail service unavailable")
        try:
            map_id = int(request.match_info["file_id"])
            file_info = await self._get_file_info(map_id)
            if not file_info:
                return web.Response(status=404, text="Thumbnail not found")
            content_id = int(file_info["content_id"])
            raw_bytes = await asyncio.to_thread(thumb_mgr.get_thumbnail_bytes, content_id)
            if not raw_bytes or not self._has_valid_thumb_magic(raw_bytes):
                health_svc = (
                    getattr(fs, "health_service", None)
                    or getattr(getattr(fs, "preview_service", None), "health_service", None)
                    or getattr(getattr(fs, "shared_state", None), "health_service", None)
                )
                if health_svc is not None and callable(getattr(health_svc, "request_reactive_repair", None)):
                    from core_app.migrations import IMAGE_THUMBNAIL_EXTENSIONS, VIDEO_THUMBNAIL_EXTENSIONS

                    ext = os.path.splitext(str(file_info.get("name") or ""))[1].lower()
                    supported = IMAGE_THUMBNAIL_EXTENSIONS | VIDEO_THUMBNAIL_EXTENSIONS | {".pdf"}
                    state_store = getattr(health_svc, "state_store", None)
                    skipped = bool(
                        state_store is not None
                        and callable(getattr(state_store, "is_item_skipped", None))
                        and state_store.is_item_skipped("thumbnail", file_info.get("hash") or "", time.time())
                    )
                    if ext in supported and not skipped:
                        await health_svc.request_reactive_repair(
                            "thumbnail", content_id, reason="http_thumb_miss_or_corrupt", timeout=15.0
                        )
                        raw_bytes = await asyncio.to_thread(thumb_mgr.get_thumbnail_bytes, content_id)
            if not raw_bytes:
                return web.Response(status=404, text="Thumbnail not cached")
            etag = f'"{hashlib.sha256(raw_bytes).hexdigest()[:32]}"'
            headers = {"Cache-Control": "private, no-cache", "ETag": etag, "Access-Control-Allow-Origin": "*"}
            if_none_match = request.headers.get("If-None-Match", "")
            if if_none_match and any(tag.strip() in (etag, "*") for tag in if_none_match.split(",")):
                return web.Response(status=304, headers=headers)
            return web.Response(
                status=200,
                body=raw_bytes,
                headers={"Content-Type": self._detect_image_mime(raw_bytes), **headers},
            )
        except Exception as exc:
            logger.error("HTTP thumbnail error: %s", exc, exc_info=True)
            return web.Response(status=500)

    async def handle_preview_image(self, request: web.Request):
        """Serve raw image preview bytes for map_id directly to WebEngine <img> elements."""
        token = request.query.get("token") or ""
        if not hmac.compare_digest(token, self.session_token):
            return web.Response(status=403, text="Forbidden")
        fs = getattr(self, "_file_service", None)
        preview_svc = getattr(fs, "preview_service", None) if fs else None
        if not preview_svc:
            return web.Response(status=503, text="Preview service unavailable")
        try:
            map_id = int(request.match_info["map_id"])
            img_bytes = await preview_svc.get_preview_bytes(map_id)
            if not img_bytes:
                return web.Response(status=404, text="Preview not found")
            return web.Response(
                status=200,
                body=img_bytes,
                headers={
                    "Content-Type": self._detect_image_mime(img_bytes),
                    "Cache-Control": "private, max-age=3600",
                    "Access-Control-Allow-Origin": "*",
                },
            )
        except Exception as exc:
            logger.error("HTTP image preview error: %s", exc, exc_info=True)
            return web.Response(status=500)

    async def handle_preview_video(self, request: web.Request):
        """Serve Animated WebP video preview bytes for map_id directly to WebEngine grid cards."""
        token = request.query.get("token") or ""
        if not hmac.compare_digest(token, self.session_token):
            return web.Response(status=403, text="Forbidden")
        fs = getattr(self, "_file_service", None)
        preview_svc = getattr(fs, "preview_service", None) if fs else None
        if not preview_svc:
            return web.Response(status=503, text="Preview service unavailable")
        try:
            try:
                map_id = int(request.match_info["map_id"])
            except (TypeError, ValueError):
                return web.Response(status=404, text="Preview not found")
            video_bytes = await preview_svc.get_video_preview_bytes(map_id)
            if not video_bytes:
                return web.Response(status=404, text="Preview not found")
            return web.Response(
                status=200,
                body=video_bytes,
                headers={
                    "Content-Type": self._detect_image_mime(video_bytes),
                    "Cache-Control": "private, max-age=86400",
                    "Access-Control-Allow-Origin": "*",
                },
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error("HTTP video preview error: %s", exc, exc_info=True)
            return web.Response(status=500)
