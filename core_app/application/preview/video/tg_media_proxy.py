"""Telegram browser media proxy handler (/tg_thumb, /tg_avatar, /tg_preview)."""

import asyncio
import contextlib
import hmac
import logging
import time
from collections import OrderedDict

from aiohttp import web
from telethon import errors as telethon_errors

logger = logging.getLogger(__name__)


class TelegramMediaProxyHandler:
    """Serves deduplicated, cached Telegram thumbnails/avatars and zero-ingest Range previews."""

    _TG_RPC_CONCURRENCY: int = 2
    _TG_THUMB_MAX_ENTRIES: int = 256
    _TG_THUMB_MAX_BYTES: int = 32 * 1024 * 1024
    _TG_THUMB_TTL_SEC: float = 600.0
    _TG_THUMB_NEG_TTL_SEC: float = 300.0
    _TG_THUMB_NEG_MAX_ENTRIES: int = 512
    _TG_AVATAR_MAX_ENTRIES: int = 256
    _TG_AVATAR_MAX_BYTES: int = 16 * 1024 * 1024
    _TG_AVATAR_TTL_SEC: float = 900.0
    _TG_AVATAR_NEG_TTL_SEC: float = 300.0

    def __init__(self, streamer):
        self._streamer = streamer
        self._tg_rpc_sem = asyncio.Semaphore(self._TG_RPC_CONCURRENCY)
        self.thumb_cache: OrderedDict[tuple[int, int, bool], tuple[float, bytes]] = OrderedDict()
        self.thumb_neg_cache: OrderedDict[tuple[int, int, bool], float] = OrderedDict()
        self.thumb_inflight: dict[tuple[int, int, bool], asyncio.Future] = {}
        self.thumb_cache_bytes: int = 0
        self.avatar_cache: OrderedDict[int, tuple[float, bytes | None]] = OrderedDict()
        self.avatar_inflight: dict[int, asyncio.Future] = {}
        self.avatar_cache_bytes: int = 0

    def _get_rpc_sem(self) -> asyncio.Semaphore:
        sem = getattr(self, "_tg_rpc_sem", None)
        if sem is None:
            sem = asyncio.Semaphore(self._TG_RPC_CONCURRENCY)
            self._tg_rpc_sem = sem
        return sem

    def _resolve_active_tg_client(self):
        buf = getattr(self._streamer, "buffer", None)
        shared_state = getattr(buf, "shared_state", None)
        client = getattr(shared_state, "client", None) if shared_state else None
        if client and getattr(client, "is_connected", lambda: False)():
            return client
        return None

    def _realtime_demand(self, reason: str):
        buf = getattr(self._streamer, "buffer", None)
        ctrl = getattr(getattr(buf, "shared_state", None), "realtime_demand_controller", None)
        if ctrl is not None and callable(getattr(ctrl, "demand", None)):
            return ctrl.demand(reason)
        return contextlib.nullcontext()

    def cancel_and_clear(self) -> None:
        """Cancel all inflight Telegram proxy lookups and clear positive/negative RAM caches."""
        for inflight in (self.avatar_inflight, self.thumb_inflight):
            for fut in list(inflight.values()):
                if fut is not None and not fut.done():
                    fut.cancel()
            inflight.clear()
        self.thumb_neg_cache.clear()
        self.thumb_cache.clear()
        self.thumb_cache_bytes = 0
        self.avatar_cache.clear()
        self.avatar_cache_bytes = 0

    def _get_cached_tg_thumb(self, chat_id: int, msg_id: int, full: bool = False) -> bytes | None:
        key = (int(chat_id), int(msg_id), bool(full))
        entry = self.thumb_cache.get(key)
        if entry is None:
            return None
        ts, data = entry
        if (time.monotonic() - ts) > self._TG_THUMB_TTL_SEC:
            self.thumb_cache.pop(key, None)
            self.thumb_cache_bytes = max(0, self.thumb_cache_bytes - len(data))
            return None
        self.thumb_cache.move_to_end(key)
        return data

    def _put_cached_tg_thumb(self, chat_id: int, msg_id: int, data: bytes, full: bool = False) -> None:
        if not data or len(data) > self._TG_THUMB_MAX_BYTES:
            return
        key = (int(chat_id), int(msg_id), bool(full))
        self.thumb_neg_cache.pop(key, None)
        existing = self.thumb_cache.pop(key, None)
        if existing is not None:
            self.thumb_cache_bytes -= len(existing[1])
        while self.thumb_cache and (
            len(self.thumb_cache) >= self._TG_THUMB_MAX_ENTRIES
            or self.thumb_cache_bytes + len(data) > self._TG_THUMB_MAX_BYTES
        ):
            _old_key, (_ts, old_data) = self.thumb_cache.popitem(last=False)
            self.thumb_cache_bytes -= len(old_data)
        self.thumb_cache[key] = (time.monotonic(), data)
        self.thumb_cache_bytes += len(data)

    def is_thumb_neg_cached(self, chat_id: int, msg_id: int, full: bool = False) -> bool:
        key = (int(chat_id), int(msg_id), bool(full))
        ts = self.thumb_neg_cache.get(key)
        if ts is None:
            return False
        if (time.monotonic() - ts) > getattr(self._streamer, "_TG_THUMB_NEG_TTL_SEC", self._TG_THUMB_NEG_TTL_SEC):
            self.thumb_neg_cache.pop(key, None)
            return False
        self.thumb_neg_cache.move_to_end(key)
        return True

    def put_thumb_neg_cache(self, chat_id: int, msg_id: int, full: bool = False) -> None:
        key = (int(chat_id), int(msg_id), bool(full))
        self.thumb_neg_cache[key] = time.monotonic()
        self.thumb_neg_cache.move_to_end(key)
        max_entries = int(getattr(self._streamer, "_TG_THUMB_NEG_MAX_ENTRIES", self._TG_THUMB_NEG_MAX_ENTRIES))
        while len(self.thumb_neg_cache) > max_entries:
            self.thumb_neg_cache.popitem(last=False)

    def _build_media_response(self, status: int, body: bytes | None, label: str):
        if status == 200 and body:
            return web.Response(
                status=200,
                body=body,
                headers={
                    "Content-Type": self._streamer._detect_image_mime(body),
                    "Cache-Control": "private, max-age=3600",
                    "Access-Control-Allow-Origin": "*",
                },
            )
        if status == 404:
            return web.Response(status=404, text=f"{label} unavailable")
        if status == 499:
            return web.Response(status=499, text="Client closed request")
        if status == 504:
            return web.Response(status=504, text="Upstream timeout")
        return web.Response(status=int(status))

    async def handle_tg_thumb(self, request: web.Request):
        """Serve Telegram message thumbnail bytes over localhost HTTP for #page-telegram."""
        token = request.query.get("token") or ""
        if not hmac.compare_digest(token, self._streamer.session_token):
            return web.Response(status=403, text="Forbidden")
        if getattr(self._streamer, "_closing", False):
            return web.Response(status=503, text="Proxy shutting down")

        client = self._resolve_active_tg_client()
        if client is None:
            return web.Response(status=503, text="Telegram client unavailable")

        try:
            chat_id = int(request.match_info["chat_id"])
            msg_id = int(request.match_info["msg_id"])
        except (TypeError, ValueError):
            return web.Response(status=400, text="Invalid chat or message ID")
        full = request.query.get("full") == "1"

        cached = self._get_cached_tg_thumb(chat_id, msg_id, full=full)
        if cached is not None:
            return self._build_media_response(200, cached, "Thumbnail")
        if self.is_thumb_neg_cached(chat_id, msg_id, full=full):
            return web.Response(status=404, text="Thumbnail unavailable")

        active_tasks = self._streamer._get_active_request_tasks()
        current_task = asyncio.current_task()
        if current_task is not None:
            active_tasks.add(current_task)

        try:
            if self._streamer._is_request_closing(request):
                return web.Response(status=499, text="Client closed request")

            key = (int(chat_id), int(msg_id), bool(full))
            existing = self.thumb_inflight.get(key)
            if existing is not None and not existing.done():
                try:
                    result = await asyncio.shield(existing)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.debug("Telegram thumbnail shared lookup failed (%s/%s): %s", chat_id, msg_id, exc)
                    return web.Response(status=500)
                status, body = result
                return self._build_media_response(status, body, "Thumbnail")

            loop = asyncio.get_running_loop()
            fut: asyncio.Future[tuple[int, bytes | None]] = loop.create_future()
            fut.add_done_callback(self._streamer._consume_future_exception)
            self.thumb_inflight[key] = fut
            timeout_sec = getattr(self._streamer, "_TG_THUMB_TIMEOUT_SEC", 20.0)
            try:
                if self._streamer._is_request_closing(request):
                    fut.set_result((499, None))
                    return web.Response(status=499, text="Client closed request")

                async with self._get_rpc_sem():
                    if self._streamer._is_request_closing(request):
                        fut.set_result((499, None))
                        return web.Response(status=499, text="Client closed request")
                    if self.is_thumb_neg_cached(chat_id, msg_id, full=full):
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
                            msg, thumb_bytes = await asyncio.wait_for(_fetch_thumb(), timeout=timeout_sec)
                    except asyncio.TimeoutError:
                        logger.warning(
                            "Telegram thumbnail request timed out after %.1fs (chat_id=%s, msg_id=%s, full=%s).",
                            timeout_sec,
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
                        self.put_thumb_neg_cache(chat_id, msg_id, full=full)
                        fut.set_result((404, None))
                        return web.Response(status=404, text="Thumbnail unavailable")
                    except Exception as exc:
                        logger.error("Telegram thumbnail error (%s/%s): %s", chat_id, msg_id, exc, exc_info=True)
                        fut.set_result((500, None))
                        return web.Response(status=500)

                    if not msg:
                        self.put_thumb_neg_cache(chat_id, msg_id, full=full)
                        fut.set_result((404, None))
                        return web.Response(status=404, text="Message not found")
                    if not thumb_bytes:
                        self.put_thumb_neg_cache(chat_id, msg_id, full=full)
                        fut.set_result((404, None))
                        return web.Response(status=404, text="Thumbnail unavailable")
                    raw = bytes(thumb_bytes)
                    self._put_cached_tg_thumb(chat_id, msg_id, raw, full=full)
                    fut.set_result((200, raw))
                    return self._build_media_response(200, raw, "Thumbnail")
            finally:
                if not fut.done():
                    fut.cancel()
                if self.thumb_inflight.get(key) is fut:
                    self.thumb_inflight.pop(key, None)
        except asyncio.CancelledError:
            raise
        finally:
            if current_task is not None:
                active_tasks.discard(current_task)

    def get_cached_tg_avatar(self, entity_id: int) -> tuple[bool, bytes | None]:
        key = int(entity_id)
        entry = self.avatar_cache.get(key)
        if entry is None:
            return False, None
        ts, data = entry
        ttl = self._TG_AVATAR_NEG_TTL_SEC if data is None else self._TG_AVATAR_TTL_SEC
        if (time.monotonic() - ts) > ttl:
            self.avatar_cache.pop(key, None)
            if data is not None:
                self.avatar_cache_bytes = max(0, self.avatar_cache_bytes - len(data))
            return False, None
        self.avatar_cache.move_to_end(key)
        return True, data

    def _put_cached_tg_avatar(self, entity_id: int, data: bytes | None) -> None:
        key = int(entity_id)
        if data is not None:
            data = bytes(data)
            if not data or len(data) > self._TG_AVATAR_MAX_BYTES:
                return
        existing = self.avatar_cache.pop(key, None)
        if existing is not None and existing[1] is not None:
            self.avatar_cache_bytes = max(0, self.avatar_cache_bytes - len(existing[1]))
        new_size = len(data) if data is not None else 0
        while self.avatar_cache and (
            len(self.avatar_cache) >= self._TG_AVATAR_MAX_ENTRIES
            or self.avatar_cache_bytes + new_size > self._TG_AVATAR_MAX_BYTES
        ):
            _old_key, (_ts, old_data) = self.avatar_cache.popitem(last=False)
            if old_data is not None:
                self.avatar_cache_bytes = max(0, self.avatar_cache_bytes - len(old_data))
        self.avatar_cache[key] = (time.monotonic(), data)
        if data is not None:
            self.avatar_cache_bytes += len(data)

    async def handle_tg_avatar(self, request: web.Request):
        """Serve cached Telegram entity avatar bytes over localhost HTTP for #page-telegram."""
        token = request.query.get("token") or ""
        if not hmac.compare_digest(token, self._streamer.session_token):
            return web.Response(status=403, text="Forbidden")
        if getattr(self._streamer, "_closing", False):
            return web.Response(status=503, text="Proxy shutting down")

        client = self._resolve_active_tg_client()
        if client is None:
            return web.Response(status=503, text="Telegram client unavailable")

        try:
            entity_id = int(request.match_info["entity_id"])
        except (TypeError, ValueError):
            return web.Response(status=400, text="Invalid entity ID")

        hit, cached = self.get_cached_tg_avatar(entity_id)
        if hit:
            if not cached:
                return web.Response(status=404, text="Avatar unavailable")
            return self._build_media_response(200, cached, "Avatar")

        active_tasks = self._streamer._get_active_request_tasks()
        current_task = asyncio.current_task()
        if current_task is not None:
            active_tasks.add(current_task)

        try:
            if self._streamer._is_request_closing(request):
                return web.Response(status=499, text="Client closed request")

            key = int(entity_id)
            existing = self.avatar_inflight.get(key)
            if existing is not None and not existing.done():
                try:
                    result = await asyncio.shield(existing)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.debug("Telegram avatar shared lookup failed (%s): %s", entity_id, exc)
                    return web.Response(status=500)
                status, body = result
                return self._build_media_response(status, body, "Avatar")

            loop = asyncio.get_running_loop()
            fut: asyncio.Future[tuple[int, bytes | None]] = loop.create_future()
            fut.add_done_callback(self._streamer._consume_future_exception)
            self.avatar_inflight[key] = fut
            timeout_sec = getattr(self._streamer, "_TG_AVATAR_TIMEOUT_SEC", 15.0)
            try:
                if self._streamer._is_request_closing(request):
                    fut.set_result((499, None))
                    return web.Response(status=499, text="Client closed request")

                async with self._get_rpc_sem():
                    if self._streamer._is_request_closing(request):
                        fut.set_result((499, None))
                        return web.Response(status=499, text="Client closed request")
                    hit_after_wait, cached_after_wait = self.get_cached_tg_avatar(entity_id)
                    if hit_after_wait:
                        if cached_after_wait:
                            fut.set_result((200, cached_after_wait))
                            return self._build_media_response(200, cached_after_wait, "Avatar")
                        fut.set_result((404, None))
                        return web.Response(status=404, text="Avatar unavailable")

                    try:
                        async with self._realtime_demand("tg_avatar"):
                            raw = await asyncio.wait_for(
                                client.download_profile_photo(entity_id, file=bytes, download_big=False),
                                timeout=timeout_sec,
                            )
                    except asyncio.TimeoutError:
                        logger.warning(
                            "Telegram avatar request timed out after %.1fs (entity_id=%s).",
                            timeout_sec,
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
                    except Exception as exc:
                        logger.error("Telegram avatar error (%s): %s", entity_id, exc, exc_info=True)
                        fut.set_result((500, None))
                        return web.Response(status=500)

                    if not raw:
                        self._put_cached_tg_avatar(entity_id, None)
                        fut.set_result((404, None))
                        return web.Response(status=404, text="Avatar unavailable")

                    raw_bytes = bytes(raw)
                    self._put_cached_tg_avatar(entity_id, raw_bytes)
                    fut.set_result((200, raw_bytes))
                    return self._build_media_response(200, raw_bytes, "Avatar")
            finally:
                if not fut.done():
                    fut.cancel()
                if self.avatar_inflight.get(key) is fut:
                    self.avatar_inflight.pop(key, None)
        except asyncio.CancelledError:
            raise
        finally:
            if current_task is not None:
                active_tasks.discard(current_task)

    def _extract_tg_media_info(self, msg) -> tuple[int, str]:
        file_obj = getattr(msg, "file", None)
        size = int(getattr(file_obj, "size", 0) or 0)
        mime_type = str(getattr(file_obj, "mime_type", "") or "")
        file_name = str(getattr(file_obj, "name", "") or "")
        if not size and getattr(msg, "document", None) is not None:
            size = int(getattr(msg.document, "size", 0) or 0)
            mime_type = mime_type or str(getattr(msg.document, "mime_type", "") or "")
        if not mime_type and file_name:
            mime_type = self._streamer._resolve_mime_type(file_name)
        return size, (mime_type or "application/octet-stream")

    async def handle_tg_preview(self, request: web.Request):
        """Serve zero-ingest HTTP 200/206 Range streaming directly from Telegram via Telethon iter_download."""
        token = request.query.get("token") or ""
        if not hmac.compare_digest(token, self._streamer.session_token):
            return web.Response(status=403, text="Forbidden")
        if getattr(self._streamer, "_closing", False):
            return web.Response(status=503, text="Proxy shutting down")

        client = self._resolve_active_tg_client()
        if client is None:
            return web.Response(status=503, text="Telegram client unavailable")

        active_tasks = self._streamer._get_active_request_tasks()
        current_task = asyncio.current_task()
        if current_task is not None:
            active_tasks.add(current_task)

        response = None
        prepared = False
        stream = None
        try:
            chat_id = int(request.match_info["chat_id"])
            msg_id = int(request.match_info["msg_id"])

            async with self._realtime_demand("tg_preview"):
                async with self._get_rpc_sem():
                    msgs = await client.get_messages(chat_id, ids=msg_id)
                msg = msgs[0] if isinstance(msgs, (list, tuple)) and msgs else msgs
                if not msg or not getattr(msg, "media", None):
                    return web.Response(status=404, text="Telegram media not found")

                file_size, mime_type = self._extract_tg_media_info(msg)
                range_header = request.headers.get("Range")

                if file_size <= 0:
                    if range_header:
                        return web.Response(
                            status=416, headers={"Content-Range": "bytes */0"}, text="Range Not Satisfiable"
                        )
                    return web.Response(
                        status=200,
                        headers={"Content-Type": mime_type, "Accept-Ranges": "bytes", "Content-Length": "0"},
                        body=b"",
                    )

                start_byte, end_byte, invalid_range = self._streamer._parse_range_header(range_header, file_size)
                if invalid_range:
                    return web.Response(
                        status=416,
                        headers={"Content-Range": f"bytes */{file_size}"},
                        text="Range Not Satisfiable",
                    )

                chunk_length = end_byte - start_byte + 1
                headers = {"Content-Type": mime_type, "Accept-Ranges": "bytes", "Content-Length": str(chunk_length)}
                status_code = 200
                if range_header:
                    status_code = 206
                    headers["Content-Range"] = f"bytes {start_byte}-{end_byte}/{file_size}"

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
        except Exception as exc:
            logger.error("Telegram preview stream error: %s", exc, exc_info=True)
            if prepared:
                if request.transport and not request.transport.is_closing():
                    request.transport.close()
                return response
            return web.Response(status=500)
        finally:
            if current_task is not None:
                active_tasks.discard(current_task)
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
