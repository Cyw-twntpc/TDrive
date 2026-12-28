"""Duck-typed Telethon-compatible models used by the persistent mock Telegram backend."""

from __future__ import annotations

from dataclasses import dataclass, field
import datetime
import io
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Optional


def _to_utc_datetime(ts: float) -> datetime.datetime:
    """Convert a POSIX timestamp to a timezone-aware UTC datetime."""
    try:
        return datetime.datetime.fromtimestamp(float(ts), tz=datetime.timezone.utc)
    except (OSError, OverflowError, ValueError):
        return datetime.datetime.fromtimestamp(0.0, tz=datetime.timezone.utc)


class MockSession:
    """Lightweight session replacement providing ``save()`` and an auth key stub."""

    def __init__(self, session_string: str = "tdrive_test_mode_mock_session_v1"):
        self._session_string = session_string
        self.auth_key = SimpleNamespace(key=b"tdrive_test_mode_auth_key_32byte")

    def save(self) -> str:
        return self._session_string


@dataclass
class MockUser:
    """Telethon-compatible user entity."""

    id: int
    first_name: str = "TDrive"
    last_name: str = "Tester"
    username: Optional[str] = "tdrive_tester"
    phone: Optional[str] = "886900000000"
    bot: bool = False
    is_self: bool = True
    photo: Any = None


@dataclass
class MockChannel:
    """Telethon-compatible megagroup or broadcast channel entity."""

    id: int
    title: str
    username: Optional[str] = None
    megagroup: bool = False
    broadcast: bool = True
    creator: bool = True
    forum: bool = False
    noforwards: bool = False
    ttl_period: int = 0
    photo: Any = None
    is_self: bool = False


class MockDocumentAttributeFilename:
    """Minimal filename attribute matching Telethon DocumentAttributeFilename."""

    def __init__(self, file_name: str):
        self.file_name = file_name


@dataclass
class MockDocument:
    """Telethon-compatible document payload descriptor."""

    id: int
    size: int
    mime_type: str = "application/octet-stream"
    dc_id: int = 1
    attributes: list[Any] = field(default_factory=list)


@dataclass
class MockPhoto:
    """Telethon-compatible photo payload descriptor."""

    id: int
    dc_id: int = 1
    size: int = 0


@dataclass
class MockFile:
    """Telethon-compatible ``message.file`` convenience wrapper."""

    name: str
    size: int
    mime_type: str = "application/octet-stream"
    ext: str = ""
    duration: float = 0.0
    width: int = 0
    height: int = 0


@dataclass
class MockMedia:
    """Media handle passed to ``iter_download`` and ``download_media``."""

    chat_id: int
    msg_id: int
    blob_name: str
    size: int
    mime_type: str = "application/octet-stream"
    thumb_blob_name: Optional[str] = None
    document: Optional[MockDocument] = None
    photo: Optional[MockPhoto] = None


@dataclass
class MockReplyHeader:
    """Telethon-compatible ``message.reply_to`` metadata for topics and replies."""

    reply_to_msg_id: Optional[int] = None
    reply_to_top_id: Optional[int] = None
    forum_topic: bool = False


