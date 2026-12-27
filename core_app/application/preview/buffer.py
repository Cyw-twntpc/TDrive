import asyncio
import contextlib
import inspect
import itertools
import logging
import io
import os
import time
from collections import OrderedDict
from typing import Any, Dict, Optional, Tuple, cast
from telethon.errors import FloodWaitError

from core_app.application.preview.ports import MediaChunkMetadataPort
from core_app.infrastructure.local_fs import file_processor as fp
from core_app.infrastructure.local_fs.mp4_faststart import inspect_mp4_moov_layout
from core_app.core import crypto_handler as cr, utils

logger = logging.getLogger(__name__)

# Containers that frequently place moov/seek tables at EOF and trigger immediate tail probes on open.
_TRAILER_PREWARM_EXTENSIONS = frozenset({".mp4", ".mov", ".m4v", ".m4a"})
_HEAD_CHUNK_RAM_QUOTA_RATIO = 0.40


class _ProgressiveChunkState:
    """In-flight sub-block buffer allowing readers to consume early 512 KB video frames."""

    __slots__ = (
        "file_id",
        "chunk_idx",
        "block_size",
        "subblocks",
        "full_plaintext",
        "error",
        "event",
    )

    def __init__(self, file_id: int, chunk_idx: int):
        self.file_id = int(file_id)
        self.chunk_idx = int(chunk_idx)
        self.block_size = 0
        self.subblocks: dict[int, bytes] = {}
        self.full_plaintext: Optional[bytes] = None
        self.error: Optional[BaseException] = None
        self.event = asyncio.Event()

    def add_subblock(self, subblock_index: int, plaintext: bytes) -> None:
        """Store one decrypted sub-block frame and wake waiting readers."""
        if self.error is not None or subblock_index < 0:
            return
        data = bytes(plaintext)
        self.subblocks[subblock_index] = data
        if subblock_index == 0 and data and self.block_size <= 0:
            self.block_size = len(data)
        self.event.set()

    def set_complete(self, plaintext: bytes) -> None:
        """Record the complete decrypted chunk and wake all waiting readers."""
        if self.error is None:
            self.full_plaintext = bytes(plaintext)
            self.event.set()

    def set_error(self, exc: BaseException) -> None:
        """Fail the progressive state so waiting readers can fall back cleanly."""
        if self.error is None:
            self.error = exc
        self.full_plaintext = None
        self.event.set()


