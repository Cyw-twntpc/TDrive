import asyncio
import ctypes
import inspect
import logging
import os
import shutil
import socket
import stat
import sys
import threading
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING, Optional, Union
from telethon import TelegramClient

from core_app.core.app_info import APP_NAME, VENDOR_COMPONENTS

# Use a forward reference for type hinting to avoid circular imports.
if TYPE_CHECKING:
    from core_app.core.shared_state import SharedState

logger = logging.getLogger(__name__)


def encode_global_msg_id(group_index: int, raw_msg_id: int) -> int:
    """
    Encode a storage group index and raw message ID into a single global message ID.

    The group_index occupies high 31 bits and raw_msg_id occupies low 32 bits:
    global_id = (group_index << 32) | (raw_msg_id & 0xFFFFFFFF).
    Zero backward compatibility: group_index must be a positive integer >= 1.

    :param group_index: Storage group index (positive integer >= 1).
    :param raw_msg_id: Telegram raw message ID (non-negative integer).
    :return: Bit-packed 64-bit integer global message ID.
    :raises ValueError: If group_index <= 0 or raw_msg_id < 0.
    :raises TypeError: If group_index or raw_msg_id is not an integer.
    """
    if not isinstance(group_index, int) or isinstance(group_index, bool):
        logger.error(f"encode_global_msg_id: group_index must be an integer, got {type(group_index).__name__}")
        raise TypeError("group_index must be an integer")
    if not isinstance(raw_msg_id, int) or isinstance(raw_msg_id, bool):
        logger.error(f"encode_global_msg_id: raw_msg_id must be an integer, got {type(raw_msg_id).__name__}")
        raise TypeError("raw_msg_id must be an integer")
    if group_index <= 0:
        logger.error(f"encode_global_msg_id: group_index must be >= 1, got {group_index}")
        raise ValueError("group_index must be a positive integer >= 1")
    if raw_msg_id < 0:
        logger.error(f"encode_global_msg_id: raw_msg_id must be >= 0, got {raw_msg_id}")
        raise ValueError("raw_msg_id must be a non-negative integer")
    if group_index > 0x7FFFFFFF:
        logger.error(f"encode_global_msg_id: group_index exceeds 31-bit limit, got {group_index}")
        raise ValueError("group_index exceeds 31-bit limit")
    if raw_msg_id > 0xFFFFFFFF:
        logger.error(f"encode_global_msg_id: raw_msg_id exceeds 32-bit limit, got {raw_msg_id}")
        raise ValueError("raw_msg_id exceeds 32-bit limit")

    result = (group_index << 32) | (raw_msg_id & 0xFFFFFFFF)
    logger.debug(f"Encoded group_index={group_index}, raw_msg_id={raw_msg_id} -> global_id={result}")
    return result


def get_upload_target(shared_state, fallback_group_id: Optional[int] = None) -> tuple[int, Optional[int]]:
    """Snapshot active upload (group_index, target_group_id) before starting async upload RPCs."""
    active_idx = getattr(shared_state, "active_group_index", 1) if shared_state else 1
    active_tg = getattr(shared_state, "active_telegram_group_id", None) if shared_state else None
    return active_idx, (active_tg or fallback_group_id)


def decode_global_msg_id(global_id: int) -> tuple[int, int]:
    """
    Decode a bit-packed global message ID back into (group_index, raw_msg_id).
    Zero backward compatibility: decoded group_index must be >= 1.

    :param global_id: Bit-packed global message ID (positive integer).
    :return: Tuple of (group_index, raw_msg_id).
    :raises ValueError: If global_id <= 0 or decoded group_index <= 0.
    :raises TypeError: If global_id is not an integer.
    """
    if not isinstance(global_id, int) or isinstance(global_id, bool):
        logger.error(f"decode_global_msg_id: global_id must be an integer, got {type(global_id).__name__}")
        raise TypeError("global_id must be an integer")
    if global_id <= 0:
        logger.error(f"decode_global_msg_id: global_id must be > 0, got {global_id}")
        raise ValueError("global_id must be a positive integer > 0")

    group_index = global_id >> 32
    raw_msg_id = global_id & 0xFFFFFFFF
    if group_index <= 0:
        logger.error(f"decode_global_msg_id: invalid global_id {global_id}: decoded group_index ({group_index}) must be >= 1")
        raise ValueError(f"Invalid global_id {global_id}: decoded group_index ({group_index}) must be >= 1")
    logger.debug(f"Decoded global_id={global_id} -> group_index={group_index}, raw_msg_id={raw_msg_id}")
    return group_index, raw_msg_id



