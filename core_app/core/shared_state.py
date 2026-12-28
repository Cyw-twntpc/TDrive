"""
Centralized state management for the TDrive application.

An instance of this class is created by the main service and passed down to
all sub-services. It acts as a shared container for application-wide state,
such as the Telegram client instance, authentication details, and active tasks.
"""
import asyncio
import logging
import threading
from typing import Dict, Optional, Callable, Any
from telethon import TelegramClient

logger = logging.getLogger(__name__)


class SharedState:
    def __init__(self, loop: Optional[asyncio.AbstractEventLoop] = None):
        # --- Authentication & Client ---
        self.client: Optional[TelegramClient] = None
        self.clients_pool: list[TelegramClient] = []
        self.bot_cooldown_until: Dict[int, float] = {}
        self._reconnect_lock: Optional[asyncio.Lock] = None
        self._reconnect_lock_loop: Optional[asyncio.AbstractEventLoop] = None
        self.api_id: Optional[int] = None
        self.api_hash: Optional[str] = None
        # Telegram group ID for storing uploaded files.
        self._group_id: Optional[int] = None
        self.channel_id: Optional[int] = None
        self.is_logged_in: bool = False

        # --- Cloud DB custom encryption ---
        # In-memory active custom password (None when disabled or not yet unlocked).
        self.db_encryption_password: Optional[str] = None
        # True when remote snapshots require a custom password that is missing or invalid.
        self.db_locked: bool = False
        # Cached discovered storage groups for post-unlock initialization.
        self.db_unlock_pending_groups: list[tuple[int, int, str]] = []

        # --- Temporary data for login flow ---
        self.phone: Optional[str] = None
        self.phone_code_hash: Optional[str] = None

        self._loop: Optional[asyncio.AbstractEventLoop] = loop
        if self._loop is None:
            try:
                self._loop = asyncio.get_running_loop()
            except RuntimeError:
                self._loop = None
        # Emitter for sending connection status updates to the UI.
        self.connection_emitter: Optional[Callable] = None
        # Per-loop event used to wake reconnect backoff immediately on online notifications.
        self._reconnect_wake_event: Optional[asyncio.Event] = None
        self._reconnect_wake_loop: Optional[asyncio.AbstractEventLoop] = None

        # --- Task Management ---
        # Stores references to active background tasks to prevent garbage collection.
        self.active_tasks: Dict[str, asyncio.Task] = {}
        # Stores references to fire-and-forget tasks to prevent GC
        self.background_tasks: set[asyncio.Task] = set()
        # Legacy timer field retained for shutdown compatibility with existing lifecycle hooks.
        self.db_upload_timer: Optional[threading.Timer] = None
        
        # --- Storage Groups ---
        self.active_group_index: int = 1
        self.group_id_map: Dict[int, int] = {}
        self.current_group_msg_count: int = 0
        self.max_group_messages: int = 995000

        # --- Core Managers ---
        self.metadata_manager: Optional[Any] = None
        self.share_metadata_manager: Optional[Any] = None
        self.forward_metadata_manager: Optional[Any] = None
        self.upload_rate_limiter: Optional[Any] = None
        self.download_rate_limiter: Optional[Any] = None
        self.realtime_demand_controller: Optional[Any] = None
        self.health_client_lease: Optional[Any] = None
        self.health_service: Optional[Any] = None

        # --- Share Relay Channel ---
        self.relay_channel_id: Optional[int] = None
        self.relay_invite_link: Optional[str] = None
        self.relay_invite_hash: Optional[str] = None

    def get_telegram_group_id(self, group_index: int) -> int:
        """
        Returns the Telegram group ID corresponding to the given group_index.
        Zero backward compatibility: group_index must be >= 1 and exist in group_id_map.

        :param group_index: Storage group index (int >= 1).
        :return: Telegram group ID (int).
        :raises ValueError: If group_index <= 0.
        :raises KeyError: If group_index is not found in group_id_map.
        """
        if group_index <= 0:
            logger.error(f"get_telegram_group_id: invalid group_index={group_index}, must be >= 1")
            raise ValueError(f"Invalid group_index {group_index}: must be a positive integer >= 1")
        if group_index not in self.group_id_map:
            logger.error(f"get_telegram_group_id: group_index={group_index} not found. Available keys: {list(self.group_id_map.keys())}")
            raise KeyError(f"Storage group index {group_index} not found in group_id_map")
        return self.group_id_map[group_index]

    @property
    def group_id(self) -> Optional[int]:
        return self._group_id

    @group_id.setter
    def group_id(self, val: Optional[int]):
        self._group_id = val
        if val is not None and 1 not in self.group_id_map:
            self.group_id_map[1] = val
            logger.debug(f"group_id set to {val}, auto-populated group_id_map[1]")

    @property
    def active_telegram_group_id(self) -> Optional[int]:
        """
        Returns the Telegram group ID of the currently active storage group.
        Falls back to _group_id if active_group_index is not in group_id_map.
        """
        try:
            return self.get_telegram_group_id(self.active_group_index)
        except (KeyError, ValueError):
            logger.warning(
                f"Active group index {self.active_group_index} not found in group_id_map. "
                f"Falling back to _group_id."
            )
            return self._group_id

    def get_active_upload_target(self, fallback_group_id: Optional[int] = None) -> tuple[int, Optional[int]]:
        """Atomically snapshot active group index and target Telegram group ID before upload RPCs."""
        return self.active_group_index, (self.active_telegram_group_id or fallback_group_id)


    @property
    def loop(self) -> asyncio.AbstractEventLoop:
        """Lazily resolve or allocate the event loop so constructing SharedState stays leak-free."""
        if self._loop is not None:
            return self._loop
        try:
            self._loop = asyncio.get_running_loop()
        except RuntimeError:
            self._loop = asyncio.new_event_loop()
        return self._loop

    @loop.setter
    def loop(self, value: Optional[asyncio.AbstractEventLoop]) -> None:
        self._loop = value

    @property
    def _background_tasks(self) -> set[asyncio.Task]:
        return self.background_tasks

    def create_background_task(self, coro) -> Optional[asyncio.Task]:
        """Create a background task on self.loop safely from same or cross-thread callers."""
        target_loop = self.loop
        if target_loop.is_closed():
            if asyncio.iscoroutine(coro):
                coro.close()
            return None

        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None

        if running_loop is not target_loop and target_loop.is_running():
            def _schedule():
                if target_loop.is_closed():
                    if asyncio.iscoroutine(coro):
                        coro.close()
                    return
                task = target_loop.create_task(coro)
                self.background_tasks.add(task)
                task.add_done_callback(self.background_tasks.discard)

            try:
                target_loop.call_soon_threadsafe(_schedule)
            except RuntimeError:
                if asyncio.iscoroutine(coro):
                    coro.close()
            return None

        try:
            task = target_loop.create_task(coro)
        except RuntimeError:
            if asyncio.iscoroutine(coro):
                coro.close()
            return None
        self.background_tasks.add(task)
        task.add_done_callback(self.background_tasks.discard)
        return task

