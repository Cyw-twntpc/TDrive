"""Shared cloud snapshot sync base class for encrypted in-memory SQLite databases."""

import asyncio
import gzip
import hashlib
import io
import json
import logging
import os
import sqlite3
import time
from typing import Any, Optional, TYPE_CHECKING

from core_app.core import crypto_handler as cr
from core_app.core import utils
from core_app.core.logger_config import get_health_logger
from core_app.infrastructure.telegram import telegram_comms
from core_app.infrastructure.telegram.snapshot_cache import write_cached_snapshot
from core_app.infrastructure.telegram.snapshot_chain import (
    RestoreCandidate,
    ScannedMessage,
    build_restore_plan,
    detect_remote_conflict,
    extract_msg_date_ts,
    plan_compaction_gc,
    should_publish_base,
)
from core_app.infrastructure.telegram.snapshot_codec import (
    DEFAULT_PAGE_SIZE,
    FLAG_CUSTOM_PASSWORD,
    KIND_BASE,
    KIND_DELTA,
    compute_page_hashes,
    diff_pages,
    encode_base_envelope,
    format_snapshot_caption,
    generate_epoch_id,
    pack_delta_envelope,
)
from core_app.infrastructure.telegram.snapshot_restore import (
    RestoreOutcome,
    SnapshotRestoreHelper,
)

if TYPE_CHECKING:
    from core_app.core.shared_state import SharedState


