"""6-queue FIFO priority scheduler with live aging, per-client slots, and thread-safe cancellation."""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
import threading
import time
from typing import Any, Callable, Optional

from core_app.infrastructure.telegram.client_hub.request import (
    ClientCancelledError,
    ClientPriority,
    ClientRequest,
)


class ClientSlotPool:
    """Tracks per-client concurrency limits, reserving one main-account slot for P0."""

    def __init__(
        self,
        *,
        main_data_slots: int = 2,
        main_control_reserve_slots: int = 1,
        worker_slots_per_bot: int = 4,
    ) -> None:
        self._lock = threading.Lock()
        self.main_data_slots = max(1, int(main_data_slots))
        self.main_control_reserve_slots = max(0, int(main_control_reserve_slots))
        self.worker_slots_per_bot = max(1, int(worker_slots_per_bot))
        self._in_use: dict[int, int] = {}
        self._main_control_in_use: dict[int, int] = {}

    def can_acquire(self, client_id: int, *, is_main: bool, is_p0: bool) -> bool:
        """Return True if a slot is currently available without mutating state."""
        with self._lock:
            return self._can_acquire_locked(client_id, is_main=is_main, is_p0=is_p0)

    def _can_acquire_locked(self, client_id: int, *, is_main: bool, is_p0: bool) -> bool:
        used = self._in_use.get(client_id, 0)
        if not is_main:
            return used < self.worker_slots_per_bot
        if is_p0:
            ctrl_used = self._main_control_in_use.get(client_id, 0)
            return used < self.main_data_slots or ctrl_used < self.main_control_reserve_slots
        return used < self.main_data_slots

    def try_acquire(self, client_id: int, *, is_main: bool, is_p0: bool) -> Optional[str]:
        """Try to acquire a slot and return ``"normal"``, ``"control"``, or ``None``."""
        with self._lock:
            if not is_main:
                used = self._in_use.get(client_id, 0)
                if used < self.worker_slots_per_bot:
                    self._in_use[client_id] = used + 1
                    return "normal"
                return None

            used = self._in_use.get(client_id, 0)
            if used < self.main_data_slots:
                self._in_use[client_id] = used + 1
                return "normal"
            if is_p0:
                ctrl_used = self._main_control_in_use.get(client_id, 0)
                if ctrl_used < self.main_control_reserve_slots:
                    self._main_control_in_use[client_id] = ctrl_used + 1
                    return "control"
            return None

    def release(self, client_id: int, slot_kind: str = "normal") -> None:
        """Release a previously acquired slot (safe on repeated/shutdown calls)."""
        with self._lock:
            if slot_kind == "control":
                rem = self._main_control_in_use.get(client_id, 0) - 1
                if rem > 0:
                    self._main_control_in_use[client_id] = rem
                else:
                    self._main_control_in_use.pop(client_id, None)
            else:
                rem = self._in_use.get(client_id, 0) - 1
                if rem > 0:
                    self._in_use[client_id] = rem
                else:
                    self._in_use.pop(client_id, None)

    def snapshot(self) -> dict[int, dict[str, int]]:
        """Return per-client slot usage snapshot."""
        with self._lock:
            ids = set(self._in_use.keys()) | set(self._main_control_in_use.keys())
            return {
                cid: {
                    "data_in_use": self._in_use.get(cid, 0),
                    "control_in_use": self._main_control_in_use.get(cid, 0),
                }
                for cid in ids
            }


