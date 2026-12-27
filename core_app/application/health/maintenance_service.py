"""Tiered derived-data and local-DB health maintenance coordinator."""

import asyncio
import heapq
import itertools
import json
import logging
import os
import time
from typing import Any, Mapping, Optional, Sequence

from core_app.application.health import (
    local_db_repair,
    media_repair_executor,
    pack_gc_executor,
)
from core_app.application.health.client_lease import HealthClientLeaseManager
from core_app.application.health.state_store import HealthStateStore
from core_app.core import utils
from core_app.core.logger_config import get_health_logger
from core_app.infrastructure.database.main_db.database import FOLDER_TYPE_SHARED_ROOT
from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository
from core_app.migrations import IMAGE_THUMBNAIL_EXTENSIONS, VIDEO_THUMBNAIL_EXTENSIONS

logger = logging.getLogger(__name__)

_PRIORITY_REACTIVE = 0
_PRIORITY_PACK_GC_EMPTY = 1
_PRIORITY_L1_LOCAL_DB = 2
_PRIORITY_L2_CURRENT_FOLDER = 3
_PRIORITY_L2_SCHEDULED = 4

_ACTIVE_FILES_CTE = """
WITH RECURSIVE
trashed_folders(id) AS (
    SELECT id FROM folders WHERE parent_id IS NULL AND name = 'Recycle Bin'
    UNION
    SELECT item_id FROM trash_metadata WHERE item_type = 'folder'
    UNION
    SELECT fd.id FROM folders fd JOIN trashed_folders tf ON fd.parent_id = tf.id
),
shared_folders(id) AS (
    SELECT id FROM folders WHERE folder_type = ?
    UNION ALL
    SELECT fd.id FROM folders fd JOIN shared_folders sf ON fd.parent_id = sf.id
)
"""

_ACTIVE_FILES_FILTER = """
m.folder_id NOT IN (SELECT id FROM trashed_folders)
AND m.folder_id NOT IN (SELECT id FROM shared_folders)
AND NOT EXISTS (
    SELECT 1 FROM trash_metadata tm WHERE tm.item_type = 'file' AND tm.item_id = m.id
)
AND NOT EXISTS (
    SELECT 1 FROM trash_metadata tm WHERE tm.item_type = 'folder' AND tm.item_id = m.folder_id
)
"""


def _is_client_connected(client: Any) -> bool:
    if client is None:
        return False
    checker = getattr(client, "is_connected", None)
    if callable(checker):
        try:
            return bool(checker())
        except Exception:
            return False
    return True


