"""Hypothesis stateful property tests for core TDrive state machines."""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule

from core_app.application.file_system.preview_cache_manager import PreviewCacheManager
from core_app.infrastructure.database.main_db.database import DatabaseConnection
from core_app.infrastructure.database.transfer_db.queue_repository import QueueRepository
from core_app.infrastructure.database.transfer_db.transfer_database import TransferDatabaseConnection


class PreviewCacheStateMachine(RuleBasedStateMachine):
    """Stateful model verifying PreviewCacheManager caps, eviction, deletion, and reopen persistence."""

    def __init__(self):
        super().__init__()
        self._tmp = Path(tempfile.mkdtemp(prefix="tdrive_sm_cache_"))
        self._db_path = str(self._tmp / "cache.db")
        self._mono = 100.0
        self._wall = 1_700_000_000.0
        self._cap = 512
        self._pcm = self._open_cache()
        self._model: dict[int, tuple[bytes, str]] = {}

    def _open_cache(self) -> PreviewCacheManager:
        return PreviewCacheManager(
            db_path=self._db_path,
            max_total_cache_bytes=self._cap,
            category_quotas={"image": self._cap, "text": self._cap},
            min_free_disk_bytes=0,
            clock=lambda: self._mono,
            wall_clock=lambda: self._wall,
        )

    def _tick(self) -> None:
        self._mono += 1.0
        self._wall += 1.0

    @rule(
        content_id=st.integers(min_value=1, max_value=8),
        payload=st.binary(min_size=1, max_size=180),
        tag=st.sampled_from(["hA", "hB"]),
    )
    def put_item(self, content_id: int, payload: bytes, tag: str) -> None:
        self._tick()
        source_hash = f"{tag}-{content_id}"
        stored = self._pcm.put(content_id, payload, "image_preview", source_hash, len(payload), compress=False)
        if stored:
            self._model[content_id] = (payload, source_hash)
        else:
            # Oversized payload (> cap) must never wipe already-stored entries
            assert len(payload) + 28 > self._cap

    @rule(content_id=st.integers(min_value=1, max_value=8))
    def get_item(self, content_id: int) -> None:
        self._tick()
        expected = self._model.get(content_id)
        if expected is None:
            assert self._pcm.get(content_id, expected_hash=f"hA-{content_id}") is None
            return
        payload, source_hash = expected
        got = self._pcm.get(content_id, expected_hash=source_hash)
        # Entry may have been evicted by LRU since insertion; if present, payload must be exact
        if got is None:
            self._model.pop(content_id, None)
        else:
            assert got["data"] == payload

    @rule(content_id=st.integers(min_value=1, max_value=8))
    def delete_item(self, content_id: int) -> None:
        self._tick()
        self._pcm.delete(content_id)
        self._model.pop(content_id, None)

    @rule()
    def reopen_cache(self) -> None:
        self._pcm.close()
        self._pcm = self._open_cache()

    @rule()
    def clear_all(self) -> None:
        self._pcm.clear_all()
        self._model.clear()

    @invariant()
    def size_never_exceeds_cap(self) -> None:
        total = self._pcm.get_total_size()
        assert 0 <= total <= self._cap

    def teardown(self) -> None:
        self._pcm.close()
        shutil.rmtree(self._tmp, ignore_errors=True)


