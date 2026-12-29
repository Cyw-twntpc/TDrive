from telethon.tl.functions.channels import CreateChannelRequest, LeaveChannelRequest
from telethon.tl.functions.messages import (
    CheckChatInviteRequest,
    ExportChatInviteRequest,
    GetExportedChatInvitesRequest,
    ImportChatInviteRequest,
    SetHistoryTTLRequest,
)
from telethon.tl.functions.account import UpdateNotifySettingsRequest
from telethon.tl.types import ChatInviteAlready, InputNotifyPeer, InputPeerNotifySettings, InputUserSelf
from telethon.errors import (
    FilePartMissingError,
    FloodWaitError,
    InviteHashExpiredError,
    InviteHashInvalidError,
    RpcCallFailError,
    ServerError,
    TimedOutError,
    UserAlreadyParticipantError,
)
import asyncio
from contextvars import ContextVar
import logging
import random
import io
import re
import time
from typing import Any, Callable, List, TypeVar, Awaitable, Optional

from core_app.core import crypto_handler as cr
from core_app.core import share_crypto
from core_app.infrastructure.local_fs import file_processor as fp
from core_app.migrations import decrypt_with_migrations

logger = logging.getLogger(__name__)

CALLBACK_ELAPSED = 0.5 # seconds - Throttle UI updates
MAX_FLOOD_WAIT_SLEEP_SECONDS = 60
RETRIABLE_EXCEPTIONS = (
    OSError,
    asyncio.TimeoutError,
    ServerError,
    RpcCallFailError,
    TimedOutError,
    FilePartMissingError,
)

_rotation_locks: dict[asyncio.AbstractEventLoop, asyncio.Lock] = {}
_CHUNK_RETRY_POLICY: ContextVar[tuple[int, float] | None] = ContextVar("_chunk_retry_policy", default=None)
# Tracks a (client_obj_id, group_id, raw_msg_id) confirmed missing by download_chunk_progressive
# within an active retry-policy scope so the immediate encrypted fallback skips a duplicate RPC.
_PROGRESSIVE_MISSING_CHUNK: ContextVar[tuple[int, int, int] | None] = ContextVar(
    "_progressive_missing_chunk", default=None
)


def _get_rotation_lock() -> asyncio.Lock:
    """Return a per-event-loop asyncio.Lock for storage group rotation."""
    loop = asyncio.get_running_loop()
    lock = _rotation_locks.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _rotation_locks[loop] = lock
    return lock

T = TypeVar('T')

async def _retry_with_backoff(
    func: Callable[[], Awaitable[T]], 
    max_retries: int = 5, 
    base_delay: float = 1.0, 
    max_delay: float = 32.0,
    max_flood_wait: float = MAX_FLOOD_WAIT_SLEEP_SECONDS,
) -> T:
    """Executes async function with exponential backoff, transient RPC retries, and capped FloodWait handling."""
    attempt = 0
    flood_attempts = 0
    while True:
        try:
            return await func()
        except asyncio.CancelledError:
            raise
        except FloodWaitError as e:
            if e.seconds > max_flood_wait:
                logger.warning(
                    f"FloodWaitError ({e.seconds}s) exceeds cap ({max_flood_wait}s); aborting retry to allow failover."
                )
                raise
            flood_attempts += 1
            if flood_attempts > max_retries:
                logger.error(f"FloodWaitError retries exceeded ({max_retries}): {e}")
                raise
            logger.warning(f"FloodWaitError: Sleeping for {e.seconds} seconds.")
            await asyncio.sleep(e.seconds)
        except RETRIABLE_EXCEPTIONS as e: 
            # Do not retry synchronously-failing disconnected Telethon sender calls;
            # a disconnected client cannot recover without an explicit reconnect.
            if isinstance(e, ConnectionError) and "cannot send requests while disconnected" in str(e).lower():
                logger.warning(f"Aborting retry: Telegram client is disconnected ({e}).")
                raise
            attempt += 1
            if attempt > max_retries:
                logger.error(f"Operation failed after {max_retries} attempts: {e}")
                raise
            
            delay = min(base_delay * (2 ** (attempt - 1)), max_delay)
            jitter = random.uniform(0, 0.5 * delay)
            sleep_time = delay + jitter
            
            logger.warning(f"Operation failed (Attempt {attempt}/{max_retries}): {e}. Retrying in {sleep_time:.2f}s...")
            await asyncio.sleep(sleep_time)
        except Exception as e:
             logger.error(f"Non-retriable error: {e}")
             raise

async def _ensure_no_ttl(shared_state, group_id: int):
    """Disables auto-delete (TTL) on the storage group. Uses main user account."""
    client = shared_state.client
    try:
        entity = await client.get_entity(group_id)
        current_ttl = getattr(entity, 'ttl_period', 0)
        
        if current_ttl and current_ttl > 0:
            logger.info(f"Auto-delete is enabled (TTL: {current_ttl}s) for group {group_id}. Disabling it...")
            await client(SetHistoryTTLRequest(peer=entity, period=0))
            logger.info("Auto-delete successfully disabled.")
    except Exception as e:
        logger.warning(f"Failed to check or disable auto-delete (TTL) for group {group_id}: {e}")