class MockMessage:
    """Telethon-compatible message object supporting ``download_media``."""

    def __init__(
        self,
        *,
        client: Any,
        chat_id: int,
        msg_id: int,
        sender_id: int,
        sender_is_bot: bool,
        sender_name: str,
        sender_username: Optional[str],
        date_ts: float,
        text: str = "",
        media_type: Optional[str] = None,
        file_name: Optional[str] = None,
        mime_type: Optional[str] = None,
        file_size: int = 0,
        duration_sec: float = 0.0,
        width: int = 0,
        height: int = 0,
        doc_id: Optional[int] = None,
        blob_name: Optional[str] = None,
        thumb_blob_name: Optional[str] = None,
        reply_to_msg_id: Optional[int] = None,
        topic_id: Optional[int] = None,
        noforwards: bool = False,
        chat: Any = None,
    ):
        self._client = client
        self.id = int(msg_id)
        self.chat_id = int(chat_id)
        self.peer_id = int(chat_id)
        self.sender_id = int(sender_id)
        self.from_id = SimpleNamespace(user_id=int(sender_id))
        self.sender = SimpleNamespace(
            id=int(sender_id),
            bot=bool(sender_is_bot),
            first_name=sender_name,
            last_name="",
            username=sender_username,
        )
        self.text = text or ""
        self.message = self.text
        self.raw_text = self.text
        self.date = _to_utc_datetime(date_ts)
        self.date_ts = float(date_ts)
        self.noforwards = bool(noforwards)
        self.chat = chat
        self.grouped_id = None
        self.reply_markup = None
        self.sticker = None
        self.video = None
        self.audio = None
        self.voice = None
        self.photo = None
        self.document = None
        self.file = None
        self.media = None
        self.reply_to = None

        if reply_to_msg_id is not None or topic_id is not None:
            self.reply_to = MockReplyHeader(
                reply_to_msg_id=int(reply_to_msg_id) if reply_to_msg_id is not None else int(topic_id),  # type: ignore[arg-type]
                reply_to_top_id=int(topic_id) if topic_id is not None else None,
                forum_topic=(topic_id is not None),
            )

        if blob_name:
            resolved_name = file_name or f"file_{self.id}.bin"
            resolved_mime = mime_type or "application/octet-stream"
            ext = os.path.splitext(resolved_name)[1].lower()
            self.file = MockFile(
                name=resolved_name,
                size=int(file_size),
                mime_type=resolved_mime,
                ext=ext,
                duration=float(duration_sec or 0.0),
                width=int(width or 0),
                height=int(height or 0),
            )
            if media_type == "photo":
                self.photo = MockPhoto(id=int(doc_id or self.id), dc_id=1, size=int(file_size))
                self.media = MockMedia(
                    chat_id=self.chat_id,
                    msg_id=self.id,
                    blob_name=blob_name,
                    size=int(file_size),
                    mime_type=resolved_mime,
                    thumb_blob_name=thumb_blob_name,
                    photo=self.photo,
                )
            else:
                self.document = MockDocument(
                    id=int(doc_id or self.id),
                    size=int(file_size),
                    mime_type=resolved_mime,
                    dc_id=1,
                    attributes=[MockDocumentAttributeFilename(resolved_name)],
                )
                if media_type == "video":
                    self.video = self.document
                elif media_type == "audio":
                    self.audio = self.document
                elif media_type == "voice":
                    self.voice = self.document
                self.media = MockMedia(
                    chat_id=self.chat_id,
                    msg_id=self.id,
                    blob_name=blob_name,
                    size=int(file_size),
                    mime_type=resolved_mime,
                    thumb_blob_name=thumb_blob_name,
                    document=self.document,
                )

    async def download_media(
        self,
        file: Any = bytes,
        thumb: Any = None,
        progress_callback: Optional[Callable] = None,
    ) -> Any:
        """Download this message's payload or thumbnail through the owning MockTelegramClient."""
        if self._client is None:
            return None
        return await self._client.download_media(
            self,
            file=file,
            thumb=thumb,
            progress_callback=progress_callback,
        )


class MockMessagesResult(list):
    """List subclass carrying Telethon's ``.total`` attribute."""

    def __init__(self, items=(), total: int = 0):
        super().__init__(items)
        self.total = int(total)


@dataclass
class MockDialog:
    """Telethon-compatible dialog entry returned by ``get_dialogs`` / ``iter_dialogs``."""

    id: int
    name: str
    entity: Any
    is_group: bool
    is_channel: bool
    is_user: bool
    date: datetime.datetime
    pinned: bool = False
    unread_count: int = 0
    message: Optional[MockMessage] = None


@dataclass
class MockInvite:
    """Telethon-compatible exported chat invite descriptor."""

    link: str
    revoked: bool = False
    expire_date: Any = None
    usage_limit: Any = None


@dataclass
class MockExportedInvites:
    """Response wrapper for ``GetExportedChatInvitesRequest``."""

    invites: list[MockInvite]


class ChatInviteAlready:
    """Named ``ChatInviteAlready`` to match ``telegram_comms.join_relay_channel`` checks."""

    def __init__(self, chat: Any):
        self.chat = chat


@dataclass
class MockUpdatesChats:
    """Response wrapper carrying ``.chats`` for ``CreateChannelRequest`` / ``ImportChatInviteRequest``."""

    chats: list[Any]


@dataclass
class MockForumTopic:
    """Telethon-compatible forum topic descriptor."""

    id: int
    title: str
    icon_color: int = 0x6FB9F0
    closed: bool = False
    unread_count: int = 0
    read_inbox_max_id: int = 0


@dataclass
class MockForumTopicsResult:
    """Response wrapper for ``GetForumTopicsRequest``."""

    topics: list[MockForumTopic]


@dataclass
class MockSentCode:
    """Response wrapper for ``send_code_request``."""

    phone_code_hash: str = "tdrive_test_mode_code_hash"


class MockQrLogin:
    """Immediate-success QR login stub for offline Test Mode re-login."""

    def __init__(self, url: str = "tg://login?token=tdrive_test_mode"):
        self.url = url

    async def wait(self) -> bool:
        return True


def extract_upload_payload(file_obj: Any, fallback_name: str = "file.bin") -> tuple[bytes, str]:
    """Read raw bytes and infer a filename from bytes, BytesIO, file-like, or path inputs."""
    if isinstance(file_obj, (bytes, bytearray, memoryview)):
        return bytes(file_obj), fallback_name
    if isinstance(file_obj, (str, Path)):
        path = Path(file_obj)
        return path.read_bytes(), path.name or fallback_name
    if hasattr(file_obj, "read"):
        raw_name = getattr(file_obj, "name", None)
        name = os.path.basename(str(raw_name)) if isinstance(raw_name, (str, Path)) and raw_name else fallback_name
        if hasattr(file_obj, "seek"):
            try:
                file_obj.seek(0)
            except (OSError, io.UnsupportedOperation):
                pass
        data = file_obj.read()
        return bytes(data) if data else b"", name
    raise TypeError(f"Unsupported upload payload type: {type(file_obj).__name__}")