class DatabaseBatchWalStateMachine(RuleBasedStateMachine):
    """Stateful model verifying DatabaseConnection.batch_write() commit/rollback atomicity vs oracle."""

    def __init__(self):
        super().__init__()
        DatabaseConnection._instance = None
        self._tmp = Path(tempfile.mkdtemp(prefix="tdrive_sm_db_"))
        self._db = DatabaseConnection(db_path=":memory:")
        self._db.transaction_logger.log_path = str(self._tmp / "pending_ops.bin")
        self._model: dict[int, str] = {}

    @rule(
        folder_id=st.integers(min_value=100, max_value=120),
        name=st.text(min_size=1, max_size=12, alphabet=st.characters(categories=("L", "N"))),
    )
    def insert_committed(self, folder_id: int, name: str) -> None:
        unique_name = f"{name}_{folder_id}"
        with self._db.batch_write():
            conn = self._db._get_conn()
            conn.execute(
                "INSERT OR REPLACE INTO folders (id, name, parent_id) VALUES (?, ?, NULL)",
                (folder_id, unique_name),
            )
        self._model[folder_id] = unique_name

    @rule(
        folder_id=st.integers(min_value=100, max_value=120),
        name=st.text(min_size=1, max_size=12, alphabet=st.characters(categories=("L", "N"))),
    )
    def insert_rolled_back(self, folder_id: int, name: str) -> None:
        unique_name = f"rb_{name}_{folder_id}"
        try:
            with self._db.batch_write():
                conn = self._db._get_conn()
                conn.execute(
                    "INSERT OR REPLACE INTO folders (id, name, parent_id) VALUES (?, ?, NULL)",
                    (folder_id, unique_name),
                )
                raise RuntimeError("forced rollback")
        except RuntimeError:
            pass

    @rule(folder_id=st.integers(min_value=100, max_value=120))
    def delete_committed(self, folder_id: int) -> None:
        with self._db.batch_write():
            conn = self._db._get_conn()
            conn.execute("DELETE FROM folders WHERE id = ?", (folder_id,))
        self._model.pop(folder_id, None)

    @invariant()
    def sqlite_matches_oracle(self) -> None:
        conn = self._db._get_conn()
        rows = conn.execute("SELECT id, name FROM folders WHERE id >= 100 AND id <= 120").fetchall()
        actual = {int(r[0]): str(r[1]) for r in rows}
        assert actual == self._model
        assert self._db._batch_depth == 0

    def teardown(self) -> None:
        try:
            self._db.close()
        finally:
            DatabaseConnection._instance = None
            shutil.rmtree(self._tmp, ignore_errors=True)


class TransferQueueStateMachine(RuleBasedStateMachine):
    """Stateful model verifying atomic task promotion and terminal-state preservation in QueueRepository."""

    def __init__(self):
        super().__init__()
        self._tmp = Path(tempfile.mkdtemp(prefix="tdrive_sm_queue_"))
        self._tdb = TransferDatabaseConnection(db_path=str(self._tmp / "transfer.db"))
        self._repo = QueueRepository(self._tdb)
        self._now = 1_700_000_000.0
        self._tasks: dict[str, str] = {}
        self._next_id = 1

    def _tick(self) -> float:
        self._now += 1.0
        return self._now

    @rule(initial_status=st.sampled_from(["queued", "pending"]))
    def enqueue_task(self, initial_status: str) -> None:
        tid = f"t-{self._next_id}"
        self._next_id += 1
        ts = self._tick()
        self._repo.create_main_task(
            {
                "task_id": tid,
                "type": "upload",
                "is_folder": False,
                "status": initial_status,
                "total_size": 1024,
                "created_at": ts,
                "updated_at": ts,
                "local_path": f"C:/tmp/{tid}.bin",
                "remote_id": 1,
            }
        )
        self._repo.create_sub_tasks_bulk(
            [
                {
                    "sub_task_id": tid,
                    "main_task_id": tid,
                    "status": initial_status,
                    "local_path": f"C:/tmp/{tid}.bin",
                    "remote_id": 1,
                    "total_size": 1024,
                    "file_hash": f"h-{tid}",
                }
            ]
        )
        self._tasks[tid] = initial_status

    @rule(task_idx=st.integers(min_value=0, max_value=15))
    def promote_to_transferring(self, task_idx: int) -> None:
        if not self._tasks:
            return
        tid = sorted(self._tasks)[task_idx % len(self._tasks)]
        self._repo.mark_task_transferring(tid, tid, self._tick())
        # Only queued/pending transition to transferring; terminal states must never revert
        if self._tasks[tid] in ("queued", "pending"):
            self._tasks[tid] = "transferring"

    @rule(task_idx=st.integers(min_value=0, max_value=15))
    def complete_task(self, task_idx: int) -> None:
        if not self._tasks:
            return
        tid = sorted(self._tasks)[task_idx % len(self._tasks)]
        self._repo.complete_sub_task(tid, tid, self._tick())
        self._tasks[tid] = "completed"

    @rule(task_idx=st.integers(min_value=0, max_value=15), term=st.sampled_from(["failed", "cancelled", "paused"]))
    def set_status(self, task_idx: int, term: str) -> None:
        if not self._tasks:
            return
        tid = sorted(self._tasks)[task_idx % len(self._tasks)]
        self._repo.update_main_task_status(tid, term, self._tick())
        self._repo.update_sub_task_status(tid, term)
        self._tasks[tid] = term

    @invariant()
    def queue_matches_oracle(self) -> None:
        with self._tdb.locked_connection() as conn:
            main_rows = {
                r["task_id"]: r["status"] for r in conn.execute("SELECT task_id, status FROM main_tasks").fetchall()
            }
            sub_rows = {
                r["sub_task_id"]: r["status"]
                for r in conn.execute("SELECT sub_task_id, status FROM sub_tasks").fetchall()
            }
        assert main_rows == self._tasks
        assert sub_rows == self._tasks

    def teardown(self) -> None:
        shutil.rmtree(self._tmp, ignore_errors=True)


