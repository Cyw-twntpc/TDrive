"""Legacy Map sender metadata backfill executor for HealthMaintenanceService."""

from __future__ import annotations

import asyncio
from collections import defaultdict
import inspect
import logging
from typing import Any, Dict, List, Mapping, Optional, Sequence

from core_app.application.health._common import (
    delete_global_messages_best_effort,
    log_health_event,
    pick_primary_client,
    retire_messages_after_sync,
)
from core_app.core import utils
from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository
from core_app.infrastructure.telegram import telegram_comms
from core_app.infrastructure.telegram.client_hub import (
    ClientCancelledError,
    ClientOp,
    ClientPriority,
    RoutingPolicy,
    TelegramClientHub,
)
from core_app.infrastructure.telegram.client_hub.sender_cache import extract_msg_sender

logger = logging.getLogger(__name__)


def _extract_positive_sender_id(msg: Any) -> Optional[int]:
    """Return a positive integer sender_id from a Telegram Message-like object."""
    sender_id, _ = extract_msg_sender(msg)
    if isinstance(sender_id, int) and not isinstance(sender_id, bool) and sender_id > 0:
        return sender_id
    return None


def _get_real_client_hub(shared_state: Any) -> Optional[TelegramClientHub]:
    """Return shared_state.client_hub only when it is a real TelegramClientHub instance."""
    if shared_state is None:
        return None
    hub = getattr(shared_state, "client_hub", None)
    return hub if isinstance(hub, TelegramClientHub) else None


def _has_complete_chunk_senders(file_entry: Mapping[str, Any]) -> bool:
    """Return True when every chunk global_msg_id in entry['c'] has a valid entry in entry['s']."""
    raw_chunks = file_entry.get("c")
    if not isinstance(raw_chunks, list) or not raw_chunks:
        return False
    raw_senders = file_entry.get("s")
    if not isinstance(raw_senders, dict):
        return False
    for chunk in raw_chunks:
        if not isinstance(chunk, (list, tuple)) or len(chunk) < 2:
            continue
        try:
            gmid = int(chunk[1])
        except (TypeError, ValueError):
            continue
        if gmid <= 0:
            continue
        val = raw_senders.get(str(gmid))
        if not (isinstance(val, int) and not isinstance(val, bool) and val > 0):
            return False
    return True


def _extract_valid_senders_dict(file_entry: Mapping[str, Any]) -> Dict[str, int]:
    """Return a sanitized copy of entry['s'] containing only positive integer sender IDs."""
    raw_senders = file_entry.get("s")
    if not isinstance(raw_senders, dict):
        return {}
    clean: Dict[str, int] = {}
    for key, val in raw_senders.items():
        if isinstance(val, int) and not isinstance(val, bool) and val > 0:
            clean[str(key)] = val
    return clean


async def _fetch_map_messages_main_only(
    primary_client: Any,
    shared_state: Any,
    map_msg_ids: Sequence[int],
    *,
    priority: Any,
    cancel_group: Optional[str],
    source: str,
) -> Dict[int, Any]:
    """Batch-fetch Map messages directly via Main_Account (100-ID slices)."""
    hub = _get_real_client_hub(shared_state)
    by_group: Dict[int, List[tuple[int, int]]] = defaultdict(list)
    for gmid in dict.fromkeys(int(m) for m in map_msg_ids if m):
        try:
            g_idx, raw_id = utils.decode_global_msg_id(gmid)
            tg_gid = shared_state.get_telegram_group_id(g_idx)
        except Exception:
            continue
        if tg_gid is not None and raw_id > 0:
            by_group[int(tg_gid)].append((int(raw_id), gmid))

    messages_by_global_id: Dict[int, Any] = {}
    for tg_gid, pairs in by_group.items():
        for i in range(0, len(pairs), 100):
            slice_pairs = pairs[i : i + 100]
            raw_ids = [raw_id for raw_id, _ in slice_pairs]
            raw_to_global = {raw_id: gmid for raw_id, gmid in slice_pairs}
            if hub is not None:
                obs: Dict[str, Any] = {}
                if cancel_group is not None:
                    obs["cancel_group"] = cancel_group
                found = await hub.execute_batch(
                    {
                        "source": source,
                        "op": ClientOp.GET_MESSAGES_BATCH,
                        "priority": priority,
                        "target": {
                            "scope": "storage_group",
                            "group_id": tg_gid,
                            "batch_targets": raw_ids,
                        },
                        "routing": {
                            "policy": RoutingPolicy.MAIN_ONLY,
                            "allow_worker_bots": False,
                        },
                        "traffic": {"trigger_bg_throttle": False},
                        "observability": obs,
                    }
                )
                for rid, msg in (found or {}).items():
                    if msg is not None and int(rid) in raw_to_global:
                        messages_by_global_id[raw_to_global[int(rid)]] = msg
            else:
                raw_msgs = await primary_client.get_messages(tg_gid, ids=raw_ids)
                for msg in raw_msgs or ():
                    mid = getattr(msg, "id", None)
                    if msg is not None and isinstance(mid, int) and mid in raw_to_global:
                        messages_by_global_id[raw_to_global[mid]] = msg
    return messages_by_global_id


