"""Unit and integration tests for transfer MB/s rate limiting and OS sleep inhibition."""

import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from core_app.application.system import power_manager
from core_app.application.transfer.dispatcher import TransferDispatcher
from core_app.application.transfer.rate_limiter import AsyncRateLimiter, clamp_speed_limit_mbps
from core_app.core.settings_manager import SettingsManager


def test_clamp_speed_limit_mbps_bounds_and_invalid():
    assert clamp_speed_limit_mbps(None) == 0.0
    assert clamp_speed_limit_mbps("") == 0.0
    assert clamp_speed_limit_mbps("bad") == 0.0
    assert clamp_speed_limit_mbps(-5) == 0.0
    assert clamp_speed_limit_mbps(True) == 0.0
    assert clamp_speed_limit_mbps(float("nan")) == 0.0
    assert clamp_speed_limit_mbps(float("inf")) == 0.0
    assert clamp_speed_limit_mbps(2.345) == 2.35
    assert clamp_speed_limit_mbps("1.5") == 1.5
    assert clamp_speed_limit_mbps(5000) == 1024.0


@pytest.mark.asyncio
async def test_async_rate_limiter_throttles_and_supports_dynamic_disable():
    # Arrange: deterministic fake clock & async sleeper (zero wall-clock waits)
    now = [100.0]
    slept: list[float] = []
    disable_on_sleep = asyncio.Event()

    async def fake_sleep(duration: float) -> None:
        slept.append(duration)
        now[0] += duration
        if disable_on_sleep.is_set():
            limiter.set_limit_mbps(0.0)
        await asyncio.sleep(0)

    limiter = AsyncRateLimiter(limit_mbps=0.0, clock=lambda: now[0], sleeper=fake_sleep)
    assert limiter.is_enabled() is False

    # Zero limit returns immediately without sleeping
    await limiter.consume(512 * 1024)
    assert slept == []

    # Enable 1.0 MB/s (initial burst capacity = 512 KB; extra 256 KB requires 0.25s)
    limiter.set_limit_mbps(1.0)
    assert limiter.is_enabled() is True
    await limiter.consume(512 * 1024)
    await limiter.consume(256 * 1024)
    assert slept == pytest.approx([0.25], abs=1e-6)

    # Dynamic disable unblocks a waiting consumer on the very next slice
    slept.clear()
    await limiter.consume(512 * 1024)
    slept.clear()
    disable_on_sleep.set()
    await limiter.consume(10 * 1024 * 1024)
    assert len(slept) == 1
    assert slept[0] == pytest.approx(0.25, abs=1e-6)


def test_sleep_inhibitor_transitions_and_release(monkeypatch):
    calls = []
    monkeypatch.setattr(power_manager, "_set_thread_execution_state", lambda flags: calls.append(flags) or True)

    inhibitor = power_manager.SleepInhibitor(enabled=True)
    assert inhibitor.is_inhibited is False

    # Inactive -> no OS call
    assert inhibitor.update(False) is False
    assert calls == []

    # Inactive -> Active asserts ES_CONTINUOUS | ES_SYSTEM_REQUIRED once
    assert inhibitor.update(True) is True
    assert inhibitor.update(True) is True
    assert calls == [power_manager.ES_CONTINUOUS | power_manager.ES_SYSTEM_REQUIRED]

    # Disabling preference while active immediately releases OS lock
    assert inhibitor.set_enabled(False, is_active=True) is False
    assert calls[-1] == power_manager.ES_CONTINUOUS

    # Re-enabling while active re-asserts lock; release() clears unconditionally
    assert inhibitor.set_enabled(True, is_active=True) is True
    assert inhibitor.release() is False
    assert calls[-1] == power_manager.ES_CONTINUOUS


@pytest.mark.asyncio
async def test_dispatcher_throttled_progress_callback_accounting():
    # Disabled limiter returns plain sync base callback
    sync_calls = []

    def base_cb(cur, tot):
        sync_calls.append((cur, tot))

    cb_disabled, ref_disabled = TransferDispatcher._make_throttled_progress_cb(base_cb, AsyncRateLimiter(0.0))
    assert cb_disabled is base_cb
    assert ref_disabled is None

    # Enabled limiter returns async callback that consumes progress deltas accurately
    limiter = AsyncRateLimiter(1.0)
    mock_consume = AsyncMock()
    limiter.consume = mock_consume

    cb_enabled, ref_enabled = TransferDispatcher._make_throttled_progress_cb(base_cb, limiter)
    assert asyncio.iscoroutinefunction(cb_enabled)
    await cb_enabled(1000, 5000)
    await cb_enabled(3500, 5000)
    await TransferDispatcher._consume_remaining_throttled_bytes(limiter, 5000, ref_enabled)

    assert sync_calls == [(1000, 5000), (3500, 5000)]
    consumed_args = [call.args[0] for call in mock_consume.call_args_list]
    assert consumed_args == [1000, 2500, 1500]


