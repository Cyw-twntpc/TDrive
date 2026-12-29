"""Idempotent post-login background migration for legacy video 512 KB sub-block encryption."""

import asyncio
import inspect
import logging
import os
from collections import defaultdict
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, List, Optional, Set

from telethon.errors import FloodWaitError

from core_app.application.transfer.dispatcher import TransferDispatcher
from core_app.core import app_info
from core_app.core import crypto_handler as cr
from core_app.core import utils
from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository
from core_app.infrastructure.local_fs.file_processor import VIDEO_SUBBLOCK_EXTENSIONS
from core_app.infrastructure.local_fs.mp4_faststart import FASTSTART_EXTENSIONS, inspect_mp4_moov_layout
from core_app.infrastructure.telegram import telegram_comms
from core_app.migrations.crypto_migrations import decrypt_with_migrations

logger = logging.getLogger(__name__)

# Legacy metadata marker version read from cloud map entries ("m.sb_v") for pre-format_ver backfill.
# New writes must no longer emit "sb_v"; files.format_ver is the authoritative version column.
SUBBLOCK_BACKFILL_VERSION: int = 1
# Semantic application version that introduced 512 KB video sub-block framing.
SUBBLOCK_FORMAT_VERSION: str = "2.5.0"


def _parse_version_tuple(version_str: Optional[str]) -> tuple[int, int, int, int]:
    """Parse a semantic version string into a 4-part tuple, mapping invalid/empty values to (0, 0, 0, 0)."""
    if version_str is None:
        return (0, 0, 0, 0)
    raw = str(version_str).strip()
    if not raw or not any(ch.isdigit() for ch in raw):
        return (0, 0, 0, 0)
    return app_info.get_app_version_tuple(raw)


@dataclass(frozen=True)
class FileFormatRule:
    """Declarative rule mapping a semantic format version threshold to an upgrade handler."""

    name: str
    target_version: str
    extensions: Optional[frozenset[str]]
    requires_encrypted: bool
    handler: Callable[..., Awaitable[str]]


def _is_client_connected(client: Any) -> bool:
    """Return True when the Telegram client appears connected."""
    if client is None:
        return False
    is_conn = getattr(client, "is_connected", None)
    if callable(is_conn):
        try:
            return bool(is_conn())
        except Exception:
            return False
    return True


def _query_files_pending_format_alignment(
    main_db: Any, target_version: str
) -> List[Dict[str, Any]]:
    """Query active (or orphaned) files whose format_ver is NULL or older than target_version."""
    from core_app.infrastructure.database.main_db.database import FOLDER_TYPE_SHARED_ROOT

    target_tuple = _parse_version_tuple(target_version)
    with main_db.locked_connection() as conn:
        cur = conn.cursor()
        cur.execute(
            """
            WITH RECURSIVE folder_tree(folder_id, id, parent_id, name, folder_type) AS (
                SELECT fd.id, fd.id, fd.parent_id, fd.name, fd.folder_type
                FROM folders fd
                UNION ALL
                SELECT ft.folder_id, p.id, p.parent_id, p.name, p.folder_type
                FROM folders p
                JOIN folder_tree ft ON ft.parent_id = p.id
            )
            SELECT f.id AS file_id, m.name, f.size, f.hash, f.map_msg_id, f.forward_key, f.format_ver
            FROM files f
            LEFT JOIN file_folder_map m ON m.file_id = f.id
            LEFT JOIN folders fd ON m.folder_id = fd.id
            WHERE (
                m.id IS NULL
                OR (
                    fd.name != 'Recycle Bin'
                    AND NOT EXISTS (
                        SELECT 1 FROM trash_metadata tm
                        WHERE tm.item_id = m.id AND tm.item_type = 'file'
                    )
                    AND NOT EXISTS (
                        SELECT 1 FROM trash_metadata tm
                        WHERE tm.item_id = m.folder_id AND tm.item_type = 'folder'
                    )
                    AND NOT EXISTS (
                        SELECT 1 FROM folder_tree ft
                        WHERE ft.folder_id = m.folder_id
                          AND (ft.folder_type = ? OR ft.name = 'Recycle Bin')
                    )
                )
            )
            ORDER BY f.id ASC
            """,
            (FOLDER_TYPE_SHARED_ROOT,),
        )
        rows = [dict(row) for row in cur.fetchall()]

    seen_file_ids: Set[int] = set()
    pending: List[Dict[str, Any]] = []
    for row in rows:
        fid = int(row["file_id"])
        if fid in seen_file_ids:
            continue
        seen_file_ids.add(fid)
        file_ver = row.get("format_ver")
        if file_ver is None or _parse_version_tuple(file_ver) < target_tuple:
            pending.append(row)
    return pending


def _query_legacy_video_subblock_candidates(main_db: Any) -> List[Dict[str, Any]]:
    """Query active, non-shared-zone, non-forwarded video files eligible for sub-block backfill."""
    rows = _query_files_pending_format_alignment(main_db, SUBBLOCK_FORMAT_VERSION)
    candidates: List[Dict[str, Any]] = []
    for row in rows:
        if row.get("forward_key") is not None:
            continue
        if (row.get("size") or 0) <= 0 or row.get("map_msg_id") is None:
            continue
        ext = os.path.splitext(str(row.get("name") or ""))[1].lower()
        if ext in VIDEO_SUBBLOCK_EXTENSIONS:
            candidates.append(row)
    return candidates


_MAP_PREFETCH_BATCH_SIZE: int = 100


