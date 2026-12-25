"""Shared lazy VLC loader and reusable video instance lifecycle manager."""

import logging
import os
import threading
import time
from typing import Any, Optional

from core_app.core.utils import ensure_extracted

logger = logging.getLogger(__name__)

# Localhost aiohttp proxy already buffers 8 MB chunks in RAM; keep libVLC caching low for fast start and seek.
VLC_NETWORK_CACHING_MS = 250
# Low-latency, hardware-decoding-friendly libVLC options for smooth localhost proxy playback.
VLC_VIDEO_INSTANCE_ARGS = (
    "--no-xlib",
    f"--network-caching={VLC_NETWORK_CACHING_MS}",
    "--file-caching=250",
    "--avcodec-hw=any",
    "--no-video-title-show",
    "--http-reconnect",
    "--no-sub-autodetect-file",
    "--no-metadata-network-access",
    "--no-auto-preparse",
    "--no-media-library",
    "--no-stats",
    "--quiet",
)

_vlc_load_lock = threading.Lock()
_vlc_module: Optional[Any] = None

_video_instance_lock = threading.Lock()
_shared_video_instance: Optional[Any] = None

_cleanup_threads_lock = threading.Lock()
_pending_cleanup_threads: list[threading.Thread] = []


def load_vlc_module():
    """Lazily extract bundled VLC binaries (once), configure DLL paths, and import python-vlc."""
    global _vlc_module
    if _vlc_module is not None:
        return _vlc_module
    with _vlc_load_lock:
        if _vlc_module is not None:
            return _vlc_module
        vlc_path = ensure_extracted("vlc")
        os.environ["PYTHON_VLC_MODULE_PATH"] = vlc_path
        if hasattr(os, "add_dll_directory"):
            try:
                os.add_dll_directory(vlc_path)
            except Exception as exc:
                logger.debug("Failed to register VLC DLL directory %s: %s", vlc_path, exc)
        import vlc as imported_vlc

        _vlc_module = imported_vlc
        return _vlc_module


def get_shared_video_instance(vlc_module: Optional[Any] = None):
    """Return a shared warm libVLC Instance for video playback, or build an isolated one for mocked modules."""
    global _shared_video_instance
    if vlc_module is not None and _vlc_module is not None and vlc_module is not _vlc_module:
        return vlc_module.Instance(*VLC_VIDEO_INSTANCE_ARGS)

    with _video_instance_lock:
        if _shared_video_instance is not None:
            return _shared_video_instance
        mod = vlc_module if vlc_module is not None else load_vlc_module()
        instance = mod.Instance(*VLC_VIDEO_INSTANCE_ARGS)
        # Do not cache instances constructed from an injected test mock when _vlc_module has not been loaded.
        if _vlc_module is not None and mod is _vlc_module:
            _shared_video_instance = instance
        return instance


def is_shared_video_instance(instance: Optional[Any]) -> bool:
    """Return True if instance is the process-wide shared video libVLC Instance."""
    return instance is not None and instance is _shared_video_instance


def prewarm_vlc_runtime() -> bool:
    """Preload python-vlc and initialize the shared video libVLC Instance in a background thread."""
    try:
        mod = load_vlc_module()
        get_shared_video_instance(mod)
        return True
    except Exception as exc:
        logger.warning("VLC runtime background prewarm skipped: %s", exc)
        return False


def register_video_cleanup_thread(thread: Optional[threading.Thread]) -> None:
    """Register an async VideoPlayerWidget cleanup thread so shutdown waits before releasing libVLC."""
    if thread is None:
        return
    with _cleanup_threads_lock:
        alive = [t for t in _pending_cleanup_threads if t.is_alive()]
        alive.append(thread)
        _pending_cleanup_threads[:] = alive


def wait_for_video_cleanup_threads(timeout: float = 3.0) -> None:
    """Wait up to timeout seconds for active video player cleanup threads to finish releasing handles."""
    with _cleanup_threads_lock:
        pending = [t for t in _pending_cleanup_threads if t.is_alive()]
    if not pending:
        return

    deadline = time.monotonic() + max(0.0, float(timeout))
    for thread in pending:
        remaining = max(0.0, deadline - time.monotonic())
        if remaining <= 0.0:
            break
        try:
            thread.join(timeout=remaining)
        except Exception as exc:
            logger.debug("Failed joining video cleanup thread: %s", exc)

    with _cleanup_threads_lock:
        _pending_cleanup_threads[:] = [t for t in _pending_cleanup_threads if t.is_alive()]


def release_shared_video_instance() -> None:
    """Release the shared video libVLC Instance safely after child players finish releasing."""
    global _shared_video_instance
    wait_for_video_cleanup_threads(timeout=3.0)
    with _video_instance_lock:
        instance = _shared_video_instance
        _shared_video_instance = None
    if instance is not None and hasattr(instance, "release"):
        try:
            instance.release()
        except Exception as exc:
            logger.debug("Failed to release shared video VLC instance: %s", exc)