def _client_is_connected(client) -> bool:
    """Safely inspect client.is_connected(), closing unawaited mock coroutines in tests."""
    if not client:
        return False
    is_conn_fn = getattr(client, "is_connected", None)
    if not callable(is_conn_fn):
        return False
    res = is_conn_fn()
    if inspect.iscoroutine(res):
        res.close()
        return False
    return bool(res)


def is_client_disconnected(client) -> bool:
    """Return True when client is None or explicitly reports is_connected() is False.

    Unconfigured AsyncMock/MagicMock clients whose is_connected() does not return False
    are treated as not explicitly disconnected so unit test doubles remain compatible.
    """
    if not client:
        return True
    is_conn_fn = getattr(client, "is_connected", None)
    if not callable(is_conn_fn):
        return False
    res = is_conn_fn()
    if inspect.iscoroutine(res):
        res.close()
        return False
    return res is False


def _collect_mtproto_senders(client) -> list:
    """Return real Telethon MTProtoSender instances owned by client (main and borrowed)."""
    from telethon.network.mtprotosender import MTProtoSender

    senders = []
    seen: set[int] = set()
    main_sender = getattr(client, "_sender", None)
    if isinstance(main_sender, MTProtoSender):
        senders.append(main_sender)
        seen.add(id(main_sender))
    borrowed = getattr(client, "_borrowed_senders", None)
    if isinstance(borrowed, dict):
        for entry in list(borrowed.values()):
            cand = entry[1] if isinstance(entry, tuple) and len(entry) >= 2 else entry
            if isinstance(cand, MTProtoSender) and id(cand) not in seen:
                senders.append(cand)
                seen.add(id(cand))
    return senders


async def safe_disconnect_client(
    client,
    *,
    timeout: Optional[float] = None,
    reconnect_cancel_timeout: float = 1.0,
) -> None:
    """Cancel any untracked Telethon MTProtoSender._reconnect task before disconnecting.

    Telethon's MTProtoSender._start_reconnect() spawns an untracked _reconnect() task
    that MTProtoSender._disconnect() never cancels, so concurrent client.disconnect()
    clears _connection while _reconnect() retries _connection.connect().
    """
    if not client:
        return

    senders = _collect_mtproto_senders(client)
    if senders:
        sender_ids = {id(s) for s in senders}
        for sender in senders:
            # Stop new or further automatic reconnect attempts before teardown.
            sender._auto_reconnect = False
            sender._user_connected = False

        try:
            loop = asyncio.get_running_loop()
            current_task = asyncio.current_task(loop)
        except RuntimeError:
            loop = None
            current_task = None

        if loop is not None:
            reconnect_tasks = []
            for task in asyncio.all_tasks(loop):
                if task is current_task or task.done():
                    continue
                coro = task.get_coro()
                if getattr(coro, "__qualname__", "") != "MTProtoSender._reconnect":
                    continue
                frame = getattr(coro, "cr_frame", None)
                if frame is not None and id(frame.f_locals.get("self")) in sender_ids:
                    reconnect_tasks.append(task)

            if reconnect_tasks:
                for task in reconnect_tasks:
                    task.cancel()
                try:
                    await asyncio.wait_for(
                        asyncio.gather(*reconnect_tasks, return_exceptions=True),
                        timeout=reconnect_cancel_timeout,
                    )
                except asyncio.TimeoutError:
                    logger.debug("Timed out cancelling in-flight MTProtoSender._reconnect task(s).")

        for sender in senders:
            sender._reconnecting = False

    disc_fn = getattr(client, "disconnect", None)
    if not callable(disc_fn):
        return
    disc_res = disc_fn()
    if inspect.isawaitable(disc_res):
        if timeout is not None:
            await asyncio.wait_for(disc_res, timeout=timeout)
        else:
            await disc_res


