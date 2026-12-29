"""Compatibility recovery and active thumbnail backfill for v2.3.0 uploaded videos."""

import asyncio
import glob
import logging
import os
import sqlite3
import tempfile
import time
from collections import defaultdict
from typing import Any, Callable, Dict, List, Optional, Set
from urllib.parse import parse_qs, quote, urlsplit

logger = logging.getLogger(__name__)

# Unified image extension set aligned across backend preview/thumbnail generation and frontend gallery.
IMAGE_THUMBNAIL_EXTENSIONS: frozenset[str] = frozenset({
    ".jpg",
    ".jpeg",
    ".png",
    ".gif",
    ".bmp",
    ".webp",
    ".ico",
    ".tiff",
    ".tif",
    ".jfif",
})

# Unified video extension set covering previewable containers from v2.3.0+ (aligned with file_list_view.js).
VIDEO_THUMBNAIL_EXTENSIONS: frozenset[str] = frozenset({
    ".mp4",
    ".avi",
    ".mkv",
    ".mov",
    ".wmv",
    ".webm",
    ".flv",
    ".m4v",
    ".ts",
    ".mts",
    ".m2ts",
    ".mpg",
    ".mpeg",
    ".3gp",
})

_NON_FASTSTART_EXTENSIONS: frozenset[str] = frozenset({".mp4", ".mov", ".m4v"})


def _is_client_connected(client: Any) -> bool:
    if client is None:
        return False
    is_conn = getattr(client, "is_connected", None)
    if callable(is_conn):
        try:
            return bool(is_conn())
        except Exception:
            return False
    return True


def _load_pending_task_thumbnails(queue_repo: Any) -> List[Dict[str, Any]]:
    get_all = getattr(queue_repo, "get_all_task_thumbnails", None)
    if callable(get_all):
        return list(get_all() or [])
    db = getattr(queue_repo, "db", None)
    if db is None or not hasattr(db, "locked_connection"):
        return []
    with db.locked_connection() as conn:
        cur = conn.cursor()
        cur.execute("SELECT id, task_id, target_folder_id, file_id, thumbnail_blob FROM task_thumbnails ORDER BY id")
        return [dict(row) for row in cur.fetchall()]


def _delete_task_thumbnails_by_ids(queue_repo: Any, row_ids: List[int]) -> None:
    if not row_ids:
        return
    del_fn = getattr(queue_repo, "delete_task_thumbnails_by_ids", None)
    if callable(del_fn):
        del_fn(row_ids)
        return
    db = getattr(queue_repo, "db", None)
    if db is None or not hasattr(db, "locked_connection"):
        return
    with db.locked_connection() as conn:
        with conn:
            for i in range(0, len(row_ids), 900):
                batch = row_ids[i:i + 900]
                ph = ",".join("?" for _ in batch)
                conn.execute(f"DELETE FROM task_thumbnails WHERE id IN ({ph})", batch)


def _filter_existing_file_ids(main_db: Any, file_ids: List[int]) -> Set[int]:
    if not file_ids:
        return set()
    existing: Set[int] = set()
    unique_ids = list(dict.fromkeys(int(fid) for fid in file_ids if fid is not None))
    with main_db.locked_connection() as conn:
        cur = conn.cursor()
        for i in range(0, len(unique_ids), 900):
            batch = unique_ids[i:i + 900]
            ph = ",".join("?" for _ in batch)
            cur.execute(f"SELECT id FROM files WHERE id IN ({ph})", batch)
            for row in cur.fetchall():
                existing.add(int(row[0]))
    return existing


def _mark_files_has_thumb(main_db: Any, file_ids: List[int]) -> int:
    clean_ids = list(dict.fromkeys(int(fid) for fid in file_ids if fid is not None))
    if not clean_ids:
        return 0
    updated = 0
    with main_db.batch_write():
        with main_db.transaction() as conn:
            cur = conn.cursor()
            for i in range(0, len(clean_ids), 900):
                batch = clean_ids[i:i + 900]
                ph = ",".join("?" for _ in batch)
                if hasattr(main_db, "_execute_write"):
                    main_db._execute_write(
                        cur,
                        f"UPDATE files SET has_thumb = 1 WHERE id IN ({ph}) AND COALESCE(has_thumb, 0) != 1",
                        tuple(batch),
                        score=1,
                    )
                    updated += int(cur.rowcount or 0)
                else:
                    cur.execute(
                        f"UPDATE files SET has_thumb = 1 WHERE id IN ({ph}) AND COALESCE(has_thumb, 0) != 1",
                        tuple(batch),
                    )
                    updated += int(cur.rowcount or 0)
    return updated


