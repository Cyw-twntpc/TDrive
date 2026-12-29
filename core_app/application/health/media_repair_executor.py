"""Media health repair executors: legacy folder migration, thumbnails, and video previews."""

import asyncio
from collections import defaultdict
import inspect
import logging
import os
import time
from typing import Any, Mapping, Optional, Sequence
from urllib.parse import parse_qs, urlsplit

from core_app.application.file_system.thumbnail import pack_codec
from core_app.application.health._common import (
    THUMB_MAX_DIM,
    delete_global_messages_best_effort,
    download_global_payload,
    encode_image_bytes_to_webp,
    encode_pdf_bytes_to_webp,
    ensure_webp_thumbnail,
    is_client_connected,
    log_health_event,
    pick_primary_client,
    select_download_clients,
    sync_cloud_db_confirmed,
)
from core_app.core import crypto_handler, utils
from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository
from core_app.infrastructure.telegram import telegram_comms
from core_app.infrastructure.telegram.client_hub import ClientCancelledError, ClientOp, ClientPriority, RequestScope, RoutingPolicy
from core_app.migrations import (
    IMAGE_THUMBNAIL_EXTENSIONS,
    VIDEO_THUMBNAIL_EXTENSIONS,
    read_legacy_folder_thumbs_package,
)

logger = logging.getLogger(__name__)

_MAX_IMAGE_REPAIR_BYTES = 16 * 1024 * 1024
_MAX_PDF_REPAIR_BYTES = 16 * 1024 * 1024
_PREFIX_PROBE_BYTES = 4096


def _build_background_stream_url(stream_url: str) -> str:
    """Append readahead=0&background=1 so health probes avoid saturating streaming buffers."""
    if not stream_url:
        return ""
    query_keys = {k.lower() for k in parse_qs(urlsplit(stream_url).query)}
    extra: list[str] = []
    if "readahead" not in query_keys:
        extra.append("readahead=0")
    if "background" not in query_keys:
        extra.append("background=1")
    if not extra:
        return stream_url
    sep = "&" if "?" in stream_url else "?"
    return f"{stream_url}{sep}{'&'.join(extra)}"


def _cleanup_stream_resources(video_player: Any, stream_buffer: Any, content_id: int) -> None:
    """Best-effort cancel local proxy streams and readahead tasks for one repaired video."""
    if video_player is not None:
        cancel_streams = getattr(video_player, "cancel_streams", None)
        if callable(cancel_streams):
            try:
                cancel_streams(content_id)
            except Exception as exc:
                logger.debug("Health stream cleanup failed for file_id=%s: %s", content_id, exc)
    if stream_buffer is not None:
        cancel_readaheads = getattr(stream_buffer, "cancel_readaheads", None)
        if callable(cancel_readaheads):
            try:
                cancel_readaheads(content_id)
            except Exception as exc:
                logger.debug("Health readahead cleanup failed for file_id=%s: %s", content_id, exc)


def _supports_hub_kwargs(fn: Any) -> bool:
    """Return True when ``fn`` accepts ``priority`` and ``cancel_group`` keyword arguments."""
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return "priority" in params and "cancel_group" in params


def _positive_int_or_none(value: Any) -> Optional[int]:
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


async def _prefetch_chunks_by_file_id(
    client: Any,
    shared_state: Any,
    file_rows: Sequence[Mapping[str, Any]],
    *,
    priority: Any = None,
    cancel_group: Optional[str] = None,
) -> dict[int, list[list[Any]]]:
    """Batch-fetch chunk lists for encrypted non-forwarded repair candidates."""
    metadata_manager = getattr(shared_state, "metadata_manager", None)
    if metadata_manager is None:
        return {}
    fids = list(
        dict.fromkeys(
            int(row["file_id"])
            for row in file_rows
            if not row.get("forward_key") and row.get("file_id") is not None
        )
    )
    if len(fids) < 2:
        return {}
    mm_dict = getattr(metadata_manager, "__dict__", None)
    has_batch = (
        (isinstance(mm_dict, dict) and "get_files_chunks_batch" in mm_dict)
        or any("get_files_chunks_batch" in getattr(cls, "__dict__", {}) for cls in type(metadata_manager).__mro__)
    )
    batch_fn = getattr(metadata_manager, "get_files_chunks_batch", None) if has_batch else None
    if not callable(batch_fn):
        return {}
    try:
        extra_kwargs: dict[str, Any] = {}
        if _supports_hub_kwargs(batch_fn):
            if priority is not None:
                extra_kwargs["priority"] = priority
            if cancel_group is not None:
                extra_kwargs["cancel_group"] = cancel_group
        res = await batch_fn(client, getattr(shared_state, "api_id", None), fids, **extra_kwargs)
        return res if isinstance(res, dict) else {}
    except (asyncio.CancelledError, ClientCancelledError):
        raise
    except Exception as exc:
        logger.debug("Batch chunk prefetch failed in media repair (%d files): %s", len(fids), exc)
        return {}


