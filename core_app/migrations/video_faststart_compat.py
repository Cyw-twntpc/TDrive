"""Backward-compatibility faststart matching for legacy videos without files.source_hash."""

import logging
import os
from typing import Any, Callable, Mapping, Optional

from core_app.infrastructure.local_fs.mp4_faststart import (
    FASTSTART_EXTENSIONS,
    inspect_mp4_moov_layout,
    prepare_faststart_upload_file,
)

logger = logging.getLogger(__name__)

# Container-only faststart remuxing typically differs by bytes to a few KB;
# allow up to max(64 KB, 1%) to cover encoder tags and minor track-drop fallbacks.
FASTSTART_SIZE_TOLERANCE_BYTES = 64 * 1024
FASTSTART_SIZE_TOLERANCE_RATIO = 0.01


def is_faststart_size_close(local_size: int, remote_size: int) -> bool:
    """Return True when local and remote sizes are within faststart container variance."""
    if local_size <= 0 or remote_size <= 0:
        return False
    tolerance = max(FASTSTART_SIZE_TOLERANCE_BYTES, int(remote_size * FASTSTART_SIZE_TOLERANCE_RATIO))
    return abs(local_size - remote_size) <= tolerance


def _remove_temp_silently(path: str) -> None:
    """Best-effort cleanup for a temporary faststart remux file."""
    try:
        if path and os.path.exists(path):
            os.unlink(path)
    except OSError as exc:
        logger.debug("Faststart compat temp cleanup failed for %s: %s", path, exc)


def matches_legacy_faststart_file(
    local_path: str,
    remote_details: Mapping[str, Any],
    *,
    auto_faststart_enabled: bool,
    to_extended_fn: Callable[[str], str],
    local_source_hash: Optional[str] = None,
    hash_fn: Optional[Callable[[str], str]] = None,
    prepare_faststart_fn: Optional[Callable[[str], Optional[str]]] = None,
    inspect_layout_fn: Optional[Callable[[str], str]] = None,
    on_matched_source_hash: Optional[Callable[[int, str], None]] = None,
) -> bool:
    """Match an un-remuxed local MP4 against a legacy cloud video missing source_hash.

    Runs a conditional local faststart remux only when:
    - ``auto_faststart_enabled`` is True
    - ``remote_details`` lacks ``source_hash`` and has a valid ``hash`` and ``size``
    - ``local_path`` has an MP4-family extension, size within tolerance, and ``moov_after_mdat`` layout

    On a confirmed SHA-256 match, invokes ``on_matched_source_hash(file_id, local_source_hash)``
    so callers can lazily backfill ``files.source_hash`` for O(1) future checks.
    """
    if not auto_faststart_enabled:
        return False
    if remote_details.get("source_hash"):
        return False
    remote_hash = str(remote_details.get("hash") or "")
    remote_size = int(remote_details.get("size") or 0)
    if not remote_hash or remote_size <= 0:
        return False

    ext = os.path.splitext(local_path)[1].lower()
    if ext not in FASTSTART_EXTENSIONS:
        return False

    scan_path = to_extended_fn(local_path)
    try:
        local_size = os.path.getsize(scan_path)
    except OSError:
        return False
    if not is_faststart_size_close(local_size, remote_size):
        return False

    layout_fn = inspect_layout_fn or inspect_mp4_moov_layout
    if layout_fn(scan_path) != "moov_after_mdat":
        return False

    if hash_fn is None:
        from core_app.core import crypto_handler

        resolved_hash_fn: Callable[[str], str] = crypto_handler.hash_data
    else:
        resolved_hash_fn = hash_fn

    remux_fn = prepare_faststart_fn or prepare_faststart_upload_file
    tmp_path: Optional[str] = None
    try:
        tmp_path = remux_fn(scan_path)
        if not tmp_path:
            return False
        remuxed_hash = resolved_hash_fn(tmp_path)
        if not remuxed_hash or remuxed_hash != remote_hash:
            return False

        raw_file_id = remote_details.get("file_id")
        if on_matched_source_hash is not None and raw_file_id is not None:
            resolved_source_hash = local_source_hash or resolved_hash_fn(scan_path)
            if resolved_source_hash:
                try:
                    on_matched_source_hash(int(raw_file_id), resolved_source_hash)
                except Exception as exc:
                    logger.debug(
                        "Failed lazy source_hash backfill for file_id=%s: %s",
                        raw_file_id,
                        exc,
                    )
        return True
    except OSError as exc:
        logger.debug("Legacy faststart conflict check failed for %s: %s", local_path, exc)
        return False
    finally:
        if tmp_path:
            _remove_temp_silently(tmp_path)
