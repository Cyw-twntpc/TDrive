"""Shared internal helpers for health maintenance repair executors."""

from collections import defaultdict
import io
import json
import logging
from typing import Any, Optional, Sequence

from core_app.application.file_system.thumbnail import pack_codec
from core_app.core import utils
from core_app.infrastructure.telegram import telegram_comms

THUMB_MAX_DIM = 400


def log_health_event(
    health_logger: Optional[logging.Logger],
    level: int,
    event: str,
    **fields: Any,
) -> None:
    """Emit one structured JSON-serializable event to the dedicated health logger."""
    if health_logger is None:
        return
    payload = {"event": event, **fields}
    try:
        health_logger.log(level, json.dumps(payload, ensure_ascii=False, default=str))
    except Exception:
        pass


def is_client_connected(client: Any) -> bool:
    """Return True when a Telegram client handle appears connected."""
    if client is None:
        return False
    checker = getattr(client, "is_connected", None)
    if callable(checker):
        try:
            return bool(checker())
        except Exception:
            return False
    return True


def pick_client(clients: Sequence[Any], shared_state: Any) -> Any:
    """Choose the first connected client candidate, falling back to shared_state.client."""
    for candidate in clients or ():
        if is_client_connected(candidate):
            return candidate
    fallback = getattr(shared_state, "client", None)
    return fallback if is_client_connected(fallback) else None


def pick_primary_client(clients: Sequence[Any], shared_state: Any) -> Any:
    """Prefer the main account client for DB sync/delete ops, falling back to candidate clients."""
    main_client = getattr(shared_state, "client", None)
    if is_client_connected(main_client):
        return main_client
    return pick_client(clients, shared_state)


def select_download_clients(clients: Sequence[Any], shared_state: Any) -> list[Any]:
    """Return unique connected clients for fallback downloads when TelegramClientHub is absent."""
    selected: list[Any] = []
    seen_ids: set[int] = set()
    for candidate in clients or ():
        if is_client_connected(candidate) and id(candidate) not in seen_ids:
            seen_ids.add(id(candidate))
            selected.append(candidate)
    if not selected:
        fallback = getattr(shared_state, "client", None)
        if is_client_connected(fallback):
            selected.append(fallback)
    return selected


def group_global_msg_ids(shared_state: Any, global_msg_ids: Sequence[int]) -> dict[int, list[int]]:
    """Decode 64-bit global message IDs and group raw IDs by Telegram group ID."""
    grouped: dict[int, list[int]] = defaultdict(list)
    for raw_global in global_msg_ids:
        try:
            g_idx, raw_id = utils.decode_global_msg_id(int(raw_global))
            target_gid = shared_state.get_telegram_group_id(g_idx)
        except Exception:
            continue
        if target_gid is not None and raw_id > 0:
            grouped[int(target_gid)].append(int(raw_id))
    return grouped


async def sync_cloud_db_confirmed(
    client: Any,
    shared_state: Any,
    health_logger: Optional[logging.Logger],
    event_prefix: str,
    **context: Any,
) -> bool:
    """Upload the current main_db snapshot to Telegram and return True only on confirmed success."""
    metadata_manager = getattr(shared_state, "metadata_manager", None)
    sync_fn = getattr(metadata_manager, "sync_db_to_cloud", None)
    if not callable(sync_fn) or not is_client_connected(client):
        log_health_event(
            health_logger,
            logging.WARNING,
            f"{event_prefix}_deferred_unsynced",
            reason="missing_sync_handler_or_client",
            **context,
        )
        return False
    try:
        synced = bool(
            await sync_fn(
                client,
                getattr(shared_state, "group_id", None),
                getattr(shared_state, "api_id", None),
            )
        )
    except Exception as exc:
        log_health_event(
            health_logger,
            logging.WARNING,
            f"{event_prefix}_cloud_sync_failed",
            error=str(exc),
            **context,
        )
        return False
    if not synced:
        log_health_event(
            health_logger,
            logging.WARNING,
            f"{event_prefix}_deferred_unsynced",
            **context,
        )
    return synced


async def delete_global_messages_best_effort(
    client: Any,
    shared_state: Any,
    global_msg_ids: Sequence[int],
    health_logger: Optional[logging.Logger],
    event_label: str,
) -> int:
    """Delete Telegram messages grouped by target group, returning count requested."""
    if not is_client_connected(client) or not global_msg_ids:
        return 0
    grouped = group_global_msg_ids(shared_state, global_msg_ids)
    deleted_count = 0
    for target_gid, raw_ids in grouped.items():
        unique_ids = list(dict.fromkeys(raw_ids))
        try:
            await telegram_comms.delete_messages_batched(client, target_gid, unique_ids)
            deleted_count += len(unique_ids)
        except Exception as exc:
            log_health_event(
                health_logger,
                logging.WARNING,
                f"{event_label}_failed",
                group_id=target_gid,
                count=len(unique_ids),
                error=str(exc),
            )
    return deleted_count


async def retire_messages_after_sync(
    primary_client: Any,
    shared_state: Any,
    state_store: Any,
    health_logger: Optional[logging.Logger],
    event_prefix: str,
    msg_ids: Sequence[int],
    **context: Any,
) -> bool:
    """Delete Telegram messages only after confirmed cloud DB sync; persist IDs otherwise."""
    unique_ids = list(dict.fromkeys(int(mid) for mid in msg_ids if int(mid) > 0))
    if not unique_ids:
        return True
    cloud_synced = await sync_cloud_db_confirmed(
        primary_client, shared_state, health_logger, event_prefix, obsolete_msg_ids=unique_ids, **context
    )
    if not cloud_synced:
        if state_store is not None and callable(getattr(state_store, "enqueue_deferred_msg_deletes", None)):
            state_store.enqueue_deferred_msg_deletes(unique_ids)
        return False
    await delete_global_messages_best_effort(
        primary_client, shared_state, unique_ids, health_logger, f"{event_prefix}_delete"
    )
    return True