def _flush_pending_db_syncs(shared_state: Optional['SharedState']) -> int:
    """Trigger flush_pending() on DB SyncManagers attached to shared_state after reconnect."""
    if shared_state is None:
        return 0
    flushed = 0
    for attr in ("metadata_manager", "share_metadata_manager", "forward_metadata_manager"):
        mgr = getattr(shared_state, attr, None)
        db_obj = getattr(mgr, "db", None) if mgr is not None else None
        sync_mgr = getattr(db_obj, "sync_manager", None) if db_obj is not None else None
        flush_fn = getattr(sync_mgr, "flush_pending", None) if sync_mgr is not None else None
        if callable(flush_fn):
            try:
                res = flush_fn()
                if inspect.iscoroutine(res):
                    res.close()
                elif res:
                    flushed += 1
            except Exception as exc:
                logger.warning("Failed flushing pending DB sync for %s: %s", attr, exc)
    return flushed


_NETWORK_ERRNOS = frozenset(
    {
        10050,  # WSAENETDOWN
        10051,  # WSAENETUNREACH
        10052,  # WSAENETRESET
        10053,  # WSAECONNABORTED
        10054,  # WSAECONNRESET
        10060,  # WSAETIMEDOUT
        10061,  # WSAECONNREFUSED
        10064,  # WSAEHOSTDOWN
        10065,  # WSAEHOSTUNREACH
        11001,  # WSAHOST_NOT_FOUND
        11002,  # WSATRY_AGAIN
    }
)
_LOCAL_FS_OS_ERRORS = (
    FileNotFoundError,
    PermissionError,
    IsADirectoryError,
    NotADirectoryError,
    FileExistsError,
)


def has_network_connectivity() -> bool:
    """Return False when the OS reports no active network connection (Windows WinINet check).

    Uses InternetGetConnectedState without opening sockets so it stays fast and works
    cleanly inside strict offline test sandboxes. Fails open on non-Windows platforms.
    """
    from core_app.core.test_mode import is_test_mode_enabled

    if is_test_mode_enabled():
        return True
    if sys.platform != "win32":
        return True
    try:
        flags = ctypes.c_ulong(0)
        return bool(ctypes.windll.wininet.InternetGetConnectedState(ctypes.byref(flags), 0))
    except Exception:
        return True


def is_network_disconnect_error(exc: BaseException, shared_state: Optional['SharedState'] = None) -> bool:
    """Return True when exc (or its cause chain) represents a network disconnect rather than a local/business error."""
    try:
        import aiohttp

        aiohttp_client_err: tuple[type[BaseException], ...] = (aiohttp.ClientError,)
    except Exception:
        aiohttp_client_err = ()

    seen: set[int] = set()
    cur: Optional[BaseException] = exc
    depth = 0
    saw_local_or_domain_error = False

    while cur is not None and depth < 5 and id(cur) not in seen:
        seen.add(id(cur))
        depth += 1

        if isinstance(cur, _LOCAL_FS_OS_ERRORS):
            return False
        if cur.__class__.__name__ == "ItemAlreadyExistsError":
            return False
        if isinstance(cur, ValueError) and "hash mismatch" in str(cur).lower():
            return False

        if isinstance(cur, (ConnectionError, TimeoutError, asyncio.TimeoutError, socket.gaierror, socket.timeout)):
            return True
        if aiohttp_client_err and isinstance(cur, aiohttp_client_err):
            return True
        if isinstance(cur, OSError):
            err_code = getattr(cur, "winerror", None) or getattr(cur, "errno", None)
            if err_code in _NETWORK_ERRNOS:
                return True
        if isinstance(cur, (ValueError, TypeError, KeyError, RuntimeError)):
            msg = str(cur).lower()
            if "no connected clients" in msg or "client not connected" in msg or "connection lost" in msg:
                return True
            saw_local_or_domain_error = True

        nxt = cur.__cause__ if cur.__cause__ is not None else cur.__context__
        cur = nxt if isinstance(nxt, BaseException) else None

    if not saw_local_or_domain_error and shared_state is not None:
        client = getattr(shared_state, "client", None)
        if client is not None and not _client_is_connected(client):
            return True
    return False


