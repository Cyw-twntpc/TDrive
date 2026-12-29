"""Directionally isolated automatic background throttle controller for TelegramClientHub."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
import logging
import threading
from typing import Any, AsyncIterator, Callable, Optional

from core_app.application.transfer.rate_limiter import (
    DEFAULT_REALTIME_IDLE_SECONDS,
    DEFAULT_REALTIME_THROTTLE_MBPS,
    clamp_realtime_idle_seconds,
    clamp_realtime_throttle_mbps,
)
from core_app.infrastructure.telegram.client_hub.request import (
    ClientOp,
    ClientPriority,
    ThrottleLane,
)

logger = logging.getLogger(__name__)

_READ_OPS = frozenset(
    {
        ClientOp.GET_MESSAGES,
        ClientOp.GET_MESSAGES_BATCH,
        ClientOp.DOWNLOAD_BYTES,
        ClientOp.DOWNLOAD_MAP,
        ClientOp.DOWNLOAD_MAP_BATCH,
        ClientOp.OPEN_STREAM,
    }
)
_UPLOAD_OPS = frozenset({ClientOp.UPLOAD_BYTES, ClientOp.UPLOAD_CHUNK})
_THROTTLE_TRIGGER_PRIORITIES = frozenset(
    {ClientPriority.P1_INTERACTIVE_UI, ClientPriority.P2_REALTIME_PREFETCH}
)


def resolve_throttle_lane(
    priority: ClientPriority,
    op: ClientOp,
    explicit_lane: Optional[ThrottleLane] = None,
    explicit_trigger: Optional[bool] = None,
) -> Optional[ThrottleLane]:
    """Determine which directional throttle lane (if any) a request should engage."""
    if explicit_trigger is False:
        return None
    if explicit_trigger is not True and priority not in _THROTTLE_TRIGGER_PRIORITIES:
        return None
    if explicit_lane == ThrottleLane.NONE:
        return None
    if explicit_lane in (ThrottleLane.DOWNLOAD, ThrottleLane.UPLOAD):
        return explicit_lane
    if op in _READ_OPS:
        return ThrottleLane.DOWNLOAD
    if op in _UPLOAD_OPS:
        return ThrottleLane.UPLOAD
    return None


@dataclass
class _LaneState:
    lane: ThrottleLane
    limiter: Any
    enabled: bool
    throttle_mbps: float
    idle_seconds: float
    active_count: int = 0
    is_throttled: bool = False
    restore_handle: Optional[asyncio.TimerHandle] = None


class DirectionalThrottleController:
    """Maintains completely isolated download and upload temporary throttle channels.

    Download demand caps **only** ``download_limiter`` and never modifies ``upload_limiter``;
    upload demand caps **only** ``upload_limiter`` and never modifies ``download_limiter``.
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
        self._loop = loop
        self._lock = threading.Lock()
        self._shutdown = False
        clamped_mbps = clamp_realtime_throttle_mbps(throttle_mbps)
        clamped_idle = clamp_realtime_idle_seconds(idle_seconds)
        self._lanes: dict[ThrottleLane, _LaneState] = {
            ThrottleLane.UPLOAD: _LaneState(
                lane=ThrottleLane.UPLOAD,
                limiter=upload_limiter,
                enabled=bool(enabled),
                throttle_mbps=clamped_mbps,
                idle_seconds=clamped_idle,
            ),
            ThrottleLane.DOWNLOAD: _LaneState(
                lane=ThrottleLane.DOWNLOAD,
                limiter=download_limiter,
                enabled=bool(enabled),
                throttle_mbps=clamped_mbps,
                idle_seconds=clamped_idle,
            ),
        }
        for state in self._lanes.values():
            self._sync_dynamic_flag_locked(state)

    @staticmethod
    def _sync_dynamic_flag_locked(state: _LaneState) -> None:
        setter = getattr(state.limiter, "set_dynamic_throttle_enabled", None)
        if callable(setter):
            setter(state.enabled)

    @staticmethod
    def _apply_cap_locked(state: _LaneState, cap_mbps: Optional[float]) -> None:
        setter = getattr(state.limiter, "set_temporary_cap_mbps", None)
        if callable(setter):
            setter(cap_mbps)

    @staticmethod
    def _cancel_restore_handle_locked(state: _LaneState) -> None:
        handle = state.restore_handle
        state.restore_handle = None
        if handle is not None:
            try:
                handle.cancel()
            except Exception:
                pass

    def _resolve_loop(self) -> Optional[asyncio.AbstractEventLoop]:
        if self._loop is not None and not self._loop.is_closed() and self._loop.is_running():
            return self._loop
        try:
            running = asyncio.get_running_loop()
            if not running.is_closed():
                self._loop = running
                return running
        except RuntimeError:
            pass
        return None

    def _normalize_lane(self, lane: ThrottleLane) -> Optional[_LaneState]:
        if lane == ThrottleLane.NONE:
            return None
        return self._lanes.get(lane)

    @property
    def is_throttled(self) -> bool:
        """True if either directional lane currently has a temporary cap applied."""
        with self._lock:
            return any(state.is_throttled for state in self._lanes.values())

    @property
    def active_demand_count(self) -> int:
        """Total active demands across both directional lanes."""
        with self._lock:
            return sum(state.active_count for state in self._lanes.values())

    @property
    def enabled(self) -> bool:
        with self._lock:
            return self._lanes[ThrottleLane.DOWNLOAD].enabled

    @property
    def throttle_mbps(self) -> float:
        with self._lock:
            return self._lanes[ThrottleLane.DOWNLOAD].throttle_mbps

    @property
    def idle_seconds(self) -> float:
        with self._lock:
            return self._lanes[ThrottleLane.DOWNLOAD].idle_seconds

    @idle_seconds.setter
    def idle_seconds(self, value: float) -> None:
        with self._lock:
            for state in self._lanes.values():
                state.idle_seconds = float(value)

    @property
    def _idle_seconds(self) -> float:
        """Compatibility proxy for white-box tests adjusting idle restore delay."""
        return self.idle_seconds

    @_idle_seconds.setter
    def _idle_seconds(self, value: float) -> None:
        self.idle_seconds = value

    @property
    def _restore_handle(self) -> Optional[asyncio.TimerHandle]:
        """Read-only compatibility proxy exposing the DOWNLOAD lane restore handle."""
        with self._lock:
            return self._lanes[ThrottleLane.DOWNLOAD].restore_handle

    def is_lane_throttled(self, lane: ThrottleLane) -> bool:
        with self._lock:
            state = self._normalize_lane(lane)
            return bool(state and state.is_throttled)

    def active_count(self, lane: ThrottleLane) -> int:
        with self._lock:
            state = self._normalize_lane(lane)
            return state.active_count if state else 0

    def configure(
        self,
        *,
        enabled: Optional[bool] = None,
        throttle_mbps: Optional[float] = None,
        idle_seconds: Optional[float] = None,
        lane: Optional[ThrottleLane] = None,
    ) -> None:
        """Update throttling parameters for one or both directional lanes."""
        with self._lock:
            targets = (
                [self._lanes[lane]]
                if lane in (ThrottleLane.DOWNLOAD, ThrottleLane.UPLOAD)
                else list(self._lanes.values())
            )
            for state in targets:
                if enabled is not None:
                    state.enabled = bool(enabled)
                if throttle_mbps is not None:
                    state.throttle_mbps = clamp_realtime_throttle_mbps(throttle_mbps)
                if idle_seconds is not None:
                    state.idle_seconds = clamp_realtime_idle_seconds(idle_seconds)
                self._sync_dynamic_flag_locked(state)

                if not state.enabled or self._shutdown:
                    self._cancel_restore_handle_locked(state)
                    if state.is_throttled:
                        self._apply_cap_locked(state, None)
                        state.is_throttled = False
                    continue

                if state.is_throttled:
                    self._apply_cap_locked(state, state.throttle_mbps)
                elif state.active_count > 0:
                    self._cancel_restore_handle_locked(state)
                    self._apply_cap_locked(state, state.throttle_mbps)
                    state.is_throttled = True

    def begin_demand(
        self,
        lane: ThrottleLane = ThrottleLane.DOWNLOAD,
        reason: str = "",
        *,
        cap_mbps: Optional[float] = None,
        idle_seconds: Optional[float] = None,
    ) -> Callable[[], None]:
        """Engage one directional throttle lane and return an idempotent release callback."""
        with self._lock:
            state = self._normalize_lane(lane)
            if state is None or self._shutdown:
                return lambda: None
            state.active_count += 1
            self._cancel_restore_handle_locked(state)
            if state.enabled:
                effective_cap = (
                    clamp_realtime_throttle_mbps(cap_mbps) if cap_mbps is not None else state.throttle_mbps
                )
                if not state.is_throttled:
                    self._apply_cap_locked(state, effective_cap)
                    state.is_throttled = True
                    logger.debug(
                        "Directional throttle engaged (lane=%s, cap=%.2f MB/s, reason=%s)",
                        lane.value,
                        effective_cap,
                        reason or "demand",
                    )
                elif cap_mbps is not None and effective_cap < state.throttle_mbps:
                    self._apply_cap_locked(state, effective_cap)

        released = False
        release_lock = threading.Lock()
        delay_override = clamp_realtime_idle_seconds(idle_seconds) if idle_seconds is not None else None

        def _release() -> None:
            nonlocal released
            with release_lock:
                if released:
                    return
                released = True
            with self._lock:
                if state.active_count > 0:
                    state.active_count -= 1
                if state.active_count == 0 and state.is_throttled and not self._shutdown:
                    self._schedule_restore_locked(state, delay_override=delay_override)

        return _release

    @asynccontextmanager
    async def demand(
        self,
        lane: ThrottleLane = ThrottleLane.DOWNLOAD,
        reason: str = "",
    ) -> AsyncIterator[None]:
        """Async context manager scoping a directional throttle demand."""
        release = self.begin_demand(lane=lane, reason=reason)
        try:
            yield
        finally:
            release()

    def pulse(self, reason: str = "", lane: ThrottleLane = ThrottleLane.DOWNLOAD) -> None:
        """Briefly engage a directional throttle lane and arm its idle restore timer."""
        release = self.begin_demand(lane=lane, reason=reason)
        release()

    def _schedule_restore_locked(
        self,
        state: _LaneState,
        *,
        delay_override: Optional[float] = None,
    ) -> None:
        self._cancel_restore_handle_locked(state)
        loop = self._resolve_loop()
        if loop is None:
            self._apply_cap_locked(state, None)
            state.is_throttled = False
            return

        delay = delay_override if delay_override is not None else state.idle_seconds

        def _on_timeout() -> None:
            with self._lock:
                state.restore_handle = None
                if self._shutdown or state.active_count > 0:
                    return
                if state.is_throttled:
                    self._apply_cap_locked(state, None)
                    state.is_throttled = False
                    logger.debug(
                        "Directional throttle released after %.1fs idle window (lane=%s)",
                        delay,
                        state.lane.value,
                    )

        def _arm() -> None:
            with self._lock:
                if self._shutdown or state.active_count > 0 or not state.is_throttled:
                    return
                self._cancel_restore_handle_locked(state)
                try:
                    state.restore_handle = loop.call_later(delay, _on_timeout)
                except RuntimeError:
                    self._apply_cap_locked(state, None)
                    state.is_throttled = False

        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None

        if running is loop:
            try:
                state.restore_handle = loop.call_later(delay, _on_timeout)
            except RuntimeError:
                self._apply_cap_locked(state, None)
                state.is_throttled = False
        else:
            try:
                loop.call_soon_threadsafe(_arm)
            except RuntimeError:
                self._apply_cap_locked(state, None)
                state.is_throttled = False

    def reset(self) -> None:
        """Reusable session reset (logout): clear caps/timers/counts while staying enabled."""
        with self._lock:
            for state in self._lanes.values():
                self._cancel_restore_handle_locked(state)
                state.active_count = 0
                if state.is_throttled:
                    self._apply_cap_locked(state, None)
                    state.is_throttled = False

    def shutdown(self) -> None:
        """Permanent teardown on application shutdown."""
        with self._lock:
            self._shutdown = True
            for state in self._lanes.values():
                self._cancel_restore_handle_locked(state)
                state.active_count = 0
                self._apply_cap_locked(state, None)
                state.is_throttled = False

    def get_diagnostics_snapshot(self) -> dict[str, Any]:
        """Return a zero-I/O snapshot of both directional throttle lanes."""
        with self._lock:
            return {
                "shutdown": self._shutdown,
                "lanes": {
                    lane.value: {
                        "enabled": state.enabled,
                        "is_throttled": state.is_throttled,
                        "active_count": state.active_count,
                        "throttle_mbps": state.throttle_mbps,
                        "idle_seconds": state.idle_seconds,
                    }
                    for lane, state in self._lanes.items()
                },
            }