def test_bridge_and_transfer_service_apply_speed_limits_and_sleep(web_bridge, monkeypatch):
    calls = []
    monkeypatch.setattr(power_manager, "_set_thread_execution_state", lambda flags: calls.append(flags) or True)

    bridge = web_bridge.bridge
    ts = web_bridge.service._transfer_service
    try:
        # Initially disabled & sleep prevented when active
        assert ts.upload_rate_limiter.is_enabled() is False
        assert ts.download_rate_limiter.is_enabled() is False

        # Save limits while master switch is OFF -> persisted, limiters remain unlimited
        bridge.save_setting("uploadSpeedLimitMbps", json.dumps(2.5))
        bridge.save_setting("downloadSpeedLimitMbps", json.dumps(5.0))
        assert SettingsManager().get("uploadSpeedLimitMbps") == 2.5
        assert ts.upload_rate_limiter.is_enabled() is False
        assert ts.download_rate_limiter.is_enabled() is False

        # Turn master switch ON -> both limiters immediately take configured MB/s caps
        bridge.save_setting("transferSpeedLimitEnabled", json.dumps(True))
        assert ts.upload_rate_limiter.limit_mbps == 2.5
        assert ts.download_rate_limiter.limit_mbps == 5.0

        # Active transfer triggers OS sleep inhibition; turning preference off releases immediately
        ts._active_sub_tasks["task_1"].add("sub_1")
        assert ts.sync_sleep_inhibition() is True
        assert ts.sleep_inhibitor.is_inhibited is True
        assert calls[-1] == (power_manager.ES_CONTINUOUS | power_manager.ES_SYSTEM_REQUIRED)

        bridge.save_setting("preventSleepDuringTransfer", json.dumps(False))
        assert ts.sleep_inhibitor.is_inhibited is False
        assert calls[-1] == power_manager.ES_CONTINUOUS

        # Re-enable preventSleepDuringTransfer while transfer still active -> re-asserts; shutdown releases
        bridge.save_setting("preventSleepDuringTransfer", json.dumps(True))
        assert ts.sleep_inhibitor.is_inhibited is True
        ts._active_sub_tasks.clear()
        assert ts.sync_sleep_inhibition() is False
        assert ts.sleep_inhibitor.is_inhibited is False

        # Re-assert once more and confirm restore_default_settings resets everything cleanly
        ts._active_sub_tasks["task_2"].add("sub_2")
        ts.sync_sleep_inhibition()
        bridge.restore_default_settings()
        assert SettingsManager().get("transferSpeedLimitEnabled") is False
        assert SettingsManager().get("uploadSpeedLimitMbps") == 0.0
        assert SettingsManager().get("downloadSpeedLimitMbps") == 0.0
        assert SettingsManager().get("preventSleepDuringTransfer") is True
        assert ts.upload_rate_limiter.is_enabled() is False
        assert ts.download_rate_limiter.is_enabled() is False

        ts.shutdown()
        assert ts.sleep_inhibitor.is_inhibited is False
    finally:
        ts._active_sub_tasks.clear()
        ts.sleep_inhibitor.release()
        SettingsManager().restore_defaults()


@pytest.mark.asyncio
async def test_p1_dispatcher_throttled_cb_retry_reset_and_runtime_disable():
    """P1 2.10: Throttled progress callback resets offset on chunk retry and honors runtime disable."""
    limiter = AsyncRateLimiter(2.0)
    mock_consume = AsyncMock()
    limiter.consume = mock_consume
    calls = []
    cb, ref = TransferDispatcher._make_throttled_progress_cb(lambda c, t: calls.append((c, t)), limiter)
    await cb(500, 1000)
    # Chunk retries from offset 200 (< 500) -> accounted_ref resets so delta is 200, not skipped
    await cb(200, 1000)
    # Runtime disable stops consuming further bytes
    limiter.set_limit_mbps(0.0)
    await cb(800, 1000)
    assert [c.args[0] for c in mock_consume.call_args_list] == [500, 200]
