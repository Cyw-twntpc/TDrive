import pytest
import asyncio
import time

from core_app.application.sync.sync_manager import SyncManager


@pytest.mark.asyncio
class TestSyncManagerE2E:
    @pytest.fixture(autouse=True)
    def setup(self, monkeypatch):
        monkeypatch.setattr(SyncManager, "DEBOUNCE_DELAY", 0.05)
        self.sm = SyncManager()
        self.sync_calls = []

        async def mock_sync():
            self.sync_calls.append(time.time())

        self.mock_sync = mock_sync
        yield
        self.sm.stop()

    async def test_add_change_triggers_debounce(self):
        loop = asyncio.get_running_loop()
        self.sm.set_callback(self.mock_sync, loop)
        self.sm.add_change(score_delta=1)

        assert self.sm._score == 1
        assert self.sm._timer is not None

        await asyncio.sleep(SyncManager.DEBOUNCE_DELAY + 0.08)
        assert len(self.sync_calls) >= 1

    async def test_add_change_immediate_trigger(self):
        loop = asyncio.get_running_loop()
        self.sm.set_callback(self.mock_sync, loop)
        self.sm.add_change(score_delta=SyncManager.SCORE_THRESHOLD_IMMEDIATE + 1)

        await asyncio.sleep(0.08)
        assert len(self.sync_calls) >= 1
        assert self.sm._score == 0

    async def test_busy_suppresses_sync(self):
        loop = asyncio.get_running_loop()
        self.sm.set_callback(self.mock_sync, loop)
        self.sm.set_busy(True)
        self.sm.add_change(score_delta=5)

        await asyncio.sleep(SyncManager.DEBOUNCE_DELAY + 0.08)
        assert len(self.sync_calls) == 0

        self.sm.set_busy(False)
        await asyncio.sleep(0.08)
        assert len(self.sync_calls) >= 1

    async def test_busy_counter_reference_counting(self):
        loop = asyncio.get_running_loop()
        self.sm.set_callback(self.mock_sync, loop)
        self.sm.set_busy(True)
        self.sm.set_busy(True)
        self.sm.add_change(score_delta=10)

        await asyncio.sleep(SyncManager.DEBOUNCE_DELAY + 0.08)
        assert len(self.sync_calls) == 0

        self.sm.set_busy(False)
        await asyncio.sleep(SyncManager.DEBOUNCE_DELAY + 0.08)
        assert len(self.sync_calls) == 0

        self.sm.set_busy(False)
        await asyncio.sleep(0.08)
        assert len(self.sync_calls) >= 1

    async def test_force_sync_score_during_busy(self):
        loop = asyncio.get_running_loop()
        self.sm.set_callback(self.mock_sync, loop)
        self.sm.set_busy(True)
        self.sm.add_change(score_delta=SyncManager.FORCE_SYNC_SCORE)

        await asyncio.sleep(0.08)
        assert len(self.sync_calls) >= 1

    async def test_failed_sync_retains_dirty_and_schedules_backoff_retry(self):
        loop = asyncio.get_running_loop()
        attempts = 0
        self.sm.RETRY_BASE_DELAY = 0.05
        self.sm.RETRY_MAX_DELAY = 0.2

        async def flaky_sync():
            nonlocal attempts
            attempts += 1
            return attempts >= 2

        self.sm.set_callback(flaky_sync, loop)
        assert self.sm.has_pending_changes() is False

        self.sm.add_change(score_delta=SyncManager.SCORE_THRESHOLD_IMMEDIATE)
        assert self.sm.has_pending_changes() is True

        await asyncio.sleep(0.25)
        assert attempts == 2
        assert self.sm.has_pending_changes() is False

    async def test_dirty_flag_stays_true_if_new_write_happens_mid_sync(self):
        # Keep debounce long enough that the mid-sync mutation does not flush during the assertion window.
        self.sm.DEBOUNCE_DELAY = 2.0
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()
        release = asyncio.Event()

        async def slow_sync():
            entered.set()
            await release.wait()
            return True

        self.sm.set_callback(slow_sync, loop)
        self.sm.add_change(score_delta=SyncManager.SCORE_THRESHOLD_IMMEDIATE)
        await entered.wait()

        # New mutation arrives while initial snapshot upload is still in flight
        self.sm.add_change(score_delta=1)
        release.set()
        await asyncio.sleep(0.1)

        assert self.sm.has_pending_changes() is True

    async def test_flush_pending_resumes_deferred_or_exhausted_sync_on_reconnect(self):
        loop = asyncio.get_running_loop()
        online = {"flag": False}
        calls = 0

        async def online_gated_sync():
            nonlocal calls
            calls += 1
            if not online["flag"]:
                return None  # Deferred while offline
            return True

        self.sm.set_callback(online_gated_sync, loop)
        assert self.sm.flush_pending() is False

        self.sm.add_change(score_delta=SyncManager.SCORE_THRESHOLD_IMMEDIATE)
        await asyncio.sleep(0.05)
        assert calls == 1
        assert self.sm.has_pending_changes() is True
        assert self.sm._retry_timer is None

        # Simulate exhausted retry counter before reconnect
        self.sm._retry_count = self.sm.MAX_RETRY_ATTEMPTS
        online["flag"] = True
        assert self.sm.flush_pending() is True
        await asyncio.sleep(0.1)

        assert calls == 2
        assert self.sm.has_pending_changes() is False
        assert self.sm._retry_count == 0
