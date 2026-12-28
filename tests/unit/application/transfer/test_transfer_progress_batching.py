"""Unit tests for TransferController progress batching and mandatory flush boundaries."""

from __future__ import annotations

import time
from unittest.mock import MagicMock

import pytest

from core_app.application.transfer.transfer_controller import TransferController
from core_app.infrastructure.database.transfer_db.queue_repository import QueueRepository
from core_app.infrastructure.database.transfer_db.transfer_database import TransferDatabaseConnection


def _make_controller(tmp_path) -> TransferController:
    db = TransferDatabaseConnection(db_path=str(tmp_path / "transfer_batch_test.db"))
    ctrl = TransferController.__new__(TransferController)
    ctrl.transfer_db = db
    ctrl.queue_repo = QueueRepository(db)
    ctrl._today_traffic = 0
    ctrl._unsaved_traffic = 0
    ctrl._traffic_save_threshold = 5 * 1024 * 1024
    ctrl._last_traffic_flush = time.monotonic()
    ctrl._last_date_str = ctrl._get_today_str()
    import threading

    ctrl._traffic_state_lock = threading.Lock()
    ctrl._progress_buffer_lock = threading.Lock()
    ctrl._pending_progress_entries = []
    ctrl._progress_flush_threshold = 10
    ctrl._progress_flush_interval = 0.5
    ctrl._last_progress_flush = time.monotonic()
    return ctrl


@pytest.mark.unit
class TestTransferProgressBatching:
    """Verify chunk progress buffering, batch SQLite commits, and mandatory pre-flush boundaries."""

    def test_buffers_until_threshold_then_commits_single_batch(self, tmp_path):
        ctrl = _make_controller(tmp_path)
        ctrl.add_upload_task("m1", "file.bin", 1, 1000)

        for part in range(1, 10):
            ctrl.update_progress("m1", "m1", part, (100 + part, f"h{part}"))

        # Below threshold (9 < 10) -> buffered in RAM, not yet committed
        assert len(ctrl._pending_progress_entries) == 9
        assert ctrl.queue_repo.get_completed_parts_details("m1") == []

        # 10th update triggers automatic single-batch flush
        ctrl.update_progress("m1", "m1", 10, (110, "h10"))
        assert ctrl._pending_progress_entries == []
        parts = ctrl.queue_repo.get_completed_parts_details("m1")
        assert len(parts) == 10
        assert parts[-1] == [10, 110, "h10"]

    def test_flush_triggered_on_interval_elapsed(self, tmp_path):
        ctrl = _make_controller(tmp_path)
        ctrl.add_upload_task("m2", "a.bin", 1, 100)

        ctrl._last_progress_flush = time.monotonic() - 1.0
        ctrl.update_progress("m2", "m2", 1, (201, "hh1"))
        assert ctrl._pending_progress_entries == []
        assert ctrl.queue_repo.get_completed_parts_details("m2") == [[1, 201, "hh1"]]

    def test_mandatory_flush_before_read_pause_and_complete(self, tmp_path):
        ctrl = _make_controller(tmp_path)
        ctrl.add_upload_task("m3", "b.bin", 1, 100)

        ctrl.update_progress("m3", "m3", 1, (301, "hp1"))
        assert len(ctrl._pending_progress_entries) == 1

        # mark_paused must flush first while preserving 'paused' terminal status afterward
        ctrl.mark_paused("m3", error_code="NET_ERR")
        assert ctrl._pending_progress_entries == []
        assert ctrl.queue_repo.get_main_task_status("m3") == "paused"
        assert ctrl.queue_repo.get_completed_parts_details("m3") == [[1, 301, "hp1"]]

        # Another buffered entry must not regress paused status on flush
        ctrl.update_progress("m3", "m3", 2, (302, "hp2"))
        task = ctrl.get_task("m3")
        assert task is not None
        assert ctrl._pending_progress_entries == []
        assert ctrl.queue_repo.get_main_task_status("m3") == "paused"
        assert len(ctrl.queue_repo.get_completed_parts_details("m3")) == 2

        # mark_sub_task_completed flushes buffered entries before finalizing
        ctrl.update_progress("m3", "m3", 3, (303, "hp3"))
        ctrl.mark_sub_task_completed("m3", "m3")
        assert ctrl._pending_progress_entries == []
        assert len(ctrl.queue_repo.get_completed_parts_details("m3")) == 3

    def test_failed_flush_requeues_entries_without_data_loss(self, tmp_path):
        ctrl = _make_controller(tmp_path)
        ctrl._pending_progress_entries = [("m4", "s4", 1, time.time(), 401, "errh")]
        ctrl.queue_repo.record_progress_parts_batch = MagicMock(side_effect=RuntimeError("disk full"))

        with pytest.raises(RuntimeError, match="disk full"):
            ctrl.flush_pending_progress()
        assert len(ctrl._pending_progress_entries) == 1
