"""
Unit tests for TransferService and TransferController.
Tests file upload/download registration, task control (cancel, pause, resume),
incomplete transfers retrieval, and zombie task resets.
"""

import pytest
import asyncio
from unittest.mock import MagicMock, AsyncMock, patch

from core_app.application.transfer.transfer_controller import TransferController
from core_app.core.errors import ErrorCode


@pytest.fixture
def transfer_controller(in_memory_db):
    tc = TransferController()
    tc.transfer_db = in_memory_db.transfer_db
    tc.queue_repo.db = in_memory_db.transfer_db
    return tc


@pytest.fixture
def transfer_service(web_bridge):
    service = web_bridge.service._transfer_service
    yield service
    service.shutdown()


def test_transfer_controller_task_lifecycle(transfer_controller):
    tc = transfer_controller

    tc.reset_zombie_tasks()

    tc.add_upload_task(
        task_id="up_task_1",
        file_path="/tmp/test.dat",
        parent_id=1,
        total_size=2048,
        is_folder=False,
        file_hash="hash_up_1",
    )

    tc.add_download_task(
        task_id="dl_task_1", db_id=10, save_path="/tmp/downloaded.dat", total_size=1024, is_folder=False
    )

    inc = tc.get_incomplete_transfers()
    assert inc is not None

    tc.mark_paused("up_task_1")
    task_info = tc.get_task("up_task_1")
    assert task_info is not None
    assert task_info.get("status") == "paused"

    tc.mark_resumed("up_task_1")
    task_info_res = tc.get_task("up_task_1")
    assert task_info_res.get("status") == "queued"

    tc.record_created_artifact("up_task_1", "file", 100)
    artifacts = tc.get_created_artifacts("up_task_1")
    assert len(artifacts) > 0

    tc.remove_task("up_task_1")
    assert tc.get_task("up_task_1") is None


@pytest.mark.asyncio
async def test_transfer_controller_traffic_stats(transfer_controller):
    tc = transfer_controller

    traffic_before = tc.get_today_traffic()
    await tc.update_transferred_bytes(1024)
    traffic_after = tc.get_today_traffic()
    assert traffic_after >= traffic_before + 1024

    tc.save_pending_traffic_stats()


@pytest.mark.asyncio
async def test_transfer_service_public_methods(transfer_service):
    ts = transfer_service

    cb = MagicMock()
    ts.set_refresh_callback(cb)

    ts.controller.add_upload_task(task_id="srv_task_1", file_path="/tmp/srv.dat", parent_id=1, total_size=4096)

    ts.pause_transfer("srv_task_1")
    cancel_res = ts.cancel_transfer("srv_task_1")
    assert cancel_res["success"] is True

    history_res = ts.remove_transfer_history("non_existent_task")
    assert history_res["success"] is True

    config = ts.get_transfer_config()
    assert "concurrencyLimit" in config
    ts.set_concurrency_limit(5)
    assert ts.concurrency_limit == 5

    with patch.object(ts.uploader, "start", new=AsyncMock(return_value={"success": True})):
        up_res = await ts.upload_files(1, [{"path": "/tmp/a.txt"}], cb)
        assert up_res["success"] is True

    with patch.object(ts.downloader, "start", new=AsyncMock(return_value={"success": True})):
        dl_res = await ts.download_items([{"id": 1}], "/tmp", cb)
        assert dl_res["success"] is True


def test_transfer_controller_mark_failed_persists_error_code(transfer_controller):
    """Verify mark_sub_task_failed and mark_failed persist error_code into QueueRepository."""
    tc = transfer_controller

    tc.add_upload_task(
        task_id="up_fail_single",
        file_path="/tmp/dup.mp3",
        parent_id=1,
        total_size=512,
        is_folder=False,
    )
    tc.mark_sub_task_failed("up_fail_single", "up_fail_single", ErrorCode.ITEM_ALREADY_EXISTS)
    single_info = tc.get_task("up_fail_single")
    assert single_info is not None
    assert single_info["status"] == "failed"
    assert single_info["error_message"] == ErrorCode.ITEM_ALREADY_EXISTS

    tc.add_upload_task(
        task_id="up_fail_main",
        file_path="/tmp/main.mp3",
        parent_id=1,
        total_size=1024,
        is_folder=False,
    )
    tc.mark_failed("up_fail_main", ErrorCode.TASK_FAILED)
    main_info = tc.get_task("up_fail_main")
    assert main_info is not None
    assert main_info["status"] == "failed"
    assert main_info["error_message"] == ErrorCode.TASK_FAILED


