"""Backward-compatible wrapper delegating to DirectionalThrottleController (DOWNLOAD lane)."""

from __future__ import annotations

import asyncio
from typing import Any, AsyncIterator, Callable, Optional
from contextlib import asynccontextmanager

from core_app.application.transfer.rate_limiter import (
    DEFAULT_REALTIME_IDLE_SECONDS,
    DEFAULT_REALTIME_THROTTLE_MBPS,
)
from core_app.infrastructure.telegram.client_hub.request import ThrottleLane
from core_app.infrastructure.telegram.client_hub.throttle import DirectionalThrottleController


class RealtimeDemandController:
    """Compatibility controller defaulting demand calls strictly to ``ThrottleLane.DOWNLOAD``.

    Download/preview/stream demand caps **only** ``download_limiter`` and never throttles uploads.
    Uses composition over ``DirectionalThrottleController`` to keep strict method signatures.
    """

    def __init__(
        self,
        upload_limiter: Any,
        download_limiter: Any,
        *,
        loop: Optional[asyncio.AbstractEventLoop] = None,
        enabled: bool = True,
        throttle_mbps: float = DEFAULT_REALTIME_THROTTLE_MBPS,
        idle_seconds: float = DEFAULT_REALTIME_IDLE_SECONDS,
    ) -> None:
        self._ctrl = DirectionalThrottleController(
            upload_limiter,
            download_limiter,
            loop=loop,
            enabled=enabled,
            throttle_mbps=throttle_mbps,
            idle_seconds=idle_seconds,
        )

    @property
    def is_throttled(self) -> bool:
        """True if either directional lane currently has a temporary cap applied."""
        return self._ctrl.is_throttled

    @property
    def active_demand_count(self) -> int:
        """Total active demands across both directional lanes."""
        return self._ctrl.active_demand_count

    @property
    def enabled(self) -> bool:
        return self._ctrl.enabled

    @property
    def throttle_mbps(self) -> float:
        return self._ctrl.throttle_mbps

    @property
    def idle_seconds(self) -> float:
        return self._ctrl.idle_seconds

    @idle_seconds.setter
    def idle_seconds(self, value: float) -> None:
        self._ctrl.idle_seconds = value

    @property
    def _idle_seconds(self) -> float:
        """Compatibility proxy for white-box tests adjusting idle restore delay."""
        return self._ctrl._idle_seconds

    @_idle_seconds.setter
    def _idle_seconds(self, value: float) -> None:
        self._ctrl._idle_seconds = value

    @property
    def _restore_handle(self) -> Optional[asyncio.TimerHandle]:
        """Read-only compatibility proxy exposing the DOWNLOAD lane restore handle."""
        return self._ctrl._restore_handle

    def is_lane_throttled(self, lane: ThrottleLane) -> bool:
        return self._ctrl.is_lane_throttled(lane)

    def active_count(self, lane: ThrottleLane) -> int:
        return self._ctrl.active_count(lane)

    def configure(
        self,
        *,
        enabled: Optional[bool] = None,
        throttle_mbps: Optional[float] = None,
        idle_seconds: Optional[float] = None,
        lane: Optional[ThrottleLane] = None,
    ) -> None:
        """Update throttling parameters for one or both directional lanes."""
        self._ctrl.configure(
            enabled=enabled,
            throttle_mbps=throttle_mbps,
            idle_seconds=idle_seconds,
            lane=lane,
        )

    def begin_demand(
        self,
        reason: str = "",
        *,
        lane: ThrottleLane = ThrottleLane.DOWNLOAD,
        cap_mbps: Optional[float] = None,
        idle_seconds: Optional[float] = None,
    ) -> Callable[[], None]:
        """Engage the DOWNLOAD lane by default so uploads are never capped by read demand."""
        return self._ctrl.begin_demand(
            lane=lane,
            reason=reason,
            cap_mbps=cap_mbps,
            idle_seconds=idle_seconds,
        )

    @asynccontextmanager
    async def demand(
        self,
        reason: str = "",
        *,
        lane: ThrottleLane = ThrottleLane.DOWNLOAD,
    ) -> AsyncIterator[None]:
        """Async context manager defaulting to ``ThrottleLane.DOWNLOAD``."""
        async with self._ctrl.demand(lane=lane, reason=reason):
            yield

    def pulse(self, reason: str = "", lane: ThrottleLane = ThrottleLane.DOWNLOAD) -> None:
        """Briefly engage a directional throttle lane and arm its idle restore timer."""
        self._ctrl.pulse(reason=reason, lane=lane)

    def reset(self) -> None:
        """Reusable session reset (logout): clear caps/timers/counts while staying enabled."""
        self._ctrl.reset()

    def shutdown(self) -> None:
        """Permanent teardown on application shutdown."""
        self._ctrl.shutdown()

    def get_diagnostics_snapshot(self) -> dict[str, Any]:
        """Return a zero-I/O snapshot of both directional throttle lanes."""
        return self._ctrl.get_diagnostics_snapshot()
