"""Strategy 4 service: zero-traffic Telegram direct forwarding into rotating private forward channels."""

import asyncio
import hashlib
import logging
import os
import time
from typing import Any, Awaitable, Callable, Dict, Optional

from telethon import errors as telethon_errors
from telethon.tl.functions.channels import CreateChannelRequest

from core_app.core.errors import ErrorCode
from core_app.infrastructure.database.forward_db import ForwardDatabaseConnection, ForwardRepository
from core_app.infrastructure.database.main_db.database import DatabaseConnection
from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository
from core_app.infrastructure.telegram import telegram_comms

logger = logging.getLogger(__name__)

FORWARD_VAULT_PREFIX = "TDrive_Forward_Vault_"
DEFAULT_FORWARD_CHANNEL_ROTATION_LIMIT = 50000


class ForwardIngestService:
    """Handles zero-traffic Telegram media forwarding with channel rotation, dedup, and noforwards fallback."""

    def __init__(
        self,
        shared_state,
        main_db: Optional[DatabaseConnection] = None,
        forward_db: Optional[ForwardDatabaseConnection] = None,
        rotation_limit: int = DEFAULT_FORWARD_CHANNEL_ROTATION_LIMIT,
    ):
        self.shared_state = shared_state
        self.main_db = main_db if main_db is not None else DatabaseConnection()
        self.forward_db = forward_db if forward_db is not None else ForwardDatabaseConnection()
        self.forward_repo = ForwardRepository(self.forward_db)
        self.file_repo = FileRepository(self.main_db)
        self.rotation_limit = max(1, int(rotation_limit))
        self._channel_lock = asyncio.Lock()

    async def ensure_active_forward_channel(self, client) -> Dict[str, Any]:
        """Return an active private forward channel, creating or rotating one when needed."""
        async with self._channel_lock:
            active = await asyncio.to_thread(self.forward_repo.get_active_channel)
            if active is not None and int(active.get("msg_count") or 0) < self.rotation_limit:
                return active

            existing_channels = await asyncio.to_thread(self.forward_repo.list_channels)
            next_idx = (max(c["channel_index"] for c in existing_channels) + 1) if existing_channels else 1
            api_id = getattr(self.shared_state, "api_id", None) or "default"
            title = f"{FORWARD_VAULT_PREFIX}{api_id}_{next_idx}"

            logger.info("Creating private forward vault channel '%s'...", title)
            result = await telegram_comms._retry_with_backoff(
                lambda: client(
                    CreateChannelRequest(
                        title=title,
                        about="TDrive Private Forward Vault (unencrypted zero-traffic forwarding). Do not delete.",
                        broadcast=True,
                        megagroup=False,
                    )
                )
            )
            chats = getattr(result, "chats", []) or []
            channel = chats[0] if chats else None
            raw_id = getattr(channel, "id", None)
            if raw_id is None:
                raise RuntimeError(f"CreateChannelRequest returned no channel for '{title}'")

            norm_fn = getattr(telegram_comms, "_normalize_channel_id", lambda rid: int(f"-100{abs(int(rid))}"))
            tg_channel_id = norm_fn(raw_id)

            if hasattr(telegram_comms, "_ensure_no_ttl"):
                await telegram_comms._ensure_no_ttl(self.shared_state, tg_channel_id)
            if hasattr(telegram_comms, "_ensure_permanently_muted"):
                await telegram_comms._ensure_permanently_muted(self.shared_state, tg_channel_id)

            await asyncio.to_thread(
                self.forward_repo.rotate_active_channel,
                tg_channel_id,
                title,
            )
            created = await asyncio.to_thread(self.forward_repo.get_active_channel)
            if created is None:
                raise RuntimeError("Failed to persist newly created forward vault channel")
            return created

    @staticmethod
    def is_forward_restricted(chat: Any, message: Any) -> bool:
        """Return True if either the source chat or message restricts forwarding."""
        if bool(getattr(chat, "noforwards", False)):
            return True
        if bool(getattr(message, "noforwards", False)):
            return True
        return False

    @staticmethod
    def extract_media_metadata(message: Any, fallback_name: Optional[str] = None) -> Dict[str, Any]:
        """Extract normalized media attributes and unique file ID from a Telethon message."""
        file_obj = getattr(message, "file", None)
        file_name = str(fallback_name or getattr(file_obj, "name", "") or "").strip()
        mime_type = str(getattr(file_obj, "mime_type", "") or "") or None
        file_size = int(getattr(file_obj, "size", 0) or 0)
        duration_sec = float(getattr(file_obj, "duration", 0.0) or 0.0)
        width = int(getattr(file_obj, "width", 0) or 0)
        height = int(getattr(file_obj, "height", 0) or 0)

        media_type = "document"
        tg_file_unique_id = None

        doc = getattr(message, "document", None)
        photo = getattr(message, "photo", None)
        if getattr(message, "video", None) is not None or (mime_type and mime_type.startswith("video/")):
            media_type = "video"
        elif getattr(message, "audio", None) is not None or getattr(message, "voice", None) is not None or (
            mime_type and mime_type.startswith("audio/")
        ):
            media_type = "audio"
        elif photo is not None or (mime_type and mime_type.startswith("image/")):
            media_type = "photo"

        if doc is not None:
            if not file_size:
                file_size = int(getattr(doc, "size", 0) or 0)
            if not mime_type:
                mime_type = getattr(doc, "mime_type", None)
            doc_id = getattr(doc, "id", None)
            dc_id = getattr(doc, "dc_id", None)
            if doc_id is not None:
                tg_file_unique_id = f"doc:{dc_id or 0}:{doc_id}"
        elif photo is not None:
            photo_id = getattr(photo, "id", None)
            dc_id = getattr(photo, "dc_id", None)
            if photo_id is not None:
                tg_file_unique_id = f"photo:{dc_id or 0}:{photo_id}"

        if not file_name:
            ext = getattr(file_obj, "ext", "") or ""
            if not ext and mime_type:
                ext_map = {
                    "video/mp4": ".mp4",
                    "video/x-matroska": ".mkv",
                    "audio/mpeg": ".mp3",
                    "audio/mp4": ".m4a",
                    "image/jpeg": ".jpg",
                    "image/png": ".png",
                }
                ext = ext_map.get(mime_type.lower(), "")
            msg_id = getattr(message, "id", int(time.time()))
            file_name = f"tg_{media_type}_{msg_id}{ext}"

        return {
            "file_name": os.path.basename(file_name),
            "tg_file_unique_id": tg_file_unique_id,
            "media_type": media_type,
            "mime_type": mime_type,
            "duration_sec": duration_sec,
            "width": width,
            "height": height,
            "file_size": file_size,
        }

    @staticmethod
    def _build_forwarded_file_hash(forward_key: str) -> str:
        seed = f"tgfwd:file:{forward_key}"
        return hashlib.sha256(seed.encode("utf-8")).hexdigest()

    def _ensure_unique_filename(self, folder_id: int, desired_name: str) -> str:
        with self.main_db.locked_connection() as conn:
            cursor = conn.cursor()
            candidate = desired_name
            counter = 1
            while True:
                cursor.execute(
                    "SELECT 1 FROM file_folder_map WHERE folder_id = ? AND name = ? LIMIT 1",
                    (int(folder_id), candidate),
                )
                if cursor.fetchone() is None:
                    return candidate
                if "." in desired_name and not desired_name.startswith("."):
                    base, ext = desired_name.rsplit(".", 1)
                    candidate = f"{base} ({counter}).{ext}"
                else:
                    candidate = f"{desired_name} ({counter})"
                counter += 1

    async def ingest_telegram_message(
        self,
        client,
        src_chat_id: int,
        src_msg_id: int,
        target_folder_id: int,
        file_name: Optional[str] = None,
        fallback_encrypt_cb: Optional[Callable[[Any, Any, Dict[str, Any]], Awaitable[Dict[str, Any]]]] = None,
    ) -> Dict[str, Any]:
        """Forward a Telegram message into the active forward vault, deduplicating or falling back on noforwards."""
        msgs = await client.get_messages(src_chat_id, ids=int(src_msg_id))
        message = msgs[0] if isinstance(msgs, (list, tuple)) and msgs else msgs
        if not message or not getattr(message, "media", None):
            return {"success": False, "error_code": ErrorCode.INGEST_SOURCE_UNAVAILABLE}

        chat = getattr(message, "chat", None)
        if chat is None and hasattr(client, "get_entity"):
            try:
                chat = await client.get_entity(src_chat_id)
            except Exception as exc:
                logger.debug(
                    "Could not fetch entity for src_chat_id=%s (msg_id=%s): %s",
                    src_chat_id,
                    src_msg_id,
                    exc,
                )
                chat = None

        meta = self.extract_media_metadata(message, fallback_name=file_name)

        if self.is_forward_restricted(chat, message):
            logger.info("Source (%s, %s) has noforwards restriction; invoking fallback.", src_chat_id, src_msg_id)
            if fallback_encrypt_cb is not None:
                return await fallback_encrypt_cb(client, message, meta)
            return {
                "success": False,
                "fallback_required": True,
                "error_code": ErrorCode.INGEST_FORWARDS_RESTRICTED,
                "meta": meta,
            }

        # Check deduplication before performing any Telegram forward RPC.
        existing_fwd = None
        if meta["tg_file_unique_id"]:
            existing_fwd = await asyncio.to_thread(self.forward_repo.find_by_unique_id, meta["tg_file_unique_id"])
        if existing_fwd is None:
            existing_fwd = await asyncio.to_thread(self.forward_repo.find_by_source, int(src_chat_id), int(src_msg_id))

        deduplicated = existing_fwd is not None
        if existing_fwd is not None:
            forward_key = str(existing_fwd["forward_key"])
        else:
            active_channel = await self.ensure_active_forward_channel(client)
            target_tg_channel_id = int(active_channel["telegram_channel_id"])
            try:
                fwd_res = await telegram_comms._retry_with_backoff(
                    lambda: client.forward_messages(
                        target_tg_channel_id,
                        int(src_msg_id),
                        from_peer=src_chat_id,
                        drop_author=True,
                        silent=True,
                    )
                )
            except telethon_errors.ChatForwardsRestrictedError:
                logger.info(
                    "ChatForwardsRestrictedError for (%s, %s); falling back to encrypted ingest.",
                    src_chat_id,
                    src_msg_id,
                )
                if fallback_encrypt_cb is not None:
                    return await fallback_encrypt_cb(client, message, meta)
                return {
                    "success": False,
                    "fallback_required": True,
                    "error_code": ErrorCode.INGEST_FORWARDS_RESTRICTED,
                    "meta": meta,
                }

            fwd_msg = fwd_res[0] if isinstance(fwd_res, (list, tuple)) and fwd_res else fwd_res
            if fwd_msg is None or getattr(fwd_msg, "id", None) is None:
                return {"success": False, "error_code": ErrorCode.TASK_FAILED}

            forward_key = await asyncio.to_thread(
                self.forward_repo.add_forwarded_media,
                int(active_channel["channel_index"]),
                int(fwd_msg.id),
                int(src_chat_id),
                int(src_msg_id),
                meta["media_type"],
                meta["file_size"],
                tg_file_unique_id=meta["tg_file_unique_id"],
                mime_type=meta["mime_type"],
                duration_sec=meta["duration_sec"],
                width=meta["width"],
                height=meta["height"],
            )

        def _link_to_main_db() -> tuple[int, int]:
            existing_file_id = self.file_repo.find_file_by_forward_key(forward_key)
            safe_name = self._ensure_unique_filename(int(target_folder_id), meta["file_name"])
            if existing_file_id is not None:
                return self.file_repo.add_file(
                    int(target_folder_id),
                    safe_name,
                    time.time(),
                    file_id=existing_file_id,
                )
            file_hash = self._build_forwarded_file_hash(forward_key)
            return self.file_repo.add_file(
                int(target_folder_id),
                safe_name,
                time.time(),
                file_hash=file_hash,
                size=float(meta["file_size"]),
                map_msg_id=None,
                has_thumb=False,
                forward_key=forward_key,
            )

        file_id, map_id = await asyncio.to_thread(_link_to_main_db)
        return {
            "success": True,
            "deduplicated": deduplicated,
            "forward_key": forward_key,
            "file_id": file_id,
            "map_id": map_id,
            "file_name": meta["file_name"],
            "file_size": meta["file_size"],
            "is_forwarded_native": True,
        }
