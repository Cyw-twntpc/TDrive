import asyncio
import contextlib
import inspect
import itertools
import logging
import os
import time
from collections import OrderedDict
from typing import Any, Dict, Optional, Tuple

from core_app.application.preview.chunk_fetcher import (
    ProgressiveChunkFetcher,
    _ProgressiveChunkState,
)
from core_app.application.preview.forwarded_stream_reader import ForwardedStreamReader
from core_app.application.preview.ports import MediaChunkMetadataPort
from core_app.infrastructure.local_fs import file_processor as fp
from core_app.infrastructure.local_fs.mp4_faststart import inspect_mp4_moov_layout
from core_app.core import crypto_handler as cr, utils

logger = logging.getLogger(__name__)

# Containers that frequently place moov/seek tables at EOF and trigger immediate tail probes on open.
_TRAILER_PREWARM_EXTENSIONS = frozenset({".mp4", ".mov", ".m4v", ".m4a"})
_HEAD_CHUNK_RAM_QUOTA_RATIO = 0.40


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
        self._chunk_meta_cache: OrderedDict[int, Dict[str, Any]] = OrderedDict()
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
        self._chunk_fetcher = ProgressiveChunkFetcher(self)
        self._forwarded_reader = ForwardedStreamReader(self)
        # Short-lived LRU cache of get_messages results prefetched during prewarm_stream.
        self._prefetched_msgs: OrderedDict[tuple[int, int, int], tuple[float, object]] = OrderedDict()
        self._prefetched_msgs_max = 64
        self._prefetched_msgs_ttl = 30.0
        self._msg_sender_cache_max = 2048
        self._sender_probe_batch_size = 16

    def _get_chunk_fetcher(self) -> ProgressiveChunkFetcher:
        fetcher = getattr(self, "_chunk_fetcher", None)
        if fetcher is None:
            fetcher = ProgressiveChunkFetcher(self)
            self._chunk_fetcher = fetcher
        return fetcher

    def _get_forwarded_reader(self) -> ForwardedStreamReader:
        reader = getattr(self, "_forwarded_reader", None)
        if reader is None:
            reader = ForwardedStreamReader(self)
            self._forwarded_reader = reader
        return reader

    @property
    def _msg_sender_cache(self) -> OrderedDict:
        return self._get_chunk_fetcher().msg_sender_cache

    @property
    def _forwarded_msg_cache(self) -> OrderedDict:
        return self._get_forwarded_reader().forwarded_msg_cache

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
    ) -> bytes:
        """Delegate forwarded Telegram byte-range reads to ForwardedStreamReader."""
        return await self._get_forwarded_reader().read_forwarded(
            forward_key,
            offset,
            length,
            file_size,
            realtime_demand=realtime_demand,
        )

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
        """Hydrate both StreamBuffer and client_hub sender caches from persisted local hints."""
        if not isinstance(sender_hints, dict):
            return
        shared_state = getattr(self, "shared_state", None)
        client_hub = ProgressiveChunkFetcher._get_real_client_hub(shared_state)
        for raw_key, value in sender_hints.items():
            parsed = self._parse_sender_hint_key(raw_key)
            if parsed is None or not isinstance(value, (list, tuple)) or len(value) < 2:
                continue
            sender_id, is_bot_sender = value[0], bool(value[1])
            if sender_id is not None and (isinstance(sender_id, bool) or not isinstance(sender_id, int)):
                sender_id = None
            self._cache_msg_sender(parsed[0], parsed[1], sender_id, is_bot_sender=is_bot_sender)
            if client_hub is not None:
                client_hub.sender_cache.put(
                    parsed[0], parsed[1], sender_id, is_bot_sender=is_bot_sender
                )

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
    ) -> bytes:
        """
        Reads a range of bytes from the virtual file.
        Serves cached/progressive data first, then downloads missing chunks via Telegram.
        """
        if forward_key:
            fwd_kwargs: dict[str, Any] = {}
            if not realtime_demand:
                fwd_kwargs["realtime_demand"] = False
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
                from core_app.infrastructure.telegram.client_hub import ClientPriority

                map_prio = (
                    ClientPriority.P1_INTERACTIVE_UI
                    if realtime_demand
                    else ClientPriority.P5_BACKGROUND_MAINTENANCE
                )
                map_group = (
                    f"stream:active:{file_id}" if realtime_demand else f"stream:bg:{file_id}"
                )
                chunk_map = await self._get_chunk_map(
                    file_id, priority=map_prio, cancel_group=map_group
                )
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
            meta_cache = getattr(self, "_chunk_meta_cache", None)
            chunk_meta = meta_cache.get(file_id) if isinstance(meta_cache, dict) else None
            is_progressive_target = self._is_progressive_chunk_target(
                file_id, chunk_idx, cmap, category, file_hash, chunk_meta=chunk_meta
            )
            from core_app.infrastructure.telegram.client_hub import ClientPriority

            read_priority = (
                ClientPriority.P1_INTERACTIVE_UI
                if realtime_demand
                else ClientPriority.P5_BACKGROUND_MAINTENANCE
            )
            read_cancel_group = (
                f"stream:active:{file_id}" if realtime_demand else f"stream:bg:{file_id}"
            )
            if is_progressive_target:
                get_chunk_kwargs: dict[str, Any] = {
                    "category": category,
                    "priority": read_priority,
                    "cancel_group": read_cancel_group,
                }
                if not realtime_demand:
                    get_chunk_kwargs["realtime_demand"] = False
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
                get_chunk_kwargs = {
                    "category": category,
                    "priority": read_priority,
                    "cancel_group": read_cancel_group,
                }
                if not realtime_demand:
                    get_chunk_kwargs["realtime_demand"] = False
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
        """Prewarm chunk 0 first, then fetch the tail chunk using persisted moov metadata or probe."""
        file_size = int(file_size or 0)
        if file_size <= 0:
            return
        chunk_map, chunk_meta = await self._get_chunk_map_and_meta(file_id)
        if not chunk_map or 1 not in chunk_map:
            return

        known_moov = chunk_meta.get("moov") if isinstance(chunk_meta, dict) else None
        last_chunk_idx = max(0, (file_size - 1) // self.chunk_size)
        ext = os.path.splitext(file_name or "")[1].lower()
        tail_eligible = (
            not head_only_subblock
            and last_chunk_idx > 0
            and (last_chunk_idx + 1) in chunk_map
            and ext in _TRAILER_PREWARM_EXTENSIONS
        )
        if known_moov in ("faststart", "non_mp4"):
            tail_eligible = False

        initial_prefetch_chunks = [0]
        if tail_eligible:
            initial_prefetch_chunks.append(last_chunk_idx)

        from core_app.infrastructure.telegram.client_hub import ClientPriority

        prewarm_group = f"stream:prewarm:{file_id}"
        prewarm_prio = ClientPriority.P2_REALTIME_PREFETCH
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
                await self._prefetch_sender_metadata(
                    target_gid,
                    raw_ids,
                    priority=prewarm_prio,
                    cancel_group=prewarm_group,
                )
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

        try:
            head_task = asyncio.create_task(
                self._get_chunk(
                    file_id,
                    0,
                    file_hash,
                    chunk_map,
                    category=category,
                    priority=prewarm_prio,
                    cancel_group=prewarm_group,
                )
            )
            self._persist_sender_hints_background(file_id, chunk_map)

            tail_task: Optional[asyncio.Task] = None
            if known_moov in ("faststart", "non_mp4"):
                pass
            elif known_moov == "moov_after_mdat" and tail_eligible:
                tail_task = asyncio.create_task(
                    self._get_chunk(
                        file_id,
                        last_chunk_idx,
                        file_hash,
                        chunk_map,
                        category=category,
                        priority=prewarm_prio,
                        cancel_group=prewarm_group,
                    )
                )
            else:
                head_probe_bytes = await self._wait_for_head_probe_bytes(file_id, head_task)
                layout = inspect_mp4_moov_layout(head_probe_bytes) if head_probe_bytes else "unknown"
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
                        self._get_chunk(
                            file_id,
                            last_chunk_idx,
                            file_hash,
                            chunk_map,
                            category=category,
                            priority=prewarm_prio,
                            cancel_group=prewarm_group,
                        )
                    )

            tasks = [head_task] + ([tail_task] if tail_task is not None else [])
            await asyncio.gather(*tasks, return_exceptions=True)
        except asyncio.CancelledError:
            for t in (locals().get("head_task"), locals().get("tail_task")):
                if t is not None and not t.done():
                    t.cancel()
            hub = getattr(self.shared_state, "client_hub", None)
            if hub is not None and callable(getattr(hub, "cancel_group", None)):
                hub.cancel_group(prewarm_group, reason="prewarm_cancelled")
            raise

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
        self._get_chunk_fetcher().mark_client_cooldown(client, seconds)

    async def _download_chunk_from_candidates(
        self,
        file_id: int,
        chunk_idx: int,
        file_hash: str,
        chunk_map: Dict[int, int],
        category: str,
        *,
        realtime_demand: bool = True,
        priority: Any = None,
        cancel_group: Optional[str] = None,
    ) -> bytes:
        return await self._get_chunk_fetcher().download_chunk_from_candidates(
            file_id,
            chunk_idx,
            file_hash,
            chunk_map,
            category,
            realtime_demand=realtime_demand,
            priority=priority,
            cancel_group=cancel_group,
        )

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
        priority: Any = None,
        cancel_group: Optional[str] = None,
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
        meta_cache = getattr(self, "_chunk_meta_cache", None)
        chunk_meta = meta_cache.get(file_id) if isinstance(meta_cache, dict) else None
        is_progressive_chunk = self._is_progressive_chunk_target(
            file_id, chunk_idx, chunk_map, category, file_hash, chunk_meta=chunk_meta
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
            if priority is not None:
                dl_kwargs["priority"] = priority
            if cancel_group is not None:
                dl_kwargs["cancel_group"] = cancel_group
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
        hub = getattr(self.shared_state, "client_hub", None)
        if hub is not None and callable(getattr(hub, "cancel_group", None)):
            hub.cancel_group(f"stream:prewarm:{file_id}", reason="file_invalidated")
            hub.cancel_group(f"stream:active:{file_id}", reason="file_invalidated")
            hub.cancel_group(f"stream:bg:{file_id}", reason="file_invalidated")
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
        meta_cache = getattr(self, "_chunk_meta_cache", None)
        if meta_cache is not None:
            meta_cache.pop(file_id, None)

    @staticmethod
    def _is_client_usable(client) -> bool:
        return ProgressiveChunkFetcher.is_client_usable(client)

    def _get_msg_sender_cache(self) -> OrderedDict:
        return self._get_chunk_fetcher().msg_sender_cache

    def _get_worker_bot_by_id(self) -> Dict[int, Any]:
        return self._get_chunk_fetcher().get_worker_bot_by_id()

    def _cache_msg_sender(
        self,
        target_gid: int,
        raw_id: int,
        sender_id: Optional[int],
        is_bot_sender: bool = False,
    ) -> None:
        self._get_chunk_fetcher().cache_msg_sender(target_gid, raw_id, sender_id, is_bot_sender=is_bot_sender)

    @staticmethod
    def _extract_positive_int(value: Any) -> Optional[int]:
        return ProgressiveChunkFetcher.extract_positive_int(value)

    async def _prefetch_sender_metadata(
        self,
        target_gid: int,
        raw_ids: list[int],
        *,
        priority: Any = None,
        cancel_group: Optional[str] = None,
    ) -> None:
        await self._get_chunk_fetcher().prefetch_sender_metadata(
            target_gid, raw_ids, priority=priority, cancel_group=cancel_group
        )

    def _select_stream_clients_for_chunk(
        self, target_gid: int, raw_id: int, *, priority: Any = None
    ) -> list:
        return self._get_chunk_fetcher().select_stream_clients_for_chunk(
            target_gid, raw_id, priority=priority
        )

    def _select_stream_clients(self) -> list:
        return self._get_chunk_fetcher().select_stream_clients()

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
        hub = getattr(self.shared_state, "client_hub", None)
        if hub is not None:
            if file_id is not None and callable(getattr(hub, "cancel_group", None)):
                hub.cancel_group(f"stream:prewarm:{file_id}", reason="readahead_cancelled")
            elif file_id is None and callable(getattr(hub, "cancel_group_prefix", None)):
                hub.cancel_group_prefix("stream:prewarm:", reason="readahead_cancelled")

    def clear(self) -> None:
        """Cancel all readahead tasks, fail pending downloads, and release buffered chunks from memory."""
        self._clear_epoch += 1
        self.cancel_readaheads()
        hub = getattr(self.shared_state, "client_hub", None)
        if hub is not None and callable(getattr(hub, "cancel_group_prefix", None)):
            hub.cancel_group_prefix("stream:", reason="buffer_cleared")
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
        meta_cache = getattr(self, "_chunk_meta_cache", None)
        if meta_cache is not None:
            meta_cache.clear()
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

            from core_app.infrastructure.telegram.client_hub import ClientPriority

            await self._get_chunk(
                file_id,
                chunk_idx,
                file_hash,
                chunk_map,
                category=category,
                priority=ClientPriority.P2_REALTIME_PREFETCH,
                cancel_group=f"stream:prewarm:{file_id}",
            )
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

    def _is_progressive_chunk_target(
        self,
        file_id: int,
        chunk_idx: int,
        chunk_map: Dict[int, int],
        category: str,
        file_hash: str,
        chunk_meta: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """Return True when chunk_idx should use progressive sub-block decoding."""
        if (
            self._preview_cache is None
            or category != "video_chunk"
            or not file_hash
            or not chunk_map
        ):
            return False
        if isinstance(chunk_meta, dict):
            sb_parts = chunk_meta.get("sb_parts")
            if isinstance(sb_parts, (list, tuple, set)):
                valid_parts = {
                    int(p) for p in sb_parts if isinstance(p, int) and not isinstance(p, bool)
                }
                if valid_parts:
                    return (chunk_idx + 1) in valid_parts
        return chunk_idx == 0 or chunk_idx == max(chunk_map) - 1

    async def _get_chunk_map_and_meta(
        self,
        file_id: int,
        *,
        priority: Any = None,
        cancel_group: Optional[str] = None,
    ) -> tuple[Dict[int, int], Dict[str, Any]]:
        """Return ({part_num: message_id}, meta_dict) for file_id via MetadataManager (cached)."""
        meta_cache = getattr(self, "_chunk_meta_cache", None)
        if file_id in self._chunk_map_cache:
            self._chunk_map_cache.move_to_end(file_id)
            if meta_cache is not None and file_id in meta_cache:
                meta_cache.move_to_end(file_id)
                return self._chunk_map_cache[file_id], meta_cache[file_id]
            return self._chunk_map_cache[file_id], {}

        while file_id in self._active_map_fetches:
            existing_fut = self._active_map_fetches[file_id]
            try:
                cached_result = await existing_fut
                if isinstance(cached_result, tuple) and len(cached_result) == 2:
                    return cached_result
                return cached_result, {}
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug(f"In-flight chunk map fetch wait failed for file {file_id}: {exc}")
                if existing_fut.done():
                    break

        mm = self.shared_state.metadata_manager
        if not mm:
            logger.error("MetadataManager not initialized in SharedState.")
            return {}, {}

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
                    fetch_future.set_result(({}, {}))
                return {}, {}

            mm_dict = getattr(mm, "__dict__", None)
            has_entry_method = (
                (isinstance(mm_dict, dict) and "get_file_map_entry" in mm_dict)
                or any("get_file_map_entry" in getattr(cls, "__dict__", {}) for cls in type(mm).__mro__)
            )
            get_entry_fn = getattr(mm, "get_file_map_entry", None) if has_entry_method else None
            map_hub_kwargs: dict[str, Any] = {}
            if priority is not None:
                map_hub_kwargs["priority"] = priority
            if cancel_group is not None:
                map_hub_kwargs["cancel_group"] = cancel_group

            def _supports_hub_kwargs(fn: Any) -> bool:
                try:
                    params = inspect.signature(fn).parameters
                except (TypeError, ValueError):
                    return False
                return "priority" in params and "cancel_group" in params

            if callable(get_entry_fn):
                entry_kwargs = map_hub_kwargs if _supports_hub_kwargs(get_entry_fn) else {}
                entry = await get_entry_fn(client, self.shared_state.api_id, file_id, **entry_kwargs)
                if isinstance(entry, tuple) and len(entry) == 2:
                    chunks, raw_meta = entry
                    meta = dict(raw_meta) if isinstance(raw_meta, dict) else {}
                else:
                    fb_kwargs = map_hub_kwargs if _supports_hub_kwargs(mm.get_file_chunks) else {}
                    chunks = await mm.get_file_chunks(client, self.shared_state.api_id, file_id, **fb_kwargs)
                    meta = {}
            else:
                ch_kwargs = map_hub_kwargs if _supports_hub_kwargs(mm.get_file_chunks) else {}
                chunks = await mm.get_file_chunks(
                    client, self.shared_state.api_id, file_id, **ch_kwargs
                )
                meta = {}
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
                if meta_cache is not None:
                    while len(meta_cache) >= self._chunk_map_cache_limit:
                        meta_cache.popitem(last=False)
                    meta_cache[file_id] = meta
            if not fetch_future.done():
                fetch_future.set_result((result, meta))
            return result, meta
        except asyncio.CancelledError:
            if not fetch_future.done():
                fetch_future.set_exception(RuntimeError(f"Chunk map fetch cancelled for file {file_id}"))
            raise
        except Exception as e:
            logger.error(f"Failed to get chunk map for file {file_id}: {e}")
            if not fetch_future.done():
                fetch_future.set_result(({}, {}))
            return {}, {}
        finally:
            if self._active_map_fetches.get(file_id) is fetch_future:
                self._active_map_fetches.pop(file_id, None)

    async def _get_chunk_map(
        self,
        file_id: int,
        *,
        priority: Any = None,
        cancel_group: Optional[str] = None,
    ) -> Dict[int, int]:
        """Returns { part_num: message_id } for the given file_id via MetadataManager (cached per file_id)."""
        chunk_map, _meta = await self._get_chunk_map_and_meta(
            file_id, priority=priority, cancel_group=cancel_group
        )
        return chunk_map