def _has_legacy_sbv_marker(map_data: Any, file_id: int) -> bool:
    """Return True when a prefetched map entry already carries legacy m.sb_v >= 1."""
    if not isinstance(map_data, dict):
        return False
    file_entry = map_data.get(str(file_id))
    if not isinstance(file_entry, dict):
        return False
    meta = file_entry.get("m")
    if not isinstance(meta, dict):
        return False
    raw_sb_v = meta.get("sb_v")
    return isinstance(raw_sb_v, int) and not isinstance(raw_sb_v, bool) and raw_sb_v >= SUBBLOCK_BACKFILL_VERSION


async def _prefetch_maps_batched(
    client: Any,
    api_id: Any,
    metadata_manager: Any,
    map_msg_ids: List[int],
) -> Dict[int, Dict[str, Any]]:
    """Batch-fetch up to 100 cloud map entries at once when metadata_manager supports batching."""
    unique_ids = list(dict.fromkeys(int(mid) for mid in map_msg_ids if isinstance(mid, int) and not isinstance(mid, bool) and mid > 0))
    if len(unique_ids) < 2:
        return {}
    mm_dict = getattr(metadata_manager, "__dict__", None)
    has_batch = (
        (isinstance(mm_dict, dict) and "_fetch_map_files_batch" in mm_dict)
        or any("_fetch_map_files_batch" in getattr(cls, "__dict__", {}) for cls in type(metadata_manager).__mro__)
    )
    batch_fn = getattr(metadata_manager, "_fetch_map_files_batch", None) if has_batch else None
    if not callable(batch_fn):
        return {}
    try:
        fetched = await batch_fn(client, api_id, unique_ids, evict_cache=False)
        return fetched if isinstance(fetched, dict) else {}
    except (asyncio.CancelledError, FloodWaitError):
        raise
    except Exception as exc:
        logger.warning("Batched map prefetch failed for %d maps; falling back per-item: %s", len(unique_ids), exc)
        return {}


async def _sync_cloud_db_confirmed(
    client: Any,
    metadata_manager: Any,
    shared_state: Any,
) -> bool:
    """Sync main_db to cloud and return True only when upload confirmation succeeds."""
    sync_fn = getattr(metadata_manager, "sync_db_to_cloud", None)
    if not callable(sync_fn):
        return False
    group_id = getattr(shared_state, "group_id", None)
    api_id = getattr(shared_state, "api_id", None)
    try:
        return bool(await sync_fn(client, group_id, api_id))
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning("Confirmed cloud DB sync failed during format migration: %s", exc)
        return False


def _is_backfill_busy(service: Any, transfer_service: Any, shared_state: Any) -> bool:
    """Return True when active transfers, video playback, or realtime streaming demand should pause backfill."""
    if transfer_service is not None:
        has_active = getattr(transfer_service, "has_active_transfers", None)
        if callable(has_active):
            try:
                if bool(has_active()):
                    return True
            except Exception:
                pass
    if service is not None and getattr(service, "_active_video_content_id", None) is not None:
        return True
    demand_ctrl = getattr(shared_state, "realtime_demand_controller", None)
    if demand_ctrl is not None:
        is_active = getattr(demand_ctrl, "is_active", None)
        if callable(is_active):
            try:
                if bool(is_active()):
                    return True
            except Exception:
                pass
    return False


async def _wait_while_busy_or_stopped(
    service: Any,
    transfer_service: Any,
    shared_state: Any,
    *,
    busy_poll_seconds: float,
) -> bool:
    """Yield while busy; return False if the service or client disconnects/closes."""
    while True:
        if (
            service is None
            or getattr(service, "_closed", False)
            or getattr(service, "_is_closing", False)
            or getattr(transfer_service, "_is_closing", False)
            or getattr(shared_state, "_is_closing", False)
            or not _is_client_connected(getattr(shared_state, "client", None))
        ):
            return False
        if not _is_backfill_busy(service, transfer_service, shared_state):
            return True
        await asyncio.sleep(max(0.05, float(busy_poll_seconds)))


async def _prefetch_chunk_messages_batched(
    shared_state: Any,
    global_msg_ids: List[int],
) -> Dict[int, Any]:
    """Batch-probe chunk message metadata via main_client for owner-bot routing (<=100 IDs/group)."""
    main_client = getattr(shared_state, "client", None)
    if (
        main_client is None
        or not _is_client_connected(main_client)
        or not callable(getattr(main_client, "get_messages", None))
    ):
        return {}
    unique_gmids = list(
        dict.fromkeys(
            int(g) for g in global_msg_ids if isinstance(g, int) and not isinstance(g, bool) and g > 0
        )
    )
    if len(unique_gmids) < 2:
        return {}

    by_group: Dict[int, List[tuple[int, int]]] = defaultdict(list)
    for gmid in unique_gmids:
        try:
            g_idx, raw_id = utils.decode_global_msg_id(gmid)
            target_gid = shared_state.get_telegram_group_id(g_idx)
        except Exception:
            continue
        if target_gid is not None and raw_id > 0:
            by_group[int(target_gid)].append((int(raw_id), gmid))

    results: Dict[int, Any] = {}
    for target_gid, pairs in by_group.items():
        for i in range(0, len(pairs), _MAP_PREFETCH_BATCH_SIZE):
            batch = pairs[i : i + _MAP_PREFETCH_BATCH_SIZE]
            raw_to_global = {raw_id: gmid for raw_id, gmid in batch}
            raw_ids = [raw_id for raw_id, _ in batch]
            try:
                msgs = await main_client.get_messages(target_gid, ids=raw_ids)
            except (FloodWaitError, asyncio.CancelledError):
                raise
            except Exception as exc:
                logger.debug(
                    "Batched chunk sender probe skipped for group=%s (%d msgs): %s",
                    target_gid,
                    len(raw_ids),
                    exc,
                )
                continue
            if not isinstance(msgs, (list, tuple)):
                continue
            for idx, msg in enumerate(msgs):
                if msg is None:
                    continue
                msg_id_val = getattr(msg, "id", None)
                if isinstance(msg_id_val, int) and msg_id_val in raw_to_global:
                    results[raw_to_global[msg_id_val]] = msg
                elif idx < len(batch):
                    results[batch[idx][1]] = msg
    return results


