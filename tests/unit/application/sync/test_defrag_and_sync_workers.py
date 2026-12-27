"""
Unit tests for DefragWorker and SyncManager.
Tests start/stop/shutdown lifecycles, timer cleanup, queue processing,
system idle detection, and score threshold / FORCE_SYNC_SCORE logic.
"""

import pytest
import asyncio
from unittest.mock import MagicMock, AsyncMock

from core_app.application.file_system.defrag_worker import DefragWorker
from core_app.application.sync.sync_manager import SyncManager


@pytest.mark.asyncio
async def test_defrag_worker_lifecycle(web_bridge):
    shared_state = web_bridge.shared_state
    shared_state.loop = asyncio.get_running_loop()
    file_service = web_bridge.service._file_service
    worker = DefragWorker(shared_state, file_service)

    assert not worker.is_running
    worker.start()
    assert worker.is_running
    w_task, t_task = worker.worker_task, worker.timer_task
    assert w_task is not None
    assert t_task is not None

    worker.stop()
    await asyncio.gather(w_task, t_task, return_exceptions=True)
    assert not worker.is_running
    assert worker.worker_task is None
    assert worker.timer_task is None


@pytest.mark.asyncio
async def test_defrag_worker_evaluate_folders(web_bridge, monkeypatch):
    shared_state = web_bridge.shared_state
    shared_state.loop = asyncio.get_running_loop()
    # Exercise legacy folder-package defrag path when HealthMaintenanceService is absent.
    monkeypatch.setattr(shared_state, "health_service", None)
    file_service = web_bridge.service._file_service
    worker = DefragWorker(shared_state, file_service)

    worker.folder_repo = MagicMock()
    worker.folder_repo.get_fragmented_folders.return_value = [10, 20]
    worker.is_running = True
    worker.queue = asyncio.Queue()

    try:
        worker.evaluate_folders([10, 20, None])
        await asyncio.sleep(0.05)

        assert 10 in worker.queued_folders
        assert 20 in worker.queued_folders
    finally:
        worker.stop()


@pytest.mark.asyncio
async def test_defrag_worker_is_system_busy(web_bridge):
    shared_state = web_bridge.shared_state
    file_service = web_bridge.service._file_service
    worker = DefragWorker(shared_state, file_service)
    try:
        assert worker._is_system_busy() is False
    finally:
        worker.stop()


@pytest.mark.asyncio
async def test_defrag_worker_timer_loop_cancellation(web_bridge):
    shared_state = web_bridge.shared_state
    file_service = web_bridge.service._file_service
    worker = DefragWorker(shared_state, file_service)

    worker.is_running = True
    task = asyncio.create_task(worker._timer_loop())
    await asyncio.sleep(0.01)
    task.cancel()
    try:
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        worker.stop()


@pytest.mark.asyncio
async def test_sync_manager_lifecycle_and_debounce():
    sync = SyncManager()
    callback_mock = MagicMock()
    loop = asyncio.get_running_loop()

    sync.set_callback(callback_mock, loop)

    sync.add_change(5)
    assert sync._timer is not None

    sync._reset_debounce_timer()
    assert sync._timer is not None

    sync.stop()
    assert sync._timer is None
    assert sync._score == 0
    assert sync._sync_callback is None

    sync.shutdown()


@pytest.mark.asyncio
async def test_sync_manager_busy_mode_and_force_sync_score():
    sync = SyncManager()
    callback = AsyncMock()
    loop = asyncio.get_running_loop()
    sync.set_callback(callback, loop)

    sync.set_busy(True)
    assert sync._busy_count == 1

    sync.add_change(10)
    assert sync._score == 10

    sync.add_change(1000)
    assert sync._score == 0

    sync.set_busy(False)
    assert sync._busy_count == 0

    sync.stop()


@pytest.mark.asyncio
async def test_defrag_worker_is_system_busy_detects_transferring(web_bridge):
    from core_app.infrastructure.database.transfer_db.transfer_database import TransferDatabaseConnection

    shared_state = web_bridge.shared_state
    file_service = web_bridge.service._file_service
    worker = DefragWorker(shared_state, file_service)

    tdb = TransferDatabaseConnection()
    conn = tdb._get_conn()
    try:
        with conn:
            conn.execute(
                "INSERT INTO main_tasks (task_id, type, status, total_size) VALUES (?, ?, ?, ?)",
                ("defrag_busy_test", "upload", "transferring", 100),
            )
    finally:
        conn.close()

    try:
        assert worker._is_system_busy() is True
    finally:
        cleanup_conn = tdb._get_conn()
        try:
            with cleanup_conn:
                cleanup_conn.execute("DELETE FROM main_tasks WHERE task_id = ?", ("defrag_busy_test",))
        finally:
            cleanup_conn.close()
        worker.stop()


@pytest.mark.asyncio
async def test_defrag_worker_timer_loop_triggers_periodic_reevaluation(web_bridge):
    shared_state = web_bridge.shared_state
    file_service = web_bridge.service._file_service
    worker = DefragWorker(shared_state, file_service)
    worker.timer_interval = 0.01
    worker.is_running = True
    worker.folder_repo = MagicMock()
    worker.folder_repo.get_folder_tree.return_value = [{"id": 1}, {"id": 2}]
    reached_two = asyncio.Event()

    def _on_eval(folder_ids):
        if worker.evaluate_folders.call_count >= 2:
            reached_two.set()

    worker.evaluate_folders = MagicMock(side_effect=_on_eval)

    task = asyncio.create_task(worker._timer_loop())
    try:
        await asyncio.wait_for(reached_two.wait(), timeout=2.0)
        assert worker.evaluate_folders.call_count >= 2
        worker.evaluate_folders.assert_called_with([1, 2])
    finally:
        worker.is_running = False
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        worker.stop()
