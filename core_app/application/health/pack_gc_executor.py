"""Immutable TDTP thumbnail pack GC, compaction, and deferred Telegram deletion."""

import asyncio
import logging
from typing import Any, Mapping, Optional, Sequence

from core_app.application.file_system.thumbnail import pack_codec
from core_app.application.health._common import (
    delete_global_messages_best_effort,
    download_global_payload,
    ensure_webp_thumbnail,
    is_client_connected,
    log_health_event,
    pick_primary_client,
    select_download_clients,
    sync_cloud_db_confirmed,
)
from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository

_DEAD_RATIO_COMPACT_THRESHOLD = 0.50


def _load_surviving_pack_file_ids(main_db: Any, pack_msg_id: int) -> list[int]:
    """Return file IDs currently referencing the specified thumb_pack_msg_id."""
    with main_db.locked_connection() as conn:
        rows = conn.execute(
            "SELECT id FROM files WHERE thumb_pack_msg_id = ? ORDER BY id ASC",
            (int(pack_msg_id),),
        ).fetchall()
    return [int(row["id"]) for row in rows]


async def _load_surviving_blobs_for_pack(
    download_client: Any,
    shared_state: Any,
    main_db: Any,
    preview_cache: Any,
    pack_info: Mapping[str, Any],
) -> tuple[dict[int, bytes], bool]:
    """Gather surviving thumbnail blobs from local cache first, falling back to one pack download."""
    pack_msg_id = int(pack_info["msg_id"])
    surviving_ids = await asyncio.to_thread(_load_surviving_pack_file_ids, main_db, pack_msg_id)
    if not surviving_ids:
        return {}, True

    cached = (
        await asyncio.to_thread(preview_cache.get_thumbnails_batch, surviving_ids)
        if preview_cache
        else {}
    )
    collected: dict[int, bytes] = {}
    missing_ids: list[int] = []
    for fid in surviving_ids:
        raw = cached.get(fid)
        valid_webp = ensure_webp_thumbnail(raw) if raw else None
        if valid_webp:
            collected[fid] = valid_webp
        else:
            missing_ids.append(fid)

    if not missing_ids:
        return collected, True

    hub = getattr(shared_state, "client_hub", None)
    if hub is None and not is_client_connected(download_client):
        return {}, False
    pack_bytes = await download_global_payload(
        download_client,
        shared_state,
        pack_msg_id,
        str(pack_info.get("pack_hash") or ""),
        source="health.pack_gc",
    )
    if not pack_bytes:
        return {}, False
    try:
        decoded = await asyncio.to_thread(pack_codec.decode_pack_all, pack_bytes)
    except ValueError:
        return {}, False

    for fid in missing_ids:
        raw = decoded.get(fid)
        valid_webp = ensure_webp_thumbnail(raw) if raw else None
        if valid_webp:
            collected[fid] = valid_webp
    # Only retire the old pack when every surviving file ID was successfully loaded.
    return collected, len(collected) == len(surviving_ids)