async def recover_orphaned_task_thumbnails(
    queue_repo: Any,
    main_db: Any,
    thumb_manager: Any,
    metadata_manager: Any,
    client: Any,
    shared_state: Any,
    refresh_callback: Optional[Callable[[List[int]], Any]] = None,
    *,
    pack_publisher: Any = None,
) -> Dict[str, int]:
    """Flush pending v2.3.0 ``task_thumbnails`` blobs into TDTP packs (or legacy ``thumbs.db``).

    Stale rows whose target ``file_id`` no longer exists in ``main_db.files`` are purged.
    Rows whose cloud publish fails are retained for retry on the next run.
    """
    rows = await asyncio.to_thread(_load_pending_task_thumbnails, queue_repo)
    if not rows:
        return {"recovered_files": 0, "updated_folders": 0, "purged_stale": 0, "failed_folders": 0}

    candidate_fids = [int(r["file_id"]) for r in rows if r.get("file_id") is not None]
    existing_fids = await asyncio.to_thread(_filter_existing_file_ids, main_db, candidate_fids)

    stale_row_ids: List[int] = []
    blobs_by_folder: Dict[int, Dict[int, bytes]] = defaultdict(dict)
    row_ids_by_folder: Dict[int, List[int]] = defaultdict(list)

    for row in rows:
        row_id = row.get("id")
        fid = row.get("file_id")
        folder_id = row.get("target_folder_id")
        blob = row.get("thumbnail_blob")
        if fid is None or folder_id is None or not blob or int(fid) not in existing_fids:
            if row_id is not None:
                stale_row_ids.append(int(row_id))
            continue
        blobs_by_folder[int(folder_id)][int(fid)] = bytes(blob)
        if row_id is not None:
            row_ids_by_folder[int(folder_id)].append(int(row_id))

    if stale_row_ids:
        await asyncio.to_thread(_delete_task_thumbnails_by_ids, queue_repo, stale_row_ids)

    if pack_publisher is not None and blobs_by_folder:
        flat_thumbs: Dict[int, bytes] = {}
        row_ids_by_fid: Dict[int, List[int]] = defaultdict(list)
        for row in rows:
            row_id = row.get("id")
            fid = row.get("file_id")
            folder_id = row.get("target_folder_id")
            blob = row.get("thumbnail_blob")
            if fid is None or folder_id is None or not blob or int(fid) not in existing_fids:
                continue
            int_fid = int(fid)
            flat_thumbs[int_fid] = bytes(blob)
            if row_id is not None:
                row_ids_by_fid[int_fid].append(int(row_id))

        recovered_files = 0
        updated_folder_ids: List[int] = []
        failed_folders = 0
        if flat_thumbs and _is_client_connected(client):
            try:
                from core_app.application.health._common import ensure_webp_thumbnail

                webp_map: Dict[int, bytes] = {}
                for fid_key, raw_blob in flat_thumbs.items():
                    converted = await asyncio.to_thread(ensure_webp_thumbnail, raw_blob)
                    if converted:
                        webp_map[fid_key] = converted
                persisted = await pack_publisher.publish_thumbnails(client, webp_map) if webp_map else {}
                persisted_row_ids = [
                    rid for fid_key in persisted for rid in row_ids_by_fid.get(fid_key, [])
                ]
                if persisted_row_ids:
                    await asyncio.to_thread(_delete_task_thumbnails_by_ids, queue_repo, persisted_row_ids)
                recovered_files = len(persisted)
                updated_folder_ids = [
                    folder_id
                    for folder_id, tmap in blobs_by_folder.items()
                    if any(fid_key in persisted for fid_key in tmap)
                ]
                failed_folders = sum(
                    1
                    for folder_id, tmap in blobs_by_folder.items()
                    if any(fid_key not in persisted for fid_key in tmap)
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                failed_folders = len(blobs_by_folder)
                logger.warning("Failed recovering orphaned thumbnails into TDTP packs: %s", exc)
        if updated_folder_ids and callable(refresh_callback):
            try:
                refresh_callback(updated_folder_ids)
            except Exception as exc:
                logger.debug("Folder refresh callback failed after thumbnail recovery: %s", exc)
        return {
            "recovered_files": recovered_files,
            "updated_folders": len(updated_folder_ids),
            "purged_stale": len(stale_row_ids),
            "failed_folders": failed_folders,
        }

    recovered_files = 0
    updated_folder_ids = []
    failed_folders = 0
    group_id = getattr(shared_state, "group_id", None)

    for folder_id, thumb_map in blobs_by_folder.items():
        try:
            await asyncio.to_thread(thumb_manager.save_thumbnails, thumb_map)
            await asyncio.to_thread(_mark_files_has_thumb, main_db, list(thumb_map.keys()))
            if metadata_manager is not None and _is_client_connected(client) and group_id is not None:
                await metadata_manager.update_folder_thumbnails(
                    client,
                    group_id,
                    folder_id,
                    thumb_map,
                    thumb_manager,
                    updated_file_ids=list(thumb_map.keys()),
                )
                await asyncio.to_thread(_delete_task_thumbnails_by_ids, queue_repo, row_ids_by_folder[folder_id])
            recovered_files += len(thumb_map)
            updated_folder_ids.append(folder_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            failed_folders += 1
            logger.warning("Failed recovering orphaned thumbnails for folder %s: %s", folder_id, exc)

    if updated_folder_ids and callable(refresh_callback):
        try:
            refresh_callback(updated_folder_ids)
        except Exception as exc:
            logger.debug("Folder refresh callback failed after thumbnail recovery: %s", exc)

    if recovered_files or stale_row_ids:
        logger.info(
            "Recovered %d orphaned task thumbnail(s) across %d folder(s) (purged=%d, failed_folders=%d).",
            recovered_files,
            len(updated_folder_ids),
            len(stale_row_ids),
            failed_folders,
        )

    return {
        "recovered_files": recovered_files,
        "updated_folders": len(updated_folder_ids),
        "purged_stale": len(stale_row_ids),
        "failed_folders": failed_folders,
    }


def repair_cross_folder_dedup_thumb_links(main_db: Any) -> int:
    """Idempotently backfill ``thumb_src_folder_id`` for files deduplicated across multiple folders.

    Finds ``files`` rows with ``has_thumb = 1`` and ``thumb_src_folder_id IS NULL`` that are
    mapped into more than one folder, and points ``thumb_src_folder_id`` to the earliest mapped
    folder that has a cloud ``thumbs_db_msg_id`` (falling back to the earliest mapped folder).
    """
    updated = 0
    with main_db.batch_write():
        with main_db.transaction() as conn:
            cur = conn.cursor()
            cur.execute(
                """
                SELECT m.file_id, m.folder_id,
                       CASE WHEN fd.thumbs_db_msg_id IS NOT NULL AND fd.thumbs_db_msg_id != 0 THEN 0 ELSE 1 END AS pkg_rank,
                       m.id AS map_id
                FROM file_folder_map m
                JOIN files f ON m.file_id = f.id
                JOIN folders fd ON m.folder_id = fd.id
                WHERE COALESCE(f.has_thumb, 0) = 1
                  AND f.thumb_src_folder_id IS NULL
                  AND m.file_id IN (
                      SELECT file_id FROM file_folder_map
                      GROUP BY file_id
                      HAVING COUNT(DISTINCT folder_id) > 1
                  )
                ORDER BY m.file_id ASC, pkg_rank ASC, m.id ASC
                """
            )
            chosen_src: Dict[int, int] = {}
            for row in cur.fetchall():
                fid = int(row[0])
                if fid not in chosen_src:
                    chosen_src[fid] = int(row[1])

            for fid, src_folder_id in chosen_src.items():
                if hasattr(main_db, "_execute_write"):
                    main_db._execute_write(
                        cur,
                        "UPDATE files SET thumb_src_folder_id = ? WHERE id = ? AND thumb_src_folder_id IS NULL",
                        (src_folder_id, fid),
                        score=1,
                    )
                else:
                    cur.execute(
                        "UPDATE files SET thumb_src_folder_id = ? WHERE id = ? AND thumb_src_folder_id IS NULL",
                        (src_folder_id, fid),
                    )
                updated += int(cur.rowcount or 0)

    if updated:
        logger.info("Repaired thumb_src_folder_id for %d cross-folder deduplicated file(s).", updated)
    return updated


def _query_active_media_files(main_db: Any, *, include_images: bool = False) -> List[Dict[str, Any]]:
    """Query active (non-trashed) video (and optionally image) files joined with their folder(s)."""
    from core_app.infrastructure.database.main_db.database import FOLDER_TYPE_SHARED_ROOT

    allowed_exts = (
        VIDEO_THUMBNAIL_EXTENSIONS | IMAGE_THUMBNAIL_EXTENSIONS
        if include_images
        else VIDEO_THUMBNAIL_EXTENSIONS
    )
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
            SELECT m.folder_id, m.file_id, m.name, f.size, f.hash,
                   COALESCE(f.has_thumb, 0) AS has_thumb,
                   f.thumb_src_folder_id, f.forward_key,
                   m.id AS map_id, f.preview_msg_id,
                   EXISTS (
                       SELECT 1 FROM folder_tree ft
                       WHERE ft.folder_id = m.folder_id AND ft.folder_type = ?
                   ) AS is_in_shared_zone
            FROM file_folder_map m
            JOIN files f ON m.file_id = f.id
            JOIN folders fd ON m.folder_id = fd.id
            WHERE f.size > 0
              AND fd.name != 'Recycle Bin'
              AND NOT EXISTS (
                  SELECT 1 FROM trash_metadata tm
                  WHERE tm.item_id = m.id AND tm.item_type = 'file'
              )
              AND NOT EXISTS (
                  SELECT 1 FROM trash_metadata tm
                  WHERE tm.item_id = m.folder_id AND tm.item_type = 'folder'
              )
            ORDER BY m.file_id ASC, m.folder_id ASC
            """,
            (FOLDER_TYPE_SHARED_ROOT,),
        )
        rows = [dict(row) for row in cur.fetchall()]
    media: List[Dict[str, Any]] = []
    for row in rows:
        ext = os.path.splitext(str(row.get("name") or ""))[1].lower()
        if ext in allowed_exts:
            row["ext"] = ext
            row["media_kind"] = "image" if ext in IMAGE_THUMBNAIL_EXTENSIONS else "video"
            media.append(row)
    return media


async def _hydrate_missing_cloud_thumb_packages(
    main_db: Any,
    thumb_manager: Any,
    shared_state: Any,
    client: Any,
    folder_ids: Set[int],
) -> None:
    """Pull cloud ``thumbs.db`` packages for folders with ``has_thumb = 1`` videos missing locally."""
    if not folder_ids or not _is_client_connected(client):
        return
    from core_app.core import utils
    from core_app.infrastructure.telegram import telegram_comms

    def _load_folder_pkgs():
        ids = list(folder_ids)
        pkgs = []
        with main_db.locked_connection() as conn:
            cur = conn.cursor()
            for i in range(0, len(ids), 900):
                batch = ids[i:i + 900]
                ph = ",".join("?" for _ in batch)
                cur.execute(
                    f"SELECT id, thumbs_db_msg_id, thumbs_db_hash FROM folders WHERE id IN ({ph})",
                    batch,
                )
                pkgs.extend([dict(row) for row in cur.fetchall()])
        return pkgs

    pkgs = await asyncio.to_thread(_load_folder_pkgs)
    for pkg in pkgs:
        msg_id = pkg.get("thumbs_db_msg_id")
        if not msg_id:
            continue
        try:
            g_idx, raw_id = utils.decode_global_msg_id(msg_id)
            target_gid = shared_state.get_telegram_group_id(g_idx) if shared_state else None
            if not target_gid:
                continue
            hub = getattr(shared_state, "client_hub", None) if shared_state is not None else None
            if hub is not None and callable(getattr(hub, "execute", None)):
                from core_app.infrastructure.telegram.client_hub import (
                    ClientOp,
                    ClientPriority,
                    RequestScope,
                    RoutingPolicy,
                )

                db_bytes = await hub.execute(
                    {
                        "source": "migration.thumbnail_compat",
                        "priority": ClientPriority.P5_BACKGROUND_MAINTENANCE,
                        "op": ClientOp.DOWNLOAD_BYTES,
                        "target": {
                            "scope": RequestScope.STORAGE_GROUP,
                            "group_id": int(target_gid),
                            "raw_msg_id": int(raw_id),
                        },
                        "routing": {
                            "policy": RoutingPolicy.OWNER_BOT_OR_MAIN,
                            "allow_main_fallback": True,
                        },
                        "payload": {
                            "encrypt_mode": "decrypt_chunk",
                            "crypto_hash": str(pkg.get("thumbs_db_hash") or ""),
                        },
                    }
                )
            else:
                db_bytes = await telegram_comms.download_data_as_bytes(
                    client, target_gid, [raw_id], pkg.get("thumbs_db_hash")
                )
            if db_bytes:
                await asyncio.to_thread(thumb_manager.import_package_bytes, db_bytes)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("Skipping cloud thumbs.db hydrate for folder %s: %s", pkg.get("id"), exc)


async def _extract_media_thumbnail_from_bytes(data: bytes, ext: str, media_kind: str = "video") -> Optional[bytes]:
    """Write media bytes to a temporary file with original extension and extract a thumbnail."""
    if not data:
        return None
    tmp_path = None
    try:
        def _write_temp():
            fd, path = tempfile.mkstemp(suffix=ext or (".jpg" if media_kind == "image" else ".mp4"), prefix="tdrive_thumb_bf_")
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(data)
                return path
            except Exception:
                try:
                    os.unlink(path)
                except OSError:
                    pass
                raise

        tmp_path = await asyncio.to_thread(_write_temp)
        if media_kind == "image":
            from core_app.application.preview.image.viewer import ImagePreviewer

            _prev, thumb_bytes = await asyncio.to_thread(ImagePreviewer.generate_preview_and_thumbnail, tmp_path)
            return thumb_bytes
        from core_app.application.file_system.thumbnail.video_generator import VideoThumbnailGenerator

        return await asyncio.to_thread(VideoThumbnailGenerator.generate, tmp_path)
    finally:
        if tmp_path:
            try:
                await asyncio.to_thread(os.unlink, tmp_path)
            except OSError:
                pass


def _build_backfill_stream_url(stream_url: str) -> str:
    """Append background, non-readahead flags to a local backfill stream URL."""
    if not stream_url:
        return ""
    query_keys = {k.lower() for k in parse_qs(urlsplit(stream_url).query)}
    params: list[str] = []
    if "readahead" not in query_keys:
        params.append("readahead=0")
    if "background" not in query_keys:
        params.append("background=1")
    if not params:
        return stream_url
    sep = "&" if "?" in stream_url else "?"
    return f"{stream_url}{sep}{'&'.join(params)}"


def _cleanup_backfill_stream(video_player: Any, stream_buffer: Any, content_id: int) -> None:
    """Best-effort cancel active local proxy streams and readaheads for one backfill item."""
    if video_player is not None:
        cancel_streams = getattr(video_player, "cancel_streams", None)
        if callable(cancel_streams):
            try:
                cancel_streams(content_id)
            except Exception as exc:
                logger.debug("Backfill stream cleanup failed for file_id=%s: %s", content_id, exc)
    if stream_buffer is not None:
        cancel_readaheads = getattr(stream_buffer, "cancel_readaheads", None)
        if callable(cancel_readaheads):
            try:
                cancel_readaheads(content_id)
            except Exception as exc:
                logger.debug("Backfill readahead cleanup failed for file_id=%s: %s", content_id, exc)


async def _wait_while_transfers_busy(
    transfer_service: Any,
    poll_seconds: float = 2.0,
    max_wait_rounds: Optional[int] = None,
    *,
    shared_state: Any = None,
) -> bool:
    """Yield background backfill while user transfers are active; return False on disconnect or shutdown."""
    def _should_abort() -> bool:
        if getattr(transfer_service, "_is_closing", False) or getattr(shared_state, "_is_closing", False):
            return True
        if shared_state is not None and not _is_client_connected(getattr(shared_state, "client", None)):
            return True
        return False

    if _should_abort():
        return False
    if transfer_service is None or not callable(getattr(transfer_service, "has_active_transfers", None)):
        return True
    rounds = 0
    while max_wait_rounds is None or rounds < max_wait_rounds:
        if _should_abort():
            return False
        if not transfer_service.has_active_transfers():
            return True
        await asyncio.sleep(max(0.0, float(poll_seconds)))
        rounds += 1
    return True


async def backfill_missing_video_thumbnails(
    main_db: Any,
    thumb_manager: Any,
    metadata_manager: Any,
    stream_buffer: Any,
    shared_state: Any,
    transfer_service: Any = None,
    refresh_callback: Optional[Callable[[List[int]], Any]] = None,
    *,
    max_prefix_bytes: int = 8 * 1024 * 1024,
    max_fallback_full_bytes: int = 24 * 1024 * 1024,
    max_image_bytes: int = 16 * 1024 * 1024,
    include_images: bool = False,
    attempted_file_ids: Optional[Set[int]] = None,
    busy_poll_seconds: float = 2.0,
    video_player: Any = None,
    defer_legacy_videos_to_preview_backfill: bool = False,
) -> Dict[str, int]:
    """Actively backfill missing thumbnails for existing cloud videos (and optionally images).

    - Checks local cache and hydrates existing cloud ``thumbs.db`` packages first so media
      that already have cloud thumbnails are never re-downloaded.
    - Downloads only the leading prefix chunk for videos (with bounded EOF-``moov`` retry for
      small MP4/MOV/M4V) or full bytes up to ``max_image_bytes`` for images, extracts a thumbnail,
      saves locally, sets ``files.has_thumb = 1``, and pushes updated folder ``thumbs.db`` packages.
    """
    client = getattr(shared_state, "client", None)
    if not _is_client_connected(client) or stream_buffer is None or thumb_manager is None:
        return {"scanned": 0, "skipped_existing": 0, "backfilled": 0, "failed": 0}

    attempted = attempted_file_ids if attempted_file_ids is not None else set()
    media_rows = await asyncio.to_thread(_query_active_media_files, main_db, include_images=include_images)
    if not media_rows:
        return {"scanned": 0, "skipped_existing": 0, "backfilled": 0, "failed": 0}

    all_fids = list(dict.fromkeys(int(v["file_id"]) for v in media_rows))
    existing_ids = await asyncio.to_thread(thumb_manager.get_existing_file_ids, all_fids)

    # Hydrate cloud thumbs.db once for any folder claiming has_thumb=1 items absent from local cache.
    hydrate_folders: Set[int] = set()
    for v in media_rows:
        if int(v["has_thumb"]) == 1 and int(v["file_id"]) not in existing_ids:
            src_fid = v.get("thumb_src_folder_id") or v["folder_id"]
            hydrate_folders.add(int(src_fid))
    if hydrate_folders:
        await _hydrate_missing_cloud_thumb_packages(main_db, thumb_manager, shared_state, client, hydrate_folders)
        existing_ids = await asyncio.to_thread(thumb_manager.get_existing_file_ids, all_fids)

    # Deduplicate missing candidates by content file_id while remembering every folder mapping.
    candidates: Dict[int, Dict[str, Any]] = {}
    folders_by_fid: Dict[int, Set[int]] = defaultdict(set)
    for v in media_rows:
        fid = int(v["file_id"])
        folders_by_fid[fid].add(int(v["folder_id"]))
        if fid in existing_ids or fid in attempted:
            continue
        if (
            defer_legacy_videos_to_preview_backfill
            and v.get("media_kind") == "video"
            and v.get("preview_msg_id") is None
            and not bool(v.get("is_in_shared_zone"))
        ):
            # Pass 2 (backfill_legacy_video_thumbs_and_previews) upgrades non-Shared-Zone legacy
            # videos in one HTTP Range pass for both the 25% cover and the Animated WebP preview.
            continue
        if fid not in candidates:
            candidates[fid] = v

    skipped_existing = len(all_fids) - len(candidates)
    if not candidates:
        return {"scanned": len(all_fids), "skipped_existing": skipped_existing, "backfilled": 0, "failed": 0}

    backfilled = 0
    failed = 0
    group_id = getattr(shared_state, "group_id", None)
    api_id = getattr(shared_state, "api_id", None)
    updated_any_db = False

    for fid, info in candidates.items():
        if not _is_client_connected(getattr(shared_state, "client", None)):
            break
        if not await _wait_while_transfers_busy(
            transfer_service, poll_seconds=busy_poll_seconds, shared_state=shared_state
        ):
            break

        file_size = int(info.get("size") or 0)
        file_hash = str(info.get("hash") or "")
        ext = str(info.get("ext") or ".mp4")
        media_kind = str(info.get("media_kind") or "video")
        forward_key = info.get("forward_key")
        if file_size <= 0 or (not file_hash and not forward_key):
            attempted.add(fid)
            failed += 1
            continue
        if media_kind == "image" and file_size > int(max_image_bytes):
            attempted.add(fid)
            continue

        attempted.add(fid)
        try:
            read_len = file_size if media_kind == "image" else min(file_size, int(max_prefix_bytes))
            category = "image_thumb_backfill" if media_kind == "image" else "video_thumb_backfill"
            media_bytes = await stream_buffer.read(
                fid,
                0,
                read_len,
                file_size,
                file_hash,
                category=category,
                readahead=False,
                forward_key=forward_key,
                realtime_demand=False,
            )
            thumb_bytes = await _extract_media_thumbnail_from_bytes(media_bytes, ext, media_kind=media_kind)

            # Retry once with full file bytes for small non-faststart MP4/MOV/M4V (EOF moov atom).
            if (
                not thumb_bytes
                and media_kind == "video"
                and ext in _NON_FASTSTART_EXTENSIONS
                and read_len < file_size <= int(max_fallback_full_bytes)
            ):
                full_bytes = await stream_buffer.read(
                    fid,
                    0,
                    file_size,
                    file_size,
                    file_hash,
                    category="video_thumb_backfill",
                    readahead=False,
                    forward_key=forward_key,
                    realtime_demand=False,
                )
                thumb_bytes = await _extract_media_thumbnail_from_bytes(full_bytes, ext, media_kind="video")

            # Large non-faststart MP4/MOV/M4V fallback: stream via the local HTTP proxy (HTTP Range)
            # instead of downloading > max_fallback_full_bytes through StreamBuffer.
            if (
                not thumb_bytes
                and media_kind == "video"
                and ext in _NON_FASTSTART_EXTENSIONS
                and file_size > int(max_fallback_full_bytes)
                and video_player is not None
                and info.get("map_id") is not None
            ):
                try:
                    if not getattr(video_player, "runner", None):
                        await video_player.start()
                    raw_stream_url = video_player.get_stream_url(int(info["map_id"]))
                    stream_url = _build_backfill_stream_url(raw_stream_url)
                    if stream_url:
                        from core_app.application.file_system.thumbnail.video_generator import (
                            VideoThumbnailGenerator,
                        )

                        try:
                            thumb_bytes = await asyncio.to_thread(VideoThumbnailGenerator.generate, stream_url)
                        finally:
                            _cleanup_backfill_stream(video_player, stream_buffer, fid)
                except asyncio.CancelledError:
                    raise
                except Exception as range_exc:
                    logger.debug(
                        "HTTP Range thumbnail fallback failed for file_id=%s (%s): %s",
                        fid,
                        info.get("name"),
                        range_exc,
                    )

            if not thumb_bytes:
                failed += 1
                logger.warning("Media thumbnail backfill could not decode file_id=%s (%s).", fid, info.get("name"))
                continue

            await asyncio.to_thread(thumb_manager.save_thumbnails, {fid: thumb_bytes})
            db_changed = await asyncio.to_thread(_mark_files_has_thumb, main_db, [fid])
            if db_changed:
                updated_any_db = True

            target_folders = sorted(folders_by_fid[fid])
            if metadata_manager is not None and _is_client_connected(client) and group_id is not None:
                for folder_id in target_folders:
                    await metadata_manager.update_folder_thumbnails(
                        client,
                        group_id,
                        folder_id,
                        {fid: thumb_bytes},
                        thumb_manager,
                        updated_file_ids=[fid],
                    )
            if callable(refresh_callback) and target_folders:
                try:
                    refresh_callback(target_folders)
                except Exception as exc:
                    logger.debug("Folder refresh callback failed after media thumbnail backfill: %s", exc)
            backfilled += 1
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            failed += 1
            logger.warning("Media thumbnail backfill failed for file_id=%s (%s): %s", fid, info.get("name"), exc)

    if updated_any_db and metadata_manager is not None and _is_client_connected(client) and group_id is not None:
        sync_fn = getattr(metadata_manager, "sync_db_to_cloud", None)
        if callable(sync_fn) and api_id is not None:
            try:
                await sync_fn(client, group_id, api_id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("Deferred cloud DB sync after media thumbnail backfill skipped: %s", exc)

    logger.info(
        "Active media thumbnail backfill finished (include_images=%s): scanned=%d, skipped=%d, backfilled=%d, failed=%d",
        include_images,
        len(all_fids),
        skipped_existing,
        backfilled,
        failed,
    )
    return {
        "scanned": len(all_fids),
        "skipped_existing": skipped_existing,
        "backfilled": backfilled,
        "failed": failed,
    }


async def backfill_missing_media_thumbnails(
    main_db: Any,
    thumb_manager: Any,
    metadata_manager: Any,
    stream_buffer: Any,
    shared_state: Any,
    transfer_service: Any = None,
    refresh_callback: Optional[Callable[[List[int]], Any]] = None,
    *,
    max_prefix_bytes: int = 8 * 1024 * 1024,
    max_fallback_full_bytes: int = 24 * 1024 * 1024,
    max_image_bytes: int = 16 * 1024 * 1024,
    attempted_file_ids: Optional[Set[int]] = None,
    busy_poll_seconds: float = 2.0,
    video_player: Any = None,
    defer_legacy_videos_to_preview_backfill: bool = False,
) -> Dict[str, int]:
    """Actively backfill missing thumbnails for both existing cloud videos and images."""
    return await backfill_missing_video_thumbnails(
        main_db,
        thumb_manager,
        metadata_manager,
        stream_buffer,
        shared_state,
        transfer_service=transfer_service,
        refresh_callback=refresh_callback,
        max_prefix_bytes=max_prefix_bytes,
        max_fallback_full_bytes=max_fallback_full_bytes,
        max_image_bytes=max_image_bytes,
        include_images=True,
        attempted_file_ids=attempted_file_ids,
        busy_poll_seconds=busy_poll_seconds,
        video_player=video_player,
        defer_legacy_videos_to_preview_backfill=defer_legacy_videos_to_preview_backfill,
    )


def _query_legacy_video_preview_candidates(main_db: Any) -> List[Dict[str, Any]]:
    """Query active non-shared-zone videos lacking an Animated WebP or on an older preview spec."""
    from core_app.application.file_system.thumbnail.video_generator import VIDEO_PREVIEW_SPEC_VERSION
    from core_app.infrastructure.database.main_db.database import FOLDER_TYPE_SHARED_ROOT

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
            SELECT m.id AS map_id, m.folder_id, m.file_id, m.name, f.size, f.hash,
                   COALESCE(f.has_thumb, 0) AS has_thumb,
                   f.preview_msg_id, f.preview_hash, f.preview_ver,
                   f.thumb_src_folder_id, f.forward_key
            FROM file_folder_map m
            JOIN files f ON m.file_id = f.id
            JOIN folders fd ON m.folder_id = fd.id
            WHERE (f.preview_msg_id IS NULL OR COALESCE(f.preview_ver, 0) < ?)
              AND f.size > 0
              AND fd.name != 'Recycle Bin'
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
            ORDER BY m.file_id ASC, m.folder_id ASC
            """,
            (VIDEO_PREVIEW_SPEC_VERSION, FOLDER_TYPE_SHARED_ROOT),
        )
        rows = [dict(row) for row in cur.fetchall()]
    candidates: List[Dict[str, Any]] = []
    for row in rows:
        ext = os.path.splitext(str(row.get("name") or ""))[1].lower()
        if ext in VIDEO_THUMBNAIL_EXTENSIONS:
            row["ext"] = ext
            candidates.append(row)
    return candidates


async def _delete_replaced_preview_msg_best_effort(
    client: Any,
    shared_state: Any,
    main_db: Any,
    old_preview_msg_id: Optional[int],
) -> None:
    """Best-effort delete a replaced Telegram preview message if no files row references it."""
    if not old_preview_msg_id or not _is_client_connected(client) or shared_state is None or main_db is None:
        return
    try:
        def _count_refs() -> int:
            with main_db.locked_connection() as conn:
                row = conn.execute(
                    "SELECT COUNT(1) FROM files WHERE preview_msg_id = ?",
                    (int(old_preview_msg_id),),
                ).fetchone()
                return int(row[0]) if row else 0

        if await asyncio.to_thread(_count_refs) > 0:
            return

        from core_app.core import utils

        g_idx, raw_msg_id = utils.decode_global_msg_id(int(old_preview_msg_id))
        target_gid = shared_state.get_telegram_group_id(g_idx)
        if target_gid and raw_msg_id:
            await client.delete_messages(target_gid, [raw_msg_id])
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.debug("Best-effort deletion of replaced preview_msg_id=%s skipped: %s", old_preview_msg_id, exc)


async def backfill_legacy_video_thumbs_and_previews(
    main_db: Any,
    thumb_manager: Any,
    metadata_manager: Any,
    stream_buffer: Any,
    video_player: Any,
    shared_state: Any,
    transfer_service: Any = None,
    refresh_callback: Optional[Callable[[List[int]], Any]] = None,
    *,
    attempted_file_ids: Optional[Set[int]] = None,
    busy_poll_seconds: float = 2.0,
    preview_cache: Any = None,
) -> Dict[str, int]:
    """Idempotently upgrade legacy v2 videos with a 25% cover thumbnail and 480px Animated WebP.

    Candidates are rows where ``files.preview_msg_id IS NULL`` or
    ``COALESCE(files.preview_ver, 0) < VIDEO_PREVIEW_SPEC_VERSION``. Already-upgraded, trashed,
    and Shared Zone videos are skipped. Cancellation propagates without partial DB commits.
    """
    zero_stats = {"scanned": 0, "upgraded": 0, "failed": 0}
    if video_player is None or main_db is None or thumb_manager is None or shared_state is None:
        return zero_stats
    client = getattr(shared_state, "client", None)
    if not _is_client_connected(client):
        return zero_stats

    rows = await asyncio.to_thread(_query_legacy_video_preview_candidates, main_db)
    if not rows:
        return zero_stats

    candidates: Dict[int, Dict[str, Any]] = {}
    folders_by_fid: Dict[int, List[int]] = defaultdict(list)
    for row in rows:
        fid = int(row["file_id"])
        folder_id = int(row["folder_id"])
        if folder_id not in folders_by_fid[fid]:
            folders_by_fid[fid].append(folder_id)
        if fid not in candidates:
            candidates[fid] = row

    scanned = len(candidates)
    attempted = attempted_file_ids if attempted_file_ids is not None else set()

    try:
        if not getattr(video_player, "runner", None):
            await video_player.start()
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning("Legacy video preview backfill could not start video streamer: %s", exc)
        return {"scanned": scanned, "upgraded": 0, "failed": 0}

    if not getattr(video_player, "port", None):
        logger.debug("Legacy video preview backfill skipped: video streamer port unavailable.")
        return {"scanned": scanned, "upgraded": 0, "failed": 0}

    upgraded = 0
    failed = 0
    updated_any_db = False
    group_id = getattr(shared_state, "group_id", None)
    api_id = getattr(shared_state, "api_id", None)

    from core_app.application.file_system.thumbnail.video_generator import (
        VIDEO_PREVIEW_SPEC_VERSION,
        VideoThumbnailGenerator,
    )
    from core_app.core import crypto_handler, utils
    from core_app.infrastructure.telegram import telegram_comms

    for fid, info in candidates.items():
        if fid in attempted:
            continue
        if not await _wait_while_transfers_busy(
            transfer_service, poll_seconds=busy_poll_seconds, shared_state=shared_state
        ):
            break

        attempted.add(fid)
        try:
            map_id = int(info["map_id"])
            old_preview_msg_id = info.get("preview_msg_id")
            had_thumb = int(info.get("has_thumb") or 0) == 1
            stream_url = _build_backfill_stream_url(video_player.get_stream_url(map_id))
            if not stream_url:
                failed += 1
                continue

            try:
                thumb_bytes, preview_webp_bytes = await asyncio.to_thread(
                    VideoThumbnailGenerator.generate_with_preview, stream_url
                )
            finally:
                _cleanup_backfill_stream(video_player, stream_buffer, fid)
            if not thumb_bytes and not preview_webp_bytes:
                failed += 1
                logger.warning(
                    "Legacy video preview backfill could not decode file_id=%s (%s).",
                    fid,
                    info.get("name"),
                )
                continue

            new_preview_msg_id = None
            new_preview_hash = None
            if preview_webp_bytes:
                preview_hash = await asyncio.to_thread(crypto_handler.hash_bytes, preview_webp_bytes)
                upload_group_index, target_upload_group_id = utils.get_upload_target(
                    shared_state, shared_state.group_id
                )
                if target_upload_group_id is not None:
                    upload_info = await telegram_comms.upload_data_as_file(
                        client, target_upload_group_id, preview_webp_bytes, preview_hash
                    )
                    if upload_info:
                        raw_preview_msg_id = upload_info[0][1]
                        new_preview_msg_id = utils.encode_global_msg_id(upload_group_index, raw_preview_msg_id)
                        new_preview_hash = preview_hash
                        shared_state.current_group_msg_count += len(upload_info)
                        await telegram_comms.check_and_rotate_group_if_needed(shared_state)
                    else:
                        logger.warning("Legacy video preview upload returned no info for file_id=%s.", fid)
                else:
                    logger.warning(
                        "Legacy video preview upload skipped: target_upload_group_id is None for file_id=%s.",
                        fid,
                    )

            def _update_video_row(
                preview_msg_id,
                preview_hash,
                file_id,
                mark_spec_only: bool,
                has_new_thumb: bool,
            ):
                with main_db.batch_write():
                    with main_db.transaction() as conn:
                        cur = conn.cursor()
                        params: tuple[Any, ...]
                        thumb_clause = ", has_thumb = 1" if has_new_thumb else ""
                        if preview_msg_id is not None:
                            params = (preview_msg_id, preview_hash, VIDEO_PREVIEW_SPEC_VERSION, file_id)
                            sql = (
                                "UPDATE files SET preview_msg_id = ?, preview_hash = ?, preview_ver = ?"
                                f"{thumb_clause} WHERE id = ?"
                            )
                        elif mark_spec_only:
                            params = (VIDEO_PREVIEW_SPEC_VERSION, file_id)
                            sql = f"UPDATE files SET preview_ver = ?{thumb_clause} WHERE id = ?"
                        else:
                            params = (preview_msg_id, preview_hash, file_id)
                            sql = (
                                "UPDATE files SET preview_msg_id = ?, preview_hash = ?"
                                f"{thumb_clause} WHERE id = ?"
                            )
                        if hasattr(main_db, "_execute_write"):
                            main_db._execute_write(cur, sql, params, score=2)
                        else:
                            cur.execute(sql, params)
                        return int(cur.rowcount or 0)

            mark_spec_only = (
                new_preview_msg_id is None
                and preview_webp_bytes is None
                and bool(thumb_bytes)
                and old_preview_msg_id is not None
            )
            db_changed = await asyncio.to_thread(
                _update_video_row,
                new_preview_msg_id,
                new_preview_hash,
                fid,
                mark_spec_only,
                bool(thumb_bytes),
            )
            if db_changed:
                updated_any_db = True

            if new_preview_msg_id is not None and preview_webp_bytes:
                if preview_cache is not None and callable(getattr(preview_cache, "put", None)):
                    try:
                        await asyncio.to_thread(
                            preview_cache.put,
                            fid,
                            preview_webp_bytes,
                            "video_preview",
                            info.get("hash") or "",
                            len(preview_webp_bytes),
                            None,
                            False,
                        )
                    except Exception as cache_exc:
                        logger.debug("Preview cache update failed for file_id=%s: %s", fid, cache_exc)
                if old_preview_msg_id is not None and int(old_preview_msg_id) != int(new_preview_msg_id):
                    await _delete_replaced_preview_msg_best_effort(
                        client, shared_state, main_db, old_preview_msg_id
                    )

            should_refresh_static_thumb = bool(thumb_bytes) and not (old_preview_msg_id is not None and had_thumb)
            if should_refresh_static_thumb:
                await asyncio.to_thread(thumb_manager.save_thumbnails, {fid: thumb_bytes})

            target_folders = sorted(folders_by_fid[fid])
            if (
                should_refresh_static_thumb
                and metadata_manager is not None
                and _is_client_connected(client)
                and group_id is not None
            ):
                for folder_id in target_folders:
                    await metadata_manager.update_folder_thumbnails(
                        client,
                        group_id,
                        folder_id,
                        {fid: thumb_bytes},
                        thumb_manager,
                        updated_file_ids=[fid],
                    )

            try:
                if hasattr(video_player, "invalidate_file_info"):
                    video_player.invalidate_file_info(map_id)
            except Exception as exc:
                logger.debug("VideoStreamer invalidate_file_info failed after backfill: %s", exc)

            if callable(refresh_callback) and target_folders:
                try:
                    refresh_callback(target_folders)
                except Exception as exc:
                    logger.debug("Folder refresh callback failed after legacy video preview backfill: %s", exc)

            if thumb_bytes or new_preview_msg_id is not None:
                upgraded += 1
            else:
                failed += 1
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            failed += 1
            logger.warning(
                "Legacy video preview backfill failed for file_id=%s (%s): %s",
                fid,
                info.get("name"),
                exc,
            )

    if updated_any_db and metadata_manager is not None and _is_client_connected(client) and group_id is not None:
        sync_fn = getattr(metadata_manager, "sync_db_to_cloud", None)
        if callable(sync_fn) and api_id is not None:
            try:
                await sync_fn(client, group_id, api_id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("Deferred cloud DB sync after legacy video preview backfill skipped: %s", exc)

    logger.info(
        "Legacy video preview backfill finished: scanned=%d, upgraded=%d, failed=%d",
        scanned,
        upgraded,
        failed,
    )
    return {"scanned": scanned, "upgraded": upgraded, "failed": failed}


async def backfill_dedup_video_preview_if_missing(
    main_db: Any,
    thumb_manager: Any,
    metadata_manager: Any,
    queue_repo: Any,
    client: Any,
    shared_state: Any,
    main_task_id: str,
    parent_id: int,
    existing_file_id: int,
    file_path: str,
) -> bool:
    """Upgrade a deduplicated legacy video row from its local file without remote download."""
    if not file_path or main_db is None or thumb_manager is None:
        return False

    from core_app.application.file_system.thumbnail.video_generator import (
        VIDEO_PREVIEW_SPEC_VERSION,
        VideoThumbnailGenerator,
    )

    def _load_row_state() -> Optional[Dict[str, Any]]:
        if not hasattr(main_db, "locked_connection"):
            return None
        with main_db.locked_connection() as conn:
            row = conn.execute(
                "SELECT COALESCE(has_thumb, 0) AS has_thumb, preview_msg_id, preview_hash, "
                "COALESCE(preview_ver, 0) AS preview_ver FROM files WHERE id = ?",
                (existing_file_id,),
            ).fetchone()
            if row is None:
                return None
            return {
                "has_thumb": int(row[0] or 0),
                "preview_msg_id": row[1],
                "preview_hash": row[2],
                "preview_ver": int(row[3] or 0),
            }

    try:
        state = await asyncio.to_thread(_load_row_state)
        if state is None:
            return False
        needs_thumb = state["has_thumb"] == 0
        needs_preview = state["preview_msg_id"] is None or state["preview_ver"] < VIDEO_PREVIEW_SPEC_VERSION
        if not needs_thumb and not needs_preview:
            return False

        thumb_bytes, preview_webp_bytes = await asyncio.to_thread(
            VideoThumbnailGenerator.generate_with_preview, file_path
        )
        if not thumb_bytes and not preview_webp_bytes:
            return False

        old_preview_msg_id = state["preview_msg_id"]
        new_preview_msg_id = old_preview_msg_id
        new_preview_hash = state["preview_hash"]
        uploaded_new_preview = False
        if needs_preview and preview_webp_bytes and _is_client_connected(client) and shared_state is not None:
            from core_app.core import crypto_handler, utils
            from core_app.infrastructure.telegram import telegram_comms

            preview_hash = await asyncio.to_thread(crypto_handler.hash_bytes, preview_webp_bytes)
            upload_group_index, target_upload_group_id = utils.get_upload_target(
                shared_state, shared_state.group_id
            )
            if target_upload_group_id is not None:
                upload_info = await telegram_comms.upload_data_as_file(
                    client, target_upload_group_id, preview_webp_bytes, preview_hash
                )
                if upload_info:
                    raw_preview_msg_id = upload_info[0][1]
                    new_preview_msg_id = utils.encode_global_msg_id(upload_group_index, raw_preview_msg_id)
                    new_preview_hash = preview_hash
                    uploaded_new_preview = True
                    shared_state.current_group_msg_count += len(upload_info)
                    await telegram_comms.check_and_rotate_group_if_needed(shared_state)

        if thumb_bytes:
            await asyncio.to_thread(thumb_manager.save_thumbnails, {existing_file_id: thumb_bytes})
            if queue_repo is not None and callable(getattr(queue_repo, "add_task_thumbnail", None)):
                await asyncio.to_thread(
                    queue_repo.add_task_thumbnail,
                    main_task_id,
                    parent_id,
                    existing_file_id,
                    thumb_bytes,
                )

        mark_spec_ver = uploaded_new_preview or (
            needs_preview and not preview_webp_bytes and bool(thumb_bytes) and old_preview_msg_id is not None
        )

        def _update_row():
            # Only set has_thumb=1 when a static thumbnail was actually extracted and saved.
            thumb_clause = "has_thumb = 1, " if thumb_bytes else ""
            with main_db.batch_write():
                with main_db.transaction() as conn:
                    cur = conn.cursor()
                    params: tuple[Any, ...]
                    if mark_spec_ver:
                        sql = (
                            f"UPDATE files SET {thumb_clause}"
                            "preview_msg_id = COALESCE(?, preview_msg_id), "
                            "preview_hash = COALESCE(?, preview_hash), "
                            "preview_ver = ? WHERE id = ?"
                        )
                        params = (new_preview_msg_id, new_preview_hash, VIDEO_PREVIEW_SPEC_VERSION, existing_file_id)
                    else:
                        sql = (
                            f"UPDATE files SET {thumb_clause}"
                            "preview_msg_id = COALESCE(?, preview_msg_id), "
                            "preview_hash = COALESCE(?, preview_hash) WHERE id = ?"
                        )
                        params = (new_preview_msg_id, new_preview_hash, existing_file_id)
                    if hasattr(main_db, "_execute_write"):
                        main_db._execute_write(cur, sql, params, score=2)
                    else:
                        cur.execute(sql, params)

        await asyncio.to_thread(_update_row)
        if uploaded_new_preview and old_preview_msg_id is not None and int(old_preview_msg_id) != int(new_preview_msg_id):
            await _delete_replaced_preview_msg_best_effort(
                client, shared_state, main_db, old_preview_msg_id
            )
        return True
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.debug("Dedup video preview backfill skipped for %s: %s", existing_file_id, exc)
        return False


def read_legacy_folder_thumbs_package(db_bytes: bytes) -> dict[int, bytes]:
    """Decode a legacy in-memory SQLite thumbs.db package into {file_id: raw_bytes}."""
    if not isinstance(db_bytes, (bytes, bytearray, memoryview)) or len(db_bytes) == 0:
        return {}
    temp_conn: Optional[sqlite3.Connection] = None
    try:
        temp_conn = sqlite3.connect(":memory:")
        temp_conn.deserialize(bytes(db_bytes))
        rows = temp_conn.execute("SELECT file_id, thumb_data FROM thumbnails").fetchall()
        result: dict[int, bytes] = {}
        for fid, blob in rows:
            if blob is None:
                continue
            raw = bytes(blob)
            if raw:
                result[int(fid)] = raw
        return result
    except (sqlite3.DatabaseError, ValueError, TypeError, OverflowError) as exc:
        logger.debug("Invalid legacy folder thumbs package ignored: %s", exc)
        return {}
    finally:
        if temp_conn is not None:
            try:
                temp_conn.close()
            except sqlite3.Error:
                pass


def _rename_legacy_thumbs_db(legacy_db_path: str) -> None:
    """Rename legacy local_thumbs.db and its WAL/SHM sidecars to .migrated.<ts>."""
    timestamp = int(time.time())
    for suffix in ("", "-wal", "-shm"):
        src = f"{legacy_db_path}{suffix}"
        if not os.path.exists(src):
            continue
        dst = f"{legacy_db_path}.migrated.{timestamp}{suffix}"
        try:
            os.replace(src, dst)
        except OSError as exc:
            logger.warning("Failed to rename migrated legacy thumbnail DB %s: %s", src, exc)


def migrate_local_thumbs_db_to_preview_cache(legacy_db_path: str, preview_cache: Any) -> dict[str, int]:
    """One-time import of legacy local_thumbs.db rows into PreviewCacheManager.thumbnail_cache."""
    stats = {"migrated": 0, "skipped": 0}
    if not legacy_db_path or not os.path.isfile(legacy_db_path):
        return stats
    if os.path.exists(f"{legacy_db_path}.migrated") or glob.glob(f"{legacy_db_path}.migrated.*"):
        return stats
    if preview_cache is None:
        return stats

    uri_path = quote(os.path.abspath(legacy_db_path).replace("\\", "/"), safe="/:")
    src_conn: Optional[sqlite3.Connection] = None
    try:
        try:
            # Open normally in read-only mode first so uncheckpointed -wal pages are read.
            src_conn = sqlite3.connect(f"file:{uri_path}?mode=ro", uri=True)
            key_rows = src_conn.execute("SELECT file_id FROM local_thumbs").fetchall()
        except sqlite3.DatabaseError as first_exc:
            if src_conn is not None:
                try:
                    src_conn.close()
                except sqlite3.Error:
                    pass
                src_conn = None
            try:
                src_conn = sqlite3.connect(f"file:{uri_path}?mode=ro&immutable=1", uri=True)
                key_rows = src_conn.execute("SELECT file_id FROM local_thumbs").fetchall()
                logger.warning(
                    "Legacy local_thumbs.db required immutable salvage fallback (%s).", first_exc
                )
            except sqlite3.DatabaseError as exc:
                logger.warning("Legacy local_thumbs.db is unreadable (%s); quarantining empty source.", exc)
                key_rows = []
                stats["skipped"] += 1
        file_ids = []
        for row in key_rows:
            try:
                file_ids.append(int(row[0]))
            except (TypeError, ValueError):
                stats["skipped"] += 1

        pending_batch: dict[int, bytes] = {}

        def _flush_batch() -> None:
            if not pending_batch:
                return
            try:
                saved = int(preview_cache.put_thumbnails_batch(dict(pending_batch)) or 0)
                stats["migrated"] += saved
            except Exception as exc:
                logger.warning("Legacy thumbnail batch import failed (%d rows skipped): %s", len(pending_batch), exc)
                stats["skipped"] += len(pending_batch)
            pending_batch.clear()

        for fid in file_ids:
            try:
                row = src_conn.execute(
                    "SELECT thumb_data FROM local_thumbs WHERE file_id = ?", (fid,)
                ).fetchone() if src_conn is not None else None
            except sqlite3.DatabaseError:
                stats["skipped"] += 1
                continue
            if row is None or not row[0]:
                stats["skipped"] += 1
                continue
            pending_batch[fid] = bytes(row[0])
            if len(pending_batch) >= 200:
                _flush_batch()
        _flush_batch()
    finally:
        if src_conn is not None:
            try:
                src_conn.close()
            except sqlite3.Error:
                pass
        _rename_legacy_thumbs_db(legacy_db_path)
    return stats


def _count_pending_health_media_items(main_db: Any, queue_repo: Any = None) -> Dict[str, int]:
    """Count active legacy/missing thumbnail, video preview, and orphan task thumbnail rows."""
    counts = {
        "legacy_or_missing_thumbnails": 0,
        "missing_video_previews": 0,
        "pending_orphan_task_thumbnails": 0,
    }
    if queue_repo is not None:
        try:
            counts["pending_orphan_task_thumbnails"] = len(_load_pending_task_thumbnails(queue_repo))
        except Exception as exc:
            logger.debug("Pending orphan task thumbnail count skipped: %s", exc)
    try:
        with main_db.locked_connection() as conn:
            cur = conn.cursor()
            base_from = """
                FROM file_folder_map m
                JOIN files f ON m.file_id = f.id
                JOIN folders fd ON m.folder_id = fd.id
                WHERE f.size > 0
                  AND fd.name != 'Recycle Bin'
                  AND NOT EXISTS (
                      SELECT 1 FROM trash_metadata tm
                      WHERE tm.item_id = m.id AND tm.item_type = 'file'
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM trash_metadata tm
                      WHERE tm.item_id = m.folder_id AND tm.item_type = 'folder'
                  )
            """
            cur.execute(
                f"""
                SELECT COUNT(DISTINCT f.id) {base_from}
                  AND f.forward_key IS NULL
                  AND (
                      COALESCE(f.has_thumb, 0) = 0
                      OR (COALESCE(f.has_thumb, 0) = 1 AND f.thumb_pack_msg_id IS NULL)
                  )
                """
            )
            counts["legacy_or_missing_thumbnails"] = int(cur.fetchone()[0] or 0)
            sorted_video_exts = sorted(VIDEO_THUMBNAIL_EXTENSIONS)
            video_like = " OR ".join("LOWER(m.name) LIKE ?" for _ in sorted_video_exts)
            video_params = [f"%{ext}" for ext in sorted_video_exts]
            cur.execute(
                f"""
                SELECT COUNT(DISTINCT f.id) {base_from}
                  AND f.forward_key IS NULL
                  AND (f.preview_msg_id IS NULL OR COALESCE(f.preview_ver, 0) < 2)
                  AND ({video_like})
                """,
                video_params,
            )
            counts["missing_video_previews"] = int(cur.fetchone()[0] or 0)
    except sqlite3.Error as exc:
        logger.debug("Pending health media count skipped: %s", exc)
    return counts


async def _run_v230_health_handoff(
    service: Any,
    health_service: Any,
    shared_state: Any,
    main_db: Any,
) -> Dict[str, Any]:
    """Structural/version repairs only; hand thumbnail and video media work to health service."""
    repaired_dedup_links = await asyncio.to_thread(repair_cross_folder_dedup_thumb_links, main_db)

    thumb_manager = getattr(service, "thumb_manager", None)
    metadata_manager = getattr(service, "metadata_manager", None)
    pack_publisher = getattr(service, "pack_publisher", None)
    transfer_service = getattr(service, "_transfer_service", None)
    client = getattr(shared_state, "client", None) if shared_state is not None else None
    queue_repo = getattr(getattr(transfer_service, "controller", None), "queue_repo", None)
    refresh_cb = getattr(transfer_service, "_trigger_folder_refresh", None)
    pending_counts = await asyncio.to_thread(_count_pending_health_media_items, main_db, queue_repo)
    recovery_stats: Dict[str, int] = {
        "recovered_files": 0,
        "updated_folders": 0,
        "purged_stale": 0,
        "failed_folders": 0,
    }
    if queue_repo is not None and thumb_manager is not None and main_db is not None:
        try:
            recovery_stats = await recover_orphaned_task_thumbnails(
                queue_repo,
                main_db,
                thumb_manager,
                metadata_manager,
                client,
                shared_state,
                refresh_cb,
                pack_publisher=pack_publisher,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Orphaned task thumbnail recovery failed during health handoff: %s", exc)

    scheduler_error: Optional[str] = None
    try:
        health_service.schedule_post_login_pass()
    except Exception as exc:
        scheduler_error = str(exc)
        logger.warning("Health service post-login handoff scheduling failed: %s", exc)

    subblock_stats = {
        "scanned": 0,
        "upgraded": 0,
        "already_upgraded": 0,
        "skipped": 0,
        "failed": 0,
    }
    if not (getattr(service, "_closed", False) or getattr(service, "_is_closing", False)):
        from core_app.migrations.video_subblock_compat import backfill_legacy_video_subblocks

        subblock_attempted = getattr(service, "_v250_video_subblock_backfill_attempted", None)
        if not isinstance(subblock_attempted, set):
            subblock_attempted = set()
            try:
                service._v250_video_subblock_backfill_attempted = subblock_attempted
            except Exception:
                pass
        subblock_stats = await backfill_legacy_video_subblocks(
            service, attempted_file_ids=subblock_attempted
        )

    result: Dict[str, Any] = {
        "repaired_dedup_links": repaired_dedup_links,
        "recovered": recovery_stats,
        "backfilled": {"deferred_to_health": True, **pending_counts},
        "video_preview_backfill": {
            "deferred_to_health": True,
            "pending": pending_counts["missing_video_previews"],
        },
        "video_subblock_backfill": subblock_stats,
        "health_handoff": True,
    }
    if scheduler_error:
        result["health_handoff_error"] = scheduler_error
    return result


async def run_v230_post_login_compat_repairs(service: Any) -> Dict[str, Any]:
    """Run idempotent post-login compatibility repairs and hand media work to health service."""
    if service is None or getattr(service, "_closed", False) or getattr(service, "_is_closing", False):
        return {"skipped": True}

    shared_state = getattr(service, "_shared_state", None)
    main_db = getattr(service, "db_handler", None)
    health_service = getattr(service, "health_service", None)
    if health_service is not None:
        if shared_state is None or main_db is None:
            return {"skipped": True}
        return await _run_v230_health_handoff(service, health_service, shared_state, main_db)

    thumb_manager = getattr(service, "thumb_manager", None)
    metadata_manager = getattr(service, "metadata_manager", None)
    stream_buffer = getattr(service, "buffer", None)
    transfer_service = getattr(service, "_transfer_service", None)
    client = getattr(shared_state, "client", None) if shared_state is not None else None
    queue_repo = getattr(getattr(transfer_service, "controller", None), "queue_repo", None)

    if (
        shared_state is None
        or main_db is None
        or thumb_manager is None
        or metadata_manager is None
        or stream_buffer is None
        or not _is_client_connected(client)
    ):
        return {"skipped": True}

    refresh_cb = getattr(transfer_service, "_trigger_folder_refresh", None)
    attempted = getattr(service, "_v230_thumb_backfill_attempted", None)
    if not isinstance(attempted, set):
        attempted = set()
        try:
            service._v230_thumb_backfill_attempted = attempted
        except Exception:
            pass

    repaired_dedup_links = await asyncio.to_thread(repair_cross_folder_dedup_thumb_links, main_db)

    recovery_stats: Dict[str, int] = {}
    if queue_repo is not None:
        recovery_stats = await recover_orphaned_task_thumbnails(
            queue_repo,
            main_db,
            thumb_manager,
            metadata_manager,
            client,
            shared_state,
            refresh_callback=refresh_cb,
        )

    video_player = getattr(service, "video_player", None)
    video_preview_attempted = getattr(service, "_v240_video_preview_backfill_attempted", None)
    if not isinstance(video_preview_attempted, set):
        video_preview_attempted = set()
        try:
            service._v240_video_preview_backfill_attempted = video_preview_attempted
        except Exception:
            pass

    # Run Pass 2 (legacy video Animated WebP preview backfill) before Pass 1 so unrecoverable
    # legacy images in Pass 1 cannot starve video hover preview generation.
    if video_player is None:
        video_preview_stats = {"scanned": 0, "upgraded": 0, "failed": 0}
    else:
        video_preview_stats = await backfill_legacy_video_thumbs_and_previews(
            main_db,
            thumb_manager,
            metadata_manager,
            stream_buffer,
            video_player,
            shared_state,
            transfer_service=transfer_service,
            refresh_callback=refresh_cb,
            attempted_file_ids=video_preview_attempted,
            preview_cache=getattr(service, "preview_cache", None),
        )

    if getattr(service, "_closed", False):
        return {
            "repaired_dedup_links": repaired_dedup_links,
            "recovered": recovery_stats,
            "backfilled": {"scanned": 0, "backfilled": 0, "failed": 0},
            "video_preview_backfill": video_preview_stats,
            "video_subblock_backfill": {
                "scanned": 0,
                "upgraded": 0,
                "already_upgraded": 0,
                "skipped": 0,
                "failed": 0,
            },
        }

    backfill_stats = await backfill_missing_media_thumbnails(
        main_db,
        thumb_manager,
        metadata_manager,
        stream_buffer,
        shared_state,
        transfer_service=transfer_service,
        refresh_callback=refresh_cb,
        attempted_file_ids=attempted,
        video_player=video_player,
        defer_legacy_videos_to_preview_backfill=(video_player is not None),
    )

    if getattr(service, "_closed", False) or getattr(service, "_is_closing", False):
        subblock_stats = {
            "scanned": 0,
            "upgraded": 0,
            "already_upgraded": 0,
            "skipped": 0,
            "failed": 0,
        }
    else:
        from core_app.migrations.video_subblock_compat import backfill_legacy_video_subblocks

        subblock_attempted = getattr(service, "_v250_video_subblock_backfill_attempted", None)
        if not isinstance(subblock_attempted, set):
            subblock_attempted = set()
            try:
                service._v250_video_subblock_backfill_attempted = subblock_attempted
            except Exception:
                pass
        subblock_stats = await backfill_legacy_video_subblocks(
            service, attempted_file_ids=subblock_attempted
        )

    return {
        "repaired_dedup_links": repaired_dedup_links,
        "recovered": recovery_stats,
        "backfilled": backfill_stats,
        "video_preview_backfill": video_preview_stats,
        "video_subblock_backfill": subblock_stats,
    }


# --- Legacy local_thumbs.db Quarantine, Salvage & Compatibility Hooks ---


def is_sqlite_corruption_error(exc: BaseException) -> bool:
    """Return True when a sqlite3.DatabaseError indicates a corrupt or non-SQLite cache file."""
    if not isinstance(exc, sqlite3.DatabaseError):
        return False
    msg = str(exc).lower()
    return any(token in msg for token in ("malformed", "not a database", "corrupt"))


def load_legacy_folder_versions_best_effort(db_path: str) -> Dict[int, int]:
    """Read folder sync markers from legacy local_thumbs.db before it is renamed."""
    versions: Dict[int, int] = {}
    if not db_path or db_path == ":memory:" or not os.path.isfile(db_path):
        return versions
    src_conn: Optional[sqlite3.Connection] = None
    try:
        src_conn = sqlite3.connect(db_path, timeout=5)
        rows = src_conn.execute("SELECT folder_id, thumbs_db_msg_id FROM folder_thumbs_sync").fetchall()
        for fid, mid in rows:
            versions[int(fid)] = int(mid)
    except sqlite3.Error:
        pass
    finally:
        if src_conn is not None:
            try:
                src_conn.close()
            except sqlite3.Error:
                pass
    return versions


def sync_legacy_thumbnails_to_preview_cache(conn: Optional[sqlite3.Connection], preview_cache: Any) -> None:
    """Copy rows salvaged into legacy local_thumbs into the unified thumbnail cache."""
    if not conn or preview_cache is None:
        return
    try:
        rows = conn.execute("SELECT file_id, thumb_data FROM local_thumbs").fetchall()
        batch = {int(fid): bytes(blob) for fid, blob in rows if blob}
        if batch:
            preview_cache.put_thumbnails_batch(batch)
    except Exception as exc:
        logger.debug("Legacy thumbnail sync to preview cache skipped: %s", exc)


def quarantine_corrupt_legacy_thumbs_db(db_path: str) -> Optional[str]:
    """Quarantine corrupt legacy local_thumbs.db files and return the main backup path."""
    if not db_path or db_path == ":memory:":
        return None
    timestamp = int(time.time())
    main_backup_path: Optional[str] = None
    for suffix in ("", "-wal", "-shm"):
        src = f"{db_path}{suffix}"
        if not os.path.exists(src):
            continue
        dst = f"{db_path}.corrupt.{timestamp}{suffix}"
        try:
            os.replace(src, dst)
            logger.warning("Quarantined corrupt thumbnail cache file: %s -> %s", src, dst)
            if suffix == "":
                main_backup_path = dst
        except OSError as move_exc:
            logger.warning("Failed to quarantine %s (%s); removing instead.", src, move_exc)
            try:
                os.remove(src)
            except OSError as remove_exc:
                logger.error("Failed to remove corrupt thumbnail cache file %s: %s", src, remove_exc)
    return main_backup_path


def find_unrecovered_corrupt_legacy_thumbs_backup(db_path: str) -> Optional[str]:
    """Return the newest unrecovered '<db>.corrupt.<ts>' backup path in the cache directory, if any."""
    if not db_path or db_path == ":memory:":
        return None
    cache_dir = os.path.dirname(os.path.abspath(db_path))
    prefix = f"{os.path.basename(db_path)}.corrupt."
    if not os.path.isdir(cache_dir):
        return None
    candidates: list[tuple[float, str]] = []
    try:
        for entry in os.listdir(cache_dir):
            if not entry.startswith(prefix) or entry.endswith(("-wal", "-shm", ".recovered")):
                continue
            full_path = os.path.join(cache_dir, entry)
            if not os.path.isfile(full_path):
                continue
            try:
                mtime = os.path.getmtime(full_path)
            except OSError:
                mtime = 0.0
            candidates.append((mtime, full_path))
    except OSError as exc:
        logger.debug("Failed scanning for corrupt thumbnail backups in '%s': %s", cache_dir, exc)
        return None
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1]))
    return candidates[-1][1]