def _get_reconnect_wake_event(shared_state: 'SharedState') -> asyncio.Event:
    """Return a per-loop asyncio.Event used to wake reconnect backoff immediately when online."""
    loop = asyncio.get_running_loop()
    event = getattr(shared_state, "_reconnect_wake_event", None)
    event_loop = getattr(shared_state, "_reconnect_wake_loop", None)
    if not isinstance(event, asyncio.Event) or event_loop is not loop:
        event = asyncio.Event()
        try:
            shared_state._reconnect_wake_event = event
            shared_state._reconnect_wake_loop = loop
        except AttributeError:
            pass
    return event


def wake_reconnect_loop(shared_state: Optional['SharedState']) -> None:
    """Wake an active Telegram reconnect backoff wait immediately (thread-safe)."""
    if shared_state is None:
        return
    event = getattr(shared_state, "_reconnect_wake_event", None)
    event_loop = getattr(shared_state, "_reconnect_wake_loop", None)
    if not isinstance(event, asyncio.Event) or event_loop is None or event_loop.is_closed():
        return
    try:
        running_loop = asyncio.get_running_loop()
    except RuntimeError:
        running_loop = None
    if running_loop is event_loop:
        event.set()
    elif event_loop.is_running():
        event_loop.call_soon_threadsafe(event.set)