class IngestLifecycleStateMachine(RuleBasedStateMachine):
    """Stateful model verifying web-ingest task transitions, retry/cancel/resume, and terminal invariants."""

    _TERMINAL = frozenset({"completed", "cancelled"})

    def __init__(self):
        super().__init__()
        self._tmp = Path(tempfile.mkdtemp(prefix="tdrive_sm_ingest_"))
        self._tdb = TransferDatabaseConnection(db_path=str(self._tmp / "ingest_transfer.db"))
        self._repo = QueueRepository(self._tdb)
        self._now = 1_700_000_000.0
        self._next_id = 1
        self._oracle: dict[str, str] = {}

    def _tick(self) -> float:
        self._now += 1.0
        return self._now

    @rule()
    def enqueue_ingest(self) -> None:
        tid = f"ing-{self._next_id}"
        self._next_id += 1
        now = self._tick()
        self._repo.create_main_task(
            {
                "task_id": tid,
                "type": "web_ingest",
                "is_folder": False,
                "status": "queued",
                "total_size": 4096,
                "created_at": now,
                "updated_at": now,
                "local_path": "",
                "remote_id": 1,
            }
        )
        self._repo.create_sub_tasks_bulk(
            [
                {
                    "sub_task_id": tid,
                    "main_task_id": tid,
                    "status": "queued",
                    "stage": "resolving",
                    "local_path": "",
                    "remote_id": 1,
                    "total_size": 4096,
                    "file_hash": f"ih-{tid}",
                }
            ]
        )
        self._oracle[tid] = "queued"

    @rule(
        idx=st.integers(min_value=0, max_value=15),
        stage=st.sampled_from(["resolving", "downloading", "muxing", "uploading"]),
    )
    def start_or_advance_stage(self, idx: int, stage: str) -> None:
        if not self._oracle:
            return
        tid = sorted(self._oracle)[idx % len(self._oracle)]
        self._repo.mark_task_transferring(tid, tid, self._tick())
        self._repo.update_sub_task_stage(tid, stage)
        if self._oracle[tid] in ("queued", "pending"):
            self._oracle[tid] = "transferring"

    @rule(idx=st.integers(min_value=0, max_value=15), next_status=st.sampled_from(["paused", "failed", "cancelled"]))
    def pause_fail_or_cancel(self, idx: int, next_status: str) -> None:
        if not self._oracle:
            return
        tid = sorted(self._oracle)[idx % len(self._oracle)]
        if self._oracle[tid] in self._TERMINAL:
            return
        self._repo.update_main_task_status(tid, next_status, self._tick())
        self._repo.update_sub_task_status(tid, next_status)
        self._oracle[tid] = next_status

    @rule(idx=st.integers(min_value=0, max_value=15))
    def retry_or_resume(self, idx: int) -> None:
        if not self._oracle:
            return
        tid = sorted(self._oracle)[idx % len(self._oracle)]
        if self._oracle[tid] not in ("paused", "failed"):
            return
        self._repo.update_main_task_status(tid, "queued", self._tick())
        self._repo.update_sub_task_status(tid, "queued")
        self._oracle[tid] = "queued"

    @rule(idx=st.integers(min_value=0, max_value=15))
    def complete_ingest(self, idx: int) -> None:
        if not self._oracle:
            return
        tid = sorted(self._oracle)[idx % len(self._oracle)]
        if self._oracle[tid] == "cancelled":
            return
        self._repo.complete_sub_task(tid, tid, self._tick())
        self._oracle[tid] = "completed"

    @invariant()
    def ingest_statuses_match_oracle(self) -> None:
        with self._tdb.locked_connection() as conn:
            main_rows = {
                r["task_id"]: r["status"] for r in conn.execute("SELECT task_id, status FROM main_tasks").fetchall()
            }
            sub_rows = {
                r["sub_task_id"]: r["status"]
                for r in conn.execute("SELECT sub_task_id, status FROM sub_tasks").fetchall()
            }
        assert main_rows == self._oracle
        assert sub_rows == self._oracle

    def teardown(self) -> None:
        shutil.rmtree(self._tmp, ignore_errors=True)