async def _download_raw_chunk_for_backfill(
    shared_state: Any,
    global_msg_id: int,
    *,
    prefetched_chunk_msgs: Optional[Dict[int, Any]] = None,
) -> Optional[bytes]:
    """Download one raw encrypted chunk over a single stream using owner-bot routing when possible."""
    g_idx, raw_id = utils.decode_global_msg_id(global_msg_id)
    target_gid = shared_state.get_telegram_group_id(g_idx)

    hub = getattr(shared_state, "client_hub", None)
    if hub is not None and callable(getattr(hub, "execute", None)) and target_gid is not None:
        from core_app.infrastructure.telegram.client_hub import (
            ClientOp,
            ClientPriority,
            ClientRequest,
            RoutingPolicy,
        )

        probe_req = ClientRequest.from_dict(
            {
                "source": "migration.video_subblock",
                "priority": ClientPriority.P5_BACKGROUND_MAINTENANCE,
                "op": ClientOp.GET_MESSAGES,
                "target": {
                    "scope": "storage_group",
                    "group_id": int(target_gid),
                    "raw_msg_id": int(raw_id),
                },
                "routing": {
                    "policy": RoutingPolicy.OWNER_BOT_OR_MAIN,
                    "allow_main_fallback": True,
                },
                "traffic": {"trigger_bg_throttle": False},
                "observability": {"tag": f"global_msg_id={global_msg_id}"},
            }
        )
        msg = await hub.execute(probe_req)
        if msg is None:
            return None
        owner_client = hub.resolve_candidates(
            probe_req,
            msg_obj=msg,
            raw_msg_id=int(raw_id),
            group_id=int(target_gid),
        )
        hub_candidates = owner_client or (
            [getattr(shared_state, "client", None)]
            if getattr(shared_state, "client", None)
            else []
        )
        hub_main_client = getattr(shared_state, "client", None)
        hub_prefetched_msg = msg if hub_main_client is not None else None
        hub_last_exc: Optional[Exception] = None
        for client in hub_candidates:
            if client is None:
                continue
            try:
                hub_dl_kwargs: Dict[str, Any] = {"parallel_workers": 1}
                if client is hub_main_client and hub_prefetched_msg is not None:
                    hub_dl_kwargs["prefetched_msg"] = hub_prefetched_msg
                data = await telegram_comms.download_encrypted_chunk(
                    client, int(target_gid), int(raw_id), **hub_dl_kwargs
                )
                if data is not None:
                    return data
            except (FloodWaitError, asyncio.CancelledError):
                raise
            except Exception as exc:
                hub_last_exc = exc
        if hub_last_exc is not None:
            raise hub_last_exc
        return None

    candidates: List[Any] = []
    try:
        candidates = list(TransferDispatcher._select_failover_clients(shared_state, start_index=0))
    except ConnectionError:
        candidates = []

    main_client = getattr(shared_state, "client", None)
    main_usable = main_client is not None and _is_client_connected(main_client)
    if main_usable and main_client not in candidates:
        candidates.append(main_client)

    prefetched_main_msg: Any = None
    if (
        main_client is not None
        and main_usable
        and target_gid is not None
        and callable(getattr(main_client, "get_messages", None))
    ):
        # Probe once via main_client because Telegram hides another bot's messages in supergroups.
        has_prefetched = (
            isinstance(prefetched_chunk_msgs, dict)
            and int(global_msg_id) in prefetched_chunk_msgs
        )
        probed: Any = None
        if has_prefetched and prefetched_chunk_msgs is not None:
            probed = prefetched_chunk_msgs[int(global_msg_id)]
        else:
            try:
                probed = await main_client.get_messages(int(target_gid), ids=[int(raw_id)])
            except (FloodWaitError, asyncio.CancelledError):
                raise
            except Exception as probe_exc:
                logger.debug(
                    "Sub-block backfill sender probe skipped for msg=%s: %s",
                    global_msg_id,
                    probe_exc,
                )
                probed = None
        if probed is not None:
            items = list(probed) if isinstance(probed, (list, tuple)) else [probed]
            items = [m for m in items if m is not None]
            if not items:
                return None
            prefetched_main_msg = items[0]

            sender_id = getattr(prefetched_main_msg, "sender_id", None)
            if not (isinstance(sender_id, int) and not isinstance(sender_id, bool) and sender_id > 0):
                raw_uid = getattr(getattr(prefetched_main_msg, "from_id", None), "user_id", None)
                sender_id = (
                    raw_uid
                    if isinstance(raw_uid, int) and not isinstance(raw_uid, bool) and raw_uid > 0
                    else None
                )
            is_bot_sender = getattr(getattr(prefetched_main_msg, "sender", None), "bot", None) is True
            main_uid = getattr(main_client, "_self_id", None)
            if not (isinstance(main_uid, int) and not isinstance(main_uid, bool) and main_uid > 0):
                main_uid = None

            owner_bot = None
            if sender_id is not None:
                for bot in candidates:
                    if bot is not main_client and getattr(bot, "tdrive_worker_id", None) == sender_id:
                        owner_bot = bot
                        break

            if owner_bot is not None:
                candidates = [owner_bot, main_client]
            elif is_bot_sender or (sender_id is not None and main_uid is not None and sender_id != main_uid):
                candidates = [main_client]
        elif has_prefetched:
            return None

    if not candidates:
        return None

    last_exc: Optional[Exception] = None
    for client in candidates:
        try:
            dl_kwargs: Dict[str, Any] = {"parallel_workers": 1}
            if client is main_client and prefetched_main_msg is not None:
                dl_kwargs["prefetched_msg"] = prefetched_main_msg
            data = await telegram_comms.download_encrypted_chunk(
                client, target_gid, raw_id, **dl_kwargs
            )
            if data is not None:
                return data
        except (FloodWaitError, asyncio.CancelledError):
            raise
        except Exception as exc:
            last_exc = exc
            logger.debug(
                "Sub-block backfill chunk download failed on %s for msg=%s: %s",
                getattr(client, "tdrive_worker_name", "Main_Account"),
                global_msg_id,
                exc,
            )

    if last_exc is not None:
        raise last_exc
    return None


