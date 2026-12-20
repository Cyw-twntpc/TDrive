"""Sanitized diagnostics aggregation and cache maintenance helpers extracted from TDriveService."""

import logging
import os
import platform
from typing import Any, Dict

from core_app.core.app_info import APP_VERSION

logger = logging.getLogger(__name__)


def collect_system_diagnostics(service: Any) -> Dict[str, Any]:
    """Collect sanitized runtime health, storage group, bot pool, and cache metrics from TDriveService."""
    state = service._shared_state
    client = getattr(state, "client", None)
    is_connected = bool(client and hasattr(client, "is_connected") and client.is_connected())
    pool = list(getattr(state, "clients_pool", None) or [])
    bots_connected = sum(
        1 for bot in pool
        if bot and hasattr(bot, "is_connected") and bot.is_connected()
    )
    group_map = getattr(state, "group_id_map", None) or {}

    preview_bytes = 0
    if getattr(service, "_preview_cache", None) and hasattr(service._preview_cache, "get_total_size"):
        try:
            preview_bytes = int(service._preview_cache.get_total_size() or 0)
        except Exception as exc:
            logger.warning("Failed to query preview cache size: %s", exc)

    thumb_bytes = 0
    thumb_path = getattr(getattr(service, "thumb_manager", None), "db_path", None)
    if thumb_path and os.path.exists(thumb_path):
        try:
            thumb_bytes = int(os.path.getsize(thumb_path))
        except OSError as exc:
            logger.warning("Failed to stat thumbnail cache db: %s", exc)

    return {
        "success": True,
        "app_version": APP_VERSION,
        "connected": is_connected,
        "relay_ready": bool(getattr(state, "relay_channel_id", None) and getattr(state, "relay_invite_hash", None)),
        "storage_groups_count": len(group_map),
        "active_group_index": int(getattr(state, "active_group_index", 1) or 1),
        "group_msg_count": int(getattr(state, "current_group_msg_count", 0) or 0),
        "max_group_messages": int(getattr(state, "max_group_messages", 995000) or 995000),
        "worker_bots_total": len(pool),
        "worker_bots_connected": bots_connected,
        "has_pending_db_sync": bool(
            service._has_unsynced_db_changes()
            or service._has_unsynced_share_db_changes()
            or service._has_unsynced_forward_db_changes()
        ),
        "preview_cache_bytes": preview_bytes,
        "thumb_cache_bytes": thumb_bytes,
        "components": service.vendor_manager.get_all_statuses() if getattr(service, "vendor_manager", None) else {},
        "ingest_tools": (
            service.ingest_service.get_ingest_tools_status()
            if getattr(service, "ingest_service", None)
            else {}
        ),
        "platform": f"{platform.system()} {platform.release()}".strip(),
        "python_version": platform.python_version(),
    }


def clear_service_preview_cache(service: Any) -> Dict[str, Any]:
    """Purge decrypted/encrypted local preview caches on disk and in memory for TDriveService."""
    cleared = {"cleared_entries": 0, "freed_bytes": 0}
    if getattr(service, "_preview_cache", None) and hasattr(service._preview_cache, "clear_all"):
        cleared = service._preview_cache.clear_all()
    if getattr(service, "buffer", None) and hasattr(service.buffer, "clear"):
        service.buffer.clear()
    if getattr(service, "_file_service", None) and hasattr(service._file_service, "clear_memory_caches"):
        service._file_service.clear_memory_caches()
    service._invalidate_media_proxy_caches()
    return {"success": True, **cleared}
