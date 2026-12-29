import asyncio
import contextlib
import itertools
import logging
import os
import threading
import time
import weakref
from collections import defaultdict
from typing import Any, Callable, List, Optional, Set
from telethon.errors import FloodWaitError

from core_app.core import crypto_handler as cr
from core_app.core import utils
from core_app.core.shared_state import SharedState
from core_app.infrastructure.local_fs import file_processor as fp
from core_app.infrastructure.telegram import telegram_comms

logger = logging.getLogger(__name__)

CALLBACK_ELAPSED = 0.5
MAX_INFLIGHT_UPLOAD_CHUNKS = 12
MAX_INFLIGHT_DOWNLOAD_CHUNKS = 12
MAX_MAIN_ACCOUNT_FAILOVER_CHUNKS = 2
MAX_CHUNK_FAILOVER_ATTEMPTS = 3
PART_SUFFIX = ".tdrive.part"


_ORIG_DOWNLOAD_SINGLE_CHUNK = telegram_comms.download_single_chunk


class TransferDispatcher:
    """Dispatches parallel encrypted chunk uploads and downloads with bot failover and memory backpressure."""

    _upload_rr_counter = itertools.count()
    _chunk_buffer_sems: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
    _download_chunk_buffer_sems: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
    _main_account_failover_sems: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()

    @classmethod
    def _get_chunk_buffer_sem(cls, loop: asyncio.AbstractEventLoop) -> asyncio.Semaphore:
        """Return a per-event-loop semaphore capping global in-flight encrypted upload chunks."""
        sem = cls._chunk_buffer_sems.get(loop)
        if sem is None:
            sem = asyncio.Semaphore(MAX_INFLIGHT_UPLOAD_CHUNKS)
            cls._chunk_buffer_sems[loop] = sem
        return sem

    @classmethod
    def _get_download_buffer_sem(cls, loop: asyncio.AbstractEventLoop) -> asyncio.Semaphore:
        """Return a per-event-loop semaphore capping global in-flight downloaded chunks."""
        sem = cls._download_chunk_buffer_sems.get(loop)
        if sem is None:
            sem = asyncio.Semaphore(MAX_INFLIGHT_DOWNLOAD_CHUNKS)
            cls._download_chunk_buffer_sems[loop] = sem
        return sem

    @classmethod
    def _get_main_account_failover_sem(cls, loop: asyncio.AbstractEventLoop) -> asyncio.Semaphore:
        """Return a per-event-loop semaphore capping shared upload+download RPCs on the main account."""
        sem = cls._main_account_failover_sems.get(loop)
        if sem is None:
            sem = asyncio.Semaphore(MAX_MAIN_ACCOUNT_FAILOVER_CHUNKS)
            cls._main_account_failover_sems[loop] = sem
        return sem

    @staticmethod
    def _mark_bot_cooldown(shared_state: 'SharedState', client, seconds: float) -> None:
        """Record per-client FloodWait cooldown timestamp on client_hub or shared_state."""
        hub = getattr(shared_state, 'client_hub', None)
        if hub is not None and callable(getattr(hub, 'mark_cooldown', None)):
            hub.mark_cooldown(client, seconds)
            return
        cooldowns = getattr(shared_state, 'bot_cooldown_until', None)
        if isinstance(cooldowns, dict) and client is not None and seconds > 0:
            until = time.monotonic() + float(seconds)
            if until > cooldowns.get(id(client), 0.0):
                cooldowns[id(client)] = until

    @staticmethod
    def _select_failover_clients(shared_state: 'SharedState', start_index: int = 0) -> list:
        """Build ordered failover list: healthy rotated worker bots first, cooled-down bots only as fallback."""
        hub = getattr(shared_state, 'client_hub', None)
        if hub is not None:
            from core_app.infrastructure.telegram.client_hub import (
                ClientOp,
                ClientRequest,
                ClientRouting,
                RoutingPolicy,
                TelegramClientHub,
            )

            if isinstance(hub, TelegramClientHub):
                req = ClientRequest(
                    source="transfer.select_failover_clients",
                    op=ClientOp.DOWNLOAD_BYTES,
                    routing=ClientRouting(
                        policy=RoutingPolicy.WORKER_ROUND_ROBIN_THEN_MAIN,
                        max_attempts=MAX_CHUNK_FAILOVER_ATTEMPTS,
                    ),
                )
                hub_candidates = hub.resolve_candidates(req)
                if hub_candidates:
                    return hub_candidates[:MAX_CHUNK_FAILOVER_ATTEMPTS]

        worker_bots = [
            bot for bot in getattr(shared_state, 'clients_pool', [])
            if bot and bot.is_connected()
        ]
        main_client = getattr(shared_state, 'client', None)

        ordered = []
        if worker_bots:
            offset = start_index % len(worker_bots)
            ordered.extend(worker_bots[offset:] + worker_bots[:offset])

        if main_client and main_client.is_connected() and main_client not in ordered:
            ordered.append(main_client)

        if not ordered:
            raise ConnectionError("No connected clients available for transfer.")

        cooldowns = getattr(shared_state, 'bot_cooldown_until', None)
        if isinstance(cooldowns, dict) and cooldowns:
            now = time.monotonic()
            healthy = [c for c in ordered if cooldowns.get(id(c), 0.0) <= now]
            if healthy:
                return healthy[:MAX_CHUNK_FAILOVER_ATTEMPTS]
            ordered.sort(key=lambda c: cooldowns.get(id(c), 0.0))

        return ordered[:MAX_CHUNK_FAILOVER_ATTEMPTS]

    @staticmethod
    def _resolve_msg_sender_id(msg) -> int | None:
        """Extract a positive integer Telegram sender ID from a Message-like object."""
        if msg is None:
            return None
        val = getattr(msg, "sender_id", None)
        if not (isinstance(val, int) and not isinstance(val, bool) and val > 0):
            val = getattr(getattr(msg, "from_id", None), "user_id", None)
        if isinstance(val, int) and not isinstance(val, bool) and val > 0:
            return val
        return None

    @staticmethod
    def _resolve_main_user_id(main_client) -> int | None:
        """Extract the signed-in user's positive integer Telegram ID from the main client."""
        if main_client is None:
            return None
        val = getattr(main_client, "_self_id", None)
        if isinstance(val, int) and not isinstance(val, bool) and val > 0:
            return val
        return None

    @staticmethod
    def _resolve_preferred_download_clients(
        shared_state: 'SharedState',
        start_index: int,
        msg_obj: Any = None,
        *,
        priority: Any = None,
    ) -> list:
        """Order download clients by message sender and priority without worker-bot round-robin.

        Bot-uploaded chunks route to their owning worker bot first; unknown, main-user, and
        offline/deleted-bot chunks route directly to Main_Account to avoid bot-to-bot MessageEmpty.
        """
        from core_app.infrastructure.telegram.client_hub import (
            ClientOp,
            ClientPriority,
            ClientRequest,
            ClientRouting,
            RoutingPolicy,
            TelegramClientHub,
        )
        from core_app.infrastructure.telegram.client_hub.routing import HIGH_PRIORITY_MAIN_SPILL

        _ = start_index
        effective_priority = (
            priority if priority is not None else ClientPriority.P3_USER_TRANSFER
        )
        hub = getattr(shared_state, 'client_hub', None)
        if hub is not None and isinstance(hub, TelegramClientHub):
            req = ClientRequest(
                source="transfer.preferred_download_clients",
                op=ClientOp.DOWNLOAD_BYTES,
                priority=effective_priority,
                routing=ClientRouting(
                    policy=RoutingPolicy.OWNER_BOT_OR_MAIN,
                    allow_main_fallback=True,
                    max_attempts=MAX_CHUNK_FAILOVER_ATTEMPTS,
                ),
            )
            hub_candidates = hub.resolve_candidates(req, msg_obj=msg_obj)
            if hub_candidates:
                return hub_candidates[:MAX_CHUNK_FAILOVER_ATTEMPTS]

        main_client = getattr(shared_state, "client", None)
        main_usable = bool(main_client and main_client.is_connected())
        sender_id = TransferDispatcher._resolve_msg_sender_id(msg_obj)
        if sender_id is None:
            return [main_client] if main_usable else []

        active_bots = [
            bot for bot in getattr(shared_state, 'clients_pool', [])
            if bot and bot.is_connected()
        ]
        bot_by_id = {}
        for bot in active_bots:
            bid = getattr(bot, "tdrive_worker_id", None)
            if isinstance(bid, int) and not isinstance(bid, bool) and bid > 0:
                bot_by_id[bid] = bot

        if sender_id in bot_by_id:
            owner_bot = bot_by_id[sender_id]
            cooldowns = getattr(shared_state, 'bot_cooldown_until', None)
            owner_healthy = (
                not isinstance(cooldowns, dict)
                or cooldowns.get(id(owner_bot), 0.0) <= time.monotonic()
            )
            can_use_main = main_usable and main_client is not owner_bot
            if effective_priority in HIGH_PRIORITY_MAIN_SPILL:
                if owner_healthy:
                    preferred = [owner_bot]
                    if can_use_main:
                        preferred.append(main_client)
                    return preferred[:MAX_CHUNK_FAILOVER_ATTEMPTS]
                return [main_client, owner_bot][:MAX_CHUNK_FAILOVER_ATTEMPTS] if can_use_main else [owner_bot]
            if effective_priority == ClientPriority.P3_USER_TRANSFER:
                if owner_healthy:
                    return [owner_bot]
                return [main_client, owner_bot][:MAX_CHUNK_FAILOVER_ATTEMPTS] if can_use_main else [owner_bot]
            return [owner_bot]

        # Main user, offline/deleted bot, or other sender routes directly to Main_Account.
        return [main_client] if main_usable else []

    @staticmethod
    def _make_progress_tracker(
        total_size: int,
        completed_bytes_ref: list[int],
        active_chunk_progress: dict[int, int],
        progress_callback: Callable | None,
    ) -> Callable[[int], Callable[[int, int], None]]:
        """Create throttled per-part progress callbacks shared across upload and download workers."""
        last_update_time = 0.0

        def get_progress_callback(part_num: int):
            def chunk_progress(current: int, _total: int):
                nonlocal last_update_time
                active_chunk_progress[part_num] = current
                total_current = min(total_size, completed_bytes_ref[0] + sum(active_chunk_progress.values()))
                now = time.time()
                if now - last_update_time > CALLBACK_ELAPSED:
                    last_update_time = now
                    if progress_callback:
                        progress_callback(total_current, total_size)
            return chunk_progress

        return get_progress_callback

    @staticmethod
    def _make_throttled_progress_cb(
        base_progress_cb: Callable | None,
        rate_limiter,
    ) -> tuple[Callable | None, list[int] | None]:
        """Return (callback, accounted_bytes_ref) throttling via async callback when active or dynamic."""
        supports_dynamic = (
            rate_limiter is not None
            and callable(getattr(rate_limiter, "supports_dynamic_throttle", None))
            and rate_limiter.supports_dynamic_throttle()
        )
        if rate_limiter is None or (not rate_limiter.is_enabled() and not supports_dynamic):
            return base_progress_cb, None

        accounted_ref = [0]

        async def throttled_cb(current: int, total: int) -> None:
            if base_progress_cb is not None:
                base_progress_cb(current, total)
            if current < accounted_ref[0]:
                # Reset byte offset if a chunk RPC retries from byte 0
                accounted_ref[0] = 0
            if current > accounted_ref[0]:
                delta = current - accounted_ref[0]
                accounted_ref[0] = current
                if rate_limiter.is_enabled():
                    await rate_limiter.consume(delta)

        return throttled_cb, accounted_ref

    @staticmethod
    async def _consume_remaining_throttled_bytes(rate_limiter, total_bytes: int, accounted_ref: list[int] | None) -> None:
        """Charge any remaining un-accounted payload bytes when chunk RPC finishes."""
        if rate_limiter is None or not rate_limiter.is_enabled():
            return
        accounted = accounted_ref[0] if accounted_ref is not None else 0
        remaining = int(total_bytes) - int(accounted)
        if remaining > 0:
            await rate_limiter.consume(remaining)

    @staticmethod
    async def _upload_chunk_with_failover(
        shared_state: 'SharedState',
        group_id: int,
        part_num: int,
        part_bytes: bytes,
        progress_cb: Callable,
        *,
        chunk_senders_out: Optional[dict[int, int]] = None,
    ) -> int:
        """Upload one encrypted chunk, rotating immediately to healthy bots/main client on FloodWait or failure."""
        rr_idx = next(TransferDispatcher._upload_rr_counter)
        candidates = TransferDispatcher._select_failover_clients(shared_state, start_index=rr_idx)
        last_exc: Exception | None = None
        cooldowns = getattr(shared_state, 'bot_cooldown_until', None)
        has_fallback = len(candidates) > 1
        main_client = getattr(shared_state, 'client', None)

        for attempt_idx, client in enumerate(candidates):
            client_name = getattr(client, 'tdrive_worker_name', 'Main_Account')
            if isinstance(cooldowns, dict):
                remaining = cooldowns.get(id(client), 0.0) - time.monotonic()
                if remaining > 0:
                    await asyncio.sleep(min(remaining, 60.0))

            target_idx, target_upload_group_id = utils.get_upload_target(shared_state, group_id)
            resolved_upload_group_id = target_upload_group_id if target_upload_group_id is not None else group_id
            policy_token = telegram_comms._CHUNK_RETRY_POLICY.set(
                (2, 0) if has_fallback else (5, telegram_comms.MAX_FLOOD_WAIT_SLEEP_SECONDS)
            )
            use_main_sem = main_client is not None and client is main_client
            client_hub = getattr(shared_state, 'client_hub', None)
            if client_hub is not None and callable(getattr(client_hub, 'acquire_slot', None)):
                from core_app.infrastructure.telegram.client_hub import ClientPriority

                slot_ctx = client_hub.acquire_slot(client, priority=ClientPriority.P3_USER_TRANSFER)
            else:
                slot_ctx = (
                    TransferDispatcher._get_main_account_failover_sem(asyncio.get_running_loop())
                    if use_main_sem
                    else contextlib.nullcontext()
                )
            try:
                upload_limiter = getattr(shared_state, 'upload_rate_limiter', None)
                throttled_cb, accounted_ref = TransferDispatcher._make_throttled_progress_cb(
                    progress_cb, upload_limiter
                )
                async with slot_ctx:
                    message = await telegram_comms.upload_single_chunk(
                        client, resolved_upload_group_id, part_bytes, throttled_cb
                    )
                    await TransferDispatcher._consume_remaining_throttled_bytes(
                        upload_limiter, len(part_bytes), accounted_ref
                    )
                if client_hub is not None and callable(getattr(client_hub, 'record_uploaded_message', None)):
                    client_hub.record_uploaded_message(resolved_upload_group_id, message.id, client)
                global_msg_id = utils.encode_global_msg_id(target_idx, message.id)
                if chunk_senders_out is not None:
                    from core_app.infrastructure.telegram.client_hub.routing import resolve_client_sender_id

                    main_uid = TransferDispatcher._resolve_main_user_id(main_client)
                    sender_id, _ = resolve_client_sender_id(
                        client, main_user_id=main_uid if client is main_client else None
                    )
                    if sender_id is not None:
                        chunk_senders_out[int(global_msg_id)] = int(sender_id)
                logger.debug(f"Upload chunk {part_num} ({client_name}): target_group={resolved_upload_group_id} (idx={target_idx}), global_id={global_msg_id}")
                shared_state.current_group_msg_count += 1
                await telegram_comms.check_and_rotate_group_if_needed(shared_state)
                return global_msg_id
            except asyncio.CancelledError:
                raise
            except FloodWaitError as exc:
                last_exc = exc
                TransferDispatcher._mark_bot_cooldown(shared_state, client, exc.seconds + 1.0)
                logger.warning(
                    f"Upload chunk {part_num} hit FloodWait ({exc.seconds}s) on {client_name} "
                    f"(attempt {attempt_idx + 1}/{len(candidates)})"
                )
            except Exception as exc:
                last_exc = exc
                logger.warning(f"Upload chunk {part_num} failed on {client_name} (attempt {attempt_idx + 1}/{len(candidates)}): {exc}")
                if attempt_idx + 1 < len(candidates):
                    await asyncio.sleep(0.05)
            finally:
                telegram_comms._CHUNK_RETRY_POLICY.reset(policy_token)

        raise last_exc  # type: ignore[misc]

    @staticmethod
    async def _download_chunk_with_failover(
        shared_state: 'SharedState',
        loop: asyncio.AbstractEventLoop,
        key: bytes,
        final_path: str,
        target_group_id: int,
        raw_msg_id: int,
        part_num: int,
        part_hash: str,
        progress_cb: Callable,
        msg_map: dict | None = None,
        worker_msg_maps: dict | None = None,
        file_handle=None,
        write_lock=None,
        file_hash: str | None = None,
    ) -> None:
        """Download, verify hash, and write one chunk using prefetched Message handles and bot failover."""
        main_msg = msg_map.get((target_group_id, raw_msg_id)) if msg_map is not None else None
        candidates = TransferDispatcher._resolve_preferred_download_clients(
            shared_state, start_index=part_num - 1, msg_obj=main_msg
        )
        last_exc: Exception | None = None
        cooldowns = getattr(shared_state, 'bot_cooldown_until', None)
        has_fallback = len(candidates) > 1
        main_client = getattr(shared_state, 'client', None)
        tried_ids: set[int] = set()
        attempt_idx = 0

        def _append_main_if_needed() -> None:
            if (
                main_client is not None
                and main_client.is_connected()
                and id(main_client) not in tried_ids
                and all(c is not main_client for c in candidates)
            ):
                candidates.append(main_client)

        while attempt_idx < len(candidates):
            client = candidates[attempt_idx]
            tried_ids.add(id(client))
            client_name = getattr(client, 'tdrive_worker_name', 'Main_Account')
            if isinstance(cooldowns, dict):
                remaining = cooldowns.get(id(client), 0.0) - time.monotonic()
                if remaining > 0:
                    await asyncio.sleep(min(remaining, 60.0))

            try:
                worker_message = None
                if msg_map is not None and client is main_client:
                    worker_message = msg_map.get((target_group_id, raw_msg_id))
                elif worker_msg_maps is not None:
                    bot_cache = worker_msg_maps.get(id(client))
                    if bot_cache:
                        worker_message = bot_cache.get((target_group_id, raw_msg_id))

                use_main_sem = main_client is not None and client is main_client
                client_hub = getattr(shared_state, 'client_hub', None)
                if client_hub is not None and callable(getattr(client_hub, 'acquire_slot', None)):
                    from core_app.infrastructure.telegram.client_hub import ClientPriority

                    main_sem_ctx = client_hub.acquire_slot(client, priority=ClientPriority.P3_USER_TRANSFER)
                else:
                    main_sem_ctx = (
                        TransferDispatcher._get_main_account_failover_sem(loop)
                        if use_main_sem
                        else contextlib.nullcontext()
                    )
                async with main_sem_ctx:
                    if worker_message is None:
                        client_msgs = await client.get_messages(target_group_id, ids=[raw_msg_id])
                        if not client_msgs or not client_msgs[0]:
                            raise ValueError(f"Worker {client_name} could not access message {raw_msg_id} in group {target_group_id}")
                        worker_message = client_msgs[0]

                    policy_token = telegram_comms._CHUNK_RETRY_POLICY.set(
                        (2, 0) if has_fallback else (5, telegram_comms.MAX_FLOOD_WAIT_SLEEP_SECONDS)
                    )
                    try:
                        download_limiter = getattr(shared_state, 'download_rate_limiter', None)
                        throttled_cb, accounted_ref = TransferDispatcher._make_throttled_progress_cb(
                            progress_cb, download_limiter
                        )
                        chunk_offset = (part_num - 1) * fp.CHUNK_SIZE
                        can_stream_tdsb = (
                            file_handle is not None
                            and telegram_comms.download_single_chunk is _ORIG_DOWNLOAD_SINGLE_CHUNK
                            and callable(getattr(client, 'iter_download', None))
                            and getattr(worker_message, 'media', None) is not None
                        )
                        if can_stream_tdsb:
                            streamed_bytes_ref = [0]
                            streamed_ok, encrypted_bytes = await TransferDispatcher._try_stream_tdsb_chunk(
                                client=client,
                                message=worker_message,
                                progress_cb=throttled_cb,
                                loop=loop,
                                key=key,
                                base_offset=chunk_offset,
                                part_num=part_num,
                                part_hash=part_hash,
                                file_handle=file_handle,
                                write_lock=write_lock,
                                streamed_bytes_ref=streamed_bytes_ref,
                            )
                            if streamed_ok:
                                await TransferDispatcher._consume_remaining_throttled_bytes(
                                    download_limiter, streamed_bytes_ref[0], accounted_ref
                                )
                                return
                        else:
                            encrypted_bytes = await telegram_comms.download_single_chunk(
                                client, worker_message, throttled_cb
                            )
                    finally:
                        telegram_comms._CHUNK_RETRY_POLICY.reset(policy_token)
                    if not encrypted_bytes:
                        raise ValueError(f"Download failed for chunk {part_num}")
                    await TransferDispatcher._consume_remaining_throttled_bytes(
                        download_limiter, len(encrypted_bytes), accounted_ref
                    )

                actual_hash = await loop.run_in_executor(None, cr.hash_bytes, encrypted_bytes)
                if actual_hash != part_hash:
                    raise ValueError(f"Hash mismatch for chunk {part_num}. Expected {part_hash}, got {actual_hash}")

                offset = (part_num - 1) * fp.CHUNK_SIZE
                if file_handle is not None:
                    def _write_with_handle(_enc: bytes = encrypted_bytes, _off: int = offset) -> None:
                        fp.decrypt_bytes_and_write(
                            _enc,
                            final_path,
                            key,
                            _off,
                            file_handle=file_handle,
                            write_lock=write_lock,
                            file_hash=file_hash,
                        )

                    await loop.run_in_executor(None, _write_with_handle)
                else:
                    def _write_direct(_enc: bytes = encrypted_bytes, _off: int = offset) -> None:
                        fp.decrypt_bytes_and_write(
                            _enc,
                            final_path,
                            key,
                            _off,
                            file_hash=file_hash,
                        )

                    await loop.run_in_executor(None, _write_direct)
                return
            except asyncio.CancelledError:
                raise
            except FloodWaitError as exc:
                last_exc = exc
                TransferDispatcher._mark_bot_cooldown(shared_state, client, exc.seconds + 1.0)
                _append_main_if_needed()
                logger.warning(
                    f"Download chunk {part_num} hit FloodWait ({exc.seconds}s) on {client_name} "
                    f"(attempt {attempt_idx + 1}/{len(candidates)})"
                )
            except Exception as exc:
                last_exc = exc
                _append_main_if_needed()
                logger.warning(f"Download chunk {part_num} failed on {client_name} (attempt {attempt_idx + 1}/{len(candidates)}): {exc}")
                if attempt_idx + 1 < len(candidates):
                    await asyncio.sleep(0.05)
            attempt_idx += 1

        raise last_exc  # type: ignore[misc]

    @staticmethod
    async def _try_stream_tdsb_chunk(
        *,
        client,
        message,
        progress_cb: Callable | None,
        loop: asyncio.AbstractEventLoop,
        key: bytes,
        base_offset: int,
        part_num: int,
        part_hash: str,
        file_handle,
        write_lock,
        streamed_bytes_ref: Optional[list[int]] = None,
    ) -> tuple[bool, bytes]:
        """Stream and decrypt a TD512 sub-block chunk directly to disk, lowering peak RAM usage.

        Returns (True, b'') when the full chunk was streamed, hash-verified, and written.
        Returns (False, buffered_bytes) when the chunk uses a non-TD512 legacy container format.
        """
        import hashlib

        hasher = hashlib.sha256()
        raw_buf = bytearray()
        total_streamed = 0
        is_td512: bool | None = None
        block_size = 0
        plaintext_total = 0
        num_blocks = 0
        subblock_idx = 0
        write_offset = base_offset

        async for piece in telegram_comms.download_chunk_streaming(client, message, progress_cb):
            total_streamed += len(piece)
            hasher.update(piece)
            raw_buf.extend(piece)

            if is_td512 is None:
                if len(raw_buf) < cr.SUBBLOCK_HEADER_SIZE:
                    continue
                is_td512 = bytes(raw_buf[: len(cr.SUBBLOCK_MAGIC)]) == cr.SUBBLOCK_MAGIC
                if not is_td512:
                    continue
                _magic, version, block_size, plaintext_total = cr._SUBBLOCK_HEADER_STRUCT.unpack_from(raw_buf, 0)
                if version != 1 or block_size <= 0 or plaintext_total < 0:
                    raise ValueError(f"Invalid TD512 header for chunk {part_num}")
                num_blocks = (plaintext_total + block_size - 1) // block_size if plaintext_total > 0 else 0
                del raw_buf[: cr.SUBBLOCK_HEADER_SIZE]

            if not is_td512:
                continue

            # Parse and decrypt each completed fixed-overhead sub-block frame as soon as it arrives
            while subblock_idx < num_blocks:
                expected_plain_len = min(block_size, plaintext_total - subblock_idx * block_size)
                frame_len = cr.SUBBLOCK_OVERHEAD + expected_plain_len
                if len(raw_buf) < frame_len:
                    break
                frame_bytes = bytes(raw_buf[:frame_len])
                del raw_buf[:frame_len]
                written = await loop.run_in_executor(
                    None,
                    fp.decrypt_subblock_and_write,
                    frame_bytes,
                    key,
                    subblock_idx,
                    expected_plain_len,
                    write_offset,
                    file_handle,
                    write_lock,
                )
                write_offset += written
                subblock_idx += 1

        if not is_td512:
            return False, bytes(raw_buf)

        if subblock_idx != num_blocks or raw_buf:
            raise ValueError(f"Truncated TD512 stream for chunk {part_num}: got {subblock_idx}/{num_blocks} blocks")

        actual_hash = hasher.hexdigest()
        if actual_hash != part_hash:
            raise ValueError(f"Hash mismatch for chunk {part_num}. Expected {part_hash}, got {actual_hash}")
        if streamed_bytes_ref is not None:
            streamed_bytes_ref[0] = total_streamed
        return True, b""

    @staticmethod
    async def _fetch_download_messages_batched(client, by_group_msg_ids: dict, batch_size: int = 100) -> dict:
        """Fetch Telegram messages per group in slices of batch_size to avoid large-file truncation."""
        msg_map = {}
        for target_gid, raw_ids in by_group_msg_ids.items():
            for i in range(0, len(raw_ids), batch_size):
                batch_ids = raw_ids[i:i + batch_size]
                messages = await client.get_messages(target_gid, ids=batch_ids)
                for m in (messages or []):
                    if m:
                        msg_map[(target_gid, m.id)] = m
        return msg_map

    @staticmethod
    async def _dispatch_chunks(
        shared_state: 'SharedState',
        group_id: int,
        original_file_hash: str,
        total_size: int,
        producer_factory: Callable,
        progress_callback: Callable | None = None,
        resume_context: Optional[List] = None,
        chunk_callback: Optional[Callable[[int, int, str], None]] = None,
        log_label: str = "Upload",
        chunk_senders_out: Optional[dict[int, int]] = None,
    ) -> list:
        """Shared bounded-RAM producer/worker upload loop with bot failover."""
        split_files_info = list(resume_context) if resume_context else []
        completed_parts = {item[0] for item in split_files_info}

        loop = asyncio.get_running_loop()
        chunk_buf_sem = TransferDispatcher._get_chunk_buffer_sem(loop)
        key = cr.generate_key(original_file_hash[:32], original_file_hash[-32:])

        completed_bytes_ref = [fp.compute_completed_parts_bytes(completed_parts, total_size)]
        active_chunk_progress: dict[int, int] = {}
        get_progress_cb = TransferDispatcher._make_progress_tracker(
            total_size, completed_bytes_ref, active_chunk_progress, progress_callback
        )

        active_bots = [b for b in getattr(shared_state, 'clients_pool', []) if b and b.is_connected()]
        estimated_parts = max(1, (total_size + fp.CHUNK_SIZE - 1) // fp.CHUNK_SIZE) if total_size > 0 else 1
        max_workers = min(len(active_bots), estimated_parts) if active_bots else 1
        queue: asyncio.Queue = asyncio.Queue(maxsize=max(2, max_workers))

        async def worker():
            while True:
                item = await queue.get()
                if item is None:
                    queue.task_done()
                    break

                part_num, part_bytes = item
                active_chunk_progress[part_num] = 0
                try:
                    part_hash = await loop.run_in_executor(None, cr.hash_bytes, part_bytes)
                    global_msg_id = await TransferDispatcher._upload_chunk_with_failover(
                        shared_state,
                        group_id,
                        part_num,
                        part_bytes,
                        get_progress_cb(part_num),
                        chunk_senders_out=chunk_senders_out,
                    )
                    split_files_info.append([part_num, global_msg_id, part_hash])

                    active_chunk_progress.pop(part_num, None)
                    completed_bytes_ref[0] = min(total_size, completed_bytes_ref[0] + len(part_bytes))
                    if chunk_callback:
                        chunk_callback(part_num, global_msg_id, part_hash)
                except Exception as e:
                    logger.error(f"{log_label} worker upload failed for part {part_num}: {e}")
                    raise
                finally:
                    active_chunk_progress.pop(part_num, None)
                    chunk_buf_sem.release()
                    queue.task_done()

        prod_task = asyncio.create_task(
            producer_factory(loop, key, completed_parts, chunk_buf_sem, queue, max_workers)
        )
        worker_tasks = [asyncio.create_task(worker()) for _ in range(max_workers)]

        try:
            await asyncio.gather(prod_task, *worker_tasks)
        except asyncio.CancelledError:
            logger.info("%s dispatch cancelled.", log_label)
            # asyncio.gather already propagates cancel() to child tasks; await them without double-cancelling cleanup.
            await asyncio.gather(prod_task, *worker_tasks, return_exceptions=True)
            raise
        except Exception as e:
            logger.error("%s dispatch failed: %s", log_label, e)
            for task in (prod_task, *worker_tasks):
                if not task.done():
                    task.cancel()
            await asyncio.gather(prod_task, *worker_tasks, return_exceptions=True)
            raise
        finally:
            pending_tasks = [t for t in (prod_task, *worker_tasks) if not t.done()]
            if pending_tasks:
                for task in pending_tasks:
                    task.cancel()
                await asyncio.gather(*pending_tasks, return_exceptions=True)
            while not queue.empty():
                leftover = queue.get_nowait()
                if leftover is not None:
                    chunk_buf_sem.release()
                queue.task_done()

        split_files_info.sort(key=lambda x: x[0])
        return split_files_info

    @staticmethod
    async def dispatch_upload(
        shared_state: 'SharedState',
        group_id: int,
        file_path: str,
        original_file_hash: str,
        progress_callback: Callable | None = None,
        resume_context: Optional[List] = None,
        chunk_callback: Optional[Callable[[int, int, str], None]] = None,
        chunk_senders_out: Optional[dict[int, int]] = None,
    ) -> list:
        """Stream-encrypt a file and upload parts concurrently with bot failover and bounded RAM."""
        loop = asyncio.get_running_loop()
        total_size = await loop.run_in_executor(None, os.path.getsize, file_path)
        subblock_parts = fp.resolve_video_subblock_parts(file_path, total_size)

        async def producer_factory(cur_loop, key, completed_parts, chunk_buf_sem, queue, max_workers):
            generator = fp.stream_split_and_encrypt(
                file_path, key, completed_parts, subblock_part_nums=subblock_parts
            )
            pending_gen_fut = None
            try:
                while True:
                    await chunk_buf_sem.acquire()
                    enqueued = False
                    try:
                        pending_gen_fut = cur_loop.run_in_executor(None, next, generator, None)
                        result = await asyncio.shield(pending_gen_fut)
                        pending_gen_fut = None
                        if result is None:
                            chunk_buf_sem.release()
                            break
                        part_num, part_bytes = result
                        if part_num in completed_parts:
                            chunk_buf_sem.release()
                            continue
                        await queue.put((part_num, part_bytes))
                        enqueued = True
                    except Exception as e:
                        if not enqueued:
                            chunk_buf_sem.release()
                        logger.error(f"Error in encryption stream: {e}")
                        raise
                    except BaseException:
                        if not enqueued:
                            chunk_buf_sem.release()
                        raise

                for _ in range(max_workers):
                    await queue.put(None)
            finally:
                if pending_gen_fut is not None and not pending_gen_fut.done():
                    try:
                        await asyncio.wait({pending_gen_fut})
                    except BaseException:
                        pass
                generator.close()

        return await TransferDispatcher._dispatch_chunks(
            shared_state=shared_state,
            group_id=group_id,
            original_file_hash=original_file_hash,
            total_size=total_size,
            producer_factory=producer_factory,
            progress_callback=progress_callback,
            resume_context=resume_context,
            chunk_callback=chunk_callback,
            log_label="Upload",
            chunk_senders_out=chunk_senders_out,
        )

    @staticmethod
    async def dispatch_upload_stream(
        shared_state: 'SharedState',
        group_id: int,
        async_chunk_iter,
        original_file_hash: str,
        total_size: int,
        start_part_num: int = 1,
        progress_callback: Callable | None = None,
        resume_context: Optional[List] = None,
        chunk_callback: Optional[Callable[[int, int, str], None]] = None,
        chunk_encryptor: Optional[Callable[[int, bytes, bytes], bytes]] = None,
        chunk_senders_out: Optional[dict[int, int]] = None,
    ) -> list:
        """Encrypt and upload an unbounded async stream of <=8 MB plaintext chunks without touching local disk."""
        async def producer_factory(cur_loop, key, completed_parts, chunk_buf_sem, queue, max_workers):
            part_idx = 0
            try:
                async for raw_chunk in async_chunk_iter:
                    part_num = int(start_part_num) + part_idx
                    part_idx += 1
                    if part_num in completed_parts:
                        continue
                    await chunk_buf_sem.acquire()
                    enqueued = False
                    try:
                        chunk_bytes = bytes(raw_chunk)
                        if chunk_encryptor is not None:
                            encrypted_bytes = await cur_loop.run_in_executor(
                                None, chunk_encryptor, part_num, chunk_bytes, key
                            )
                        else:
                            encrypted_bytes = await cur_loop.run_in_executor(
                                None, cr.encrypt, chunk_bytes, key
                            )
                        await queue.put((part_num, encrypted_bytes))
                        enqueued = True
                    except BaseException:
                        if not enqueued:
                            chunk_buf_sem.release()
                        raise

                for _ in range(max_workers):
                    await queue.put(None)
            finally:
                if hasattr(async_chunk_iter, "aclose"):
                    try:
                        await async_chunk_iter.aclose()
                    except Exception:
                        pass

        return await TransferDispatcher._dispatch_chunks(
            shared_state=shared_state,
            group_id=group_id,
            original_file_hash=original_file_hash,
            total_size=total_size,
            producer_factory=producer_factory,
            progress_callback=progress_callback,
            resume_context=resume_context,
            chunk_callback=chunk_callback,
            log_label="Stream upload",
            chunk_senders_out=chunk_senders_out,
        )

    @staticmethod
    async def dispatch_download(
        shared_state: 'SharedState',
        file_details: dict,
        save_path: str,
        progress_callback: Callable | None = None,
        completed_parts: Optional[Set[int]] = None,
        chunk_callback: Optional[Callable[[int], None]] = None,
    ) -> None:
        """Fetch message metadata in batches and download/decrypt file chunks concurrently."""
        if completed_parts is None:
            completed_parts = set()

        completed_parts = set(completed_parts) if completed_parts else set()

        chunks = file_details['chunks']
        total_size = int(file_details['size'])
        file_hash = file_details['hash']
        key = cr.generate_key(file_hash[:32], file_hash[-32:])
        part_path = f"{save_path}{PART_SUFFIX}"

        loop = asyncio.get_running_loop()
        part_exists = await loop.run_in_executor(None, os.path.exists, part_path)
        part_size_matches = bool(
            part_exists and await loop.run_in_executor(None, os.path.getsize, part_path) == total_size
        )

        if completed_parts and not part_size_matches:
            save_already_ready = bool(
                len(completed_parts) == len(chunks)
                and not part_exists
                and await loop.run_in_executor(None, os.path.exists, save_path)
                and await loop.run_in_executor(None, os.path.getsize, save_path) == total_size
            )
            if save_already_ready:
                logger.info("Final download file already present with expected size; skipping download loop.")
                return
            logger.warning(
                "Partial file '%s' missing or size-mismatched for resume; clearing %d completed parts.",
                part_path, len(completed_parts),
            )
            completed_parts = set()

        if len(completed_parts) == len(chunks):
            logger.info("All parts marked as completed. Skipping download loop.")
            if part_exists:
                await loop.run_in_executor(None, os.replace, part_path, save_path)
            return

        await loop.run_in_executor(None, fp.prepare_download_file, part_path, total_size)

        completed_bytes_ref = [fp.compute_completed_parts_bytes(completed_parts, total_size)]
        active_chunk_progress: dict[int, int] = {}
        get_progress_cb = TransferDispatcher._make_progress_tracker(
            total_size, completed_bytes_ref, active_chunk_progress, progress_callback
        )

        queue: asyncio.Queue = asyncio.Queue()
        by_group_msg_ids = defaultdict(list)
        for chunk in chunks:
            if chunk['part_num'] not in completed_parts:
                g_idx, raw_id = utils.decode_global_msg_id(chunk['message_id'])
                target_gid = shared_state.get_telegram_group_id(g_idx)
                by_group_msg_ids[target_gid].append(raw_id)
                await queue.put(chunk)

        logger.debug(f"Download: decoded {len(chunks)} chunks across {len(by_group_msg_ids)} groups")
        total_pending = sum(len(ids) for ids in by_group_msg_ids.values())
        if total_pending == 0:
            logger.info("No pending chunks left to download.")
            if await loop.run_in_executor(None, os.path.exists, part_path):
                await loop.run_in_executor(None, os.replace, part_path, save_path)
            return

        msg_map = await TransferDispatcher._fetch_download_messages_batched(shared_state.client, by_group_msg_ids)
        if len(msg_map) != total_pending:
            raise ValueError(f"Requested {total_pending} chunks but only got {len(msg_map)}. Cloud messages missing.")

        client_hub = getattr(shared_state, 'client_hub', None)
        if client_hub is not None and getattr(client_hub, 'sender_cache', None) is not None:
            for (target_gid, _raw_id), msg_obj in msg_map.items():
                client_hub.sender_cache.put_from_message(target_gid, msg_obj)

        active_bots = [b for b in getattr(shared_state, 'clients_pool', []) if b and b.is_connected()]
        max_workers = len(active_bots) if active_bots else 1

        # Pre-fetch chunk Message handles in batches per assigned worker bot (including single-chunk downloads)
        worker_msg_maps: dict[int, dict] = {}
        if active_bots and total_pending >= 1:
            bot_group_ids: dict[int, dict[int, list[int]]] = {id(b): defaultdict(list) for b in active_bots}
            for chunk in chunks:
                p_num = chunk['part_num']
                if p_num not in completed_parts:
                    g_idx, raw_id = utils.decode_global_msg_id(chunk['message_id'])
                    target_gid = shared_state.get_telegram_group_id(g_idx)
                    main_msg = msg_map.get((target_gid, raw_id))
                    preferred = TransferDispatcher._resolve_preferred_download_clients(
                        shared_state, start_index=p_num - 1, msg_obj=main_msg
                    )
                    if preferred and preferred[0] is not shared_state.client:
                        bot_group_ids[id(preferred[0])][target_gid].append(raw_id)

            async def _fetch_for_bot(bot_client, grouped_ids):
                try:
                    return id(bot_client), await TransferDispatcher._fetch_download_messages_batched(bot_client, grouped_ids)
                except Exception as exc:
                    logger.debug(f"Worker batch message prefetch failed, will fall back per-chunk: {exc}")
                    return id(bot_client), {}

            prefetch_results = await asyncio.gather(
                *[_fetch_for_bot(b, bot_group_ids[id(b)]) for b in active_bots if bot_group_ids[id(b)]]
            )
            for bot_obj_id, fetched in prefetch_results:
                if fetched:
                    worker_msg_maps[bot_obj_id] = fetched

        download_buf_sem = TransferDispatcher._get_download_buffer_sem(loop)
        for _ in range(max_workers):
            await queue.put(None)

        download_handle = None
        write_lock = None
        if await loop.run_in_executor(None, os.path.exists, part_path):
            download_handle = await loop.run_in_executor(None, open, part_path, 'r+b')
            write_lock = threading.Lock()

        async def worker():
            while True:
                item = await queue.get()
                if item is None:
                    queue.task_done()
                    break

                part_num = item['part_num']
                msg_id = item['message_id']
                part_hash = item['part_hash']
                g_idx, raw_msg_id = utils.decode_global_msg_id(msg_id)
                target_group_id = shared_state.get_telegram_group_id(g_idx)

                active_chunk_progress[part_num] = 0
                try:
                    if not msg_map.get((target_group_id, raw_msg_id)):
                        raise ValueError(
                            f"Download chunk {part_num} message {raw_msg_id} not found in msg_map"
                        )
                    async with download_buf_sem:
                        await TransferDispatcher._download_chunk_with_failover(
                            shared_state, loop, key, part_path, target_group_id, raw_msg_id,
                            part_num, part_hash, get_progress_cb(part_num),
                            msg_map=msg_map, worker_msg_maps=worker_msg_maps,
                            file_handle=download_handle, write_lock=write_lock,
                            file_hash=file_hash,
                        )
                    active_chunk_progress.pop(part_num, None)
                    completed_bytes_ref[0] = min(total_size, completed_bytes_ref[0] + fp.CHUNK_SIZE)
                    if chunk_callback:
                        chunk_callback(part_num)
                except Exception as e:
                    logger.error(f"Worker download failed for part {part_num}: {e}")
                    raise
                finally:
                    active_chunk_progress.pop(part_num, None)
                    queue.task_done()

        def _close_download_handle_safely() -> None:
            if download_handle is None:
                return
            if write_lock is not None:
                with write_lock:
                    try:
                        download_handle.flush()
                    finally:
                        download_handle.close()
            else:
                try:
                    download_handle.flush()
                finally:
                    download_handle.close()

        worker_tasks = [asyncio.create_task(worker()) for _ in range(max_workers)]
        try:
            await asyncio.gather(*worker_tasks)
        except asyncio.CancelledError:
            logger.info("Download dispatch cancelled.")
            for w in worker_tasks:
                w.cancel()
            await asyncio.gather(*worker_tasks, return_exceptions=True)
            raise
        except Exception as e:
            logger.error("Download dispatch failed: %s", e)
            for w in worker_tasks:
                w.cancel()
            await asyncio.gather(*worker_tasks, return_exceptions=True)
            raise
        finally:
            pending_workers = [w for w in worker_tasks if not w.done()]
            if pending_workers:
                for w in pending_workers:
                    w.cancel()
                await asyncio.gather(*pending_workers, return_exceptions=True)
            if download_handle is not None:
                await loop.run_in_executor(None, _close_download_handle_safely)

        # Atomically promote .tdrive.part to final path only after all chunks succeed and verify
        if await loop.run_in_executor(None, os.path.exists, part_path):
            await loop.run_in_executor(None, os.replace, part_path, save_path)
