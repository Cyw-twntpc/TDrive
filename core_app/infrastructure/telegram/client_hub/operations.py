"""Isolated Telethon / telegram_comms RPC executors for TelegramClientHub operations."""

from __future__ import annotations

import logging
from typing import Any, Optional

from core_app.infrastructure.telegram import telegram_comms
from core_app.infrastructure.telegram.client_hub.request import (
    ClientOp,
    ClientRequest,
)
from core_app.infrastructure.telegram.client_hub.sender_cache import SenderMetadataCache

logger = logging.getLogger(__name__)


class MessageNotVisibleError(LookupError):
    """Raised when a non-main worker bot receives an empty message response.

    Signals TelegramClientHub to release the worker slot and fall back to the main account.
    """


def get_client_label(client: Any) -> str:
    """Return a concise diagnostic name for a Telegram client handle."""
    if client is None:
        return "None"
    worker_name = getattr(client, "tdrive_worker_name", None)
    if worker_name:
        return str(worker_name)
    return "Main_Account"


def _normalize_msg_list(messages: Any) -> list[Any]:
    """Normalize Telethon get_messages return value into a list without None entries."""
    if messages is None:
        return []
    if isinstance(messages, (list, tuple)):
        return [m for m in messages if m is not None]
    return [messages]


def _log_empty_message(
    client: Any,
    req: ClientRequest,
    group_id: Optional[int],
    raw_ids: Any,
    *,
    is_main: bool,
) -> None:
    """Emit a diagnostic warning identifying which client returned empty messages."""
    logger.warning(
        "ClientHub empty message response: client=%s is_main=%s source=%s op=%s tag=%s group=%s ids=%s",
        get_client_label(client),
        is_main,
        req.source,
        req.op.value,
        req.observability.tag,
        group_id,
        raw_ids,
    )