async def _download_file_bytes_for_repair(
    client: Any,
    shared_state: Any,
    main_db: Any,
    file_row: Mapping[str, Any],
    *,
    max_bytes: int,
    prefix_only: bool = False,
    prefetched_chunks_by_fid: Optional[Mapping[int, list[list[Any]]]] = None,
    priority: Any = None,
    cancel_group: Optional[str] = None,
    source: str = "health.media_repair",
) -> Optional[bytes]:
    """Download full small-file bytes or a leading prefix for media repair/classification."""
    del main_db
    content_id = int(file_row["file_id"])
    map_id = _positive_int_or_none(file_row.get("map_id"))
    file_hash = str(file_row.get("hash") or "")
    file_size = int(file_row.get("size") or 0)
    forward_key = file_row.get("forward_key")
    resolved_prio = priority if priority is not None else ClientPriority.P5_BACKGROUND_MAINTENANCE
    hub = getattr(shared_state, "client_hub", None)

    if forward_key:
        from core_app.infrastructure.database.forward_db import (
            ForwardDatabaseConnection,
            ForwardRepository,
        )

        def _load_fwd():
            return ForwardRepository(ForwardDatabaseConnection()).get_media_by_key(str(forward_key))

        rec = await asyncio.to_thread(_load_fwd)
        if not rec:
            return None
        channel_id = int(rec["telegram_channel_id"])
        fwd_msg_id = int(rec["forward_msg_id"])
        if (
            hub is not None
            and callable(getattr(hub, "open_stream", None))
            and callable(getattr(hub, "execute", None))
        ):
            if prefix_only:
                handle = await hub.open_stream(
                    {
                        "source": source,
                        "priority": resolved_prio,
                        "op": ClientOp.OPEN_STREAM,
                        "target": {
                            "scope": RequestScope.FORWARDED_CHANNEL,
                            "channel_id": channel_id,
                            "raw_msg_id": fwd_msg_id,
                        },
                        "routing": {
                            "policy": RoutingPolicy.MAIN_ONLY,
                            "allow_worker_bots": False,
                        },
                        "payload": {
                            "request_size": _PREFIX_PROBE_BYTES,
                        },
                        "traffic": {"trigger_bg_throttle": False},
                        "observability": {
                            "file_id": content_id,
                            "map_id": map_id,
                            "cancel_group": cancel_group,
                        },
                    }
                )
                buf = bytearray()
                async with handle:
                    async for chunk in handle:
                        if chunk:
                            buf.extend(bytes(chunk))
                            if len(buf) >= _PREFIX_PROBE_BYTES:
                                break
                return bytes(buf[:_PREFIX_PROBE_BYTES]) if buf else None

            if file_size > max_bytes:
                return None
            raw = await hub.execute(
                {
                    "source": source,
                    "priority": resolved_prio,
                    "op": ClientOp.DOWNLOAD_BYTES,
                    "target": {
                        "scope": RequestScope.FORWARDED_CHANNEL,
                        "channel_id": channel_id,
                        "raw_msg_id": fwd_msg_id,
                    },
                    "routing": {
                        "policy": RoutingPolicy.MAIN_ONLY,
                        "allow_worker_bots": False,
                    },
                    "payload": {
                        "max_bytes": max_bytes,
                    },
                    "traffic": {"trigger_bg_throttle": False},
                    "observability": {
                        "file_id": content_id,
                        "map_id": map_id,
                        "cancel_group": cancel_group,
                    },
                }
            )
            return bytes(raw) if isinstance(raw, (bytes, bytearray)) and raw else None

        fwd_client = pick_primary_client([client] if client is not None else (), shared_state) or client
        msgs = await fwd_client.get_messages(channel_id, ids=fwd_msg_id)
        msg = msgs[0] if isinstance(msgs, (list, tuple)) and msgs else msgs
        if not msg or not getattr(msg, "media", None):
            return None
        if prefix_only and callable(getattr(fwd_client, "iter_download", None)):
            buf = bytearray()
            stream = fwd_client.iter_download(msg.media, request_size=_PREFIX_PROBE_BYTES)
            try:
                async for chunk in stream:
                    if chunk:
                        buf.extend(bytes(chunk))
                        if len(buf) >= _PREFIX_PROBE_BYTES:
                            break
            finally:
                if hasattr(stream, "aclose"):
                    await stream.aclose()
                elif hasattr(stream, "close"):
                    await stream.close()
            return bytes(buf[:_PREFIX_PROBE_BYTES]) if buf else None
        if file_size > max_bytes:
            return None
        raw = await fwd_client.download_media(msg, file=bytes)
        return bytes(raw) if isinstance(raw, (bytes, bytearray)) and raw else None

    if not prefix_only and file_size > max_bytes:
        return None
    metadata_manager = getattr(shared_state, "metadata_manager", None)
    if metadata_manager is None:
        return None
    if prefetched_chunks_by_fid is not None and content_id in prefetched_chunks_by_fid:
        chunks = prefetched_chunks_by_fid[content_id]
    else:
        get_chunks_fn = metadata_manager.get_file_chunks
        chunk_kwargs: dict[str, Any] = {}
        if _supports_hub_kwargs(get_chunks_fn):
            chunk_kwargs["priority"] = resolved_prio
            if cancel_group is not None:
                chunk_kwargs["cancel_group"] = cancel_group
        chunks = await get_chunks_fn(
            client, getattr(shared_state, "api_id", None), content_id, **chunk_kwargs
        )
    if not chunks:
        return None
    if prefix_only:
        first = chunks[0]
        raw_chunk = await download_global_payload(
            client,
            shared_state,
            int(first[1]),
            str(first[2] or file_hash),
            priority=resolved_prio,
            cancel_group=cancel_group,
            source=source,
            file_id=content_id,
            map_id=map_id,
        )
        return bytes(raw_chunk[:_PREFIX_PROBE_BYTES]) if raw_chunk else None

    if len(chunks) == 1:
        raw_data = await download_global_payload(
            client,
            shared_state,
            int(chunks[0][1]),
            file_hash,
            priority=resolved_prio,
            cancel_group=cancel_group,
            source=source,
            file_id=content_id,
            map_id=map_id,
        )
        return bytes(raw_data) if raw_data else None

    combined = bytearray()
    for chunk in chunks:
        part = await download_global_payload(
            client,
            shared_state,
            int(chunk[1]),
            str(chunk[2] or file_hash),
            priority=resolved_prio,
            cancel_group=cancel_group,
            source=source,
            file_id=content_id,
            map_id=map_id,
        )
        if not part:
            return None
        combined.extend(part)
        if len(combined) > max_bytes:
            return None
    return bytes(combined) if combined else None


