"""Sanitized diagnostics aggregation, session log reader, and cache maintenance helpers."""

from collections import deque
import json
import logging
import os
import platform
import re
from typing import Any, Dict

from core_app.core.app_info import APP_VERSION
from core_app.core.errors import ErrorCode
from core_app.core.logger_config import get_active_log_path

logger = logging.getLogger(__name__)

_VALID_LOG_LEVELS = ("ALL", "DEBUG", "INFO", "WARNING", "ERROR")
_TOKEN_RE = re.compile(r"([?&]token=)[^&\s\"'<>]+", re.IGNORECASE)
_URL_CREDS_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)([^/\s:@]+):([^/\s@]+)@")
_AUTH_HEADER_RE = re.compile(r"(Authorization\s*[:=]\s*(?:Bearer|Basic)\s+)[^\s\"']+", re.IGNORECASE)


def _sanitize_log_text(text: str) -> str:
    """Mask stream tokens, URL credentials, and Authorization headers before UI/clipboard exposure."""
    raw = str(text or "")
    if not raw:
        return ""
    masked = _TOKEN_RE.sub(r"\1***", raw)
    masked = _URL_CREDS_RE.sub(r"\1***:***@", masked)
    masked = _AUTH_HEADER_RE.sub(r"\1***", masked)
    return masked


def _parse_log_line(raw_line: str) -> Dict[str, str]:
    """Parse one JSONL log line into a normalized dict, falling back cleanly for raw lines."""
    stripped = raw_line.rstrip("\r\n")
    try:
        obj = json.loads(stripped)
        if not isinstance(obj, dict):
            raise ValueError("Log line JSON is not an object")
        level_val = str(obj.get("level") or "INFO").upper()
        return {
            "timestamp": str(obj.get("timestamp") or ""),
            "level": level_val,
            "name": str(obj.get("name") or ""),
            "message": _sanitize_log_text(str(obj.get("message") or "")),
            "exception": _sanitize_log_text(str(obj.get("exception") or "")),
        }
    except (ValueError, json.JSONDecodeError):
        return {
            "timestamp": "",
            "level": "INFO",
            "name": "raw",
            "message": _sanitize_log_text(stripped),
            "exception": "",
        }


def read_session_logs(level: str = "ALL", limit: int = 500) -> Dict[str, Any]:
    """Read and filter entries from the active session JSONL debug log file only."""
    norm_level = str(level or "ALL").strip().upper()
    if norm_level not in _VALID_LOG_LEVELS:
        norm_level = "ALL"
    try:
        req_limit = max(1, min(2000, int(limit or 500)))
    except (TypeError, ValueError):
        req_limit = 500

    level_counts = {lvl: 0 for lvl in _VALID_LOG_LEVELS}
    log_path = get_active_log_path()
    if not log_path or not os.path.isfile(log_path):
        return {
            "success": True,
            "file_name": "",
            "level": norm_level,
            "total_lines": 0,
            "matched_count": 0,
            "truncated": False,
            "level_counts": level_counts,
            "entries": [],
        }

    total_lines = 0
    matched_count = 0
    entries_buf: deque[Dict[str, str]] = deque(maxlen=req_limit)

    try:
        with open(log_path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if not line.strip():
                    continue
                entry = _parse_log_line(line)
                total_lines += 1
                level_counts["ALL"] += 1
                bucket = "ERROR" if entry["level"] == "CRITICAL" else entry["level"]
                if bucket in level_counts:
                    level_counts[bucket] += 1
                if norm_level == "ALL" or bucket == norm_level:
                    matched_count += 1
                    entries_buf.append(entry)
    except OSError as exc:
        logger.warning("Failed reading active session log %s: %s", os.path.basename(log_path), exc)
        return {
            "success": False,
            "error_code": ErrorCode.INTERNAL_ERROR,
            "entries": [],
        }

    return {
        "success": True,
        "file_name": os.path.basename(log_path),
        "level": norm_level,
        "total_lines": total_lines,
        "matched_count": matched_count,
        "truncated": matched_count > req_limit,
        "level_counts": level_counts,
        "entries": list(entries_buf),
    }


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

    tg_cache_bytes = 0
    tg_browser = getattr(getattr(service, "ingest_service", None), "tg_browser_service", None)
    tg_history_cache = getattr(tg_browser, "history_cache", None) if tg_browser is not None else None
    if tg_history_cache is not None and hasattr(tg_history_cache, "get_total_size"):
        try:
            tg_cache_bytes = int(tg_history_cache.get_total_size() or 0)
        except Exception as exc:
            logger.warning("Failed to query Telegram history cache size: %s", exc)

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
        "tg_history_cache_bytes": tg_cache_bytes,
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
    """Purge decrypted/encrypted local preview and Telegram history caches on disk and in memory."""
    cleared = {"cleared_entries": 0, "freed_bytes": 0}
    if getattr(service, "_preview_cache", None) and hasattr(service._preview_cache, "clear_all"):
        cleared = service._preview_cache.clear_all()
    if getattr(service, "buffer", None) and hasattr(service.buffer, "clear"):
        service.buffer.clear()
    if getattr(service, "_file_service", None) and hasattr(service._file_service, "clear_memory_caches"):
        service._file_service.clear_memory_caches()

    tg_browser = getattr(getattr(service, "ingest_service", None), "tg_browser_service", None)
    if tg_browser is not None:
        if hasattr(tg_browser, "invalidate_cache"):
            try:
                tg_browser.invalidate_cache()
            except Exception as exc:
                logger.warning("Failed invalidating Telegram browser cache: %s", exc)
        tg_history_cache = getattr(tg_browser, "history_cache", None)
        if tg_history_cache is not None and hasattr(tg_history_cache, "clear_all"):
            try:
                tg_cleared = tg_history_cache.clear_all() or {}
                cleared = {
                    "cleared_entries": int(cleared.get("cleared_entries", 0))
                    + int(tg_cleared.get("cleared_entries", 0)),
                    "freed_bytes": int(cleared.get("freed_bytes", 0))
                    + int(tg_cleared.get("freed_bytes", 0)),
                }
            except Exception as exc:
                logger.warning("Failed clearing Telegram history cache: %s", exc)

    service._invalidate_media_proxy_caches()
    return {"success": True, **cleared}