async def execute_client_op(
    client: Any,
    req: ClientRequest,
    *,
    is_main: bool,
    group_id: Optional[int],
    raw_msg_id: Optional[int],
    sender_cache: SenderMetadataCache,
    metadata_manager: Any = None,
    api_id: Optional[int] = None,
) -> Any:
    """Execute one ClientOp against a single already-acquired client slot."""
    op = req.op
    target = req.target
    payload = req.payload
    peer = group_id if group_id is not None else (target.peer_id if target.peer_id is not None else target.channel_id)

    # --- Data Plane Read Operations ---
    if op == ClientOp.GET_MESSAGES:
        if peer is None or raw_msg_id is None:
            return None
        msgs = _normalize_msg_list(await client.get_messages(peer, ids=[raw_msg_id]))
        if not msgs:
            _log_empty_message(client, req, peer, [raw_msg_id], is_main=is_main)
            if not is_main and req.routing.allow_main_fallback:
                raise MessageNotVisibleError(f"{get_client_label(client)} cannot see msg={raw_msg_id} in {peer}")
            return None
        sender_cache.put_from_message(peer, msgs[0])
        return msgs[0]

    if op == ClientOp.GET_MESSAGES_BATCH:
        if peer is None or not target.batch_targets:
            return {}
        raw_ids = [int(mid) for mid in target.batch_targets]
        msgs = _normalize_msg_list(await client.get_messages(peer, ids=raw_ids))
        result_map: dict[int, Any] = {}
        for msg in msgs:
            mid = getattr(msg, "id", None)
            if isinstance(mid, int) and not isinstance(mid, bool) and mid > 0:
                result_map[mid] = msg
                sender_cache.put_from_message(peer, msg)
        missing = [mid for mid in raw_ids if mid not in result_map]
        if missing:
            _log_empty_message(client, req, peer, missing, is_main=is_main)
            if not is_main and req.routing.allow_main_fallback:
                raise MessageNotVisibleError(
                    f"{get_client_label(client)} missing {len(missing)}/{len(raw_ids)} msgs in {peer}"
                )
        return result_map

    if op == ClientOp.DOWNLOAD_BYTES:
        if peer is None:
            return None
        ids = [int(mid) for mid in target.batch_targets] if target.batch_targets else (
            [int(raw_msg_id)] if raw_msg_id is not None else []
        )
        if not ids:
            return None
        if payload.encrypt_mode == "decrypt_chunk":
            crypto_hash = str(payload.crypto_hash or payload.expected_hash or "")
            raw_bytes = await telegram_comms.download_data_as_bytes(client, peer, ids, crypto_hash)
            if raw_bytes is None:
                _log_empty_message(client, req, peer, ids, is_main=is_main)
                if not is_main and req.routing.allow_main_fallback:
                    raise MessageNotVisibleError(
                        f"{get_client_label(client)} returned empty payload for {ids} in {peer}"
                    )
                return None
            if payload.max_bytes is not None and len(raw_bytes) > payload.max_bytes:
                return None
            return raw_bytes

        msgs = _normalize_msg_list(await client.get_messages(peer, ids=ids))
        if not msgs:
            _log_empty_message(client, req, peer, ids, is_main=is_main)
            if not is_main and req.routing.allow_main_fallback:
                raise MessageNotVisibleError(f"{get_client_label(client)} cannot see {ids} in {peer}")
            return None
        sender_cache.put_from_message(peer, msgs[0])
        msg = msgs[0]
        if payload.max_bytes is not None:
            doc_size = getattr(getattr(msg, "file", None), "size", None)
            if isinstance(doc_size, int) and doc_size > payload.max_bytes:
                return None
        dl_kwargs: dict[str, Any] = {"file": bytes}
        if payload.thumb is not None:
            dl_kwargs["thumb"] = payload.thumb
        msg_dl = getattr(msg, "download_media", None)
        if callable(msg_dl):
            data = await msg_dl(**dl_kwargs)
        else:
            data = await client.download_media(msg, **dl_kwargs)
        if not isinstance(data, (bytes, bytearray)) or not data:
            return None
        result = bytes(data)
        if payload.max_bytes is not None and len(result) > payload.max_bytes:
            return None
        return result

    if op == ClientOp.DOWNLOAD_MAP:
        if peer is None or raw_msg_id is None:
            return {}
        msgs = _normalize_msg_list(await client.get_messages(peer, ids=[raw_msg_id]))
        if not msgs:
            _log_empty_message(client, req, peer, [raw_msg_id], is_main=is_main)
            if not is_main and req.routing.allow_main_fallback:
                raise MessageNotVisibleError(
                    f"{get_client_label(client)} cannot see map msg={raw_msg_id} in {peer}"
                )
            return {}
        sender_cache.put_from_message(peer, msgs[0])
        if metadata_manager is not None and api_id is not None:
            from core_app.core import crypto_handler as cr

            key = cr.generate_key_from_api_id(str(api_id))
            return await metadata_manager._decode_map_message(
                msgs[0], key, target.global_msg_id or raw_msg_id, api_id=api_id
            )
        return msgs[0]

    if op == ClientOp.DOWNLOAD_MAP_BATCH:
        if peer is None or not target.batch_targets:
            return {}
        raw_ids = [int(mid) for mid in target.batch_targets]
        msgs = _normalize_msg_list(await client.get_messages(peer, ids=raw_ids))
        found: dict[int, Any] = {}
        for msg in msgs:
            mid = getattr(msg, "id", None)
            if isinstance(mid, int) and not isinstance(mid, bool) and mid > 0:
                found[mid] = msg
                sender_cache.put_from_message(peer, msg)
        missing = [mid for mid in raw_ids if mid not in found]
        if missing:
            _log_empty_message(client, req, peer, missing, is_main=is_main)
            if not is_main and req.routing.allow_main_fallback:
                raise MessageNotVisibleError(
                    f"{get_client_label(client)} missing map msgs {missing} in {peer}"
                )
        return found

    # --- Data Plane Upload Operations ---
    if op == ClientOp.UPLOAD_CHUNK:
        if peer is None or payload.data is None:
            raise ValueError("UPLOAD_CHUNK requires target group and payload.data.")
        msg = await telegram_comms.upload_single_chunk(
            client, peer, payload.data, req.observability.on_progress
        )
        sender_cache.put_from_message(peer, msg)
        return msg

    if op == ClientOp.UPLOAD_BYTES:
        if peer is None or payload.data is None:
            raise ValueError("UPLOAD_BYTES requires target group and payload.data.")
        import io

        buf = io.BytesIO(payload.data)
        buf.name = payload.filename or "blob.bin"
        msg = await client.send_file(peer, file=buf, force_document=payload.force_document)
        sender_cache.put_from_message(peer, msg)
        return msg

    if op == ClientOp.DELETE_MESSAGES:
        if peer is None or not target.batch_targets:
            return 0
        raw_ids = [int(mid) for mid in target.batch_targets]
        await telegram_comms.delete_messages_batched(client, peer, raw_ids)
        return len(raw_ids)

    # --- Control Plane Ops (deferred to Phase 3 migrations) ---
    if op == ClientOp.SEND_TEXT:
        if peer is None or payload.text is None:
            raise ValueError("SEND_TEXT requires target group/peer and payload.text.")
        msg = await client.send_message(peer, payload.text)
        sender_cache.put_from_message(peer, msg)
        return msg

    if op == ClientOp.GET_GROUP_MSG_COUNT:
        if peer is None:
            raise ValueError("GET_GROUP_MSG_COUNT requires target group.")
        return await telegram_comms.get_group_message_count(client, peer)

    if op == ClientOp.FORWARD_BATCH:
        raise NotImplementedError("FORWARD_BATCH execution is reserved for Phase 3 share migration.")

    if op == ClientOp.JOIN_CHANNEL:
        if not target.invite_hash:
            raise ValueError("JOIN_CHANNEL requires target.invite_hash.")
        return await telegram_comms.join_relay_channel(client, target.invite_hash)

    raise ValueError(f"Unsupported ClientOp: {op!r}")


async def open_client_stream(
    client: Any,
    req: ClientRequest,
    *,
    is_main: bool,
    group_id: Optional[int],
    raw_msg_id: Optional[int],
    sender_cache: SenderMetadataCache,
) -> Any:
    """Resolve the target message and return Telethon's async iter_download stream."""
    peer = group_id if group_id is not None else (req.target.peer_id if req.target.peer_id is not None else req.target.channel_id)
    if peer is None or raw_msg_id is None:
        raise ValueError("OPEN_STREAM requires target group/peer and raw_msg_id.")
    msgs = _normalize_msg_list(await client.get_messages(peer, ids=[raw_msg_id]))
    if not msgs:
        _log_empty_message(client, req, peer, [raw_msg_id], is_main=is_main)
        if not is_main and req.routing.allow_main_fallback:
            raise MessageNotVisibleError(f"{get_client_label(client)} cannot see stream msg={raw_msg_id} in {peer}")
        return None
    msg = msgs[0]
    sender_cache.put_from_message(peer, msg)
    media = getattr(msg, "media", None)
    if media is None:
        return None
    kwargs: dict[str, Any] = {}
    if req.payload.stream_offset is not None:
        kwargs["offset"] = req.payload.stream_offset
    if req.payload.stream_limit is not None:
        kwargs["limit"] = req.payload.stream_limit
    if req.payload.request_size is not None:
        kwargs["request_size"] = req.payload.request_size
    return client.iter_download(media, **kwargs)