@pytest.mark.asyncio
async def test_transfer_controller_mark_failed_async_persists_error_code(transfer_controller):
    """Verify async failure helpers work against real QueueRepository."""
    tc = transfer_controller

    tc.add_upload_task(
        task_id="up_fail_folder",
        file_path="/tmp/album",
        parent_id=1,
        total_size=2048,
        is_folder=True,
    )
    tc.add_child_tasks_bulk(
        "up_fail_folder",
        {
            "sub_fail_1": {
                "file_path": "/tmp/album/Alone.mp3",
                "parent_id": 2,
                "total_size": 2048,
            }
        },
    )

    await tc.mark_sub_task_failed_async("up_fail_folder", "sub_fail_1", ErrorCode.ITEM_ALREADY_EXISTS)
    folder_info = tc.get_task("up_fail_folder")
    assert folder_info is not None
    assert folder_info["status"] == "failed"
    assert folder_info["error_message"] == ErrorCode.ITEM_ALREADY_EXISTS
    assert folder_info["child_tasks"]["sub_fail_1"]["status"] == "failed"

    tc.add_download_task(
        task_id="dl_fail_async",
        db_id=55,
        save_path="/tmp/dl.mp3",
        total_size=512,
        is_folder=False,
    )
    await tc.mark_failed_async("dl_fail_async", ErrorCode.TASK_FAILED)
    dl_info = tc.get_task("dl_fail_async")
    assert dl_info is not None
    assert dl_info["status"] == "failed"
    assert dl_info["error_message"] == ErrorCode.TASK_FAILED


def test_update_progress_never_regresses_completed_or_paused_task(transfer_controller):
    """Late chunk progress callbacks must not revert completed or paused status back to transferring."""
    tc = transfer_controller

    # Case 1: Completed task receives a late update_progress callback
    tc.add_upload_task(
        task_id="up_race_done",
        file_path="/tmp/done.bin",
        parent_id=1,
        total_size=1024,
        is_folder=False,
    )
    tc.mark_sub_task_completed("up_race_done", "up_race_done")
    tc.update_progress("up_race_done", "up_race_done", 1, [9001, "ph1"])
    done_info = tc.get_task("up_race_done")
    assert done_info is not None
    assert done_info["status"] == "completed"
    # Verify sub_tasks row itself stayed completed as well
    with tc.transfer_db._get_conn() as conn:
        sub_row = conn.execute("SELECT status FROM sub_tasks WHERE sub_task_id = ?", ("up_race_done",)).fetchone()
    assert sub_row is not None and sub_row["status"] == "completed"

    # Case 2: Paused task receives a late update_progress callback
    tc.add_upload_task(
        task_id="up_race_paused",
        file_path="/tmp/paused.bin",
        parent_id=1,
        total_size=1024,
        is_folder=False,
    )
    tc.mark_paused("up_race_paused")
    tc.update_progress("up_race_paused", "up_race_paused", 1, [9002, "ph2"])
    paused_info = tc.get_task("up_race_paused")
    assert paused_info is not None
    assert paused_info["status"] == "paused"


def test_reconcile_completed_uploads_promotes_stale_100pct_paused_upload(transfer_service, in_memory_db):
    """Startup get_incomplete_transfers promotes 100%-uploaded paused tasks persisted in main_db."""
    ts = transfer_service
    tc = ts.controller

    # Seed an already-uploaded file in main_db (folder_id=1 exists as root TDrive)
    file_hash = "hash_already_uploaded_100"
    ts.file_repo.add_file(
        folder_id=1,
        name="finished.mkv",
        modif_date_ts=1700000000.0,
        file_hash=file_hash,
        size=1024,
        map_msg_id=55555,
    )

    # Seed a stale upload task left in 'transferring'/'paused' at 100% chunks
    tc.add_upload_task(
        task_id="up_stale_100",
        file_path=r"C:\uploads\finished.mkv",
        parent_id=1,
        total_size=1024,
        is_folder=False,
        file_hash=file_hash,
    )
    tc.update_progress("up_stale_100", "up_stale_100", 1, [77777, "chunk_hash_1"])
    tc.reset_zombie_tasks()

    # Seed a genuinely incomplete paused task that is NOT yet in main_db
    tc.add_upload_task(
        task_id="up_genuinely_incomplete",
        file_path=r"C:\uploads\partial.mkv",
        parent_id=1,
        total_size=64 * 1024 * 1024,
        is_folder=False,
        file_hash="hash_partial",
    )
    tc.update_progress("up_genuinely_incomplete", "up_genuinely_incomplete", 1, [77778, "chunk_hash_p1"])
    tc.mark_paused("up_genuinely_incomplete")

    incomplete = ts.get_incomplete_transfers()
    assert incomplete["uploads"]["up_stale_100"]["status"] == "completed"
    assert incomplete["uploads"]["up_genuinely_incomplete"]["status"] == "paused"