async def _ensure_permanently_muted(shared_state, group_id: int):
    """Permanently mutes notifications (mute_until=2147483647) for the given storage group. Uses main user account."""
    client = shared_state.client
    try:
        input_peer = await client.get_input_entity(group_id)
        peer_notify = InputNotifyPeer(peer=input_peer)
        settings = InputPeerNotifySettings(mute_until=2147483647)
        await client(UpdateNotifySettingsRequest(peer=peer_notify, settings=settings))
        logger.info(f"Permanently muted notifications for group {group_id}.")
    except Exception as e:
        logger.warning(f"Failed to permanently mute notifications for group {group_id}: {e}")

async def get_group_message_count(client, group_id: int) -> int:
    """Returns the total number of messages in the given storage group using client.get_messages(group_id, limit=0)."""
    try:
        res = await client.get_messages(group_id, limit=0)
        return getattr(res, 'total', 0) if res is not None else 0
    except Exception as e:
        logger.error(f"Failed to get message count for group {group_id}: {e}")
        return 0

async def get_all_tdrive_groups(shared_state) -> list[tuple[int, int, str]]:
    r"""
    Scans all dialogs using await client.get_dialogs(limit=None).
    Matches dialog names using regex (e.g. r"^TDrive(_\d+|\s+\d+)?$" or r"^TDrive(\s+\d+)?$").
    Extracts group_index (index 0 or 1 for "TDrive", N for "TDrive_N" / "TDrive N").
    Returns sorted list of (group_index, telegram_group_id, group_name).
    Uses main user account.
    """
    client = shared_state.client
    try:
        dialogs = await client.get_dialogs(limit=None)
        pattern = re.compile(r"^TDrive(?:[_\s]+(\d+))?$")
        groups = []
        for dialog in dialogs:
            if getattr(dialog, 'is_group', None) is False:
                continue
            name = getattr(dialog, 'name', '') or ""
            match = pattern.match(name)
            if match:
                idx_str = match.group(1)
                group_index = int(idx_str) if idx_str is not None else 1
                if group_index < 1:
                    continue
                group_id = getattr(dialog, 'id', None)
                if group_id is not None:
                    groups.append((group_index, group_id, name))
        
        groups.sort(key=lambda x: x[0])
        logger.debug(f"Discovered {len(groups)} TDrive storage groups: {[g[2] for g in groups]}")
        return groups
    except Exception as e:
        logger.error(f"Failed to scan TDrive storage groups: {e}")
        return []

async def rotate_storage_group(shared_state, db_connection=None) -> tuple[int, int]:
    """
    Creates a new storage group (e.g. TDrive_2, TDrive_3 based on max_index + 1),
    calls _ensure_permanently_muted and _ensure_no_ttl on the new group,
    updates storage_groups SQLite table, updates shared_state,
    and returns (new_group_index, new_telegram_group_id).
    Uses main user account.
    """
    client = shared_state.client
    try:
        # Determine existing max index using cached group_id_map before scanning all Telegram dialogs
        known_indices = []
        existing_map = getattr(shared_state, 'group_id_map', None)
        if existing_map:
            known_indices.extend(existing_map.keys())
        else:
            existing_groups = await get_all_tdrive_groups(shared_state)
            known_indices.extend(g[0] for g in existing_groups)
        if hasattr(shared_state, 'active_group_index') and shared_state.active_group_index is not None:
            known_indices.append(shared_state.active_group_index)

        max_index = max(known_indices) if known_indices else 1
        new_index = max_index + 1 if max_index >= 1 else 2
        new_group_name = f"TDrive_{new_index}"

        logger.info(f"Rotating storage group. Creating new group '{new_group_name}' (index {new_index})...")
        result = await client(CreateChannelRequest(
            title=new_group_name,
            about="TDrive Storage Group. Do not delete.",
            megagroup=True
        ))
        chats = getattr(result, 'chats', [])
        channel = chats[0] if chats else None
        raw_id = getattr(channel, 'id', None) if channel else None
        if channel is None or raw_id is None:
            raise RuntimeError("CreateChannelRequest returned no valid channel")
        val = int(raw_id)
        if val == 0:
            raise RuntimeError("CreateChannelRequest returned channel with id=0")
        raw_str = str(val)
        new_group_id = val if raw_str.startswith("-100") else int(f"-100{abs(val)}")

        await _ensure_permanently_muted(shared_state, new_group_id)
        await _ensure_no_ttl(shared_state, new_group_id)

        # Update Database storage_groups table
        if db_connection is None:
            from core_app.infrastructure.database.main_db.database import DatabaseConnection
            if DatabaseConnection._instance is not None:
                db_connection = DatabaseConnection._instance

        if db_connection is not None:
            try:
                with db_connection.batch_write():
                    with db_connection.transaction() as conn:
                        cursor = conn.cursor()
                        db_connection._execute_write(
                            cursor,
                            "UPDATE storage_groups SET is_active = 0 WHERE is_active = 1",
                            (),
                            score=1,
                        )
                        now_str = time.strftime('%Y-%m-%d %H:%M:%S')
                        db_connection._execute_write(
                            cursor,
                            "INSERT INTO storage_groups (group_index, telegram_group_id, group_name, created_at, msg_count, is_active) VALUES (?, ?, ?, ?, ?, ?) "
                            "ON CONFLICT(group_index) DO UPDATE SET telegram_group_id = excluded.telegram_group_id, group_name = excluded.group_name, "
                            "created_at = excluded.created_at, msg_count = excluded.msg_count, is_active = excluded.is_active",
                            (new_index, new_group_id, new_group_name, now_str, 0, 1),
                            score=20,
                        )
            except Exception as dbe:
                logger.error(f"Failed to update storage_groups DB table during rotation: {dbe}")
                raise

        # Update shared_state
        if shared_state is not None:
            shared_state.active_group_index = new_index
            if not hasattr(shared_state, 'group_id_map') or shared_state.group_id_map is None:
                shared_state.group_id_map = {}
            shared_state.group_id_map[new_index] = new_group_id
            shared_state.current_group_msg_count = 0
            shared_state.group_id = new_group_id

        # Invite and promote existing worker bots to the newly created storage group
        bot_usernames = set()
        if db_connection is not None:
            try:
                from core_app.infrastructure.telegram.bot_manager import BotManager
                for bot_info in BotManager(db_connection).get_all_bots():
                    if bot_info.get('username'):
                        bot_usernames.add(bot_info['username'])
            except Exception as b_err:
                logger.warning(f"Failed to query worker bots for group rotation: {b_err}")

        for pool_client in getattr(shared_state, 'clients_pool', []) or []:
            worker_name = getattr(pool_client, 'tdrive_worker_name', None)
            if worker_name:
                bot_usernames.add(worker_name)

        if bot_usernames:
            from core_app.infrastructure.telegram.bot_manager import BotManager
            bot_mgr = BotManager(db_connection) if db_connection is not None else BotManager()
            for username in sorted(bot_usernames):
                try:
                    await bot_mgr.invite_and_promote_bot_to_group(shared_state, username, new_group_id)
                except Exception as inv_err:
                    logger.warning(f"Failed to invite/promote worker bot @{username} to rotated group {new_group_id}: {inv_err}")

        logger.info(f"Successfully rotated storage group to index {new_index} (ID: {new_group_id}).")
        return (new_index, new_group_id)

    except Exception as e:
        logger.error(f"Failed to rotate storage group: {e}", exc_info=True)
        raise

