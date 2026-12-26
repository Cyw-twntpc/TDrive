"""Read-only Telegram Resource Browser service for listing dialogs, topics, messages, and source jumps."""

import asyncio
import copy
import datetime
import logging
import re
import time
from collections import OrderedDict
from typing import Any, Dict, List, Optional, Set
from urllib.parse import parse_qs, urlparse

from telethon import errors as telethon_errors, utils as telethon_utils
from telethon.tl.functions.messages import GetForumTopicsRequest
from telethon.tl.types import (
    InputMessagesFilterDocument,
    InputMessagesFilterMusic,
    InputMessagesFilterPhotos,
    InputMessagesFilterVideo,
    InputMessagesFilterVoice,
)

from core_app.application.ingest.telegram_history_cache import TelegramHistoryCache
from core_app.infrastructure.database.forward_db import ForwardDatabaseConnection, ForwardRepository
from core_app.infrastructure.database.main_db.database import DatabaseConnection
from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository

logger = logging.getLogger(__name__)

_TME_INTERNAL_RE = re.compile(r"^/c/(\d+)(?:/(\d+))?(?:/(\d+))?/?$")
_TME_PUBLIC_RE = re.compile(r"^/(?:s/)?([A-Za-z0-9_]{4,})(?:/(\d+))?(?:/(\d+))?/?$")