async def _upload_subblocked_chunk_for_backfill(
    shared_state: Any,
    group_id: int,
    part_num: int,
    encrypted_bytes: bytes,
    *,
    chunk_senders_out: Optional[Dict[int, int]] = None,
) -> tuple[int, str]:
    """Hash and upload a single re-encrypted sub-blocked chunk via TransferDispatcher failover."""
    part_hash = await asyncio.to_thread(cr.hash_bytes, encrypted_bytes)
    new_global_msg_id = await TransferDispatcher._upload_chunk_with_failover(
        shared_state,
        group_id,
        part_num,
        encrypted_bytes,
        progress_cb=lambda _c, _t: None,
        chunk_senders_out=chunk_senders_out,
    )
    return new_global_msg_id, part_hash


async def _delete_cloud_messages_best_effort(
    client: Any,
    shared_state: Any,
    global_msg_ids: List[int],
) -> int:
    """Group global message IDs by storage group and delete them best-effort without failing callers."""
    if not global_msg_ids or client is None:
        return 0

    grouped_raw_ids: Dict[int, List[int]] = defaultdict(list)
    for gmid in global_msg_ids:
        if not isinstance(gmid, int) or isinstance(gmid, bool) or gmid <= 0:
            continue
        try:
            g_idx, raw_id = utils.decode_global_msg_id(gmid)
            peer = shared_state.get_telegram_group_id(g_idx)
        except Exception as exc:
            logger.debug("Skipping invalid global_msg_id=%s during backfill cleanup: %s", gmid, exc)
            continue
        if peer is not None and raw_id > 0:
            grouped_raw_ids[peer].append(raw_id)

    deleted_total = 0
    for peer, raw_ids in grouped_raw_ids.items():
        try:
            deleted_total += await telegram_comms.delete_messages_batched(client, peer, raw_ids)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "Best-effort deletion of replaced messages failed in peer=%s (%d msgs): %s",
                peer,
                len(raw_ids),
                exc,
            )
    return deleted_total


def _read_current_format_ver(main_db: Any, file_id: int) -> Optional[str]:
    """Read the current files.format_ver to avoid redundant writes after rule completion."""
    with main_db.locked_connection() as conn:
        cur = conn.cursor()
        cur.execute("SELECT format_ver FROM files WHERE id = ?", (int(file_id),))
        row = cur.fetchone()
    if row is None or row[0] is None:
        return None
    return str(row[0])


def _read_current_map_msg_id(main_db: Any, file_id: int) -> Optional[int]:
    """Read the current files.map_msg_id for optimistic concurrency checks before committing."""
    with main_db.locked_connection() as conn:
        cur = conn.cursor()
        cur.execute("SELECT map_msg_id FROM files WHERE id = ?", (int(file_id),))
        row = cur.fetchone()
    if row is None or row[0] is None:
        return None
    return int(row[0])


def _preview_cache_has_chunk(
    preview_cache: Any, file_id: int, chunk_index: int, file_hash: str
) -> bool:
    """Return True if preview_cache already stores the given video chunk on disk."""
    has_chunk = getattr(preview_cache, "has_chunk", None)
    if callable(has_chunk):
        try:
            return bool(has_chunk(file_id, chunk_index, "video_chunk"))
        except TypeError:
            try:
                return bool(has_chunk(file_id, chunk_index))
            except Exception:
                return False
        except Exception:
            return False
    get_path = getattr(preview_cache, "get_chunk_path", None)
    if callable(get_path):
        try:
            return get_path(file_id, chunk_index, "video_chunk") is not None
        except TypeError:
            try:
                return get_path(file_id, chunk_index) is not None
            except Exception:
                return False
        except Exception:
            return False
    get_chunk = getattr(preview_cache, "get_chunk", None)
    if callable(get_chunk) and file_hash:
        try:
            return get_chunk(file_id, chunk_index, file_hash) is not None
        except Exception:
            return False
    return False


