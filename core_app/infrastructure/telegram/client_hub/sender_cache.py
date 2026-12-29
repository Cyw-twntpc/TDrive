"""Global bounded LRU cache mapping Telegram messages to their uploader sender metadata."""

from __future__ import annotations

from collections import OrderedDict
import threading
from typing import Any, Optional


def _extract_positive_int(value: Any) -> Optional[int]:
    """Return value if it is a positive integer (excluding bool), else None."""
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def extract_msg_sender(msg: Any) -> tuple[Optional[int], bool]:
    """Extract ``(sender_id, is_bot_sender)`` from a Telethon Message-like object."""
    if msg is None:
        return None, False
    sender_id = _extract_positive_int(getattr(msg, "sender_id", None))
    if sender_id is None:
        sender_id = _extract_positive_int(getattr(getattr(msg, "from_id", None), "user_id", None))
    is_bot_sender = getattr(getattr(msg, "sender", None), "bot", None) is True
    return sender_id, is_bot_sender


class SenderMetadataCache:
    """Thread-safe LRU cache keyed by ``(group_id, raw_msg_id)`` -> ``(sender_id, is_bot)``."""

    def __init__(self, max_size: int = 4096) -> None:
        self._max_size = max(1, int(max_size))
        self._lock = threading.Lock()
        self._entries: OrderedDict[tuple[int, int], tuple[Optional[int], bool]] = OrderedDict()
        self._hits = 0
        self._misses = 0

    def get(self, group_id: int, raw_msg_id: int) -> Optional[tuple[Optional[int], bool]]:
        """Return cached ``(sender_id, is_bot_sender)`` or None on miss."""
        if (
            isinstance(group_id, bool)
            or isinstance(raw_msg_id, bool)
            or not isinstance(group_id, int)
            or not isinstance(raw_msg_id, int)
            or raw_msg_id <= 0
        ):
            return None
        key = (group_id, raw_msg_id)
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                self._misses += 1
                return None
            self._entries.move_to_end(key)
            self._hits += 1
            return entry

    def put(
        self,
        group_id: int,
        raw_msg_id: int,
        sender_id: Optional[int],
        *,
        is_bot_sender: bool = False,
    ) -> None:
        """Insert or update sender metadata for a Telegram message coordinate."""
        if (
            isinstance(group_id, bool)
            or isinstance(raw_msg_id, bool)
            or not isinstance(group_id, int)
            or not isinstance(raw_msg_id, int)
            or raw_msg_id <= 0
        ):
            return
        clean_sender = _extract_positive_int(sender_id)
        key = (group_id, raw_msg_id)
        with self._lock:
            self._entries[key] = (clean_sender, bool(is_bot_sender))
            self._entries.move_to_end(key)
            while len(self._entries) > self._max_size:
                self._entries.popitem(last=False)

    def put_from_message(self, group_id: int, msg: Any) -> Optional[tuple[Optional[int], bool]]:
        """Extract sender metadata from a Message object and cache it when valid."""
        if msg is None:
            return None
        raw_msg_id = _extract_positive_int(getattr(msg, "id", None))
        if raw_msg_id is None:
            return None
        sender_id, is_bot = extract_msg_sender(msg)
        self.put(group_id, raw_msg_id, sender_id, is_bot_sender=is_bot)
        return sender_id, is_bot

    def clear(self) -> None:
        """Remove all cached entries and reset hit/miss counters."""
        with self._lock:
            self._entries.clear()
            self._hits = 0
            self._misses = 0

    def stats(self) -> dict[str, int]:
        """Return a zero-I/O snapshot of cache size and lookup counters."""
        with self._lock:
            return {
                "size": len(self._entries),
                "max_size": self._max_size,
                "hits": self._hits,
                "misses": self._misses,
            }