async def _reconnect_client_locked(shared_state: 'SharedState') -> Optional[TelegramClient]:
    """Serialize Telegram client reconnection behind a single-flight lock per event loop."""
    if _client_is_connected(shared_state.client):
        return shared_state.client

    from core_app.core.test_mode import get_active_test_mode

    active_test = get_active_test_mode()
    if active_test is not None:
        new_client = active_test.create_main_client()
        await new_client.connect()
        shared_state.client = new_client
        hub = getattr(shared_state, "client_hub", None)
        if hub is not None and callable(getattr(hub, "attach_main_client", None)):
            hub.attach_main_client(new_client)
        if shared_state.connection_emitter:
            shared_state.connection_emitter('restored')
        _flush_pending_db_syncs(shared_state)
        return new_client

    logger.warning("Connection lost. Locking UI and attempting to reconnect to Telegram...")
    
    if shared_state.connection_emitter:
        shared_state.connection_emitter('lost')

    api_id = shared_state.api_id
    api_hash = shared_state.api_hash

    if not (api_id and api_hash):
        logger.error("Cannot reconnect: API credentials not found in SharedState.")
        if shared_state.connection_emitter:
            shared_state.connection_emitter('restored') 
        return None

    # Lazy import to avoid circular dependency with auth modules
    from core_app.application.auth.session_manager import SessionManager

    retry_delay = 5
    max_retry_delay = 30

    try:
        while True:
            new_client = None
            try:
                if shared_state.client:
                    try:
                        await safe_disconnect_client(shared_state.client)
                    except Exception as e:
                        logger.warning(f"Error disconnecting old client: {e}")

                # Load encrypted StringSession instead of plain SQLite session file off the event loop
                session = await asyncio.to_thread(SessionManager.load_session, api_id)
                new_client = TelegramClient(session, api_id, api_hash)
                await new_client.connect()

                if await new_client.is_user_authorized():
                    logger.info("Successfully reconnected to Telegram.")
                    shared_state.client = new_client
                    hub = getattr(shared_state, "client_hub", None)
                    if hub is not None and callable(getattr(hub, "attach_main_client", None)):
                        hub.attach_main_client(new_client)

                    if shared_state.connection_emitter:
                        shared_state.connection_emitter('restored')
                    _flush_pending_db_syncs(shared_state)
                    return new_client
                logger.error("Reconnection failed: user authorization is invalid. Re-login is required.")
                try:
                    await safe_disconnect_client(new_client)
                except Exception as disc_err:
                    logger.debug(f"Failed disconnecting unauthorized reconnect client: {disc_err}")
                break

            except Exception as e:
                if new_client is not None:
                    try:
                        await safe_disconnect_client(new_client)
                    except Exception as disc_err:
                        logger.debug(f"Failed disconnecting failed reconnect client: {disc_err}")
                logger.error(f"Telegram reconnection attempt failed: {e}. Retrying in {retry_delay} seconds...")
                wake_event = _get_reconnect_wake_event(shared_state)
                wake_event.clear()
                sleep_task = asyncio.create_task(asyncio.sleep(retry_delay))
                wake_task = asyncio.create_task(wake_event.wait())
                try:
                    done, _pending = await asyncio.wait(
                        {sleep_task, wake_task},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                finally:
                    for pending_task in (sleep_task, wake_task):
                        if not pending_task.done():
                            pending_task.cancel()
                    await asyncio.gather(sleep_task, wake_task, return_exceptions=True)

                if sleep_task.cancelled() and wake_task not in done:
                    raise asyncio.CancelledError() from None
                if wake_task in done and not wake_task.cancelled():
                    logger.info("Reconnect backoff woken early by network online signal.")
                    retry_delay = 5
                else:
                    if sleep_task.done() and not sleep_task.cancelled():
                        sleep_task.result()
                    retry_delay = min(retry_delay * 2, max_retry_delay)
    except asyncio.CancelledError:
        logger.info("Telegram reconnection cancelled.")
        if shared_state.connection_emitter:
            shared_state.connection_emitter('restored')
        raise
    
    if shared_state.connection_emitter:
        shared_state.connection_emitter('restored')
    return None


async def ensure_client_connected(shared_state: 'SharedState') -> Optional[TelegramClient]:
    if _client_is_connected(shared_state.client):
        return shared_state.client

    loop = asyncio.get_running_loop()
    lock = getattr(shared_state, '_reconnect_lock', None)
    lock_loop = getattr(shared_state, '_reconnect_lock_loop', None)
    if lock is None or lock_loop is not loop:
        lock = asyncio.Lock()
        try:
            shared_state._reconnect_lock = lock
            shared_state._reconnect_lock_loop = loop
        except AttributeError:
            pass

    async with lock:
        return await _reconnect_client_locked(shared_state)


def check_path_exists(path: str) -> bool:
    return os.path.exists(path)


def sanitize_url_for_log(url: str) -> str:
    """Strip credentials, query parameters, and fragments before emitting URLs to logs."""
    from urllib.parse import urlsplit, urlunsplit

    try:
        parsed = urlsplit(str(url or ""))
        if not parsed.scheme or not parsed.netloc:
            return "<redacted-url>"
        hostname = parsed.hostname
        if not hostname:
            return "<redacted-url>"
        host_display = f"[{hostname}]" if ":" in hostname else hostname
        port = parsed.port
        safe_netloc = f"{host_display}:{port}" if port is not None else host_display
        sanitized = urlunsplit((parsed.scheme, safe_netloc, parsed.path, "", ""))
        return sanitized or "<redacted-url>"
    except ValueError:
        return "<redacted-url>"


def get_resource_path(relative_path: Union[str, Path]) -> Path:
    """Resolve an application resource path across source runs and PyInstaller bundles."""
    meipass = getattr(sys, "_MEIPASS", None)
    if getattr(sys, "frozen", False) and meipass:
        base_path = Path(meipass)
    else:
        base_path = Path(__file__).resolve().parents[2]
    return base_path / relative_path


def get_app_data_dir() -> Path:
    """Return the writable application data root (Test Mode sandbox, %LOCALAPPDATA%\\TDrive when frozen, else repo root)."""
    from core_app.core.test_mode import get_active_test_mode

    active_test = get_active_test_mode()
    if active_test is not None:
        return active_test.sandbox_root
    if getattr(sys, "frozen", False):
        if sys.platform == "win32":
            local_app_data = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
            return Path(local_app_data) / APP_NAME
        return Path.home() / ".tdrive"
    return Path(__file__).resolve().parents[2]


def get_user_data_dir() -> Path:
    """Return the writable user_data directory (isolated under Test Mode sandbox when active)."""
    from core_app.core.test_mode import get_active_test_mode

    active_test = get_active_test_mode()
    if active_test is not None:
        return active_test.user_data_dir
    if getattr(sys, "frozen", False):
        return get_app_data_dir() / "user_data"
    return get_app_data_dir() / "file" / "user_data"


def get_logs_dir() -> Path:
    """Return the writable logs directory (isolated under Test Mode sandbox when active)."""
    from core_app.core.test_mode import get_active_test_mode

    active_test = get_active_test_mode()
    if active_test is not None:
        return active_test.logs_dir
    if getattr(sys, "frozen", False):
        return get_app_data_dir() / "logs"
    return get_app_data_dir() / "file" / "log"


def _compute_default_vendor_dir() -> Path:
    """Compute the default writable directory where runtime vendor components live."""
    if getattr(sys, "frozen", False):
        return get_app_data_dir() / "vendor"
    return Path(__file__).resolve().parents[2] / "core_app" / "vendor"


_DEFAULT_VENDOR_DIR = str(_compute_default_vendor_dir())
VENDOR_DIR = _DEFAULT_VENDOR_DIR


def _is_vendor_dir_overridden() -> bool:
    return os.path.normcase(os.path.abspath(VENDOR_DIR)) != os.path.normcase(os.path.abspath(_DEFAULT_VENDOR_DIR))


def get_writable_vendor_dir() -> Path:
    """Return the writable directory where runtime vendor components (vlc, LibreOffice) live."""
    if _is_vendor_dir_overridden():
        return Path(VENDOR_DIR)
    return _compute_default_vendor_dir()


def get_vendor_search_dirs() -> list[Path]:
    """Return deduplicated ordered directories searched for installed vendor components."""
    if _is_vendor_dir_overridden():
        return [Path(VENDOR_DIR)]

    candidates = [get_writable_vendor_dir()]
    if getattr(sys, "frozen", False):
        candidates.append(Path(sys.executable).resolve().parent / "vendor")
    candidates.append(get_resource_path(Path("core_app") / "vendor"))

    seen: set[str] = set()
    ordered: list[Path] = []
    for candidate in candidates:
        key = os.path.normcase(os.path.abspath(str(candidate)))
        if key not in seen:
            seen.add(key)
            ordered.append(candidate)
    return ordered


_extracted_cache: dict[str, str] = {}
_EXTRACT_LOCKS_GUARD = threading.Lock()
_EXTRACT_LOCKS: dict[str, threading.Lock] = {}


def _get_extract_lock(name: str) -> threading.Lock:
    with _EXTRACT_LOCKS_GUARD:
        lock = _EXTRACT_LOCKS.get(name)
        if lock is None:
            lock = threading.Lock()
            _EXTRACT_LOCKS[name] = lock
        return lock


def is_vendor_dir_valid(name: str, directory: Union[str, Path]) -> bool:
    """Verify that a vendor directory exists and contains all required marker files."""
    base = Path(directory)
    if not base.is_dir():
        return False
    spec = VENDOR_COMPONENTS.get(name)
    if not spec:
        try:
            return any(base.iterdir())
        except OSError:
            return False
    for rel_marker in spec.get("marker_files", ()):
        if not (base / rel_marker).is_file():
            return False
    return True


def invalidate_vendor_cache(name: Optional[str] = None) -> None:
    """Clear cached extracted vendor directory paths so subsequent lookups re-scan disk."""
    with _EXTRACT_LOCKS_GUARD:
        if name is None:
            _extracted_cache.clear()
        else:
            _extracted_cache.pop(name, None)


def find_installed_vendor_dir(name: str, search_dirs: Optional[list[Path]] = None) -> Optional[str]:
    """Locate an already-extracted valid vendor component across configured search directories."""
    dirs = search_dirs if search_dirs is not None else get_vendor_search_dirs()
    for base_dir in dirs:
        candidate = Path(base_dir) / name
        if is_vendor_dir_valid(name, candidate):
            return str(candidate)
    return None


def _promote_single_root_dir(staging_dir: Path, component_name: Optional[str]) -> Path:
    """Flatten a single top-level wrapper folder when markers live directly inside it."""
    if not component_name:
        return staging_dir
    if is_vendor_dir_valid(component_name, staging_dir):
        return staging_dir
    try:
        entries = list(staging_dir.iterdir())
    except OSError:
        return staging_dir
    if len(entries) == 1 and entries[0].is_dir() and is_vendor_dir_valid(component_name, entries[0]):
        return entries[0]
    return staging_dir


MAX_ZIP_ENTRIES = 20000
MAX_ZIP_UNCOMPRESSED_BYTES = 2 * 1024 * 1024 * 1024


def extract_zip_safely(
    archive_path: Union[str, Path],
    target_dir: Union[str, Path],
    component_name: Optional[str] = None,
) -> None:
    """Safely extract a .zip archive with Zip-Slip, ADS, symlink, bomb, and marker guards."""
    archive = Path(archive_path)
    target = Path(target_dir)
    target.parent.mkdir(parents=True, exist_ok=True)

    pid_tid = f"{os.getpid()}_{threading.get_ident()}"
    staging_dir = target.parent / f".{target.name}_stage_{pid_tid}"
    backup_dir = target.parent / f".{target.name}_bak_{pid_tid}"
    shutil.rmtree(staging_dir, ignore_errors=True)
    shutil.rmtree(backup_dir, ignore_errors=True)

    try:
        staging_dir.mkdir(parents=True, exist_ok=True)
        staging_root = staging_dir.resolve()
        total_extracted_bytes = 0
        entry_count = 0
        with zipfile.ZipFile(archive, mode="r") as zf:
            for info in zf.infolist():
                member_name = info.filename
                if not member_name:
                    continue
                entry_count += 1
                if entry_count > MAX_ZIP_ENTRIES:
                    raise ValueError(f"Zip archive exceeds maximum entry count ({MAX_ZIP_ENTRIES})")
                if stat.S_ISLNK(info.external_attr >> 16):
                    raise ValueError(f"Symlink zip entry rejected: {member_name}")
                # Reject absolute paths, drive/ADS colons across all parts, and parent-directory traversal
                norm_parts = Path(member_name).parts
                if (
                    Path(member_name).is_absolute()
                    or ".." in norm_parts
                    or any(":" in part for part in norm_parts)
                ):
                    raise ValueError(f"Unsafe zip entry path rejected: {member_name}")
                if info.file_size > MAX_ZIP_UNCOMPRESSED_BYTES:
                    raise ValueError(f"Zip entry exceeds max uncompressed size: {member_name}")
                dest_path = (staging_root / member_name).resolve()
                if dest_path != staging_root and staging_root not in dest_path.parents:
                    raise ValueError(f"Zip-Slip path traversal rejected: {member_name}")

                if info.is_dir():
                    dest_path.mkdir(parents=True, exist_ok=True)
                else:
                    dest_path.parent.mkdir(parents=True, exist_ok=True)
                    with zf.open(info, "r") as src, open(dest_path, "wb") as dst:
                        while True:
                            chunk = src.read(1024 * 1024)
                            if not chunk:
                                break
                            total_extracted_bytes += len(chunk)
                            if total_extracted_bytes > MAX_ZIP_UNCOMPRESSED_BYTES:
                                raise ValueError("Zip archive exceeds maximum total uncompressed size")
                            dst.write(chunk)

        payload_root = _promote_single_root_dir(staging_dir, component_name)
        if component_name and not is_vendor_dir_valid(component_name, payload_root):
            raise ValueError(f"Extracted archive for '{component_name}' is missing required marker files.")

        if target.exists():
            os.replace(target, backup_dir)
        os.replace(payload_root, target)
        shutil.rmtree(backup_dir, ignore_errors=True)
    except Exception:
        # Roll back previous installation if swap failed mid-way
        if not target.exists() and backup_dir.exists():
            try:
                os.replace(backup_dir, target)
            except OSError:
                pass
        raise
    finally:
        shutil.rmtree(staging_dir, ignore_errors=True)


def ensure_extracted(name: str) -> str:
    """Locate or extract a vendor component (.zip or .7z) into the writable vendor directory."""
    cached = _extracted_cache.get(name)
    if cached and is_vendor_dir_valid(name, cached):
        return cached

    existing = find_installed_vendor_dir(name)
    if existing:
        _extracted_cache[name] = existing
        return existing

    writable_base = get_writable_vendor_dir()
    target = writable_base / name
    lock = _get_extract_lock(name)

    with lock:
        cached = _extracted_cache.get(name)
        if cached and is_vendor_dir_valid(name, cached):
            return cached

        existing = find_installed_vendor_dir(name)
        if existing:
            _extracted_cache[name] = existing
            return existing

        # Search for bundled or pre-staged .zip archives
        for search_dir in get_vendor_search_dirs():
            zip_archive = Path(search_dir) / f"{name}.zip"
            if zip_archive.is_file():
                extract_zip_safely(zip_archive, target, component_name=name)
                if is_vendor_dir_valid(name, target):
                    _extracted_cache[name] = str(target)
                    return str(target)

    # Never cache a missing/invalid directory so later in-app downloads take effect immediately.
    return str(target)

