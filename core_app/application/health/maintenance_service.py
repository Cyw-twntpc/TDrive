"""Tiered derived-data and local-DB health maintenance coordinator."""

import asyncio
import contextlib
import heapq
import inspect
import itertools
import json
import logging
import os
import time
import uuid
from typing import Any, Mapping, Optional, Sequence

from core_app.application.file_system.thumbnail import pack_codec
from core_app.application.health import (
    local_db_repair,
    map_sender_repair_executor,
    media_repair_executor,
    pack_gc_executor,
)
from core_app.application.health._common import download_global_payload, pick_primary_client, sync_cloud_db_confirmed
from core_app.application.health.state_store import HealthStateStore
from core_app.infrastructure.telegram.client_hub import ClientCancelledError, ClientPriority
from core_app.core import utils
from core_app.core.logger_config import get_health_logger
from core_app.infrastructure.database.main_db.repositories.health_query_repository import HealthQueryRepository
from core_app.migrations import IMAGE_THUMBNAIL_EXTENSIONS, VIDEO_THUMBNAIL_EXTENSIONS

logger = logging.getLogger(__name__)

_PRIORITY_REACTIVE = 0
_PRIORITY_PACK_GC_EMPTY = 1
_PRIORITY_L1_LOCAL_DB = 2
_PRIORITY_L2_CURRENT_FOLDER = 3
_PRIORITY_L2_SCHEDULED = 4
_PRIORITY_DB_COMPACTION = 5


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
    DB_COMPACTION_INTERVAL_SEC = 1800.0
    L2_SCAN_LIMIT = 500
    L2_REPAIR_IMAGE_LIMIT = 50
    L2_REPAIR_VIDEO_LIMIT = 10
    L2_REPAIR_MAP_SENDER_LIMIT = 20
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
        client_hub: Optional[Any] = None,
        state_store: Optional[HealthStateStore] = None,
        health_query_repo: Optional[HealthQueryRepository] = None,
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
        self.client_hub = client_hub if client_hub is not None else getattr(shared_state, "client_hub", None)
        self.state_store = state_store or HealthStateStore()
        self._health_query_repo = health_query_repo or HealthQueryRepository(main_db)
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
            elif job_type in ("l1_local_dbs", "pack_gc", "l2_media_slice", "db_compaction"):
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

    @contextlib.asynccontextmanager
    async def _acquire_clients(self, *, need_main_account: bool = True, max_workers: int = 2):
        """Yield available main client; concurrency and routing are managed by TelegramClientHub."""
        del need_main_account, max_workers
        main_client = getattr(self.shared_state, "client", None)
        yield [main_client] if main_client is not None else []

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
                await asyncio.sleep(min(self.L1_INTERVAL_SEC, self.L2_INTERVAL_SEC, self.DB_COMPACTION_INTERVAL_SEC))
                if not self._running or self._stopping:
                    break
                now = time.time()
                if now - self.state_store.get_last_run_at("l1_local_dbs") >= self.L1_INTERVAL_SEC:
                    self._enqueue(_PRIORITY_L1_LOCAL_DB, "l1_local_dbs")
                if now - self.state_store.get_last_run_at("l1_pack_gc") >= self.L1_INTERVAL_SEC:
                    self._enqueue(_PRIORITY_PACK_GC_EMPTY, "pack_gc")
                if now - self.state_store.get_last_run_at("l2_media_scan") >= self.L2_INTERVAL_SEC:
                    self._enqueue(_PRIORITY_L2_SCHEDULED, "l2_media_slice")
                if now - self.state_store.get_last_run_at("db_compaction") >= self.DB_COMPACTION_INTERVAL_SEC:
                    self._enqueue(_PRIORITY_DB_COMPACTION, "db_compaction")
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
            await local_db_repair.prune_orphan_health_issues(self.main_db, self.state_store, self._health_logger)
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
            return
        if job_type == "db_compaction":
            await self._run_db_compaction_check()
            self.state_store.set_last_run_at("db_compaction", time.time())

    async def _run_db_compaction_check(self) -> int:
        """Compact TDDB delta chains for main/share/forward DBs when idle and above threshold."""
        if self._stopping:
            return 0
        active_tasks = getattr(self.shared_state, "active_tasks", None) or {}
        if any(task is not None and hasattr(task, "done") and not task.done() for task in active_tasks.values()):
            self._log_event(logging.DEBUG, "db_idle_compaction_deferred", reason="active_tasks")
            return 0
        if not await self._ensure_connected_for_remote():
            self._log_event(logging.DEBUG, "db_idle_compaction_deferred", reason="disconnected")
            return 0

        client = getattr(self.shared_state, "client", None)
        group_id = getattr(self.shared_state, "group_id", None)
        api_id = getattr(self.shared_state, "api_id", None)
        if not client or not group_id or not api_id:
            return 0

        managers = [
            self.metadata_manager,
            getattr(self.shared_state, "share_metadata_manager", None),
            getattr(self.shared_state, "forward_metadata_manager", None),
        ]
        compacted = 0
        for mgr in managers:
            if mgr is None or not callable(getattr(mgr, "needs_idle_compaction", None)):
                continue
            if not mgr.needs_idle_compaction():
                continue
            lock = getattr(mgr, "_lock", None)
            if lock is not None and lock.locked():
                continue
            db_obj = getattr(mgr, "db", None)
            if getattr(db_obj, "_batch_depth", 0) > 0:
                continue
            sync_mgr = getattr(db_obj, "sync_manager", None) if db_obj is not None else None
            if sync_mgr is not None:
                if getattr(sync_mgr, "_busy_count", 0) > 0:
                    continue
                if callable(getattr(sync_mgr, "has_pending_changes", None)) and sync_mgr.has_pending_changes():
                    continue
            try:
                ok = await mgr.sync_db_to_cloud(client, group_id, api_id, force_base=True)
                if ok:
                    compacted += 1
                    self._log_event(logging.INFO, "db_idle_compaction_done", db=getattr(mgr, "DB_LABEL", "DB"))
                else:
                    self._log_event(
                        logging.WARNING,
                        "db_idle_compaction_deferred",
                        db=getattr(mgr, "DB_LABEL", "DB"),
                        reason="sync_false",
                    )
                    if not _is_client_connected(client):
                        break
            except Exception as exc:
                self._log_event(
                    logging.WARNING,
                    "db_idle_compaction_deferred",
                    db=getattr(mgr, "DB_LABEL", "DB"),
                    error=str(exc),
                )
                if not _is_client_connected(client):
                    break
        return compacted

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
            all_packs = await asyncio.to_thread(self._health_query_repo.compute_pack_liveness, None)
            pending = [
                int(p["msg_id"]) for p in all_packs if int(p["live_entries"]) == 0 or float(p["dead_ratio"]) > 0.50
            ]
        if not pending and not has_deferred_deletes:
            return {"deleted_empty": 0, "compacted": 0, "skipped": 0, "failed": 0}
        if not await self._ensure_connected_for_remote():
            if pending:
                self.state_store.enqueue_pack_gc(pending)
            return {"deleted_empty": 0, "compacted": 0, "skipped": 0, "failed": len(pending)}

        deferred_pack_ids: list[int] = []
        lease_workers = 2 if len(pending) >= 2 else 1
        async with self._acquire_clients(
            need_main_account=True, max_workers=lease_workers
        ) as clients:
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

    def _query_l2_candidates(
        self,
        category: str,
        cursor_file_id: int,
        limit: int,
        *,
        folder_id: Optional[int] = None,
    ) -> list[dict[str, Any]]:
        """Query only unverified/non-compliant active files via HealthQueryRepository."""
        return self._health_query_repo.query_l2_candidates(category, cursor_file_id, limit, folder_id=folder_id)

    def _query_l2_candidates_by_hashes(
        self,
        category: str,
        hashes: set[str],
        limit: int,
    ) -> list[dict[str, Any]]:
        """Query specific active files matching due retry_backoff hashes via HealthQueryRepository."""
        return self._health_query_repo.query_l2_candidates_by_hashes(category, hashes, limit)

    @staticmethod
    def _filter_unskipped_rows(
        rows: Sequence[dict[str, Any]], state_store: HealthStateStore, kind: str, now: float
    ) -> list[dict[str, Any]]:
        """Filter out non_media, quarantined, and active backoff items before slice capping."""
        return [row for row in rows if not state_store.is_item_skipped(kind, row.get("hash") or "", now)]

    def _query_single_file_row(self, content_id: int) -> Optional[dict[str, Any]]:
        """Load one active file row by content_id for reactive repair."""
        return self._health_query_repo.query_single_active_file(content_id)

    async def _run_l2_media_slice(self, *, folder_id: Optional[int]) -> None:
        """Execute one bounded L2 slice across legacy upgrades, missing thumbs, and video previews."""
        if not await self._ensure_connected_for_remote():
            return

        now = time.time()
        async with self._acquire_clients(need_main_account=True, max_workers=2) as clients:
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
                    priority=ClientPriority.P5_BACKGROUND_MAINTENANCE,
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
                        priority=ClientPriority.P5_BACKGROUND_MAINTENANCE,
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

            missing_rows = [row for row in missing_candidates if not _handled_by_video_preview_step(row)][
                : self.L2_REPAIR_IMAGE_LIMIT
            ]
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
                    priority=ClientPriority.P5_BACKGROUND_MAINTENANCE,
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
                    priority=ClientPriority.P5_BACKGROUND_MAINTENANCE,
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

            # 4. Legacy chunk map sender metadata backfill (files.map_sender_id + Map 's')
            map_sender_watermark = (
                0 if folder_id is not None else self.state_store.get_watermark("map_sender_file_id")
            )
            map_sender_cursor = (
                0 if folder_id is not None else self.state_store.get_cursor("map_sender_file_id")
            )
            map_sender_start = map_sender_cursor if map_sender_cursor > 0 else map_sender_watermark
            map_sender_scan = await asyncio.to_thread(
                self._query_l2_candidates,
                "missing_map_sender",
                map_sender_start,
                self.L2_SCAN_LIMIT,
                folder_id=folder_id,
            )
            map_sender_rows = map_sender_scan[: self.L2_REPAIR_MAP_SENDER_LIMIT]
            if map_sender_rows:
                await map_sender_repair_executor.repair_map_sender_metadata_batch(
                    self.main_db,
                    self.metadata_manager,
                    self.shared_state,
                    clients,
                    map_sender_rows,
                    self.state_store,
                    self._health_logger,
                    priority=ClientPriority.P5_BACKGROUND_MAINTENANCE,
                )
                if folder_id is None:
                    self.state_store.set_cursor(
                        "map_sender_file_id", int(map_sender_rows[-1]["file_id"])
                    )
            elif folder_id is None and map_sender_scan:
                self.state_store.set_cursor(
                    "map_sender_file_id", int(map_sender_scan[-1]["file_id"])
                )
            elif folder_id is None and map_sender_cursor > 0:
                self.state_store.set_cursor("map_sender_file_id", 0)
                self.state_store.set_watermark(
                    "map_sender_file_id",
                    max(map_sender_watermark, map_sender_cursor),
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
        async with self._acquire_clients(
            need_main_account=True, max_workers=lease_workers
        ) as clients:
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
                    priority=ClientPriority.P4_REACTIVE_MAINTENANCE,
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
                        priority=ClientPriority.P4_REACTIVE_MAINTENANCE,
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
                    priority=ClientPriority.P4_REACTIVE_MAINTENANCE,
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
                    priority=ClientPriority.P4_REACTIVE_MAINTENANCE,
                )
                return {"success": stats["repaired"] > 0, "stats": stats}

        return {"success": False, "error": f"unsupported_kind:{kind}"}

    def _query_files_in_pack(self, pack_msg_id: int) -> list[dict[str, Any]]:
        """Load active file metadata rows referencing a broken thumb_pack_msg_id."""
        return self._health_query_repo.query_active_files_in_pack(pack_msg_id)

    @staticmethod
    def _emit_progress(progress_cb: Any, payload: Mapping[str, Any]) -> None:
        if not callable(progress_cb):
            return
        try:
            progress_cb(dict(payload))
        except Exception as exc:
            logger.debug("Manual repair progress callback failed: %s", exc)

    async def _inspect_single_target_file(
        self,
        row: Mapping[str, Any],
        primary_client: Any,
        pack_cache: dict[int, Optional[dict[int, bytes]]],
        *,
        priority: Any = None,
        cancel_group: Optional[str] = None,
    ) -> list[str]:
        """Inspect one file's storage pointers, static thumbnail, and video preview health."""
        issues: list[str] = []
        file_id = int(row["file_id"])
        raw_map_id = row.get("map_id")
        map_id = raw_map_id if isinstance(raw_map_id, int) and not isinstance(raw_map_id, bool) and raw_map_id > 0 else None
        file_size = int(row.get("size") or 0)
        ext = os.path.splitext(str(row.get("name") or ""))[1].lower()
        forward_key = row.get("forward_key")
        resolved_prio = priority if priority is not None else ClientPriority.P1_INTERACTIVE_UI

        if file_size <= 0:
            issues.append("empty_file")
            return issues

        # 1. Verify storage pointer (forwarded record or encrypted chunk map)
        if forward_key:
            try:
                from core_app.infrastructure.database.forward_db import (
                    ForwardDatabaseConnection,
                    ForwardRepository,
                )

                rec = await asyncio.to_thread(
                    lambda: ForwardRepository(ForwardDatabaseConnection()).get_media_by_key(str(forward_key))
                )
                if not rec:
                    issues.append("missing_forward_record")
            except Exception as exc:
                logger.debug("Forward DB check failed for file_id=%s: %s", file_id, exc)
        else:
            if not row.get("map_msg_id"):
                issues.append("missing_chunk_map")
            elif self.metadata_manager is not None and callable(getattr(self.metadata_manager, "get_file_chunks", None)):
                try:
                    get_chunks_fn = self.metadata_manager.get_file_chunks
                    chunk_kwargs: dict[str, Any] = {}
                    params: Mapping[str, Any]
                    try:
                        params = inspect.signature(get_chunks_fn).parameters
                    except (TypeError, ValueError):
                        params = {}
                    if "priority" in params and "cancel_group" in params:
                        chunk_kwargs["priority"] = resolved_prio
                        if cancel_group is not None:
                            chunk_kwargs["cancel_group"] = cancel_group
                    chunks = await get_chunks_fn(
                        primary_client,
                        getattr(self.shared_state, "api_id", None),
                        file_id,
                        **chunk_kwargs,
                    )
                    if not chunks:
                        issues.append("missing_chunk_map")
                    elif row.get("map_sender_id") is None:
                        issues.append("missing_map_sender")
                    elif self.metadata_manager is not None and callable(
                        getattr(self.metadata_manager, "fetch_map_file", None)
                    ):
                        map_cache = getattr(self.metadata_manager, "_map_cache", None)
                        cached_map = (
                            map_cache.get(row.get("map_msg_id"))
                            if isinstance(map_cache, dict)
                            else None
                        )
                        entry = cached_map.get(str(file_id)) if isinstance(cached_map, dict) else None
                        if isinstance(entry, dict) and not map_sender_repair_executor._has_complete_chunk_senders(entry):
                            issues.append("missing_map_sender")
                except (asyncio.CancelledError, ClientCancelledError):
                    raise
                except Exception as exc:
                    logger.debug("Chunk map inspection failed for file_id=%s: %s", file_id, exc)
                    issues.append("chunk_map_unreadable")

        # 2. Verify static thumbnail (images, videos, PDFs)
        supports_thumb = ext in IMAGE_THUMBNAIL_EXTENSIONS or ext in VIDEO_THUMBNAIL_EXTENSIONS or ext == ".pdf"
        if supports_thumb:
            has_thumb = int(row.get("has_thumb") or 0) == 1
            pack_msg_id = row.get("thumb_pack_msg_id")
            if has_thumb and pack_msg_id is None:
                issues.append("legacy_thumb")
            elif not has_thumb or pack_msg_id is None:
                issues.append("missing_thumb")
            else:
                pid = int(pack_msg_id)
                local_bytes = None
                if self.preview_cache is not None and callable(getattr(self.preview_cache, "get_thumbnail_bytes", None)):
                    local_bytes = await asyncio.to_thread(self.preview_cache.get_thumbnail_bytes, file_id)
                if local_bytes and pack_codec.validate_thumbnail_bytes(local_bytes):
                    pass
                else:
                    if pid not in pack_cache:
                        pack_info = await asyncio.to_thread(self._health_query_repo.compute_pack_liveness, [pid])
                        if not pack_info:
                            pack_cache[pid] = None
                        else:
                            pack_hash = str(pack_info[0].get("pack_hash") or "")
                            raw_pack = await download_global_payload(
                                primary_client,
                                self.shared_state,
                                pid,
                                pack_hash,
                                priority=resolved_prio,
                                cancel_group=cancel_group,
                                source="health.manual_inspect",
                                file_id=file_id,
                                map_id=map_id,
                            )
                            if not raw_pack:
                                pack_cache[pid] = None
                            else:
                                try:
                                    pack_cache[pid] = await asyncio.to_thread(pack_codec.decode_pack_all, raw_pack)
                                except Exception:
                                    pack_cache[pid] = None
                    decoded_pack = pack_cache.get(pid)
                    remote_blob = decoded_pack.get(file_id) if isinstance(decoded_pack, dict) else None
                    if not remote_blob or not pack_codec.validate_thumbnail_bytes(remote_blob):
                        issues.append("corrupt_thumb")
                    elif self.preview_cache is not None and callable(getattr(self.preview_cache, "put_thumbnail", None)):
                        await asyncio.to_thread(
                            self.preview_cache.put_thumbnail, file_id, remote_blob, pack_msg_id=pid
                        )

        # 3. Verify Animated WebP video preview (non-forwarded videos)
        if not forward_key and ext in VIDEO_THUMBNAIL_EXTENSIONS:
            preview_msg_id = row.get("preview_msg_id")
            preview_ver = int(row.get("preview_ver") or 0)
            if not preview_msg_id:
                issues.append("missing_video_preview")
            elif preview_ver < 2:
                issues.append("legacy_video_preview")
            else:
                file_hash = str(row.get("hash") or "")
                cached_preview = None
                if self.preview_cache is not None and callable(getattr(self.preview_cache, "get", None)):
                    cached_entry = await asyncio.to_thread(
                        self.preview_cache.get, file_id, file_hash, ("video_preview",)
                    )
                    if isinstance(cached_entry, dict):
                        cached_preview = cached_entry.get("data")
                is_valid_cached = (
                    cached_preview is not None
                    and len(cached_preview) >= 12
                    and bytes(cached_preview[:4]) == b"RIFF"
                    and bytes(cached_preview[8:12]) == b"WEBP"
                )
                if not is_valid_cached:
                    with self.main_db.locked_connection() as conn:
                        prow = conn.execute(
                            "SELECT preview_hash FROM files WHERE id = ?",
                            (file_id,),
                        ).fetchone()
                    preview_hash = str(prow["preview_hash"] or "") if prow else ""
                    remote_prev = await download_global_payload(
                        primary_client,
                        self.shared_state,
                        int(preview_msg_id),
                        preview_hash,
                        priority=resolved_prio,
                        cancel_group=cancel_group,
                        source="health.manual_inspect",
                        file_id=file_id,
                        map_id=map_id,
                    )
                    is_valid_remote = (
                        remote_prev is not None
                        and len(remote_prev) >= 12
                        and bytes(remote_prev[:4]) == b"RIFF"
                        and bytes(remote_prev[8:12]) == b"WEBP"
                    )
                    if not is_valid_remote or remote_prev is None:
                        issues.append("corrupt_video_preview")
                    elif self.preview_cache is not None and callable(getattr(self.preview_cache, "put", None)):
                        remote_bytes = bytes(remote_prev)
                        await asyncio.to_thread(
                            self.preview_cache.put,
                            file_id,
                            remote_bytes,
                            "video_preview",
                            file_hash,
                            len(remote_bytes),
                            None,
                            False,
                        )

        return issues

    async def inspect_and_repair_targets(
        self,
        items: Sequence[Mapping[str, Any]],
        *,
        progress_cb: Any = None,
        background: bool = False,
    ) -> dict[str, Any]:
        """Manually inspect and repair selected active files (files only; folders ignored)."""
        map_ids: list[int] = []
        for entry in items or ():
            if not isinstance(entry, Mapping):
                continue
            if str(entry.get("type") or "file").lower() != "file":
                continue
            raw_id = entry.get("id")
            if raw_id is None:
                continue
            try:
                mid = int(raw_id)
            except (TypeError, ValueError):
                continue
            if mid > 0 and mid not in map_ids:
                map_ids.append(mid)

        rows = await asyncio.to_thread(self._health_query_repo.query_active_files_by_map_ids, map_ids)
        total = len(rows)
        report_items: list[dict[str, Any]] = [
            {
                "map_id": int(r["map_id"]),
                "file_id": int(r["file_id"]),
                "name": str(r.get("name") or ""),
                "status": "pending",
                "issues": [],
                "thumb_repaired": False,
                "preview_repaired": False,
                "preview_msg_id": r.get("preview_msg_id"),
            }
            for r in rows
        ]

        summary: dict[str, Any] = {
            "success": True,
            "total": total,
            "checked": 0,
            "healthy": 0,
            "repaired": 0,
            "failed": 0,
            "non_media": 0,
            "skipped": 0,
            "cancelled": False,
            "items": report_items,
        }

        self._emit_progress(progress_cb, {
            "stage": "scanning",
            "total": total,
            "checked": 0,
            "healthy": 0,
            "repaired": 0,
            "failed": 0,
            "items": [dict(it) for it in report_items],
        })

        if total == 0:
            return summary

        if not await self._ensure_connected_for_remote():
            summary["success"] = False
            summary["error_code"] = "CLIENT_NOT_CONNECTED"
            return summary

        pack_cache: dict[int, Optional[dict[int, bytes]]] = {}
        repaired_any_db = False
        run_id = uuid.uuid4().hex
        cancel_group = f"health:manual:{run_id}"

        try:
            async with self._acquire_clients(
                need_main_account=True, max_workers=2
            ) as clients:
                primary_client = pick_primary_client(clients, self.shared_state)
                if not _is_client_connected(primary_client):
                    summary["success"] = False
                    summary["error_code"] = "CLIENT_NOT_CONNECTED"
                    return summary

                for idx, (row, item_rep) in enumerate(zip(rows, report_items)):
                    fid = int(row["file_id"])
                    mid = int(row["map_id"])
                    file_hash = str(row.get("hash") or "")

                    # Clear prior backoff/quarantine/non_media flags so manual checks always re-run.
                    if self.state_store is not None and file_hash:
                        self.state_store.clear_item_issue("thumbnail", file_hash)
                        self.state_store.clear_item_issue("video_preview", file_hash)

                    item_rep["status"] = "checking"
                    self._emit_progress(progress_cb, {
                        "stage": "checking",
                        "index": idx,
                        "total": total,
                        "checked": summary["checked"],
                        "healthy": summary["healthy"],
                        "repaired": summary["repaired"],
                        "failed": summary["failed"],
                        "item": dict(item_rep),
                    })

                    issues = await self._inspect_single_target_file(
                        row,
                        primary_client,
                        pack_cache,
                        priority=ClientPriority.P1_INTERACTIVE_UI,
                        cancel_group=cancel_group,
                    )
                    item_rep["issues"] = list(issues)

                    if not issues:
                        item_rep["status"] = "healthy"
                        summary["healthy"] += 1
                        summary["checked"] += 1
                        self._emit_progress(progress_cb, {
                            "stage": "item_done",
                            "index": idx,
                            "total": total,
                            "checked": summary["checked"],
                            "healthy": summary["healthy"],
                            "repaired": summary["repaired"],
                            "failed": summary["failed"],
                            "item": dict(item_rep),
                        })
                        continue

                    item_rep["status"] = "repairing"
                    self._emit_progress(progress_cb, {
                        "stage": "repairing",
                        "index": idx,
                        "total": total,
                        "checked": summary["checked"],
                        "healthy": summary["healthy"],
                        "repaired": summary["repaired"],
                        "failed": summary["failed"],
                        "item": dict(item_rep),
                    })

                    needs_map_sender_repair = "missing_map_sender" in issues
                    needs_legacy_mig = "legacy_thumb" in issues
                    needs_thumb_repair = "missing_thumb" in issues or "corrupt_thumb" in issues
                    needs_video_preview = any(
                        code in issues
                        for code in ("missing_video_preview", "legacy_video_preview", "corrupt_video_preview")
                    )
                    unrecoverable_issues = [
                        code
                        for code in issues
                        if code in ("empty_file", "missing_forward_record", "missing_chunk_map", "chunk_map_unreadable")
                    ]

                    repaired_this_item = False
                    failed_this_item = bool(unrecoverable_issues)
                    non_media_this_item = False

                    if needs_map_sender_repair and not unrecoverable_issues:
                        ms_stats = await map_sender_repair_executor.repair_map_sender_metadata_batch(
                            self.main_db,
                            self.metadata_manager,
                            self.shared_state,
                            clients,
                            [row],
                            self.state_store,
                            self._health_logger,
                            priority=ClientPriority.P1_INTERACTIVE_UI,
                            cancel_group=cancel_group,
                        )
                        if (
                            ms_stats.get("backfilled_db_only", 0) > 0
                            or ms_stats.get("reuploaded", 0) > 0
                        ):
                            repaired_this_item = True
                            repaired_any_db = True
                        elif ms_stats.get("failed", 0) > 0:
                            failed_this_item = True

                    if needs_legacy_mig:
                        fallback_rows: list[Mapping[str, Any]] = []
                        mig_stats = await media_repair_executor.migrate_legacy_folder_thumbs_batch(
                            self.main_db,
                            self.preview_cache,
                            self.pack_publisher,
                            self.shared_state,
                            clients,
                            [row],
                            self.state_store,
                            self._health_logger,
                            fallback_rows=fallback_rows,
                            priority=ClientPriority.P1_INTERACTIVE_UI,
                            cancel_group=cancel_group,
                        )
                        if mig_stats.get("migrated", 0) > 0:
                            item_rep["thumb_repaired"] = True
                            repaired_this_item = True
                            repaired_any_db = True
                        elif fallback_rows:
                            needs_thumb_repair = True
                        else:
                            failed_this_item = True

                    if needs_video_preview:
                        v_stats = await media_repair_executor.repair_video_previews_batch(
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
                            priority=ClientPriority.P1_INTERACTIVE_UI,
                            cancel_group=cancel_group,
                        )
                        if v_stats.get("repaired", 0) > 0:
                            item_rep["preview_repaired"] = True
                            item_rep["thumb_repaired"] = item_rep["thumb_repaired"] or needs_thumb_repair
                            repaired_this_item = True
                            repaired_any_db = True
                            needs_thumb_repair = False
                            refreshed = await asyncio.to_thread(self._query_single_file_row, fid)
                            if refreshed:
                                item_rep["preview_msg_id"] = refreshed.get("preview_msg_id")
                                if int(refreshed.get("has_thumb") or 0) == 1 and refreshed.get("thumb_pack_msg_id"):
                                    item_rep["thumb_repaired"] = True
                        elif v_stats.get("non_media", 0) > 0:
                            non_media_this_item = True
                        else:
                            failed_this_item = True

                    if needs_thumb_repair:
                        t_stats = await media_repair_executor.repair_missing_thumbnails_batch(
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
                            immediate_local_only=False,
                            priority=ClientPriority.P1_INTERACTIVE_UI,
                            cancel_group=cancel_group,
                        )
                        if t_stats.get("repaired", 0) > 0:
                            item_rep["thumb_repaired"] = True
                            repaired_this_item = True
                            repaired_any_db = True
                        elif t_stats.get("non_media", 0) > 0:
                            non_media_this_item = True
                        elif t_stats.get("failed", 0) > 0:
                            failed_this_item = True

                    if repaired_this_item and not failed_this_item:
                        item_rep["status"] = "repaired"
                        summary["repaired"] += 1
                    elif non_media_this_item and not repaired_this_item:
                        item_rep["status"] = "non_media"
                        summary["non_media"] += 1
                    elif failed_this_item:
                        item_rep["status"] = "failed"
                        summary["failed"] += 1
                    else:
                        item_rep["status"] = "repaired" if repaired_this_item else "skipped"
                        if repaired_this_item:
                            summary["repaired"] += 1
                        else:
                            summary["skipped"] += 1

                    summary["checked"] += 1
                    self._emit_progress(progress_cb, {
                        "stage": "item_done",
                        "index": idx,
                        "total": total,
                        "checked": summary["checked"],
                        "healthy": summary["healthy"],
                        "repaired": summary["repaired"],
                        "failed": summary["failed"],
                        "item": dict(item_rep),
                    })
                    self._log_event(
                        logging.INFO,
                        "manual_repair_item_done",
                        map_id=mid,
                        file_id=fid,
                        issues=issues,
                        status=item_rep["status"],
                    )

                if repaired_any_db:
                    await sync_cloud_db_confirmed(
                        primary_client,
                        self.shared_state,
                        self._health_logger,
                        "manual_repair",
                        repaired=summary["repaired"],
                    )
        except (asyncio.CancelledError, ClientCancelledError):
            if self.client_hub is not None and callable(getattr(self.client_hub, "cancel_group", None)):
                self.client_hub.cancel_group(cancel_group, reason="manual_repair_cancelled")
            summary["cancelled"] = True
            summary["success"] = False
            summary["error_code"] = "CANCELLED"
            for item_rep in report_items:
                if item_rep["status"] in ("pending", "checking", "repairing"):
                    item_rep["status"] = "cancelled"
            self._emit_progress(progress_cb, {
                "stage": "cancelled",
                "total": total,
                "checked": summary["checked"],
                "healthy": summary["healthy"],
                "repaired": summary["repaired"],
                "failed": summary["failed"],
            })
            raise
        finally:
            self._schedule_state_save(delay_sec=1.0)

        self._emit_progress(progress_cb, {
            "stage": "done",
            "total": total,
            "checked": summary["checked"],
            "healthy": summary["healthy"],
            "repaired": summary["repaired"],
            "failed": summary["failed"],
        })
        return summary