def salvage_from_corrupt_legacy_thumbs_db(
    conn: Optional[sqlite3.Connection], corrupt_db_path: str
) -> tuple[int, int]:
    """Salvage readable thumbnails and sync markers row-by-row from a quarantined legacy DB.

    Returns (salvaged_count, total_cached_bytes).
    """
    if not conn or not corrupt_db_path or not os.path.isfile(corrupt_db_path):
        return 0, 0
    salvaged = 0
    skipped = 0
    total_bytes = 0
    src_conn: Optional[sqlite3.Connection] = None
    try:
        src_conn = sqlite3.connect(f"file:{corrupt_db_path}?mode=ro&immutable=1", uri=True)
        try:
            file_ids = [int(row[0]) for row in src_conn.execute("SELECT file_id FROM local_thumbs").fetchall()]
        except sqlite3.DatabaseError as scan_exc:
            logger.warning("Cannot scan file_ids from corrupt thumbnail DB '%s': %s", corrupt_db_path, scan_exc)
            file_ids = []

        for fid in file_ids:
            try:
                row = src_conn.execute(
                    "SELECT thumb_data, last_accessed_at FROM local_thumbs WHERE file_id = ?",
                    (fid,),
                ).fetchone()
                if row is None or not row[0]:
                    continue
                conn.execute(
                    "INSERT OR IGNORE INTO local_thumbs (file_id, thumb_data, last_accessed_at) VALUES (?, ?, ?)",
                    (fid, row[0], row[1]),
                )
                salvaged += 1
            except sqlite3.DatabaseError:
                skipped += 1

        try:
            sync_rows = src_conn.execute("SELECT folder_id, thumbs_db_msg_id FROM folder_thumbs_sync").fetchall()
            if sync_rows:
                conn.executemany(
                    "INSERT OR IGNORE INTO folder_thumbs_sync (folder_id, thumbs_db_msg_id) VALUES (?, ?)",
                    [(int(r[0]), int(r[1])) for r in sync_rows],
                )
        except sqlite3.DatabaseError as sync_exc:
            logger.debug("Skipped folder_thumbs_sync salvage from '%s': %s", corrupt_db_path, sync_exc)

        total_bytes = int(
            conn.execute("SELECT COALESCE(SUM(LENGTH(thumb_data)), 0) FROM local_thumbs").fetchone()[0]
        )
        conn.commit()
        logger.info("Salvaged %d thumbnails (skipped %d corrupt rows) from '%s'.", salvaged, skipped, corrupt_db_path)
    except sqlite3.DatabaseError as open_exc:
        logger.warning("Failed opening corrupt thumbnail backup '%s' for salvage: %s", corrupt_db_path, open_exc)
    finally:
        if src_conn is not None:
            try:
                src_conn.close()
            except sqlite3.Error:
                pass

    recovered_path = f"{corrupt_db_path}.recovered"
    try:
        os.replace(corrupt_db_path, recovered_path)
    except OSError as rename_exc:
        logger.debug("Could not mark corrupt thumbnail backup as recovered (%s): %s", corrupt_db_path, rename_exc)
    return salvaged, total_bytes