class TelegramBrowserService:
    """Provides read-only Telegram dialog, forum-topic, and media timeline queries while hiding internal channels."""

    _DIALOG_CACHE_MAX = 16
    _DIALOG_CACHE_TTL_SEC = 60.0
    _TOPIC_CACHE_MAX = 64
    _TOPIC_CACHE_TTL_SEC = 120.0
    _MSG_CACHE_MAX = 32
    _MSG_CACHE_TTL_SEC = 60.0

    def __init__(
        self,
        shared_state,
        main_db: Optional[DatabaseConnection] = None,
        forward_db: Optional[ForwardDatabaseConnection] = None,
        video_streamer=None,
        history_cache: Optional[TelegramHistoryCache] = None,
    ):
        self.shared_state = shared_state
        self.main_db = main_db if main_db is not None else DatabaseConnection()
        self.forward_db = forward_db if forward_db is not None else ForwardDatabaseConnection()
        self.forward_repo = ForwardRepository(self.forward_db)
        self.file_repo = FileRepository(self.main_db)
        self.video_streamer = video_streamer
        self.history_cache = history_cache if history_cache is not None else TelegramHistoryCache()
        self._rpc_sem = asyncio.Semaphore(4)
        self._dialog_page_cache: OrderedDict[tuple[str, str, int, int], tuple[float, Dict[str, Any]]] = OrderedDict()
        self._topic_cache: OrderedDict[tuple[int, int], tuple[float, List[Dict[str, Any]]]] = OrderedDict()
        self._message_page_cache: OrderedDict[
            tuple[int, Optional[int], str, str, int, int], tuple[float, Dict[str, Any]]
        ] = OrderedDict()

    def _current_api_id(self) -> Any:
        return getattr(self.shared_state, "api_id", None)

    @staticmethod
    def _strip_dialogs_for_cache(payload: Dict[str, Any]) -> Dict[str, Any]:
        """Strip ephemeral VideoStreamer avatar URLs before persisting dialog pages."""
        dialogs = []
        for item in payload.get("dialogs") or []:
            cloned = dict(item)
            cloned.pop("avatar_url", None)
            dialogs.append(cloned)
        return {
            "dialogs": dialogs,
            "next_offset_date": float(payload.get("next_offset_date") or 0.0),
            "has_more": bool(payload.get("has_more", False)),
        }

    def _rehydrate_dialogs_payload(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Recompute live VideoStreamer avatar URLs on dialog cache reads."""
        dialogs = []
        for item in payload.get("dialogs") or []:
            cloned = dict(item)
            did = cloned.get("id")
            cloned["avatar_url"] = (
                self.video_streamer.get_tg_avatar_url(int(did))
                if (self.video_streamer is not None and did is not None and cloned.get("has_photo"))
                else ""
            )
            dialogs.append(cloned)
        return {
            "dialogs": dialogs,
            "next_offset_date": float(payload.get("next_offset_date") or 0.0),
            "has_more": bool(payload.get("has_more", False)),
        }

    @staticmethod
    def _strip_messages_for_cache(payload: Dict[str, Any]) -> Dict[str, Any]:
        """Replace ephemeral VideoStreamer URLs with persistent boolean capability flags."""
        messages = []
        for item in payload.get("messages") or []:
            cloned = copy.deepcopy(item)
            cloned["_has_thumb"] = bool(cloned.get("thumb_url"))
            cloned["_has_preview"] = bool(cloned.get("preview_url"))
            cloned["_has_full_image"] = bool(cloned.get("full_image_url"))
            cloned["_has_sender_avatar"] = bool(cloned.get("sender_avatar_url"))
            cloned["thumb_url"] = ""
            cloned["preview_url"] = ""
            cloned["full_image_url"] = ""
            cloned["sender_avatar_url"] = ""
            messages.append(cloned)
        return {
            "messages": messages,
            "next_offset_id": int(payload.get("next_offset_id") or 0),
            "has_more": bool(payload.get("has_more", False)),
            "has_more_newer": bool(payload.get("has_more_newer", False)),
            "newer_offset_id": int(payload.get("newer_offset_id") or 0),
        }

    def _rehydrate_messages_payload(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Recompute live VideoStreamer media/avatar URLs on message cache reads."""
        messages = []
        for item in payload.get("messages") or []:
            cloned = copy.deepcopy(item)
            has_thumb = cloned.pop("_has_thumb", bool(cloned.get("thumb_url")))
            has_preview = cloned.pop("_has_preview", bool(cloned.get("preview_url")))
            has_full = cloned.pop("_has_full_image", bool(cloned.get("full_image_url")))
            has_avatar = cloned.pop("_has_sender_avatar", bool(cloned.get("sender_avatar_url")))
            chat_id = cloned.get("chat_id")
            msg_id = cloned.get("msg_id")
            sender_id = cloned.get("sender_id")
            if self.video_streamer is not None and chat_id is not None and msg_id is not None:
                c_id, m_id = int(chat_id), int(msg_id)
                cloned["thumb_url"] = self.video_streamer.get_tg_thumb_url(c_id, m_id) if has_thumb else ""
                cloned["preview_url"] = self.video_streamer.get_tg_preview_url(c_id, m_id) if has_preview else ""
                cloned["full_image_url"] = (
                    self.video_streamer.get_tg_thumb_url(c_id, m_id, full=True) if has_full else ""
                )
            else:
                cloned["thumb_url"] = ""
                cloned["preview_url"] = ""
                cloned["full_image_url"] = ""
            cloned["sender_avatar_url"] = (
                self.video_streamer.get_tg_avatar_url(int(sender_id))
                if (self.video_streamer is not None and sender_id is not None and has_avatar)
                else ""
            )
            messages.append(cloned)
        return {
            "messages": messages,
            "next_offset_id": int(payload.get("next_offset_id") or 0),
            "has_more": bool(payload.get("has_more", False)),
            "has_more_newer": bool(payload.get("has_more_newer", False)),
            "newer_offset_id": int(payload.get("newer_offset_id") or 0),
        }

    def close(self) -> None:
        """Close the persistent Telegram history cache database cleanly."""
        if getattr(self, "history_cache", None) is not None:
            try:
                self.history_cache.close()
            except Exception as exc:
                logger.warning("Failed closing Telegram history cache: %s", exc)

    @staticmethod
    def _cache_get(
        cache: "OrderedDict", key: Any, ttl_sec: float
    ) -> Optional[Dict[str, Any]]:
        """Return an unexpired LRU cache payload or evict stale/missing entries."""
        entry = cache.get(key)
        if entry is None:
            return None
        stored_at, payload = entry
        if time.monotonic() - stored_at > ttl_sec:
            cache.pop(key, None)
            return None
        cache.move_to_end(key)
        return payload

    @staticmethod
    def _cache_put(
        cache: "OrderedDict", key: Any, payload: Dict[str, Any], max_size: int
    ) -> None:
        """Store an isolated cache copy and enforce a bounded LRU size."""
        cache[key] = (time.monotonic(), copy.deepcopy(payload))
        cache.move_to_end(key)
        while len(cache) > max_size:
            cache.popitem(last=False)

    def invalidate_cache(self, chat_id: Optional[int] = None) -> None:
        """Invalidate in-memory and persistent dialog, topic, and message caches."""
        self._dialog_page_cache.clear()
        if chat_id is None:
            self._topic_cache.clear()
            self._message_page_cache.clear()
            if getattr(self, "history_cache", None) is not None:
                self.history_cache.invalidate()
            return
        target_chat_id = int(chat_id)
        for topic_key in [k for k in self._topic_cache if k[0] == target_chat_id]:
            self._topic_cache.pop(topic_key, None)
        for msg_key in [k for k in self._message_page_cache if k[0] == target_chat_id]:
            self._message_page_cache.pop(msg_key, None)
        if getattr(self, "history_cache", None) is not None:
            prefix = f"{target_chat_id}|"
            self.history_cache.invalidate(scope="dialogs")
            self.history_cache.invalidate(scope="topics", key_prefix=prefix)
            self.history_cache.invalidate(scope="messages", key_prefix=prefix)

    def get_hidden_channel_ids(self) -> Set[int]:
        """Collect TDrive internal storage, share relay, and forward vault channel IDs to hide from browsing."""
        hidden: Set[int] = set()
        if self.shared_state is not None:
            for attr in ("group_id", "relay_channel_id", "active_telegram_group_id"):
                val = getattr(self.shared_state, attr, None)
                if isinstance(val, int) and val != 0:
                    hidden.add(val)
            gmap = getattr(self.shared_state, "group_id_map", None)
            if isinstance(gmap, dict):
                for val in gmap.values():
                    if isinstance(val, int) and val != 0:
                        hidden.add(val)

        try:
            with self.main_db.locked_connection() as conn:
                cursor = conn.cursor()
                cursor.execute("SELECT telegram_group_id FROM storage_groups")
                for row in cursor.fetchall():
                    if row["telegram_group_id"]:
                        hidden.add(int(row["telegram_group_id"]))
        except Exception as exc:
            logger.debug("Failed reading storage_groups for hidden channel filter: %s", exc)

        try:
            hidden.update(self.forward_repo.get_all_channel_ids())
        except Exception as exc:
            logger.debug("Failed reading forward_channels for hidden channel filter: %s", exc)

        return hidden

    @staticmethod
    def _has_entity_photo(entity: Any) -> bool:
        """Return True when a Telethon entity carries a non-empty profile or chat photo."""
        if entity is None:
            return False
        photo = getattr(entity, "photo", None)
        if photo is None:
            return False
        return type(photo).__name__ not in ("ChatPhotoEmpty", "UserProfilePhotoEmpty")

    @staticmethod
    def _extract_sender_name(entity: Any, fallback_author: Optional[str] = None) -> str:
        """Resolve a stable display name from a Telethon entity or fallback author string."""
        if entity is not None:
            title = str(getattr(entity, "title", None) or "").strip()
            if title:
                return title
            first = str(getattr(entity, "first_name", None) or "").strip()
            last = str(getattr(entity, "last_name", None) or "").strip()
            joined = " ".join(part for part in (first, last) if part)
            if joined:
                return joined
            username = str(getattr(entity, "username", None) or "").strip()
            if username:
                return username
        return str(fallback_author or "").strip()

    @staticmethod
    def _is_sticker_message(msg: Any) -> bool:
        """Detect sticker messages via Telethon shortcut or DocumentAttributeSticker."""
        if msg is None:
            return False
        if getattr(msg, "sticker", None) is not None:
            return True
        document = getattr(msg, "document", None)
        attrs = getattr(document, "attributes", None) or ()
        for attr in attrs:
            if type(attr).__name__ == "DocumentAttributeSticker":
                return True
        return False

    @staticmethod
    def _classify_dialog(dialog: Any) -> str:
        entity = getattr(dialog, "entity", None)
        if bool(getattr(entity, "is_self", False)):
            return "saved"
        if bool(getattr(dialog, "is_channel", False)) and not bool(getattr(dialog, "is_group", False)):
            return "channel"
        if bool(getattr(dialog, "is_group", False)):
            return "group"
        return "private"

    async def list_dialogs(
        self,
        client,
        filter_type: str = "all",
        search_query: str = "",
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        """List user dialogs filtered by type/query while automatically hiding TDrive internal channels."""
        hidden_ids = await asyncio.to_thread(self.get_hidden_channel_ids)
        norm_filter = str(filter_type or "all").lower()
        norm_query = str(search_query or "").strip().lower()
        results: List[Dict[str, Any]] = []

        async with self._rpc_sem:
            iter_res = client.iter_dialogs(limit=limit)
            dialogs_iter = iter_res if hasattr(iter_res, "__aiter__") else None
            if dialogs_iter is not None:
                async for dialog in dialogs_iter:
                    item = self._dialog_to_dict(dialog, hidden_ids, norm_filter, norm_query)
                    if item is not None:
                        results.append(item)
            elif isinstance(iter_res, (list, tuple)):
                for dialog in iter_res:
                    item = self._dialog_to_dict(dialog, hidden_ids, norm_filter, norm_query)
                    if item is not None:
                        results.append(item)

        return results

    @staticmethod
    def _dialog_timestamp(dialog: Any) -> float:
        """Extract the newest timestamp available on a Telethon dialog-like object."""
        candidates = (
            getattr(dialog, "date", None),
            getattr(getattr(dialog, "message", None), "date", None),
            getattr(dialog, "last_message_date", None),
        )
        for candidate in candidates:
            if candidate is None:
                continue
            ts = candidate.timestamp() if hasattr(candidate, "timestamp") else float(candidate or 0.0)
            if ts > 0:
                return float(ts)
        return 0.0

    @classmethod
    def _oldest_dialog_timestamp(cls, raw_dialogs: List[Any]) -> float:
        """Resolve the oldest non-pinned dialog timestamp, falling back to all dialogs."""
        non_pinned = [
            cls._dialog_timestamp(dialog)
            for dialog in raw_dialogs
            if not bool(getattr(dialog, "pinned", False))
        ]
        candidates = [ts for ts in non_pinned if ts > 0]
        if not candidates:
            candidates = [ts for ts in (cls._dialog_timestamp(dialog) for dialog in raw_dialogs) if ts > 0]
        return min(candidates) if candidates else 0.0

    @staticmethod
    def _dialog_persistent_key(norm_query: str, req_limit: int, offset_ts: float) -> str:
        return f"{norm_query}|{req_limit}|{float(offset_ts or 0.0):.6f}"

    def get_cached_dialogs_page(
        self,
        filter_type: str = "all",
        search_query: str = "",
        limit: int = 25,
        offset_date: float = 0.0,
    ) -> Optional[Dict[str, Any]]:
        """Return a cached dialog page from memory or encrypted SQLite without requiring a client."""
        req_limit = max(1, min(100, int(limit or 25)))
        offset_ts = float(offset_date or 0.0)
        norm_filter = str(filter_type or "all").lower()
        norm_query = str(search_query or "").strip().lower()
        cache_key = (norm_filter, norm_query, int(offset_ts), req_limit)
        mem = self._cache_get(self._dialog_page_cache, cache_key, self._DIALOG_CACHE_TTL_SEC)
        if mem is not None:
            return {**self._rehydrate_dialogs_payload(mem), "from_cache": True, "cache_stale": False}
        if norm_filter != "all" or getattr(self, "history_cache", None) is None:
            return None
        db_key = self._dialog_persistent_key(norm_query, req_limit, offset_ts)
        hit = self.history_cache.get(self._current_api_id(), "dialogs", db_key)
        if hit is None:
            return None
        payload, age_sec = hit
        rehydrated = self._rehydrate_dialogs_payload(payload)
        self._cache_put(self._dialog_page_cache, cache_key, self._strip_dialogs_for_cache(rehydrated), self._DIALOG_CACHE_MAX)
        return {**rehydrated, "from_cache": True, "cache_stale": bool(age_sec > self._DIALOG_CACHE_TTL_SEC)}

    async def list_dialogs_page(
        self,
        client,
        filter_type: str = "all",
        search_query: str = "",
        limit: int = 25,
        offset_date: float = 0.0,
        force_refresh: bool = False,
    ) -> Dict[str, Any]:
        """List one dialog page with offset-date pagination and SWR memory/SQLite caching."""
        req_limit = max(1, min(100, int(limit or 25)))
        offset_ts = float(offset_date or 0.0)
        norm_filter = str(filter_type or "all").lower()
        norm_query = str(search_query or "").strip().lower()
        cache_key = (norm_filter, norm_query, int(offset_ts), req_limit)
        if not force_refresh:
            cached = self.get_cached_dialogs_page(
                filter_type=norm_filter,
                search_query=norm_query,
                limit=req_limit,
                offset_date=offset_ts,
            )
            if cached is not None:
                return cached
        hidden_ids = await asyncio.to_thread(self.get_hidden_channel_ids)
        raw_dialogs: List[Any] = []
        async with self._rpc_sem:
            if offset_ts > 0:
                dt = datetime.datetime.fromtimestamp(offset_ts, tz=datetime.timezone.utc)
                try:
                    iter_res = client.iter_dialogs(limit=req_limit, offset_date=dt, ignore_pinned=True)
                except TypeError:
                    iter_res = client.iter_dialogs(limit=req_limit)
            else:
                iter_res = client.iter_dialogs(limit=req_limit)
            if hasattr(iter_res, "__aiter__"):
                async for dialog in iter_res:
                    raw_dialogs.append(dialog)
            elif isinstance(iter_res, (list, tuple)):
                raw_dialogs.extend(iter_res)
        results: List[Dict[str, Any]] = []
        for dialog in raw_dialogs:
            item = self._dialog_to_dict(dialog, hidden_ids, norm_filter, norm_query)
            if item is not None:
                results.append(item)
        raw_count = len(raw_dialogs)
        oldest_ts = self._oldest_dialog_timestamp(raw_dialogs)
        next_offset_date = (
            oldest_ts
            if raw_count >= req_limit and oldest_ts > 0 and (offset_ts <= 0 or oldest_ts < offset_ts)
            else 0.0
        )
        result: Dict[str, Any] = {
            "dialogs": results,
            "next_offset_date": next_offset_date,
            "has_more": bool(next_offset_date > 0.0),
        }
        stripped = self._strip_dialogs_for_cache(result)
        self._cache_put(self._dialog_page_cache, cache_key, stripped, self._DIALOG_CACHE_MAX)
        if norm_filter == "all" and getattr(self, "history_cache", None) is not None:
            db_key = self._dialog_persistent_key(norm_query, req_limit, offset_ts)
            await asyncio.to_thread(self.history_cache.put, self._current_api_id(), "dialogs", db_key, stripped)
        return {**result, "from_cache": False, "cache_stale": False}

    def _dialog_to_dict(
        self, dialog: Any, hidden_ids: Set[int], norm_filter: str, norm_query: str
    ) -> Optional[Dict[str, Any]]:
        dialog_id = getattr(dialog, "id", None)
        if dialog_id is None:
            return None
        dialog_id = int(dialog_id)
        if dialog_id in hidden_ids:
            return None

        entity = getattr(dialog, "entity", None)
        title = str(getattr(dialog, "name", None) or getattr(dialog, "title", None) or "").strip()
        if not title and entity is not None:
            title = str(getattr(entity, "title", None) or getattr(entity, "username", None) or dialog_id)

        # Also suppress TDrive-named internal vaults/relays even before DB cache sync.
        if title.startswith("TDrive_Forward_Vault_") or title == "TDrive_Share_Relay":
            return None

        dtype = self._classify_dialog(dialog)
        if norm_filter != "all" and dtype != norm_filter:
            return None
        if norm_query and norm_query not in title.lower():
            username = str(getattr(entity, "username", "") or "").lower()
            if norm_query not in username:
                return None

        preview = self._extract_dialog_preview(dialog, dtype)
        has_photo = self._has_entity_photo(entity)
        participants_count = getattr(entity, "participants_count", None)
        if isinstance(participants_count, bool) or not isinstance(participants_count, int):
            participants_count = None
        avatar_url = (
            self.video_streamer.get_tg_avatar_url(dialog_id)
            if (self.video_streamer is not None and has_photo)
            else ""
        )
        raw_dialog = getattr(dialog, "dialog", None)
        raw_read_inbox = getattr(raw_dialog, "read_inbox_max_id", None)
        if raw_read_inbox is None:
            raw_read_inbox = getattr(dialog, "read_inbox_max_id", 0)
        try:
            read_inbox_max_id = max(0, int(raw_read_inbox or 0))
        except (TypeError, ValueError):
            read_inbox_max_id = 0

        raw_top_msg = getattr(raw_dialog, "top_message", None)
        if raw_top_msg is None:
            raw_top_msg = getattr(getattr(dialog, "message", None), "id", None)
        if raw_top_msg is None:
            raw_top_msg = getattr(dialog, "top_message_id", 0)
        try:
            top_message_id = max(0, int(raw_top_msg or 0))
        except (TypeError, ValueError):
            top_message_id = 0

        return {
            "id": dialog_id,
            "title": title,
            "type": dtype,
            "is_forum": bool(getattr(entity, "forum", False)),
            "unread_count": int(getattr(dialog, "unread_count", 0) or 0),
            "read_inbox_max_id": read_inbox_max_id,
            "top_message_id": top_message_id,
            "username": getattr(entity, "username", None),
            "noforwards": bool(getattr(entity, "noforwards", False)),
            "pinned": bool(getattr(dialog, "pinned", False)),
            "participants_count": participants_count,
            "has_photo": has_photo,
            "avatar_url": avatar_url,
            **preview,
        }

    def _extract_dialog_preview(self, dialog: Any, dtype: str) -> Dict[str, Any]:
        """Extract normalized last-message preview metadata for the dialog sidebar."""
        last_msg = getattr(dialog, "message", None)
        raw_text = ""
        if last_msg is not None:
            raw_text = getattr(last_msg, "message", None) or getattr(last_msg, "text", None) or ""
        normalized = " ".join(str(raw_text).split())[:120]
        media_type = self._classify_message_media(last_msg) if last_msg is not None else None
        media_subtype = (
            self._classify_media_subtype(last_msg, media_type) if last_msg is not None else None
        )
        date_obj = getattr(last_msg, "date", None) if last_msg is not None else None
        if not date_obj:
            date_obj = getattr(dialog, "date", None)
        ts = date_obj.timestamp() if date_obj is not None and hasattr(date_obj, "timestamp") else float(date_obj or 0.0)
        is_out = bool(getattr(last_msg, "out", False)) if last_msg is not None else False
        sender_name = ""
        if dtype == "group" and last_msg is not None and not is_out:
            fallback_author = getattr(last_msg, "sender_name", None) or getattr(last_msg, "post_author", None)
            try:
                sender_entity = getattr(last_msg, "sender", None)
            except Exception:
                sender_entity = None
            sender_name = self._extract_sender_name(sender_entity, fallback_author)
        return {
            "last_message_text": normalized,
            "last_message_media_type": media_subtype,
            "last_message_date": float(ts or 0.0),
            "last_message_out": is_out,
            "last_message_sender": sender_name,
        }

    def get_cached_forum_topics(self, chat_id: int, limit: int = 50) -> Optional[Dict[str, Any]]:
        """Return cached forum topics from memory or encrypted SQLite without requiring a client."""
        c_id, req_limit = int(chat_id), int(limit)
        mem_key = (c_id, req_limit)
        entry = self._topic_cache.get(mem_key)
        if entry is not None:
            stored_at, topics = entry
            if time.monotonic() - stored_at <= self._TOPIC_CACHE_TTL_SEC:
                self._topic_cache.move_to_end(mem_key)
                return {"topics": copy.deepcopy(topics), "from_cache": True, "cache_stale": False}
            self._topic_cache.pop(mem_key, None)
        if getattr(self, "history_cache", None) is None:
            return None
        hit = self.history_cache.get(self._current_api_id(), "topics", f"{c_id}|{req_limit}")
        if hit is None:
            return None
        payload, age_sec = hit
        topics = copy.deepcopy(payload.get("topics") or [])
        self._topic_cache[mem_key] = (time.monotonic(), copy.deepcopy(topics))
        self._topic_cache.move_to_end(mem_key)
        while len(self._topic_cache) > self._TOPIC_CACHE_MAX:
            self._topic_cache.popitem(last=False)
        return {"topics": topics, "from_cache": True, "cache_stale": bool(age_sec > self._TOPIC_CACHE_TTL_SEC)}

    async def list_forum_topics_cached(
        self, client, chat_id: int, limit: int = 50, force_refresh: bool = False
    ) -> Dict[str, Any]:
        """Fetch Forum Topics with SWR memory and encrypted SQLite caching."""
        c_id, req_limit = int(chat_id), int(limit)
        if not force_refresh:
            cached = self.get_cached_forum_topics(c_id, limit=req_limit)
            if cached is not None:
                return cached
        async with self._rpc_sem:
            res = await client(
                GetForumTopicsRequest(
                    peer=c_id,
                    offset_date=None,
                    offset_id=0,
                    offset_topic=0,
                    limit=req_limit,
                )
            )
        topics = getattr(res, "topics", []) or []
        parsed = []
        for t in topics:
            if getattr(t, "id", None) is None:
                continue
            item: Dict[str, Any] = {
                "id": int(getattr(t, "id", 0)),
                "title": str(getattr(t, "title", "") or f"Topic {getattr(t, 'id', '')}"),
                "icon_color": getattr(t, "icon_color", None),
                "closed": bool(getattr(t, "closed", False)),
            }
            if getattr(t, "unread_count", None) is not None:
                item["unread_count"] = int(getattr(t, "unread_count") or 0)
            if getattr(t, "read_inbox_max_id", None) is not None:
                item["read_inbox_max_id"] = int(getattr(t, "read_inbox_max_id") or 0)
            parsed.append(item)
        mem_key = (c_id, req_limit)
        self._topic_cache[mem_key] = (time.monotonic(), copy.deepcopy(parsed))
        self._topic_cache.move_to_end(mem_key)
        while len(self._topic_cache) > self._TOPIC_CACHE_MAX:
            self._topic_cache.popitem(last=False)
        if getattr(self, "history_cache", None) is not None:
            await asyncio.to_thread(
                self.history_cache.put,
                self._current_api_id(),
                "topics",
                f"{c_id}|{req_limit}",
                {"topics": parsed},
            )
        return {"topics": parsed, "from_cache": False, "cache_stale": False}

    async def list_forum_topics(
        self, client, chat_id: int, limit: int = 50, force_refresh: bool = False
    ) -> List[Dict[str, Any]]:
        """Fetch Forum Topics for a supergroup forum chat (list return contract preserved)."""
        res = await self.list_forum_topics_cached(
            client, chat_id, limit=limit, force_refresh=force_refresh
        )
        return list(res.get("topics") or [])

    @staticmethod
    def _is_webpage_message(msg: Any) -> bool:
        """Detect Telegram link-preview messages that wrap a WebPage in MessageMediaWebPage."""
        if msg is None:
            return False
        media = getattr(msg, "media", None)
        if type(media).__name__ == "MessageMediaWebPage" or getattr(media, "webpage", None) is not None:
            return True
        if (
            getattr(msg, "web_preview", None) is not None
            and type(media).__name__ not in ("MessageMediaPhoto", "MessageMediaDocument")
        ):
            return True
        return False

    @staticmethod
    def _classify_message_media(msg: Any) -> Optional[str]:
        if getattr(msg, "media", None) is None:
            return None
        if TelegramBrowserService._is_webpage_message(msg):
            return None
        if TelegramBrowserService._is_sticker_message(msg):
            return None
        if getattr(msg, "video", None) is not None:
            return "video"
        if getattr(msg, "audio", None) is not None or getattr(msg, "voice", None) is not None:
            return "audio"
        if getattr(msg, "photo", None) is not None:
            return "photo"
        file_obj = getattr(msg, "file", None)
        mime = str(getattr(file_obj, "mime_type", "") or "").lower()
        if mime.startswith("video/"):
            return "video"
        if mime.startswith("audio/"):
            return "audio"
        if getattr(msg, "document", None) is not None:
            return "document"
        if mime.startswith("image/"):
            return "photo"
        if file_obj is not None:
            return "document"
        return None

    @staticmethod
    def _classify_media_subtype(msg: Any, media_type: Optional[str]) -> Optional[str]:
        """Resolve the detailed rendering subtype for service, sticker, voice, poll, and webpage messages."""
        if msg is None:
            return None
        if getattr(msg, "action", None) is not None:
            return "service"
        if TelegramBrowserService._is_sticker_message(msg):
            return "sticker"
        if TelegramBrowserService._is_webpage_message(msg):
            return "webpage"
        document = getattr(msg, "document", None)
        attrs = getattr(document, "attributes", None) or ()
        for attr in attrs:
            if type(attr).__name__ == "DocumentAttributeAnimated":
                return "gif"
        if getattr(msg, "gif", None) is not None:
            return "gif"
        if getattr(msg, "voice", None) is not None:
            return "voice"
        for attr in attrs:
            if type(attr).__name__ == "DocumentAttributeAudio" and bool(getattr(attr, "voice", False)):
                return "voice"
        if media_type in ("photo", "video", "audio", "document"):
            return media_type
        media = getattr(msg, "media", None)
        media_name = type(media).__name__
        if (
            getattr(msg, "poll", None) is not None
            or getattr(media, "poll", None) is not None
            or media_name == "MessageMediaPoll"
        ):
            return "poll"
        if (
            getattr(msg, "web_preview", None) is not None
            or getattr(media, "webpage", None) is not None
            or media_name == "MessageMediaWebPage"
        ):
            return "webpage"
        return None

    @staticmethod
    def _has_visual_thumb(msg: Any, media_type: Optional[str], media_subtype: Optional[str]) -> bool:
        """Return True only when the message can supply a real renderable thumbnail via /tg_thumb/."""
        if msg is None:
            return False
        if media_subtype == "photo":
            return True
        document = getattr(msg, "document", None)
        if media_subtype in ("video", "gif"):
            if document is not None and hasattr(document, "thumbs"):
                return bool(getattr(document, "thumbs", None))
            return True
        file_obj = getattr(msg, "file", None)
        mime = str(getattr(file_obj, "mime_type", "") or "").lower()
        if media_subtype == "sticker":
            return bool(getattr(document, "thumbs", None)) or mime in (
                "image/webp",
                "image/png",
                "image/jpeg",
            )
        if media_subtype == "document":
            return bool(getattr(document, "thumbs", None))
        return False

    @staticmethod
    def _extract_audio_sticker_meta(msg: Any) -> Dict[str, str]:
        """Extract audio title/performer and sticker emoji alt text for rich rendering."""
        if msg is None:
            return {"audio_title": "", "audio_performer": "", "sticker_alt": ""}
        audio = getattr(msg, "audio", None)
        document = getattr(msg, "document", None)
        attrs = getattr(document, "attributes", None) or ()
        title = str(getattr(audio, "title", None) or "").strip()
        performer = str(getattr(audio, "performer", None) or "").strip()
        sticker_alt = str(getattr(getattr(msg, "sticker", None), "alt", None) or "").strip()
        for attr in attrs:
            name = type(attr).__name__
            if name == "DocumentAttributeAudio":
                if not title:
                    title = str(getattr(attr, "title", None) or "").strip()
                if not performer:
                    performer = str(getattr(attr, "performer", None) or "").strip()
            elif name == "DocumentAttributeSticker" and not sticker_alt:
                sticker_alt = str(getattr(attr, "alt", None) or "").strip()
        if not title:
            file_obj = getattr(msg, "file", None)
            title = str(getattr(file_obj, "title", None) or "").strip()
        return {"audio_title": title, "audio_performer": performer, "sticker_alt": sticker_alt}

    @staticmethod
    def _extract_poll_data(msg: Any) -> Optional[Dict[str, Any]]:
        """Extract poll question, flags, total voters, and answer percentages."""
        media = getattr(msg, "media", None)
        poll = getattr(media, "poll", None) if media is not None else None
        if poll is None:
            poll = getattr(msg, "poll", None)
        if poll is None:
            return None
        raw_question = getattr(poll, "question", "")
        if isinstance(raw_question, str):
            question = raw_question
        else:
            question = str(getattr(raw_question, "text", None) or raw_question or "")
        results = getattr(media, "results", None) if media is not None else None
        if results is None:
            results = getattr(msg, "results", None)
        answers = list(getattr(poll, "answers", None) or [])
        result_items = list(getattr(results, "results", None) or [])
        total_voters = getattr(results, "total_voters", None)
        if total_voters is None:
            total_voters = sum(int(getattr(item, "voters", 0) or 0) for item in result_items)
        total_voters = int(total_voters or 0)
        options: List[Dict[str, Any]] = []
        for idx, answer in enumerate(answers):
            raw_ans = getattr(answer, "text", answer)
            if isinstance(raw_ans, str):
                ans_text = raw_ans
            else:
                ans_text = str(getattr(raw_ans, "text", None) or raw_ans or "")
            voters = 0
            if idx < len(result_items):
                voters = int(getattr(result_items[idx], "voters", 0) or 0)
            percent = int(round((voters / total_voters) * 100)) if total_voters > 0 else 0
            options.append({"text": ans_text, "voters": voters, "percent": percent})
        return {
            "question": question,
            "closed": bool(getattr(poll, "closed", False)),
            "quiz": bool(getattr(poll, "quiz", False)),
            "total_voters": total_voters,
            "options": options,
        }

    @staticmethod
    def _extract_webpage_data(msg: Any) -> Optional[Dict[str, Any]]:
        """Extract link preview metadata, ignoring empty WebPage placeholders."""
        media = getattr(msg, "media", None)
        webpage = getattr(media, "webpage", None) if media is not None else None
        if webpage is None or type(webpage).__name__ == "WebPageEmpty":
            return None
        url = str(getattr(webpage, "url", None) or "").strip()
        site_name = str(getattr(webpage, "site_name", None) or "").strip()
        title = str(getattr(webpage, "title", None) or "").strip()
        description = str(getattr(webpage, "description", None) or "").strip()[:240]
        if not any((url, site_name, title, description)):
            return None
        return {"url": url, "site_name": site_name, "title": title, "description": description}

    @staticmethod
    def _extract_media_dimensions(msg: Any, file_obj: Any) -> tuple[int, int]:
        """Resolve media (width, height) from file metadata, photo sizes, doc attributes, or thumbs."""
        def _to_pos_int(val: Any) -> int:
            try:
                num = int(val or 0)
                return num if num > 0 else 0
            except (TypeError, ValueError):
                return 0

        if file_obj is not None:
            fw = _to_pos_int(getattr(file_obj, "width", 0))
            fh = _to_pos_int(getattr(file_obj, "height", 0))
            if fw > 0 and fh > 0:
                return fw, fh

        def _largest_size(items: Any) -> tuple[int, int]:
            best_w = 0
            best_h = 0
            best_area = 0
            for sz in items or ():
                sw = _to_pos_int(getattr(sz, "w", None) or getattr(sz, "width", None))
                sh = _to_pos_int(getattr(sz, "h", None) or getattr(sz, "height", None))
                area = sw * sh
                if area > best_area:
                    best_w, best_h, best_area = sw, sh, area
            return best_w, best_h

        photo = getattr(msg, "photo", None)
        if photo is not None:
            pw, ph = _largest_size(getattr(photo, "sizes", None))
            if pw > 0 and ph > 0:
                return pw, ph

        document = getattr(msg, "document", None)
        if document is not None:
            for attr in getattr(document, "attributes", None) or ():
                if type(attr).__name__ in ("DocumentAttributeImageSize", "DocumentAttributeVideo"):
                    aw = _to_pos_int(getattr(attr, "w", None))
                    ah = _to_pos_int(getattr(attr, "h", None))
                    if aw > 0 and ah > 0:
                        return aw, ah
            tw, th = _largest_size(getattr(document, "thumbs", None))
            if tw > 0 and th > 0:
                return tw, th

        return 0, 0

    @staticmethod
    def _extract_service_text(msg: Any) -> str:
        """Map Telethon service actions into concise actor-attributed or neutral labels."""
        action = getattr(msg, "action", None)
        if action is None:
            return ""
        try:
            sender_entity = getattr(msg, "sender", None)
        except Exception:
            sender_entity = None
        fallback_author = getattr(msg, "sender_name", None) or getattr(msg, "post_author", None)
        actor = TelegramBrowserService._extract_sender_name(sender_entity, fallback_author)
        name = type(action).__name__
        if name == "MessageActionChatEditTitle":
            title = getattr(action, "title", "")
            return f"{actor} changed title to {title}" if actor else f"Changed title to {title}"
        if name == "MessageActionChatJoinedByLink":
            return f"{actor} joined the group via invite link" if actor else "Joined the group"
        if name in ("MessageActionChatAddUser", "MessageActionChatJoinedByRequest"):
            return f"{actor} joined the group" if actor else "Joined the group"
        if name == "MessageActionChatDeleteUser":
            return f"{actor} left the group" if actor else "Left the group"
        if name == "MessageActionPinMessage":
            return f"{actor} pinned a message" if actor else "Pinned a message"
        if name == "MessageActionChatEditPhoto":
            return f"{actor} changed the photo" if actor else "Changed the photo"
        if name == "MessageActionChatDeletePhoto":
            return f"{actor} removed the photo" if actor else "Removed the photo"
        if name in ("MessageActionChannelCreate", "MessageActionChatCreate"):
            return f"{actor} created the chat" if actor else "Created the chat"
        if name == "MessageActionHistoryClear":
            return "Cleared history"
        return ""

    @staticmethod
    def _extract_forwarded_from(msg: Any) -> str:
        """Resolve forwarded-from display name from Telethon forward metadata."""
        fwd_from = getattr(msg, "fwd_from", None)
        if fwd_from is not None:
            for attr in ("from_name", "saved_from_name"):
                value = getattr(fwd_from, attr, None)
                if value and str(value).strip():
                    return str(value).strip()
            from_id = getattr(fwd_from, "from_id", None)
            if from_id is not None:
                for attr in ("title", "username"):
                    value = getattr(from_id, attr, None)
                    if value and str(value).strip():
                        return str(value).strip()
        forward_entity = getattr(msg, "forward", None)
        if forward_entity is not None:
            resolved = TelegramBrowserService._extract_sender_name(forward_entity)
            if resolved:
                return resolved
        return ""

    async def _resolve_reply_previews(
        self, client, chat_id: int, raw_messages: List[Any]
    ) -> Dict[int, Dict[str, Any]]:
        """Batch-resolve reply targets into compact preview dictionaries without failing list_messages."""
        target_ids: List[int] = []
        for msg in raw_messages:
            reply_to = getattr(msg, "reply_to", None)
            rid = getattr(reply_to, "reply_to_msg_id", None)
            if rid is None:
                continue
            try:
                rid_int = int(rid)
            except (TypeError, ValueError):
                continue
            if rid_int > 0 and rid_int not in target_ids:
                target_ids.append(rid_int)
        if not target_ids:
            return {}

        def _preview_dict(msg: Any) -> Optional[Dict[str, Any]]:
            if msg is None or getattr(msg, "id", None) is None:
                return None
            fallback = getattr(msg, "sender_name", None) or getattr(msg, "post_author", None)
            try:
                sender_entity = getattr(msg, "sender", None)
            except Exception:
                sender_entity = None
            sender_name = self._extract_sender_name(sender_entity, fallback)
            raw_text = getattr(msg, "message", None) or getattr(msg, "text", None) or ""
            text = " ".join(str(raw_text).split())[:120]
            media_type = self._classify_message_media(msg)
            return {
                "msg_id": int(msg.id),
                "sender_name": sender_name,
                "text": text,
                "media_subtype": self._classify_media_subtype(msg, media_type),
            }

        previews: Dict[int, Dict[str, Any]] = {}
        for msg in raw_messages:
            if msg is None or getattr(msg, "id", None) is None:
                continue
            try:
                mid = int(msg.id)
            except (TypeError, ValueError):
                continue
            if mid in target_ids and mid not in previews:
                preview = _preview_dict(msg)
                if preview is not None:
                    previews[mid] = preview

        missing_ids = sorted(rid for rid in target_ids if rid not in previews)[:25]
        if missing_ids and hasattr(client, "get_messages"):
            try:
                async with self._rpc_sem:
                    fetched = await client.get_messages(int(chat_id), ids=missing_ids)
                if fetched is None:
                    fetched_list = []
                elif isinstance(fetched, (list, tuple)):
                    fetched_list = list(fetched)
                else:
                    fetched_list = [fetched]
                for msg in fetched_list:
                    preview = _preview_dict(msg)
                    if preview is not None:
                        previews[preview["msg_id"]] = preview
            except Exception as exc:
                logger.debug("Batched reply preview lookup failed (%s): %s", chat_id, exc)
        return previews

    async def _collect_messages_from_client(
        self,
        client,
        chat_id: int,
        base_kwargs: Dict[str, Any],
        msg_filter: Any = None,
    ) -> tuple[List[Any], bool]:
        """Run Telethon iter_messages with an optional server-side filter, falling back cleanly for minimal mocks."""
        kwargs = dict(base_kwargs)
        used_server_filter = False
        if msg_filter is not None:
            kwargs["filter"] = msg_filter
            used_server_filter = True

        collected: List[Any] = []
        async with self._rpc_sem:
            try:
                iter_res = client.iter_messages(int(chat_id), **kwargs)
            except TypeError:
                if used_server_filter:
                    used_server_filter = False
                    kwargs.pop("filter", None)
                    try:
                        iter_res = client.iter_messages(int(chat_id), **kwargs)
                    except TypeError:
                        # Gracefully drop optional forward-pagination args on minimal test mocks.
                        if "reverse" not in kwargs and "min_id" not in kwargs:
                            raise
                        kwargs.pop("reverse", None)
                        kwargs.pop("min_id", None)
                        iter_res = client.iter_messages(int(chat_id), **kwargs)
                elif "reverse" in kwargs or "min_id" in kwargs:
                    kwargs.pop("reverse", None)
                    kwargs.pop("min_id", None)
                    iter_res = client.iter_messages(int(chat_id), **kwargs)
                else:
                    raise

            if hasattr(iter_res, "__aiter__"):
                async for msg in iter_res:
                    collected.append(msg)
            elif isinstance(iter_res, (list, tuple)):
                collected.extend(iter_res)
        return collected, used_server_filter

    @staticmethod
    def _message_persistent_key(
        chat_id: int,
        topic_id: Optional[int],
        norm_filter: str,
        norm_query: str,
        offset_id: int,
        req_limit: int,
    ) -> str:
        norm_topic = int(topic_id) if topic_id is not None else None
        return f"{int(chat_id)}|{norm_topic}|{norm_filter}|{norm_query}|{int(offset_id or 0)}|{req_limit}"

    def get_cached_messages(
        self,
        chat_id: int,
        topic_id: Optional[int] = None,
        media_filter: str = "all",
        search_query: str = "",
        offset_id: int = 0,
        limit: int = 40,
    ) -> Optional[Dict[str, Any]]:
        """Return a cached message page from memory or encrypted SQLite without requiring a client."""
        norm_filter = str(media_filter or "all").lower()
        norm_query = str(search_query or "").strip()
        req_limit = max(1, int(limit or 40))
        norm_topic = int(topic_id) if topic_id is not None else None
        cache_key = (int(chat_id), norm_topic, norm_filter, norm_query, int(offset_id or 0), req_limit)
        mem = self._cache_get(self._message_page_cache, cache_key, self._MSG_CACHE_TTL_SEC)
        if mem is not None:
            return {**self._rehydrate_messages_payload(mem), "from_cache": True, "cache_stale": False}
        if getattr(self, "history_cache", None) is None:
            return None
        db_key = self._message_persistent_key(chat_id, norm_topic, norm_filter, norm_query, offset_id, req_limit)
        hit = self.history_cache.get(self._current_api_id(), "messages", db_key)
        if hit is None:
            return None
        payload, age_sec = hit
        rehydrated = self._rehydrate_messages_payload(payload)
        self._cache_put(
            self._message_page_cache,
            cache_key,
            self._strip_messages_for_cache(rehydrated),
            self._MSG_CACHE_MAX,
        )
        return {**rehydrated, "from_cache": True, "cache_stale": bool(age_sec > self._MSG_CACHE_TTL_SEC)}

    async def list_messages(
        self,
        client,
        chat_id: int,
        topic_id: Optional[int] = None,
        media_filter: str = "all",
        search_query: str = "",
        offset_id: int = 0,
        limit: int = 40,
        around_msg_id: Optional[int] = None,
        force_refresh: bool = False,
        min_id: int = 0,
        unread_after_msg_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Fetch paginated messages with server-side filters, SWR cache, unread entry, and bidirectional paging."""
        norm_filter = str(media_filter or "all").lower()
        norm_query = str(search_query or "").strip()
        req_limit = max(1, int(limit or 40))
        norm_topic = int(topic_id) if topic_id is not None else None
        target_msg_id = int(around_msg_id) if around_msg_id and int(around_msg_id) > 0 else 0
        try:
            norm_min_id = max(0, int(min_id or 0))
        except (TypeError, ValueError):
            norm_min_id = 0
        try:
            unread_after = max(0, int(unread_after_msg_id or 0))
        except (TypeError, ValueError):
            unread_after = 0

        cache_key = None
        if target_msg_id == 0 and norm_min_id == 0 and unread_after == 0:
            cache_key = (int(chat_id), norm_topic, norm_filter, norm_query, int(offset_id or 0), req_limit)
            if not force_refresh:
                cached = self.get_cached_messages(
                    chat_id=chat_id,
                    topic_id=norm_topic,
                    media_filter=norm_filter,
                    search_query=norm_query,
                    offset_id=offset_id,
                    limit=req_limit,
                )
                if cached is not None:
                    return cached

        topic_kwargs: Dict[str, Any] = {}
        if topic_id is not None:
            topic_kwargs["reply_to"] = int(topic_id)
        if norm_query:
            topic_kwargs["search"] = norm_query

        single_filter_map = {
            "video": InputMessagesFilterVideo,
            "photo": InputMessagesFilterPhotos,
            "document": InputMessagesFilterDocument,
        }

        raw_messages: List[Any] = []
        has_more = False
        has_more_newer = False
        first_unread_msg_id = 0

        if unread_after > 0 and target_msg_id == 0 and norm_filter == "all" and not norm_query:
            # Split the budget into a small read-context slice plus forward unread messages.
            older_limit = min(10, max(4, req_limit // 4))
            newer_limit = max(1, req_limit - older_limit)
            older_msgs, _ = await self._collect_messages_from_client(
                client,
                chat_id,
                {**topic_kwargs, "offset_id": unread_after + 1, "limit": older_limit},
                msg_filter=None,
            )
            newer_msgs, _ = await self._collect_messages_from_client(
                client,
                chat_id,
                {**topic_kwargs, "min_id": unread_after, "reverse": True, "limit": newer_limit},
                msg_filter=None,
            )
            if not newer_msgs:
                # All unread messages were deleted or already caught up: fall back to latest page.
                raw_messages, _ = await self._collect_messages_from_client(
                    client,
                    chat_id,
                    {**topic_kwargs, "offset_id": 0, "limit": req_limit},
                    msg_filter=None,
                )
                has_more = len(raw_messages) >= req_limit
                has_more_newer = False
                first_unread_msg_id = 0
            else:
                merged_unread: Dict[int, Any] = {}
                for m in (*older_msgs, *newer_msgs):
                    mid = getattr(m, "id", None)
                    if mid is not None:
                        merged_unread[int(mid)] = m
                raw_messages = sorted(merged_unread.values(), key=lambda m: int(m.id), reverse=True)
                newer_ids = [int(m.id) for m in newer_msgs if getattr(m, "id", None) is not None]
                first_unread_msg_id = min(newer_ids) if newer_ids else 0
                has_more = len(older_msgs) >= older_limit
                has_more_newer = len(newer_msgs) >= newer_limit
        elif norm_min_id > 0 and target_msg_id == 0 and unread_after == 0:
            kwargs_newer: Dict[str, Any] = {
                **topic_kwargs,
                "limit": req_limit,
                "min_id": norm_min_id,
                "reverse": True,
            }
            if norm_filter == "audio":
                music_msgs, used_music_filter = await self._collect_messages_from_client(
                    client, chat_id, kwargs_newer, msg_filter=InputMessagesFilterMusic()
                )
                if used_music_filter:
                    voice_msgs, _ = await self._collect_messages_from_client(
                        client, chat_id, kwargs_newer, msg_filter=InputMessagesFilterVoice()
                    )
                    merged_audio: Dict[int, Any] = {}
                    for m in (*music_msgs, *voice_msgs):
                        mid = getattr(m, "id", None)
                        if mid is not None:
                            merged_audio[int(mid)] = m
                    raw_messages = sorted(merged_audio.values(), key=lambda m: int(m.id), reverse=True)[:req_limit]
                    has_more_newer = len(music_msgs) >= req_limit or len(voice_msgs) >= req_limit
                else:
                    raw_messages = sorted(
                        (m for m in music_msgs if getattr(m, "id", None) is not None),
                        key=lambda m: int(m.id),
                        reverse=True,
                    )
                    has_more_newer = len(music_msgs) >= req_limit
            elif norm_filter in single_filter_map:
                filter_cls = single_filter_map[norm_filter]
                collected, _ = await self._collect_messages_from_client(
                    client, chat_id, kwargs_newer, msg_filter=filter_cls()
                )
                raw_messages = sorted(
                    (m for m in collected if getattr(m, "id", None) is not None),
                    key=lambda m: int(m.id),
                    reverse=True,
                )
                has_more_newer = len(collected) >= req_limit
            else:
                collected, _ = await self._collect_messages_from_client(
                    client, chat_id, kwargs_newer, msg_filter=None
                )
                raw_messages = sorted(
                    (m for m in collected if getattr(m, "id", None) is not None),
                    key=lambda m: int(m.id),
                    reverse=True,
                )
                has_more_newer = len(collected) >= req_limit
            has_more = False
        else:
            # Telethon offset_id is exclusive in descending order, so target + 1 starts at target_msg_id.
            effective_offset = (target_msg_id + 1) if target_msg_id > 0 else int(offset_id or 0)
            kwargs: Dict[str, Any] = {
                **topic_kwargs,
                "limit": req_limit,
                "offset_id": effective_offset,
            }
            if norm_filter == "audio":
                music_msgs, used_music_filter = await self._collect_messages_from_client(
                    client, chat_id, kwargs, msg_filter=InputMessagesFilterMusic()
                )
                if used_music_filter:
                    voice_msgs, _used_voice_filter = await self._collect_messages_from_client(
                        client, chat_id, kwargs, msg_filter=InputMessagesFilterVoice()
                    )
                    merged: Dict[int, Any] = {}
                    for m in (*music_msgs, *voice_msgs):
                        mid = getattr(m, "id", None)
                        if mid is not None:
                            merged[int(mid)] = m
                    raw_messages = sorted(merged.values(), key=lambda m: int(m.id), reverse=True)[:req_limit]
                    has_more = len(music_msgs) >= req_limit or len(voice_msgs) >= req_limit
                else:
                    raw_messages = music_msgs
                    has_more = len(music_msgs) >= req_limit
            elif norm_filter in single_filter_map:
                filter_cls = single_filter_map[norm_filter]
                raw_messages, _used_filter = await self._collect_messages_from_client(
                    client, chat_id, kwargs, msg_filter=filter_cls()
                )
                has_more = len(raw_messages) >= req_limit
            else:
                raw_messages, _ = await self._collect_messages_from_client(client, chat_id, kwargs, msg_filter=None)
                has_more = len(raw_messages) >= req_limit

        if target_msg_id > 0 and not any(getattr(m, "id", None) == target_msg_id for m in raw_messages):
            if hasattr(client, "get_messages"):
                try:
                    async with self._rpc_sem:
                        fetched = await client.get_messages(int(chat_id), ids=target_msg_id)
                    target_msg = fetched[0] if isinstance(fetched, (list, tuple)) and fetched else fetched
                    if target_msg is not None and getattr(target_msg, "id", None) is not None:
                        raw_messages = [target_msg, *raw_messages]
                except Exception as exc:
                    logger.debug("Fallback get_messages for jump target (%s, %s) failed: %s", chat_id, target_msg_id, exc)

        reply_map = (
            await self._resolve_reply_previews(client, int(chat_id), raw_messages)
            if norm_filter == "all"
            else {}
        )

        items: List[Dict[str, Any]] = []
        valid_ids: List[int] = []
        for msg in raw_messages:
            if msg is None or getattr(msg, "id", None) is None:
                continue
            valid_ids.append(int(msg.id))
            media_type = self._classify_message_media(msg)
            if norm_filter != "all" and media_type != norm_filter:
                continue

            msg_id = int(msg.id)
            file_obj = getattr(msg, "file", None)
            media_subtype = self._classify_media_subtype(msg, media_type)
            has_thumb = self._has_visual_thumb(msg, media_type, media_subtype)
            date_val = getattr(msg, "date", None)
            ts = date_val.timestamp() if date_val is not None and hasattr(date_val, "timestamp") else float(date_val or 0.0)

            thumb_url = (
                self.video_streamer.get_tg_thumb_url(int(chat_id), msg_id)
                if (self.video_streamer is not None and has_thumb)
                else ""
            )
            preview_url = (
                self.video_streamer.get_tg_preview_url(int(chat_id), msg_id)
                if (self.video_streamer is not None and media_type in ("video", "audio"))
                else ""
            )
            full_image_url = (
                self.video_streamer.get_tg_thumb_url(int(chat_id), msg_id, full=True)
                if (self.video_streamer is not None and media_subtype == "photo")
                else ""
            )

            try:
                sender_entity = getattr(msg, "sender", None)
            except Exception:
                sender_entity = None
            sender_id = getattr(msg, "sender_id", None)
            if sender_id is None:
                from_id = getattr(msg, "from_id", None)
                sender_id = getattr(from_id, "user_id", None) or getattr(from_id, "channel_id", None)
            try:
                sender_id = int(sender_id) if sender_id is not None else None
            except (TypeError, ValueError):
                sender_id = None
            fallback_author = getattr(msg, "sender_name", None) or getattr(msg, "post_author", None)
            sender_name = self._extract_sender_name(sender_entity, fallback_author)
            sender_avatar_url = (
                self.video_streamer.get_tg_avatar_url(sender_id)
                if (
                    self.video_streamer is not None
                    and sender_id is not None
                    and self._has_entity_photo(sender_entity)
                )
                else ""
            )

            grouped_id_raw = getattr(msg, "grouped_id", None)
            grouped_id = str(grouped_id_raw) if grouped_id_raw is not None else None
            reply_to_raw = getattr(getattr(msg, "reply_to", None), "reply_to_msg_id", None)
            try:
                reply_to_msg_id = int(reply_to_raw) if reply_to_raw is not None else None
            except (TypeError, ValueError):
                reply_to_msg_id = None
            reply_preview = reply_map.get(reply_to_msg_id) if reply_to_msg_id else None
            rich_meta = self._extract_audio_sticker_meta(msg)
            media_w, media_h = self._extract_media_dimensions(msg, file_obj)

            items.append({
                "msg_id": msg_id,
                "chat_id": int(chat_id),
                "text": str(getattr(msg, "message", None) or getattr(msg, "text", None) or ""),
                "date": ts,
                "has_media": media_type is not None,
                "media_type": media_type,
                "file_name": getattr(file_obj, "name", None) or (f"{media_type}_{msg_id}" if media_type else None),
                "file_size": int(getattr(file_obj, "size", 0) or 0),
                "mime_type": getattr(file_obj, "mime_type", None),
                "duration_sec": float(getattr(file_obj, "duration", 0.0) or 0.0),
                "width": media_w,
                "height": media_h,
                "noforwards": bool(getattr(msg, "noforwards", False)),
                "thumb_url": thumb_url,
                "preview_url": preview_url,
                "media_subtype": media_subtype,
                "is_outgoing": bool(getattr(msg, "out", False)),
                "sender_id": sender_id,
                "sender_name": sender_name,
                "sender_avatar_url": sender_avatar_url,
                "grouped_id": grouped_id,
                "reply_to_msg_id": reply_to_msg_id,
                "reply_preview": reply_preview,
                "forwarded_from": self._extract_forwarded_from(msg),
                "full_image_url": full_image_url,
                "audio_title": rich_meta["audio_title"],
                "audio_performer": rich_meta["audio_performer"],
                "sticker_alt": rich_meta["sticker_alt"],
                "poll": self._extract_poll_data(msg),
                "webpage": self._extract_webpage_data(msg),
                "service_text": self._extract_service_text(msg),
            })

        next_offset_id = (
            int(raw_messages[-1].id)
            if raw_messages and getattr(raw_messages[-1], "id", None) is not None
            else (min(valid_ids) if valid_ids else 0)
        )
        newer_offset_id = max(valid_ids) if valid_ids else norm_min_id
        if target_msg_id > 0:
            has_more_newer = bool(valid_ids)
        result = {
            "messages": items,
            "next_offset_id": next_offset_id,
            "has_more": bool(has_more and next_offset_id > 0),
            "has_more_newer": bool(has_more_newer and newer_offset_id > 0),
            "newer_offset_id": int(newer_offset_id),
            "first_unread_msg_id": int(first_unread_msg_id),
        }
        if cache_key is not None:
            stripped = self._strip_messages_for_cache(result)
            self._cache_put(self._message_page_cache, cache_key, stripped, self._MSG_CACHE_MAX)
            if getattr(self, "history_cache", None) is not None:
                db_key = self._message_persistent_key(
                    chat_id, norm_topic, norm_filter, norm_query, offset_id, req_limit
                )
                await asyncio.to_thread(
                    self.history_cache.put, self._current_api_id(), "messages", db_key, stripped
                )
        return {**result, "from_cache": False, "cache_stale": False}

    @staticmethod
    def resolve_tg_link(url_or_ref: str) -> Optional[Dict[str, Any]]:
        """Parse t.me/ or tg:// links into target chat_id/username, msg_id, and optional topic_id."""
        raw = str(url_or_ref or "").strip()
        if not raw:
            return None

        parsed = urlparse(raw)
        scheme = parsed.scheme.lower()
        host = (parsed.hostname or "").lower()

        if scheme == "tg":
            qs = parse_qs(parsed.query)
            if parsed.netloc.lower() == "resolve":
                domain_vals = qs.get("domain")
                domain = domain_vals[0] if domain_vals else None
                post_vals = qs.get("post")
                post = post_vals[0] if post_vals else None
                topic_vals = qs.get("thread")
                topic = topic_vals[0] if topic_vals else None
                if domain:
                    return {
                        "chat_id": None,
                        "username": domain,
                        "msg_id": int(post) if post and post.isdigit() else None,
                        "topic_id": int(topic) if topic and topic.isdigit() else None,
                    }
            return None

        if scheme in ("http", "https") and host in ("t.me", "telegram.me", "www.t.me"):
            m_priv = _TME_INTERNAL_RE.match(parsed.path)
            if m_priv:
                internal_id = m_priv.group(1)
                first_num = m_priv.group(2)
                second_num = m_priv.group(3)
                chat_id = int(f"-100{internal_id}")
                if first_num and second_num:
                    return {"chat_id": chat_id, "username": None, "topic_id": int(first_num), "msg_id": int(second_num)}
                return {
                    "chat_id": chat_id,
                    "username": None,
                    "topic_id": None,
                    "msg_id": int(first_num) if first_num else None,
                }

            m_pub = _TME_PUBLIC_RE.match(parsed.path)
            if m_pub:
                username = m_pub.group(1)
                first_num = m_pub.group(2)
                second_num = m_pub.group(3)
                if first_num and second_num:
                    return {
                        "chat_id": None,
                        "username": username,
                        "topic_id": int(first_num),
                        "msg_id": int(second_num),
                    }
                msg_id = int(first_num) if first_num else None
                return {"chat_id": None, "username": username, "topic_id": None, "msg_id": msg_id}

        return None

    async def resolve_tg_target(self, client, url_or_ref: str) -> Optional[Dict[str, Any]]:
        """Resolve a t.me/ or tg:// link and fill chat_id for public usernames via a Telegram lookup."""
        target = self.resolve_tg_link(url_or_ref)
        if target is None or target.get("chat_id") is not None or not target.get("username"):
            return target
        try:
            async with self._rpc_sem:
                if hasattr(client, "get_peer_id"):
                    chat_id = await client.get_peer_id(target["username"])
                else:
                    entity = await client.get_entity(target["username"])
                    chat_id = telethon_utils.get_peer_id(entity)
        except (ValueError, telethon_errors.RPCError) as exc:
            logger.info("Could not resolve Telegram username %r: %s", target["username"], exc)
            return None
        return {**target, "chat_id": int(chat_id)}

    def get_original_source_for_file(self, map_id: int) -> Optional[Dict[str, Any]]:
        """Resolve a main_db file map_id to its original Telegram (src_chat_id, src_msg_id) if forwarded."""
        details = self.file_repo.get_file_details(int(map_id))
        forward_key = details.get("forward_key") if details else None
        if not forward_key:
            return None
        rec = self.forward_repo.get_media_by_key(str(forward_key))
        if not rec:
            return None
        return {
            "forward_key": str(rec["forward_key"]),
            "src_chat_id": int(rec["src_chat_id"]),
            "src_msg_id": int(rec["src_msg_id"]),
            "media_type": rec["media_type"],
            "channel_index": int(rec["channel_index"]),
        }
