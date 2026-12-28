"""Shared in-memory SQLite connection, transaction, batching, and lifecycle mixin."""

import contextlib
import logging
import sqlite3
import threading
from typing import TYPE_CHECKING, Any, Optional

from core_app.infrastructure.database.sync_port import SyncManagerPort

logger = logging.getLogger(__name__)


class InMemorySqliteMixin:
    """Reusable singleton helper mixin for in-memory SQLite stores with WAL and SyncManager."""

    _DB_LABEL: str = "main"
    _SAVEPOINT_PREFIX: str = "tdrive"

    if TYPE_CHECKING:
        _instance: Optional[Any]
        _connection: Optional[sqlite3.Connection]
        _db_lock: threading.RLock
        _batch_depth: int
        _pending_batch_score: int
        _savepoint_seq: int
        _initialized: bool
        sync_manager: Any

        def _init_db(self) -> None: ...

    def _wal_batch_ctx(self):
        tl = getattr(self, "transaction_logger", None)
        if tl is not None and hasattr(tl, "batch"):
            return tl.batch()
        return contextlib.nullcontext()

    def _get_conn(self, db_path: Optional[str] = None) -> sqlite3.Connection:
        """Return the singleton in-memory SQLite connection (or open a file connection if specified)."""
        if db_path and db_path != ":memory:":
            conn = sqlite3.connect(db_path, cached_statements=0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL;")
            return conn

        if self._connection is None:
            self._connection = sqlite3.connect(":memory:", check_same_thread=False, cached_statements=100)
            self._connection.row_factory = sqlite3.Row
            # Pin page_size before creating any tables so page-level diffs stay consistent across platforms.
            self._connection.execute("PRAGMA page_size = 4096")
            self._connection.execute("PRAGMA foreign_keys = ON")
            self._connection.execute("PRAGMA temp_store = MEMORY")
            self._connection.execute("PRAGMA cache_size = -16384")

        return self._connection

    @contextlib.contextmanager
    def locked_connection(self):
        """Acquire the database RLock and yield the active SQLite connection."""
        with self._db_lock:
            yield self._get_conn()

    @contextlib.contextmanager
    def transaction(self):
        """Execute a repository write unit atomically with WAL logging (SAVEPOINT inside batch_write)."""
        notify_tx = False
        tx_pending_score = 0
        sync_mgr = None
        try:
            with self._db_lock:
                conn = self._get_conn()
                if getattr(self, "_batch_depth", 0) > 0:
                    self._savepoint_seq = getattr(self, "_savepoint_seq", 0) + 1
                    sp_name = f"{self._SAVEPOINT_PREFIX}_sp_{self._savepoint_seq}"
                    conn.execute(f"SAVEPOINT {sp_name}")
                    try:
                        with self._wal_batch_ctx():
                            yield conn
                    except BaseException:
                        try:
                            conn.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                            conn.execute(f"RELEASE SAVEPOINT {sp_name}")
                        except sqlite3.Error as rb_err:
                            logger.warning(f"Savepoint rollback failed in {self._DB_LABEL} transaction: {rb_err}")
                        raise
                    conn.execute(f"RELEASE SAVEPOINT {sp_name}")
                else:
                    tx_depth = getattr(self, "_tx_depth", 0)
                    is_outer_tx = tx_depth == 0
                    if is_outer_tx:
                        self._pending_tx_score = 0
                        sync_mgr = getattr(self, "sync_manager", None)
                    self._tx_depth = tx_depth + 1
                    succeeded = False
                    try:
                        with self._wal_batch_ctx():
                            yield conn
                        if is_outer_tx:
                            conn.commit()
                        succeeded = True
                    except BaseException:
                        if is_outer_tx:
                            self._pending_tx_score = 0
                            try:
                                conn.rollback()
                            except sqlite3.Error as rb_err:
                                logger.warning(f"Rollback failed in {self._DB_LABEL} transaction: {rb_err}")
                        raise
                    finally:
                        self._tx_depth = max(0, getattr(self, "_tx_depth", 1) - 1)
                        if is_outer_tx:
                            tx_pending_score = getattr(self, "_pending_tx_score", 0) if succeeded else 0
                            self._pending_tx_score = 0
                            notify_tx = tx_pending_score > 0 and sync_mgr is not None
        finally:
            if notify_tx and sync_mgr is not None:
                sync_mgr.add_change(tx_pending_score)

    def set_sync_manager(self, sync_manager: SyncManagerPort) -> None:
        """Replace the attached sync manager under lock, stopping any previous instance."""
        prev = None
        with self._db_lock:
            current = getattr(self, "sync_manager", None)
            if current is not None and current is not sync_manager:
                prev = current
            self.sync_manager = sync_manager
        if prev is not None and hasattr(prev, "stop"):
            prev.stop()

    @contextlib.contextmanager
    def batch_write(self):
        """Coalesce WAL fsyncs and SyncManager notifications across bulk DB mutations."""
        notify_outer = False
        pending_score = 0
        sync_mgr = None
        try:
            with self._db_lock:
                is_outer = self._batch_depth == 0
                conn = self._get_conn()
                own_transaction = False
                sp_name: Optional[str] = None
                prev_score = self._pending_batch_score
                if is_outer:
                    sync_mgr = self.sync_manager
                    notify_outer = sync_mgr is not None
                    if sync_mgr is not None:
                        sync_mgr.set_busy(True)
                    self._pending_batch_score = 0
                    prev_score = 0
                    if not conn.in_transaction:
                        conn.execute("BEGIN IMMEDIATE")
                        own_transaction = True
                    else:
                        logger.error(
                            f"{self._DB_LABEL} batch_write entered with an active external transaction; isolating with SAVEPOINT."
                        )
                        self._savepoint_seq = getattr(self, "_savepoint_seq", 0) + 1
                        sp_name = f"{self._SAVEPOINT_PREFIX}_batch_sp_{self._savepoint_seq}"
                        conn.execute(f"SAVEPOINT {sp_name}")
                else:
                    self._savepoint_seq = getattr(self, "_savepoint_seq", 0) + 1
                    sp_name = f"{self._SAVEPOINT_PREFIX}_batch_sp_{self._savepoint_seq}"
                    conn.execute(f"SAVEPOINT {sp_name}")
                self._batch_depth += 1
                succeeded = False
                try:
                    with self._wal_batch_ctx():
                        yield
                    if is_outer and own_transaction:
                        self._get_conn().commit()
                    elif sp_name is not None:
                        self._get_conn().execute(f"RELEASE SAVEPOINT {sp_name}")
                    succeeded = True
                except BaseException:
                    if is_outer and own_transaction:
                        self._pending_batch_score = 0
                        try:
                            self._get_conn().rollback()
                        except sqlite3.Error as rb_err:
                            logger.warning(f"Rollback failed in {self._DB_LABEL} batch_write: {rb_err}")
                    elif sp_name is not None:
                        self._pending_batch_score = prev_score
                        try:
                            c = self._get_conn()
                            c.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                            c.execute(f"RELEASE SAVEPOINT {sp_name}")
                        except sqlite3.Error as rb_err:
                            logger.warning(f"Savepoint rollback failed in {self._DB_LABEL} batch_write: {rb_err}")
                    raise
                finally:
                    self._batch_depth = max(0, self._batch_depth - 1)
                    if is_outer:
                        pending_score = self._pending_batch_score if succeeded else 0
                        self._pending_batch_score = 0
        finally:
            # Notify SyncManager strictly outside _db_lock to prevent lock-order inversion.
            if notify_outer and sync_mgr is not None:
                try:
                    if pending_score > 0:
                        sync_mgr.add_change(pending_score)
                finally:
                    sync_mgr.set_busy(False)

    def _execute_write(self, cursor: sqlite3.Cursor, sql: str, params: tuple, score: int = 1):
        """Execute a write SQL statement with WAL logging and adaptive sync scoring."""
        sync_mgr = None
        with self._db_lock:
            cursor.execute(sql, params)
            tl = getattr(self, "transaction_logger", None)
            if tl is not None:
                tl.append(sql, params)
            if getattr(self, "_batch_depth", 0) > 0:
                self._pending_batch_score += score
            elif getattr(self, "_tx_depth", 0) > 0:
                self._pending_tx_score = getattr(self, "_pending_tx_score", 0) + score
            else:
                sync_mgr = getattr(self, "sync_manager", None)
        if sync_mgr is not None:
            sync_mgr.add_change(score)

    def run_integrity_check(self) -> bool:
        """Execute PRAGMA integrity_check to verify in-memory database health."""
        try:
            with self._db_lock:
                conn = self._get_conn()
                cursor = conn.cursor()
                cursor.execute("PRAGMA integrity_check;")
                rows = cursor.fetchall()
            if rows and len(rows) > 0:
                if str(rows[0][0]).lower() == "ok":
                    return True
                errors = [str(r[0]) for r in rows]
                logger.error(f"{self._DB_LABEL} database integrity check failed: {errors}")
                return False
            return False
        except Exception as exc:
            logger.error(f"Error during {self._DB_LABEL} database integrity check: {exc}")
            return False

    def close(self) -> None:
        """Flush buffered WAL batches and close the in-memory SQLite connection."""
        with self._db_lock:
            tl = getattr(self, "transaction_logger", None)
            if tl is not None and hasattr(tl, "flush_batch"):
                try:
                    tl.flush_batch()
                except Exception as exc:
                    logger.warning(f"Failed flushing {self._DB_LABEL} WAL batch during DB close: {exc}")
            if self._connection is not None:
                try:
                    self._connection.close()
                except Exception as exc:
                    logger.warning(f"Error closing {self._DB_LABEL} in-memory connection: {exc}")
                self._connection = None
            self._initialized = False
            if type(self)._instance is self:
                type(self)._instance = None

    def reset_in_memory_db(self) -> None:
        """Reset the in-memory database and clear WAL logs for account isolation on logout."""
        with self._db_lock:
            tl = getattr(self, "transaction_logger", None)
            if tl is not None and hasattr(tl, "reset_logs"):
                tl.reset_logs()
            if self._connection is not None:
                try:
                    self._connection.close()
                except Exception as exc:
                    logger.warning(f"Error closing {self._DB_LABEL} in-memory connection during reset: {exc}")
                self._connection = None
            self._batch_depth = 0
            self._pending_batch_score = 0
            self._init_db()