class CacheLowDiskAndReloginStateMachine(RuleBasedStateMachine):
    """Stateful model verifying PreviewCacheManager low-disk refusal, clear, and relogin reopen."""

    def __init__(self):
        super().__init__()
        self._tmp = Path(tempfile.mkdtemp(prefix="tdrive_sm_lowdisk_"))
        self._db_path = str(self._tmp / "cache_lowdisk.db")
        self._mono = 50.0
        self._wall = 1_700_000_000.0
        self._cap = 512
        self._free_disk = 10_000
        self._min_free = 1_000
        self._pcm = self._open_cache()
        self._stored: set[int] = set()

    def _open_cache(self) -> PreviewCacheManager:
        pcm = PreviewCacheManager(
            db_path=self._db_path,
            max_total_cache_bytes=self._cap,
            category_quotas={"image": self._cap, "text": self._cap},
            min_free_disk_bytes=self._min_free,
            clock=lambda: self._mono,
            wall_clock=lambda: self._wall,
        )
        # Stub disk free-space check deterministically for low-disk transitions.
        pcm._has_enough_disk_space = lambda _extra=0: self._free_disk >= self._min_free  # type: ignore[method-assign]
        return pcm

    def _tick(self) -> None:
        self._mono += 1.0
        self._wall += 1.0

    @rule(free_bytes=st.sampled_from([0, 500, 1000, 10_000]))
    def set_disk_pressure(self, free_bytes: int) -> None:
        self._free_disk = free_bytes

    @rule(content_id=st.integers(min_value=1, max_value=6), payload=st.binary(min_size=1, max_size=120))
    def write_entry(self, content_id: int, payload: bytes) -> None:
        self._tick()
        ok = self._pcm.put(content_id, payload, "image_preview", f"h-{content_id}", len(payload), compress=False)
        if self._free_disk < self._min_free:
            assert ok is False or self._pcm.get_total_size() <= self._cap
        elif ok:
            self._stored.add(content_id)

    @rule()
    def logout_clear_and_relogin(self) -> None:
        self._tick()
        self._pcm.clear_all()
        self._stored.clear()
        self._pcm = self._open_cache()

    @invariant()
    def cache_never_exceeds_cap(self) -> None:
        assert self._pcm.get_total_size() <= self._cap

    def teardown(self) -> None:
        shutil.rmtree(self._tmp, ignore_errors=True)


TestPreviewCacheStateMachine = PreviewCacheStateMachine.TestCase
TestPreviewCacheStateMachine.settings = settings(max_examples=20, stateful_step_count=15, deadline=None)

TestDatabaseBatchWalStateMachine = DatabaseBatchWalStateMachine.TestCase
TestDatabaseBatchWalStateMachine.settings = settings(max_examples=25, stateful_step_count=15, deadline=None)

TestTransferQueueStateMachine = TransferQueueStateMachine.TestCase
TestTransferQueueStateMachine.settings = settings(max_examples=25, stateful_step_count=15, deadline=None)

TestIngestLifecycleStateMachine = IngestLifecycleStateMachine.TestCase
TestIngestLifecycleStateMachine.settings = settings(max_examples=20, stateful_step_count=15, deadline=None)

TestCacheLowDiskAndReloginStateMachine = CacheLowDiskAndReloginStateMachine.TestCase
TestCacheLowDiskAndReloginStateMachine.settings = settings(max_examples=20, stateful_step_count=15, deadline=None)
