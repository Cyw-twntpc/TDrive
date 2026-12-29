"""Atomic JSON checkpoint store for derived-data health maintenance."""

import copy
import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Optional, Sequence

from core_app.core import utils as core_utils

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1
MAX_ITEM_ISSUES = 50_000
TRANSIENT_BACKOFF_SCHEDULE = {
    1: 600.0,    # 10 minutes
    2: 3600.0,   # 1 hour
    3: 21600.0,  # 6 hours
}


class HealthStateStore:
    """Thread-safe JSON state store persisted atomically as ``health_state.json``."""

    def __init__(self, state_path: Optional[str | Path] = None):
        self._explicit_path = Path(state_path) if state_path is not None else None
        self._lock = threading.RLock()
        self._state = self._default_state()
        self.load()

    @staticmethod
    def _default_state() -> dict[str, Any]:
        """Return a clean schema-version-1 state document."""
        return {
            "schema_version": SCHEMA_VERSION,
            "verified_watermarks": {
                "thumbnail_file_id": 0,
                "video_preview_file_id": 0,
                "map_sender_file_id": 0,
            },
            "cursors": {
                "legacy_thumb_file_id": 0,
                "missing_thumb_file_id": 0,
                "video_preview_file_id": 0,
                "map_sender_file_id": 0,
                "pack_gc_msg_id": 0,
            },
            "last_run_at": {
                "l1_local_dbs": 0.0,
                "l1_pack_gc": 0.0,
                "l2_media_scan": 0.0,
            },
            "pending_pack_gc": [],
            "pending_empty_pack_deletes": [],
            "pending_deferred_msg_deletes": [],
            "item_issues": {},
        }

    @property
    def state_path(self) -> Path:
        """Resolve the explicit state path or the current user-data directory path."""
        if self._explicit_path is not None:
            return self._explicit_path
        return Path(core_utils.get_user_data_dir()) / "health_state.json"

    @staticmethod
    def _issue_key(kind: str, file_hash: Any) -> str:
        return f"{kind}:{'' if file_hash is None else file_hash}"

    def _normalize_loaded_state(self, raw: Any) -> dict[str, Any]:
        """Merge a loaded JSON document with defaults while preserving valid fields."""
        defaults = self._default_state()
        if not isinstance(raw, dict):
            return defaults
        merged = defaults
        merged["schema_version"] = SCHEMA_VERSION
        for key in ("verified_watermarks", "cursors", "last_run_at"):
            section = raw.get(key)
            if isinstance(section, dict):
                for sub_key, default_value in defaults[key].items():
                    value = section.get(sub_key, default_value)
                    if isinstance(default_value, float):
                        try:
                            merged[key][sub_key] = float(value or 0.0)
                        except (TypeError, ValueError):
                            pass
                    else:
                        try:
                            merged[key][sub_key] = int(value or 0)
                        except (TypeError, ValueError):
                            pass
        for key in ("pending_pack_gc", "pending_empty_pack_deletes", "pending_deferred_msg_deletes"):
            section = raw.get(key)
            if isinstance(section, list):
                cleaned: list[int] = []
                for item in section:
                    try:
                        value = int(item)
                    except (TypeError, ValueError):
                        continue
                    if value not in cleaned:
                        cleaned.append(value)
                merged[key] = cleaned
        issues = raw.get("item_issues")
        if isinstance(issues, dict):
            merged["item_issues"] = {
                str(key): dict(value) for key, value in issues.items() if isinstance(value, dict)
            }
        return merged

    def _quarantine_corrupt_file(self) -> Optional[str]:
        """Move the corrupt state file aside and return the backup path."""
        path = self.state_path
        timestamp = int(time.time())
        backup_path = Path(f"{path}.corrupt.{timestamp}")
        try:
            os.replace(path, backup_path)
            return str(backup_path)
        except OSError as exc:
            logger.debug("Failed to quarantine corrupt health state file %s: %s", path, exc)
            return None

    def load(self) -> dict[str, Any]:
        """Load state from disk, quarantining corrupt JSON and resetting to defaults."""
        with self._lock:
            path = self.state_path
            if not path.is_file():
                self._state = self._default_state()
                return copy.deepcopy(self._state)
            try:
                with open(path, "r", encoding="utf-8") as handle:
                    raw = json.load(handle)
                if not isinstance(raw, dict):
                    raise ValueError("health state root is not a JSON object")
                self._state = self._normalize_loaded_state(raw)
            except (OSError, ValueError, json.JSONDecodeError) as exc:
                backup_path = self._quarantine_corrupt_file()
                logger.warning("Corrupt health state file %s reset: %s", path, exc)
                try:
                    from core_app.core.logger_config import get_health_logger

                    get_health_logger().warning(
                        "event=health_state_corrupt_reset path=%s backup=%s error=%s",
                        str(path),
                        backup_path,
                        exc,
                    )
                except Exception:
                    pass
                self._state = self._default_state()
            return copy.deepcopy(self._state)

    def save_atomic(self) -> None:
        """Atomically persist the state document via a temporary file and os.replace."""
        with self._lock:
            path = self.state_path
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = Path(f"{path}.tmp")
            payload = json.dumps(self._state, ensure_ascii=False, indent=2)
            with open(tmp_path, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                try:
                    os.fsync(handle.fileno())
                except OSError:
                    pass
            os.replace(tmp_path, path)

    def reset(self) -> None:
        """Reset in-memory state to clean defaults."""
        with self._lock:
            self._state = self._default_state()

    def get_cursor(self, name: str) -> int:
        """Return an integer resume cursor by name (0 when unset)."""
        with self._lock:
            try:
                return int(self._state["cursors"].get(name, 0) or 0)
            except (TypeError, ValueError):
                return 0

    def set_cursor(self, name: str, value: int) -> None:
        """Persist an integer resume cursor in memory (call save_atomic to flush)."""
        with self._lock:
            try:
                int_value = max(0, int(value or 0))
            except (TypeError, ValueError):
                int_value = 0
            self._state["cursors"][name] = int_value

    def get_watermark(self, name: str) -> int:
        """Return a verify-once watermark file_id by name (0 when unset)."""
        with self._lock:
            try:
                return int(self._state["verified_watermarks"].get(name, 0) or 0)
            except (TypeError, ValueError):
                return 0

    def set_watermark(self, name: str, value: int) -> None:
        """Advance/set a verify-once watermark file_id in memory."""
        with self._lock:
            try:
                int_value = max(0, int(value or 0))
            except (TypeError, ValueError):
                int_value = 0
            self._state["verified_watermarks"][name] = int_value

    def get_last_run_at(self, name: str) -> float:
        """Return the last completed run timestamp for a maintenance tier key."""
        with self._lock:
            try:
                return float(self._state["last_run_at"].get(name, 0.0) or 0.0)
            except (TypeError, ValueError):
                return 0.0

    def set_last_run_at(self, name: str, timestamp: float) -> None:
        """Record the last completed run timestamp for a maintenance tier key."""
        with self._lock:
            try:
                self._state["last_run_at"][name] = float(timestamp)
            except (TypeError, ValueError):
                self._state["last_run_at"][name] = 0.0

    def is_item_skipped(self, kind: str, file_hash: Any, now: float) -> bool:
        """Return True if an item should be skipped due to non_media, quarantine, or backoff."""
        with self._lock:
            issue = self._state["item_issues"].get(self._issue_key(kind, file_hash))
            if not isinstance(issue, dict):
                return False
            status = str(issue.get("status") or "")
            if status in ("non_media", "quarantined"):
                return True
            if status == "retry_backoff":
                try:
                    return float(now) < float(issue.get("next_retry_at", 0.0) or 0.0)
                except (TypeError, ValueError):
                    return False
            return False

    def _prune_item_issues_locked(self) -> None:
        """Bound item_issues growth by dropping oldest retry_backoff entries if needed."""
        issues = self._state["item_issues"]
        if len(issues) <= MAX_ITEM_ISSUES:
            return
        candidates = [
            (float(entry.get("updated_at", 0.0) or 0.0), key)
            for key, entry in issues.items()
            if isinstance(entry, dict) and entry.get("status") == "retry_backoff"
        ]
        candidates.sort()
        excess = len(issues) - MAX_ITEM_ISSUES
        for _, key in candidates[:excess]:
            issues.pop(key, None)

    def record_transient_failure(self, kind: str, file_hash: Any, error: Any, now: float) -> None:
        """Record a transient failure and advance the exponential backoff or quarantine."""
        with self._lock:
            key = self._issue_key(kind, file_hash)
            existing = self._state["item_issues"].get(key)
            if isinstance(existing, dict) and existing.get("status") == "non_media":
                return
            attempts = 0
            if isinstance(existing, dict):
                try:
                    attempts = int(existing.get("attempts", 0) or 0)
                except (TypeError, ValueError):
                    attempts = 0
            attempts += 1
            now_value = float(now)
            if attempts >= 4:
                status = "quarantined"
                next_retry_at = 0.0
            else:
                status = "retry_backoff"
                next_retry_at = now_value + TRANSIENT_BACKOFF_SCHEDULE.get(attempts, 21600.0)
            self._state["item_issues"][key] = {
                "status": status,
                "attempts": attempts,
                "next_retry_at": next_retry_at,
                "last_error": str(error),
                "updated_at": now_value,
            }
            self._prune_item_issues_locked()

    def record_non_media(self, kind: str, file_hash: Any, reason: Any, now: float) -> None:
        """Record a terminal non-media classification keyed by kind and file_hash."""
        with self._lock:
            key = self._issue_key(kind, file_hash)
            self._state["item_issues"][key] = {
                "status": "non_media",
                "attempts": 0,
                "next_retry_at": 0.0,
                "last_error": str(reason),
                "updated_at": float(now),
            }
            self._prune_item_issues_locked()

    def clear_item_issue(self, kind: str, file_hash: Any) -> None:
        """Remove any recorded issue for the item (for example after successful repair)."""
        with self._lock:
            self._state["item_issues"].pop(self._issue_key(kind, file_hash), None)

    def enqueue_pack_gc(self, pack_msg_ids: Sequence[int] | int) -> None:
        """Append unique pack global message IDs to the pending Pack GC queue."""
        with self._lock:
            items: Sequence[Any] = (
                pack_msg_ids
                if isinstance(pack_msg_ids, (list, tuple, set, frozenset))
                else [pack_msg_ids]
            )
            queue = self._state["pending_pack_gc"]
            for raw_id in items:
                try:
                    msg_id = int(raw_id)
                except (TypeError, ValueError):
                    continue
                if msg_id <= 0:
                    continue
                if msg_id not in queue:
                    queue.append(msg_id)

    def enqueue_empty_pack_delete(self, pack_msg_ids: Sequence[int] | int) -> None:
        """Append unique empty-pack message IDs to the immediate delete queue."""
        with self._lock:
            items: Sequence[Any] = (
                pack_msg_ids
                if isinstance(pack_msg_ids, (list, tuple, set, frozenset))
                else [pack_msg_ids]
            )
            queue = self._state["pending_empty_pack_deletes"]
            for raw_id in items:
                try:
                    msg_id = int(raw_id)
                except (TypeError, ValueError):
                    continue
                if msg_id <= 0:
                    continue
                if msg_id not in queue:
                    queue.append(msg_id)

    def pop_pending_packs(self, limit: int) -> list[int]:
        """Pop up to ``limit`` pending pack IDs (empty-pack deletes before GC queue)."""
        with self._lock:
            try:
                max_items = int(limit)
            except (TypeError, ValueError):
                max_items = 0
            if max_items <= 0:
                return []
            popped: list[int] = []

            def _take(queue_name: str) -> None:
                queue = self._state[queue_name]
                while queue and len(popped) < max_items:
                    msg_id = queue.pop(0)
                    if msg_id not in popped:
                        popped.append(msg_id)
                        other_name = (
                            "pending_pack_gc"
                            if queue_name == "pending_empty_pack_deletes"
                            else "pending_empty_pack_deletes"
                        )
                        other = self._state[other_name]
                        if msg_id in other:
                            other.remove(msg_id)

            _take("pending_empty_pack_deletes")
            _take("pending_pack_gc")
            return popped

    def get_pending_pack_gc(self) -> list[int]:
        """Return a copy of queued pending Pack GC message IDs."""
        with self._lock:
            return list(self._state["pending_pack_gc"])

    def get_pending_empty_pack_deletes(self) -> list[int]:
        """Return a copy of queued immediate empty-pack deletion message IDs."""
        with self._lock:
            return list(self._state["pending_empty_pack_deletes"])

    def enqueue_deferred_msg_deletes(self, msg_ids: Sequence[int] | int) -> None:
        """Persist unique global Telegram message IDs awaiting deletion after cloud DB sync."""
        with self._lock:
            items: Sequence[Any] = (
                msg_ids if isinstance(msg_ids, (list, tuple, set, frozenset)) else [msg_ids]
            )
            queue = self._state["pending_deferred_msg_deletes"]
            for raw_id in items:
                try:
                    mid = int(raw_id)
                except (TypeError, ValueError):
                    continue
                if mid > 0 and mid not in queue:
                    queue.append(mid)

    def get_pending_deferred_msg_deletes(self) -> list[int]:
        """Return a copy of global Telegram message IDs awaiting post-sync deletion."""
        with self._lock:
            return list(self._state["pending_deferred_msg_deletes"])

    def remove_deferred_msg_deletes(self, msg_ids: Sequence[int]) -> None:
        """Remove confirmed-deleted (or retired) message IDs from the deferred delete queue."""
        to_remove = {int(mid) for mid in (msg_ids or []) if mid is not None}
        if not to_remove:
            return
        with self._lock:
            self._state["pending_deferred_msg_deletes"] = [
                mid for mid in self._state["pending_deferred_msg_deletes"] if int(mid) not in to_remove
            ]

    def get_due_retry_hashes(self, kind: str, now: float) -> set[str]:
        """Return file_hash values for items of ``kind`` whose retry_backoff has elapsed."""
        prefix = f"{kind}:"
        due: set[str] = set()
        now_val = float(now)
        with self._lock:
            for key, entry in self._state["item_issues"].items():
                if not key.startswith(prefix) or not isinstance(entry, dict):
                    continue
                if entry.get("status") != "retry_backoff":
                    continue
                try:
                    if now_val >= float(entry.get("next_retry_at", 0.0) or 0.0):
                        file_hash = key[len(prefix):]
                        if file_hash:
                            due.add(file_hash)
                except (TypeError, ValueError):
                    continue
        return due

    def prune_orphan_issues(self, live_hashes: set[str]) -> int:
        """Remove item_issues entries (including non_media/quarantined) no longer in live_hashes."""
        if not live_hashes:
            return 0
        removed = 0
        with self._lock:
            issues = self._state["item_issues"]
            orphan_keys = []
            for key in issues:
                if ":" not in key:
                    continue
                _, file_hash = key.split(":", 1)
                if not file_hash or file_hash not in live_hashes:
                    orphan_keys.append(key)
            for key in orphan_keys:
                issues.pop(key, None)
                removed += 1
        return removed
