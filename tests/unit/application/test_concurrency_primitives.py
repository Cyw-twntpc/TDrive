"""Deterministic concurrency tests using threading.Barrier/Event and asyncio.Event (no sleeps)."""

from __future__ import annotations

import asyncio
import threading

import pytest

from core_app.application.file_system.preview_cache_manager import PreviewCacheManager
from core_app.infrastructure.database.main_db.database import DatabaseConnection


class TestPreviewCacheConcurrency:
    """Barrier-synchronized stress tests verifying PreviewCacheManager lock & epoch safety."""

    def test_concurrent_put_get_and_evict_remain_consistent(self, tmp_path):
        # Arrange: small cap forces heavy eviction pressure across 6 synchronized workers
        pcm = PreviewCacheManager(
            db_path=str(tmp_path / "concurrent_cache.db"),
            max_total_cache_bytes=2048,
            category_quotas={"image": 2048},
        )
        worker_count = 6
        barrier = threading.Barrier(worker_count)
        errors: list[BaseException] = []

        def _worker(worker_id: int) -> None:
            try:
                barrier.wait(timeout=5.0)
                for step in range(12):
                    cid = worker_id * 100 + step
                    payload = f"payload-{worker_id}-{step}".encode("utf-8") * 4
                    h = f"hash-{worker_id}-{step}"
                    pcm.put(cid, payload, "image_preview", h, len(payload), compress=False)
                    got = pcm.get(cid, expected_hash=h)
                    if got is not None:
                        assert got["data"] == payload
                    if step % 4 == 0:
                        pcm.evict(incoming_size=1024)
            except BaseException as exc:  # pragma: no cover - captured for assertion
                errors.append(exc)

        try:
            # Act
            threads = [threading.Thread(target=_worker, args=(i,)) for i in range(worker_count)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10.0)
                assert not t.is_alive()

            # Assert
            assert errors == []
            assert pcm.get_total_size() <= 2048
        finally:
            pcm.close()

    def test_put_respects_mutation_epoch_on_clear_all(self, tmp_path):
        # Arrange: block disk write mid-flight while another thread calls clear_all()
        pcm = PreviewCacheManager(
            db_path=str(tmp_path / "epoch_cache.db"),
            max_total_cache_bytes=4096,
        )
        entered_write = threading.Event()
        allow_finish_write = threading.Event()
        orig_write = pcm._write_blob_atomic

        def _gated_write(abs_path: str, payload: bytes, tmp_path: str | None = None) -> None:
            entered_write.set()
            assert allow_finish_write.wait(timeout=5.0)
            orig_write(abs_path, payload, tmp_path=tmp_path)

        pcm._write_blob_atomic = _gated_write  # type: ignore[method-assign]
        result: list[bool] = []

        def _writer() -> None:
            result.append(pcm.put(42, b"stale-after-clear", "image_preview", "h42", 17, compress=False))

        try:
            # Act
            t = threading.Thread(target=_writer)
            t.start()
            assert entered_write.wait(timeout=5.0)
            pcm.clear_all()
            allow_finish_write.set()
            t.join(timeout=5.0)

            # Assert: clear_all() bumped mutation_epoch so stale write must abort cleanly
            assert result == [False]
            assert pcm.get(42, expected_hash="h42") is None
            assert pcm.get_total_size() == 0
        finally:
            pcm.close()


class TestDatabaseBatchWriteConcurrency:
    """Barrier/Event tests verifying DatabaseConnection.batch_write() rollback & lock serialization."""

    def test_concurrent_readers_never_observe_rolled_back_batch(self, in_memory_db):
        # Arrange
        db: DatabaseConnection = in_memory_db.main_db
        in_batch = threading.Event()
        release_abort = threading.Event()
        reader_seen_count: list[int] = []
        writer_failed = threading.Event()

        def _writer() -> None:
            try:
                with db.batch_write():
                    conn = db._get_conn()
                    conn.execute("INSERT INTO folders (id, name, parent_id) VALUES (?, ?, ?)", (9001, "ghost", None))
                    in_batch.set()
                    assert release_abort.wait(timeout=5.0)
                    raise RuntimeError("simulated mid-batch failure")
            except RuntimeError:
                writer_failed.set()

        def _reader() -> None:
            assert in_batch.wait(timeout=5.0)
            release_abort.set()
            assert writer_failed.wait(timeout=5.0)
            conn = db._get_conn()
            row = conn.execute("SELECT COUNT(*) FROM folders WHERE id = 9001").fetchone()
            reader_seen_count.append(int(row[0]))

        # Act
        wt = threading.Thread(target=_writer)
        rt = threading.Thread(target=_reader)
        wt.start()
        rt.start()
        wt.join(timeout=5.0)
        rt.join(timeout=5.0)

        # Assert
        assert writer_failed.is_set()
        assert reader_seen_count == [0]


class TestPrioritySemaphoreOrdering:
    """Event-driven asyncio tests verifying PrioritySemaphore reorder_waiters wakes prioritized tasks first."""

    @pytest.mark.asyncio
    async def test_higher_priority_waiter_acquires_first(self):
        from core_app.application.transfer.transfer_service import PrioritySemaphore

        # Arrange
        sem = PrioritySemaphore(1)
        await sem.acquire()
        order: list[str] = []
        low_started = asyncio.Event()
        high_started = asyncio.Event()

        async def _waiter(name: str, started: asyncio.Event) -> None:
            started.set()
            await sem.acquire()
            try:
                order.append(name)
            finally:
                sem.release()

        # Act: enqueue low first, then high, then reorder waiters before releasing slot
        t_low = asyncio.create_task(_waiter("low", low_started))
        t_low._tdrive_main_task_id = "task-low"  # type: ignore[attr-defined]
        await low_started.wait()
        await asyncio.sleep(0)

        t_high = asyncio.create_task(_waiter("high", high_started))
        t_high._tdrive_main_task_id = "task-high"  # type: ignore[attr-defined]
        await high_started.wait()
        await asyncio.sleep(0)

        reordered = sem.reorder_waiters(["task-high", "task-low"])
        sem.release()
        await asyncio.gather(t_low, t_high)

        # Assert
        assert reordered == 2
        assert order == ["high", "low"]