@dataclass
class ScheduledEntry:
    """Tracks one queued or in-flight request inside PriorityClientScheduler."""

    request: ClientRequest
    enqueued_at: float
    future: asyncio.Future
    loop: asyncio.AbstractEventLoop
    candidate_getter: Callable[[], list[Any]]
    is_main_fn: Callable[[Any], bool]
    cancelled: bool = False
    cancel_reason: str = ""
    dispatched: bool = False
    finished: bool = False
    runner_task: Optional[asyncio.Task] = None
    _on_cancel_cleanup: Optional[Callable[[], None]] = field(default=None, repr=False)

    def effective_priority(self, now: float) -> int:
        """Compute live aging-adjusted priority (never promotes P4/P5 above P3)."""
        base = int(self.request.priority)
        aging_sec = self.request.reliability.aging_boost_sec
        if base >= int(ClientPriority.P4_REACTIVE_MAINTENANCE) and aging_sec > 0:
            wait_sec = max(0.0, now - self.enqueued_at)
            boost = int(wait_sec // aging_sec)
            return max(int(ClientPriority.P3_USER_TRANSFER), base - boost)
        return base


class PriorityClientScheduler:
    """6-queue FIFO scheduler with live aging, no cross-client HoL blocking, and safe cancellation."""

    def __init__(self, slot_pool: ClientSlotPool) -> None:
        self._slot_pool = slot_pool
        self._queues: dict[ClientPriority, deque[ScheduledEntry]] = {
            prio: deque() for prio in ClientPriority
        }
        self._entries_by_id: dict[str, ScheduledEntry] = {}
        self._entries_by_group: dict[str, set[str]] = {}
        self._lock = threading.Lock()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._wake_event: Optional[asyncio.Event] = None
        self._wake_loop: Optional[asyncio.AbstractEventLoop] = None

    def _ensure_wake_event(self, loop: asyncio.AbstractEventLoop) -> asyncio.Event:
        if self._wake_event is None or self._wake_loop is not loop:
            self._wake_event = asyncio.Event()
            self._wake_loop = loop
        return self._wake_event

    def notify(self) -> None:
        """Wake waiters after slot release or cancellation (thread-safe)."""
        with self._lock:
            loop = self._wake_loop
            event = self._wake_event
        if loop is None or event is None or loop.is_closed():
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            event.set()
        else:
            try:
                loop.call_soon_threadsafe(event.set)
            except RuntimeError:
                pass

    def register(
        self,
        request: ClientRequest,
        *,
        candidate_getter: Callable[[], list[Any]],
        is_main_fn: Callable[[Any], bool],
        loop: Optional[asyncio.AbstractEventLoop] = None,
    ) -> ScheduledEntry:
        """Register and enqueue a request; raises ClientCancelledError if token is pre-cancelled."""
        token = request.observability.cancel_token
        if token is not None and token.is_cancelled():
            raise ClientCancelledError(token.reason or "cancelled")

        target_loop = loop or asyncio.get_running_loop()
        future = target_loop.create_future()
        future.add_done_callback(lambda f: f.exception() if not f.cancelled() else None)
        entry = ScheduledEntry(
            request=request,
            enqueued_at=time.monotonic(),
            future=future,
            loop=target_loop,
            candidate_getter=candidate_getter,
            is_main_fn=is_main_fn,
        )
        with self._lock:
            self._loop = target_loop
            self._entries_by_id[request.request_id] = entry
            group = request.observability.cancel_group
            if group:
                self._entries_by_group.setdefault(group, set()).add(request.request_id)
            self._queues[request.priority].append(entry)

        if token is not None:
            rid = request.request_id
            tk = token

            def _on_token_cancel() -> None:
                self.cancel(rid, tk.reason)

            token.add_callback(_on_token_cancel)

        self.notify()
        return entry

    def mark_finished(self, request_id: str) -> None:
        """Remove a completed/cancelled entry from scheduler tracking."""
        with self._lock:
            entry = self._entries_by_id.pop(request_id, None)
            if entry is not None:
                entry.finished = True
                group = entry.request.observability.cancel_group
                if group and group in self._entries_by_group:
                    self._entries_by_group[group].discard(request_id)
                    if not self._entries_by_group[group]:
                        self._entries_by_group.pop(group, None)

    def _cancel_on_loop(self, request_id: str, reason: str) -> None:
        """Perform task/future cancellation strictly on the owning event loop thread."""
        with self._lock:
            entry = self._entries_by_id.get(request_id)
            if entry is None or entry.finished:
                return
            entry.cancelled = True
            entry.cancel_reason = reason
            task = entry.runner_task
            fut = entry.future
            cleanup = entry._on_cancel_cleanup

        if cleanup is not None:
            try:
                cleanup()
            except Exception:
                pass
        if task is not None and not task.done():
            task.cancel()
        if not fut.done():
            fut.set_exception(ClientCancelledError(reason))
        self.notify()

    def cancel(self, request_id: str, reason: str = "cancelled") -> bool:
        """Cancel a queued or in-flight request safely from any thread."""
        with self._lock:
            entry = self._entries_by_id.get(request_id)
            if entry is None or entry.finished:
                return False
            target_loop = entry.loop
            entry.cancelled = True
            entry.cancel_reason = reason

        if target_loop.is_closed():
            return False
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is target_loop:
            self._cancel_on_loop(request_id, reason)
        else:
            try:
                target_loop.call_soon_threadsafe(self._cancel_on_loop, request_id, reason)
            except RuntimeError:
                return False
        return True

    def cancel_group(self, cancel_group: str, reason: str = "cancelled") -> int:
        """Cancel all queued and in-flight requests matching an exact cancel_group."""
        with self._lock:
            ids = list(self._entries_by_group.get(cancel_group, ()))
        count = 0
        for rid in ids:
            if self.cancel(rid, reason=reason):
                count += 1
        return count

    def cancel_group_prefix(self, prefix: str, reason: str = "cancelled") -> int:
        """Cancel all queued and in-flight requests whose cancel_group starts with ``prefix``."""
        with self._lock:
            ids: list[str] = []
            for group, rids in self._entries_by_group.items():
                if group.startswith(prefix):
                    ids.extend(rids)
        count = 0
        for rid in ids:
            if self.cancel(rid, reason=reason):
                count += 1
        return count

    def cancel_all(self, reason: str = "shutdown") -> int:
        """Cancel every active/queued request (logout or shutdown)."""
        with self._lock:
            ids = list(self._entries_by_id.keys())
        count = 0
        for rid in ids:
            if self.cancel(rid, reason=reason):
                count += 1
        return count

    def _try_pick_runnable_entry(self) -> Optional[tuple[ScheduledEntry, Any, str]]:
        """Scan all 6 FIFO queues with live aging and skip entries whose candidates are saturated."""
        now = time.monotonic()
        with self._lock:
            # Prune cancelled/finished tombstones from queue heads.
            for queue in self._queues.values():
                while queue and (queue[0].cancelled or queue[0].finished or queue[0].dispatched):
                    queue.popleft()

            # Build ranked list of (effective_priority, enqueued_at, base_queue, index, entry).
            candidates: list[tuple[int, float, ClientPriority, ScheduledEntry]] = []
            for prio, queue in self._queues.items():
                for entry in queue:
                    if entry.cancelled or entry.finished or entry.dispatched:
                        continue
                    candidates.append((entry.effective_priority(now), entry.enqueued_at, prio, entry))

            candidates.sort(key=lambda item: (item[0], item[1]))
            for _eff, _ts, prio, entry in candidates:
                is_p0 = entry.request.priority == ClientPriority.P0_CRITICAL_CONTROL
                clients = entry.candidate_getter()
                for client in clients:
                    if client is None:
                        continue
                    is_main = entry.is_main_fn(client)
                    slot_kind = self._slot_pool.try_acquire(id(client), is_main=is_main, is_p0=is_p0)
                    if slot_kind is not None:
                        entry.dispatched = True
                        try:
                            self._queues[prio].remove(entry)
                        except ValueError:
                            pass
                        return entry, client, slot_kind
        return None

    async def wait_for_entry_slot(
        self,
        entry: ScheduledEntry,
        *,
        preferred_clients: Optional[list[Any]] = None,
        timeout: Optional[float] = None,
    ) -> tuple[Any, str]:
        """Wait until ``entry`` wins a client slot respecting priority, aging, and no HoL blocking."""
        loop = asyncio.get_running_loop()
        event = self._ensure_wake_event(loop)
        deadline = (time.monotonic() + timeout) if timeout is not None else None
        is_p0 = entry.request.priority == ClientPriority.P0_CRITICAL_CONTROL

        while True:
            if entry.cancelled:
                raise ClientCancelledError(entry.cancel_reason or "cancelled")

            picked = self._try_pick_runnable_entry_for(entry, preferred_clients=preferred_clients, is_p0=is_p0)
            if picked is not None:
                return picked

            event.clear()
            if entry.cancelled:
                raise ClientCancelledError(entry.cancel_reason or "cancelled")
            # Re-check once after clearing event to prevent missed wakeups.
            picked = self._try_pick_runnable_entry_for(entry, preferred_clients=preferred_clients, is_p0=is_p0)
            if picked is not None:
                return picked

            wait_timeout = 0.05
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise asyncio.TimeoutError(
                        f"Timed out waiting for client slot (request_id={entry.request.request_id})."
                    )
                wait_timeout = min(wait_timeout, remaining)
            try:
                await asyncio.wait_for(event.wait(), timeout=wait_timeout)
            except asyncio.TimeoutError:
                continue

    def _try_pick_runnable_entry_for(
        self,
        target_entry: ScheduledEntry,
        *,
        preferred_clients: Optional[list[Any]],
        is_p0: bool,
    ) -> Optional[tuple[Any, str]]:
        """Acquire a slot for ``target_entry`` only if no higher-effective-priority peer wants that client."""
        now = time.monotonic()
        with self._lock:
            target_eff = target_entry.effective_priority(now)
            # Clean tombstones at heads.
            for queue in self._queues.values():
                while queue and (queue[0].cancelled or queue[0].finished or queue[0].dispatched):
                    queue.popleft()

            clients = preferred_clients if preferred_clients is not None else target_entry.candidate_getter()
            for client in clients:
                if client is None:
                    continue
                cid = id(client)
                is_main = target_entry.is_main_fn(client)
                if not self._slot_pool.can_acquire(cid, is_main=is_main, is_p0=is_p0):
                    continue
                # Yield only to strictly higher effective priority queued peers that can use this same client.
                blocked_by_higher = False
                for queue in self._queues.values():
                    for peer in queue:
                        if peer is target_entry or peer.cancelled or peer.finished or peer.dispatched:
                            continue
                        peer_eff = peer.effective_priority(now)
                        if peer_eff < target_eff or (
                            peer_eff == target_eff and peer.enqueued_at < target_entry.enqueued_at
                        ):
                            peer_clients = peer.candidate_getter()
                            if any(pc is client for pc in peer_clients):
                                blocked_by_higher = True
                                break
                    if blocked_by_higher:
                        break
                if blocked_by_higher:
                    continue
                slot_kind = self._slot_pool.try_acquire(cid, is_main=is_main, is_p0=is_p0)
                if slot_kind is not None:
                    target_entry.dispatched = True
                    q = self._queues.get(target_entry.request.priority)
                    if q is not None:
                        try:
                            q.remove(target_entry)
                        except ValueError:
                            pass
                    return client, slot_kind
        return None

    def get_diagnostics_snapshot(self) -> dict[str, Any]:
        """Return a zero-I/O snapshot of per-priority queue lengths and active entries."""
        with self._lock:
            return {
                "active_total": len(self._entries_by_id),
                "queues": {
                    prio.name: sum(
                        1 for e in queue if not e.cancelled and not e.finished and not e.dispatched
                    )
                    for prio, queue in self._queues.items()
                },
                "cancel_groups": {g: len(ids) for g, ids in self._entries_by_group.items()},
                "slots": self._slot_pool.snapshot(),
            }
