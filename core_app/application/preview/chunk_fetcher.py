"""Progressive 512 KB sub-block chunk fetcher with owner-bot routing and FloodWait failover."""

import asyncio
import contextlib
import itertools
import logging
import time
from collections import OrderedDict
from typing import Any, Dict, Optional, Tuple, cast

from telethon.errors import FloodWaitError

from core_app.core import utils

logger = logging.getLogger(__name__)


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


class ProgressiveChunkFetcher:
    """Handles sender routing caches, health-lease selection, progressive download, and failover."""

    def __init__(self, buffer):
        self._buffer = buffer
        self._client_rr_counter = itertools.count()
        self.msg_sender_cache: OrderedDict[Tuple[int, int], Tuple[Optional[int], bool]] = OrderedDict()
        self.msg_sender_cache_max = 2048
        self.sender_probe_batch_size = 16

    @staticmethod
    def is_client_usable(client) -> bool:
        """Return True if client is usable, closing unawaited AsyncMock coroutines safely in tests."""
        if not client:
            return False
        checker = getattr(client, "is_connected", None)
        if checker is None:
            return True
        res = checker()
        if asyncio.iscoroutine(res):
            res.close()
            return True
        return bool(res)

    @staticmethod
    def extract_positive_int(value: Any) -> Optional[int]:
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return value
        return None

    def mark_client_cooldown(self, client, seconds: float) -> None:
        cooldowns = getattr(self._buffer.shared_state, "bot_cooldown_until", None)
        if isinstance(cooldowns, dict) and client is not None and seconds > 0:
            until = time.monotonic() + float(seconds)
            if until > cooldowns.get(id(client), 0.0):
                cooldowns[id(client)] = until

    def get_worker_bot_by_id(self) -> Dict[int, Any]:
        shared_state = getattr(self._buffer, "shared_state", None)
        raw_pool = getattr(shared_state, "clients_pool", None) if shared_state is not None else None
        if not isinstance(raw_pool, (list, tuple)):
            return {}
        bot_by_id: Dict[int, Any] = {}
        for bot in raw_pool:
            if not bot or not self.is_client_usable(bot):
                continue
            worker_id = getattr(bot, "tdrive_worker_id", None)
            if isinstance(worker_id, int) and not isinstance(worker_id, bool) and worker_id > 0:
                bot_by_id[worker_id] = bot
        return bot_by_id

    def cache_msg_sender(
        self,
        target_gid: int,
        raw_id: int,
        sender_id: Optional[int],
        is_bot_sender: bool = False,
    ) -> None:
        cache = self.msg_sender_cache
        key = (int(target_gid), int(raw_id))
        cache[key] = (sender_id, bool(is_bot_sender))
        cache.move_to_end(key)
        max_entries = int(getattr(self._buffer, "_msg_sender_cache_max", self.msg_sender_cache_max))
        while len(cache) > max_entries:
            cache.popitem(last=False)

    async def prefetch_sender_metadata(self, target_gid: int, raw_ids: list[int]) -> None:
        """Batch-probe message sender metadata via main_client to enable owner-bot routing."""
        if target_gid is None or not raw_ids or not self.get_worker_bot_by_id():
            return
        shared_state = getattr(self._buffer, "shared_state", None)
        main_client = getattr(shared_state, "client", None) if shared_state is not None else None
        if (
            main_client is None
            or not self.is_client_usable(main_client)
            or not callable(getattr(main_client, "get_messages", None))
        ):
            return

        sender_cache = self._buffer._get_msg_sender_cache()
        batch_max = int(getattr(self._buffer, "_sender_probe_batch_size", self.sender_probe_batch_size))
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

        prefetched = getattr(self._buffer, "_prefetched_msgs", None)
        now = time.monotonic()
        prefetched_max = int(getattr(self._buffer, "_prefetched_msgs_max", 64))
        for msg in messages:
            if msg is None:
                continue
            msg_id = getattr(msg, "id", None)
            if not (isinstance(msg_id, int) and not isinstance(msg_id, bool) and msg_id > 0):
                continue
            sender_id = self.extract_positive_int(getattr(msg, "sender_id", None))
            if sender_id is None:
                sender_id = self.extract_positive_int(
                    getattr(getattr(msg, "from_id", None), "user_id", None)
                )
            is_bot_sender = getattr(getattr(msg, "sender", None), "bot", None) is True
            self._buffer._cache_msg_sender(int(target_gid), int(msg_id), sender_id, is_bot_sender=is_bot_sender)
            if isinstance(prefetched, OrderedDict):
                pref_key = (id(main_client), int(target_gid), int(msg_id))
                prefetched[pref_key] = (now, msg)
                prefetched.move_to_end(pref_key)
                while len(prefetched) > prefetched_max:
                    prefetched.popitem(last=False)

    def get_usable_health_leased_clients(self) -> list:
        lease = getattr(self._buffer.shared_state, "health_client_lease", None)
        getter = getattr(lease, "get_leased_clients", None)
        if not callable(getter):
            return []
        try:
            return [c for c in (getter() or ()) if self.is_client_usable(c)]
        except Exception:
            return []

    def select_stream_clients(self, *, use_health_lease: bool = False) -> list:
        """Select up to 3 healthy candidate clients for streaming, respecting health lease."""
        if use_health_lease:
            leased = self.get_usable_health_leased_clients()
            if leased:
                return leased[:3]

        bot_ordered = []
        raw_pool = getattr(self._buffer.shared_state, "clients_pool", None)
        if isinstance(raw_pool, (list, tuple)):
            worker_bots = [bot for bot in raw_pool if self.is_client_usable(bot)]
            lease = getattr(self._buffer.shared_state, "health_client_lease", None)
            get_reserved = getattr(lease, "get_reserved_client_ids", None)
            reserved_ids: frozenset[int] = frozenset()
            if callable(get_reserved):
                try:
                    reserved_ids = frozenset(get_reserved() or ())
                except Exception:
                    reserved_ids = frozenset()
            if reserved_ids:
                unreserved = [bot for bot in worker_bots if id(bot) not in reserved_ids]
                if unreserved:
                    worker_bots = unreserved
            if worker_bots:
                offset = next(self._client_rr_counter) % len(worker_bots)
                bot_ordered.extend(worker_bots[offset:] + worker_bots[:offset])

        main_client = getattr(self._buffer.shared_state, "client", None)
        main_usable = self.is_client_usable(main_client)
        cooldowns = getattr(self._buffer.shared_state, "bot_cooldown_until", None)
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

    def select_stream_clients_for_chunk(
        self, target_gid: int, raw_id: int, *, use_health_lease: bool = False
    ) -> list:
        """Select stream candidate clients for one chunk, respecting health lease and sender routing."""
        leased: list = []
        if use_health_lease:
            leased = self.get_usable_health_leased_clients()
        bot_by_id = self.get_worker_bot_by_id()
        sender_cache = self._buffer._get_msg_sender_cache()
        key = (int(target_gid), int(raw_id))
        entry = sender_cache.get(key)
        if entry is None or not bot_by_id:
            if leased:
                return leased
            return self._buffer._select_stream_clients(use_health_lease=use_health_lease)
        sender_cache.move_to_end(key)
        sender_id, is_bot_sender = entry

        shared_state = getattr(self._buffer, "shared_state", None)
        main_client = getattr(shared_state, "client", None) if shared_state is not None else None
        main_usable = self.is_client_usable(main_client)
        main_user_id = self.extract_positive_int(getattr(main_client, "_self_id", None))

        if leased:
            leased_ids = {id(c) for c in leased}
            leased_main = main_client if (main_usable and id(main_client) in leased_ids) else None
            fallback_main = leased_main if leased_main is not None else (main_client if main_usable else None)

            if sender_id is not None and sender_id in bot_by_id:
                owner_bot = bot_by_id[sender_id]
                if id(owner_bot) in leased_ids:
                    cooldowns = getattr(shared_state, "bot_cooldown_until", None)
                    owner_healthy = (
                        not isinstance(cooldowns, dict)
                        or cooldowns.get(id(owner_bot), 0.0) <= time.monotonic()
                    )
                    if owner_healthy or fallback_main is None:
                        candidates = [owner_bot]
                        if fallback_main is not None and fallback_main is not owner_bot:
                            candidates.append(fallback_main)
                        return candidates
                    if fallback_main is owner_bot:
                        return [owner_bot]
                    return [fallback_main, owner_bot]
                # Owner bot is not in the health lease; other bots cannot read its messages in supergroups.
                if fallback_main is not None:
                    return [fallback_main]
                return [owner_bot]

            if is_bot_sender or (
                sender_id is not None and main_user_id is not None and sender_id != main_user_id
            ):
                if fallback_main is not None:
                    return [fallback_main]
                return leased

            return leased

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
            return self._buffer._select_stream_clients(use_health_lease=use_health_lease)

        return self._buffer._select_stream_clients(use_health_lease=use_health_lease)

    async def download_chunk_from_candidates(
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
        """Download and decrypt a single chunk across worker-bot/main candidates with Tier-2 caching."""
        buf = self._buffer
        msg_id = chunk_map.get(chunk_idx + 1)
        if not msg_id:
            raise KeyError(f"Chunk {chunk_idx+1} not found in map for file {file_id}")

        g_idx, raw_id = utils.decode_global_msg_id(msg_id)
        target_gid = buf.shared_state.get_telegram_group_id(g_idx)
        logger.debug("Buffer: chunk %d decoded -> group_index=%s, target=%s", chunk_idx + 1, g_idx, target_gid)

        if target_gid is not None and self.get_worker_bot_by_id():
            sender_cache = buf._get_msg_sender_cache()
            if (int(target_gid), int(raw_id)) not in sender_cache:
                probe_raw_ids = []
                probe_limit = int(getattr(buf, "_sender_probe_batch_size", self.sender_probe_batch_size))
                for part_num in range(chunk_idx + 1, chunk_idx + 1 + probe_limit):
                    probe_msg_id = chunk_map.get(part_num)
                    if not probe_msg_id:
                        continue
                    probe_g_idx, probe_raw_id = utils.decode_global_msg_id(probe_msg_id)
                    if probe_g_idx != g_idx:
                        continue
                    if (int(target_gid), int(probe_raw_id)) not in sender_cache:
                        probe_raw_ids.append(int(probe_raw_id))
                if probe_raw_ids:
                    await self.prefetch_sender_metadata(int(target_gid), probe_raw_ids)
                    buf._persist_sender_hints_background(file_id, chunk_map)

        if target_gid is not None:
            candidates = buf._select_stream_clients_for_chunk(
                int(target_gid), int(raw_id), use_health_lease=use_health_lease
            )
        else:
            candidates = buf._select_stream_clients(use_health_lease=use_health_lease)
        if not candidates:
            raise ConnectionError("Telegram client not connected")

        shared_state = getattr(buf, "shared_state", None)
        main_client = getattr(shared_state, "client", None) if shared_state is not None else None
        if (
            chunk_idx == 0
            and target_gid is not None
            and main_client is not None
            and self.is_client_usable(main_client)
        ):
            prefetch_key = (id(main_client), int(target_gid), int(raw_id))
            prefetch_entry = buf._prefetched_msgs.get(prefetch_key)
            if prefetch_entry is not None and (time.monotonic() - prefetch_entry[0]) <= buf._prefetched_msgs_ttl:
                candidates = [main_client] + [c for c in candidates if c is not main_client]

        decrypted_data = None
        last_exc: Exception | None = None
        port = buf._get_metadata_port()
        progressive_state = buf._get_progressive_state(file_id, chunk_idx)
        demand_ctx = buf._realtime_demand("stream_chunk") if realtime_demand else contextlib.nullcontext()

        async with demand_ctx:
            for attempt_idx, client in enumerate(candidates):
                client_name = getattr(client, "tdrive_worker_name", "Main_Account")
                has_fallback = attempt_idx < len(candidates) - 1
                policy = (1, 0.0) if has_fallback else (2, 15.0)
                token = port.set_chunk_retry_policy(policy)
                try:
                    if buf._preview_cache is not None:
                        prefetched_msg = None
                        cache_key = (id(client), target_gid, raw_id)
                        prefetch_entry = buf._prefetched_msgs.pop(cache_key, None)
                        if prefetch_entry is not None:
                            cached_at, cached_msg = prefetch_entry
                            if (time.monotonic() - cached_at) <= buf._prefetched_msgs_ttl:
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
                            decrypted_data = await asyncio.to_thread(port.decrypt_chunk, encrypted_data, file_hash)

                        cache_ref = buf._preview_cache

                        async def _persist_chunk_bg(
                            _cache_ref=cache_ref,
                            _encrypted_data=encrypted_data,
                            _decrypted_len=len(cast(bytes, decrypted_data)),
                        ):
                            try:
                                await asyncio.to_thread(
                                    _cache_ref.put_chunk,
                                    file_id,
                                    chunk_idx,
                                    _encrypted_data,
                                    category,
                                    file_hash,
                                    _decrypted_len,
                                )
                            except Exception as cache_exc:
                                logger.debug(
                                    "Background chunk cache write skipped for %s/%s: %s",
                                    file_id,
                                    chunk_idx,
                                    cache_exc,
                                )

                        ss = buf.shared_state
                        if callable(getattr(type(ss), "create_background_task", None)):
                            ss.create_background_task(_persist_chunk_bg())
                        else:
                            await _persist_chunk_bg()
                    else:
                        decrypted_data = await port.download_data_as_bytes(client, target_gid, [raw_id], file_hash)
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
                    self.mark_client_cooldown(client, fw.seconds)
                    logger.warning(
                        "Buffer: %s hit FloodWait (%ss) on chunk %d; failing over.",
                        client_name,
                        fw.seconds,
                        chunk_idx + 1,
                    )
                except Exception as dl_err:
                    decrypted_data = None
                    last_exc = dl_err
                    logger.warning(
                        "Buffer: chunk %d download failed on %s (attempt %d/%d): %s",
                        chunk_idx + 1,
                        client_name,
                        attempt_idx + 1,
                        len(candidates),
                        dl_err,
                    )
                finally:
                    port.reset_chunk_retry_policy(token)

        if not decrypted_data:
            if progressive_state is not None and last_exc is not None:
                progressive_state.set_error(last_exc)
            logger.error("Buffer: failed to download chunk %d for file %s", chunk_idx + 1, file_id)
            if last_exc is not None:
                raise last_exc
            raise IOError(f"Failed to download chunk {chunk_idx+1} for file {file_id}")
        return decrypted_data
