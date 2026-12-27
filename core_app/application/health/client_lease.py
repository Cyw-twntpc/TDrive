"""Dynamic Telegram client reservation lease for health maintenance repairs.

Health maintenance reserves up to two healthy worker bots plus the main account
while executing Telegram RPC work so normal transfers can continue on the
remaining unreserved bots without competing for the same clients.
"""

import asyncio
import contextlib
import threading
import time
from typing import Any, AsyncIterator, Optional

from core_app.core.shared_state import SharedState


class HealthClientLeaseManager:
    """Tracks reference-counted Telegram client reservations under a thread lock."""

    def __init__(self, shared_state: SharedState, *, max_reserved_workers: int = 2):
        self._shared_state = shared_state
        self._max_reserved_workers = max(0, int(max_reserved_workers))
        self._lock = threading.Lock()
        self._reserved_counts: dict[int, int] = {}
        self._reserved_clients: dict[int, Any] = {}

    @staticmethod
    def _is_connected(client: Any) -> bool:
        """Return True when the client looks usable (supports simple test doubles)."""
        if client is None:
            return False
        checker = getattr(client, "is_connected", None)
        if callable(checker):
            try:
                return bool(checker())
            except Exception:
                return False
        return True

    @staticmethod
    def _is_in_cooldown(shared_state: SharedState, client: Any) -> bool:
        """Return True when the worker bot is currently inside FloodWait cooldown."""
        cooldowns = getattr(shared_state, "bot_cooldown_until", None)
        if not isinstance(cooldowns, dict):
            return False
        until = cooldowns.get(id(client), 0.0)
        try:
            return float(until) > time.monotonic()
        except (TypeError, ValueError):
            return False

    def _select_clients(
        self,
        *,
        need_main_account: bool,
        max_workers: int,
        leave_unreserved_for_transfers: bool = True,
    ) -> tuple[list[Any], list[Any]]:
        """Return (clients_to_yield, clients_to_exclusively_reserve).

        With 3+ healthy bots, reserves up to 2 bots + main account while leaving >=1 bot
        for normal transfers. With 0-2 bots and ``leave_unreserved_for_transfers=True``,
        keeps at least one usable client unreserved so transfers never deadlock.
        """
        limit = min(max(0, int(max_workers)), self._max_reserved_workers)
        pool = list(getattr(self._shared_state, "clients_pool", []) or [])
        healthy_bots: list[Any] = []
        seen_bot_ids: set[int] = set()
        for bot in pool:
            if not self._is_connected(bot) or self._is_in_cooldown(self._shared_state, bot):
                continue
            bid = id(bot)
            if bid in seen_bot_ids:
                continue
            seen_bot_ids.add(bid)
            healthy_bots.append(bot)

        main_client = getattr(self._shared_state, "client", None)
        main_usable = self._is_connected(main_client)

        if leave_unreserved_for_transfers:
            if len(healthy_bots) >= 3:
                yield_bots = healthy_bots[:limit]
                reserve_bots = list(yield_bots)
                reserve_main = need_main_account and main_usable
            elif len(healthy_bots) == 2:
                bot_cap = min(limit, 1)
                yield_bots = healthy_bots[:bot_cap]
                reserve_bots = list(yield_bots)
                reserve_main = need_main_account and main_usable
            elif len(healthy_bots) == 1:
                yield_bots = healthy_bots[: min(limit, 1)]
                reserve_bots = list(yield_bots)
                # Keep main_account unreserved so normal transfers retain a usable path.
                reserve_main = False
            else:
                yield_bots = []
                reserve_bots = []
                # Never exclusively lock the sole main account.
                reserve_main = False
        else:
            yield_bots = healthy_bots[:limit]
            reserve_bots = list(yield_bots)
            reserve_main = need_main_account and main_usable

        yielded: list[Any] = list(yield_bots)
        seen_yield = {id(c) for c in yielded}
        if need_main_account and main_usable and id(main_client) not in seen_yield:
            yielded.append(main_client)

        to_reserve: list[Any] = list(reserve_bots)
        seen_reserve = {id(c) for c in to_reserve}
        if reserve_main and main_client is not None and id(main_client) not in seen_reserve:
            to_reserve.append(main_client)
        return yielded, to_reserve

    @contextlib.asynccontextmanager
    async def acquire_repair_lease(
        self,
        *,
        need_main_account: bool = True,
        max_workers: int = 2,
        leave_unreserved_for_transfers: bool = True,
    ) -> AsyncIterator[list[Any]]:
        """Reserve healthy worker bots and optionally the main account for a repair task."""
        yielded, to_reserve = self._select_clients(
            need_main_account=need_main_account,
            max_workers=max_workers,
            leave_unreserved_for_transfers=leave_unreserved_for_transfers,
        )
        reserved_ids: list[int] = []
        with self._lock:
            for client in to_reserve:
                cid = id(client)
                self._reserved_counts[cid] = self._reserved_counts.get(cid, 0) + 1
                self._reserved_clients[cid] = client
                reserved_ids.append(cid)
        try:
            yield yielded
        finally:
            # Always release reservations even when the caller is cancelled.
            with self._lock:
                for cid in reserved_ids:
                    remaining = self._reserved_counts.get(cid, 0) - 1
                    if remaining > 0:
                        self._reserved_counts[cid] = remaining
                    else:
                        self._reserved_counts.pop(cid, None)
                        self._reserved_clients.pop(cid, None)

    def is_client_reserved(self, client: Any) -> bool:
        """Return True when the given client object currently has an active reservation."""
        if client is None:
            return False
        with self._lock:
            return id(client) in self._reserved_counts

    def get_reserved_client_ids(self) -> frozenset[int]:
        """Return a snapshot of currently reserved client identity hashes."""
        with self._lock:
            return frozenset(self._reserved_counts.keys())

    def get_leased_clients(self) -> list[Any]:
        """Return active client objects currently leased by health maintenance."""
        with self._lock:
            return list(self._reserved_clients.values())

    def has_active_reservations(self) -> bool:
        """Return True when any client is currently reserved by health maintenance."""
        with self._lock:
            return bool(self._reserved_counts)

    async def wait_until_released(
        self, timeout: float = 1.0, client: Optional[Any] = None
    ) -> bool:
        """Bounded async wait until reservations clear (or a specific client is released)."""
        try:
            timeout_value = max(0.0, float(timeout))
        except (TypeError, ValueError):
            timeout_value = 0.0
        deadline = time.monotonic() + timeout_value
        while True:
            if client is None:
                released = not self.has_active_reservations()
            else:
                released = not self.is_client_reserved(client)
            if released:
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            await asyncio.sleep(min(0.05, remaining))

    def release_all(self) -> None:
        """Clear all active reservations (used on logout/shutdown)."""
        with self._lock:
            self._reserved_counts.clear()
            self._reserved_clients.clear()