async def upgrade_single_legacy_video_subblocks(
    file_row: Dict[str, Any],
    main_db: Any,
    metadata_manager: Any,
    shared_state: Any,
    *,
    stream_buffer: Any = None,
    preview_cache: Any = None,
    active_video_content_id: Optional[int] = None,
    prefetched_map_data: Optional[Dict[str, Any]] = None,
    prefetched_chunk_msgs: Optional[Dict[int, Any]] = None,
    deferred_delete_ids: Optional[List[int]] = None,
) -> str:
    """Upgrade one legacy cloud video's required head/tail chunk(s) to 512 KB sub-block encryption."""
    file_id = int(file_row["file_id"])
    current_format_ver = file_row.get("format_ver")
    if current_format_ver is not None and _parse_version_tuple(current_format_ver) >= _parse_version_tuple(SUBBLOCK_FORMAT_VERSION):
        return "already_upgraded"

    old_map_msg_id = int(file_row["map_msg_id"])
    file_hash = str(file_row["hash"])
    ext = os.path.splitext(str(file_row.get("name") or ""))[1].lower()
    client = getattr(shared_state, "client", None)
    api_id = getattr(shared_state, "api_id", None)

    map_data = (
        prefetched_map_data
        if isinstance(prefetched_map_data, dict)
        else await metadata_manager.fetch_map_file(client, api_id, old_map_msg_id)
    )
    if not map_data or not isinstance(map_data, dict):
        return "skipped"

    file_entry = map_data.get(str(file_id))
    if not isinstance(file_entry, dict):
        return "skipped"

    raw_chunks = file_entry.get("c")
    if not isinstance(raw_chunks, list) or not raw_chunks:
        return "skipped"

    chunks: List[List[Any]] = [list(c) for c in raw_chunks if isinstance(c, (list, tuple)) and len(c) >= 3]
    if not chunks:
        return "skipped"

    meta: Dict[str, Any] = dict(file_entry.get("m") or {})
    # Read-only legacy marker check: backfill files.format_ver without re-uploading chunks or map.bin.
    raw_sb_v = meta.get("sb_v")
    if isinstance(raw_sb_v, int) and not isinstance(raw_sb_v, bool) and raw_sb_v >= SUBBLOCK_BACKFILL_VERSION:
        await asyncio.to_thread(FileRepository(main_db).update_file_format_ver, file_id, app_info.APP_VERSION)
        return "already_upgraded"

    part_to_idx: Dict[int, int] = {}
    for idx, entry in enumerate(chunks):
        part_num = int(entry[0])
        part_to_idx[part_num] = idx

    if 1 not in part_to_idx:
        return "skipped"

    last_part_num = max(part_to_idx.keys())
    p1_old_gmid = int(chunks[part_to_idx[1]][1])

    dl_probe_kwargs: Dict[str, Any] = {}
    if isinstance(prefetched_chunk_msgs, dict) and prefetched_chunk_msgs:
        dl_probe_kwargs["prefetched_chunk_msgs"] = prefetched_chunk_msgs
    raw_p1 = await _download_raw_chunk_for_backfill(shared_state, p1_old_gmid, **dl_probe_kwargs)
    if raw_p1 is None:
        return "skipped"

    key = cr.generate_key(file_hash[:32], file_hash[-32:])
    plain_p1 = await asyncio.to_thread(
        decrypt_with_migrations, raw_p1, key, "file_chunk", file_hash[:32], file_hash[-32:]
    )

    if ext in FASTSTART_EXTENSIONS:
        moov_layout = await asyncio.to_thread(inspect_mp4_moov_layout, plain_p1)
    else:
        moov_layout = "non_mp4"

    targets: Dict[int, bytes] = {}
    if not cr.is_subblocked_payload(raw_p1):
        targets[1] = plain_p1

    needs_tail = (
        last_part_num > 1
        and ext in FASTSTART_EXTENSIONS
        and moov_layout in ("moov_after_mdat", "unknown")
    )
    if needs_tail:
        tail_old_gmid = int(chunks[part_to_idx[last_part_num]][1])
        raw_tail = await _download_raw_chunk_for_backfill(shared_state, tail_old_gmid, **dl_probe_kwargs)
        if raw_tail is None:
            return "skipped"
        if not cr.is_subblocked_payload(raw_tail):
            plain_tail = await asyncio.to_thread(
                decrypt_with_migrations, raw_tail, key, "file_chunk", file_hash[:32], file_hash[-32:]
            )
            targets[last_part_num] = plain_tail

    newly_uploaded_msg_ids: List[int] = []
    replaced_old_msg_ids: List[int] = []
    new_encrypted_by_part: Dict[int, bytes] = {}
    new_map_msg_id: Optional[int] = None
    existing_senders = file_entry.get("s")
    senders_map: Dict[str, int] = (
        {
            str(k): int(v)
            for k, v in existing_senders.items()
            if isinstance(v, int) and not isinstance(v, bool) and v > 0
        }
        if isinstance(existing_senders, dict)
        else {}
    )
    chunk_senders_out: Dict[int, int] = {}

    try:
        for part_num, plain_bytes in targets.items():
            enc_bytes = await asyncio.to_thread(cr.encrypt_subblocked, plain_bytes, key)
            upload_kwargs: Dict[str, Any] = {}
            try:
                if "chunk_senders_out" in inspect.signature(_upload_subblocked_chunk_for_backfill).parameters:
                    upload_kwargs["chunk_senders_out"] = chunk_senders_out
            except (TypeError, ValueError):
                pass
            new_gid, new_hash = await _upload_subblocked_chunk_for_backfill(
                shared_state,
                shared_state.group_id,
                part_num,
                enc_bytes,
                **upload_kwargs,
            )
            newly_uploaded_msg_ids.append(new_gid)
            chunk_idx = part_to_idx[part_num]
            old_gid = int(chunks[chunk_idx][1])
            replaced_old_msg_ids.append(old_gid)
            senders_map.pop(str(old_gid), None)
            if int(new_gid) in chunk_senders_out:
                senders_map[str(int(new_gid))] = chunk_senders_out[int(new_gid)]
            chunks[chunk_idx] = [part_num, new_gid, new_hash]
            new_encrypted_by_part[part_num] = enc_bytes

        # Retire writing legacy m.sb_v; persist only active layout/sub-block hints.
        meta.pop("sb_v", None)
        meta["sb_parts"] = sorted(set([1] + ([last_part_num] if needs_tail else [])))
        meta["moov"] = moov_layout

        # Backfill missing chunk senders so upgraded maps never leave partial 's' with non-null map_sender_id.
        if len(senders_map) < len(chunks):
            build_senders_fn = getattr(metadata_manager, "_build_chunk_senders_map", None)
            if inspect.iscoroutinefunction(build_senders_fn):
                provided_int_map: Dict[int, int] = {}
                for k_str, v_sid in senders_map.items():
                    try:
                        provided_int_map[int(k_str)] = int(v_sid)
                    except (TypeError, ValueError):
                        continue
                try:
                    senders_map = await build_senders_fn(chunks, provided_int_map)
                except Exception as exc:
                    logger.debug("Chunk sender backfill during sub-block upgrade skipped for file %s: %s", file_id, exc)

        _target_idx, target_gid = utils.get_upload_target(shared_state, shared_state.group_id)
        resolved_target_gid = target_gid if target_gid is not None else shared_state.group_id
        new_entry: Dict[str, Any] = {"c": chunks, "m": meta}
        if senders_map:
            new_entry["s"] = senders_map
        save_with_sender = getattr(metadata_manager, "save_map_file_with_sender", None)
        if inspect.iscoroutinefunction(save_with_sender):
            new_map_msg_id, new_map_sender_id = await save_with_sender(
                client,
                resolved_target_gid,
                api_id,
                {str(file_id): new_entry},
            )
        else:
            new_map_msg_id = await metadata_manager.save_map_file(
                client,
                resolved_target_gid,
                api_id,
                {str(file_id): new_entry},
            )
            new_map_sender_id = None
        # Only stamp map_sender_id when 's' covers all chunks; otherwise keep NULL so L2 backfills it.
        persisted_map_sender_id = (
            new_map_sender_id if len(senders_map) >= len(chunks) else None
        )
        shared_state.current_group_msg_count += 1
        await telegram_comms.check_and_rotate_group_if_needed(shared_state)

        # Optimistic concurrency guard: abort and roll back if the file was deleted or modified mid-upgrade.
        current_map_msg_id = await asyncio.to_thread(_read_current_map_msg_id, main_db, file_id)
        if current_map_msg_id != old_map_msg_id:
            rollback_ids = newly_uploaded_msg_ids + ([new_map_msg_id] if new_map_msg_id else [])
            await _delete_cloud_messages_best_effort(client, shared_state, rollback_ids)
            return "skipped"

        await asyncio.to_thread(
            FileRepository(main_db).update_file_map_and_format_ver,
            file_id,
            new_map_msg_id,
            app_info.APP_VERSION,
            persisted_map_sender_id,
        )
    except (Exception, asyncio.CancelledError):
        rollback_ids = newly_uploaded_msg_ids + ([new_map_msg_id] if new_map_msg_id else [])
        if rollback_ids:
            await _delete_cloud_messages_best_effort(client, shared_state, rollback_ids)
        raise

    # Post-commit cache reconciliation and best-effort cleanup of replaced cloud messages.
    map_cache = getattr(metadata_manager, "_map_cache", None)
    if isinstance(map_cache, dict):
        map_cache.pop(old_map_msg_id, None)

    active_vid_id = (
        active_video_content_id
        if active_video_content_id is not None
        else getattr(shared_state, "_active_video_content_id", None)
    )
    if stream_buffer is not None and active_vid_id != file_id:
        invalidate_fn = getattr(stream_buffer, "invalidate_file", None)
        if callable(invalidate_fn):
            invalidate_fn(file_id)

    if preview_cache is not None and callable(getattr(preview_cache, "put_chunk", None)):
        for part_num, enc_bytes in new_encrypted_by_part.items():
            cache_chunk_index = part_num - 1
            should_store = part_num == 1 or await asyncio.to_thread(
                _preview_cache_has_chunk, preview_cache, file_id, cache_chunk_index, file_hash
            )
            if should_store:
                try:
                    await asyncio.to_thread(
                        preview_cache.put_chunk,
                        file_id,
                        cache_chunk_index,
                        enc_bytes,
                        "video_chunk",
                        file_hash,
                        len(targets[part_num]),
                    )
                except Exception as cache_exc:
                    logger.debug(
                        "Preview cache update skipped during sub-block backfill for file_id=%s chunk=%s: %s",
                        file_id,
                        cache_chunk_index,
                        cache_exc,
                    )

    # When running inside a batched backfill slice, defer sync+deletion so one snapshot covers the slice.
    old_ids = replaced_old_msg_ids + [old_map_msg_id]
    if deferred_delete_ids is not None:
        deferred_delete_ids.extend(old_ids)
    else:
        # Confirm cloud DB snapshot persisted before deleting replaced Telegram messages to avoid dangling refs.
        synced_ok = await _sync_cloud_db_confirmed(client, metadata_manager, shared_state)
        if synced_ok:
            await _delete_cloud_messages_best_effort(client, shared_state, old_ids)
        else:
            logger.warning(
                "Skipping deletion of replaced Telegram messages for file_id=%s because cloud DB sync was not confirmed.",
                file_id,
            )
    return "upgraded"


