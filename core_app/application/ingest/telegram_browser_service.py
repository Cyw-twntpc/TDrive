"""Read-only Telegram Resource Browser service for listing dialogs, topics, messages, and source jumps."""

import asyncio
import logging
import re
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

from core_app.infrastructure.database.forward_db import ForwardDatabaseConnection, ForwardRepository
from core_app.infrastructure.database.main_db.database import DatabaseConnection
from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository

logger = logging.getLogger(__name__)

_TME_INTERNAL_RE = re.compile(r"^/c/(\d+)(?:/(\d+))?(?:/(\d+))?/?$")
_TME_PUBLIC_RE = re.compile(r"^/(?:s/)?([A-Za-z0-9_]{4,})(?:/(\d+))?(?:/(\d+))?/?$")


class TelegramBrowserService:
    """Provides read-only Telegram dialog, forum-topic, and media timeline queries while hiding internal channels."""

    def __init__(
        self,
        shared_state,
        main_db: Optional[DatabaseConnection] = None,
        forward_db: Optional[ForwardDatabaseConnection] = None,
        video_streamer=None,
    ):
        self.shared_state = shared_state
        self.main_db = main_db if main_db is not None else DatabaseConnection()
        self.forward_db = forward_db if forward_db is not None else ForwardDatabaseConnection()
        self.forward_repo = ForwardRepository(self.forward_db)
        self.file_repo = FileRepository(self.main_db)
        self.video_streamer = video_streamer
        self._rpc_sem = asyncio.Semaphore(4)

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

        return {
            "id": dialog_id,
            "title": title,
            "type": dtype,
            "is_forum": bool(getattr(entity, "forum", False)),
            "unread_count": int(getattr(dialog, "unread_count", 0) or 0),
            "username": getattr(entity, "username", None),
            "noforwards": bool(getattr(entity, "noforwards", False)),
        }

    async def list_forum_topics(self, client, chat_id: int, limit: int = 50) -> List[Dict[str, Any]]:
        """Fetch Forum Topics for a supergroup forum chat."""
        async with self._rpc_sem:
            res = await client(
                GetForumTopicsRequest(
                    peer=int(chat_id),
                    offset_date=None,
                    offset_id=0,
                    offset_topic=0,
                    limit=int(limit),
                )
            )
        topics = getattr(res, "topics", []) or []
        return [
            {
                "id": int(getattr(t, "id", 0)),
                "title": str(getattr(t, "title", "") or f"Topic {getattr(t, 'id', '')}"),
                "icon_color": getattr(t, "icon_color", None),
                "closed": bool(getattr(t, "closed", False)),
            }
            for t in topics
            if getattr(t, "id", None) is not None
        ]

    @staticmethod
    def _classify_message_media(msg: Any) -> Optional[str]:
        if getattr(msg, "media", None) is None:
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
        if mime.startswith("image/"):
            return "photo"
        if getattr(msg, "document", None) is not None or file_obj is not None:
            return "document"
        return None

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
                if not used_server_filter:
                    raise
                used_server_filter = False
                kwargs.pop("filter", None)
                iter_res = client.iter_messages(int(chat_id), **kwargs)

            if hasattr(iter_res, "__aiter__"):
                async for msg in iter_res:
                    collected.append(msg)
            elif isinstance(iter_res, (list, tuple)):
                collected.extend(iter_res)
        return collected, used_server_filter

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
    ) -> Dict[str, Any]:
        """Fetch paginated messages with server-side media filters and historical jump support."""
        norm_filter = str(media_filter or "all").lower()
        req_limit = max(1, int(limit or 40))
        target_msg_id = int(around_msg_id) if around_msg_id and int(around_msg_id) > 0 else 0
        # Telethon offset_id is exclusive in descending order, so target + 1 starts at target_msg_id.
        effective_offset = (target_msg_id + 1) if target_msg_id > 0 else int(offset_id or 0)
        kwargs: Dict[str, Any] = {
            "limit": req_limit,
            "offset_id": effective_offset,
        }
        if topic_id is not None:
            kwargs["reply_to"] = int(topic_id)
        if search_query:
            kwargs["search"] = str(search_query).strip()

        single_filter_map = {
            "video": InputMessagesFilterVideo,
            "photo": InputMessagesFilterPhotos,
            "document": InputMessagesFilterDocument,
        }

        raw_messages: List[Any] = []
        has_more = False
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

        items: List[Dict[str, Any]] = []
        valid_ids: List[int] = []
        for msg in raw_messages:
            if msg is None or getattr(msg, "id", None) is None:
                continue
            valid_ids.append(int(msg.id))
            media_type = self._classify_message_media(msg)
            if norm_filter != "all" and media_type != norm_filter:
                continue

            file_obj = getattr(msg, "file", None)
            msg_id = int(msg.id)
            date_val = getattr(msg, "date", None)
            ts = date_val.timestamp() if hasattr(date_val, "timestamp") else float(date_val or 0.0)
            thumb_url = (
                self.video_streamer.get_tg_thumb_url(int(chat_id), msg_id)
                if (self.video_streamer is not None and media_type in ("video", "photo", "document"))
                else ""
            )
            preview_url = (
                self.video_streamer.get_tg_preview_url(int(chat_id), msg_id)
                if (self.video_streamer is not None and media_type in ("video", "audio"))
                else ""
            )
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
                "width": int(getattr(file_obj, "width", 0) or 0),
                "height": int(getattr(file_obj, "height", 0) or 0),
                "noforwards": bool(getattr(msg, "noforwards", False)),
                "thumb_url": thumb_url,
                "preview_url": preview_url,
            })

        next_offset_id = (
            int(raw_messages[-1].id)
            if raw_messages and getattr(raw_messages[-1], "id", None) is not None
            else (min(valid_ids) if valid_ids else 0)
        )
        return {
            "messages": items,
            "next_offset_id": next_offset_id,
            "has_more": bool(has_more and next_offset_id > 0),
        }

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
                domain = (qs.get("domain") or [None])[0]
                post = (qs.get("post") or [None])[0]
                topic = (qs.get("thread") or [None])[0]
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
