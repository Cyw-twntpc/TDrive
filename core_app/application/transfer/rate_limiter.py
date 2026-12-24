"""Asynchronous token-bucket rate limiter shared across concurrent transfer workers."""

import asyncio
import math
import threading
import time
from typing import Any, Awaitable, Callable, Optional

BYTES_PER_MB = 1024 * 1024
MAX_SPEED_LIMIT_MBPS = 1024.0
DEFAULT_REALTIME_THROTTLE_MBPS = 1.0
MIN_REALTIME_THROTTLE_MBPS = 0.1
DEFAULT_REALTIME_IDLE_SECONDS = 3.0
MIN_REALTIME_IDLE_SECONDS = 0.5
MAX_REALTIME_IDLE_SECONDS = 30.0
_MAX_SLEEP_SLICE_SEC = 0.25


def clamp_speed_limit_mbps(value: Any, default: float = 0.0) -> float:
    """Normalize a MB/s speed limit to [0.0, MAX_SPEED_LIMIT_MBPS] rounded to 2 decimals (0.0 = unlimited)."""
    if isinstance(value, bool):
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(parsed):
        return default
    clamped = max(0.0, min(MAX_SPEED_LIMIT_MBPS, parsed))
    return round(clamped, 2)


def clamp_realtime_throttle_mbps(value: Any, default: float = DEFAULT_REALTIME_THROTTLE_MBPS) -> float:
    """Normalize realtime-demand throttle cap to [MIN_REALTIME_THROTTLE_MBPS, MAX_SPEED_LIMIT_MBPS]."""
    if isinstance(value, bool):
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(parsed):
        return default
    clamped = max(MIN_REALTIME_THROTTLE_MBPS, min(MAX_SPEED_LIMIT_MBPS, parsed))
    return round(clamped, 2)


def clamp_realtime_idle_seconds(value: Any, default: float = DEFAULT_REALTIME_IDLE_SECONDS) -> float:
    """Normalize realtime-demand idle restore window to [MIN_REALTIME_IDLE_SECONDS, MAX_REALTIME_IDLE_SECONDS]."""
    if isinstance(value, bool):
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(parsed):
        return default
    clamped = max(MIN_REALTIME_IDLE_SECONDS, min(MAX_REALTIME_IDLE_SECONDS, parsed))
    return round(clamped, 1)


class AsyncRateLimiter:
    """Shared async token-bucket rate limiter supporting dynamic runtime rate changes."""

    def __init__(
        self,
        limit_mbps: float = 0.0,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    ):
        self._lock = threading.Lock()
        self._clock = clock
        self._sleeper = sleeper
        self._base_limit_mbps = 0.0
        self._temporary_cap_mbps: Optional[float] = None
        self._dynamic_throttle_enabled = False
        self._limit_mbps = 0.0
        self._rate_bytes_per_sec = 0.0
        self._capacity_bytes = 0.0
        self._tokens = 0.0
        self._last_refill = self._clock()
        self._generation = 0
        self.set_limit_mbps(limit_mbps)

    @property
    def limit_mbps(self) -> float:
        """Return effective throughput cap in MB/s (0.0 means unlimited)."""
        with self._lock:
            return self._limit_mbps

    @property
    def base_limit_mbps(self) -> float:
        """Return user-configured base throughput cap in MB/s (0.0 means unlimited)."""
        with self._lock:
            return self._base_limit_mbps

    @property
    def temporary_cap_mbps(self) -> Optional[float]:
        """Return active temporary cap in MB/s, or None when no temporary cap is applied."""
        with self._lock:
            return self._temporary_cap_mbps

    @property
    def rate_bytes_per_sec(self) -> float:
        """Return effective throughput cap in bytes/sec (0.0 means unlimited)."""
        with self._lock:
            return self._rate_bytes_per_sec

    def is_enabled(self) -> bool:
        """Return True when active speed throttling is enabled."""
        with self._lock:
            return self._rate_bytes_per_sec > 0.0

    def set_dynamic_throttle_enabled(self, enabled: bool) -> None:
        """Enable or disable mid-chunk dynamic throttling callback wiring."""
        with self._lock:
            self._dynamic_throttle_enabled = bool(enabled)

    def supports_dynamic_throttle(self) -> bool:
        """Return True when progress callbacks should attach even while currently unlimited."""
        with self._lock:
            return self._dynamic_throttle_enabled or self._temporary_cap_mbps is not None

    def _recompute_effective_limit_locked(self) -> float:
        """Recompute effective rate from base limit and optional temporary cap (caller holds _lock)."""
        prev_rate = self._rate_bytes_per_sec
        if self._temporary_cap_mbps is not None and self._temporary_cap_mbps > 0.0:
            if self._base_limit_mbps > 0.0:
                effective = min(self._base_limit_mbps, self._temporary_cap_mbps)
            else:
                effective = self._temporary_cap_mbps
        else:
            effective = self._base_limit_mbps

        self._limit_mbps = effective
        rate = effective * BYTES_PER_MB
        self._rate_bytes_per_sec = rate
        self._capacity_bytes = max(65536.0, min(rate, 512 * 1024.0)) if rate > 0.0 else 0.0
        if rate <= 0.0:
            self._tokens = 0.0
        elif prev_rate <= 0.0:
            self._tokens = self._capacity_bytes
        else:
            self._tokens = min(self._tokens, self._capacity_bytes)
        self._last_refill = self._clock()
        self._generation += 1
        return effective

    def set_limit_mbps(self, limit_mbps: float) -> float:
        """Update the user base MB/s limit dynamically and recompute effective throughput cap."""
        normalized = clamp_speed_limit_mbps(limit_mbps)
        with self._lock:
            self._base_limit_mbps = normalized
            effective = self._recompute_effective_limit_locked()
            return self._base_limit_mbps if self._temporary_cap_mbps is None else effective

    def set_temporary_cap_mbps(self, cap_mbps: Optional[float]) -> float:
        """Apply or clear a temporary MB/s cap without overwriting the user base limit."""
        normalized = None if cap_mbps is None else clamp_realtime_throttle_mbps(cap_mbps)
        with self._lock:
            self._temporary_cap_mbps = normalized
            return self._recompute_effective_limit_locked()

    async def consume(self, byte_count: int) -> None:
        """Wait in short slices until byte_count tokens are available or throttling is disabled."""
        remaining = float(byte_count or 0)
        if remaining <= 0.0:
            return

        while remaining > 0.0:
            sleep_for = 0.0
            with self._lock:
                rate = self._rate_bytes_per_sec
                if rate <= 0.0:
                    return

                now = self._clock()
                elapsed = max(0.0, now - self._last_refill)
                self._last_refill = now
                if elapsed > 0.0:
                    self._tokens = min(self._capacity_bytes, self._tokens + elapsed * rate)

                if self._tokens >= 1.0:
                    take = min(remaining, self._tokens)
                    self._tokens -= take
                    remaining -= take

                if remaining > 0.0:
                    # Wait only a short slice so dynamic limit raises/disables take effect promptly.
                    sleep_for = min(remaining / rate, _MAX_SLEEP_SLICE_SEC)

            if sleep_for > 0.0:
                await self._sleeper(sleep_for)