async def _probe_missing_chunk_senders(
    primary_client: Any,
    shared_state: Any,
    missing_by_gid: Dict[int, List[tuple[int, int]]],
    *,
    priority: Any,
    cancel_group: Optional[str],
) -> Dict[str, int]:
    """Probe missing chunk message senders via Main_Account in <=100-ID batches."""
    hub = _get_real_client_hub(shared_state)
    resolved: Dict[str, int] = {}
    for tg_gid, pairs in missing_by_gid.items():
        dedup_pairs = list({raw_id: gmid for raw_id, gmid in pairs}.items())
        for i in range(0, len(dedup_pairs), 100):
            slice_pairs = dedup_pairs[i : i + 100]
            raw_ids = [raw_id for raw_id, _ in slice_pairs]
            raw_to_global = {raw_id: gmid for raw_id, gmid in slice_pairs}
            if hub is not None:
                found = await hub.prefetch_senders(
                    int(tg_gid),
                    raw_ids,
                    priority=priority,
                    cancel_group=cancel_group,
                )
                items = list((found or {}).items())
            else:
                raw_msgs = await primary_client.get_messages(int(tg_gid), ids=raw_ids)
                items = [
                    (getattr(msg, "id", 0), msg)
                    for msg in (raw_msgs or ())
                    if msg is not None and getattr(msg, "id", None)
                ]
            for rid, msg in items:
                sender_id = _extract_positive_sender_id(msg)
                gmid = raw_to_global.get(int(rid))
                if sender_id is not None and gmid is not None:
                    resolved[str(gmid)] = sender_id
    return resolved


