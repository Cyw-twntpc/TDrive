import asyncio
import contextlib
from collections import OrderedDict
import hashlib
import hmac
import logging
import mimetypes
import os
import secrets
import time
from aiohttp import web
from telethon import errors as telethon_errors
from typing import Any, TYPE_CHECKING

from core_app.infrastructure.database.main_db.repositories.file_repository import AUDIO_EXTENSIONS, FileRepository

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
    _TG_RPC_CONCURRENCY: int = 2
    _TG_AVATAR_TIMEOUT_SEC: float = 15.0
    _TG_THUMB_TIMEOUT_SEC: float = 20.0
    _TG_THUMB_NEG_TTL_SEC: float = 300.0
    _TG_THUMB_NEG_MAX_ENTRIES: int = 512
    _RUNNER_SHUTDOWN_TIMEOUT_SEC: float = 2.0
    _STOP_CLEANUP_TIMEOUT_SEC: float = 5.0

    def __init__(self, stream_buffer: 'StreamBuffer', db_handler: 'DatabaseConnection'):
        self.buffer = stream_buffer
        self.db = db_handler
        self._file_service = None
        self._closing: bool = False
        self._active_request_tasks: set[asyncio.Task] = set()
        self._active_stream_tasks: dict[int, set[asyncio.Task]] = {}
        self.app = web.Application()
        self.app.router.add_get('/stream/{file_id}', self.handle_stream)
        self.app.router.add_get('/thumb/{file_id}', self.handle_thumb)
        self.app.router.add_get('/preview/img/{map_id}', self.handle_preview_image)
        self.app.router.add_get('/preview/video/{map_id}', self.handle_preview_video)
        self.app.router.add_get('/preview/doc/{map_id}', self.handle_preview_document)
        self.app.router.add_options('/preview/doc/{map_id}', self.handle_preview_document_options)
        self.app.router.add_get('/tg_thumb/{chat_id}/{msg_id}', self.handle_tg_thumb)
        self.app.router.add_get('/tg_avatar/{entity_id}', self.handle_tg_avatar)
        self.app.router.add_get('/tg_preview/{chat_id}/{msg_id}', self.handle_tg_preview)
        self.runner: web.AppRunner | None = None
        self.site: web.TCPSite | None = None
        self.port: int | None = None
        self.session_token = secrets.token_urlsafe(16)
        self._file_info_cache: dict[int, tuple[float, object]] = {}
        self._doc_bytes_cache: OrderedDict[tuple[int, bool], tuple[float, bytes]] = OrderedDict()
        self._doc_bytes_cache_bytes = 0
        self._DOC_CACHE_MAX_ENTRIES = 4
        self._DOC_CACHE_MAX_BYTES = 64 * 1024 * 1024
        self._DOC_CACHE_TTL_SEC = 60.0
        self._tg_rpc_sem = asyncio.Semaphore(self._TG_RPC_CONCURRENCY)
        self._tg_thumb_cache: OrderedDict[tuple[int, int, bool], tuple[float, bytes]] = OrderedDict()
        self._tg_thumb_neg_cache: OrderedDict[tuple[int, int, bool], float] = OrderedDict()
        self._tg_avatar_inflight: dict[int, asyncio.Future] = {}
        self._tg_thumb_inflight: dict[tuple[int, int, bool], asyncio.Future] = {}
        self._tg_thumb_cache_bytes = 0
        self._TG_THUMB_MAX_ENTRIES = 256
        self._TG_THUMB_MAX_BYTES = 32 * 1024 * 1024
        self._TG_THUMB_TTL_SEC = 600.0
        self._tg_avatar_cache: OrderedDict[int, tuple[float, bytes | None]] = OrderedDict()
        self._tg_avatar_cache_bytes = 0
        self._TG_AVATAR_MAX_ENTRIES = 256
        self._TG_AVATAR_MAX_BYTES = 16 * 1024 * 1024
        self._TG_AVATAR_TTL_SEC = 900.0
        self._TG_AVATAR_NEG_TTL_SEC = 300.0

    def cache_doc_bytes(self, map_id: int, full: bool, data: bytes) -> None:
        """Store PDF bytes in short-lived RAM LRU cache to serve rapid PDF.js Range requests."""
        if not data or len(data) > self._DOC_CACHE_MAX_BYTES:
            return
        key = (int(map_id), bool(full))
        existing = self._doc_bytes_cache.pop(key, None)
        if existing is not None:
            self._doc_bytes_cache_bytes -= len(existing[1])
        while self._doc_bytes_cache and (
            len(self._doc_bytes_cache) >= self._DOC_CACHE_MAX_ENTRIES
            or self._doc_bytes_cache_bytes + len(data) > self._DOC_CACHE_MAX_BYTES
        ):
            _old_key, (_ts, old_data) = self._doc_bytes_cache.popitem(last=False)
            self._doc_bytes_cache_bytes -= len(old_data)
        self._doc_bytes_cache[key] = (time.monotonic(), data)
        self._doc_bytes_cache_bytes += len(data)

    def _get_cached_doc_bytes(self, map_id: int, full: bool) -> bytes | None:
        """Return unexpired cached PDF bytes for Range serving and refresh LRU order."""
        key = (int(map_id), bool(full))
        entry = self._doc_bytes_cache.get(key)
        if entry is None:
            return None
        ts, data = entry
        if (time.monotonic() - ts) > self._DOC_CACHE_TTL_SEC:
            self._doc_bytes_cache.pop(key, None)
            self._doc_bytes_cache_bytes = max(0, self._doc_bytes_cache_bytes - len(data))
            return None
        self._doc_bytes_cache.move_to_end(key)
        return data

    def invalidate_doc_cache(self, map_id: int | None = None) -> None:
        """Evict cached document bytes for a specific map_id or clear the entire cache."""
        if map_id is None:
            self._doc_bytes_cache.clear()
            self._doc_bytes_cache_bytes = 0
            return
        target_id = int(map_id)
        for key in [k for k in self._doc_bytes_cache if k[0] == target_id]:
            _ts, old_data = self._doc_bytes_cache.pop(key)
            self._doc_bytes_cache_bytes = max(0, self._doc_bytes_cache_bytes - len(old_data))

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

    async def start(self):
        self._closing = False
        runner = web.AppRunner(self.app, shutdown_timeout=self._RUNNER_SHUTDOWN_TIMEOUT_SEC)
        self.runner = runner
        await runner.setup()
        site = web.TCPSite(runner, '127.0.0.1', 0)
        self.site = site
        await site.start()

        server = site._server
        sockets = getattr(server, "sockets", None) if server else None
        if sockets:
            self.port = sockets[0].getsockname()[1]
            logger.info(f"Streaming Proxy started on http://127.0.0.1:{self.port}")
        else:
            logger.error("Failed to retrieve bound port for Streaming Proxy.")

    @staticmethod
    def _consume_future_exception(future: asyncio.Future) -> None:
        """Done-callback preventing 'Future exception was never retrieved' warnings."""
        if future.cancelled():
            return
        try:
            future.exception()
        except Exception:
            pass

    def _get_active_request_tasks(self) -> set:
        """Return the active request task registry, lazy-initializing for __new__ stubs."""
        tasks = getattr(self, "_active_request_tasks", None)
        if not isinstance(tasks, set):
            tasks = set()
            self._active_request_tasks = tasks
        return tasks

    def _get_tg_rpc_sem(self) -> asyncio.Semaphore:
        """Return the Telegram RPC concurrency semaphore, creating it lazily for stubs."""
        sem = getattr(self, "_tg_rpc_sem", None)
        if sem is None:
            sem = asyncio.Semaphore(self._TG_RPC_CONCURRENCY)
            self._tg_rpc_sem = sem
        return sem

    def _get_tg_avatar_inflight(self) -> dict:
        inflight = getattr(self, "_tg_avatar_inflight", None)
        if not isinstance(inflight, dict):
            inflight = {}
            self._tg_avatar_inflight = inflight
        return inflight

    def _get_tg_thumb_inflight(self) -> dict:
        inflight = getattr(self, "_tg_thumb_inflight", None)
        if not isinstance(inflight, dict):
            inflight = {}
            self._tg_thumb_inflight = inflight
        return inflight

    @staticmethod
    def _is_request_closing(request: web.Request) -> bool:
        """Return True only when a live HTTP transport explicitly reports it is closing."""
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
        """Cancel active /stream handler tasks for one content_id (or all when None)."""
        stream_tasks = getattr(self, "_active_stream_tasks", None)
        if not isinstance(stream_tasks, dict):
            return 0
        if content_id is None:
            keys = list(stream_tasks.keys())
        else:
            target_id = int(content_id)
            keys = [target_id] if target_id in stream_tasks else []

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

        for inflight_attr in ("_tg_avatar_inflight", "_tg_thumb_inflight"):
            inflight = getattr(self, inflight_attr, None)
            if isinstance(inflight, dict):
                for fut in list(inflight.values()):
                    if fut is not None and not fut.done():
                        fut.cancel()
                inflight.clear()

        neg_cache = getattr(self, "_tg_thumb_neg_cache", None)
        if neg_cache is not None:
            neg_cache.clear()

        self.invalidate_doc_cache()
        self.invalidate_file_info()
        self._tg_thumb_cache.clear()
        self._tg_thumb_cache_bytes = 0
        self._tg_avatar_cache.clear()
        self._tg_avatar_cache_bytes = 0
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
                logger.warning(
                    "Timed out waiting %.1fs for Streaming Proxy cleanup.",
                    self._STOP_CLEANUP_TIMEOUT_SEC,
                )

    def get_stream_url(self, file_id: int) -> str:
        if not self.port:
            return ""
        return f"http://127.0.0.1:{self.port}/stream/{file_id}?token={self.session_token}"

    def get_thumb_url(self, map_id: int) -> str:
        if not self.port:
            return ""
        return f"http://127.0.0.1:{self.port}/thumb/{map_id}?token={self.session_token}"

    def get_image_preview_url(self, map_id: int) -> str:
        if not self.port:
            return ""
        return f"http://127.0.0.1:{self.port}/preview/img/{map_id}?token={self.session_token}"

    def get_video_preview_url(self, map_id: int) -> str:
        """Build a session-token-gated URL serving the Animated WebP preview strip."""
        if not self.port:
            return ""
        return f"http://127.0.0.1:{self.port}/preview/video/{map_id}?token={self.session_token}"

    def get_doc_preview_url(self, map_id: int, full: bool = False) -> str:
        if not self.port:
            return ""
        flag = 1 if full else 0
        return f"http://127.0.0.1:{self.port}/preview/doc/{map_id}?full={flag}&token={self.session_token}"

    def get_tg_thumb_url(self, chat_id: int, msg_id: int, full: bool = False) -> str:
        """Build a session-token-gated localhost URL for Telegram resource thumbnails."""
        if not self.port:
            return ""
        url = f"http://127.0.0.1:{self.port}/tg_thumb/{int(chat_id)}/{int(msg_id)}?token={self.session_token}"
        if full:
            url += "&full=1"
        return url

    def get_tg_avatar_url(self, entity_id: int) -> str:
        """Build a session-token-gated localhost URL for cached Telegram entity avatars."""
        if not self.port:
            return ""
        return f"http://127.0.0.1:{self.port}/tg_avatar/{int(entity_id)}?token={self.session_token}"

    def get_tg_preview_url(self, chat_id: int, msg_id: int) -> str:
        """Build a session-token-gated localhost URL for zero-ingest Telegram Range streaming."""
        if not self.port:
            return ""
        return f"http://127.0.0.1:{self.port}/tg_preview/{int(chat_id)}/{int(msg_id)}?token={self.session_token}"

    def get_server_info(self) -> dict:
        if not self.port:
            return {"port": None, "token": None, "base_url": ""}
        return {
            "port": self.port,
            "token": self.session_token,
            "base_url": f"http://127.0.0.1:{self.port}",
        }

    @staticmethod
    def _resolve_mime_type(file_name: str | None) -> str:
        """Resolve explicit audio/video MIME type or standard OS guess for the streamed filename."""
        ext = os.path.splitext(file_name or '')[1].lower()
        mime_type = AUDIO_MIME_TYPES.get(ext) or VIDEO_MIME_TYPES.get(ext)
        if not mime_type:
            # Preserve existing runtime behavior if file_name is None.
            mime_type, _ = mimetypes.guess_type(file_name)  # type: ignore[arg-type]
        return mime_type or 'application/octet-stream'

    @staticmethod
    def _parse_range_header(range_header: str | None, file_size: int) -> tuple[int, int, bool]:
        """Parse an HTTP Range header into (start_byte, end_byte, invalid_range)."""
        start_byte = 0
        end_byte = file_size - 1
        invalid_range = False

        if range_header:
            try:
                unit, ranges = range_header.split('=', 1)
                if unit.strip().lower() == 'bytes':
                    if '-' not in ranges:
                        invalid_range = True
                    else:
                        r_start, r_end = ranges.split('-', 1)
                        r_start = r_start.strip()
                        r_end = r_end.strip()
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
            except ValueError as e:
                logger.debug(f"Invalid HTTP Range header '{range_header}': {e}")
                if range_header.strip().lower().startswith('bytes='):
                    invalid_range = True

        return start_byte, end_byte, invalid_range

    async def handle_stream(self, request: web.Request):
        """Serve HTTP 200/206 byte-range media streams backed by encrypted StreamBuffer chunks."""
        token = request.query.get('token') or ''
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
            map_id = int(request.match_info['file_id'])
            file_info = await self._get_file_info(map_id)
            if not file_info:
                return web.Response(status=404, text="File not found")

            content_id = file_info['content_id']
            if current_task is not None:
                registered_content_id = int(content_id)
                stream_tasks.setdefault(registered_content_id, set()).add(current_task)
            file_size = int(file_info['size'])
            file_hash = file_info['hash']
            file_name = file_info['name']
            forward_key = file_info.get('forward_key')
            mime_type = self._resolve_mime_type(file_name)
            range_header = request.headers.get('Range')

            if file_size <= 0:
                if range_header:
                    return web.Response(status=416, headers={'Content-Range': 'bytes */0'}, text='Range Not Satisfiable')
                return web.Response(
                    status=200,
                    headers={'Content-Type': mime_type, 'Accept-Ranges': 'bytes', 'Content-Length': '0'},
                    body=b'',
                )

            start_byte, end_byte, invalid_range = self._parse_range_header(range_header, file_size)
            if invalid_range:
                return web.Response(status=416, headers={'Content-Range': f'bytes */{file_size}'}, text='Range Not Satisfiable')

            chunk_length = end_byte - start_byte + 1
            headers = {'Content-Type': mime_type, 'Accept-Ranges': 'bytes', 'Content-Length': str(chunk_length)}
            status_code = 200
            if range_header:
                status_code = 206
                headers['Content-Range'] = f'bytes {start_byte}-{end_byte}/{file_size}'

            if request.method == "HEAD":
                return web.Response(status=status_code, headers=headers)

            response = web.StreamResponse(status=status_code, headers=headers)
            await response.prepare(request)
            prepared = True

            offset = start_byte
            remaining = chunk_length
            category = "audio_chunk" if (file_name and file_name.lower().endswith(AUDIO_EXTENSIONS)) else "video_chunk"
            readahead_enabled = str(request.query.get("readahead", "1")).strip().lower() not in {"0", "false", "no"}
            is_background = str(request.query.get("background", "0")).strip().lower() in {"1", "true", "yes"}
            extra_read_kwargs: dict[str, Any] = {}
            if not readahead_enabled:
                extra_read_kwargs["readahead"] = False
            if is_background:
                extra_read_kwargs["realtime_demand"] = False
                extra_read_kwargs["use_health_lease"] = True

            while remaining > 0:
                if self._is_request_closing(request):
                    break
                if forward_key:
                    data = await self.buffer.read(
                        content_id,
                        offset,
                        min(remaining, 512 * 1024),
                        file_size,
                        file_hash,
                        category=category,
                        forward_key=forward_key,
                        **extra_read_kwargs,
                    )
                else:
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
        except Exception as e:
            logger.error(f"Streaming error: {e}", exc_info=True)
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

    async def _get_file_info(self, map_id: int):
        cache = getattr(self, '_file_info_cache', None)
        now = time.monotonic()
        if isinstance(cache, dict):
            entry = cache.get(map_id)
            if entry is not None and (now - entry[0]) < 5.0:
                return entry[1]

        loop = asyncio.get_running_loop()
        info = await loop.run_in_executor(
            None,
            lambda: FileRepository(self.db).get_active_stream_file_info(map_id),
        )
        if isinstance(cache, dict) and info is not None:
            if len(cache) >= 128:
                oldest_key = min(cache, key=lambda k: cache[k][0])
                cache.pop(oldest_key, None)
            cache[map_id] = (now, info)
        return info

    @staticmethod
    def _has_valid_thumb_magic(raw_bytes: bytes | None) -> bool:
        """Quick magic check for cached JPEG/WebP/PNG thumbnail payloads."""
        if not raw_bytes:
            return False
        if raw_bytes.startswith(b"\xff\xd8\xff") or raw_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
            return True
        return len(raw_bytes) >= 12 and raw_bytes[:4] == b"RIFF" and raw_bytes[8:12] == b"WEBP"

    async def handle_thumb(self, request: web.Request):
        """Serve raw WebP/JPEG thumbnail bytes for map_id with ETag revalidation support."""
        token = request.query.get('token') or ''
        if not hmac.compare_digest(token, self.session_token):
            return web.Response(status=403, text="Forbidden")
        fs = getattr(self, '_file_service', None)
        thumb_mgr = getattr(fs, 'thumb_manager', None) if fs else None
        if not thumb_mgr:
            return web.Response(status=503, text="Thumbnail service unavailable")
        try:
            map_id = int(request.match_info['file_id'])
            file_info = await self._get_file_info(map_id)
            if not file_info:
                return web.Response(status=404, text="Thumbnail not found")
            content_id = int(file_info['content_id'])
            raw_bytes = await asyncio.to_thread(thumb_mgr.get_thumbnail_bytes, content_id)
            if not raw_bytes or not self._has_valid_thumb_magic(raw_bytes):
                health_svc = (
                    getattr(fs, 'health_service', None)
                    or getattr(getattr(fs, 'preview_service', None), 'health_service', None)
                    or getattr(getattr(fs, 'shared_state', None), 'health_service', None)
                )
                if health_svc is not None and callable(getattr(health_svc, 'request_reactive_repair', None)):
                    from core_app.migrations import IMAGE_THUMBNAIL_EXTENSIONS, VIDEO_THUMBNAIL_EXTENSIONS

                    ext = os.path.splitext(str(file_info.get('name') or ''))[1].lower()
                    supported = IMAGE_THUMBNAIL_EXTENSIONS | VIDEO_THUMBNAIL_EXTENSIONS | {'.pdf'}
                    state_store = getattr(health_svc, 'state_store', None)
                    skipped = bool(
                        state_store is not None
                        and callable(getattr(state_store, 'is_item_skipped', None))
                        and state_store.is_item_skipped("thumbnail", file_info.get('hash') or '', time.time())
                    )
                    if ext in supported and not skipped:
                        await health_svc.request_reactive_repair(
                            "thumbnail",
                            content_id,
                            reason="http_thumb_miss_or_corrupt",
                            timeout=15.0,
                        )
                        raw_bytes = await asyncio.to_thread(thumb_mgr.get_thumbnail_bytes, content_id)
            if not raw_bytes:
                return web.Response(status=404, text="Thumbnail not cached")
            etag = f'"{hashlib.sha256(raw_bytes).hexdigest()[:32]}"'
            headers = {
                'Cache-Control': 'private, no-cache',
                'ETag': etag,
                'Access-Control-Allow-Origin': '*',
            }
            if_none_match = request.headers.get('If-None-Match', '')
            if if_none_match and any(tag.strip() in (etag, '*') for tag in if_none_match.split(',')):
                return web.Response(status=304, headers=headers)
            return web.Response(
                status=200,
                body=raw_bytes,
                headers={'Content-Type': self._detect_image_mime(raw_bytes), **headers},
            )
        except Exception as e:
            logger.error(f"HTTP thumbnail error: {e}", exc_info=True)
            return web.Response(status=500)

    @staticmethod
    def _detect_image_mime(data: bytes) -> str:
        """Detect image Content-Type from magic bytes, defaulting to image/jpeg."""
        if data.startswith(b"\x89PNG\r\n\x1a\n"):
            return "image/png"
        if data.startswith((b"GIF87a", b"GIF89a")):
            return "image/gif"
        if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            return "image/webp"
        if data.startswith(b"BM"):
            return "image/bmp"
        return "image/jpeg"

    async def handle_preview_image(self, request: web.Request):
        """Serve raw image preview bytes for map_id directly to WebEngine <img> elements."""
        token = request.query.get('token') or ''
        if not hmac.compare_digest(token, self.session_token):
            return web.Response(status=403, text="Forbidden")
        fs = getattr(self, '_file_service', None)
        preview_svc = getattr(fs, 'preview_service', None) if fs else None
        if not preview_svc:
            return web.Response(status=503, text="Preview service unavailable")
        try:
            map_id = int(request.match_info['map_id'])
            img_bytes = await preview_svc.get_preview_bytes(map_id)
            if not img_bytes:
                return web.Response(status=404, text="Preview not found")
            mime_type = self._detect_image_mime(img_bytes)
            return web.Response(
                status=200,
                body=img_bytes,
                headers={
                    'Content-Type': mime_type,
                    'Cache-Control': 'private, max-age=3600',
                    'Access-Control-Allow-Origin': '*',
                },
            )
        except Exception as e:
            logger.error(f"HTTP image preview error: {e}", exc_info=True)
            return web.Response(status=500)

    async def handle_preview_video(self, request: web.Request):
        """Serve Animated WebP video preview bytes for map_id directly to WebEngine grid cards."""
        token = request.query.get('token') or ''
        if not hmac.compare_digest(token, self.session_token):
            return web.Response(status=403, text="Forbidden")
        fs = getattr(self, '_file_service', None)
        preview_svc = getattr(fs, 'preview_service', None) if fs else None
        if not preview_svc:
            return web.Response(status=503, text="Preview service unavailable")
        try:
            try:
                map_id = int(request.match_info['map_id'])
            except (TypeError, ValueError):
                return web.Response(status=404, text="Preview not found")
            video_bytes = await preview_svc.get_video_preview_bytes(map_id)
            if not video_bytes:
                return web.Response(status=404, text="Preview not found")
            return web.Response(
                status=200,
                body=video_bytes,
                headers={
                    'Content-Type': self._detect_image_mime(video_bytes),
                    'Cache-Control': 'private, max-age=86400',
                    'Access-Control-Allow-Origin': '*',
                },
            )
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"HTTP video preview error: {e}", exc_info=True)
            return web.Response(status=500)

    async def handle_preview_document_options(self, request: web.Request):
        """Respond to CORS preflight requests emitted by PDF.js when sending Range headers."""
        del request
        return web.Response(
            status=204,
            headers={
                'Access-Control-Allow-Origin': '*',
                'Access-Control-Allow-Methods': 'GET, OPTIONS',
                'Access-Control-Allow-Headers': 'Range',
                'Access-Control-Max-Age': '600',
            },
        )

    async def handle_preview_document(self, request: web.Request):
        """Serve raw PDF preview/full document bytes with HTTP Range support for PDF.js."""
        token = request.query.get('token') or ''
        if not hmac.compare_digest(token, self.session_token):
            return web.Response(status=403, text="Forbidden")
        fs = getattr(self, '_file_service', None)
        if not fs:
            return web.Response(status=503, text="Document service unavailable")
        try:
            map_id = int(request.match_info['map_id'])
            full = request.query.get('full') == '1'
            pdf_bytes = self._get_cached_doc_bytes(map_id, full)
            if pdf_bytes is None:
                from core_app.application.preview.document.viewer import DocumentPreviewer
                pdf_bytes, actual_full, _fname = await DocumentPreviewer.get_preview_bytes(map_id, fs, full=full)
                self.cache_doc_bytes(map_id, full, pdf_bytes)
                if actual_full and not full:
                    self.cache_doc_bytes(map_id, True, pdf_bytes)
            total = len(pdf_bytes)
            range_header = request.headers.get('Range')
            cors_headers = {
                'Access-Control-Allow-Origin': '*',
                'Access-Control-Allow-Methods': 'GET, OPTIONS',
                'Access-Control-Allow-Headers': 'Range',
                'Access-Control-Expose-Headers': 'Content-Range, Content-Length, Accept-Ranges',
                'Cache-Control': 'private, max-age=3600',
                'Accept-Ranges': 'bytes',
                'Content-Type': 'application/pdf',
            }
            if range_header and total > 0:
                start_byte, end_byte, invalid = self._parse_range_header(range_header, total)
                if invalid:
                    return web.Response(status=416, headers={'Content-Range': f'bytes */{total}', **cors_headers})
                body = pdf_bytes[start_byte:end_byte + 1]
                return web.Response(
                    status=206,
                    body=body,
                    headers={
                        **cors_headers,
                        'Content-Range': f'bytes {start_byte}-{end_byte}/{total}',
                        'Content-Length': str(len(body)),
                    },
                )
            return web.Response(
                status=200,
                body=pdf_bytes,
                headers={**cors_headers, 'Content-Length': str(total)},
            )
        except Exception as e:
            logger.error(f"HTTP document preview error: {e}", exc_info=True)
            return web.Response(status=500)

    def _get_cached_tg_thumb(self, chat_id: int, msg_id: int, full: bool = False) -> bytes | None:
        key = (int(chat_id), int(msg_id), bool(full))
        entry = self._tg_thumb_cache.get(key)
        if entry is None:
            return None
        ts, data = entry
        if (time.monotonic() - ts) > self._TG_THUMB_TTL_SEC:
            self._tg_thumb_cache.pop(key, None)
            self._tg_thumb_cache_bytes = max(0, self._tg_thumb_cache_bytes - len(data))
            return None
        self._tg_thumb_cache.move_to_end(key)
        return data

    def _put_cached_tg_thumb(
        self, chat_id: int, msg_id: int, data: bytes, full: bool = False
    ) -> None:
        if not data or len(data) > self._TG_THUMB_MAX_BYTES:
            return
        key = (int(chat_id), int(msg_id), bool(full))
        neg_cache = getattr(self, "_tg_thumb_neg_cache", None)
        if isinstance(neg_cache, dict):
            neg_cache.pop(key, None)
        existing = self._tg_thumb_cache.pop(key, None)
        if existing is not None:
            self._tg_thumb_cache_bytes -= len(existing[1])
        while self._tg_thumb_cache and (
            len(self._tg_thumb_cache) >= self._TG_THUMB_MAX_ENTRIES
            or self._tg_thumb_cache_bytes + len(data) > self._TG_THUMB_MAX_BYTES
        ):
            _old_key, (_ts, old_data) = self._tg_thumb_cache.popitem(last=False)
            self._tg_thumb_cache_bytes -= len(old_data)
        self._tg_thumb_cache[key] = (time.monotonic(), data)
        self._tg_thumb_cache_bytes += len(data)

    def _get_tg_thumb_neg_cache(self) -> OrderedDict:
        """Return the negative thumbnail lookup cache, lazy-initializing for __new__ stubs."""
        cache = getattr(self, "_tg_thumb_neg_cache", None)
        if not isinstance(cache, OrderedDict):
            cache = OrderedDict()
            self._tg_thumb_neg_cache = cache
        return cache

    def _is_tg_thumb_neg_cached(self, chat_id: int, msg_id: int, full: bool = False) -> bool:
        """Return True if this thumbnail lookup recently failed with an authoritative negative result."""
        cache = self._get_tg_thumb_neg_cache()
        key = (int(chat_id), int(msg_id), bool(full))
        ts = cache.get(key)
        if ts is None:
            return False
        if (time.monotonic() - ts) > self._TG_THUMB_NEG_TTL_SEC:
            cache.pop(key, None)
            return False
        cache.move_to_end(key)
        return True

    def _put_tg_thumb_neg_cache(self, chat_id: int, msg_id: int, full: bool = False) -> None:
        """Record a negative thumbnail lookup result with bounded TTL/LRU eviction."""
        cache = self._get_tg_thumb_neg_cache()
        key = (int(chat_id), int(msg_id), bool(full))
        cache[key] = time.monotonic()
        cache.move_to_end(key)
        max_entries = int(self._TG_THUMB_NEG_MAX_ENTRIES)
        while len(cache) > max_entries:
            cache.popitem(last=False)

    def _build_tg_thumb_response(self, status: int, body: bytes | None):
        """Build a localhost HTTP response from a deduplicated Telegram thumbnail lookup result."""
        if status == 200 and body:
            return web.Response(
                status=200,
                body=body,
                headers={
                    'Content-Type': self._detect_image_mime(body),
                    'Cache-Control': 'private, max-age=3600',
                    'Access-Control-Allow-Origin': '*',
                },
            )
        if status == 404:
            return web.Response(status=404, text="Thumbnail unavailable")
        if status == 499:
            return web.Response(status=499, text="Client closed request")
        if status == 504:
            return web.Response(status=504, text="Upstream timeout")
        return web.Response(status=int(status))

    def _build_tg_avatar_response(self, status: int, body: bytes | None):
        """Build a localhost HTTP response from a deduplicated Telegram avatar lookup result."""
        if status == 200 and body:
            return web.Response(
                status=200,
                body=body,
                headers={
                    'Content-Type': self._detect_image_mime(body),
                    'Cache-Control': 'private, max-age=3600',
                    'Access-Control-Allow-Origin': '*',
                },
            )
        if status == 404:
            return web.Response(status=404, text="Avatar unavailable")
        if status == 499:
            return web.Response(status=499, text="Client closed request")
        if status == 504:
            return web.Response(status=504, text="Upstream timeout")
        return web.Response(status=int(status))

    def _resolve_active_tg_client(self):
        shared_state = getattr(self.buffer, "shared_state", None)
        client = getattr(shared_state, "client", None) if shared_state else None
        if client and getattr(client, "is_connected", lambda: False)():
            return client
        return None

    def _realtime_demand(self, reason: str):
        """Return a realtime demand throttling context from the buffer's shared_state when wired."""
        ctrl = getattr(getattr(self.buffer, "shared_state", None), "realtime_demand_controller", None)
        if ctrl is not None and callable(getattr(ctrl, "demand", None)):
            return ctrl.demand(reason)
        return contextlib.nullcontext()

    async def handle_tg_thumb(self, request: web.Request):
        """Serve Telegram message thumbnail bytes over localhost HTTP for #page-telegram."""
        token = request.query.get('token') or ''
        if not hmac.compare_digest(token, self.session_token):
            return web.Response(status=403, text="Forbidden")
        if getattr(self, "_closing", False):
            return web.Response(status=503, text="Proxy shutting down")

        client = self._resolve_active_tg_client()
        if client is None:
            return web.Response(status=503, text="Telegram client unavailable")

        try:
            chat_id = int(request.match_info['chat_id'])
            msg_id = int(request.match_info['msg_id'])
        except (TypeError, ValueError):
            return web.Response(status=400, text="Invalid chat or message ID")
        full = request.query.get('full') == '1'

        cached = self._get_cached_tg_thumb(chat_id, msg_id, full=full)
        if cached is not None:
            return web.Response(
                status=200,
                body=cached,
                headers={
                    'Content-Type': self._detect_image_mime(cached),
                    'Cache-Control': 'private, max-age=3600',
                    'Access-Control-Allow-Origin': '*',
                },
            )

        if self._is_tg_thumb_neg_cached(chat_id, msg_id, full=full):
            return web.Response(status=404, text="Thumbnail unavailable")

        active_tasks = self._get_active_request_tasks()
        current_task = asyncio.current_task()
        if current_task is not None:
            active_tasks.add(current_task)

        try:
            if self._is_request_closing(request):
                return web.Response(status=499, text="Client closed request")

            inflight = self._get_tg_thumb_inflight()
            key = (int(chat_id), int(msg_id), bool(full))
            existing = inflight.get(key)
            if existing is not None and not existing.done():
                try:
                    result = await asyncio.shield(existing)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.debug("Telegram thumbnail shared lookup failed (%s/%s): %s", chat_id, msg_id, exc)
                    return web.Response(status=500)
                return self._build_tg_thumb_response(*result)

            loop = asyncio.get_running_loop()
            fut = loop.create_future()
            fut.add_done_callback(self._consume_future_exception)
            inflight[key] = fut
            try:
                if self._is_request_closing(request):
                    fut.set_result((499, None))
                    return web.Response(status=499, text="Client closed request")

                async with self._get_tg_rpc_sem():
                    if self._is_request_closing(request):
                        fut.set_result((499, None))
                        return web.Response(status=499, text="Client closed request")
                    if self._is_tg_thumb_neg_cached(chat_id, msg_id, full=full):
                        fut.set_result((404, None))
                        return web.Response(status=404, text="Thumbnail unavailable")

                    try:
                        async def _fetch_thumb():
                            msgs = await client.get_messages(chat_id, ids=msg_id)
                            msg = msgs[0] if isinstance(msgs, (list, tuple)) and msgs else msgs
                            if not msg:
                                return None, None
                            if full:
                                thumb = await client.download_media(msg, file=bytes)
                            else:
                                thumb = await client.download_media(msg, thumb=-1, file=bytes)
                                if not thumb and getattr(msg, "photo", None):
                                    thumb = await client.download_media(msg, file=bytes)
                            return msg, thumb

                        async with self._realtime_demand("tg_thumb"):
                            msg, thumb_bytes = await asyncio.wait_for(
                                _fetch_thumb(), timeout=self._TG_THUMB_TIMEOUT_SEC
                            )
                    except asyncio.TimeoutError:
                        logger.warning(
                            "Telegram thumbnail request timed out after %.1fs (chat_id=%s, msg_id=%s, full=%s).",
                            self._TG_THUMB_TIMEOUT_SEC,
                            chat_id,
                            msg_id,
                            full,
                        )
                        fut.set_result((504, None))
                        return web.Response(status=504, text="Upstream timeout")
                    except asyncio.CancelledError:
                        raise
                    except (ValueError, telethon_errors.RPCError) as exc:
                        logger.debug("Telegram thumbnail unavailable (%s/%s): %s", chat_id, msg_id, exc)
                        self._put_tg_thumb_neg_cache(chat_id, msg_id, full=full)
                        fut.set_result((404, None))
                        return web.Response(status=404, text="Thumbnail unavailable")
                    except Exception as e:
                        logger.error(f"Telegram thumbnail error ({chat_id}/{msg_id}): {e}", exc_info=True)
                        fut.set_result((500, None))
                        return web.Response(status=500)

                    if not msg:
                        self._put_tg_thumb_neg_cache(chat_id, msg_id, full=full)
                        fut.set_result((404, None))
                        return web.Response(status=404, text="Message not found")
                    if not thumb_bytes:
                        self._put_tg_thumb_neg_cache(chat_id, msg_id, full=full)
                        fut.set_result((404, None))
                        return web.Response(status=404, text="Thumbnail unavailable")
                    raw = bytes(thumb_bytes)
                    self._put_cached_tg_thumb(chat_id, msg_id, raw, full=full)
                    fut.set_result((200, raw))
                    return self._build_tg_thumb_response(200, raw)
            finally:
                if not fut.done():
                    fut.cancel()
                if inflight.get(key) is fut:
                    inflight.pop(key, None)
        except asyncio.CancelledError:
            raise
        finally:
            if current_task is not None:
                active_tasks.discard(current_task)

    def _get_cached_tg_avatar(self, entity_id: int) -> tuple[bool, bytes | None]:
        key = int(entity_id)
        entry = self._tg_avatar_cache.get(key)
        if entry is None:
            return False, None
        ts, data = entry
        ttl = self._TG_AVATAR_NEG_TTL_SEC if data is None else self._TG_AVATAR_TTL_SEC
        if (time.monotonic() - ts) > ttl:
            self._tg_avatar_cache.pop(key, None)
            if data is not None:
                self._tg_avatar_cache_bytes = max(0, self._tg_avatar_cache_bytes - len(data))
            return False, None
        self._tg_avatar_cache.move_to_end(key)
        return True, data

    def _put_cached_tg_avatar(self, entity_id: int, data: bytes | None) -> None:
        key = int(entity_id)
        if data is not None:
            data = bytes(data)
            if not data or len(data) > self._TG_AVATAR_MAX_BYTES:
                return
        existing = self._tg_avatar_cache.pop(key, None)
        if existing is not None and existing[1] is not None:
            self._tg_avatar_cache_bytes = max(0, self._tg_avatar_cache_bytes - len(existing[1]))
        new_size = len(data) if data is not None else 0
        while self._tg_avatar_cache and (
            len(self._tg_avatar_cache) >= self._TG_AVATAR_MAX_ENTRIES
            or self._tg_avatar_cache_bytes + new_size > self._TG_AVATAR_MAX_BYTES
        ):
            _old_key, (_ts, old_data) = self._tg_avatar_cache.popitem(last=False)
            if old_data is not None:
                self._tg_avatar_cache_bytes = max(0, self._tg_avatar_cache_bytes - len(old_data))
        self._tg_avatar_cache[key] = (time.monotonic(), data)
        if data is not None:
            self._tg_avatar_cache_bytes += len(data)

    async def handle_tg_avatar(self, request: web.Request):
        """Serve cached Telegram entity avatar bytes over localhost HTTP for #page-telegram."""
        token = request.query.get('token') or ''
        if not hmac.compare_digest(token, self.session_token):
            return web.Response(status=403, text="Forbidden")
        if getattr(self, "_closing", False):
            return web.Response(status=503, text="Proxy shutting down")

        client = self._resolve_active_tg_client()
        if client is None:
            return web.Response(status=503, text="Telegram client unavailable")

        try:
            entity_id = int(request.match_info['entity_id'])
        except (TypeError, ValueError):
            return web.Response(status=400, text="Invalid entity ID")

        hit, cached = self._get_cached_tg_avatar(entity_id)
        if hit:
            if not cached:
                return web.Response(status=404, text="Avatar unavailable")
            return web.Response(
                status=200,
                body=cached,
                headers={
                    'Content-Type': self._detect_image_mime(cached),
                    'Cache-Control': 'private, max-age=3600',
                    'Access-Control-Allow-Origin': '*',
                },
            )

        active_tasks = self._get_active_request_tasks()
        current_task = asyncio.current_task()
        if current_task is not None:
            active_tasks.add(current_task)

        try:
            if self._is_request_closing(request):
                return web.Response(status=499, text="Client closed request")

            inflight = self._get_tg_avatar_inflight()
            key = int(entity_id)
            existing = inflight.get(key)
            if existing is not None and not existing.done():
                try:
                    result = await asyncio.shield(existing)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.debug("Telegram avatar shared lookup failed (%s): %s", entity_id, exc)
                    return web.Response(status=500)
                return self._build_tg_avatar_response(*result)

            loop = asyncio.get_running_loop()
            fut = loop.create_future()
            fut.add_done_callback(self._consume_future_exception)
            inflight[key] = fut
            try:
                if self._is_request_closing(request):
                    fut.set_result((499, None))
                    return web.Response(status=499, text="Client closed request")

                async with self._get_tg_rpc_sem():
                    if self._is_request_closing(request):
                        fut.set_result((499, None))
                        return web.Response(status=499, text="Client closed request")

                    hit_after_wait, cached_after_wait = self._get_cached_tg_avatar(entity_id)
                    if hit_after_wait:
                        if cached_after_wait:
                            fut.set_result((200, cached_after_wait))
                            return self._build_tg_avatar_response(200, cached_after_wait)
                        fut.set_result((404, None))
                        return web.Response(status=404, text="Avatar unavailable")

                    try:
                        async with self._realtime_demand("tg_avatar"):
                            raw = await asyncio.wait_for(
                                client.download_profile_photo(entity_id, file=bytes, download_big=False),
                                timeout=self._TG_AVATAR_TIMEOUT_SEC,
                            )
                    except asyncio.TimeoutError:
                        logger.warning(
                            "Telegram avatar request timed out after %.1fs (entity_id=%s).",
                            self._TG_AVATAR_TIMEOUT_SEC,
                            entity_id,
                        )
                        fut.set_result((504, None))
                        return web.Response(status=504, text="Upstream timeout")
                    except asyncio.CancelledError:
                        raise
                    except (ValueError, telethon_errors.RPCError) as exc:
                        logger.debug("Telegram avatar unavailable (%s): %s", entity_id, exc)
                        self._put_cached_tg_avatar(entity_id, None)
                        fut.set_result((404, None))
                        return web.Response(status=404, text="Avatar unavailable")
                    except Exception as e:
                        logger.error(f"Telegram avatar error ({entity_id}): {e}", exc_info=True)
                        fut.set_result((500, None))
                        return web.Response(status=500)

                    if not raw:
                        self._put_cached_tg_avatar(entity_id, None)
                        fut.set_result((404, None))
                        return web.Response(status=404, text="Avatar unavailable")

                    raw_bytes = bytes(raw)
                    self._put_cached_tg_avatar(entity_id, raw_bytes)
                    fut.set_result((200, raw_bytes))
                    return self._build_tg_avatar_response(200, raw_bytes)
            finally:
                if not fut.done():
                    fut.cancel()
                if inflight.get(key) is fut:
                    inflight.pop(key, None)
        except asyncio.CancelledError:
            raise
        finally:
            if current_task is not None:
                active_tasks.discard(current_task)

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

    async def handle_tg_preview(self, request: web.Request):
        """Serve zero-ingest HTTP 200/206 Range streaming directly from Telegram via Telethon iter_download."""
        token = request.query.get('token') or ''
        if not hmac.compare_digest(token, self.session_token):
            return web.Response(status=403, text="Forbidden")
        if getattr(self, "_closing", False):
            return web.Response(status=503, text="Proxy shutting down")

        client = self._resolve_active_tg_client()
        if client is None:
            return web.Response(status=503, text="Telegram client unavailable")

        active_request_tasks = self._get_active_request_tasks()
        current_task = asyncio.current_task()
        if current_task is not None:
            active_request_tasks.add(current_task)

        response = None
        prepared = False
        stream = None
        try:
            chat_id = int(request.match_info['chat_id'])
            msg_id = int(request.match_info['msg_id'])

            async with self._realtime_demand("tg_preview"):
                async with self._get_tg_rpc_sem():
                    msgs = await client.get_messages(chat_id, ids=msg_id)
                msg = msgs[0] if isinstance(msgs, (list, tuple)) and msgs else msgs
                if not msg or not getattr(msg, "media", None):
                    return web.Response(status=404, text="Telegram media not found")

                file_size, mime_type = self._extract_tg_media_info(msg)
                range_header = request.headers.get('Range')

                if file_size <= 0:
                    if range_header:
                        return web.Response(status=416, headers={'Content-Range': 'bytes */0'}, text='Range Not Satisfiable')
                    return web.Response(
                        status=200,
                        headers={'Content-Type': mime_type, 'Accept-Ranges': 'bytes', 'Content-Length': '0'},
                        body=b'',
                    )

                start_byte, end_byte, invalid_range = self._parse_range_header(range_header, file_size)
                if invalid_range:
                    return web.Response(status=416, headers={'Content-Range': f'bytes */{file_size}'}, text='Range Not Satisfiable')

                chunk_length = end_byte - start_byte + 1
                headers = {'Content-Type': mime_type, 'Accept-Ranges': 'bytes', 'Content-Length': str(chunk_length)}
                status_code = 200
                if range_header:
                    status_code = 206
                    headers['Content-Range'] = f'bytes {start_byte}-{end_byte}/{file_size}'

                response = web.StreamResponse(status=status_code, headers=headers)
                await response.prepare(request)
                prepared = True

                align = 4096
                aligned_offset = (start_byte // align) * align
                skip = start_byte - aligned_offset
                remaining = chunk_length
                req_size = min(512 * 1024, max(64 * 1024, ((skip + remaining + align - 1) // align) * align))

                stream = client.iter_download(msg.media, offset=aligned_offset, request_size=req_size)
                async for chunk in stream:
                    if request.transport and request.transport.is_closing():
                        break
                    raw = bytes(chunk)
                    if not raw:
                        continue
                    if skip > 0:
                        if len(raw) <= skip:
                            skip -= len(raw)
                            continue
                        raw = raw[skip:]
                        skip = 0
                    to_send = raw[:remaining]
                    if not to_send:
                        break
                    try:
                        await response.write(to_send)
                    except (ConnectionError, OSError) as write_exc:
                        logger.debug("Client disconnected during stream write: %s", write_exc)
                        return response
                    remaining -= len(to_send)
                    if remaining <= 0:
                        break

            if remaining <= 0 and hasattr(response, "write_eof"):
                try:
                    await response.write_eof()
                except (ConnectionError, OSError) as write_exc:
                    logger.debug("Client disconnected during stream write: %s", write_exc)
                    return response
            return response
        except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError, asyncio.CancelledError):
            return response if prepared else web.Response()
        except Exception as e:
            logger.error(f"Telegram preview stream error: {e}", exc_info=True)
            if prepared:
                if request.transport and not request.transport.is_closing():
                    request.transport.close()
                return response
            return web.Response(status=500)
        finally:
            if current_task is not None:
                active_request_tasks.discard(current_task)
            if stream is not None:
                if hasattr(stream, "aclose"):
                    try:
                        await stream.aclose()
                    except Exception:
                        pass
                elif hasattr(stream, "close"):
                    try:
                        await stream.close()
                    except Exception:
                        pass