async def compact_or_delete_packs(
    main_db: Any,
    preview_cache: Any,
    pack_publisher: Any,
    shared_state: Any,
    clients: Sequence[Any],
    pack_msg_ids: Sequence[int],
    health_logger: Optional[logging.Logger],
    *,
    max_compactions: int = 2,
    deferred_pack_ids: Optional[list[int]] = None,
) -> dict[str, int]:
    """Delete empty thumbnail packs and lazily compact packs exceeding 50% dead bytes.

    Both empty-pack deletions and compacted-pack retirements require a confirmed cloud
    DB snapshot sync before deleting Telegram messages so no device observes dangling IDs.
    """
    stats = {"deleted_empty": 0, "compacted": 0, "skipped": 0, "failed": 0}
    target_ids = list(dict.fromkeys(int(mid) for mid in (pack_msg_ids or []) if int(mid) > 0))
    if not target_ids:
        return stats

    file_repo = FileRepository(main_db)
    liveness = await asyncio.to_thread(file_repo.compute_pack_liveness, target_ids)
    if not liveness:
        return stats

    def _defer(ids: Sequence[int]) -> None:
        if deferred_pack_ids is None:
            return
        for raw_id in ids:
            mid = int(raw_id)
            if mid > 0 and mid not in deferred_pack_ids:
                deferred_pack_ids.append(mid)

    primary_client = pick_primary_client(clients, shared_state)
    download_clients = select_download_clients(clients, shared_state)
    empty_packs = [item for item in liveness if int(item["live_entries"]) == 0]
    all_compact_candidates = [
        item
        for item in liveness
        if int(item["live_entries"]) > 0 and float(item["dead_ratio"]) > _DEAD_RATIO_COMPACT_THRESHOLD
    ]
    compact_cap = max(0, int(max_compactions))
    compact_candidates = all_compact_candidates[:compact_cap]
    overflow_compact_ids = [int(item["msg_id"]) for item in all_compact_candidates[compact_cap:]]
    if overflow_compact_ids:
        _defer(overflow_compact_ids)
    stats["skipped"] = len(liveness) - len(empty_packs) - len(compact_candidates)

    empty_ids = [int(item["msg_id"]) for item in empty_packs]
    retirable_old_ids: list[int] = []
    persisted_count = 0

    if empty_ids and not is_client_connected(primary_client):
        stats["failed"] += len(empty_ids)
        _defer(empty_ids)
        empty_ids = []

    if compact_candidates:
        if not is_client_connected(primary_client) or pack_publisher is None:
            stats["failed"] += len(compact_candidates)
            _defer([int(item["msg_id"]) for item in compact_candidates])
        else:
            async def _fetch_one(idx: int, item: Mapping[str, Any]):
                dl_client = primary_client if getattr(shared_state, "client_hub", None) is not None else (
                    download_clients[idx % len(download_clients)] if download_clients else primary_client
                )
                blobs, complete = await _load_surviving_blobs_for_pack(
                    dl_client, shared_state, main_db, preview_cache, item
                )
                return item, blobs, complete

            load_results = await asyncio.gather(
                *(_fetch_one(idx, item) for idx, item in enumerate(compact_candidates)),
                return_exceptions=True,
            )
            merged_thumbs: dict[int, bytes] = {}
            pack_to_fids: dict[int, list[int]] = {}
            for item, res in zip(compact_candidates, load_results):
                old_id = int(item["msg_id"])
                if isinstance(res, BaseException):
                    stats["failed"] += 1
                    _defer([old_id])
                    log_health_event(
                        health_logger,
                        logging.WARNING,
                        "pack_compact_load_error",
                        pack_msg_id=old_id,
                        error=str(res),
                    )
                    continue
                _, blobs, complete = res
                if not complete or not blobs:
                    stats["failed"] += 1
                    _defer([old_id])
                    log_health_event(
                        health_logger,
                        logging.WARNING,
                        "pack_compact_load_failed",
                        pack_msg_id=old_id,
                        dead_ratio=round(float(item["dead_ratio"]), 4),
                    )
                    continue
                pack_to_fids[old_id] = list(blobs.keys())
                merged_thumbs.update(blobs)

            if pack_to_fids and merged_thumbs:
                persisted = await pack_publisher.publish_thumbnails(
                    primary_client, merged_thumbs, sync_cloud_db=False
                )
                persisted_count = len(persisted)
                retirable_old_ids = [
                    old_id
                    for old_id, fids in pack_to_fids.items()
                    if all(fid in persisted for fid in fids)
                ]
                unretirable_old_ids = [
                    old_id for old_id in pack_to_fids if old_id not in retirable_old_ids
                ]
                if unretirable_old_ids:
                    _defer(unretirable_old_ids)
                if not retirable_old_ids:
                    stats["failed"] += len(pack_to_fids)

    if not empty_ids and not retirable_old_ids:
        return stats

    # Single cloud DB snapshot sync protects both empty-pack and compacted-pack deletions.
    cloud_synced = await sync_cloud_db_confirmed(
        primary_client,
        shared_state,
        health_logger,
        "pack_gc",
        empty_pack_ids=empty_ids,
        old_pack_ids=retirable_old_ids,
    )
    if not cloud_synced:
        stats["failed"] += len(empty_ids) + len(retirable_old_ids)
        _defer(empty_ids)
        _defer(retirable_old_ids)
        return stats

    if empty_ids:
        await delete_global_messages_best_effort(
            primary_client, shared_state, empty_ids, health_logger, "pack_empty_delete"
        )
        deleted = await asyncio.to_thread(file_repo.delete_thumb_packs, empty_ids)
        stats["deleted_empty"] += deleted
        log_health_event(
            health_logger,
            logging.INFO,
            "pack_empty_deleted",
            pack_msg_ids=empty_ids,
            db_deleted=deleted,
        )

    if retirable_old_ids:
        await delete_global_messages_best_effort(
            primary_client, shared_state, retirable_old_ids, health_logger, "pack_compact_old_delete"
        )
        await asyncio.to_thread(file_repo.delete_thumb_packs, retirable_old_ids)
        stats["compacted"] += len(retirable_old_ids)
        log_health_event(
            health_logger,
            logging.INFO,
            "pack_compacted",
            old_pack_ids=retirable_old_ids,
            surviving_entries=persisted_count,
        )
    return stats


async def flush_pending_deferred_msg_deletes(
    shared_state: Any,
    clients: Sequence[Any],
    state_store: Any,
    health_logger: Optional[logging.Logger],
) -> int:
    """Retry deferred Telegram deletions only after confirming cloud DB sync succeeded."""
    if state_store is None:
        return 0
    pending = state_store.get_pending_deferred_msg_deletes()
    if not pending:
        return 0
    primary_client = pick_primary_client(clients, shared_state)
    if not is_client_connected(primary_client):
        return 0
    if not await sync_cloud_db_confirmed(
        primary_client,
        shared_state,
        health_logger,
        "deferred_msg_delete",
        count=len(pending),
    ):
        return 0
    deleted = await delete_global_messages_best_effort(
        primary_client, shared_state, pending, health_logger, "deferred_msg_delete"
    )
    state_store.remove_deferred_msg_deletes(pending)
    log_health_event(
        health_logger,
        logging.INFO,
        "deferred_msg_deletes_flushed",
        count=len(pending),
        deleted=deleted,
    )
    return deleted