class StreamBuffer:
    """
    Manages buffering and on-demand downloading of encrypted file chunks for streaming.
    Implements Tier 1 memory LRU + Tier 2 encrypted disk cache and thread-safe decryption.
    """
    def __init__(
        self,
        shared_state,
        cache_size_mb: int = 128,
        preview_cache=None,
        metadata_port: Optional[MediaChunkMetadataPort] = None,
    ):
        self.shared_state = shared_state
        self.chunk_size = fp.CHUNK_SIZE # 8MB
        self.cache_capacity = cache_size_mb * 1024 * 1024
        self.current_cache_size = 0
        self._preview_cache = preview_cache
        if metadata_port is None:
            from core_app.infrastructure.media_metadata_adapter import DefaultMediaChunkMetadataAdapter

            metadata_port = DefaultMediaChunkMetadataAdapter()
        self._metadata_port: MediaChunkMetadataPort = metadata_port

        # Cache: (file_id, chunk_index) -> decrypted_bytes
        self._cache: OrderedDict[Tuple[int, int], bytes] = OrderedDict()
        self._cache_timestamps: Dict[Tuple[int, int], float] = {}
        self._chunk_map_cache: OrderedDict[int, Dict[int, int]] = OrderedDict()
        self._chunk_map_cache_limit = 64
        self._client_rr_counter = itertools.count()

        # Track active downloads to prevent duplicate requests and memory leaks
        self._active_downloads: Dict[str, asyncio.Future] = {}
        self._active_map_fetches: Dict[int, asyncio.Future] = {}
        self._clear_epoch = 0
        self._file_epochs: Dict[int, int] = {}

        # Tracking for dynamic readahead
        self._active_readaheads: Dict[Tuple[int, int], asyncio.Task] = {}
        self._last_chunk_requested: Dict[int, int] = {}

        # In-flight progressive sub-block states keyed by (file_id, chunk_idx)
        self._progressive_chunks: Dict[Tuple[int, int], _ProgressiveChunkState] = {}
        # Strong references for progressive chunk downloads that serve readers early.
        self._progressive_tasks: set[asyncio.Task] = set()

        # Lock to protect shared mutable state across coroutines
        self._state_lock = asyncio.Lock()
        self._forwarded_msg_cache: OrderedDict[str, Any] = OrderedDict()
        # Short-lived LRU cache of get_messages results prefetched during prewarm_stream.
        self._prefetched_msgs: OrderedDict[tuple[int, int, int], tuple[float, object]] = OrderedDict()
        self._prefetched_msgs_max = 64
        self._prefetched_msgs_ttl = 30.0

        # Bounded LRU cache mapping (target_gid, raw_msg_id) -> (sender_id, is_bot_sender)
        # used to route chunk downloads directly to the worker bot that uploaded each chunk.
        self._msg_sender_cache: OrderedDict[Tuple[int, int], Tuple[Optional[int], bool]] = OrderedDict()
        self._msg_sender_cache_max = 2048
        self._sender_probe_batch_size = 16

    def _get_metadata_port(self) -> MediaChunkMetadataPort:
        """Return the injected metadata port, lazily creating the default for __new__ stubs."""
        port = getattr(self, "_metadata_port", None)
        if port is None:
            from core_app.infrastructure.media_metadata_adapter import DefaultMediaChunkMetadataAdapter

            port = DefaultMediaChunkMetadataAdapter()
            self._metadata_port = port
        return port

    def _realtime_demand(self, reason: str):
        """Return a realtime demand throttling context when configured on shared_state."""
        ctrl = getattr(self.shared_state, "realtime_demand_controller", None)
        if ctrl is not None and callable(getattr(ctrl, "demand", None)):
            return ctrl.demand(reason)
        return contextlib.nullcontext()

    async def read_forwarded(
        self,
        forward_key: str,
        offset: int,
        length: int,
        file_size: int,
        *,
        realtime_demand: bool = True,
        use_health_lease: bool = False,
    ) -> bytes:
        """Stream a byte range directly from a forwarded Telegram channel message."""
        file_size = int(file_size or 0)
        offset = int(offset)
        length = int(length)
        if length <= 0 or file_size <= 0 or offset >= file_size:
            return b""

        end_offset = min(offset + length, file_size)
        needed = end_offset - offset
        if needed <= 0:
            return b""

        candidates = self._select_stream_clients(use_health_lease=use_health_lease)
        if not candidates:
            raise ConnectionError("Telegram client not connected")
        client = candidates[0]

        key_str = str(forward_key)
        buf = io.BytesIO()
        demand_ctx = (
            self._realtime_demand("stream_forwarded_chunk")
            if realtime_demand
            else contextlib.nullcontext()
        )
        async with demand_ctx:
            msg = self._forwarded_msg_cache.get(key_str)
            if msg is not None:
                self._forwarded_msg_cache.move_to_end(key_str)
            else:
                media_rec = await asyncio.to_thread(self._get_metadata_port().get_forwarded_media_by_key, key_str)
                if not media_rec:
                    raise KeyError(f"Forwarded media record {key_str} not found")
                msgs = await client.get_messages(
                    int(media_rec["telegram_channel_id"]),
                    ids=int(media_rec["forward_msg_id"]),
                )
                msg = msgs[0] if isinstance(msgs, (list, tuple)) and msgs else msgs
                if not msg or not getattr(msg, "media", None):
                    raise IOError(f"Forwarded message missing media for forward_key={key_str}")
                self._forwarded_msg_cache[key_str] = msg
                while len(self._forwarded_msg_cache) > 64:
                    self._forwarded_msg_cache.popitem(last=False)

            # Align Telethon offset down to 4 KB boundary for reliable MTProto slice alignment.
            align = 4096
            aligned_offset = (offset // align) * align
            skip = offset - aligned_offset
            req_size = max(64 * 1024, min(512 * 1024, ((skip + needed + align - 1) // align) * align))

            stream = client.iter_download(msg.media, offset=aligned_offset, request_size=req_size)
            try:
                async for chunk in stream:
                    raw = bytes(chunk)
                    if not raw:
                        continue
                    if skip > 0:
                        if len(raw) <= skip:
                            skip -= len(raw)
                            continue
                        raw = raw[skip:]
                        skip = 0
                    take = min(len(raw), needed - buf.tell())
                    if take > 0:
                        buf.write(raw[:take])
                    if buf.tell() >= needed:
                        break
            finally:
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

        return buf.getvalue()

    def _get_preview_cache(self):
        """Return the attached PreviewCacheManager when available."""
        return getattr(self, "_preview_cache", None)

    def _get_progressive_chunks_map(self) -> Dict[Tuple[int, int], _ProgressiveChunkState]:
        """Return the progressive sub-block state registry, creating it for __new__ stubs."""
        states = getattr(self, "_progressive_chunks", None)
        if not isinstance(states, dict):
            states = {}
            self._progressive_chunks = states
        return states

    def _get_progressive_state(self, file_id: int, chunk_idx: int) -> Optional[_ProgressiveChunkState]:
        """Return the active progressive sub-block state for one chunk, if any."""
        states = getattr(self, "_progressive_chunks", None)
        if not isinstance(states, dict):
            return None
        return states.get((int(file_id), int(chunk_idx)))

    def _schedule_background_task(self, coro) -> None:
        """Schedule a fire-and-forget coroutine on the shared state loop or current loop."""
        shared_state = getattr(self, "shared_state", None)
        creator = getattr(shared_state, "create_background_task", None) if shared_state is not None else None
        if callable(creator):
            try:
                result = creator(coro)
            except Exception:
                result = None
            if isinstance(result, asyncio.Future):
                return
            if inspect.isawaitable(result):
                try:
                    awaiting_task = asyncio.ensure_future(result)
                    awaiting_task.add_done_callback(
                        lambda t: t.exception() if not t.cancelled() else None
                    )
                except RuntimeError:
                    close = getattr(result, "close", None)
                    if callable(close):
                        close()
                return
        try:
            task = asyncio.create_task(coro)
            task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
        except RuntimeError:
            if inspect.iscoroutine(coro):
                coro.close()

    async def _resolve_file_map_msg_id(self, file_id: int) -> Optional[int]:
        """Look up files.map_msg_id through MetadataManager without blocking the event loop."""
        metadata_manager = getattr(getattr(self, "shared_state", None), "metadata_manager", None)
        getter = getattr(metadata_manager, "get_file_map_msg_id", None)
        if not callable(getter):
            return None
        try:
            result = await asyncio.to_thread(getter, int(file_id))
        except Exception as exc:
            logger.debug("StreamBuffer map_msg_id lookup failed for file_id=%s: %s", file_id, exc)
            return None
        if inspect.iscoroutine(result):
            result.close()
            return None
        if isinstance(result, int) and not isinstance(result, bool) and result > 0:
            return result
        return None

    @staticmethod
    def _parse_sender_hint_key(key: Any) -> Optional[tuple[int, int]]:
        """Parse a persisted 'target_gid:raw_id' sender hint key."""
        if not isinstance(key, str) or ":" not in key:
            return None
        gid_part, raw_part = key.split(":", 1)
        try:
            gid = int(gid_part)
            raw_id = int(raw_part)
        except (TypeError, ValueError):
            return None
        if gid == 0 or raw_id <= 0:
            return None
        return gid, raw_id

    def _hydrate_sender_hints(self, sender_hints: Any) -> None:
        """Hydrate the in-memory sender routing cache from persisted local hints."""
        if not isinstance(sender_hints, dict):
            return
        for raw_key, value in sender_hints.items():
            parsed = self._parse_sender_hint_key(raw_key)
            if parsed is None or not isinstance(value, (list, tuple)) or len(value) < 2:
                continue
            sender_id, is_bot_sender = value[0], bool(value[1])
            if sender_id is not None and (isinstance(sender_id, bool) or not isinstance(sender_id, int)):
                sender_id = None
            self._cache_msg_sender(parsed[0], parsed[1], sender_id, is_bot_sender=is_bot_sender)

    def _collect_sender_hints_for_map(self, chunk_map: Dict[int, int]) -> dict[str, tuple[Optional[int], bool]]:
        """Collect cached sender hints for every chunk message referenced by a chunk map."""
        sender_cache = self._get_msg_sender_cache()
        hints: dict[str, tuple[Optional[int], bool]] = {}
        for global_msg_id in chunk_map.values():
            try:
                g_idx, raw_id = utils.decode_global_msg_id(global_msg_id)
                target_gid = self.shared_state.get_telegram_group_id(g_idx)
            except Exception:
                continue
            if target_gid is None:
                continue
            key = (int(target_gid), int(raw_id))
            entry = sender_cache.get(key)
            if entry is not None:
                hints[f"{int(target_gid)}:{int(raw_id)}"] = entry
        return hints

    def _persist_sender_hints_background(self, file_id: int, chunk_map: Dict[int, int]) -> None:
        """Persist newly resolved sender routing hints into the local chunk-map cache."""
        preview_cache = self._get_preview_cache()
        if preview_cache is None or not chunk_map:
            return
        updater = getattr(preview_cache, "update_chunk_map_senders", None)
        if not callable(updater):
            return
        shared_state = getattr(self, "shared_state", None)
        api_id = getattr(shared_state, "api_id", None) if shared_state is not None else None
        if api_id is None:
            return

        async def _persist_hints() -> None:
            map_msg_id = await self._resolve_file_map_msg_id(file_id)
            if not map_msg_id:
                return
            hints = self._collect_sender_hints_for_map(chunk_map)
            if not hints:
                return
            try:
                await asyncio.to_thread(
                    updater, int(map_msg_id), int(api_id), hints
                )
            except Exception as exc:
                logger.debug("Sender hint persistence skipped for file_id=%s: %s", file_id, exc)

        self._schedule_background_task(_persist_hints())

    async def _try_disk_chunk_slice(
        self,
        file_id: int,
        chunk_idx: int,
        file_hash: str,
        slice_start: int,
        slice_end: int,
    ) -> tuple[Optional[bytes], Optional[bytes]]:
        """Try a partial sub-block or full chunk read from Tier-2 disk cache."""
        preview_cache = self._get_preview_cache()
        if preview_cache is None or not file_hash or slice_end <= slice_start:
            return None, None
        block_size = cr.SUBBLOCK_PLAINTEXT_SIZE
        subblock_start = slice_start // block_size
        subblock_end = (slice_end - 1) // block_size
        expected_len = slice_end - slice_start
        try:
            partial = await asyncio.to_thread(
                preview_cache.get_chunk_slice,
                int(file_id),
                int(chunk_idx),
                file_hash,
                int(subblock_start),
                int(subblock_end),
            )
            if isinstance(partial, (bytes, bytearray)):
                base = subblock_start * block_size
                cropped = bytes(partial[slice_start - base:slice_end - base])
                if len(cropped) == expected_len:
                    return cropped, None
        except Exception as exc:
            logger.debug("Partial disk cache read skipped for %s/%s: %s", file_id, chunk_idx, exc)

        try:
            full = await asyncio.to_thread(
                preview_cache.get_chunk, int(file_id), int(chunk_idx), file_hash
            )
        except Exception as exc:
            logger.debug("Full disk cache read skipped for %s/%s: %s", file_id, chunk_idx, exc)
            return None, None
        if isinstance(full, (bytes, bytearray)):
            full_bytes = bytes(full)
            return full_bytes[slice_start:slice_end], full_bytes
        return None, None

    async def _try_read_progressive(
        self, file_id: int, chunk_idx: int, slice_start: int, slice_end: int
    ) -> Optional[bytes]:
        """Wait only for progressive sub-blocks covering [slice_start, slice_end)."""
        state = self._get_progressive_state(file_id, chunk_idx)
        if state is None:
            return None
        if slice_end <= slice_start:
            return b""

        while True:
            if state.full_plaintext is not None:
                return state.full_plaintext[slice_start:slice_end]
            if state.error is not None:
                raise state.error
            block_size = state.block_size
            if block_size > 0:
                first_idx = slice_start // block_size
                last_idx = (slice_end - 1) // block_size
                pieces: list[bytes] = []
                complete = True
                for idx in range(first_idx, last_idx + 1):
                    piece = state.subblocks.get(idx)
                    if piece is None:
                        complete = False
                        break
                    pieces.append(piece)
                if complete:
                    combined = b"".join(pieces)
                    base = first_idx * block_size
                    return combined[slice_start - base:slice_end - base]

            event = state.event
            event.clear()
            await event.wait()

    async def read(
        self,
        file_id: int,
        offset: int,
        length: int,
        file_size: int,
        file_hash: str,
        category: str = "video_chunk",
        readahead: bool = True,
        forward_key: str | None = None,
        *,
        realtime_demand: bool = True,
        use_health_lease: bool = False,
    ) -> bytes:
        """
        Reads a range of bytes from the virtual file.
        Serves cached/progressive data first, then downloads missing chunks via Telegram.
        """
        if forward_key:
            fwd_kwargs: dict[str, Any] = {}
            if not realtime_demand:
                fwd_kwargs["realtime_demand"] = False
            if use_health_lease:
                fwd_kwargs["use_health_lease"] = True
            return await self.read_forwarded(
                forward_key, offset, length, file_size, **fwd_kwargs
            )
        # Guard: DB stores size as REAL, ensure int arithmetic
        file_size = int(file_size)
        offset = int(offset)
        length = int(length)

        if length <= 0:
            return b""

        if offset >= file_size:
            return b""

        # Calculate start and end chunk indices
        start_chunk_idx = offset // self.chunk_size
        end_offset = min(offset + length, file_size)
        end_chunk_idx = (end_offset - 1) // self.chunk_size
        last_chunk_idx = max(0, (file_size - 1) // self.chunk_size) if file_size > 0 else 0
        is_trailer_probe = (
            last_chunk_idx > 0
            and start_chunk_idx == last_chunk_idx
            and length <= 512 * 1024
            and offset >= max(0, file_size - 2 * 1024 * 1024)
        )

        # Seek Detection: Cancel old readaheads if we jumped more than 1 chunk (skip for EOF trailer probes)
        if not is_trailer_probe:
            async with self._state_lock:
                last_requested = self._last_chunk_requested.get(file_id, -1)
                if last_requested != -1 and abs(start_chunk_idx - last_requested) > 1:
                    keys_to_cancel = [k for k in self._active_readaheads.keys() if k[0] == file_id]
                    for k in keys_to_cancel:
                        task = self._active_readaheads[k]
                        if not task.done():
                            task.cancel()
                        del self._active_readaheads[k]
                self._last_chunk_requested[file_id] = end_chunk_idx

        chunk_map: Optional[Dict[int, int]] = None
        warned_empty_map = False

        async def _ensure_chunk_map() -> Dict[int, int]:
            nonlocal chunk_map, warned_empty_map
            if chunk_map is None:
                chunk_map = await self._get_chunk_map(file_id)
                if not chunk_map and not warned_empty_map:
                    logger.warning(f"StreamBuffer.read: chunk_map is empty for file_id={file_id}")
                    warned_empty_map = True
            return chunk_map

        async def _schedule_readahead(from_chunk_idx: int) -> None:
            if not readahead or is_trailer_probe:
                return
            cmap = await _ensure_chunk_map()
            for ra_offset in range(1, 3):
                target_chunk = from_chunk_idx + ra_offset
                if (target_chunk + 1) not in cmap:
                    continue
                cache_key = (file_id, target_chunk)
                lock_key = f"{file_id}_{target_chunk}"
                async with self._state_lock:
                    if (
                        cache_key not in self._cache
                        and cache_key not in self._active_readaheads
                        and lock_key not in self._active_downloads
                    ):
                        task = asyncio.create_task(
                            self._readahead(file_id, target_chunk, file_hash, cmap, category=category)
                        )
                        self._active_readaheads[cache_key] = task

        async def _schedule_hit_readahead(chunk_idx: int) -> None:
            if not readahead or is_trailer_probe:
                return
            if chunk_map is not None:
                await _schedule_readahead(chunk_idx)
            else:
                self._schedule_background_task(_schedule_readahead(chunk_idx))

        async def _read_chunk_slice(chunk_idx: int, slice_start: int, slice_end: int) -> bytes:
            cache_key = (file_id, chunk_idx)
            if slice_end <= slice_start:
                return b""

            # 1. Tier-1 RAM cache hit.
            cached = self._cache.get(cache_key)
            if cached is not None:
                self._cache.move_to_end(cache_key)
                self._cache_timestamps[cache_key] = time.monotonic()
                await _schedule_hit_readahead(chunk_idx)
                return cached[slice_start:slice_end]

            # 2. Tier-2 disk cache hit (partial sub-block for framed chunks or full blob).
            disk_epoch = (self._clear_epoch, self._file_epochs.get(file_id, 0))
            disk_slice, full_disk_chunk = await self._try_disk_chunk_slice(
                file_id, chunk_idx, file_hash, slice_start, slice_end
            )
            if disk_slice is not None:
                if (
                    full_disk_chunk is not None
                    and disk_epoch == (self._clear_epoch, self._file_epochs.get(file_id, 0))
                ):
                    await self._add_to_cache(cache_key, full_disk_chunk)
                await _schedule_hit_readahead(chunk_idx)
                return disk_slice

            # 3. In-flight progressive sub-block download state.
            if self._get_progressive_state(file_id, chunk_idx) is not None:
                try:
                    progressive_slice = await self._try_read_progressive(
                        file_id, chunk_idx, slice_start, slice_end
                    )
                except Exception as exc:
                    logger.debug(
                        "Progressive read fallback for %s/%s: %s", file_id, chunk_idx, exc
                    )
                    progressive_slice = None
                if progressive_slice is not None:
                    await _schedule_hit_readahead(chunk_idx)
                    return progressive_slice

            # 4. Miss: load chunk map and download from Telegram.
            cmap = await _ensure_chunk_map()
            is_progressive_target = (
                self._preview_cache is not None
                and category == "video_chunk"
                and bool(file_hash)
                and bool(cmap)
                and (chunk_idx == 0 or chunk_idx == max(cmap) - 1)
            )
            if is_progressive_target:
                get_chunk_kwargs: dict[str, Any] = {"category": category}
                if not realtime_demand:
                    get_chunk_kwargs["realtime_demand"] = False
                if use_health_lease:
                    get_chunk_kwargs["use_health_lease"] = True
                download_task = asyncio.create_task(
                    self._get_chunk(file_id, chunk_idx, file_hash, cmap, **get_chunk_kwargs)
                )
                self._track_progressive_task(download_task)
                # Give the download task a chance to publish its progressive sub-block state.
                while (
                    not download_task.done()
                    and self._get_progressive_state(file_id, chunk_idx) is None
                ):
                    await asyncio.sleep(0)
                if self._get_progressive_state(file_id, chunk_idx) is not None:
                    try:
                        progressive_slice = await self._try_read_progressive(
                            file_id, chunk_idx, slice_start, slice_end
                        )
                    except Exception as exc:
                        if not download_task.done():
                            await asyncio.gather(download_task, return_exceptions=True)
                        raise exc
                    if progressive_slice is not None:
                        await _schedule_hit_readahead(chunk_idx)
                        return progressive_slice
                chunk_data = await download_task
            else:
                get_chunk_kwargs = {"category": category}
                if not realtime_demand:
                    get_chunk_kwargs["realtime_demand"] = False
                if use_health_lease:
                    get_chunk_kwargs["use_health_lease"] = True
                chunk_data = await self._get_chunk(
                    file_id, chunk_idx, file_hash, cmap, **get_chunk_kwargs
                )
            await _schedule_readahead(chunk_idx)
            clamped_end = min(len(chunk_data), slice_end)
            return chunk_data[slice_start:clamped_end] if slice_start < clamped_end else b""

        if start_chunk_idx == end_chunk_idx:
            chunk_start = start_chunk_idx * self.chunk_size
            expected_chunk_len = min(self.chunk_size, file_size - chunk_start)
            slice_start = max(0, offset - chunk_start)
            slice_end = min(expected_chunk_len, end_offset - chunk_start)
            return await _read_chunk_slice(start_chunk_idx, slice_start, slice_end)

        pieces: list[bytes] = []
        for chunk_idx in range(start_chunk_idx, end_chunk_idx + 1):
            chunk_start = chunk_idx * self.chunk_size
            expected_chunk_len = min(self.chunk_size, file_size - chunk_start)
            slice_start = max(0, offset - chunk_start)
            slice_end = min(expected_chunk_len, end_offset - chunk_start)
            piece = await _read_chunk_slice(chunk_idx, slice_start, slice_end)
            if piece:
                pieces.append(piece)
        return b"".join(pieces)

    async def prewarm_stream(
        self,
        file_id: int,
        file_size: int,
        file_hash: str,
        file_name: str = "",
        category: str = "video_chunk",
        *,
        head_only_subblock: bool = False,
    ) -> None:
        """Prewarm chunk 0 first, then fetch the tail chunk only for moov-after-mdat containers."""
        file_size = int(file_size or 0)
        if file_size <= 0:
            return
        chunk_map = await self._get_chunk_map(file_id)
        if not chunk_map or 1 not in chunk_map:
            return

        last_chunk_idx = max(0, (file_size - 1) // self.chunk_size)
        ext = os.path.splitext(file_name or "")[1].lower()
        tail_eligible = (
            not head_only_subblock
            and last_chunk_idx > 0
            and (last_chunk_idx + 1) in chunk_map
            and ext in _TRAILER_PREWARM_EXTENSIONS
        )

        initial_prefetch_chunks = [0]
        if tail_eligible:
            initial_prefetch_chunks.append(last_chunk_idx)

        if self._get_worker_bot_by_id():
            # When pooled worker bots carry tdrive_worker_id, probe sender metadata via the main
            # account so chunk reads can be routed directly to each chunk's owning uploader bot.
            grouped_raw_ids_for_probe: Dict[int, list[int]] = {}
            for idx in initial_prefetch_chunks:
                msg_id = chunk_map.get(idx + 1)
                if not msg_id:
                    continue
                g_idx, raw_id = utils.decode_global_msg_id(msg_id)
                target_gid = self.shared_state.get_telegram_group_id(g_idx)
                if target_gid is None:
                    continue
                grouped_raw_ids_for_probe.setdefault(int(target_gid), []).append(int(raw_id))
            for target_gid, raw_ids in grouped_raw_ids_for_probe.items():
                await self._prefetch_sender_metadata(target_gid, raw_ids)
        elif len(initial_prefetch_chunks) > 1:
            try:
                candidates = self._select_stream_clients()
                if candidates:
                    client = candidates[0]
                    grouped_raw_ids: Dict[int, list[int]] = {}
                    for idx in initial_prefetch_chunks:
                        msg_id = chunk_map.get(idx + 1)
                        if not msg_id:
                            continue
                        g_idx, raw_id = utils.decode_global_msg_id(msg_id)
                        target_gid = self.shared_state.get_telegram_group_id(g_idx)
                        if target_gid is None:
                            continue
                        grouped_raw_ids.setdefault(int(target_gid), []).append(int(raw_id))
                    for target_gid, raw_ids in grouped_raw_ids.items():
                        if len(raw_ids) <= 1:
                            continue
                        messages = await client.get_messages(target_gid, ids=raw_ids)
                        if messages is None:
                            continue
                        if not isinstance(messages, (list, tuple)):
                            messages = [messages]
                        now = time.monotonic()
                        for raw_id, msg in zip(raw_ids, messages):
                            if msg is None:
                                continue
                            key = (id(client), target_gid, raw_id)
                            self._prefetched_msgs[key] = (now, msg)
                            self._prefetched_msgs.move_to_end(key)
                        while len(self._prefetched_msgs) > self._prefetched_msgs_max:
                            self._prefetched_msgs.popitem(last=False)
            except Exception as prefetch_exc:
                logger.debug("StreamBuffer batched message prefetch skipped: %s", prefetch_exc)

        head_task = asyncio.create_task(
            self._get_chunk(file_id, 0, file_hash, chunk_map, category=category)
        )
        self._persist_sender_hints_background(file_id, chunk_map)

        head_probe_bytes = await self._wait_for_head_probe_bytes(file_id, head_task)
        layout = inspect_mp4_moov_layout(head_probe_bytes) if head_probe_bytes else "unknown"
        tail_task: Optional[asyncio.Task] = None
        should_fetch_tail = (
            tail_eligible
            and not head_only_subblock
            and (
                layout == "moov_after_mdat"
                or (layout == "unknown" and ext in _TRAILER_PREWARM_EXTENSIONS)
            )
        )
        if should_fetch_tail:
            tail_task = asyncio.create_task(
                self._get_chunk(file_id, last_chunk_idx, file_hash, chunk_map, category=category)
            )

        tasks = [head_task] + ([tail_task] if tail_task is not None else [])
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _wait_for_head_probe_bytes(self, file_id: int, head_task: asyncio.Task) -> bytes:
        """Return the first available sub-block (or completed chunk) for MP4 layout inspection."""
        while True:
            state = self._get_progressive_state(file_id, 0)
            if state is not None:
                first_subblock = state.subblocks.get(0)
                if first_subblock:
                    return first_subblock
                if state.error is not None:
                    break
                if state.full_plaintext is not None:
                    return state.full_plaintext[: cr.SUBBLOCK_PLAINTEXT_SIZE]
            if head_task.done():
                break
            if state is None:
                await asyncio.wait({head_task}, return_when=asyncio.FIRST_COMPLETED)
                continue
            event = state.event
            event.clear()
            if (
                state.subblocks.get(0)
                or state.error is not None
                or state.full_plaintext is not None
                or head_task.done()
            ):
                continue
            event_task = asyncio.create_task(event.wait())
            try:
                await asyncio.wait({head_task, event_task}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                if not event_task.done():
                    event_task.cancel()
                await asyncio.gather(event_task, return_exceptions=True)
        if head_task.cancelled():
            return b""
        try:
            head_data = head_task.result()
        except Exception as exc:
            logger.debug("Prewarm head probe failed for file_id=%s: %s", file_id, exc)
            return b""
        return bytes(head_data) if isinstance(head_data, (bytes, bytearray)) else b""

    def _mark_client_cooldown(self, client, seconds: float) -> None:
        """Record per-client FloodWait cooldown timestamp on shared_state."""
        cooldowns = getattr(self.shared_state, "bot_cooldown_until", None)
        if isinstance(cooldowns, dict) and client is not None and seconds > 0:
            until = time.monotonic() + float(seconds)
            if until > cooldowns.get(id(client), 0.0):
                cooldowns[id(client)] = until

    async def _download_chunk_from_candidates(
        self,
        file_id: int,
        chunk_idx: int,
        file_hash: str,
        chunk_map: Dict[int, int],
        category: str,
        *,
        realtime_demand: bool = True,
        use_health_lease: bool = False,
    ) -> bytes:
        """Download and decrypt a single chunk across worker-bot/main candidates with Tier-2 disk caching."""
        msg_id = chunk_map.get(chunk_idx + 1)  # Part nums are 1-based in DB
        if not msg_id:
            raise KeyError(f"Chunk {chunk_idx+1} not found in map for file {file_id}")

        g_idx, raw_id = utils.decode_global_msg_id(msg_id)
        target_gid = self.shared_state.get_telegram_group_id(g_idx)
        logger.debug(f"Buffer: chunk {chunk_idx+1} decoded -> group_index={g_idx}, target={target_gid}")

        # Probe sender metadata in batches for uncached chunks so downloads route to the owning bot.
        if target_gid is not None and self._get_worker_bot_by_id():
            sender_cache = self._get_msg_sender_cache()
            if (int(target_gid), int(raw_id)) not in sender_cache:
                probe_raw_ids = []
                probe_limit = int(getattr(self, "_sender_probe_batch_size", 16))
                first_part_num = chunk_idx + 1
                for part_num in range(first_part_num, first_part_num + probe_limit):
                    probe_msg_id = chunk_map.get(part_num)
                    if not probe_msg_id:
                        continue
                    probe_g_idx, probe_raw_id = utils.decode_global_msg_id(probe_msg_id)
                    if probe_g_idx != g_idx:
                        continue
                    if (int(target_gid), int(probe_raw_id)) not in sender_cache:
                        probe_raw_ids.append(int(probe_raw_id))
                if probe_raw_ids:
                    await self._prefetch_sender_metadata(int(target_gid), probe_raw_ids)
                    self._persist_sender_hints_background(file_id, chunk_map)

        if target_gid is not None:
            candidates = self._select_stream_clients_for_chunk(
                int(target_gid), int(raw_id), use_health_lease=use_health_lease
            )
        else:
            candidates = self._select_stream_clients(use_health_lease=use_health_lease)
        if not candidates:
            raise ConnectionError("Telegram client not connected")

        # Cold-start chunk 0: main_client already holds the prefetched message from sender probing.
        shared_state = getattr(self, "shared_state", None)
        main_client = getattr(shared_state, "client", None) if shared_state is not None else None
        if (
            chunk_idx == 0
            and target_gid is not None
            and main_client is not None
            and self._is_client_usable(main_client)
        ):
            prefetch_key = (id(main_client), int(target_gid), int(raw_id))
            prefetch_entry = self._prefetched_msgs.get(prefetch_key)
            if (
                prefetch_entry is not None
                and (time.monotonic() - prefetch_entry[0]) <= self._prefetched_msgs_ttl
            ):
                candidates = [main_client] + [c for c in candidates if c is not main_client]

        decrypted_data = None
        last_exc: Exception | None = None
        port = self._get_metadata_port()
        progressive_state = self._get_progressive_state(file_id, chunk_idx)
        demand_ctx = (
            self._realtime_demand("stream_chunk")
            if realtime_demand
            else contextlib.nullcontext()
        )
        async with demand_ctx:
            for attempt_idx, client in enumerate(candidates):
                client_name = getattr(client, 'tdrive_worker_name', 'Main_Account')
                has_fallback = attempt_idx < len(candidates) - 1
                policy = (1, 0.0) if has_fallback else (2, 15.0)
                token = port.set_chunk_retry_policy(policy)
                try:
                    if self._preview_cache is not None:
                        prefetched_msg = None
                        cache_key = (id(client), target_gid, raw_id)
                        prefetch_entry = self._prefetched_msgs.pop(cache_key, None)
                        if prefetch_entry is not None:
                            cached_at, cached_msg = prefetch_entry
                            if (time.monotonic() - cached_at) <= self._prefetched_msgs_ttl:
                                prefetched_msg = cached_msg

                        encrypted_data = None
                        progressive_plain = None
                        use_progressive = (
                            category == "video_chunk"
                            and bool(chunk_map)
                            and (chunk_idx == 0 or chunk_idx == max(chunk_map) - 1)
                            and port.supports_progressive_download()
                        )
                        if use_progressive:
                            def _on_subblock(sub_idx: int, plain_slice: bytes) -> None:
                                if progressive_state is not None:
                                    progressive_state.add_subblock(sub_idx, plain_slice)

                            try:
                                encrypted_data, progressive_plain = await port.download_chunk_progressive(
                                    client,
                                    target_gid,
                                    raw_id,
                                    port.derive_chunk_key(file_hash),
                                    prefetched_msg=prefetched_msg,
                                    on_subblock=_on_subblock if progressive_state is not None else None,
                                    file_hash=file_hash,
                                )
                            except asyncio.CancelledError:
                                raise
                            except Exception as prog_exc:
                                logger.debug(
                                    "Progressive chunk download fallback for %s/%s: %s",
                                    file_id,
                                    chunk_idx,
                                    prog_exc,
                                )
                                encrypted_data, progressive_plain = None, None
                        if encrypted_data is None:
                            encrypted_data = await port.download_encrypted_chunk(
                                client, target_gid, raw_id, prefetched_msg=prefetched_msg
                            )
                        if not encrypted_data:
                            last_exc = None
                            raise IOError(f"Empty encrypted chunk from {client_name}")
                        if progressive_plain is not None:
                            decrypted_data = progressive_plain
                        else:
                            decrypted_data = await asyncio.to_thread(
                                port.decrypt_chunk, encrypted_data, file_hash
                            )
                        # Store raw Telegram ciphertext directly on disk asynchronously (zero re-encryption)
                        cache_ref = self._preview_cache

                        async def _persist_chunk_bg(
                            _cache_ref=cache_ref,
                            _encrypted_data=encrypted_data,
                            _decrypted_len=len(cast(bytes, decrypted_data)),
                        ):
                            try:
                                await asyncio.to_thread(
                                    _cache_ref.put_chunk,
                                    file_id, chunk_idx, _encrypted_data, category, file_hash, _decrypted_len,
                                )
                            except Exception as cache_exc:
                                logger.debug("Background chunk cache write skipped for %s/%s: %s", file_id, chunk_idx, cache_exc)

                        ss = self.shared_state
                        if callable(getattr(type(ss), 'create_background_task', None)):
                            ss.create_background_task(_persist_chunk_bg())
                        else:
                            await _persist_chunk_bg()
                    else:
                        decrypted_data = await port.download_data_as_bytes(
                            client, target_gid, [raw_id], file_hash
                        )
                        if not decrypted_data:
                            last_exc = None
                            raise IOError(f"Empty decrypted chunk from {client_name}")
                    last_exc = None
                    break
                except asyncio.CancelledError:
                    raise
                except FloodWaitError as fw:
                    decrypted_data = None
                    last_exc = fw
                    self._mark_client_cooldown(client, fw.seconds)
                    logger.warning(
                        f"Buffer: {client_name} hit FloodWait ({fw.seconds}s) on chunk {chunk_idx+1}; failing over."
                    )
                except Exception as dl_err:
                    decrypted_data = None
                    last_exc = dl_err
                    logger.warning(
                        f"Buffer: chunk {chunk_idx+1} download failed on {client_name} "
                        f"(attempt {attempt_idx + 1}/{len(candidates)}): {dl_err}"
                    )
                finally:
                    port.reset_chunk_retry_policy(token)

        if not decrypted_data:
            if progressive_state is not None and last_exc is not None:
                progressive_state.set_error(last_exc)
            logger.error(f"Buffer: failed to download chunk {chunk_idx+1} for file {file_id}")
            if last_exc is not None:
                raise last_exc
            raise IOError(f"Failed to download chunk {chunk_idx+1} for file {file_id}")
        return decrypted_data

    def _track_progressive_task(self, task: asyncio.Task) -> None:
        """Retain a strong reference to a progressive download task and consume late errors."""
        tasks = getattr(self, "_progressive_tasks", None)
        if not isinstance(tasks, set):
            tasks = set()
            self._progressive_tasks = tasks
        tasks.add(task)

        def _on_done(done_task: asyncio.Task) -> None:
            tasks.discard(done_task)
            if not done_task.cancelled():
                try:
                    done_task.exception()
                except Exception:
                    pass

        task.add_done_callback(_on_done)

    async def _get_chunk(
        self,
        file_id: int,
        chunk_idx: int,
        file_hash: str,
        chunk_map: Dict[int, int],
        category: str = "video_chunk",
        *,
        realtime_demand: bool = True,
        use_health_lease: bool = False,
    ) -> bytes:
        cache_key = (file_id, chunk_idx)

        # 1. Check Tier 1 Memory Cache
        if cache_key in self._cache:
            self._cache.move_to_end(cache_key)
            self._cache_timestamps[cache_key] = time.monotonic()
            return self._cache[cache_key]

        # Use a Future to prevent multiple downloads of the same chunk without leaking memory
        lock_key = f"{file_id}_{chunk_idx}"
        while lock_key in self._active_downloads:
            existing_fut = self._active_downloads[lock_key]
            try:
                data = await existing_fut
                if data:
                    return data
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.debug(f"In-flight chunk download wait failed for {lock_key}: {e}")
                if existing_fut.done():
                    break

        chunk_epoch = (self._clear_epoch, self._file_epochs.get(file_id, 0))
        loop = asyncio.get_running_loop()
        download_future = loop.create_future()
        # Prevent "Future exception was never retrieved" warnings when waiters cancel or exit early
        download_future.add_done_callback(lambda f: f.exception() if not f.cancelled() else None)
        self._active_downloads[lock_key] = download_future

        progressive_state: Optional[_ProgressiveChunkState] = None
        is_progressive_chunk = (
            self._preview_cache is not None
            and category == "video_chunk"
            and bool(file_hash)
            and bool(chunk_map)
            and (chunk_idx == 0 or chunk_idx == max(chunk_map) - 1)
        )
        if is_progressive_chunk:
            progressive_state = _ProgressiveChunkState(file_id, chunk_idx)
            self._get_progressive_chunks_map()[(file_id, chunk_idx)] = progressive_state

        try:
            # 2. Check Tier 2 Encrypted Disk Cache before hitting Telegram
            if self._preview_cache is not None and file_hash:
                disk_data = await asyncio.to_thread(
                    self._preview_cache.get_chunk, file_id, chunk_idx, file_hash
                )
                if isinstance(disk_data, (bytes, bytearray)):
                    disk_bytes = bytes(disk_data)
                    if progressive_state is not None:
                        progressive_state.set_complete(disk_bytes)
                    if (self._clear_epoch, self._file_epochs.get(file_id, 0)) == chunk_epoch:
                        await self._add_to_cache(cache_key, disk_bytes)
                    if not download_future.done():
                        download_future.set_result(disk_bytes)
                    return disk_bytes

            # 3. Download and Decrypt from Telegram
            dl_kwargs: dict[str, Any] = {}
            if not realtime_demand:
                dl_kwargs["realtime_demand"] = False
            if use_health_lease:
                dl_kwargs["use_health_lease"] = True
            decrypted_data = await self._download_chunk_from_candidates(
                file_id, chunk_idx, file_hash, chunk_map, category, **dl_kwargs
            )
            if progressive_state is not None:
                progressive_state.set_complete(decrypted_data)

            # 4. Update Memory Cache only if the buffer/file has not been invalidated mid-flight
            if (self._clear_epoch, self._file_epochs.get(file_id, 0)) == chunk_epoch:
                await self._add_to_cache(cache_key, decrypted_data)
            if not download_future.done():
                download_future.set_result(decrypted_data)
            return decrypted_data

        except asyncio.CancelledError:
            if progressive_state is not None and progressive_state.error is None:
                progressive_state.set_error(RuntimeError(f"Progressive chunk download cancelled for {lock_key}"))
            if not download_future.done():
                download_future.set_exception(RuntimeError(f"In-flight chunk download cancelled for {lock_key}"))
            raise
        except Exception as e:
            if progressive_state is not None and progressive_state.error is None:
                progressive_state.set_error(e)
            if not download_future.done():
                download_future.set_exception(e)
            raise

        finally:
            if self._active_downloads.get(lock_key) is download_future:
                self._active_downloads.pop(lock_key, None)
            if progressive_state is not None:
                states = self._get_progressive_chunks_map()
                if states.get((file_id, chunk_idx)) is progressive_state:
                    states.pop((file_id, chunk_idx), None)

    async def _add_to_cache(self, key, data):
        async with self._state_lock:
            if len(data) > self.cache_capacity:
                return
            if key in self._cache:
                self.current_cache_size -= len(self._cache[key])
            self._cache[key] = data
            self._cache_timestamps[key] = time.monotonic()
            self.current_cache_size += len(data)
            self._cache.move_to_end(key)

            # Evict while preferring non-head chunks unless head chunks exceed their quota share.
            while self.current_cache_size > self.cache_capacity and self._cache:
                head_cap = int(self.cache_capacity * _HEAD_CHUNK_RAM_QUOTA_RATIO)
                head_total = sum(
                    len(v) for k, v in self._cache.items() if k[1] == 0
                )
                victim_key = None
                if head_total <= head_cap:
                    for k in self._cache.keys():
                        if k[1] != 0:
                            victim_key = k
                            break
                if victim_key is None:
                    victim_key = next(iter(self._cache.keys()))
                victim = self._cache.pop(victim_key)
                self._cache_timestamps.pop(victim_key, None)
                self.current_cache_size -= len(victim)

    def invalidate_file(self, file_id: int) -> None:
        """Evict cached chunks and cancel active readahead tasks for a deleted file."""
        self._file_epochs[file_id] = self._file_epochs.get(file_id, 0) + 1
        for key in [k for k in self._active_readaheads.keys() if k[0] == file_id]:
            task = self._active_readaheads.pop(key, None)
            if task and not task.done():
                task.cancel()
        states = getattr(self, "_progressive_chunks", None)
        if isinstance(states, dict):
            for key in [k for k in states.keys() if k[0] == file_id]:
                state = states.pop(key, None)
                if state is not None:
                    state.set_error(RuntimeError("StreamBuffer file invalidated"))
        for key in [k for k in self._cache.keys() if k[0] == file_id]:
            val = self._cache.pop(key, None)
            self._cache_timestamps.pop(key, None)
            if val is not None:
                self.current_cache_size = max(0, self.current_cache_size - len(val))
        self._last_chunk_requested.pop(file_id, None)
        self._chunk_map_cache.pop(file_id, None)

    @staticmethod
    def _is_client_usable(client) -> bool:
        """Return True if client is usable, closing unawaited AsyncMock coroutines safely in tests."""
        if not client:
            return False
        checker = getattr(client, 'is_connected', None)
        if checker is None:
            return True
        res = checker()
        if asyncio.iscoroutine(res):
            res.close()
            return True
        return bool(res)

    def _get_msg_sender_cache(self) -> OrderedDict:
        """Return the initialized sender metadata LRU cache (safe for __new__ stubs)."""
        cache = getattr(self, "_msg_sender_cache", None)
        if not isinstance(cache, OrderedDict):
            cache = OrderedDict()
            self._msg_sender_cache = cache
        return cache

    def _get_worker_bot_by_id(self) -> Dict[int, Any]:
        """Map positive tdrive_worker_id values to connected pooled worker bot clients."""
        shared_state = getattr(self, "shared_state", None)
        raw_pool = getattr(shared_state, "clients_pool", None) if shared_state is not None else None
        if not isinstance(raw_pool, (list, tuple)):
            return {}
        bot_by_id: Dict[int, Any] = {}
        for bot in raw_pool:
            if not bot or not self._is_client_usable(bot):
                continue
            worker_id = getattr(bot, "tdrive_worker_id", None)
            if isinstance(worker_id, int) and not isinstance(worker_id, bool) and worker_id > 0:
                bot_by_id[worker_id] = bot
        return bot_by_id

    def _cache_msg_sender(
        self,
        target_gid: int,
        raw_id: int,
        sender_id: Optional[int],
        is_bot_sender: bool = False,
    ) -> None:
        """Store and bound (target_gid, raw_id) sender metadata in the LRU cache."""
        cache = self._get_msg_sender_cache()
        key = (int(target_gid), int(raw_id))
        cache[key] = (sender_id, bool(is_bot_sender))
        cache.move_to_end(key)
        max_entries = int(getattr(self, "_msg_sender_cache_max", 2048))
        while len(cache) > max_entries:
            cache.popitem(last=False)

    @staticmethod
    def _extract_positive_int(value: Any) -> Optional[int]:
        """Return value only when it is a positive integer (excluding booleans)."""
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return value
        return None

    async def _prefetch_sender_metadata(self, target_gid: int, raw_ids: list[int]) -> None:
        """Batch-probe message sender metadata via main_client to enable owner-bot routing."""
        if target_gid is None or not raw_ids or not self._get_worker_bot_by_id():
            return
        shared_state = getattr(self, "shared_state", None)
        main_client = getattr(shared_state, "client", None) if shared_state is not None else None
        if main_client is None or not self._is_client_usable(main_client) or not callable(getattr(main_client, "get_messages", None)):
            return

        sender_cache = self._get_msg_sender_cache()
        batch_max = int(getattr(self, "_sender_probe_batch_size", 16))
        uncached_ids = []
        seen = set()
        for raw_id in raw_ids:
            if not isinstance(raw_id, int) or isinstance(raw_id, bool):
                continue
            key = (int(target_gid), int(raw_id))
            if key in sender_cache or int(raw_id) in seen:
                continue
            seen.add(int(raw_id))
            uncached_ids.append(int(raw_id))
            if len(uncached_ids) >= batch_max:
                break
        if not uncached_ids:
            return

        try:
            messages = await main_client.get_messages(int(target_gid), ids=uncached_ids)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug(
                "StreamBuffer sender metadata probe skipped for group=%s (%d ids): %s",
                target_gid,
                len(uncached_ids),
                exc,
            )
            return

        if messages is None:
            return
        if not isinstance(messages, (list, tuple)):
            messages = [messages]

        prefetched = getattr(self, "_prefetched_msgs", None)
        now = time.monotonic()
        prefetched_max = int(getattr(self, "_prefetched_msgs_max", 64))
        for msg in messages:
            if msg is None:
                continue
            msg_id = getattr(msg, "id", None)
            if not (isinstance(msg_id, int) and not isinstance(msg_id, bool) and msg_id > 0):
                continue
            sender_id = self._extract_positive_int(getattr(msg, "sender_id", None))
            if sender_id is None:
                sender_id = self._extract_positive_int(
                    getattr(getattr(msg, "from_id", None), "user_id", None)
                )
            is_bot_sender = getattr(getattr(msg, "sender", None), "bot", None) is True
            self._cache_msg_sender(int(target_gid), int(msg_id), sender_id, is_bot_sender=is_bot_sender)
            if isinstance(prefetched, OrderedDict):
                pref_key = (id(main_client), int(target_gid), int(msg_id))
                prefetched[pref_key] = (now, msg)
                prefetched.move_to_end(pref_key)
                while len(prefetched) > prefetched_max:
                    prefetched.popitem(last=False)

    def _select_stream_clients_for_chunk(
        self, target_gid: int, raw_id: int, *, use_health_lease: bool = False
    ) -> list:
        """Select stream candidate clients for one chunk, respecting health lease routing."""
        if use_health_lease:
            leased = self._get_usable_health_leased_clients()
            if leased:
                return leased
        bot_by_id = self._get_worker_bot_by_id()
        sender_cache = self._get_msg_sender_cache()
        key = (int(target_gid), int(raw_id))
        entry = sender_cache.get(key)
        if entry is None or not bot_by_id:
            return self._select_stream_clients(use_health_lease=use_health_lease)
        sender_cache.move_to_end(key)
        sender_id, is_bot_sender = entry

        shared_state = getattr(self, "shared_state", None)
        main_client = getattr(shared_state, "client", None) if shared_state is not None else None
        main_usable = self._is_client_usable(main_client)
        main_user_id = self._extract_positive_int(getattr(main_client, "_self_id", None))

        if sender_id is not None and sender_id in bot_by_id:
            owner_bot = bot_by_id[sender_id]
            cooldowns = getattr(shared_state, "bot_cooldown_until", None)
            owner_healthy = (
                not isinstance(cooldowns, dict)
                or cooldowns.get(id(owner_bot), 0.0) <= time.monotonic()
            )
            if owner_healthy or not main_usable:
                candidates = [owner_bot]
                if main_usable and main_client is not owner_bot:
                    candidates.append(main_client)
                return candidates
            if main_client is owner_bot:
                return [owner_bot]
            return [main_client, owner_bot]

        if is_bot_sender or (sender_id is not None and main_user_id is not None and sender_id != main_user_id):
            if main_usable:
                return [main_client]
            return self._select_stream_clients(use_health_lease=use_health_lease)

        return self._select_stream_clients(use_health_lease=use_health_lease)

    def _get_usable_health_leased_clients(self) -> list:
        """Return usable clients currently leased by health maintenance (if any)."""
        lease = getattr(self.shared_state, "health_client_lease", None)
        getter = getattr(lease, "get_leased_clients", None)
        if not callable(getter):
            return []
        try:
            return [c for c in (getter() or ()) if self._is_client_usable(c)]
        except Exception:
            return []

    def _select_stream_clients(self, *, use_health_lease: bool = False) -> list:
        """Select up to 3 healthy candidate clients for streaming, respecting health lease."""
        if use_health_lease:
            leased = self._get_usable_health_leased_clients()
            if leased:
                return leased[:3]

        bot_ordered = []
        raw_pool = getattr(self.shared_state, 'clients_pool', None)
        if isinstance(raw_pool, (list, tuple)):
            worker_bots = [bot for bot in raw_pool if self._is_client_usable(bot)]
            lease = getattr(self.shared_state, "health_client_lease", None)
            get_reserved = getattr(lease, "get_reserved_client_ids", None)
            reserved_ids: frozenset[int] = frozenset()
            if callable(get_reserved):
                try:
                    reserved_ids = frozenset(get_reserved() or ())
                except Exception:
                    reserved_ids = frozenset()
            if reserved_ids:
                # Normal user playback prefers unreserved workers first to avoid fighting health jobs.
                unreserved = [bot for bot in worker_bots if id(bot) not in reserved_ids]
                if unreserved:
                    worker_bots = unreserved
            if worker_bots:
                offset = next(self._client_rr_counter) % len(worker_bots)
                bot_ordered.extend(worker_bots[offset:] + worker_bots[:offset])

        main_client = getattr(self.shared_state, 'client', None)
        main_usable = self._is_client_usable(main_client)

        cooldowns = getattr(self.shared_state, "bot_cooldown_until", None)
        now = time.monotonic()

        def _is_healthy(candidate) -> bool:
            return not isinstance(cooldowns, dict) or cooldowns.get(id(candidate), 0.0) <= now

        healthy_bots = [c for c in bot_ordered if _is_healthy(c)]
        selected = healthy_bots[:2]
        if main_usable and _is_healthy(main_client) and main_client not in selected:
            selected.append(main_client)
        elif len(healthy_bots) > 2:
            selected.extend(healthy_bots[2:3])
        if selected:
            return selected

        fallback = bot_ordered[:2]
        if main_usable and main_client not in fallback:
            fallback.append(main_client)
        elif len(bot_ordered) > 2:
            fallback.extend(bot_ordered[2:3])
        return fallback

    def evict_idle(self, max_idle_seconds: float = 300.0) -> int:
        """Evict buffered chunks not accessed within max_idle_seconds from memory."""
        now = time.monotonic()
        stale_keys = [
            key for key, ts in self._cache_timestamps.items()
            if (now - ts) >= max_idle_seconds and key not in self._active_readaheads
        ]
        for key in stale_keys:
            val = self._cache.pop(key, None)
            self._cache_timestamps.pop(key, None)
            if val is not None:
                self.current_cache_size = max(0, self.current_cache_size - len(val))
        return len(stale_keys)

    def cancel_readaheads(self, file_id: Optional[int] = None) -> None:
        """Cancel active readahead tasks for a specific file_id (or all) without evicting cached chunks."""
        for key in list(self._active_readaheads.keys()):
            if file_id is None or key[0] == file_id:
                task = self._active_readaheads.pop(key, None)
                if task and not task.done():
                    task.cancel()

    def clear(self) -> None:
        """Cancel all readahead tasks, fail pending downloads, and release buffered chunks from memory."""
        self._clear_epoch += 1
        self.cancel_readaheads()
        for fut in list(self._active_downloads.values()):
            if fut and not fut.done():
                fut.set_exception(RuntimeError("StreamBuffer cleared"))
        self._active_downloads.clear()
        for fut in list(self._active_map_fetches.values()):
            if fut and not fut.done():
                fut.set_exception(RuntimeError("StreamBuffer cleared"))
        self._active_map_fetches.clear()
        states = getattr(self, "_progressive_chunks", None)
        if isinstance(states, dict):
            for state in states.values():
                state.set_error(RuntimeError("StreamBuffer cleared"))
            states.clear()
        self._cache.clear()
        self._cache_timestamps.clear()
        self._last_chunk_requested.clear()
        self._chunk_map_cache.clear()
        self._prefetched_msgs.clear()
        sender_cache = getattr(self, "_msg_sender_cache", None)
        if sender_cache is not None:
            sender_cache.clear()
        self.current_cache_size = 0

    async def _readahead(
        self,
        file_id: int,
        chunk_idx: int,
        file_hash: str,
        chunk_map: Dict[int, int],
        category: str = "video_chunk",
    ):
        """Preloads the next chunk in background."""
        cache_key = (file_id, chunk_idx)
        current_task = asyncio.current_task()
        async with self._state_lock:
            if cache_key in self._cache:
                if self._active_readaheads.get(cache_key) is current_task:
                    self._active_readaheads.pop(cache_key, None)
                return # Already cached

        try:
            # Check if this chunk actually exists
            if (chunk_idx + 1) not in chunk_map:
                async with self._state_lock:
                    if self._active_readaheads.get(cache_key) is current_task:
                        self._active_readaheads.pop(cache_key, None)
                return

            await self._get_chunk(file_id, chunk_idx, file_hash, chunk_map, category=category)
        except asyncio.CancelledError:
            logger.debug(f"Readahead task cancelled for chunk {chunk_idx} of file {file_id}")
        except Exception as e:
            logger.debug(f"Readahead task skipped for chunk {chunk_idx} of file {file_id}: {e}")
        finally:
            async with self._state_lock:
                if self._active_readaheads.get(cache_key) is current_task:
                    self._active_readaheads.pop(cache_key, None)

    async def _load_persisted_sender_hints(self, file_id: int) -> None:
        """Hydrate sender routing hints from the local encrypted chunk-map cache when warm."""
        preview_cache = self._get_preview_cache()
        if preview_cache is None:
            return
        getter = getattr(preview_cache, "get_chunk_map", None)
        if not callable(getter):
            return
        shared_state = getattr(self, "shared_state", None)
        api_id = getattr(shared_state, "api_id", None) if shared_state is not None else None
        if api_id is None:
            return
        map_msg_id = await self._resolve_file_map_msg_id(file_id)
        if not map_msg_id:
            return
        try:
            persisted = await asyncio.to_thread(getter, int(map_msg_id), int(api_id))
        except Exception as exc:
            logger.debug("Persisted sender hint lookup skipped for file_id=%s: %s", file_id, exc)
            return
        if (
            isinstance(persisted, tuple)
            and len(persisted) == 2
            and isinstance(persisted[1], dict)
        ):
            self._hydrate_sender_hints(persisted[1])

    async def _get_chunk_map(self, file_id: int) -> Dict[int, int]:
        """
        Returns { part_num: message_id } for the given file_id via MetadataManager (cached per file_id).
        """
        if file_id in self._chunk_map_cache:
            self._chunk_map_cache.move_to_end(file_id)
            return self._chunk_map_cache[file_id]

        while file_id in self._active_map_fetches:
            existing_fut = self._active_map_fetches[file_id]
            try:
                return await existing_fut
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug(f"In-flight chunk map fetch wait failed for file {file_id}: {exc}")
                if existing_fut.done():
                    break

        if not self.shared_state.metadata_manager:
            logger.error("MetadataManager not initialized in SharedState.")
            return {}

        loop = asyncio.get_running_loop()
        fetch_future = loop.create_future()
        fetch_future.add_done_callback(lambda f: f.exception() if not f.cancelled() else None)
        self._active_map_fetches[file_id] = fetch_future
        fetch_epoch = (self._clear_epoch, self._file_epochs.get(file_id, 0))

        try:
            client = await self._get_metadata_port().ensure_client_connected(self.shared_state)
            if not client:
                logger.warning(f"_get_chunk_map: client not connected for file_id={file_id}")
                if not fetch_future.done():
                    fetch_future.set_result({})
                return {}

            chunks = await self.shared_state.metadata_manager.get_file_chunks(
                client, self.shared_state.api_id, file_id
            )
            if not chunks:
                logger.warning(f"_get_chunk_map: get_file_chunks returned empty for file_id={file_id}")

            # chunks is list of [part_num, message_id, part_hash]
            result = {c[0]: c[1] for c in chunks}
            if result:
                await self._load_persisted_sender_hints(file_id)
            if result and (self._clear_epoch, self._file_epochs.get(file_id, 0)) == fetch_epoch:
                if len(self._chunk_map_cache) >= self._chunk_map_cache_limit:
                    self._chunk_map_cache.popitem(last=False)
                self._chunk_map_cache[file_id] = result
            if not fetch_future.done():
                fetch_future.set_result(result)
            return result
        except asyncio.CancelledError:
            if not fetch_future.done():
                fetch_future.set_exception(RuntimeError(f"Chunk map fetch cancelled for file {file_id}"))
            raise
        except Exception as e:
            logger.error(f"Failed to get chunk map for file {file_id}: {e}")
            if not fetch_future.done():
                fetch_future.set_result({})
            return {}
        finally:
            if self._active_map_fetches.get(file_id) is fetch_future:
                self._active_map_fetches.pop(file_id, None)
