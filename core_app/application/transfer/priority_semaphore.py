"""Dynamic priority-ordered asyncio semaphore for queued transfer tasks."""

import asyncio
import collections
import math
from typing import Any


class PrioritySemaphore(asyncio.Semaphore):
    """Asyncio semaphore allowing waiting TDrive tasks to be reordered and resized dynamically."""

    def __init__(self, value: int = 1):
        super().__init__(value)
        self._limit = max(1, int(value))
        self._in_use = 0
        self._value = self._limit
        self._next_seq: int = 0

    def _sort_waiters(self) -> None:
        """Sort pending waiters: manual rank first, then descending progress ratio, then FIFO seq."""
        if not self._waiters:
            return
        waiters_list = list(self._waiters)

        def _waiter_key(fut: Any) -> tuple[int, float, int]:
            manual_rank = getattr(fut, "_tdrive_manual_rank", None)
            seq = int(getattr(fut, "_tdrive_seq", 0))
            if manual_rank is not None:
                return (0, float(manual_rank), seq)
            ratio = float(getattr(fut, "_tdrive_progress_ratio", 0.0))
            return (1, -ratio, seq)

        waiters_list.sort(key=_waiter_key)
        self._waiters = collections.deque(waiters_list)

    def locked(self):
        return self._in_use >= self._limit or (
            self._waiters is not None and any(not w.done() for w in self._waiters)
        )

    def _wake_up_next(self):
        if not self._waiters:
            return
        while self._waiters and self._in_use < self._limit:
            fut = self._waiters.popleft()
            if not fut.done():
                self._in_use += 1
                self._value = max(0, self._limit - self._in_use)
                fut.set_result(True)

    async def acquire(self):
        if not self.locked():
            self._in_use += 1
            self._value = max(0, self._limit - self._in_use)
            return True

        if self._waiters is None:
            self._waiters = collections.deque()
        # asyncio.Semaphore inherits _LoopBoundMixin._get_loop at runtime (omitted from typeshed).
        fut = self._get_loop().create_future()  # type: ignore[attr-defined]
        current_task = asyncio.current_task()
        fut._tdrive_main_task_id = getattr(current_task, "_tdrive_main_task_id", None) if current_task else None
        raw_ratio = getattr(current_task, "_tdrive_progress_ratio", 0.0) if current_task else 0.0
        try:
            parsed_ratio = float(raw_ratio)
            progress_ratio = parsed_ratio if math.isfinite(parsed_ratio) else 0.0
        except (TypeError, ValueError):
            progress_ratio = 0.0
        progress_ratio = max(0.0, min(1.0, progress_ratio))
        fut._tdrive_progress_ratio = progress_ratio
        fut._tdrive_seq = self._next_seq
        self._next_seq += 1
        fut._tdrive_manual_rank = None
        has_manual_rank = any(getattr(w, "_tdrive_manual_rank", None) is not None for w in self._waiters)
        self._waiters.append(fut)
        if progress_ratio > 0.0 or has_manual_rank:
            self._sort_waiters()

        try:
            await fut
        except asyncio.CancelledError:
            if self._waiters and fut in self._waiters:
                self._waiters.remove(fut)
            elif not fut.cancelled() and fut.done():
                self._in_use = max(0, self._in_use - 1)
                self._value = max(0, self._limit - self._in_use)
                self._wake_up_next()
            raise
        finally:
            if self._waiters and fut in self._waiters:
                self._waiters.remove(fut)

        self._wake_up_next()
        return True

    def release(self):
        self._in_use = max(0, self._in_use - 1)
        self._value = max(0, self._limit - self._in_use)
        self._wake_up_next()

    def set_limit(self, new_limit: int) -> None:
        """Dynamically adjust the maximum concurrent permits without background drain tasks."""
        self._limit = max(1, int(new_limit))
        self._value = max(0, self._limit - self._in_use)
        self._wake_up_next()

    def reorder_waiters(self, ordered_task_ids: list[str]) -> int:
        """Reorder pending waiter futures to prioritize the supplied task IDs."""
        if not self._waiters or not ordered_task_ids:
            return 0
        rank = {tid: idx for idx, tid in enumerate(ordered_task_ids)}
        fallback_rank = len(rank)
        for fut in self._waiters:
            tid = getattr(fut, "_tdrive_main_task_id", None)
            fut._tdrive_manual_rank = rank.get(tid, fallback_rank) if tid is not None else fallback_rank  # type: ignore[attr-defined]
        self._sort_waiters()
        return len(self._waiters)
