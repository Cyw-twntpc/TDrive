"""Unit contract tests for PrioritySemaphore dynamic ordering, resizing, and cancellation."""

from __future__ import annotations

import asyncio

import pytest

from core_app.application.transfer.priority_semaphore import PrioritySemaphore


@pytest.mark.unit
class TestPrioritySemaphore:
    """Verify waiter ordering, dynamic limit resizing, and cancellation safety."""

    @pytest.mark.asyncio
    async def test_basic_acquire_release_and_locked_state(self):
        sem = PrioritySemaphore(1)
        assert sem.locked() is False
        assert await sem.acquire() is True
        assert sem.locked() is True
        sem.release()
        assert sem.locked() is False

    @pytest.mark.asyncio
    async def test_progress_ratio_and_manual_rank_ordering(self):
        sem = PrioritySemaphore(1)
        await sem.acquire()
        order: list[str] = []

        async def _worker(name: str, task_id: str, ratio: float):
            task = asyncio.current_task()
            assert task is not None
            task._tdrive_main_task_id = task_id  # type: ignore[attr-defined]
            task._tdrive_progress_ratio = ratio  # type: ignore[attr-defined]
            await sem.acquire()
            try:
                order.append(name)
            finally:
                sem.release()

        t_low = asyncio.create_task(_worker("low", "t-low", 0.1))
        t_high = asyncio.create_task(_worker("high", "t-high", 0.9))
        t_mid = asyncio.create_task(_worker("mid", "t-mid", 0.5))
        await asyncio.sleep(0.02)

        # Manual reorder should take precedence over progress ratio
        reordered = sem.reorder_waiters(["t-low", "t-mid"])
        assert reordered == 3

        sem.release()
        await asyncio.gather(t_low, t_high, t_mid)
        assert order == ["low", "mid", "high"]

    @pytest.mark.asyncio
    async def test_progress_ratio_breaks_ties_when_no_manual_rank(self):
        sem = PrioritySemaphore(1)
        await sem.acquire()
        order: list[str] = []

        async def _worker(name: str, ratio):
            task = asyncio.current_task()
            assert task is not None
            task._tdrive_progress_ratio = ratio  # type: ignore[attr-defined]
            await sem.acquire()
            try:
                order.append(name)
            finally:
                sem.release()

        # Non-finite/invalid ratios must be sanitized to 0.0
        t_nan = asyncio.create_task(_worker("nan", float("nan")))
        t_high = asyncio.create_task(_worker("high", 0.85))
        t_mid = asyncio.create_task(_worker("mid", 0.40))
        await asyncio.sleep(0.02)

        sem.release()
        await asyncio.gather(t_nan, t_high, t_mid)
        assert order == ["high", "mid", "nan"]

    @pytest.mark.asyncio
    async def test_set_limit_wakes_additional_waiters(self):
        sem = PrioritySemaphore(1)
        await sem.acquire()
        acquired = asyncio.Event()

        async def _waiter():
            await sem.acquire()
            acquired.set()

        t = asyncio.create_task(_waiter())
        await asyncio.sleep(0.02)
        assert not acquired.is_set()

        # Raising limit from 1 -> 2 must immediately wake the waiting task
        sem.set_limit(2)
        await asyncio.wait_for(acquired.wait(), timeout=1.0)
        await t
        sem.release()
        sem.release()
        assert sem.locked() is False

    @pytest.mark.asyncio
    async def test_cancelled_waiter_does_not_leak_permit(self):
        sem = PrioritySemaphore(1)
        await sem.acquire()

        t_cancel = asyncio.create_task(sem.acquire())
        t_next = asyncio.create_task(sem.acquire())
        await asyncio.sleep(0.02)

        t_cancel.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t_cancel

        sem.release()
        assert await asyncio.wait_for(t_next, timeout=1.0) is True
        sem.release()
        assert sem.locked() is False
