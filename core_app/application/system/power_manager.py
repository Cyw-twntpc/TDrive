"""OS sleep inhibition helper using Windows SetThreadExecutionState during active transfers."""

import ctypes
import logging
import sys
import threading

logger = logging.getLogger(__name__)

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001


def _set_thread_execution_state(flags: int) -> bool:
    """Invoke Windows SetThreadExecutionState to prevent or allow automatic system sleep."""
    if sys.platform != "win32":
        return True
    try:
        kernel32 = getattr(ctypes, "windll", None)
        kernel32 = getattr(kernel32, "kernel32", None) if kernel32 is not None else None
        if kernel32 is None:
            return False
        res = kernel32.SetThreadExecutionState(ctypes.c_uint(flags))
        if res == 0:
            logger.warning("SetThreadExecutionState(0x%08X) returned 0.", flags)
            return False
        return True
    except Exception as exc:
        logger.warning("Failed calling SetThreadExecutionState(0x%08X): %s", flags, exc)
        return False


class SleepInhibitor:
    """Thread-safe state machine preventing OS system sleep only while enabled and active."""

    def __init__(self, enabled: bool = True):
        self._lock = threading.RLock()
        self._enabled = bool(enabled)
        self._inhibited = False

    @property
    def enabled(self) -> bool:
        """Return whether sleep prevention is enabled by user preference."""
        with self._lock:
            return self._enabled

    @property
    def is_inhibited(self) -> bool:
        """Return True if OS sleep inhibition is currently asserted."""
        with self._lock:
            return self._inhibited

    def update(self, is_active: bool) -> bool:
        """Apply or release system sleep prevention based on enabled state and transfer activity."""
        with self._lock:
            desired = bool(self._enabled and is_active)
            if desired == self._inhibited:
                return self._inhibited

            flags = (ES_CONTINUOUS | ES_SYSTEM_REQUIRED) if desired else ES_CONTINUOUS
            if _set_thread_execution_state(flags):
                self._inhibited = desired
                logger.debug("System sleep inhibition %s.", "enabled" if desired else "released")
            return self._inhibited

    def set_enabled(self, enabled: bool, is_active: bool = False) -> bool:
        """Update enabled preference and immediately synchronize OS execution state."""
        with self._lock:
            self._enabled = bool(enabled)
            return self.update(is_active)

    def release(self) -> bool:
        """Unconditionally clear any active OS sleep inhibition (safe on shutdown)."""
        with self._lock:
            if not self._inhibited:
                return False
            if _set_thread_execution_state(ES_CONTINUOUS):
                self._inhibited = False
                logger.debug("System sleep inhibition released.")
            return self._inhibited