async def check_and_rotate_group_if_needed(shared_state, db_connection=None) -> tuple[int, int] | None:
    """
    Checks if current_group_msg_count >= 995000 (or max_group_messages).
    If so, performs group rotation under _rotation_lock with double-checked count verification.
    Uses main user account.
    """
    threshold = getattr(shared_state, 'max_group_messages', 995000)
    current_count = getattr(shared_state, 'current_group_msg_count', 0)
    if current_count >= threshold:
        async with _get_rotation_lock():
            current_count = getattr(shared_state, 'current_group_msg_count', 0)
            if current_count >= threshold:
                logger.info(f"Current group message count ({current_count}) >= threshold ({threshold}). Triggering auto group rotation...")
                return await rotate_storage_group(shared_state, db_connection=db_connection)
    logger.debug(f"Group msg count ({current_count}) below threshold ({threshold}), no rotation needed")
    return None

# Note: Group ID saving/loading logic should be moved to AuthService or similar high-level manager.
# telegram_comms should just be given a group_id to work with.
# For compatibility with existing calls, we might keep get_group helper here but purely functional.

async def get_group_id(shared_state, group_name: str = "TDrive") -> int | None:
    """Finds or creates the dedicated storage group on Telegram. Uses main user account."""
    client = shared_state.client
    try:
        dialogs = await client.get_dialogs(limit=None)
        for dialog in dialogs:
            if dialog.is_group and dialog.name == group_name:
                await _ensure_no_ttl(shared_state, dialog.id)
                await _ensure_permanently_muted(shared_state, dialog.id)
                return dialog.id

        logger.info(f"Group '{group_name}' not found, creating a new one...")
        result = await client(CreateChannelRequest(
            title=group_name,
            about="TDrive Storage Group. Do not delete.",
            megagroup=True
        ))
        channel = result.chats[0]
        group_id = int(f"-100{channel.id}")
        await _ensure_no_ttl(shared_state, group_id)
        await _ensure_permanently_muted(shared_state, group_id)
        return group_id
    except Exception as e:
        logger.error(f"Failed to find or create group: {e}", exc_info=True)
        return None

async def upload_single_chunk(client, group_id: int, part_bytes: bytes, progress_callback: Callable | None = None):
    """Uploads a single byte sequence with backoff and retry, disguised as an mp4."""
    async def _upload_chunk():
        f = io.BytesIO(part_bytes)
        f.name = "chunk.txt"
        return await client.send_file(
            group_id,
            file=f,
            force_document=True,
            progress_callback=progress_callback
        )
    policy = _CHUNK_RETRY_POLICY.get()
    if policy is not None:
        return await _retry_with_backoff(_upload_chunk, max_retries=policy[0], max_flood_wait=policy[1])
    return await _retry_with_backoff(_upload_chunk)