class BaseCloudSnapshotManager:
    """Facade & write state machine for encrypted TDDB v1 Base/Delta cloud snapshots."""

    SNAPSHOT_TAG: str = ""
    DELTA_TAG: str = ""
    CACHE_SCOPE: str = ""
    ENABLE_INCREMENTAL_SYNC: bool = True
    ALLOWED_TABLES: frozenset[str] = frozenset()
    SNAPSHOT_FILENAME_PREFIX: str = "tdrive_snapshot"
    DB_LABEL: str = "DB"
    _USE_RETRY_BACKOFF: bool = True
    _RERAISE_SQL_RESTORE_ERROR: bool = False

    MAX_DELTAS_PER_EPOCH: int = 25
    IDLE_COMPACTION_MIN_DELTAS: int = 15
    DIRTY_PAGE_RATIO_THRESHOLD: float = 0.40
    DELTA_CUMULATIVE_SIZE_MIN_BYTES: int = 64 * 1024
    DELTA_CUMULATIVE_SIZE_RATIO: float = 0.25
    VACUUM_FREELIST_RATIO_THRESHOLD: float = 0.25

    def __init__(self, db_handler: Any, shared_state: "SharedState"):
        self.db = db_handler
        self.shared_state = shared_state
        self._lock = asyncio.Lock()
        self._sync_pending = False
        self._last_snapshot_msg_id: Optional[int] = None
        self._last_snapshot_group_id: Optional[int] = None
        self._clutter_cleaned = False
        self._synced_page_hashes: list[bytes] = []
        self._synced_db_sha256: Optional[bytes] = None
        self._synced_page_size: Optional[int] = None
        self._last_synced_change_marker: Optional[tuple[int, int]] = None
        self._current_epoch_id: Optional[int] = None
        self._current_seq: int = 0
        self._base_msg_ref: Optional[tuple[int, int]] = None
        self._prev_base_msg_ref: Optional[tuple[int, int]] = None
        self._base_payload_bytes: int = 0
        self._epoch_delta_refs: list[tuple[int, int, int]] = []
        self._last_known_msg_id_by_group: dict[int, int] = {}
        self._remote_conflict_detected: bool = False
        self.last_init_password_required: bool = False
        # Log under the concrete subclass module so module-scoped caplog assertions keep working.
        self._logger = logging.getLogger(type(self).__module__)
        self._restore_helper = SnapshotRestoreHelper(self)

        if hasattr(self.db, "sync_manager"):
            self.db.sync_manager.set_callback(self._trigger_background_sync, self.shared_state.loop)

    def _resolve_delta_tag(self) -> str:
        if self.DELTA_TAG:
            return self.DELTA_TAG
        if self.SNAPSHOT_TAG.endswith("_snapshot"):
            return self.SNAPSHOT_TAG[:-9] + "_delta"
        return f"{self.SNAPSHOT_TAG}_delta" if self.SNAPSHOT_TAG else ""

    def _log_health_event(self, level: int, event: str, **fields: Any) -> None:
        try:
            payload = {"event": event, "db": self.DB_LABEL, **fields}
            get_health_logger().log(level, json.dumps(payload, ensure_ascii=False, default=str))
        except Exception:
            pass

    def reset_state(self) -> None:
        """Clear cached snapshot pointers, page hashes, and conflict flags on logout."""
        self._last_snapshot_msg_id = None
        self._last_snapshot_group_id = None
        self._clutter_cleaned = False
        self._sync_pending = False
        self._synced_page_hashes = []
        self._synced_db_sha256 = None
        self._synced_page_size = None
        self._last_synced_change_marker = None
        self._current_epoch_id = None
        self._current_seq = 0
        self._base_msg_ref = None
        self._prev_base_msg_ref = None
        self._base_payload_bytes = 0
        self._epoch_delta_refs = []
        self._last_known_msg_id_by_group = {}
        self._remote_conflict_detected = False
        self.last_init_password_required = False

    def needs_idle_compaction(self) -> bool:
        """Return True when this DB has accumulated enough deltas for idle compaction."""
        return (
            self.ENABLE_INCREMENTAL_SYNC
            and not self._remote_conflict_detected
            and self._current_epoch_id is not None
            and self._current_seq >= self.IDLE_COMPACTION_MIN_DELTAS
        )

    def _has_wal_bak_file(self) -> bool:
        tl = getattr(self.db, "transaction_logger", None)
        log_path = getattr(tl, "log_path", None) if tl is not None else None
        if not log_path:
            return False
        bak_path = log_path + ".bak"
        try:
            return os.path.exists(bak_path) and os.path.getsize(bak_path) > 0
        except OSError:
            return False

    @staticmethod
    def _read_change_marker(conn: sqlite3.Connection) -> tuple[int, int]:
        row = conn.execute("PRAGMA schema_version").fetchone()
        schema_ver = int(row[0]) if row else 0
        return (int(conn.total_changes), schema_ver)

    async def _trigger_background_sync(self) -> bool | None:
        """Callback for SyncManager to upload snapshots, coalescing concurrent triggers."""
        if getattr(self.shared_state, "db_locked", False):
            return None
        if self._remote_conflict_detected or not self.shared_state.is_logged_in or not self.shared_state.client:
            return None
        if utils.is_client_disconnected(self.shared_state.client):
            self._logger.info("Deferring %s background sync: Telegram client is disconnected.", self.DB_LABEL)
            return None
        if self._lock.locked():
            self._sync_pending = True
            self._logger.debug("Coalescing %s background sync: previous sync in progress.", self.DB_LABEL)
            return None

        try:
            while True:
                self._sync_pending = False
                gid = self.shared_state.group_id
                aid = self.shared_state.api_id
                if gid is None or aid is None:
                    return False
                if utils.is_client_disconnected(self.shared_state.client):
                    self._logger.info("Deferring %s background sync: Telegram client disconnected.", self.DB_LABEL)
                    return None
                ok = await self.sync_db_to_cloud(self.shared_state.client, gid, aid)
                if self._remote_conflict_detected:
                    return None
                if ok is False:
                    return None if utils.is_client_disconnected(self.shared_state.client) else False
                if not self._sync_pending:
                    break
            return True
        except Exception as exc:
            self._logger.error("%s background sync failed: %s", self.DB_LABEL, exc)
            return False

    def _collect_group_ids(self, group_id: int | list[int] | None) -> list[int]:
        candidates: list[int] = []
        if isinstance(group_id, (list, tuple, set)):
            candidates.extend(int(g) for g in group_id if isinstance(g, int))
        elif isinstance(group_id, int):
            candidates.append(group_id)

        existing_map = getattr(self.shared_state, "group_id_map", None) if self.shared_state else None
        if existing_map:
            candidates.extend(existing_map.values())
        if self.shared_state and self.shared_state.group_id is not None:
            candidates.append(self.shared_state.group_id)

        unique: list[int] = []
        for gid in candidates:
            if gid not in unique:
                unique.append(gid)
        return unique

    async def _collect_group_ids_async(self, group_id: int | list[int] | None) -> list[int]:
        return self._collect_group_ids(group_id)

    async def _find_snapshot_in_group(self, client, gid: int):
        """Compatibility wrapper locating the newest candidate snapshot in one group."""
        scanned = await self._restore_helper.scan_group_messages(
            client, gid, iter_limit=50, base_limit=10, delta_limit=self.MAX_DELTAS_PER_EPOCH + 15
        )
        plan = build_restore_plan(scanned, base_tag=self.SNAPSHOT_TAG, delta_tag=self._resolve_delta_tag())
        return plan.candidates[0].base_msg.raw_msg if plan.candidates else None

    async def _find_latest_snapshot_message(self, client, group_ids: list[int]):
        """Compatibility wrapper locating the newest candidate snapshot across storage groups."""
        scan_results = await asyncio.gather(
            *(
                self._restore_helper.scan_group_messages(
                    client, gid, iter_limit=50, base_limit=10, delta_limit=self.MAX_DELTAS_PER_EPOCH + 15
                )
                for gid in group_ids
            ),
            return_exceptions=True,
        )
        all_scanned = [msg for res in scan_results if isinstance(res, list) for msg in res]
        plan = build_restore_plan(all_scanned, base_tag=self.SNAPSHOT_TAG, delta_tag=self._resolve_delta_tag())
        if not plan.candidates:
            return None, None
        newest = plan.candidates[0]
        return newest.base_msg.raw_msg, newest.group_id

    async def initialize_db(self, client, group_id: int | list[int] | None = None, api_id: int | None = None) -> bool:
        """Restore latest snapshot (cache fast-path + delta catch-up), then handle startup WAL."""
        self._remote_conflict_detected = False
        self.last_init_password_required = False
        try:
            if api_id is None and self.shared_state:
                api_id = getattr(self.shared_state, "api_id", None)

            group_ids = await self._collect_group_ids_async(group_id)
            self._logger.info("Searching %d unique storage groups for %s snapshot", len(group_ids), self.DB_LABEL)
            scan_results = await asyncio.gather(
                *(
                    self._restore_helper.scan_group_messages(
                        client, gid, iter_limit=50, base_limit=10, delta_limit=self.MAX_DELTAS_PER_EPOCH + 15
                    )
                    for gid in group_ids
                ),
                return_exceptions=True,
            )
            all_scanned = [msg for res in scan_results if isinstance(res, list) for msg in res]
            plan = build_restore_plan(all_scanned, base_tag=self.SNAPSHOT_TAG, delta_tag=self._resolve_delta_tag())
            self._last_known_msg_id_by_group.update(plan.max_msg_id_by_group)
            conn = self.db._get_conn()

            if plan.candidates:
                restored = False
                for candidate in plan.candidates:
                    outcome = await self._restore_helper.restore_from_candidate(
                        candidate, api_id, conn, plan.prev_base_ref
                    )
                    if outcome is not None and outcome.password_required:
                        self.last_init_password_required = True
                        self._logger.info(
                            "%s snapshot requires a custom encryption password; skipping fallback restore.",
                            self.DB_LABEL,
                        )
                        return False
                    if outcome is not None and outcome.succeeded:
                        self._commit_restore_outcome(outcome)
                        restored = True
                        break
                if not restored:
                    with self.db._db_lock:
                        self.db._init_db()
                    self._last_snapshot_msg_id = None
                    self._last_snapshot_group_id = None
                    return False
            else:
                self._logger.info("No remote %s snapshot found. Starting with fresh in-memory DB.", self.DB_LABEL)

            await asyncio.to_thread(self._restore_helper.handle_startup_wal, conn)
            return True
        except Exception as exc:
            self._logger.error("Error initializing %s: %s", self.DB_LABEL, exc, exc_info=True)
            return False

    def _commit_restore_outcome(self, outcome: RestoreOutcome) -> None:
        """Apply a completed RestoreOutcome into in-memory sync state (rotating epoch if gapped)."""
        self._base_msg_ref = outcome.base_ref
        self._prev_base_msg_ref = outcome.prev_base_ref
        self._last_snapshot_msg_id = outcome.latest_msg_id
        self._last_snapshot_group_id = outcome.group_id

        if outcome.is_tddb and outcome.header is not None and not outcome.has_gap:
            self._current_epoch_id = outcome.header.epoch_id
            self._current_seq = outcome.header.seq
            self._synced_page_hashes = outcome.page_hashes
            self._synced_db_sha256 = outcome.header.target_sha256
            self._synced_page_size = outcome.header.page_size
            self._last_synced_change_marker = outcome.change_marker
            self._base_payload_bytes = outcome.base_payload_bytes
            self._epoch_delta_refs = outcome.delta_refs
            return

        if outcome.is_tddb and outcome.has_gap:
            epoch_hex = f"{outcome.header.epoch_id:016x}" if outcome.header is not None else "unknown"
            self._logger.warning(
                "%s restored gapped TDDB epoch %s; forcing fresh BASE epoch on next sync.",
                self.DB_LABEL,
                epoch_hex,
            )
            self._log_health_event(logging.WARNING, "db_snapshot_gap_detected", epoch_id=epoch_hex)

        # Force fresh TDDB v1 BASE on next sync while retaining old delta refs for GC cleanup.
        self._current_epoch_id = None
        self._current_seq = 0
        self._synced_page_hashes = []
        self._synced_db_sha256 = None
        self._synced_page_size = None
        self._last_synced_change_marker = None
        self._base_payload_bytes = 0
        self._epoch_delta_refs = outcome.delta_refs

    async def _restore_db_from_snapshot(
        self, snapshot_msg, selected_group_id: int, api_id: Optional[int], conn
    ) -> bool:
        """Backward-compatible single-message restore helper."""
        scanned = ScannedMessage(
            group_id=selected_group_id,
            msg_id=int(getattr(snapshot_msg, "id", 0)),
            date_ts=extract_msg_date_ts(snapshot_msg),
            text=str(getattr(snapshot_msg, "text", "") or ""),
            raw_msg=snapshot_msg,
        )
        candidate = RestoreCandidate(
            group_id=selected_group_id,
            base_msg=scanned,
            deltas=(),
            epoch_id=None,
            latest_date_ts=scanned.date_ts,
            is_legacy=True,
        )
        outcome = await self._restore_helper.restore_from_candidate(candidate, api_id, conn, None)
        if outcome is not None and outcome.succeeded:
            self._commit_restore_outcome(outcome)
            return True
        with self.db._db_lock:
            self.db._init_db()
        self._last_snapshot_msg_id = None
        self._last_snapshot_group_id = None
        return False

    def _apply_snapshot_sql(self, conn, sql_dump: str) -> None:
        self._restore_helper.apply_snapshot_sql(conn, sql_dump)

    def _replay_pending_transactions(self, conn) -> None:
        self._restore_helper.replay_pending_transactions(conn)

    # --- Subclass Schema & Snapshot Hooks ---

    def _post_binary_restore_locked(self, conn: sqlite3.Connection) -> None:
        self.db._create_tables()
        conn.commit()

    def _drop_objects_before_sql_restore(self, conn: sqlite3.Connection) -> None:
        cursor = conn.cursor()
        cursor.execute("SELECT name FROM main.sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")
        for table in cursor.fetchall():
            escaped = str(table[0]).replace('"', '""')
            cursor.execute(f'DROP TABLE IF EXISTS main."{escaped}"')

    def _execute_snapshot_insert(self, conn: sqlite3.Connection, table_name: str, stmt: str) -> None:
        conn.execute(stmt)

    def _post_sql_restore_locked(self, conn: sqlite3.Connection) -> None:
        conn.commit()

    def _prepare_snapshot_temp_conn(self, temp_conn: sqlite3.Connection) -> None:
        """Hook invoked outside db._db_lock before serializing a snapshot for upload."""

    # --- Write State Machine, Conflict Guard & Two-Phase GC ---

    async def _invoke_tg_op(self, fn):
        if self._USE_RETRY_BACKOFF:
            return await telegram_comms._retry_with_backoff(fn)
        return await fn()

    async def _check_pre_push_conflict(self, client, group_id: int) -> bool:
        if not self.ENABLE_INCREMENTAL_SYNC or self._current_epoch_id is None:
            return False
        scanned = await self._restore_helper.scan_group_messages(
            client, group_id, iter_limit=5, base_limit=5, delta_limit=5
        )
        conflict = detect_remote_conflict(
            scanned,
            base_tag=self.SNAPSHOT_TAG,
            delta_tag=self._resolve_delta_tag(),
            local_epoch_id=self._current_epoch_id,
            local_seq=self._current_seq,
            last_known_msg_id=self._last_known_msg_id_by_group.get(group_id, 0),
        )
        if conflict is None:
            return False
        self._remote_conflict_detected = True
        tl = getattr(self.db, "transaction_logger", None)
        if tl is not None and callable(getattr(tl, "mark_conflict", None)):
            tl.mark_conflict(conflict.reason)
        self._logger.warning(
            "Aborting %s push due to remote conflict (%s): local=(%s,%d) remote=(%s,%d) msg_id=%d.",
            self.DB_LABEL,
            conflict.reason,
            f"{self._current_epoch_id:016x}",
            self._current_seq,
            f"{conflict.remote_epoch_id:016x}",
            conflict.remote_seq,
            conflict.remote_msg_id,
        )
        self._log_health_event(
            logging.WARNING,
            "db_snapshot_sync",
            mode="conflict",
            reason=conflict.reason,
            local_epoch=f"{self._current_epoch_id:016x}",
            local_seq=self._current_seq,
            remote_epoch=f"{conflict.remote_epoch_id:016x}",
            remote_seq=conflict.remote_seq,
            remote_msg_id=conflict.remote_msg_id,
        )
        return True

    def _capture_and_encode_sync(self, group_id: int, api_id: int, force_base: bool) -> dict[str, Any] | None:
        if hasattr(self.db, "run_integrity_check") and not self.db.run_integrity_check():
            return None

        temp_conn = sqlite3.connect(":memory:")
        vacuumed = False
        try:
            with self.db._db_lock:
                if getattr(self.db, "_connection", None) is None:
                    return None
                conn = self.db._get_conn()
                page_size = int(conn.execute("PRAGMA page_size").fetchone()[0])
                page_count = int(conn.execute("PRAGMA page_count").fetchone()[0])
                freelist_count = int(conn.execute("PRAGMA freelist_count").fetchone()[0])
                cum_delta = sum(s for _g, _m, s in self._epoch_delta_refs)
                pre_base, _ = should_publish_base(
                    enable_incremental=self.ENABLE_INCREMENTAL_SYNC,
                    force_base=force_base,
                    current_epoch_id=self._current_epoch_id,
                    current_seq=self._current_seq,
                    base_group_id=self._base_msg_ref[0] if self._base_msg_ref else None,
                    target_group_id=group_id,
                    page_size=page_size,
                    synced_page_size=self._synced_page_size,
                    dirty_pages=0,
                    total_pages=page_count,
                    cumulative_delta_bytes=cum_delta,
                    base_payload_bytes=self._base_payload_bytes,
                    max_deltas=self.MAX_DELTAS_PER_EPOCH,
                    dirty_ratio_threshold=self.DIRTY_PAGE_RATIO_THRESHOLD,
                    delta_size_ratio=self.DELTA_CUMULATIVE_SIZE_RATIO,
                    delta_size_min_bytes=self.DELTA_CUMULATIVE_SIZE_MIN_BYTES,
                )
                in_active_tx = getattr(self.db, "_batch_depth", 0) > 0 or getattr(self.db, "_tx_depth", 0) > 0
                needs_vacuum = pre_base and (
                    (page_count > 0 and (freelist_count / page_count) >= self.VACUUM_FREELIST_RATIO_THRESHOLD)
                    or (page_size != DEFAULT_PAGE_SIZE)
                )
                if needs_vacuum and not in_active_tx:
                    if conn.in_transaction:
                        conn.commit()
                    if page_size != DEFAULT_PAGE_SIZE:
                        conn.execute(f"PRAGMA page_size = {DEFAULT_PAGE_SIZE}")
                    conn.execute("VACUUM")
                    page_size = int(conn.execute("PRAGMA page_size").fetchone()[0])
                    vacuumed = True

                epoch_row = conn.execute("PRAGMA user_version").fetchone()
                next_wal_epoch = (int(epoch_row[0]) if epoch_row else 0) + 1
                conn.execute(f"PRAGMA user_version = {next_wal_epoch}")
                if conn.in_transaction and getattr(self.db, "_batch_depth", 0) == 0:
                    conn.commit()
                if hasattr(self.db, "transaction_logger"):
                    self.db.transaction_logger.rotate(epoch=next_wal_epoch)
                captured_change_marker = self._read_change_marker(conn)
                conn.backup(temp_conn)

            self._prepare_snapshot_temp_conn(temp_conn)
            raw_bytes = temp_conn.serialize(name="main")
        finally:
            temp_conn.close()

        target_sha256 = hashlib.sha256(raw_bytes).digest()
        cum_delta = sum(s for _g, _m, s in self._epoch_delta_refs)
        total_pages = len(raw_bytes) // page_size
        can_diff = (
            self.ENABLE_INCREMENTAL_SYNC
            and self._current_epoch_id is not None
            and self._synced_db_sha256 is not None
            and self._synced_page_size == page_size
            and len(self._synced_page_hashes) > 0
        )
        dirty_indices: list[int] = []
        dirty_pages: list[bytes] = []
        new_hashes: list[bytes] = []
        dirty_count = total_pages
        if can_diff:
            dirty_indices, dirty_pages, new_hashes = diff_pages(self._synced_page_hashes, raw_bytes, page_size)
            dirty_count = len(dirty_indices)

        publish_base, reason = should_publish_base(
            enable_incremental=self.ENABLE_INCREMENTAL_SYNC,
            force_base=force_base,
            current_epoch_id=self._current_epoch_id,
            current_seq=self._current_seq,
            base_group_id=self._base_msg_ref[0] if self._base_msg_ref else None,
            target_group_id=group_id,
            page_size=page_size,
            synced_page_size=self._synced_page_size,
            dirty_pages=dirty_count,
            total_pages=total_pages,
            cumulative_delta_bytes=cum_delta,
            base_payload_bytes=self._base_payload_bytes,
            max_deltas=self.MAX_DELTAS_PER_EPOCH,
            dirty_ratio_threshold=self.DIRTY_PAGE_RATIO_THRESHOLD,
            delta_size_ratio=self.DELTA_CUMULATIVE_SIZE_RATIO,
            delta_size_min_bytes=self.DELTA_CUMULATIVE_SIZE_MIN_BYTES,
        )

        custom_pw = getattr(self.shared_state, "db_encryption_password", None)
        key = cr.generate_cloud_db_key(str(api_id), custom_pw)
        env_flags = FLAG_CUSTOM_PASSWORD if custom_pw else 0
        if not self.ENABLE_INCREMENTAL_SYNC:
            return {
                "mode": "legacy",
                "reason": reason,
                "caption": self.SNAPSHOT_TAG,
                "encrypted": cr.encrypt(gzip.compress(raw_bytes, compresslevel=3), key),
                "raw_bytes": raw_bytes,
                "page_size": page_size,
                "total_pages": total_pages,
                "dirty_pages": total_pages,
                "epoch_id": None,
                "seq": 0,
                "target_sha256": target_sha256,
                "page_hashes": [],
                "change_marker": captured_change_marker,
                "vacuumed": vacuumed,
            }

        if publish_base:
            epoch_id = generate_epoch_id()
            seq = 0
            envelope = encode_base_envelope(
                raw_bytes, epoch_id=epoch_id, seq=0, page_size=page_size, flags=env_flags
            )
            page_hashes = new_hashes if new_hashes else compute_page_hashes(raw_bytes, page_size)
            caption = format_snapshot_caption(
                self.SNAPSHOT_TAG,
                kind=KIND_BASE,
                epoch_id=epoch_id,
                seq=0,
                password_protected=bool(custom_pw),
            )
            mode = "base"
        else:
            assert self._current_epoch_id is not None and self._synced_db_sha256 is not None
            epoch_id = self._current_epoch_id
            seq = self._current_seq + 1
            envelope = pack_delta_envelope(
                raw_bytes,
                epoch_id=epoch_id,
                seq=seq,
                prev_sha256=self._synced_db_sha256,
                dirty_indices=dirty_indices,
                dirty_pages=dirty_pages,
                target_pages=total_pages,
                page_size=page_size,
                flags=env_flags,
            )
            page_hashes = new_hashes
            caption = format_snapshot_caption(
                self._resolve_delta_tag(),
                kind=KIND_DELTA,
                epoch_id=epoch_id,
                seq=seq,
                password_protected=bool(custom_pw),
            )
            mode = "delta"

        return {
            "mode": mode,
            "reason": reason,
            "caption": caption,
            "encrypted": cr.encrypt(envelope, key),
            "raw_bytes": raw_bytes,
            "page_size": page_size,
            "total_pages": total_pages,
            "dirty_pages": dirty_count,
            "epoch_id": epoch_id,
            "seq": seq,
            "target_sha256": target_sha256,
            "page_hashes": page_hashes,
            "change_marker": captured_change_marker,
            "vacuumed": vacuumed,
        }

    async def _run_compaction_gc(
        self,
        client,
        group_id: int,
        new_msg_id: int,
        *,
        purge_all_previous: bool = False,
    ) -> None:
        new_ref = (group_id, new_msg_id)
        old_base_ref = self._base_msg_ref
        prev_base_ref = self._prev_base_msg_ref
        old_delta_refs = list(self._epoch_delta_refs)

        if purge_all_previous:
            # Password rotation: delete every previous Base and Delta, keeping only the new Base.
            purge_sets: dict[int, set[int]] = {}
            for ref in (old_base_ref, prev_base_ref):
                if ref is not None and ref != new_ref:
                    purge_sets.setdefault(ref[0], set()).add(ref[1])
            for gid, mid, _size in old_delta_refs:
                if (gid, mid) != new_ref:
                    purge_sets.setdefault(gid, set()).add(mid)
            deletions_by_group = {gid: sorted(ids) for gid, ids in purge_sets.items() if ids}
            next_prev_base_ref: Optional[tuple[int, int]] = None
        else:
            gc_plan = plan_compaction_gc(
                new_base_ref=new_ref,
                old_base_ref=old_base_ref,
                prev_base_ref=prev_base_ref,
                old_delta_refs=old_delta_refs,
            )
            deletions_by_group = gc_plan.deletions_by_group
            next_prev_base_ref = gc_plan.next_prev_base_ref

        self._base_msg_ref = new_ref
        self._prev_base_msg_ref = next_prev_base_ref
        self._epoch_delta_refs = []

        for gid, ids in deletions_by_group.items():
            for i in range(0, len(ids), 100):
                batch = ids[i : i + 100]
                await self._invoke_tg_op(lambda g=gid, b=batch: client.delete_messages(g, b))  # type: ignore[misc]

        if purge_all_previous or not self._clutter_cleaned:
            self._clutter_cleaned = True
            target_groups = self._collect_group_ids(group_id) if purge_all_previous else [group_id]
            for scan_gid in target_groups:
                if purge_all_previous:
                    keep_ids = {new_ref[1]} if scan_gid == new_ref[0] else set()
                else:
                    keep_ids = {
                        ref[1] for ref in (self._base_msg_ref, self._prev_base_msg_ref) if ref and ref[0] == scan_gid
                    }
                orphan_ids: set[int] = set()
                for search_tag in (self.SNAPSHOT_TAG, self._resolve_delta_tag()):
                    if not search_tag:
                        continue
                    old_msgs = await self._restore_helper.fetch_search_messages(
                        client, scan_gid, limit=25, search=search_tag
                    )
                    for m in old_msgs:
                        search_msg_id = getattr(m, "id", None)
                        if not isinstance(search_msg_id, int) or search_msg_id in keep_ids:
                            continue
                        # Never delete messages newer than the known high-water mark written in a race window.
                        if scan_gid == new_ref[0]:
                            is_older = not isinstance(new_msg_id, int) or search_msg_id < new_msg_id
                        else:
                            is_older = search_msg_id <= self._last_known_msg_id_by_group.get(scan_gid, 0)
                        if is_older:
                            orphan_ids.add(search_msg_id)
                if orphan_ids:
                    sorted_orphans = sorted(orphan_ids)
                    for i in range(0, len(sorted_orphans), 100):
                        batch = sorted_orphans[i : i + 100]
                        await self._invoke_tg_op(lambda g=scan_gid, b=batch: client.delete_messages(g, b))  # type: ignore[misc]

    async def sync_db_to_cloud(
        self,
        client,
        group_id: int,
        api_id: int,
        *,
        force_base: bool = False,
        purge_old_bases: bool = False,
    ) -> bool:
        """Upload a TDDB v1 BASE or PAGE_DELTA snapshot with Pre-Push Guard and two-phase safe GC."""
        if getattr(self.shared_state, "db_locked", False):
            self._logger.info("Skipping %s cloud sync: cloud database is locked.", self.DB_LABEL)
            return False
        if not client or not group_id or not api_id or self._remote_conflict_detected:
            return False
        if utils.is_client_disconnected(client):
            self._logger.warning("Skipping %s cloud sync: Telegram client is disconnected.", self.DB_LABEL)
            return False

        async with self._lock:
            try:
                sync_mgr = getattr(self.db, "sync_manager", None)
                current_force_base = force_base
                while True:
                    started_at = time.monotonic()
                    self._sync_pending = False
                    if utils.is_client_disconnected(client):
                        self._logger.warning("Skipping %s cloud sync: Telegram client is disconnected.", self.DB_LABEL)
                        return False
                    if await self._check_pre_push_conflict(client, group_id):
                        return False

                    sync_seq = getattr(sync_mgr, "_change_seq", None) if sync_mgr is not None else None
                    if (
                        not current_force_base
                        and self.ENABLE_INCREMENTAL_SYNC
                        and self._synced_db_sha256 is not None
                        and self._last_synced_change_marker is not None
                        and not self._has_wal_bak_file()
                    ):
                        with self.db._db_lock:
                            cur_conn = getattr(self.db, "_connection", None)
                            if (
                                cur_conn is not None
                                and self._read_change_marker(cur_conn) == self._last_synced_change_marker
                            ):
                                if sync_mgr is not None and hasattr(sync_mgr, "mark_synced"):
                                    sync_mgr.mark_synced(sync_seq)
                                self._log_health_event(logging.DEBUG, "db_snapshot_sync", mode="noop")
                                if not getattr(self, "_sync_pending", False):
                                    break
                                continue

                    bundle = await asyncio.to_thread(
                        self._capture_and_encode_sync, group_id, api_id, current_force_base
                    )
                    if bundle is None:
                        self._logger.error("%s integrity check failed. Aborting cloud sync.", self.DB_LABEL)
                        return False
                    current_force_base = False

                    enc_payload: bytes = bundle["encrypted"]
                    enc_caption: str = bundle["caption"]

                    def _send_snapshot(_data: bytes = enc_payload, _cap: str = enc_caption):
                        file_obj = io.BytesIO(_data)
                        file_obj.name = f"{self.SNAPSHOT_FILENAME_PREFIX}_{int(time.time())}.bin"
                        return client.send_file(group_id, file=file_obj, caption=_cap)

                    msg = await self._invoke_tg_op(_send_snapshot)
                    elapsed_ms = round((time.monotonic() - started_at) * 1000.0, 2)
                    self._logger.info(
                        "%s %s snapshot uploaded (Msg ID: %s, dirty=%d/%d, bytes=%d).",
                        self.DB_LABEL,
                        bundle["mode"],
                        msg.id,
                        bundle["dirty_pages"],
                        bundle["total_pages"],
                        len(enc_payload),
                    )

                    if self.CACHE_SCOPE and bundle["epoch_id"] is not None:
                        await asyncio.to_thread(
                            write_cached_snapshot,
                            self.CACHE_SCOPE,
                            int(api_id),
                            bundle["epoch_id"],
                            bundle["seq"],
                            bundle["raw_bytes"],
                            page_size=bundle["page_size"],
                        )
                    if hasattr(self.db, "transaction_logger"):
                        await asyncio.to_thread(self.db.transaction_logger.clear)
                    if sync_mgr is not None and hasattr(sync_mgr, "mark_synced"):
                        sync_mgr.mark_synced(sync_seq)

                    self._synced_page_hashes = bundle["page_hashes"]
                    self._synced_db_sha256 = bundle["target_sha256"]
                    self._synced_page_size = bundle["page_size"]
                    self._last_synced_change_marker = bundle["change_marker"]
                    self._current_epoch_id = bundle["epoch_id"]
                    self._current_seq = bundle["seq"]
                    self._last_snapshot_msg_id = msg.id
                    self._last_snapshot_group_id = group_id
                    if isinstance(msg.id, int) and msg.id > self._last_known_msg_id_by_group.get(group_id, 0):
                        self._last_known_msg_id_by_group[group_id] = msg.id

                    try:
                        if bundle["mode"] in ("base", "legacy"):
                            self._base_payload_bytes = len(enc_payload)
                            await self._run_compaction_gc(
                                client, group_id, msg.id, purge_all_previous=purge_old_bases
                            )
                        else:
                            self._epoch_delta_refs.append((group_id, msg.id, len(enc_payload)))
                    except Exception:
                        self._logger.warning("Failed to clean up old %s snapshots.", self.DB_LABEL, exc_info=True)

                    self._log_health_event(
                        logging.INFO,
                        "db_snapshot_sync",
                        mode=bundle["mode"],
                        reason=bundle["reason"],
                        epoch_id=f"{bundle['epoch_id']:016x}" if bundle["epoch_id"] else None,
                        seq=bundle["seq"],
                        total_pages=bundle["total_pages"],
                        dirty_pages=bundle["dirty_pages"],
                        raw_bytes=len(bundle["raw_bytes"]),
                        uploaded_bytes=len(enc_payload),
                        elapsed_ms=elapsed_ms,
                        vacuumed=bundle["vacuumed"],
                    )
                    if not getattr(self, "_sync_pending", False):
                        break
                return True
            except ConnectionError as exc:
                if (
                    utils.is_client_disconnected(client)
                    or "cannot send requests while disconnected" in str(exc).lower()
                ):
                    self._logger.warning(
                        "Deferred %s cloud sync: Telegram client disconnected (%s).", self.DB_LABEL, exc
                    )
                else:
                    self._logger.error("Failed to sync %s to cloud: %s", self.DB_LABEL, exc, exc_info=True)
                return False
            except Exception as exc:
                self._logger.error("Failed to sync %s to cloud: %s", self.DB_LABEL, exc, exc_info=True)
                return False