@pytest.mark.asyncio
async def test_p2_midnight_traffic_rollover_flushes_yesterday_before_reset(transfer_service):
    """P2 3.3: Midnight date rollover persists yesterday's unflushed traffic to yesterday's DB row before zeroing today's counters."""
    tc = transfer_service.controller
    dates = ["2026-12-06"]
    tc._get_today_str = lambda: dates[0]
    tc._last_date_str = "2026-12-06"
    tc._today_traffic = 2048
    tc._unsaved_traffic = 2048

    # Roll midnight to 2026-12-07 on sync get_today_traffic()
    dates[0] = "2026-12-07"
    assert tc.get_today_traffic() == 0
    assert tc.queue_repo.get_traffic_by_date("2026-12-06") == 2048

    # Add traffic today, advance another day, verify update_transferred_bytes flushes prior day cleanly
    tc._today_traffic = 1024
    tc._unsaved_traffic = 1024
    dates[0] = "2026-12-08"
    await tc.update_transferred_bytes(512)
    assert tc.queue_repo.get_traffic_by_date("2026-12-07") == 1024
    assert tc.get_today_traffic() == 512


@pytest.mark.asyncio
async def test_priority_semaphore_dynamic_limit_decrease_then_increase_no_leak():
    from core_app.application.transfer.transfer_service import PrioritySemaphore

    sem = PrioritySemaphore(5)
    entered = asyncio.Event()
    release_first = asyncio.Event()

    async def holder(wait_evt):
        async with sem:
            if wait_evt is not None:
                wait_evt.set()
            await release_first.wait()

    # Hold 4 out of 5 permits
    h1 = asyncio.create_task(holder(entered))
    h2 = asyncio.create_task(holder(None))
    h3 = asyncio.create_task(holder(None))
    h4 = asyncio.create_task(holder(None))
    await entered.wait()
    await asyncio.sleep(0)

    # Decrease from 5 -> 2 while 4 are active, then immediately increase 2 -> 5
    sem.set_limit(2)
    sem.set_limit(5)

    # One spare permit must still be immediately usable without stealing
    fifth_ok = False

    async def fifth():
        nonlocal fifth_ok
        async with sem:
            fifth_ok = True

    await asyncio.wait_for(fifth(), timeout=1.0)
    assert fifth_ok is True

    release_first.set()
    await asyncio.gather(h1, h2, h3, h4)
    assert sem._in_use == 0
    assert sem._value == 5


def test_trigger_folder_refresh_from_worker_thread_uses_call_soon_threadsafe(transfer_service):
    ts = transfer_service
    fake_loop = MagicMock()
    fake_loop.is_running.return_value = True
    ts.shared_state.loop = fake_loop
    ts._last_refresh_time = 0
    ts.set_refresh_callback(MagicMock())

    # From a non-loop thread (no running loop here in sync test), dispatch via call_soon_threadsafe
    ts._trigger_folder_refresh([10])
    fake_loop.call_soon_threadsafe.assert_called_once()


def test_transfer_service_shutdown_pauses_active_tasks_instead_of_deleting(transfer_service):
    """TransferService.shutdown() pauses active transfers to preserve DB resume records."""
    ts = transfer_service
    ts.controller.add_upload_task(
        task_id="up_keep_pause",
        file_path="/tmp/keep.bin",
        parent_id=1,
        total_size=1024,
    )
    ts._active_sub_tasks["up_keep_pause"] = {"up_keep_pause"}

    ts.shutdown()
    task_info = ts.controller.get_task("up_keep_pause")
    assert task_info is not None
    assert task_info["status"] == "paused"


@pytest.mark.asyncio
async def test_priority_semaphore_reorder_and_waiter_cancellation_no_slot_leak():
    from core_app.application.transfer.transfer_service import PrioritySemaphore

    sem = PrioritySemaphore(1)
    await sem.acquire()

    order = []
    ready_to_reorder = asyncio.Event()
    waiters_count = 0

    async def waiter(tid: str, mark_ready: bool = False):
        nonlocal waiters_count
        asyncio.current_task()._tdrive_main_task_id = tid
        waiters_count += 1
        if mark_ready or waiters_count >= 3:
            ready_to_reorder.set()
        async with sem:
            order.append(tid)

    t1 = asyncio.create_task(waiter("task_1"))
    t2 = asyncio.create_task(waiter("task_2"))
    t3 = asyncio.create_task(waiter("task_3", mark_ready=True))
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    # Reorder pending waiters to prioritize task_3 -> task_2 -> task_1, then cancel task_2
    moved = sem.reorder_waiters(["task_3", "task_2", "task_1"])
    assert moved == 3
    t2.cancel()
    await asyncio.gather(t2, return_exceptions=True)

    sem.release()
    await asyncio.gather(t3, t1)
    assert order == ["task_3", "task_1"]
    assert sem._in_use == 0
    assert sem._value == 1


