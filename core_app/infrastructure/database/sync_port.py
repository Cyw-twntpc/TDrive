"""Port protocol and lightweight no-op implementation for database adaptive sync managers."""

import asyncio
import threading
from typing import Callable, List, Optional, Protocol, runtime_checkable


@runtime_checkable
class SyncManagerPort(Protocol):
    """Protocol decoupling infrastructure database singletons from application-layer SyncManager."""

    def set_callback(self, callback: Callable, loop: asyncio.AbstractEventLoop) -> None: ...

    def has_pending_changes(self) -> bool: ...

    def mark_synced(self, synced_seq: Optional[int] = None) -> None: ...

    def set_busy(self, busy: bool) -> None: ...

    def add_change(self, score_delta: int = 1) -> None: ...

    def flush_pending(self) -> bool: ...

    def get_active_sync_futures(self) -> List: ...

    def stop(self) -> None: ...

    def shutdown(self) -> None: ...


class NoOpSyncManager:
    """Thread-safe fallback sync manager tracking dirty state without spawning timers."""

    def __init__(self) -> None:
        self._score: int = 0
        self._dirty: bool = False
        self._change_seq: int = 0
        self._busy_count: int = 0
        self._lock = threading.RLock()
        self._sync_callback: Optional[Callable] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None

    def set_callback(self, callback: Callable, loop: asyncio.AbstractEventLoop) -> None:
        with self._lock:
            self._sync_callback = callback
            self._loop = loop

    def has_pending_changes(self) -> bool:
        with self._lock:
            return bool(self._dirty or self._score > 0)

    def mark_synced(self, synced_seq: Optional[int] = None) -> None:
        with self._lock:
            if synced_seq is None or synced_seq == self._change_seq:
                self._dirty = False
                self._score = 0

    def set_busy(self, busy: bool) -> None:
        with self._lock:
            if busy:
                self._busy_count += 1
            elif self._busy_count > 0:
                self._busy_count -= 1

    def add_change(self, score_delta: int = 1) -> None:
        with self._lock:
            self._score += score_delta
            self._change_seq += 1
            self._dirty = True

    def flush_pending(self) -> bool:
        return False

    def get_active_sync_futures(self) -> List:
        return []

    def stop(self) -> None:
        with self._lock:
            self._score = 0
            self._dirty = False
            self._sync_callback = None
            self._loop = None

    def shutdown(self) -> None:
        self.stop()
