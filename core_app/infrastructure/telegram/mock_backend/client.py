"""Telethon-compatible simulated TelegramClient backed by MockTelegramStore."""

from __future__ import annotations

import asyncio
import inspect
import logging
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

from telethon.errors import FloodWaitError, InviteHashInvalidError

from core_app.core.test_mode.config import TestModeConfig
from core_app.infrastructure.telegram.mock_backend.models import (
    ChatInviteAlready,
    MockChannel,
    MockDialog,
    MockExportedInvites,
    MockForumTopic,
    MockForumTopicsResult,
    MockInvite,
    MockMessage,
    MockMessagesResult,
    MockQrLogin,
    MockSentCode,
    MockSession,
    MockUpdatesChats,
    MockUser,
    extract_upload_payload,
)
from core_app.infrastructure.telegram.mock_backend.store import MockTelegramStore

logger = logging.getLogger(__name__)

_FILTER_NAME_TO_MEDIA = {
    "InputMessagesFilterPhotos": "photo",
    "InputMessagesFilterVideo": "video",
    "InputMessagesFilterDocument": "document",
    "InputMessagesFilterMusic": "music",
    "InputMessagesFilterVoice": "voice",
}


class MockTelegramClient:
    """Drop-in async client simulating Telegram MTProto RPCs against ``MockTelegramStore``."""

    def __init__(
        self,
        store: MockTelegramStore,
        config: TestModeConfig,
        *,
        is_bot: bool = False,
        worker_id: Optional[int] = None,
        worker_name: Optional[str] = None,
        bot_token: Optional[str] = None,
    ):
        self.store = store
        self.config = config
        self.is_bot = bool(is_bot)
        self.session = MockSession(
            f"tdrive_test_bot_{worker_id}" if is_bot and worker_id else "tdrive_test_mode_main_session"
        )
        self._self_id = int(worker_id) if is_bot and worker_id else int(config.account.user_id)
        self._connected = True
        self._authorized = True
        self._transfer_chunk_counter = 0
        self.bot_token = bot_token
        if is_bot:
            self.tdrive_worker_name = worker_name or f"mock_worker_{worker_id}"
            self.tdrive_worker_id = int(worker_id or 0)

    # --- Connection & Auth ---

    async def connect(self) -> bool:
        self._connected = True
        return True

    async def disconnect(self) -> bool:
        self._connected = False
        return True

    def is_connected(self) -> bool:
        return bool(self._connected)

    async def is_user_authorized(self) -> bool:
        return bool(self._authorized)

    async def start(self, bot_token: Optional[str] = None) -> "MockTelegramClient":
        if bot_token:
            self.bot_token = bot_token
        self._connected = True
        self._authorized = True
        return self

    async def log_out(self) -> bool:
        self._authorized = False
        self._connected = False
        return True

    async def send_code_request(self, _phone: str) -> MockSentCode:
        return MockSentCode()

    async def sign_in(self, *args: Any, **kwargs: Any) -> MockUser:
        del args, kwargs
        self._authorized = True
        self._connected = True
        return await self.get_me()

    async def qr_login(self) -> MockQrLogin:
        return MockQrLogin()

    # --- Identity ---

    async def get_me(self) -> MockUser:
        if self.is_bot:
            return MockUser(
                id=self._self_id,
                first_name=getattr(self, "tdrive_worker_name", "MockWorker"),
                last_name="",
                username=getattr(self, "tdrive_worker_name", "mock_worker"),
                phone=None,
                bot=True,
                is_self=True,
            )
        acc = self.config.account
        return MockUser(
            id=acc.user_id,
            first_name=acc.first_name,
            last_name=acc.last_name,
            username=acc.username,
            phone=acc.phone,
            bot=False,
            is_self=True,
        )

    def _row_to_entity(self, row: dict[str, Any]) -> MockChannel | MockUser:
        if row.get("is_self"):
            acc = self.config.account
            return MockUser(
                id=int(row["chat_id"]),
                first_name=acc.first_name,
                last_name=acc.last_name,
                username=acc.username,
                phone=acc.phone,
                bot=False,
                is_self=True,
                photo=self.store.avatar_marker(row),
            )
        return MockChannel(
            id=int(row["chat_id"]),
            title=str(row["title"]),
            username=row.get("username"),
            megagroup=bool(row.get("is_group")),
            broadcast=bool(row.get("broadcast")),
            creator=bool(row.get("creator")),
            forum=bool(row.get("forum")),
            noforwards=bool(row.get("noforwards")),
            ttl_period=int(row.get("ttl_period") or 0),
            photo=self.store.avatar_marker(row),
        )

    def _row_to_message(self, row: dict[str, Any], chat_row: Optional[dict[str, Any]] = None) -> MockMessage:
        sender_id = int(row["sender_id"])
        sender_is_bot = bool(row.get("sender_is_bot"))
        sender_username: Optional[str]
        if sender_is_bot:
            sender_name = f"Worker {sender_id}"
            sender_username = f"worker_{sender_id}"
        elif sender_id == self.config.account.user_id:
            sender_name = self.config.account.first_name
            sender_username = self.config.account.username
        else:
            sender_name = str((chat_row or {}).get("title") or f"User {sender_id}")
            sender_username = (chat_row or {}).get("username")
        chat_entity = self._row_to_entity(chat_row) if chat_row else None
        return MockMessage(
            client=self,
            chat_id=int(row["chat_id"]),
            msg_id=int(row["msg_id"]),
            sender_id=sender_id,
            sender_is_bot=sender_is_bot,
            sender_name=sender_name,
            sender_username=sender_username,
            date_ts=float(row.get("date_ts") or 0.0),
            text=str(row.get("text") or ""),
            media_type=row.get("media_type"),
            file_name=row.get("file_name"),
            mime_type=row.get("mime_type"),
            file_size=int(row.get("file_size") or 0),
            duration_sec=float(row.get("duration_sec") or 0.0),
            width=int(row.get("width") or 0),
            height=int(row.get("height") or 0),
            doc_id=row.get("doc_id"),
            blob_name=row.get("blob_name"),
            thumb_blob_name=row.get("thumb_blob_name"),
            reply_to_msg_id=row.get("reply_to_msg_id"),
            topic_id=row.get("topic_id"),
            noforwards=bool(row.get("noforwards")) or bool((chat_row or {}).get("noforwards")),
            chat=chat_entity,
        )

    def _resolve_chat_id(self, entity: Any) -> Optional[int]:
        if entity is None:
            return None
        if isinstance(entity, int) and not isinstance(entity, bool):
            return int(entity)
        if hasattr(entity, "id") and isinstance(entity.id, int):
            return int(entity.id)
        if isinstance(entity, str):
            row = self.store.get_chat(entity)
            return int(row["chat_id"]) if row else None
        return None

    # --- Transfer Timing & Fault Injection ---

    async def _maybe_inject_flood_wait(self) -> None:
        every_n = int(self.config.network.simulate_flood_wait_every_n_chunks or 0)
        if every_n <= 0:
            return
        self._transfer_chunk_counter += 1
        if self._transfer_chunk_counter % every_n == 0:
            raise FloodWaitError(request=None, capture=int(self.config.network.simulate_flood_wait_seconds))

    async def _simulate_transfer(
        self,
        total_bytes: int,
        speed_mb_per_sec: float,
        progress_callback: Optional[Callable] = None,
    ) -> None:
        """Apply configured RPC latency, optional throughput throttling, and progress callbacks."""
        latency_ms = int(self.config.transfer.rpc_latency_ms or 0)
        if latency_ms > 0:
            await asyncio.sleep(latency_ms / 1000.0)
        if total_bytes <= 0:
            return

        await self._maybe_inject_flood_wait()
        if progress_callback is None and speed_mb_per_sec <= 0:
            return

        step_bytes = max(64 * 1024, int(self.config.transfer.progress_chunk_kb) * 1024)
        bytes_per_sec = float(speed_mb_per_sec) * 1024.0 * 1024.0 if speed_mb_per_sec > 0 else 0.0
        sent = 0
        while sent < total_bytes:
            chunk = min(step_bytes, total_bytes - sent)
            if bytes_per_sec > 0:
                await asyncio.sleep(chunk / bytes_per_sec)
            sent += chunk
            if progress_callback is not None:
                res = progress_callback(sent, total_bytes)
                if inspect.isawaitable(res):
                    await res

    # --- Dialogs & Entities ---

    async def get_entity(self, ref: Any) -> MockChannel | MockUser:
        if isinstance(ref, (MockChannel, MockUser)):
            return ref
        if ref == "me":
            return await self.get_me()
        row = self.store.get_chat(ref)
        if row is not None:
            return self._row_to_entity(row)
        if isinstance(ref, str) and ref.lstrip("@").lower().endswith("bot"):
            return MockUser(id=7999999999, first_name=ref.lstrip("@"), username=ref.lstrip("@"), bot=True, is_self=False)
        raise ValueError(f"Mock entity not found: {ref!r}")

    async def get_input_entity(self, ref: Any) -> MockChannel | MockUser:
        return await self.get_entity(ref)

    async def get_peer_id(self, ref: Any) -> int:
        entity = await self.get_entity(ref)
        return int(entity.id)

    async def get_dialogs(self, limit: Optional[int] = None) -> list[MockDialog]:
        rows = self.store.list_chats(limit=limit)
        dialogs: list[MockDialog] = []
        for row in rows:
            entity = self._row_to_entity(row)
            last_row = self.store.get_last_message_row(int(row["chat_id"]))
            last_msg = self._row_to_message(last_row, row) if last_row else None
            dt = last_msg.date if last_msg else MockMessage(
                client=None,
                chat_id=0,
                msg_id=0,
                sender_id=0,
                sender_is_bot=False,
                sender_name="",
                sender_username=None,
                date_ts=float(row.get("updated_at") or 0.0),
            ).date
            dialogs.append(
                MockDialog(
                    id=int(row["chat_id"]),
                    name=str(row["title"]),
                    entity=entity,
                    is_group=bool(row.get("is_group")),
                    is_channel=bool(row.get("is_channel")),
                    is_user=bool(row.get("is_self")),
                    date=dt,
                    pinned=bool(row.get("pinned")),
                    unread_count=0,
                    message=last_msg,
                )
            )
        return dialogs

    async def iter_dialogs(
        self,
        limit: Optional[int] = None,
        offset_date: Any = None,
        ignore_pinned: bool = False,
    ):
        del ignore_pinned
        offset_ts = offset_date.timestamp() if hasattr(offset_date, "timestamp") else None
        rows = self.store.list_chats(limit=limit, offset_date=offset_ts)
        for row in rows:
            entity = self._row_to_entity(row)
            last_row = self.store.get_last_message_row(int(row["chat_id"]))
            last_msg = self._row_to_message(last_row, row) if last_row else None
            dt = last_msg.date if last_msg else MockMessage(
                client=None,
                chat_id=0,
                msg_id=0,
                sender_id=0,
                sender_is_bot=False,
                sender_name="",
                sender_username=None,
                date_ts=float(row.get("updated_at") or 0.0),
            ).date
            yield MockDialog(
                id=int(row["chat_id"]),
                name=str(row["title"]),
                entity=entity,
                is_group=bool(row.get("is_group")),
                is_channel=bool(row.get("is_channel")),
                is_user=bool(row.get("is_self")),
                date=dt,
                pinned=bool(row.get("pinned")),
                unread_count=0,
                message=last_msg,
            )

    # --- Messaging & Media ---

    async def send_message(self, entity: Any, message: str = "", **kwargs: Any) -> MockMessage:
        chat_id = self._resolve_chat_id(entity)
        if chat_id is None:
            raise ValueError(f"Unknown destination entity: {entity!r}")
        latency_ms = int(self.config.transfer.rpc_latency_ms or 0)
        if latency_ms > 0:
            await asyncio.sleep(latency_ms / 1000.0)
        row = self.store.add_message(
            chat_id=chat_id,
            sender_id=self._self_id,
            sender_is_bot=self.is_bot,
            text=str(message or ""),
            reply_to_msg_id=kwargs.get("reply_to"),
        )
        return self._row_to_message(row, self.store.get_chat(chat_id))

    async def send_file(
        self,
        entity: Any,
        file: Any,
        caption: Optional[str] = None,
        force_document: bool = False,
        progress_callback: Optional[Callable] = None,
        **kwargs: Any,
    ) -> MockMessage:
        chat_id = self._resolve_chat_id(entity)
        if chat_id is None:
            raise ValueError(f"Unknown destination entity: {entity!r}")
        data, name = await asyncio.to_thread(extract_upload_payload, file)
        await self._simulate_transfer(len(data), self.config.transfer.upload_speed_mb_per_sec, progress_callback)
        row = await asyncio.to_thread(
            self.store.add_message,
            chat_id=chat_id,
            sender_id=self._self_id,
            sender_is_bot=self.is_bot,
            text=str(caption or ""),
            payload_bytes=data,
            file_name=name,
            force_document=bool(force_document),
            reply_to_msg_id=kwargs.get("reply_to"),
        )
        return self._row_to_message(row, self.store.get_chat(chat_id))

    async def get_messages(
        self,
        entity: Any,
        limit: Optional[int] = None,
        ids: Any = None,
        search: Optional[str] = None,
        **kwargs: Any,
    ) -> Any:
        del kwargs
        chat_id = self._resolve_chat_id(entity)
        if chat_id is None:
            return None if isinstance(ids, int) else MockMessagesResult(total=0)
        chat_row = self.store.get_chat(chat_id)

        if isinstance(ids, int) and not isinstance(ids, bool):
            row = self.store.get_message_row(chat_id, ids)
            return self._row_to_message(row, chat_row) if row else None

        if isinstance(ids, (list, tuple)):
            return [
                self._row_to_message(r, chat_row) if (r := self.store.get_message_row(chat_id, int(mid))) else None
                for mid in ids
            ]

        total = self.store.count_messages(chat_id)
        if limit == 0:
            return MockMessagesResult(total=total)
        rows = self.store.query_messages(chat_id, limit=limit, search=search)
        return MockMessagesResult([self._row_to_message(r, chat_row) for r in rows], total=total)

    async def iter_messages(
        self,
        entity: Any,
        limit: Optional[int] = None,
        offset_id: int = 0,
        min_id: int = 0,
        max_id: int = 0,
        reverse: bool = False,
        search: Optional[str] = None,
        filter: Any = None,
        reply_to: Optional[int] = None,
        **kwargs: Any,
    ):
        del kwargs
        chat_id = self._resolve_chat_id(entity)
        if chat_id is None:
            return
        chat_row = self.store.get_chat(chat_id)
        media_filter = _FILTER_NAME_TO_MEDIA.get(type(filter).__name__) if filter is not None else None
        rows = self.store.query_messages(
            chat_id,
            limit=limit,
            offset_id=int(offset_id or 0),
            min_id=int(min_id or 0),
            max_id=int(max_id or 0),
            reverse=bool(reverse),
            search=search,
            media_filter=media_filter,
            topic_id=int(reply_to) if reply_to is not None else None,
        )
        for row in rows:
            yield self._row_to_message(row, chat_row)

    async def download_media(
        self,
        message: Any,
        file: Any = bytes,
        thumb: Any = None,
        progress_callback: Optional[Callable] = None,
    ) -> Any:
        media = getattr(message, "media", None)
        if media is None:
            return None
        blob_name = media.thumb_blob_name if (thumb is not None and media.thumb_blob_name) else media.blob_name
        if thumb is not None and not media.thumb_blob_name:
            return None
        data = await asyncio.to_thread(self.store.read_blob_bytes, blob_name)
        if data is None:
            return None
        await self._simulate_transfer(len(data), self.config.transfer.download_speed_mb_per_sec, progress_callback)
        if file is bytes or file is None:
            return data
        target = Path(str(file))
        target.parent.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(target.write_bytes, data)
        return str(target)

    async def iter_download(
        self,
        media: Any,
        offset: int = 0,
        request_size: int = 512 * 1024,
        limit: Optional[int] = None,
    ):
        blob_name = getattr(media, "blob_name", None)
        total_size = int(getattr(media, "size", 0) or 0)
        if not blob_name or offset >= total_size:
            return
        step = max(64 * 1024, int(request_size or 512 * 1024))
        speed_mb = float(self.config.transfer.download_speed_mb_per_sec or 0.0)
        bytes_per_sec = speed_mb * 1024.0 * 1024.0 if speed_mb > 0 else 0.0
        cur = int(offset)
        remaining = int(limit) if (limit is not None and limit > 0) else (total_size - cur)

        while remaining > 0 and cur < total_size:
            to_read = min(step, remaining, total_size - cur)
            chunk = await asyncio.to_thread(self.store.read_blob_range, blob_name, cur, to_read)
            if not chunk:
                break
            if bytes_per_sec > 0:
                await asyncio.sleep(len(chunk) / bytes_per_sec)
            cur += len(chunk)
            remaining -= len(chunk)
            yield chunk

    async def download_profile_photo(
        self,
        entity: Any,
        file: Any = bytes,
        download_big: bool = False,
    ) -> Any:
        del download_big
        if entity == "me":
            return None
        chat_id = self._resolve_chat_id(entity)
        if chat_id is None:
            return None
        row = self.store.get_chat(chat_id)
        avatar_blob = row.get("avatar_blob") if row else None
        if not avatar_blob:
            return None
        data = await asyncio.to_thread(self.store.read_blob_bytes, avatar_blob)
        if not data:
            return None
        if file is bytes or file is None:
            return data
        target = Path(str(file))
        target.parent.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(target.write_bytes, data)
        return str(target)

    async def forward_messages(
        self,
        to_peer: Any,
        messages: Sequence[int] | int,
        from_peer: Any = None,
        drop_author: bool = True,
        silent: bool = True,
    ) -> list[Optional[MockMessage]]:
        del drop_author, silent
        to_id = self._resolve_chat_id(to_peer)
        from_id = self._resolve_chat_id(from_peer)
        if to_id is None or from_id is None:
            raise ValueError("forward_messages requires valid source and destination peers")
        msg_ids = [int(messages)] if isinstance(messages, int) else [int(m) for m in messages]
        forwarded_rows = self.store.forward_messages(
            from_id,
            to_id,
            msg_ids,
            sender_id=self._self_id,
            sender_is_bot=self.is_bot,
        )
        chat_row = self.store.get_chat(to_id)
        return [self._row_to_message(r, chat_row) if r else None for r in forwarded_rows]

    async def delete_messages(self, peer: Any, msg_ids: Sequence[int] | int) -> int:
        chat_id = self._resolve_chat_id(peer)
        if chat_id is None:
            return 0
        ids = [int(msg_ids)] if isinstance(msg_ids, int) else [int(m) for m in msg_ids]
        return await asyncio.to_thread(self.store.delete_messages, chat_id, ids)

    # --- Raw TL Request Dispatch ---

    async def __call__(self, request: Any) -> Any:
        req_name = type(request).__name__
        if req_name == "PingRequest":
            return True
        if req_name == "CreateChannelRequest":
            row = self.store.create_channel(
                title=str(getattr(request, "title", "TDrive_Channel")),
                megagroup=bool(getattr(request, "megagroup", False)),
                broadcast=bool(getattr(request, "broadcast", True)),
            )
            return MockUpdatesChats(chats=[self._row_to_entity(row)])
        if req_name == "SetHistoryTTLRequest":
            cid = self._resolve_chat_id(getattr(request, "peer", None))
            if cid is not None:
                self.store.update_chat_field(cid, "ttl_period", int(getattr(request, "period", 0)))
            return True
        if req_name == "UpdateNotifySettingsRequest":
            peer_notify = getattr(request, "peer", None)
            cid = self._resolve_chat_id(getattr(peer_notify, "peer", None))
            settings = getattr(request, "settings", None)
            if cid is not None and settings is not None:
                self.store.update_chat_field(cid, "mute_until", int(getattr(settings, "mute_until", 0) or 0))
            return True
        if req_name == "GetExportedChatInvitesRequest":
            cid = self._resolve_chat_id(getattr(request, "peer", None))
            invites = self.store.list_invites(cid) if cid is not None else []
            return MockExportedInvites(invites=[MockInvite(link=i["link"]) for i in invites])
        if req_name == "ExportChatInviteRequest":
            cid = self._resolve_chat_id(getattr(request, "peer", None))
            if cid is None:
                raise ValueError("Cannot export invite for unknown peer")
            inv = self.store.ensure_invite(cid)
            return MockInvite(link=inv["link"])
        if req_name in ("CheckChatInviteRequest", "ImportChatInviteRequest"):
            invite_hash = str(getattr(request, "hash", "") or "")
            chat_row = self.store.resolve_invite(invite_hash)
            if chat_row is None:
                raise InviteHashInvalidError(request=request)
            entity = self._row_to_entity(chat_row)
            return ChatInviteAlready(chat=entity) if req_name == "CheckChatInviteRequest" else MockUpdatesChats([entity])
        if req_name in ("LeaveChannelRequest", "InviteToChannelRequest", "EditAdminRequest"):
            return True
        if req_name == "GetForumTopicsRequest":
            cid = self._resolve_chat_id(getattr(request, "peer", None))
            rows = self.store.list_topics(cid, limit=int(getattr(request, "limit", 50))) if cid is not None else []
            topics = [
                MockForumTopic(
                    id=int(r["topic_id"]),
                    title=str(r["title"]),
                    icon_color=int(r["icon_color"]),
                    closed=bool(r["closed"]),
                )
                for r in rows
            ]
            return MockForumTopicsResult(topics=topics)
        logger.debug("MockTelegramClient ignoring unhandled TL request: %s", req_name)
        return True