async def _run_video_subblock_rule(*args: Any, **kwargs: Any) -> str:
    """Delegate through the module global so tests patching upgrade_single_legacy_video_subblocks work."""
    return await upgrade_single_legacy_video_subblocks(*args, **kwargs)


# Declarative format alignment rules evaluated in ascending target_version order.
FILE_FORMAT_MIGRATION_RULES: tuple[FileFormatRule, ...] = (
    FileFormatRule(
        name="video_512kb_subblocks",
        target_version=SUBBLOCK_FORMAT_VERSION,
        extensions=frozenset(VIDEO_SUBBLOCK_EXTENSIONS),
        requires_encrypted=True,
        handler=_run_video_subblock_rule,
    ),
)


async def backfill_legacy_video_subblocks(
    service: Any,
    *,
    attempted_file_ids: Optional[Set[int]] = None,
    busy_poll_seconds: float = 3.0,
    inter_item_delay_seconds: float = 3.0,
    max_flood_wait_sleep_seconds: float = 30.0,
) -> Dict[str, int]:
    """Run a low-speed, yielding background pass aligning files to APP_VERSION format rules."""
    stats = {
        "scanned": 0,
        "upgraded": 0,
        "already_upgraded": 0,
        "stamped": 0,
        "skipped": 0,
        "failed": 0,
    }
    if service is None or getattr(service, "_closed", False) or getattr(service, "_is_closing", False):
        return stats

    shared_state = getattr(service, "_shared_state", None)
    main_db = getattr(service, "db_handler", None)
    metadata_manager = getattr(service, "metadata_manager", None)
    stream_buffer = getattr(service, "buffer", None)
    preview_cache = getattr(service, "_preview_cache", None) or getattr(service, "preview_cache", None)
    transfer_service = getattr(service, "_transfer_service", None)

    if (
        shared_state is None
        or main_db is None
        or metadata_manager is None
        or not _is_client_connected(getattr(shared_state, "client", None))
    ):
        return stats

    target_version = app_info.APP_VERSION
    pending_rows = await asyncio.to_thread(
        _query_files_pending_format_alignment, main_db, target_version
    )
    stats["scanned"] = len(pending_rows)
    if not pending_rows:
        return stats

    ordered_rules = sorted(
        FILE_FORMAT_MIGRATION_RULES,
        key=lambda rule: _parse_version_tuple(rule.target_version),
    )

    batch_stamp_updates: list[tuple[int, str | None]] = []
    rule_work_items: list[tuple[Dict[str, Any], list[FileFormatRule]]] = []

    for row in pending_rows:
        fid = int(row["file_id"])
        is_forwarded = row.get("forward_key") is not None
        has_content = (row.get("size") or 0) > 0 and row.get("map_msg_id") is not None
        if is_forwarded or not has_content:
            batch_stamp_updates.append((fid, target_version))
            continue

        ext = os.path.splitext(str(row.get("name") or ""))[1].lower()
        file_ver_tuple = _parse_version_tuple(row.get("format_ver"))
        applicable_rules = [
            rule
            for rule in ordered_rules
            if file_ver_tuple < _parse_version_tuple(rule.target_version)
            and (rule.extensions is None or ext in rule.extensions)
            and (not rule.requires_encrypted or not is_forwarded)
        ]
        if not applicable_rules:
            batch_stamp_updates.append((fid, target_version))
        else:
            rule_work_items.append((row, applicable_rules))

    needs_cloud_sync = False
    file_repo = FileRepository(main_db)
    if batch_stamp_updates:
        await asyncio.to_thread(file_repo.update_file_format_vers_batch, batch_stamp_updates)
        stats["stamped"] = len(batch_stamp_updates)
        needs_cloud_sync = True

    attempted = attempted_file_ids if attempted_file_ids is not None else set()
    client = getattr(shared_state, "client", None)
    api_id = getattr(shared_state, "api_id", None)
    stop_pass = False

    for batch_start in range(0, len(rule_work_items), _MAP_PREFETCH_BATCH_SIZE):
        if stop_pass:
            break
        slice_items = [
            (row, rules)
            for row, rules in rule_work_items[batch_start : batch_start + _MAP_PREFETCH_BATCH_SIZE]
            if int(row["file_id"]) not in attempted
        ]
        if not slice_items:
            continue

        can_continue = await _wait_while_busy_or_stopped(
            service, transfer_service, shared_state, busy_poll_seconds=busy_poll_seconds
        )
        if not can_continue:
            break

        # Prefetch maps in batches so already-migrated m.sb_v >= 1 videos skip individual RPCs.
        slice_map_ids = [
            int(row["map_msg_id"])
            for row, rules in slice_items
            if row.get("map_msg_id") is not None
            and any(rule.name == "video_512kb_subblocks" for rule in rules)
        ]
        prefetched_maps: Dict[int, Dict[str, Any]] = {}
        if len(slice_map_ids) >= 2:
            try:
                prefetched_maps = await _prefetch_maps_batched(
                    client, api_id, metadata_manager, slice_map_ids
                )
            except asyncio.CancelledError:
                raise
            except FloodWaitError as fw:
                if fw.seconds <= max_flood_wait_sleep_seconds:
                    logger.info(
                        "Batched map prefetch hit FloodWait (%ss); sleeping before continuing.",
                        fw.seconds,
                    )
                    await asyncio.sleep(float(fw.seconds) + 1.0)
                else:
                    logger.warning(
                        "Batched map prefetch hit long FloodWait (%ss > %ss); pausing pass until next login.",
                        fw.seconds,
                        max_flood_wait_sleep_seconds,
                    )
                    break

        batch_sbv_stamps: list[tuple[int, str | None]] = []
        remaining_items: list[tuple[Dict[str, Any], list[FileFormatRule]]] = []
        for file_row, applicable_rules in slice_items:
            fid = int(file_row["file_id"])
            raw_mid = file_row.get("map_msg_id")
            prefetched_entry = prefetched_maps.get(int(raw_mid)) if raw_mid is not None else None
            # Only fast-stamp when video_512kb_subblocks is the sole pending rule so newer rules still execute.
            if (
                len(applicable_rules) == 1
                and applicable_rules[0].name == "video_512kb_subblocks"
                and _has_legacy_sbv_marker(prefetched_entry, fid)
            ):
                attempted.add(fid)
                batch_sbv_stamps.append((fid, target_version))
                stats["already_upgraded"] += 1
            else:
                remaining_items.append((file_row, applicable_rules))

        if batch_sbv_stamps:
            await asyncio.to_thread(file_repo.update_file_format_vers_batch, batch_sbv_stamps)
            needs_cloud_sync = True

        # Batch-probe part-1 chunk messages for sender_id routing across the remaining slice.
        p1_global_ids: List[int] = []
        for file_row, applicable_rules in remaining_items:
            if not any(rule.name == "video_512kb_subblocks" for rule in applicable_rules):
                continue
            raw_mid = file_row.get("map_msg_id")
            fid_str = str(int(file_row["file_id"]))
            prefetched_entry = prefetched_maps.get(int(raw_mid)) if raw_mid is not None else None
            if not isinstance(prefetched_entry, dict):
                continue
            file_entry = prefetched_entry.get(fid_str)
            if not isinstance(file_entry, dict):
                continue
            raw_chunks = file_entry.get("c")
            if not isinstance(raw_chunks, list):
                continue
            for c in raw_chunks:
                if isinstance(c, (list, tuple)) and len(c) >= 3 and int(c[0]) == 1:
                    p1_global_ids.append(int(c[1]))
                    break

        prefetched_chunk_msgs: Dict[int, Any] = {}
        if len(p1_global_ids) >= 2:
            try:
                prefetched_chunk_msgs = await _prefetch_chunk_messages_batched(shared_state, p1_global_ids)
            except asyncio.CancelledError:
                raise
            except FloodWaitError as fw:
                if fw.seconds <= max_flood_wait_sleep_seconds:
                    logger.info(
                        "Batched chunk sender probe hit FloodWait (%ss); sleeping before continuing.",
                        fw.seconds,
                    )
                    await asyncio.sleep(float(fw.seconds) + 1.0)
                else:
                    logger.warning(
                        "Batched chunk sender probe hit long FloodWait (%ss > %ss); pausing pass until next login.",
                        fw.seconds,
                        max_flood_wait_sleep_seconds,
                    )
                    break

        slice_deferred_deletes: List[int] = []
        slice_needs_sync = False

        for file_row, applicable_rules in remaining_items:
            file_id = int(file_row["file_id"])
            if file_id in attempted:
                continue

            can_continue = await _wait_while_busy_or_stopped(
                service, transfer_service, shared_state, busy_poll_seconds=busy_poll_seconds
            )
            if not can_continue:
                stop_pass = True
                break

            attempted.add(file_id)
            try:
                any_upgraded = False
                all_completed = True
                current_row = dict(file_row)
                raw_mid = file_row.get("map_msg_id")
                prefetched_entry = prefetched_maps.get(int(raw_mid)) if raw_mid is not None else None
                for rule in applicable_rules:
                    handler_kwargs: Dict[str, Any] = {
                        "stream_buffer": stream_buffer,
                        "preview_cache": preview_cache,
                        "active_video_content_id": getattr(service, "_active_video_content_id", None),
                    }
                    if rule.name == "video_512kb_subblocks":
                        if isinstance(prefetched_entry, dict):
                            handler_kwargs["prefetched_map_data"] = prefetched_entry
                        if prefetched_chunk_msgs:
                            handler_kwargs["prefetched_chunk_msgs"] = prefetched_chunk_msgs
                        handler_kwargs["deferred_delete_ids"] = slice_deferred_deletes
                    outcome = await rule.handler(
                        current_row,
                        main_db,
                        metadata_manager,
                        shared_state,
                        **handler_kwargs,
                    )
                    if outcome == "upgraded":
                        any_upgraded = True
                        slice_needs_sync = True
                        current_row["format_ver"] = rule.target_version
                    elif outcome == "already_upgraded":
                        needs_cloud_sync = True
                        current_row["format_ver"] = rule.target_version
                    else:
                        all_completed = False
                        break

                if not all_completed:
                    stats["skipped"] += 1
                    continue

                stored_ver = await asyncio.to_thread(_read_current_format_ver, main_db, file_id)
                if stored_ver != target_version:
                    await asyncio.to_thread(file_repo.update_file_format_ver, file_id, target_version)
                    needs_cloud_sync = True
                if any_upgraded:
                    stats["upgraded"] += 1
                    if inter_item_delay_seconds > 0:
                        await asyncio.sleep(float(inter_item_delay_seconds))
                else:
                    stats["already_upgraded"] += 1
            except asyncio.CancelledError:
                raise
            except FloodWaitError as fw:
                if fw.seconds <= max_flood_wait_sleep_seconds:
                    logger.info(
                        "Legacy video sub-block backfill hit FloodWait (%ss) for file_id=%s; sleeping.",
                        fw.seconds,
                        file_id,
                    )
                    await asyncio.sleep(float(fw.seconds) + 1.0)
                    continue
                logger.warning(
                    "Legacy video sub-block backfill hit long FloodWait (%ss > %ss); pausing pass until next login.",
                    fw.seconds,
                    max_flood_wait_sleep_seconds,
                )
                stop_pass = True
                break
            except Exception as exc:
                stats["failed"] += 1
                logger.warning(
                    "Legacy video sub-block backfill failed for file_id=%s: %s",
                    file_id,
                    exc,
                )

        if slice_deferred_deletes or slice_needs_sync:
            if _is_client_connected(client):
                synced_ok = await _sync_cloud_db_confirmed(client, metadata_manager, shared_state)
                if synced_ok:
                    needs_cloud_sync = False
                    if slice_deferred_deletes:
                        await _delete_cloud_messages_best_effort(
                            client, shared_state, slice_deferred_deletes
                        )
                else:
                    logger.warning(
                        "Skipping batched deletion of %d replaced Telegram messages because cloud DB sync was not confirmed.",
                        len(slice_deferred_deletes),
                    )

    if needs_cloud_sync and _is_client_connected(getattr(shared_state, "client", None)):
        await _sync_cloud_db_confirmed(
            getattr(shared_state, "client", None), metadata_manager, shared_state
        )

    return stats