@pytest.mark.asyncio
async def test_priority_semaphore_progress_ratio_ordering_fifo_and_manual_override():
    from core_app.application.transfer.transfer_service import PrioritySemaphore

    sem = PrioritySemaphore(1)
    await sem.acquire()

    order = []

    async def waiter(tid: str, ratio: float):
        task = asyncio.current_task()
        task._tdrive_main_task_id = tid
        task._tdrive_progress_ratio = ratio
        async with sem:
            order.append(tid)

    t_zero_1 = asyncio.create_task(waiter("zero_1", 0.0))
    t_low = asyncio.create_task(waiter("low_30", 0.3))
    t_zero_2 = asyncio.create_task(waiter("zero_2", 0.0))
    t_high_1 = asyncio.create_task(waiter("high_80_a", 0.8))
    t_high_2 = asyncio.create_task(waiter("high_80_b", 0.8))
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    # Drain without manual reorder: descending progress ratio, FIFO on ties.
    sem.release()
    await asyncio.gather(t_zero_1, t_low, t_zero_2, t_high_1, t_high_2)
    assert order == ["high_80_a", "high_80_b", "low_30", "zero_1", "zero_2"]
    assert sem._in_use == 0

    # Manual reorder takes precedence over higher progress ratio.
    order.clear()
    await sem.acquire()
    t_a = asyncio.create_task(waiter("task_high", 0.9))
    t_b = asyncio.create_task(waiter("task_zero", 0.0))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert sem.reorder_waiters(["task_zero", "task_high"]) == 2
    sem.release()
    await asyncio.gather(t_a, t_b)
    assert order == ["task_zero", "task_high"]
    assert sem._in_use == 0


def test_resume_network_paused_transfers_sorts_by_progress_ratio(transfer_service):
    ts = transfer_service
    cb = MagicMock()
    resumed_order = []

    def _capture_task(coro):
        coro.close()
        resumed_order.append(len(resumed_order))

    tasks_by_id = {
        "t_zero": {
            "status": "paused",
            "name": "zero.bin",
            "total_size": 1000,
            "is_folder": False,
            "transferred_parts": [],
        },
        "t_mid": {
            "status": "paused",
            "name": "mid.bin",
            "total_size": 1000,
            "is_folder": False,
            "transferred_parts": [],
        },
        "t_high": {
            "status": "paused",
            "name": "high.bin",
            "total_size": 1000,
            "is_folder": False,
            "transferred_parts": [],
        },
    }
    progress_by_id = {"t_zero": 0, "t_mid": 400, "t_high": 900}

    ts._network_paused_task_ids = {"t_zero", "t_mid", "t_high"}
    with (
        patch.object(ts.controller, "get_task", side_effect=lambda tid: tasks_by_id.get(tid)),
        patch.object(
            ts,
            "_compute_initial_resume_progress",
            side_effect=lambda info: progress_by_id[next(k for k, v in tasks_by_id.items() if v is info)],
        ),
        patch.object(ts.shared_state, "create_background_task", side_effect=_capture_task),
    ):
        resumed = ts.resume_network_paused_transfers(progress_callback=cb)

    assert resumed == ["t_high", "t_mid", "t_zero"]


def test_build_resume_coroutines_sorts_folder_children_by_progress_ratio(transfer_service):
    ts = transfer_service
    seen_sub_paths = []

    def _fake_upload(*args, **_kwargs):
        seen_sub_paths.append(args[2])
        return None

    chunk = 8 * 1024 * 1024
    task_info = {
        "type": "upload",
        "is_folder": True,
        "child_tasks": {
            "sub_zero": {
                "status": "paused",
                "file_path": "/tmp/zero.bin",
                "parent_id": 1,
                "total_size": chunk * 2,
                "transferred_parts": [],
                "split_files_info": [],
            },
            "sub_high": {
                "status": "paused",
                "file_path": "/tmp/high.bin",
                "parent_id": 1,
                "total_size": chunk * 2,
                "transferred_parts": [1],
                "split_files_info": [],
            },
            "sub_mid": {
                "status": "paused",
                "file_path": "/tmp/mid.bin",
                "parent_id": 1,
                "total_size": chunk * 4,
                "transferred_parts": [1],
                "split_files_info": [],
            },
            "sub_done": {
                "status": "completed",
                "file_path": "/tmp/done.bin",
                "parent_id": 1,
                "total_size": chunk,
                "transferred_parts": [1],
                "split_files_info": [],
            },
        },
    }

    with patch.object(ts.uploader, "_upload_single_file", new=MagicMock(side_effect=_fake_upload)):
        coros = ts._build_resume_coroutines(MagicMock(), "main_1", task_info, MagicMock())

    assert len(coros) == 3
    assert seen_sub_paths == ["sub_high", "sub_mid", "sub_zero"]