class HealthMaintenanceService:
    """Schedules local DB checks, Pack GC, legacy migrations, and reactive media repairs."""

    L1_INTERVAL_SEC = 1800.0
    L2_INTERVAL_SEC = 1800.0
    L2_SCAN_LIMIT = 500
    L2_REPAIR_IMAGE_LIMIT = 50
    L2_REPAIR_VIDEO_LIMIT = 10
    L2_PACK_COMPACT_LIMIT = 2
    REACTIVE_REPAIR_TIMEOUT_SEC = 60.0

    def __init__(
        self,
        shared_state: Any,
        main_db: Any,
        preview_cache: Any,
        transfer_db: Any,
        tg_history_cache: Any,
        pack_publisher: Any,
        metadata_manager: Any,
        stream_buffer: Any,
        video_player: Any,
        *,
        lease_manager: Optional[HealthClientLeaseManager] = None,
        state_store: Optional[HealthStateStore] = None,
    ):
        self.shared_state = shared_state
        self.main_db = main_db
        self.preview_cache = preview_cache
        self.transfer_db = transfer_db
        self.tg_history_cache = tg_history_cache
        self.pack_publisher = pack_publisher
        self.metadata_manager = metadata_manager
        self.stream_buffer = stream_buffer
        self.video_player = video_player
        self.lease_manager = lease_manager or HealthClientLeaseManager(shared_state)
        self.state_store = state_store or HealthStateStore()
        self._health_logger = get_health_logger()

        self._priority_folder_id: Optional[int] = None
        self._pending_priority_folder_id: Optional[int] = None
        self._pending_jobs: set[str] = set()
        self._queue: list[tuple[int, int, str, Any, Optional[asyncio.Future]]] = []
        self._seq = itertools.count()
        self._wakeup = asyncio.Event()
        self._coordinator_task: Optional[asyncio.Task] = None
        self._timer_task: Optional[asyncio.Task] = None
        self._state_save_task: Optional[asyncio.Task] = None
        self._state_dirty: bool = False
        self._inflight_reactive: dict[tuple[str, str], asyncio.Future] = {}
        self._stopping = False
        self._running = False

    def _log_event(self, level: int, event: str, **fields: Any) -> None:
        try:
            self._health_logger.log(level, json.dumps({"event": event, **fields}, ensure_ascii=False, default=str))
        except Exception:
            pass

    def _enqueue(
        self,
        priority: int,
        job_type: str,
        payload: Any = None,
        future: Optional[asyncio.Future] = None,
    ) -> None:
        if future is None:
            if job_type == "l2_folder":
                self._pending_priority_folder_id = int(payload) if payload is not None else None
                if job_type in self._pending_jobs:
                    # Coalesce rapid folder switches to scan only the latest priority folder.
                    return
                self._pending_jobs.add(job_type)
            elif job_type in ("l1_local_dbs", "pack_gc", "l2_media_slice"):
                if job_type in self._pending_jobs:
                    return
                self._pending_jobs.add(job_type)
        heapq.heappush(self._queue, (priority, next(self._seq), job_type, payload, future))
        self._wakeup.set()

    def _schedule_state_save(self, delay_sec: float = 2.0) -> None:
        """Debounce async checkpoint persistence so save_atomic never blocks the event loop."""
        self._state_dirty = True
        if self._stopping:
            return
        if self._state_save_task is not None and not self._state_save_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._state_save_task = loop.create_task(self._debounced_save_state(delay_sec))

    async def _debounced_save_state(self, delay_sec: float) -> None:
        try:
            await asyncio.sleep(max(0.0, float(delay_sec)))
            if self._state_dirty:
                self._state_dirty = False
                await asyncio.to_thread(self.state_store.save_atomic)
        except asyncio.CancelledError:
            return
        except Exception as exc:
            logger.debug("Debounced health state save failed: %s", exc)

    def start(self) -> None:
        """Start the coordinator loop and periodic wakeup timer on the active event loop."""
        if self._running:
            return
        self._stopping = False
        self._running = True
        self._health_logger = get_health_logger()
        loop = getattr(self.shared_state, "loop", None)
        if loop is None:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None
        if loop is not None:
            self._coordinator_task = loop.create_task(self._coordinator_loop())
            self._timer_task = loop.create_task(self._periodic_timer_loop())
        self._enqueue(_PRIORITY_L1_LOCAL_DB, "l1_local_dbs")

    async def stop(self) -> None:
        """Stop loops, flush buffered packs, save checkpoint state, and unblock waiting callers."""
        if not self._running and self._stopping:
            return
        self._stopping = True
        self._running = False
        self._wakeup.set()

        for task_attr in ("_timer_task", "_coordinator_task", "_state_save_task"):
            task = getattr(self, task_attr, None)
            setattr(self, task_attr, None)
            if task is not None and task is not asyncio.current_task() and not task.done():
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass

        # Resolve any reactive futures still waiting in the queue or inflight map.
        shutdown_result = {"success": False, "error": "shutting_down"}
        for _, _, _, _, fut in self._queue:
            if fut is not None and not fut.done():
                fut.set_result(dict(shutdown_result))
        self._queue.clear()
        self._pending_jobs.clear()
        self._pending_priority_folder_id = None
        for fut in list(self._inflight_reactive.values()):
            if not fut.done():
                fut.set_result(dict(shutdown_result))
        self._inflight_reactive.clear()

        if self.pack_publisher is not None:
            try:
                if callable(getattr(self.pack_publisher, "flush_buffer", None)):
                    await self.pack_publisher.flush_buffer(retry_delay_sec=0.0, sync_cloud_db=True)
            except Exception as exc:
                self._log_event(logging.WARNING, "pack_buffer_flush_failed_on_stop", error=str(exc))
            if callable(getattr(self.pack_publisher, "stop", None)):
                self.pack_publisher.stop()

        try:
            self._state_dirty = False
            await asyncio.to_thread(self.state_store.save_atomic)
        except Exception as exc:
            logger.debug("Failed saving health state during stop: %s", exc)
        self.lease_manager.release_all()

    def set_priority_folder(self, folder_id: Optional[int]) -> None:
        """Prioritize health repair for the folder currently being browsed by the user."""
        if folder_id is None:
            self._priority_folder_id = None
            return
        resolved = int(folder_id)
        if resolved != self._priority_folder_id:
            self._priority_folder_id = resolved
            if self._running and not self._stopping:
                self._enqueue(_PRIORITY_L2_CURRENT_FOLDER, "l2_folder", resolved)

    def schedule_post_login_pass(self) -> None:
        """Enqueue post-login local DB check, Pack GC, and L2 maintenance slice."""
        self._enqueue(_PRIORITY_L1_LOCAL_DB, "l1_local_dbs")
        self._enqueue(_PRIORITY_PACK_GC_EMPTY, "pack_gc")
        self._enqueue(_PRIORITY_L2_SCHEDULED, "l2_media_slice")

    def notify_packs_mutated(self, pack_msg_ids: Sequence[int]) -> None:
        """Immediately queue mutated thumbnail packs for empty-delete / >50% compaction checks."""
        ids = [int(mid) for mid in (pack_msg_ids or []) if int(mid) > 0]
        if not ids:
            return
        self.state_store.enqueue_pack_gc(ids)
        self._schedule_state_save(delay_sec=2.0)
        if self._running and not self._stopping:
            self._enqueue(_PRIORITY_PACK_GC_EMPTY, "pack_gc")

    async def request_reactive_repair(
        self,
        kind: str,
        target_id: Any,
        *,
        reason: str = "",
        timeout: float = REACTIVE_REPAIR_TIMEOUT_SEC,
    ) -> dict[str, Any]:
        """Enqueue a high-priority single-flight repair and wait for completion (bounded)."""
        if self._stopping:
            return {"success": False, "error": "shutting_down"}
        key = (str(kind), str(target_id))
        existing = self._inflight_reactive.get(key)
        if existing is not None and not existing.done():
            try:
                return await asyncio.wait_for(asyncio.shield(existing), timeout=timeout)
            except asyncio.TimeoutError:
                return {"success": False, "error": "timeout"}

        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        self._inflight_reactive[key] = fut

        # When running outside start() (e.g. direct unit calls), run inline under single-flight.
        if not self._running:
            try:
                result = await self._execute_reactive_repair(str(kind), target_id, reason)
                if not fut.done():
                    fut.set_result(result)
            except Exception as exc:
                result = {"success": False, "error": str(exc)}
                if not fut.done():
                    fut.set_result(result)
            finally:
                if self._inflight_reactive.get(key) is fut:
                    self._inflight_reactive.pop(key, None)
            return result

        self._enqueue(_PRIORITY_REACTIVE, "reactive", (str(kind), target_id, reason), fut)
        try:
            return await asyncio.wait_for(asyncio.shield(fut), timeout=timeout)
        except asyncio.TimeoutError:
            return {"success": False, "error": "timeout"}

    async def _periodic_timer_loop(self) -> None:
        """Wake periodically to enqueue L1 and L2 maintenance slices when due."""
        while self._running and not self._stopping:
            try:
                await asyncio.sleep(min(self.L1_INTERVAL_SEC, self.L2_INTERVAL_SEC))
                if not self._running or self._stopping:
                    break
                now = time.time()
                if now - self.state_store.get_last_run_at("l1_local_dbs") >= self.L1_INTERVAL_SEC:
                    self._enqueue(_PRIORITY_L1_LOCAL_DB, "l1_local_dbs")
                if now - self.state_store.get_last_run_at("l1_pack_gc") >= self.L1_INTERVAL_SEC:
                    self._enqueue(_PRIORITY_PACK_GC_EMPTY, "pack_gc")
                if now - self.state_store.get_last_run_at("l2_media_scan") >= self.L2_INTERVAL_SEC:
                    self._enqueue(_PRIORITY_L2_SCHEDULED, "l2_media_slice")
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.debug("Health periodic timer error: %s", exc)

    async def _coordinator_loop(self) -> None:
        """Process queued maintenance tasks strictly in priority order."""
        while self._running and not self._stopping:
            if not self._queue:
                self._wakeup.clear()
                try:
                    await self._wakeup.wait()
                except asyncio.CancelledError:
                    break
                continue
            _, _, job_type, payload, fut = heapq.heappop(self._queue)
            if fut is None:
                self._pending_jobs.discard(job_type)
            try:
                await self._dispatch_job(job_type, payload, fut)
            except asyncio.CancelledError:
                if fut is not None and not fut.done():
                    fut.set_result({"success": False, "error": "shutting_down"})
                break
            except Exception as exc:
                logger.warning("Health maintenance job %s failed: %s", job_type, exc)
                self._log_event(logging.ERROR, "health_job_failed", job=job_type, error=str(exc))
                if fut is not None and not fut.done():
                    fut.set_result({"success": False, "error": str(exc)})
            finally:
                self._schedule_state_save(delay_sec=2.0)

    async def _dispatch_job(self, job_type: str, payload: Any, fut: Optional[asyncio.Future]) -> None:
        if job_type == "reactive":
            kind, target_id, reason = payload
            key = (kind, str(target_id))
            try:
                result = await self._execute_reactive_repair(kind, target_id, reason)
                if fut is not None and not fut.done():
                    fut.set_result(result)
            finally:
                if self._inflight_reactive.get(key) is fut:
                    self._inflight_reactive.pop(key, None)
            return
        if job_type == "l1_local_dbs":
            await local_db_repair.check_and_repair_local_dbs(
                self.preview_cache, self.transfer_db, self.tg_history_cache, self._health_logger
            )
            await local_db_repair.prune_orphan_health_issues(
                self.main_db, self.state_store, self._health_logger
            )
            self.state_store.set_last_run_at("l1_local_dbs", time.time())
            return
        if job_type == "pack_gc":
            await self._run_pack_gc()
            self.state_store.set_last_run_at("l1_pack_gc", time.time())
            return
        if job_type == "l2_folder":
            target_folder = self._pending_priority_folder_id
            self._pending_priority_folder_id = None
            if target_folder is None and payload is not None:
                target_folder = int(payload)
            if target_folder is not None:
                await self._run_l2_media_slice(folder_id=target_folder)
            return
        if job_type == "l2_media_slice":
            await self._run_l2_media_slice(folder_id=None)
            self.state_store.set_last_run_at("l2_media_scan", time.time())

    async def _ensure_connected_for_remote(self) -> bool:
        """Return True when Telegram client is connected (reconnecting if needed)."""
        client = getattr(self.shared_state, "client", None)
        if _is_client_connected(client):
            return True
        reconnected = await utils.ensure_client_connected(self.shared_state)
        return _is_client_connected(reconnected)

    async def _run_pack_gc(self) -> dict[str, int]:
        """Process queued pack mutations, deferred deletes, and scheduled dead-space sweeps."""
        has_deferred_deletes = bool(self.state_store.get_pending_deferred_msg_deletes())
        pending = self.state_store.pop_pending_packs(limit=50)
        if not pending:
            file_repo = FileRepository(self.main_db)
            all_packs = await asyncio.to_thread(file_repo.compute_pack_liveness, None)
            pending = [
                int(p["msg_id"])
                for p in all_packs
                if int(p["live_entries"]) == 0 or float(p["dead_ratio"]) > 0.50
            ]
        if not pending and not has_deferred_deletes:
            return {"deleted_empty": 0, "compacted": 0, "skipped": 0, "failed": 0}
        if not await self._ensure_connected_for_remote():
            if pending:
                self.state_store.enqueue_pack_gc(pending)
            return {"deleted_empty": 0, "compacted": 0, "skipped": 0, "failed": len(pending)}

        deferred_pack_ids: list[int] = []
        lease_workers = 2 if len(pending) >= 2 else 1
        async with self.lease_manager.acquire_repair_lease(need_main_account=True, max_workers=lease_workers) as clients:
            if has_deferred_deletes:
                await pack_gc_executor.flush_pending_deferred_msg_deletes(
                    self.shared_state, clients, self.state_store, self._health_logger
                )
            if not pending:
                return {"deleted_empty": 0, "compacted": 0, "skipped": 0, "failed": 0}
            result = await pack_gc_executor.compact_or_delete_packs(
                self.main_db,
                self.preview_cache,
                self.pack_publisher,
                self.shared_state,
                clients,
                pending,
                self._health_logger,
                max_compactions=self.L2_PACK_COMPACT_LIMIT,
                deferred_pack_ids=deferred_pack_ids,
            )
        if deferred_pack_ids:
            # Re-queue overflow/failed packs so they are retried instead of dropped until next sweep.
            self.state_store.enqueue_pack_gc(deferred_pack_ids)
            if (
                self._running
                and not self._stopping
                and (result.get("compacted", 0) > 0 or result.get("deleted_empty", 0) > 0)
            ):
                self._enqueue(_PRIORITY_PACK_GC_EMPTY, "pack_gc")
        return result

    @staticmethod
    def _build_ext_like_clause(extensions: Sequence[str] | frozenset[str] | set[str]) -> tuple[str, list[str]]:
        """Build a parameterized SQL suffix predicate for case-insensitive extension matching."""
        sorted_exts = sorted(str(ext).lower() for ext in extensions if ext)
        if not sorted_exts:
            return "", []
        clauses = " OR ".join("LOWER(m.name) LIKE ?" for _ in sorted_exts)
        params = [f"%{ext}" for ext in sorted_exts]
        return f"AND ({clauses})", params

    def _query_l2_candidates(
        self,
        category: str,
        cursor_file_id: int,
        limit: int,
        *,
        folder_id: Optional[int] = None,
    ) -> list[dict[str, Any]]:
        """Query only unverified/non-compliant active files (excluding Shared Zone and Trash)."""
        folder_clause = "AND m.folder_id = ?" if folder_id is not None else "AND f.id > ?"
        folder_param = int(folder_id) if folder_id is not None else int(cursor_file_id)
        ext_clause = ""
        ext_params: list[str] = []
        if category == "legacy_thumb":
            condition = "COALESCE(f.has_thumb, 0) = 1 AND f.thumb_pack_msg_id IS NULL"
        elif category == "missing_thumb":
            condition = "COALESCE(f.has_thumb, 0) = 0 AND f.thumb_pack_msg_id IS NULL"
            ext_clause, ext_params = self._build_ext_like_clause(
                IMAGE_THUMBNAIL_EXTENSIONS | VIDEO_THUMBNAIL_EXTENSIONS | {".pdf"}
            )
        else:
            condition = "f.forward_key IS NULL AND (f.preview_msg_id IS NULL OR COALESCE(f.preview_ver, 0) < 2)"
            ext_clause, ext_params = self._build_ext_like_clause(VIDEO_THUMBNAIL_EXTENSIONS)

        sql = f"""
        {_ACTIVE_FILES_CTE}
        SELECT f.id AS file_id, m.id AS map_id, m.folder_id, m.name, f.size, f.hash,
               f.forward_key, f.thumb_src_folder_id, f.thumb_pack_msg_id,
               f.preview_msg_id, f.preview_ver, COALESCE(f.has_thumb, 0) AS has_thumb
        FROM files f
        JOIN file_folder_map m ON m.file_id = f.id
        WHERE f.size > 0
          AND {condition}
          {ext_clause}
          AND {_ACTIVE_FILES_FILTER}
          {folder_clause}
        GROUP BY f.id
        ORDER BY f.id ASC
        LIMIT ?
        """
        params: list[Any] = [FOLDER_TYPE_SHARED_ROOT, *ext_params, folder_param, int(limit)]
        with self.main_db.locked_connection() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [dict(row) for row in rows]

    def _query_l2_candidates_by_hashes(
        self,
        category: str,
        hashes: set[str],
        limit: int,
    ) -> list[dict[str, Any]]:
        """Query specific active files matching due retry_backoff hashes below the watermark."""
        clean_hashes = sorted(h for h in hashes if h)[: max(0, int(limit))]
        if not clean_hashes:
            return []
        if category == "missing_thumb":
            condition = "COALESCE(f.has_thumb, 0) = 0 AND f.thumb_pack_msg_id IS NULL"
            ext_clause, ext_params = self._build_ext_like_clause(
                IMAGE_THUMBNAIL_EXTENSIONS | VIDEO_THUMBNAIL_EXTENSIONS | {".pdf"}
            )
        else:
            condition = "f.forward_key IS NULL AND (f.preview_msg_id IS NULL OR COALESCE(f.preview_ver, 0) < 2)"
            ext_clause, ext_params = self._build_ext_like_clause(VIDEO_THUMBNAIL_EXTENSIONS)

        results: list[dict[str, Any]] = []
        with self.main_db.locked_connection() as conn:
            for i in range(0, len(clean_hashes), 900):
                batch = clean_hashes[i:i + 900]
                placeholders = ",".join("?" for _ in batch)
                sql = f"""
                {_ACTIVE_FILES_CTE}
                SELECT f.id AS file_id, m.id AS map_id, m.folder_id, m.name, f.size, f.hash,
                       f.forward_key, f.thumb_src_folder_id, f.thumb_pack_msg_id,
                       f.preview_msg_id, f.preview_ver, COALESCE(f.has_thumb, 0) AS has_thumb
                FROM files f
                JOIN file_folder_map m ON m.file_id = f.id
                WHERE f.size > 0
                  AND {condition}
                  {ext_clause}
                  AND f.hash IN ({placeholders})
                  AND {_ACTIVE_FILES_FILTER}
                GROUP BY f.id
                ORDER BY f.id ASC
                """
                rows = conn.execute(sql, [FOLDER_TYPE_SHARED_ROOT, *ext_params, *batch]).fetchall()
                results.extend(dict(row) for row in rows)
                if len(results) >= limit:
                    break
        return results[:limit]

    @staticmethod
    def _filter_unskipped_rows(
        rows: Sequence[dict[str, Any]], state_store: HealthStateStore, kind: str, now: float
    ) -> list[dict[str, Any]]:
        """Filter out non_media, quarantined, and active backoff items before slice capping."""
        return [
            row
            for row in rows
            if not state_store.is_item_skipped(kind, row.get("hash") or "", now)
        ]

    def _query_single_file_row(self, content_id: int) -> Optional[dict[str, Any]]:
        """Load one active file row by content_id for reactive repair."""
        sql = f"""
        {_ACTIVE_FILES_CTE}
        SELECT f.id AS file_id, m.id AS map_id, m.folder_id, m.name, f.size, f.hash,
               f.forward_key, f.thumb_src_folder_id, f.thumb_pack_msg_id,
               f.preview_msg_id, f.preview_ver, COALESCE(f.has_thumb, 0) AS has_thumb
        FROM files f
        JOIN file_folder_map m ON m.file_id = f.id
        WHERE f.id = ? AND {_ACTIVE_FILES_FILTER}
        LIMIT 1
        """
        with self.main_db.locked_connection() as conn:
            row = conn.execute(sql, (FOLDER_TYPE_SHARED_ROOT, int(content_id))).fetchone()
        return dict(row) if row else None

    async def _run_l2_media_slice(self, *, folder_id: Optional[int]) -> None:
        """Execute one bounded L2 slice across legacy upgrades, missing thumbs, and video previews."""
        if not await self._ensure_connected_for_remote():
            return

        now = time.time()
        async with self.lease_manager.acquire_repair_lease(need_main_account=True, max_workers=2) as clients:
            # 1. Legacy folder thumbs.db -> WebP immutable pack migration
            legacy_cursor = 0 if folder_id is not None else self.state_store.get_cursor("legacy_thumb_file_id")
            legacy_scan = await asyncio.to_thread(
                self._query_l2_candidates,
                "legacy_thumb",
                legacy_cursor,
                self.L2_SCAN_LIMIT,
                folder_id=folder_id,
            )
            legacy_rows = self._filter_unskipped_rows(legacy_scan, self.state_store, "thumbnail", now)[
                : self.L2_REPAIR_IMAGE_LIMIT
            ]
            if legacy_rows:
                fallback_regen_rows: list[Mapping[str, Any]] = []
                await media_repair_executor.migrate_legacy_folder_thumbs_batch(
                    self.main_db,
                    self.preview_cache,
                    self.pack_publisher,
                    self.shared_state,
                    clients,
                    legacy_rows,
                    self.state_store,
                    self._health_logger,
                    fallback_rows=fallback_regen_rows,
                )
                if fallback_regen_rows:
                    await media_repair_executor.repair_missing_thumbnails_batch(
                        self.main_db,
                        self.preview_cache,
                        self.pack_publisher,
                        self.stream_buffer,
                        self.video_player,
                        self.shared_state,
                        clients,
                        fallback_regen_rows,
                        self.state_store,
                        self._health_logger,
                    )
                if folder_id is None:
                    self.state_store.set_cursor("legacy_thumb_file_id", int(legacy_rows[-1]["file_id"]))
            elif folder_id is None and legacy_scan:
                self.state_store.set_cursor("legacy_thumb_file_id", int(legacy_scan[-1]["file_id"]))
            elif folder_id is None and legacy_cursor > 0:
                self.state_store.set_cursor("legacy_thumb_file_id", 0)

            # 2. Missing static thumbnails (skip videos awaiting Step 3 preview capture to avoid double streaming)
            missing_watermark = 0 if folder_id is not None else self.state_store.get_watermark("thumbnail_file_id")
            missing_cursor = 0 if folder_id is not None else self.state_store.get_cursor("missing_thumb_file_id")
            missing_start = missing_cursor if missing_cursor > 0 else missing_watermark
            missing_scan = await asyncio.to_thread(
                self._query_l2_candidates,
                "missing_thumb",
                missing_start,
                self.L2_SCAN_LIMIT,
                folder_id=folder_id,
            )
            missing_candidates = self._filter_unskipped_rows(missing_scan, self.state_store, "thumbnail", now)
            if folder_id is None:
                due_thumb_hashes = self.state_store.get_due_retry_hashes("thumbnail", now)
                if due_thumb_hashes:
                    due_rows = await asyncio.to_thread(
                        self._query_l2_candidates_by_hashes,
                        "missing_thumb",
                        due_thumb_hashes,
                        self.L2_REPAIR_IMAGE_LIMIT,
                    )
                    seen_missing = {int(r["file_id"]) for r in missing_candidates}
                    for row in due_rows:
                        if int(row["file_id"]) not in seen_missing:
                            missing_candidates.append(row)
                            seen_missing.add(int(row["file_id"]))

            def _handled_by_video_preview_step(row: Mapping[str, Any]) -> bool:
                if self.video_player is None or row.get("forward_key"):
                    return False
                ext = os.path.splitext(str(row.get("name") or ""))[1].lower()
                if ext not in VIDEO_THUMBNAIL_EXTENSIONS:
                    return False
                return row.get("preview_msg_id") is None or int(row.get("preview_ver") or 0) < 2

            missing_rows = [
                row for row in missing_candidates if not _handled_by_video_preview_step(row)
            ][: self.L2_REPAIR_IMAGE_LIMIT]
            if missing_rows:
                await media_repair_executor.repair_missing_thumbnails_batch(
                    self.main_db,
                    self.preview_cache,
                    self.pack_publisher,
                    self.stream_buffer,
                    self.video_player,
                    self.shared_state,
                    clients,
                    missing_rows,
                    self.state_store,
                    self._health_logger,
                )
                if folder_id is None and missing_scan:
                    self.state_store.set_cursor("missing_thumb_file_id", int(missing_scan[-1]["file_id"]))
            elif folder_id is None and missing_scan:
                self.state_store.set_cursor("missing_thumb_file_id", int(missing_scan[-1]["file_id"]))
            elif folder_id is None and missing_cursor > 0:
                self.state_store.set_cursor("missing_thumb_file_id", 0)
                self.state_store.set_watermark(
                    "thumbnail_file_id",
                    max(missing_watermark, missing_cursor),
                )

            # 3. Missing or legacy (< v2) video Animated WebP previews (single stream also publishes cover)
            video_watermark = 0 if folder_id is not None else self.state_store.get_watermark("video_preview_file_id")
            video_cursor = 0 if folder_id is not None else self.state_store.get_cursor("video_preview_file_id")
            video_start = video_cursor if video_cursor > 0 else video_watermark
            video_scan = await asyncio.to_thread(
                self._query_l2_candidates,
                "video_preview",
                video_start,
                self.L2_SCAN_LIMIT,
                folder_id=folder_id,
            )
            video_candidates = self._filter_unskipped_rows(video_scan, self.state_store, "video_preview", now)
            if folder_id is None:
                due_video_hashes = self.state_store.get_due_retry_hashes("video_preview", now)
                if due_video_hashes:
                    due_vrows = await asyncio.to_thread(
                        self._query_l2_candidates_by_hashes,
                        "video_preview",
                        due_video_hashes,
                        self.L2_REPAIR_VIDEO_LIMIT,
                    )
                    seen_video = {int(r["file_id"]) for r in video_candidates}
                    for row in due_vrows:
                        if int(row["file_id"]) not in seen_video:
                            video_candidates.append(row)
                            seen_video.add(int(row["file_id"]))

            video_rows = video_candidates[: self.L2_REPAIR_VIDEO_LIMIT]
            if video_rows:
                await media_repair_executor.repair_video_previews_batch(
                    self.main_db,
                    self.preview_cache,
                    self.pack_publisher,
                    self.stream_buffer,
                    self.video_player,
                    self.shared_state,
                    clients,
                    video_rows,
                    self.state_store,
                    self._health_logger,
                )
                if folder_id is None and video_scan:
                    self.state_store.set_cursor("video_preview_file_id", int(video_scan[-1]["file_id"]))
            elif folder_id is None and video_scan:
                self.state_store.set_cursor("video_preview_file_id", int(video_scan[-1]["file_id"]))
            elif folder_id is None and video_cursor > 0:
                self.state_store.set_cursor("video_preview_file_id", 0)
                self.state_store.set_watermark(
                    "video_preview_file_id",
                    max(video_watermark, video_cursor),
                )

    async def _execute_reactive_repair(self, kind: str, target_id: Any, reason: str) -> dict[str, Any]:
        """Run one immediate reactive repair (local DBs run offline; media acquires lease)."""
        self._log_event(logging.INFO, "reactive_repair_start", kind=kind, target=str(target_id), reason=reason)
        if kind in ("transfer_db", "preview_cache_db", "tg_history_db"):
            db_res = await local_db_repair.check_and_repair_local_dbs(
                self.preview_cache if kind == "preview_cache_db" else None,
                self.transfer_db if kind == "transfer_db" else None,
                self.tg_history_cache if kind == "tg_history_db" else None,
                self._health_logger,
            )
            entry = db_res.get(kind, {})
            return {"success": bool(entry.get("ok") or entry.get("repaired")), "detail": entry}

        if not await self._ensure_connected_for_remote():
            return {"success": False, "error": "client_disconnected"}

        lease_workers = 2 if kind == "thumb_pack" else 1
        async with self.lease_manager.acquire_repair_lease(need_main_account=True, max_workers=lease_workers) as clients:
            if kind == "thumb_pack":
                pack_id = int(target_id)
                affected_rows = await asyncio.to_thread(self._query_files_in_pack, pack_id)
                if not affected_rows:
                    return {"success": True, "repaired": 0}
                stats = await media_repair_executor.repair_missing_thumbnails_batch(
                    self.main_db,
                    self.preview_cache,
                    self.pack_publisher,
                    self.stream_buffer,
                    self.video_player,
                    self.shared_state,
                    clients,
                    affected_rows,
                    self.state_store,
                    self._health_logger,
                )
                if stats["repaired"] > 0:
                    self.notify_packs_mutated([pack_id])
                return {"success": stats["repaired"] > 0, "stats": stats}

            row = await asyncio.to_thread(self._query_single_file_row, int(target_id))
            if not row:
                return {"success": False, "error": "file_not_found"}

            if kind == "thumbnail":
                if int(row.get("has_thumb") or 0) == 1 and row.get("thumb_pack_msg_id") is None:
                    mig_stats = await media_repair_executor.migrate_legacy_folder_thumbs_batch(
                        self.main_db,
                        self.preview_cache,
                        self.pack_publisher,
                        self.shared_state,
                        clients,
                        [row],
                        self.state_store,
                        self._health_logger,
                    )
                    if mig_stats["migrated"] > 0:
                        return {"success": True, "stats": mig_stats}
                stats = await media_repair_executor.repair_missing_thumbnails_batch(
                    self.main_db,
                    self.preview_cache,
                    self.pack_publisher,
                    self.stream_buffer,
                    self.video_player,
                    self.shared_state,
                    clients,
                    [row],
                    self.state_store,
                    self._health_logger,
                    immediate_local_only=True,
                )
                return {"success": stats["repaired"] > 0, "stats": stats}

            if kind == "video_preview":
                stats = await media_repair_executor.repair_video_previews_batch(
                    self.main_db,
                    self.preview_cache,
                    self.pack_publisher,
                    self.stream_buffer,
                    self.video_player,
                    self.shared_state,
                    clients,
                    [row],
                    self.state_store,
                    self._health_logger,
                )
                return {"success": stats["repaired"] > 0, "stats": stats}

        return {"success": False, "error": f"unsupported_kind:{kind}"}

    def _query_files_in_pack(self, pack_msg_id: int) -> list[dict[str, Any]]:
        """Load active file metadata rows referencing a broken thumb_pack_msg_id."""
        sql = f"""
        {_ACTIVE_FILES_CTE}
        SELECT f.id AS file_id, m.id AS map_id, m.folder_id, m.name, f.size, f.hash,
               f.forward_key, f.thumb_src_folder_id, f.thumb_pack_msg_id,
               f.preview_msg_id, f.preview_ver, COALESCE(f.has_thumb, 0) AS has_thumb
        FROM files f
        JOIN file_folder_map m ON m.file_id = f.id
        WHERE f.thumb_pack_msg_id = ? AND {_ACTIVE_FILES_FILTER}
        GROUP BY f.id
        ORDER BY f.id ASC
        """
        with self.main_db.locked_connection() as conn:
            rows = conn.execute(sql, (FOLDER_TYPE_SHARED_ROOT, int(pack_msg_id))).fetchall()
        return [dict(row) for row in rows]