async def download_global_payload(
    client: Any,
    shared_state: Any,
    global_msg_id: int,
    expected_hash: str,
    *,
    priority: Any = None,
    source: str = "health",
    cancel_group: Optional[str] = None,
    cancel_token: Any = None,
    file_id: Optional[int] = None,
    map_id: Optional[int] = None,
) -> Optional[bytes]:
    """Download and decrypt a single global-ID Telegram blob payload.

    Routes through ``shared_state.client_hub`` with ``OWNER_BOT_OR_MAIN`` and main-account
    fallback whenever a hub is wired, avoiding bot-to-bot ``MessageEmpty`` false positives.
    """
    hub = getattr(shared_state, "client_hub", None)
    if hub is not None and callable(getattr(hub, "execute", None)):
        from core_app.infrastructure.telegram.client_hub import ClientOp, ClientPriority, RoutingPolicy

        resolved_prio = priority if priority is not None else ClientPriority.P5_BACKGROUND_MAINTENANCE
        try:
            g_idx, raw_id = utils.decode_global_msg_id(int(global_msg_id))
            target_gid = shared_state.get_telegram_group_id(g_idx)
        except Exception:
            return None
        if target_gid is None:
            return None
        return await hub.execute(
            {
                "source": source,
                "priority": resolved_prio,
                "op": ClientOp.DOWNLOAD_BYTES,
                "target": {
                    "scope": "storage_group",
                    "group_id": int(target_gid),
                    "raw_msg_id": int(raw_id),
                },
                "routing": {
                    "policy": RoutingPolicy.OWNER_BOT_OR_MAIN,
                    "allow_main_fallback": True,
                },
                "payload": {
                    "encrypt_mode": "decrypt_chunk",
                    "crypto_hash": str(expected_hash or ""),
                },
                "observability": {
                    "file_id": file_id,
                    "map_id": map_id,
                    "cancel_group": cancel_group,
                    "cancel_token": cancel_token,
                    "tag": f"global_msg_id={global_msg_id}",
                },
            }
        )

    g_idx, raw_id = utils.decode_global_msg_id(int(global_msg_id))
    target_gid = shared_state.get_telegram_group_id(g_idx)
    if target_gid is None:
        return None
    fallback_client = pick_primary_client([client] if client is not None else (), shared_state) or client
    return await telegram_comms.download_data_as_bytes(
        fallback_client, target_gid, [raw_id], expected_hash
    )


def is_webp_bytes(data: Optional[bytes]) -> bool:
    """Return True when raw bytes carry a valid RIFF....WEBP header."""
    return data is not None and len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"


def flatten_and_encode_webp(pil_img: Any, max_dim: int = THUMB_MAX_DIM) -> Optional[bytes]:
    """Flatten transparency onto white, resize preserving aspect ratio, and encode WebP q=75."""
    from PIL import Image

    if pil_img.mode in ("RGBA", "LA") or (pil_img.mode == "P" and "transparency" in pil_img.info):
        rgba = pil_img.convert("RGBA")
        rgb = Image.new("RGB", rgba.size, (255, 255, 255))
        rgb.paste(rgba, mask=rgba.split()[3])
    else:
        rgb = pil_img.convert("RGB")
    rgb.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
    out = io.BytesIO()
    rgb.save(out, format="WEBP", quality=75, method=4)
    encoded = out.getvalue()
    return encoded if encoded else None


def encode_image_bytes_to_webp(raw_bytes: bytes, max_dim: int = THUMB_MAX_DIM) -> bytes:
    """Decode raw image bytes (JPEG/PNG/WebP/etc.) and encode a bounded WebP thumbnail."""
    from PIL import Image

    with Image.open(io.BytesIO(raw_bytes)) as img:
        encoded = flatten_and_encode_webp(img, max_dim=max_dim)
    if not encoded:
        raise ValueError("Encoded WebP thumbnail was empty.")
    return encoded


def ensure_webp_thumbnail(raw_bytes: bytes) -> Optional[bytes]:
    """Preserve valid WebP bytes as-is and transcode valid legacy JPEG/other thumbnails to WebP."""
    if not raw_bytes or not pack_codec.validate_thumbnail_bytes(raw_bytes):
        return None
    if is_webp_bytes(raw_bytes):
        return bytes(raw_bytes)
    try:
        return encode_image_bytes_to_webp(raw_bytes, max_dim=THUMB_MAX_DIM)
    except Exception:
        return None


def encode_pdf_bytes_to_webp(raw_bytes: bytes, max_dim: int = THUMB_MAX_DIM) -> bytes:
    """Render page 0 of a PDF payload into a bounded WebP thumbnail."""
    import fitz
    from PIL import Image

    doc = fitz.open(stream=raw_bytes, filetype="pdf")
    try:
        if len(doc) == 0:
            raise ValueError("PDF contains no pages.")
        page = doc[0]
        rect = page.rect
        scale = min(1.0, max_dim / max(rect.width, rect.height, 1.0)) if max(rect.width, rect.height) > max_dim else 1.0
        pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
        with Image.frombytes("RGB", (pix.width, pix.height), pix.samples) as img:
            encoded = flatten_and_encode_webp(img, max_dim=max_dim)
        if not encoded:
            raise ValueError("Encoded PDF WebP thumbnail was empty.")
        return encoded
    finally:
        doc.close()
