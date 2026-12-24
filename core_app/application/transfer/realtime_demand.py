"""Reference-counted controller that temporarily caps background transfers during realtime UI demand."""

import asyncio
import logging
import threading
from contextlib import asynccontextmanager
from typing import AsyncIterator, Callable, Optional

from core_app.application.transfer.rate_limiter import (
    DEFAULT_REALTIME_IDLE_SECONDS,
    DEFAULT_REALTIME_THROTTLE_MBPS,
    AsyncRateLimiter,
    clamp_realtime_idle_seconds,
    clamp_realtime_throttle_mbps,
)

logger = logging.getLogger(__name__)


class RealtimeDemandController:
    """Temporarily throttles background transfers while remote previews, thumbnails, or streams are fetched."""

    def __init__(
        self,
        upload_limiter: AsyncRateLimiter,
        download_limiter: AsyncRateLimiter,
        *,
        loop: Optional[asyncio.AbstractEventLoop] = None,
        enabled: bool = True,
        throttle_mbps: float = DEFAULT_REALTIME_THROTTLE_MBPS,
        idle_seconds: float = DEFAULT_REALTIME_IDLE_SECONDS,
    ) -> None:
        self._upload_limiter = upload_limiter
        self._download_limiter = download_limiter
        self._loop = loop
        self._lock = threading.Lock()
        self._active_count = 0
        self._enabled = bool(enabled)
        self._throttle_mbps = clamp_realtime_throttle_mbps(throttle_mbps)
        self._idle_seconds = clamp_realtime_idle_seconds(idle_seconds)
        self._is_throttled = False
        self._restore_handle: Optional[asyncio.TimerHandle] = None
        self._shutdown = False
        self._sync_dynamic_flag_locked()

    @property
    def is_throttled(self) -> bool:
        with self._lock:
            return self._is_throttled

    @property
    def active_demand_count(self) -> int:
        with self._lock:
            return self._active_count

    @property
    def enabled(self) -> bool:
        with self._lock:
            return self._enabled

    @property
    def throttle_mbps(self) -> float:
        with self._lock:
            return self._throttle_mbps

    @property
    def idle_seconds(self) -> float:
        with self._lock:
            return self._idle_seconds

    def _sync_dynamic_flag_locked(self) -> None:
        self._upload_limiter.set_dynamic_throttle_enabled(self._enabled)
        self._download_limiter.set_dynamic_throttle_enabled(self._enabled)

    def _apply_cap_locked(self, cap_mbps: Optional[float]) -> None:
        self._upload_limiter.set_temporary_cap_mbps(cap_mbps)
        self._download_limiter.set_temporary_cap_mbps(cap_mbps)

    def _cancel_restore_handle_locked(self) -> None:
        handle = self._restore_handle
        self._restore_handle = None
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

    def configure(
        self,
        *,
        enabled: Optional[bool] = None,
        throttle_mbps: Optional[float] = None,
        idle_seconds: Optional[float] = None,
    ) -> None:
        """Update throttling parameters dynamically without interrupting active transfers."""
        with self._lock:
            if enabled is not None:
                self._enabled = bool(enabled)
            if throttle_mbps is not None:
                self._throttle_mbps = clamp_realtime_throttle_mbps(throttle_mbps)
            if idle_seconds is not None:
                self._idle_seconds = clamp_realtime_idle_seconds(idle_seconds)

            self._sync_dynamic_flag_locked()

            if not self._enabled or self._shutdown:
                self._cancel_restore_handle_locked()
                if self._is_throttled:
                    self._apply_cap_locked(None)
                    self._is_throttled = False
                return

            if self._is_throttled:
                self._apply_cap_locked(self._throttle_mbps)
            elif self._active_count > 0:
                self._cancel_restore_handle_locked()
                self._apply_cap_locked(self._throttle_mbps)
                self._is_throttled = True

    def begin_demand(self, reason: str = "") -> Callable[[], None]:
        """Register an active realtime demand and return an idempotent release callback."""
        with self._lock:
            if self._shutdown:
                return lambda: None
            self._active_count += 1
            self._cancel_restore_handle_locked()
            if self._enabled and not self._is_throttled:
                self._apply_cap_locked(self._throttle_mbps)
                self._is_throttled = True
                logger.debug(
                    "Realtime demand throttle engaged (cap=%.2f MB/s, reason=%s)",
                    self._throttle_mbps,
                    reason or "demand",
                )

        released = False
        release_lock = threading.Lock()

        def _release() -> None:
            nonlocal released
            with release_lock:
                if released:
                    return
                released = True
            with self._lock:
                if self._active_count > 0:
                    self._active_count -= 1
                if self._active_count == 0 and self._is_throttled and not self._shutdown:
                    self._schedule_restore_locked()

        return _release

    @asynccontextmanager
    async def demand(self, reason: str = "") -> AsyncIterator[None]:
        """Async context manager that keeps throttling engaged for the duration of a remote fetch."""
        release = self.begin_demand(reason=reason)
        try:
            yield
        finally:
            release()

    def pulse(self, reason: str = "") -> None:
        """Briefly engage throttling and reset the idle restore countdown."""
        release = self.begin_demand(reason=reason)
        release()

    def _schedule_restore_locked(self) -> None:
        self._cancel_restore_handle_locked()
        loop = self._resolve_loop()
        if loop is None:
            # No live loop available to schedule a delayed restore; restore immediately.
            self._apply_cap_locked(None)
            self._is_throttled = False
            return

        delay = self._idle_seconds

        def _arm_timer_locked() -> None:
            if self._shutdown or self._active_count > 0 or not self._is_throttled:
                return
            self._cancel_restore_handle_locked()
            try:
                self._restore_handle = loop.call_later(delay, self._on_idle_timeout)
            except RuntimeError:
                self._apply_cap_locked(None)
                self._is_throttled = False

        def _arm_timer_threadsafe() -> None:
            with self._lock:
                _arm_timer_locked()

        try:
            current_loop = asyncio.get_running_loop()
        except RuntimeError:
            current_loop = None

        if current_loop is loop:
            _arm_timer_locked()
        else:
            try:
                loop.call_soon_threadsafe(_arm_timer_threadsafe)
            except RuntimeError:
                self._apply_cap_locked(None)
                self._is_throttled = False

    def _on_idle_timeout(self) -> None:
        with self._lock:
            self._restore_handle = None
            if self._shutdown or self._active_count > 0:
                return
            if self._is_throttled:
                self._apply_cap_locked(None)
                self._is_throttled = False
                logger.debug("Realtime demand throttle released after %.1fs idle window", self._idle_seconds)

    def shutdown(self) -> None:
        """Cancel pending restore timers and immediately clear any active temporary caps."""
        with self._lock:
            self._shutdown = True
            self._cancel_restore_handle_locked()
            self._active_count = 0
            self._apply_cap_locked(None)
            self._is_throttled = False