async def upload_data_as_file(client, group_id: int, data_bytes: bytes, original_hash: str, 
                              progress_callback: Callable | None = None) -> list:
    """
    Uploads raw bytes as a file (stream split and encrypted).
    Used for thumbnails DB, preview images, and Map Files.
    """
    loop = asyncio.get_running_loop()
    try:
        key = cr.generate_key(original_hash[:32], original_hash[-32:])
        total_size = len(data_bytes)
        
        mv = memoryview(data_bytes)
        num_chunks = max(1, (total_size + fp.CHUNK_SIZE - 1) // fp.CHUNK_SIZE) if total_size > 0 else 1

        split_files_info = []
        uploaded_accumulated = 0

        for idx in range(num_chunks):
            start = idx * fp.CHUNK_SIZE
            chunk_view = mv[start:start + fp.CHUNK_SIZE]
            part_num = idx + 1
            encrypted_chunk = await loop.run_in_executor(None, cr.encrypt, chunk_view, key)
            part_hash = await loop.run_in_executor(None, cr.hash_bytes, encrypted_chunk)
            base_offset = uploaded_accumulated
            plain_chunk_len = len(chunk_view)
            
            async def _upload_chunk(_enc=encrypted_chunk, _base=base_offset):
                f = io.BytesIO(_enc)
                f.name = "chunk.txt"
                return await client.send_file(
                    group_id,
                    file=f,
                    force_document=True,
                    progress_callback=(
                        lambda c, _t, _b=_base: progress_callback(min(total_size, _b + c), total_size)
                    ) if progress_callback else None
                )

            message = await _retry_with_backoff(_upload_chunk)
            split_files_info.append([part_num, message.id, part_hash])
            
            uploaded_accumulated = min(total_size, uploaded_accumulated + plain_chunk_len)
            if progress_callback:
                progress_callback(uploaded_accumulated, total_size)

        return split_files_info

    except Exception as e:
        logger.error(f"Data upload failed: {e}", exc_info=True)
        raise

async def download_data_as_bytes(client, group_id: int, msg_ids: List[int], original_hash: str) -> Optional[bytes]:
    """
    Downloads messages with backoff retry and reassembles them into bytes in memory.
    Aborts and returns None if any chunk yields empty media to prevent corrupt payloads.
    """
    try:
        messages = await _retry_with_backoff(lambda: client.get_messages(group_id, ids=msg_ids))
        messages = [m for m in (messages or []) if m]

        client_name = getattr(client, "tdrive_worker_name", "Main_Account") if client is not None else "unknown"
        if not messages:
            logger.warning(f"download_data_as_bytes: no messages returned for {msg_ids} (client={client_name}, group={group_id})")
            return None

        if len(messages) != len(msg_ids):
            logger.error(
                f"download_data_as_bytes: chunk count mismatch: requested {len(msg_ids)}, got {len(messages)} "
                f"(client={client_name}, group={group_id})."
            )
            return None

        key = cr.generate_key(original_hash[:32], original_hash[-32:])
        final_buffer = io.BytesIO()

        loop = asyncio.get_running_loop()
        for idx, message in enumerate(messages):
            encrypted_bytes = await _retry_with_backoff(lambda m=message: m.download_media(file=bytes))  # type: ignore[misc]
            if not encrypted_bytes:
                logger.error(f"download_data_as_bytes: message {idx} returned empty media; aborting to avoid corrupt data")
                return None

            decrypted_chunk = await loop.run_in_executor(
                None, decrypt_with_migrations, encrypted_bytes, key, "file_chunk", original_hash[:32], original_hash[-32:]
            )
            final_buffer.write(decrypted_chunk)

        result = final_buffer.getvalue()
        return result

    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.error(f"download_data_as_bytes failed: {e}", exc_info=True)
        return None

async def download_single_chunk(client, message, progress_callback: Callable | None = None) -> bytes:
    """Downloads a single media chunk with backoff and retry."""
    async def _download_chunk():
        return await client.download_media(message, file=bytes, progress_callback=progress_callback)
    policy = _CHUNK_RETRY_POLICY.get()
    if policy is not None:
        return await _retry_with_backoff(_download_chunk, max_retries=policy[0], max_flood_wait=policy[1])
    return await _retry_with_backoff(_download_chunk)


async def download_chunk_streaming(client, message, progress_callback: Callable | None = None):
    """Stream raw bytes from a Telegram media message without buffering the entire chunk in RAM."""
    media = getattr(message, "media", None)
    if media is None or not callable(getattr(client, "iter_download", None)):
        raw = await download_single_chunk(client, message, progress_callback)
        if raw:
            yield bytes(raw)
        return

    received = 0
    stream = client.iter_download(media, request_size=512 * 1024)
    try:
        async for piece in stream:
            data = bytes(piece)
            if not data:
                continue
            received += len(data)
            if progress_callback is not None:
                res = progress_callback(received, 0)
                if asyncio.iscoroutine(res):
                    await res
            yield data
    finally:
        if hasattr(stream, "aclose"):
            try:
                await stream.aclose()
            except Exception:
                pass
        elif hasattr(stream, "close"):
            try:
                stream.close()
            except Exception:
                pass


async def _download_media_parallel(
    client,
    msg: Any,
    file_size: int,
    parallel_workers: int = 4,
    retry_kwargs: dict | None = None,
) -> Optional[bytes]:
    """Download a media message using contiguous ranged slices in parallel via iter_download.

    Returns the assembled bytes on success, or None so callers fall back to sequential download.
    CancelledError always propagates immediately after cancelling sibling slice tasks.
    FloodWaitError aborts sibling tasks and propagates when a retry policy is active.
    """
    workers = max(1, min(int(parallel_workers), 4))
    if workers <= 1 or file_size < 2 * 1024 * 1024:
        return None

    part_size = 512 * 1024
    total_parts = (file_size + part_size - 1) // part_size
    parts_per_worker = (total_parts + workers - 1) // workers
    ranges: list[tuple[int, int]] = []
    for worker_idx in range(workers):
        start_part = worker_idx * parts_per_worker
        if start_part >= total_parts:
            break
        end_part = min(total_parts, start_part + parts_per_worker)
        slice_start = start_part * part_size
        slice_end = min(file_size, end_part * part_size)
        slice_len = slice_end - slice_start
        if slice_len > 0:
            ranges.append((slice_start, slice_len))

    if not ranges:
        return None

    media = getattr(msg, "media", None)
    if media is None:
        return None

    async def _read_slice(slice_start: int, slice_len: int) -> bytes:
        """Read one contiguous byte range from the media via iter_download."""
        collected = bytearray()
        stream = client.iter_download(
            media,
            offset=slice_start,
            request_size=part_size,
            limit=slice_len,
        )
        try:
            async for chunk in stream:
                if not chunk:
                    continue
                remaining = slice_len - len(collected)
                if remaining <= 0:
                    break
                collected.extend(bytes(chunk)[:remaining])
                if len(collected) >= slice_len:
                    break
        finally:
            close_fn = getattr(stream, "aclose", None) or getattr(stream, "close", None)
            if callable(close_fn):
                try:
                    close_result = close_fn()
                    if asyncio.iscoroutine(close_result):
                        await close_result
                except Exception:
                    pass
        if len(collected) != slice_len:
            raise IOError(f"Parallel slice short read: expected {slice_len}, got {len(collected)}")
        return bytes(collected)

    tasks = [asyncio.create_task(_read_slice(start, length)) for start, length in ranges]
    try:
        slices = await asyncio.gather(*tasks)
    except asyncio.CancelledError:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
    except FloodWaitError:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if retry_kwargs:
            raise
        logger.debug("Parallel download hit FloodWait without active policy; falling back to sequential download.")
        return None
    except Exception as exc:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        logger.debug("Parallel media download failed (%s); falling back to sequential download.", exc)
        return None

    assembled = bytearray(file_size)
    offset = 0
    for slice_bytes, (_, expected_len) in zip(slices, ranges):
        if not slice_bytes or len(slice_bytes) != expected_len:
            logger.debug("Parallel media download returned an unexpected slice length; falling back to sequential download.")
            return None
        end_offset = offset + len(slice_bytes)
        if end_offset > file_size:
            logger.debug("Parallel media download exceeded file_size; falling back to sequential download.")
            return None
        assembled[offset:end_offset] = slice_bytes
        offset = end_offset
    if offset != file_size:
        logger.debug(
            "Parallel media download length mismatch (expected %d, got %d); falling back to sequential download.",
            file_size,
            offset,
        )
        return None
    return bytes(assembled)


async def download_encrypted_chunk(
    client,
    group_id: int,
    raw_msg_id: int,
    *,
    prefetched_msg: Any = None,
    parallel_workers: int = 4,
) -> Optional[bytes]:
    """Download the raw AES-256-GCM ciphertext bytes of a single Telegram chunk with retry."""
    policy = _CHUNK_RETRY_POLICY.get()
    retry_kwargs: dict[str, Any] = {"max_retries": policy[0], "max_flood_wait": policy[1]} if policy is not None else {}
    missing_key = _PROGRESSIVE_MISSING_CHUNK.get()
    if missing_key is not None:
        _PROGRESSIVE_MISSING_CHUNK.set(None)
        if (
            policy is not None
            and prefetched_msg is None
            and missing_key == (id(client), int(group_id), int(raw_msg_id))
        ):
            return None
    try:
        if prefetched_msg is not None:
            msg = prefetched_msg
        else:
            messages = await _retry_with_backoff(
                lambda: client.get_messages(group_id, ids=[raw_msg_id]),
                **retry_kwargs,
            )
            messages = [m for m in (messages or []) if m]
            if not messages:
                client_name = getattr(client, "tdrive_worker_name", "Main_Account")
                logger.warning(
                    "download_encrypted_chunk: no message returned for raw_msg_id=%s (group_id=%s, client=%s)",
                    raw_msg_id,
                    group_id,
                    client_name,
                )
                return None
            msg = messages[0]

        file_size = (
            getattr(getattr(msg, "file", None), "size", 0)
            or getattr(getattr(getattr(msg, "media", None), "document", None), "size", 0)
            or 0
        )
        if (
            parallel_workers > 1
            and isinstance(file_size, int)
            and not isinstance(file_size, bool)
            and file_size >= 2 * 1024 * 1024
            and callable(getattr(client, "iter_download", None))
        ):
            parallel_bytes = await _download_media_parallel(
                client,
                msg,
                file_size,
                parallel_workers=parallel_workers,
                retry_kwargs=retry_kwargs,
            )
            if parallel_bytes is not None:
                return parallel_bytes

        encrypted_bytes = await _retry_with_backoff(
            lambda: msg.download_media(file=bytes),
            **retry_kwargs,
        )
        if not encrypted_bytes:
            logger.warning(f"download_encrypted_chunk: empty media for raw_msg_id={raw_msg_id}")
            return None
        return encrypted_bytes
    except asyncio.CancelledError:
        raise
    except FloodWaitError as fw:
        if policy is not None:
            raise
        logger.error(f"download_encrypted_chunk hit FloodWait for msg_id={raw_msg_id}: {fw}", exc_info=True)
        return None
    except Exception as e:
        logger.error(f"download_encrypted_chunk failed for msg_id={raw_msg_id}: {e}", exc_info=True)
        return None


async def download_chunk_progressive(
    client,
    group_id: int,
    raw_msg_id: int,
    key: bytes,
    *,
    prefetched_msg: Any = None,
    on_subblock: Optional[Callable[[int, bytes], None]] = None,
    file_hash: Optional[str] = None,
) -> tuple[Optional[bytes], Optional[bytes]]:
    """Stream one encrypted chunk once, emitting 512 KB sub-blocks as soon as each frame arrives."""
    policy = _CHUNK_RETRY_POLICY.get()
    retry_kwargs: dict[str, Any] = {"max_retries": policy[0], "max_flood_wait": policy[1]} if policy is not None else {}
    _PROGRESSIVE_MISSING_CHUNK.set(None)
    stream = None
    raw_buf = bytearray()
    try:
        if prefetched_msg is not None:
            msg = prefetched_msg
        else:
            messages = await _retry_with_backoff(
                lambda: client.get_messages(group_id, ids=[raw_msg_id]),
                **retry_kwargs,
            )
            messages = [m for m in (messages or []) if m]
            if not messages:
                client_name = getattr(client, "tdrive_worker_name", "Main_Account")
                if policy is not None:
                    _PROGRESSIVE_MISSING_CHUNK.set((id(client), int(group_id), int(raw_msg_id)))
                logger.warning(
                    "download_chunk_progressive: no message returned for raw_msg_id=%s (group_id=%s, client=%s)",
                    raw_msg_id,
                    group_id,
                    client_name,
                )
                return None, None
            msg = messages[0]

        if not callable(getattr(client, "iter_download", None)):
            return None, None

        media_file_size = (
            getattr(getattr(msg, "file", None), "size", 0)
            or getattr(getattr(getattr(msg, "media", None), "document", None), "size", 0)
            or 0
        )
        if not isinstance(media_file_size, int) or isinstance(media_file_size, bool) or media_file_size < 0:
            media_file_size = 0

        header_checked = False
        is_subblocked = False
        block_size = 0
        plaintext_total_size = 0
        num_blocks = 0
        expected_total_size = 0
        frame_decrypt_failed = False
        next_subblock_idx = 0
        plaintext_parts: list[bytes] = []

        stream = client.iter_download(msg.media, offset=0, request_size=512 * 1024)
        async for incoming in stream:
            if not incoming:
                continue
            raw_buf.extend(bytes(incoming))

            if not header_checked and len(raw_buf) >= cr.SUBBLOCK_HEADER_SIZE:
                header_checked = True
                if cr.is_subblocked_payload(raw_buf):
                    try:
                        _version, block_size, plaintext_total_size = cr.parse_subblocked_header(raw_buf)
                        is_subblocked = True
                        num_blocks = (
                            (plaintext_total_size + block_size - 1) // block_size
                            if plaintext_total_size > 0
                            else 0
                        )
                        expected_total_size = (
                            cr.SUBBLOCK_HEADER_SIZE
                            + num_blocks * cr.SUBBLOCK_OVERHEAD
                            + plaintext_total_size
                        )
                    except ValueError:
                        is_subblocked = False

            if is_subblocked and not frame_decrypt_failed:
                while next_subblock_idx < num_blocks:
                    frame_offset = (
                        cr.SUBBLOCK_HEADER_SIZE
                        + next_subblock_idx * (block_size + cr.SUBBLOCK_OVERHEAD)
                    )
                    plain_offset = next_subblock_idx * block_size
                    expected_plain_len = min(block_size, plaintext_total_size - plain_offset)
                    frame_len = expected_plain_len + cr.SUBBLOCK_OVERHEAD
                    if len(raw_buf) < frame_offset + frame_len:
                        break
                    try:
                        plain_slice = cr.decrypt_subblock_at(raw_buf, key, next_subblock_idx)
                    except ValueError:
                        frame_decrypt_failed = True
                        break
                    plaintext_parts.append(plain_slice)
                    frame_idx = next_subblock_idx
                    next_subblock_idx += 1
                    if on_subblock is not None:
                        on_subblock(frame_idx, plain_slice)

            if is_subblocked and expected_total_size > 0 and len(raw_buf) >= expected_total_size:
                break
            if (
                not is_subblocked
                and header_checked
                and media_file_size > 0
                and len(raw_buf) >= media_file_size
            ):
                break

        if is_subblocked:
            expected_total_size = (
                cr.SUBBLOCK_HEADER_SIZE
                + num_blocks * cr.SUBBLOCK_OVERHEAD
                + plaintext_total_size
            )
            if len(raw_buf) != expected_total_size:
                logger.warning(
                    "download_chunk_progressive: sub-blocked chunk length mismatch for raw_msg_id=%s "
                    "(expected %d, got %d)",
                    raw_msg_id,
                    expected_total_size,
                    len(raw_buf),
                )
                return None, None
            full_raw = bytes(raw_buf)
            if frame_decrypt_failed:
                if file_hash:
                    try:
                        full_plain = await asyncio.to_thread(
                            decrypt_with_migrations,
                            full_raw,
                            key,
                            "file_chunk",
                            file_hash[:32],
                            file_hash[-32:],
                        )
                        return full_raw, full_plain
                    except Exception as decrypt_exc:
                        logger.debug(
                            "Progressive sub-block fallback decryption failed for raw_msg_id=%s: %s",
                            raw_msg_id,
                            decrypt_exc,
                        )
                return full_raw, None
            return full_raw, b"".join(plaintext_parts)

        if media_file_size > 0:
            if len(raw_buf) != media_file_size:
                logger.warning(
                    "download_chunk_progressive: legacy chunk length mismatch for raw_msg_id=%s "
                    "(expected %d, got %d)",
                    raw_msg_id,
                    media_file_size,
                    len(raw_buf),
                )
                return None, None
        elif not raw_buf:
            return None, None
        return bytes(raw_buf), None
    except asyncio.CancelledError:
        raise
    except FloodWaitError as fw:
        if policy is not None:
            raise
        logger.error(
            "download_chunk_progressive hit FloodWait for msg_id=%s: %s", raw_msg_id, fw, exc_info=True
        )
        return None, None
    except Exception as exc:
        logger.error(
            "download_chunk_progressive failed for msg_id=%s: %s", raw_msg_id, exc, exc_info=True
        )
        return None, None
    finally:
        if stream is not None:
            close_fn = getattr(stream, "aclose", None) or getattr(stream, "close", None)
            if callable(close_fn):
                try:
                    close_result = close_fn()
                    if asyncio.iscoroutine(close_result):
                        await close_result
                except Exception:
                    pass


RELAY_CHANNEL_NAME = "TDrive_Share"


def _normalize_channel_id(raw_id: Any, fallback: int = 0) -> int:
    """Normalize a Telegram channel ID into Telethon's -100... peer ID format."""
    try:
        val = int(raw_id)
        if str(val).startswith("-100"):
            return val
        return int(f"-100{abs(val)}")
    except (ValueError, TypeError):
        return fallback


async def get_or_create_relay_channel(shared_state, channel_name: str = RELAY_CHANNEL_NAME) -> Optional[int]:
    """Find or create the private broadcast relay channel used for TDrive sharing."""
    client = shared_state.client
    if not client:
        return None
    try:
        # Fast path: verify cached relay channel ID before scanning all dialogs
        cached_id = getattr(shared_state, "relay_channel_id", None)
        if cached_id is not None and callable(getattr(client, "get_entity", None)):
            try:
                cached_entity = await client.get_entity(cached_id)
                if (
                    cached_entity is not None
                    and getattr(cached_entity, "title", None) == channel_name
                    and getattr(cached_entity, "broadcast", None) is not False
                    and getattr(cached_entity, "creator", None) is not False
                ):
                    await _ensure_no_ttl(shared_state, cached_id)
                    await _ensure_permanently_muted(shared_state, cached_id)
                    return int(cached_id)
            except Exception as exc:
                logger.debug("Cached relay channel %s validation failed; falling back to dialog scan: %s", cached_id, exc)

        dialogs = await client.get_dialogs(limit=None)
        for dialog in dialogs:
            name = getattr(dialog, "name", "") or ""
            if name != channel_name:
                continue
            is_group = bool(getattr(dialog, "is_group", False))
            if is_group:
                continue
            entity = getattr(dialog, "entity", None)
            if entity is not None:
                # Only reuse broadcast channels owned by the current account to avoid stale joined relays.
                if getattr(entity, "creator", None) is False or getattr(entity, "broadcast", None) is False:
                    continue
            channel_id = getattr(dialog, "id", None)
            if channel_id is not None:
                await _ensure_no_ttl(shared_state, channel_id)
                await _ensure_permanently_muted(shared_state, channel_id)
                return channel_id

        logger.info(f"Relay channel '{channel_name}' not found, creating a new private broadcast channel...")
        result = await client(CreateChannelRequest(
            title=channel_name,
            about="TDrive Share Relay Channel. Do not delete.",
            broadcast=True,
            megagroup=False,
        ))
        chats = getattr(result, "chats", []) or []
        channel = chats[0] if chats else None
        raw_id = getattr(channel, "id", None)
        if raw_id is None:
            logger.error("CreateChannelRequest returned no channel object for relay channel.")
            return None
        channel_id = _normalize_channel_id(raw_id)
        await _ensure_no_ttl(shared_state, channel_id)
        await _ensure_permanently_muted(shared_state, channel_id)
        return channel_id
    except Exception as e:
        logger.error(f"Failed to find or create relay channel '{channel_name}': {e}", exc_info=True)
        return None


async def get_or_export_channel_invite(client, channel_id: int) -> tuple[str, str]:
    """Reuse an existing permanent invite link or export a new one for the relay channel."""
    peer = await client.get_input_entity(channel_id)
    try:
        exported = await _retry_with_backoff(
            lambda: client(GetExportedChatInvitesRequest(peer=peer, admin_id=InputUserSelf(), limit=20))
        )
        invites = getattr(exported, "invites", None) or []
        for inv in invites:
            link = getattr(inv, "link", None)
            if not link:
                continue
            if getattr(inv, "revoked", False):
                continue
            if getattr(inv, "expire_date", None) is not None:
                continue
            if getattr(inv, "usage_limit", None) is not None:
                continue
            return link, share_crypto.extract_invite_hash(link)
    except Exception as exc:
        logger.debug(f"Could not inspect existing invites for channel {channel_id}; exporting new invite: {exc}")

    exported_new = await _retry_with_backoff(lambda: client(ExportChatInviteRequest(peer=peer)))
    link = getattr(exported_new, "link", None)
    if not link:
        raise ValueError("Telegram did not return an invite link for the relay channel.")
    return link, share_crypto.extract_invite_hash(link)


async def forward_messages_batched(
    client,
    from_peer: Any,
    to_peer: Any,
    raw_msg_ids: List[int],
    batch_size: int = 100,
) -> List[int]:
    """Forward raw message IDs without author attribution in batches, preserving exact order."""
    if not raw_msg_ids:
        return []

    forwarded_ids: List[int] = []
    for i in range(0, len(raw_msg_ids), batch_size):
        batch = raw_msg_ids[i:i + batch_size]
        res = await _retry_with_backoff(
            lambda b=batch: client.forward_messages(  # type: ignore[misc]
                to_peer,
                b,
                from_peer=from_peer,
                drop_author=True,
                silent=True,
            )
        )
        items = res if isinstance(res, (list, tuple)) else [res]
        if len(items) != len(batch) or any(m is None or getattr(m, "id", None) is None for m in items):
            raise ValueError(f"Failed to forward all messages in batch (expected {len(batch)}, got {len(items)}).")
        forwarded_ids.extend(int(m.id) for m in items)
    return forwarded_ids


async def join_relay_channel(client, invite_hash: str) -> tuple[Any, bool]:
    """Join a relay channel by invite hash; returns (channel_entity, joined_by_us)."""
    clean_hash = share_crypto.extract_invite_hash(invite_hash)
    try:
        check_res = await _retry_with_backoff(lambda: client(CheckChatInviteRequest(hash=clean_hash)))
        if isinstance(check_res, ChatInviteAlready) or (
            hasattr(check_res, "chat") and type(check_res).__name__ == "ChatInviteAlready"
        ):
            return check_res.chat, False
    except (InviteHashExpiredError, InviteHashInvalidError):
        raise
    except Exception as exc:
        logger.debug(f"CheckChatInviteRequest non-fatal error for hash {clean_hash}: {exc}")

    try:
        updates = await _retry_with_backoff(lambda: client(ImportChatInviteRequest(hash=clean_hash)))
        chats = getattr(updates, "chats", []) or []
        if not chats:
            raise ValueError("ImportChatInviteRequest returned no channel entity.")
        return chats[0], True
    except UserAlreadyParticipantError:
        check_res = await _retry_with_backoff(lambda: client(CheckChatInviteRequest(hash=clean_hash)))
        chat = getattr(check_res, "chat", None)
        if chat is None:
            raise
        return chat, False


async def leave_relay_channel(client, channel: Any) -> None:
    """Leave a temporary relay channel safely after import finishes or fails."""
    if not client or channel is None:
        return
    try:
        await _retry_with_backoff(lambda: client(LeaveChannelRequest(channel=channel)))
    except Exception as exc:
        logger.warning(f"Failed to leave relay channel cleanly: {exc}")


async def delete_messages_batched(client, peer: Any, raw_msg_ids: List[int], batch_size: int = 100) -> int:
    """Delete Telegram messages from peer in batches of 100, returning total requested."""
    unique_ids = list(dict.fromkeys(int(mid) for mid in (raw_msg_ids or []) if isinstance(mid, int) and mid > 0))
    if not unique_ids:
        return 0

    deleted = 0
    for i in range(0, len(unique_ids), batch_size):
        batch = unique_ids[i:i + batch_size]
        await _retry_with_backoff(lambda b=batch: client.delete_messages(peer, b))  # type: ignore[misc]
        deleted += len(batch)
    return deleted