def open_and_init_legacy_thumbs_db(db_path: str) -> tuple[sqlite3.Connection, int]:
    """Open legacy local_thumbs.db and ensure compatibility tables exist.

    Returns (connection, total_cached_bytes).
    """
    os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
    conn = sqlite3.connect(db_path, check_same_thread=False)
    try:
        conn.execute("PRAGMA auto_vacuum = INCREMENTAL")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=10000")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS local_thumbs (
                file_id INTEGER PRIMARY KEY,
                thumb_data BLOB,
                last_accessed_at REAL DEFAULT (julianday('now'))
            )
            """
        )
        cols = {row[1] for row in conn.execute("PRAGMA table_info(local_thumbs)").fetchall()}
        if "last_accessed_at" not in cols:
            conn.execute("ALTER TABLE local_thumbs ADD COLUMN last_accessed_at REAL")
            conn.execute("UPDATE local_thumbs SET last_accessed_at = julianday('now') WHERE last_accessed_at IS NULL")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_local_thumbs_last_accessed ON local_thumbs(last_accessed_at)")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS folder_thumbs_sync (
                folder_id INTEGER PRIMARY KEY,
                thumbs_db_msg_id INTEGER NOT NULL
            )
            """
        )
        total_bytes = int(
            conn.execute("SELECT COALESCE(SUM(LENGTH(thumb_data)), 0) FROM local_thumbs").fetchone()[0]
        )
        conn.commit()
        return conn, total_bytes
    except BaseException:
        try:
            conn.close()
        except sqlite3.Error:
            pass
        raise


def build_legacy_thumbs_package_bytes(raw_thumbs: Dict[int, bytes]) -> Optional[bytes]:
    """Serialize thumbnail bytes into a legacy SQLite thumbs.db package."""
    temp_conn: Optional[sqlite3.Connection] = None
    try:
        temp_conn = sqlite3.connect(":memory:")
        temp_conn.execute(
            """
            CREATE TABLE thumbnails (
                file_id INTEGER PRIMARY KEY,
                thumb_data BLOB
            )
            """
        )
        rows = [(int(fid), sqlite3.Binary(blob)) for fid, blob in raw_thumbs.items() if blob]
        temp_conn.executemany("INSERT INTO thumbnails (file_id, thumb_data) VALUES (?, ?)", rows)
        temp_conn.commit()
        return temp_conn.serialize()
    except Exception as exc:
        logger.error("Failed to build legacy thumbs package bytes: %s", exc)
        return None
    finally:
        if temp_conn is not None:
            try:
                temp_conn.close()
            except sqlite3.Error:
                pass