async def repair_map_sender_metadata_batch(
    main_db: Any,
    metadata_manager: Any,
    shared_state: Any,
    clients: Sequence[Any],
    file_rows: Sequence[Mapping[str, Any]],
    state_store: Any,
    health_logger: Optional[logging.Logger],
    *,
    priority: Any = None,
    cancel_group: Optional[str] = None,
    source: str = "health.map_sender_repair",
) -> dict[str, int]:
    """Backfill files.map_sender_id and Map 's' chunk-sender maps safely.

    Case A (Map already contains complete 's'): backfill files.map_sender_id only (no re-upload).
    Case B (Map lacks 's' or is incomplete): probe missing chunk senders via Main_Account,
    re-upload a new Map file with 's', update DB under an optimistic map_msg_id guard, and
    retire old Map messages only after confirmed cloud DB sync.
    """
    stats = {"backfilled_db_only": 0, "reuploaded": 0, "skipped": 0, "failed": 0}
    if not file_rows or metadata_manager is None or shared_state is None:
        return stats

    primary_client = pick_primary_client(clients, shared_state)
    api_id = getattr(shared_state, "api_id", None)
    if primary_client is None or api_id is None:
        return stats

    resolved_prio = priority if priority is not None else ClientPriority.P5_BACKGROUND_MAINTENANCE
    file_repo = FileRepository(main_db)

    targets: List[tuple[int, int, Optional[int]]] = []
    for row in file_rows:
        if row.get("forward_key"):
            stats["skipped"] += 1
            continue
        raw_fid = row.get("file_id")
        raw_map_id = row.get("map_msg_id")
        if not raw_fid or not raw_map_id:
            stats["skipped"] += 1
            continue
        targets.append((int(raw_fid), int(raw_map_id), row.get("map_sender_id")))

    if not targets:
        return stats

    map_messages = await _fetch_map_messages_main_only(
        primary_client,
        shared_state,
        [old_map_id for _, old_map_id, _ in targets],
        priority=resolved_prio,
        cancel_group=cancel_group,
        source=source,
    )

    from core_app.core import crypto_handler as cr

    key = cr.generate_key_from_api_id(str(api_id))
    decoded_entries: List[tuple[int, int, Optional[int], Dict[str, Any], Dict[str, Any]]] = []
    missing_chunk_senders_by_gid: Dict[int, List[tuple[int, int]]] = defaultdict(list)

    for file_id, old_map_id, db_map_sender_id in targets:
        msg = map_messages.get(old_map_id)
        if msg is None:
            stats["failed"] += 1
            continue
        try:
            map_data = await metadata_manager._decode_map_message(msg, key, old_map_id, api_id=api_id)
        except (asyncio.CancelledError, ClientCancelledError):
            raise
        except Exception as exc:
            log_health_event(
                health_logger,
                logging.WARNING,
                "map_sender_decode_failed",
                file_id=file_id,
                map_msg_id=old_map_id,
                error=str(exc),
            )
            stats["failed"] += 1
            continue

        file_entry = map_data.get(str(file_id)) if isinstance(map_data, dict) else None
        if isinstance(file_entry, list):
            file_entry = {"c": file_entry, "m": {}}
        if not isinstance(file_entry, dict):
            stats["skipped"] += 1
            continue

        map_sender_id = _extract_positive_sender_id(msg) or (
            int(db_map_sender_id)
            if isinstance(db_map_sender_id, int)
            and not isinstance(db_map_sender_id, bool)
            and db_map_sender_id > 0
            else None
        )

        # Case A: Map already has complete 's' -> DB-only backfill.
        if _has_complete_chunk_senders(file_entry):
            if map_sender_id is not None:
                await asyncio.to_thread(file_repo.update_file_map_sender_id, file_id, map_sender_id)
                metadata_manager._hydrate_map_chunk_senders({str(file_id): file_entry})
                stats["backfilled_db_only"] += 1
            else:
                stats["skipped"] += 1
            continue

        # Case B: collect chunk IDs missing from 's' for one batched Main_Account probe.
        existing_senders = _extract_valid_senders_dict(file_entry)
        raw_chunks = file_entry.get("c")
        if not isinstance(raw_chunks, list) or not raw_chunks:
            stats["skipped"] += 1
            continue
        for chunk in raw_chunks:
            if not isinstance(chunk, (list, tuple)) or len(chunk) < 2:
                continue
            try:
                gmid = int(chunk[1])
            except (TypeError, ValueError):
                continue
            if gmid <= 0 or str(gmid) in existing_senders:
                continue
            try:
                g_idx, raw_id = utils.decode_global_msg_id(gmid)
                tg_gid = shared_state.get_telegram_group_id(g_idx)
            except Exception:
                continue
            if tg_gid is not None and raw_id > 0:
                missing_chunk_senders_by_gid[int(tg_gid)].append((int(raw_id), gmid))

        decoded_entries.append((file_id, old_map_id, map_sender_id, file_entry, existing_senders))

    if not decoded_entries:
        return stats

    probed_senders = await _probe_missing_chunk_senders(
        primary_client,
        shared_state,
        missing_chunk_senders_by_gid,
        priority=resolved_prio,
        cancel_group=cancel_group,
    )

    obsolete_map_ids: List[int] = []
    for file_id, old_map_id, _old_map_sender_id, file_entry, existing_senders in decoded_entries:
        merged_senders = dict(existing_senders)
        for chunk in file_entry.get("c") or ():
            if not isinstance(chunk, (list, tuple)) or len(chunk) < 2:
                continue
            try:
                gmid_key = str(int(chunk[1]))
            except (TypeError, ValueError):
                continue
            if gmid_key not in merged_senders and gmid_key in probed_senders:
                merged_senders[gmid_key] = probed_senders[gmid_key]

        new_entry = dict(file_entry)
        if merged_senders:
            new_entry["s"] = merged_senders

        _target_idx, target_gid = utils.get_upload_target(shared_state, shared_state.group_id)
        resolved_target_gid = target_gid if target_gid is not None else shared_state.group_id
        new_map_id: Optional[int] = None
        try:
            save_kwargs: Dict[str, Any] = {}
            try:
                if "priority" in inspect.signature(metadata_manager.save_map_file_with_sender).parameters:
                    save_kwargs["priority"] = resolved_prio
            except (TypeError, ValueError):
                pass
            new_map_id, new_map_sender_id = await metadata_manager.save_map_file_with_sender(
                primary_client,
                resolved_target_gid,
                api_id,
                {str(file_id): new_entry},
                **save_kwargs,
            )
            shared_state.current_group_msg_count += 1
            await telegram_comms.check_and_rotate_group_if_needed(shared_state)

            # Optimistic concurrency guard: abort and delete the new Map if file changed mid-repair.
            current_map_id, _ = await asyncio.to_thread(file_repo.get_file_map_info, file_id)
            if current_map_id != old_map_id:
                await delete_global_messages_best_effort(
                    primary_client,
                    shared_state,
                    [new_map_id],
                    health_logger,
                    "map_sender_rollback",
                )
                stats["skipped"] += 1
                continue

            await asyncio.to_thread(
                file_repo.update_file_map_msg_id,
                file_id,
                new_map_id,
                new_map_sender_id,
            )
        except (asyncio.CancelledError, ClientCancelledError):
            if new_map_id is not None:
                await delete_global_messages_best_effort(
                    primary_client,
                    shared_state,
                    [new_map_id],
                    health_logger,
                    "map_sender_cancel_rollback",
                )
            raise
        except Exception as exc:
            if new_map_id is not None:
                await delete_global_messages_best_effort(
                    primary_client,
                    shared_state,
                    [new_map_id],
                    health_logger,
                    "map_sender_error_rollback",
                )
            log_health_event(
                health_logger,
                logging.WARNING,
                "map_sender_reupload_failed",
                file_id=file_id,
                map_msg_id=old_map_id,
                error=str(exc),
            )
            stats["failed"] += 1
            continue

        map_cache = getattr(metadata_manager, "_map_cache", None)
        if isinstance(map_cache, dict):
            map_cache.pop(old_map_id, None)
        obsolete_map_ids.append(old_map_id)
        stats["reuploaded"] += 1

    if obsolete_map_ids:
        await retire_messages_after_sync(
            primary_client,
            shared_state,
            state_store,
            health_logger,
            "map_sender_repair",
            obsolete_map_ids,
            reuploaded=stats["reuploaded"],
        )

    return stats