def _load_legacy_folder_packages(main_db: Any, folder_ids: Sequence[int]) -> dict[int, dict[str, Any]]:
    """Query legacy thumbs_db_msg_id and thumbs_db_hash rows for source folders."""
    ids = list(dict.fromkeys(int(fid) for fid in folder_ids if fid is not None))
    if not ids:
        return {}
    result: dict[int, dict[str, Any]] = {}
    with main_db.locked_connection() as conn:
        for i in range(0, len(ids), 900):
            batch = ids[i:i + 900]
            placeholders = ",".join("?" for _ in batch)
            rows = conn.execute(
                f"SELECT id, thumbs_db_msg_id, thumbs_db_hash FROM folders "
                f"WHERE id IN ({placeholders}) AND thumbs_db_msg_id IS NOT NULL AND thumbs_db_msg_id != 0",
                batch,
            ).fetchall()
            for row in rows:
                result[int(row["id"])] = {
                    "id": int(row["id"]),
                    "thumbs_db_msg_id": int(row["thumbs_db_msg_id"]),
                    "thumbs_db_hash": row["thumbs_db_hash"],
                }
    return result


async def _retire_messages_after_sync(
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


async def migrate_legacy_folder_thumbs_batch(
    main_db: Any,
    preview_cache: Any,
    pack_publisher: Any,
    shared_state: Any,
    clients: Sequence[Any],
    file_rows: Sequence[Mapping[str, Any]],
    state_store: Any,
    health_logger: Optional[logging.Logger],
    *,
    fallback_rows: Optional[list[Mapping[str, Any]]] = None,
    priority: Any = None,
    cancel_group: Optional[str] = None,
    source: str = "health.legacy_thumb",
) -> dict[str, int]:
    """Upgrade legacy folder thumbs.db entries to immutable WebP packs and clean obsolete packages."""
    stats = {"migrated": 0, "failed": 0, "cleaned_folders": 0}
    if not file_rows or pack_publisher is None:
        return stats
    primary_client = pick_primary_client(clients, shared_state)
    download_clients = select_download_clients(clients, shared_state)
    if not is_client_connected(primary_client):
        return stats

    by_folder: dict[int, list[Mapping[str, Any]]] = defaultdict(list)
    for row in file_rows:
        src_folder_id = row.get("thumb_src_folder_id") or row.get("folder_id")
        if src_folder_id is None:
            continue
        by_folder[int(src_folder_id)].append(row)
    if not by_folder:
        return stats

    folder_packages = await asyncio.to_thread(_load_legacy_folder_packages, main_db, list(by_folder.keys()))
    collected_webp: dict[int, bytes] = {}
    fid_to_hash: dict[int, str] = {}
    touched_folders: list[int] = []
    now = time.time()

    for idx, (src_folder_id, rows) in enumerate(by_folder.items()):
        wanted_ids = [int(r["file_id"]) for r in rows]
        cached = (
            await asyncio.to_thread(preview_cache.get_thumbnails_batch, wanted_ids)
            if preview_cache
            else {}
        )
        missing_rows: list[Mapping[str, Any]] = []
        for row in rows:
            fid = int(row["file_id"])
            fid_to_hash[fid] = str(row.get("hash") or "")
            raw = cached.get(fid)
            webp = ensure_webp_thumbnail(raw) if raw else None
            if webp:
                collected_webp[fid] = webp
            else:
                missing_rows.append(row)

        if missing_rows:
            pkg = folder_packages.get(src_folder_id)
            if not pkg:
                if fallback_rows is not None:
                    fallback_rows.extend(missing_rows)
                else:
                    stats["failed"] += len(missing_rows)
                    for row in missing_rows:
                        if state_store is not None:
                            state_store.record_transient_failure(
                                "thumbnail", fid_to_hash[int(row["file_id"])], "missing_legacy_folder_pkg", now
                            )
                continue
            dl_client = (
                primary_client
                if getattr(shared_state, "client_hub", None) is not None
                else (download_clients[idx % len(download_clients)] if download_clients else primary_client)
            )
            db_bytes = await download_global_payload(
                dl_client,
                shared_state,
                pkg["thumbs_db_msg_id"],
                str(pkg.get("thumbs_db_hash") or ""),
                priority=priority,
                cancel_group=cancel_group,
                source=source,
            )
            legacy_map = (
                await asyncio.to_thread(read_legacy_folder_thumbs_package, db_bytes)
                if db_bytes
                else {}
            )
            for row in missing_rows:
                fid = int(row["file_id"])
                raw = legacy_map.get(fid)
                webp = ensure_webp_thumbnail(raw) if raw else None
                if webp:
                    collected_webp[fid] = webp
                elif fallback_rows is not None:
                    fallback_rows.append(row)
                else:
                    stats["failed"] += 1
                    if state_store is not None:
                        state_store.record_transient_failure(
                            "thumbnail", fid_to_hash[fid], "missing_entry_in_legacy_pkg", now
                        )
        touched_folders.append(src_folder_id)

    if not collected_webp:
        return stats

    persisted = await pack_publisher.publish_thumbnails(primary_client, collected_webp, sync_cloud_db=False)
    stats["migrated"] = len(persisted)
    if state_store is not None:
        for fid in persisted:
            state_store.clear_item_issue("thumbnail", fid_to_hash.get(fid, ""))

    if persisted and touched_folders:
        file_repo = FileRepository(main_db)
        obsolete_msg_ids = await asyncio.to_thread(
            file_repo.clear_legacy_folder_thumbs_if_migrated, touched_folders
        )
        if obsolete_msg_ids:
            deleted = await _retire_messages_after_sync(
                primary_client,
                shared_state,
                state_store,
                health_logger,
                "legacy_folder_thumbs",
                obsolete_msg_ids,
                folder_ids=touched_folders,
            )
            if deleted:
                stats["cleaned_folders"] = len(obsolete_msg_ids)
                log_health_event(
                    health_logger,
                    logging.INFO,
                    "legacy_folder_thumbs_cleaned",
                    folder_ids=touched_folders,
                    deleted_msg_ids=obsolete_msg_ids,
                )
    return stats


def _encode_image_or_pdf(ext: str, raw_bytes: bytes) -> bytes:
    """Encode raw image or PDF bytes into a 400px WebP thumbnail."""
    if ext == ".pdf":
        return encode_pdf_bytes_to_webp(raw_bytes, max_dim=THUMB_MAX_DIM)
    return encode_image_bytes_to_webp(raw_bytes, max_dim=THUMB_MAX_DIM)


async def _ensure_video_streamer_ready(video_player: Any) -> bool:
    """Start VideoStreamer if needed and report whether its localhost port is usable."""
    if video_player is None:
        return False
    if not getattr(video_player, "runner", None) and callable(getattr(video_player, "start", None)):
        try:
            await video_player.start()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("Health video streamer start skipped: %s", exc)
            return False
    return bool(getattr(video_player, "port", None))


async def _handle_decode_failure(
    state_store: Any,
    health_logger: Optional[logging.Logger],
    kind: str,
    file_id: int,
    file_hash: str,
    ext: str,
    raw_prefix: bytes,
    exc: Optional[BaseException],
    now: float,
) -> str:
    """Classify a media decode failure into non_media vs transient backoff."""
    is_non_media = pack_codec.classify_media_decode_failure(raw_prefix, ext, exc)
    reason = f"{type(exc).__name__}: {exc}" if exc is not None else "decode_returned_empty"
    if is_non_media:
        if state_store is not None:
            state_store.record_non_media(kind, file_hash, reason, now)
        log_health_event(
            health_logger,
            logging.WARNING,
            "media_classified_non_media",
            kind=kind,
            file_id=file_id,
            ext=ext,
            reason=reason,
        )
        return "non_media"
    if state_store is not None:
        state_store.record_transient_failure(kind, file_hash, reason, now)
    return "failed"


async def repair_missing_thumbnails_batch(
    main_db: Any,
    preview_cache: Any,
    pack_publisher: Any,
    stream_buffer: Any,
    video_player: Any,
    shared_state: Any,
    clients: Sequence[Any],
    file_rows: Sequence[Mapping[str, Any]],
    state_store: Any,
    health_logger: Optional[logging.Logger],
    *,
    immediate_local_only: bool = False,
    priority: Any = None,
    cancel_group: Optional[str] = None,
    source: str = "health.media_repair",
) -> dict[str, int]:
    """Generate missing/corrupt 400px WebP thumbnails and publish them into TDTP packs."""
    del preview_cache
    stats = {"repaired": 0, "non_media": 0, "failed": 0, "skipped": 0}
    if not file_rows:
        return stats
    primary_client = pick_primary_client(clients, shared_state)
    download_clients = select_download_clients(clients, shared_state)
    if not is_client_connected(primary_client):
        return stats

    from core_app.application.file_system.thumbnail.video_generator import VideoThumbnailGenerator

    now = time.time()
    generated: dict[int, bytes] = {}
    fid_to_hash: dict[int, str] = {}

    eligible_static_rows = [
        row
        for row in file_rows
        if not row.get("forward_key")
        and not (state_store is not None and state_store.is_item_skipped("thumbnail", str(row.get("hash") or ""), now))
        and (
            os.path.splitext(str(row.get("name") or ""))[1].lower() in IMAGE_THUMBNAIL_EXTENSIONS
            or os.path.splitext(str(row.get("name") or ""))[1].lower() == ".pdf"
        )
    ]
    prefetched_chunks_by_fid = await _prefetch_chunks_by_file_id(
        primary_client,
        shared_state,
        eligible_static_rows,
        priority=priority,
        cancel_group=cancel_group,
    )

    for idx, row in enumerate(file_rows):
        fid = int(row["file_id"])
        file_hash = str(row.get("hash") or "")
        ext = os.path.splitext(str(row.get("name") or ""))[1].lower()
        if state_store is not None and state_store.is_item_skipped("thumbnail", file_hash, now):
            stats["skipped"] += 1
            continue
        if ext not in IMAGE_THUMBNAIL_EXTENSIONS and ext not in VIDEO_THUMBNAIL_EXTENSIONS and ext != ".pdf":
            stats["skipped"] += 1
            continue

        fid_to_hash[fid] = file_hash
        dl_client = (
            primary_client
            if getattr(shared_state, "client_hub", None) is not None
            else (download_clients[idx % len(download_clients)] if download_clients else primary_client)
        )
        try:
            thumb_bytes: Optional[bytes] = None
            raw_prefix = b""
            decode_exc: Optional[BaseException] = None

            if ext in VIDEO_THUMBNAIL_EXTENSIONS:
                if not await _ensure_video_streamer_ready(video_player):
                    stats["failed"] += 1
                    continue
                map_id = int(row["map_id"])
                stream_url = _build_background_stream_url(video_player.get_stream_url(map_id))
                if not stream_url:
                    stats["failed"] += 1
                    continue
                try:
                    thumb_bytes = await asyncio.to_thread(VideoThumbnailGenerator.generate, stream_url)
                except (asyncio.CancelledError, ClientCancelledError):
                    raise
                except Exception as exc:
                    decode_exc = exc
                finally:
                    _cleanup_stream_resources(video_player, stream_buffer, fid)
                if not thumb_bytes:
                    probed = await _download_file_bytes_for_repair(
                        dl_client,
                        shared_state,
                        main_db,
                        row,
                        max_bytes=_PREFIX_PROBE_BYTES,
                        prefix_only=True,
                        priority=priority,
                        cancel_group=cancel_group,
                        source=source,
                    )
                    raw_prefix = probed or b""
            else:
                max_bytes = _MAX_PDF_REPAIR_BYTES if ext == ".pdf" else _MAX_IMAGE_REPAIR_BYTES
                raw_data = await _download_file_bytes_for_repair(
                    dl_client,
                    shared_state,
                    main_db,
                    row,
                    max_bytes=max_bytes,
                    prefix_only=False,
                    prefetched_chunks_by_fid=prefetched_chunks_by_fid,
                    priority=priority,
                    cancel_group=cancel_group,
                    source=source,
                )
                if not raw_data:
                    if state_store is not None:
                        state_store.record_transient_failure("thumbnail", file_hash, "download_failed_or_too_large", now)
                    stats["failed"] += 1
                    continue
                raw_prefix = raw_data[:_PREFIX_PROBE_BYTES]
                try:
                    thumb_bytes = await asyncio.to_thread(_encode_image_or_pdf, ext, raw_data)
                except Exception as exc:
                    decode_exc = exc

            if not thumb_bytes or not pack_codec.validate_thumbnail_bytes(thumb_bytes):
                outcome = await _handle_decode_failure(
                    state_store, health_logger, "thumbnail", fid, file_hash, ext, raw_prefix, decode_exc, now
                )
                stats[outcome] += 1
                continue

            if immediate_local_only and pack_publisher is not None:
                await pack_publisher.enqueue_buffered_thumbnail(fid, thumb_bytes)
                stats["repaired"] += 1
                if state_store is not None:
                    state_store.clear_item_issue("thumbnail", file_hash)
            else:
                generated[fid] = thumb_bytes
        except (asyncio.CancelledError, ClientCancelledError):
            raise
        except Exception as exc:
            if state_store is not None:
                state_store.record_transient_failure("thumbnail", file_hash, str(exc), now)
            stats["failed"] += 1

    if generated and pack_publisher is not None:
        persisted = await pack_publisher.publish_thumbnails(primary_client, generated, sync_cloud_db=False)
        stats["repaired"] += len(persisted)
        for fid in generated:
            if fid in persisted:
                if state_store is not None:
                    state_store.clear_item_issue("thumbnail", fid_to_hash.get(fid, ""))
            else:
                stats["failed"] += 1
                if state_store is not None:
                    state_store.record_transient_failure("thumbnail", fid_to_hash.get(fid, ""), "pack_publish_failed", now)
    return stats


def _update_video_preview_db_row(
    main_db: Any,
    file_id: int,
    preview_msg_id: int,
    preview_hash: str,
    preview_ver: int,
) -> int:
    """Persist new Animated WebP preview coordinates without prematurely setting has_thumb."""
    with main_db.batch_write():
        with main_db.transaction() as conn:
            cur = conn.cursor()
            sql = "UPDATE files SET preview_msg_id = ?, preview_hash = ?, preview_ver = ? WHERE id = ?"
            params = (int(preview_msg_id), str(preview_hash), int(preview_ver), int(file_id))
            if hasattr(main_db, "_execute_write"):
                main_db._execute_write(cur, sql, params, score=2)
            else:
                cur.execute(sql, params)
            return int(cur.rowcount or 0)


def _is_preview_msg_still_referenced(main_db: Any, preview_msg_id: int) -> bool:
    """Return True if any files row still points at preview_msg_id."""
    with main_db.locked_connection() as conn:
        row = conn.execute(
            "SELECT 1 FROM files WHERE preview_msg_id = ? LIMIT 1",
            (int(preview_msg_id),),
        ).fetchone()
    return row is not None


async def repair_video_previews_batch(
    main_db: Any,
    preview_cache: Any,
    pack_publisher: Any,
    stream_buffer: Any,
    video_player: Any,
    shared_state: Any,
    clients: Sequence[Any],
    file_rows: Sequence[Mapping[str, Any]],
    state_store: Any,
    health_logger: Optional[logging.Logger],
    *,
    priority: Any = None,
    cancel_group: Optional[str] = None,
    source: str = "health.media_repair",
) -> dict[str, int]:
    """Repair missing or legacy (< v2) Animated WebP video previews and missing static covers."""
    stats = {"repaired": 0, "non_media": 0, "failed": 0, "skipped": 0}
    if not file_rows:
        return stats
    primary_client = pick_primary_client(clients, shared_state)
    download_clients = select_download_clients(clients, shared_state)
    if not is_client_connected(primary_client):
        return stats
    if not await _ensure_video_streamer_ready(video_player):
        return stats

    from core_app.application.file_system.thumbnail.video_generator import (
        VIDEO_PREVIEW_SPEC_VERSION,
        VideoThumbnailGenerator,
    )

    now = time.time()
    covers_to_publish: dict[int, bytes] = {}
    cover_hashes: dict[int, str] = {}
    pending_old_preview_deletes: list[int] = []

    for idx, row in enumerate(file_rows):
        fid = int(row["file_id"])
        file_hash = str(row.get("hash") or "")
        ext = os.path.splitext(str(row.get("name") or ""))[1].lower()
        if row.get("forward_key"):
            stats["skipped"] += 1
            continue
        if ext not in VIDEO_THUMBNAIL_EXTENSIONS:
            stats["skipped"] += 1
            continue
        if state_store is not None and state_store.is_item_skipped("video_preview", file_hash, now):
            stats["skipped"] += 1
            continue

        map_id = int(row["map_id"])
        old_preview_msg_id = row.get("preview_msg_id")
        stream_url = _build_background_stream_url(video_player.get_stream_url(map_id))
        if not stream_url:
            stats["failed"] += 1
            continue

        thumb_bytes: Optional[bytes] = None
        preview_webp: Optional[bytes] = None
        decode_exc: Optional[BaseException] = None
        try:
            thumb_bytes, preview_webp = await asyncio.to_thread(
                VideoThumbnailGenerator.generate_with_preview, stream_url
            )
        except (asyncio.CancelledError, ClientCancelledError):
            raise
        except Exception as exc:
            decode_exc = exc
        finally:
            _cleanup_stream_resources(video_player, stream_buffer, fid)

        if not preview_webp and not thumb_bytes:
            dl_client = (
                primary_client
                if getattr(shared_state, "client_hub", None) is not None
                else (download_clients[idx % len(download_clients)] if download_clients else primary_client)
            )
            probed = await _download_file_bytes_for_repair(
                dl_client,
                shared_state,
                main_db,
                row,
                max_bytes=_PREFIX_PROBE_BYTES,
                prefix_only=True,
                priority=priority,
                cancel_group=cancel_group,
                source=source,
            )
            outcome = await _handle_decode_failure(
                state_store, health_logger, "video_preview", fid, file_hash, ext, probed or b"", decode_exc, now
            )
            stats[outcome] += 1
            continue

        if thumb_bytes and pack_codec.validate_thumbnail_bytes(thumb_bytes):
            covers_to_publish[fid] = thumb_bytes
            cover_hashes[fid] = file_hash

        if not preview_webp:
            stats["failed"] += 1
            if state_store is not None:
                state_store.record_transient_failure("video_preview", file_hash, "preview_strip_empty", now)
            continue

        try:
            preview_hash = await asyncio.to_thread(crypto_handler.hash_bytes, preview_webp)
            group_index, target_gid = utils.get_upload_target(
                shared_state, getattr(shared_state, "group_id", None)
            )
            if not target_gid:
                stats["failed"] += 1
                continue
            upload_info = await telegram_comms.upload_data_as_file(
                primary_client, target_gid, preview_webp, preview_hash
            )
            if not upload_info:
                stats["failed"] += 1
                if state_store is not None:
                    state_store.record_transient_failure("video_preview", file_hash, "upload_returned_empty", now)
                continue
            new_preview_msg_id = utils.encode_global_msg_id(group_index, int(upload_info[0][1]))
            shared_state.current_group_msg_count += len(upload_info)
            await telegram_comms.check_and_rotate_group_if_needed(shared_state)

            await asyncio.to_thread(
                _update_video_preview_db_row,
                main_db,
                fid,
                new_preview_msg_id,
                preview_hash,
                VIDEO_PREVIEW_SPEC_VERSION,
            )
            if preview_cache is not None and callable(getattr(preview_cache, "put", None)):
                await asyncio.to_thread(
                    preview_cache.put,
                    fid,
                    preview_webp,
                    "video_preview",
                    file_hash,
                    len(preview_webp),
                    None,
                    False,
                )
            if old_preview_msg_id is not None and int(old_preview_msg_id) != int(new_preview_msg_id):
                still_used = await asyncio.to_thread(_is_preview_msg_still_referenced, main_db, int(old_preview_msg_id))
                if not still_used:
                    pending_old_preview_deletes.append(int(old_preview_msg_id))
            if state_store is not None:
                state_store.clear_item_issue("video_preview", file_hash)
            stats["repaired"] += 1
        except (asyncio.CancelledError, ClientCancelledError):
            raise
        except Exception as exc:
            stats["failed"] += 1
            if state_store is not None:
                state_store.record_transient_failure("video_preview", file_hash, str(exc), now)

    if covers_to_publish and pack_publisher is not None:
        persisted = await pack_publisher.publish_thumbnails(primary_client, covers_to_publish, sync_cloud_db=False)
        for fid in persisted:
            if state_store is not None:
                state_store.clear_item_issue("thumbnail", cover_hashes.get(fid, ""))

    if pending_old_preview_deletes:
        await _retire_messages_after_sync(
            primary_client,
            shared_state,
            state_store,
            health_logger,
            "video_preview_old",
            pending_old_preview_deletes,
        )
    return stats
