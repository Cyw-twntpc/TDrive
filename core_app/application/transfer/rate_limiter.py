"""Asynchronous token-bucket rate limiter shared across concurrent transfer workers."""

import asyncio
import math
import threading
import time
from typing import Any, Awaitable, Callable

BYTES_PER_MB = 1024 * 1024
MAX_SPEED_LIMIT_MBPS = 1024.0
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
        self._limit_mbps = 0.0
        self._rate_bytes_per_sec = 0.0
        self._capacity_bytes = 0.0
        self._tokens = 0.0
        self._last_refill = self._clock()
        self._generation = 0
        self.set_limit_mbps(limit_mbps)

    @property
    def limit_mbps(self) -> float:
        """Return configured throughput cap in MB/s (0.0 means unlimited)."""
        with self._lock:
            return self._limit_mbps

    @property
    def rate_bytes_per_sec(self) -> float:
        """Return configured throughput cap in bytes/sec (0.0 means unlimited)."""
        with self._lock:
            return self._rate_bytes_per_sec

    def is_enabled(self) -> bool:
        """Return True when active speed throttling is enabled."""
        with self._lock:
            return self._rate_bytes_per_sec > 0.0

    def set_limit_mbps(self, limit_mbps: float) -> float:
        """Update the MB/s limit dynamically and reset token burst capacity."""
        normalized = clamp_speed_limit_mbps(limit_mbps)
        with self._lock:
            self._limit_mbps = normalized
            rate = normalized * BYTES_PER_MB
            self._rate_bytes_per_sec = rate
            self._capacity_bytes = max(65536.0, min(rate, 512 * 1024.0)) if rate > 0.0 else 0.0
            self._tokens = self._capacity_bytes
            self._last_refill = self._clock()
            self._generation += 1
            return normalized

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
