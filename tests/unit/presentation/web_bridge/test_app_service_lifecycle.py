"""
Tests for TDriveService.close() and start_background_services().

Covers: resource shutdown, DB sync, client disconnect, BotManager fallback.
Source: core_app/presentation/web_bridge/app_service.py:189-263
"""

import asyncio
from types import SimpleNamespace
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from core_app.presentation.web_bridge.app_service import TDriveService


# ─── Helpers ──────────────────────────────────────────────────────────────────


def _make_service(client_connected=True, is_logged_in=True):
    """Build a minimal TDriveService with mocked dependencies."""
    service = TDriveService.__new__(TDriveService)

    # SharedState mock
    ss = MagicMock()
    ss.db_upload_timer = None
    ss.background_tasks = set()
    ss.clients_pool = []

    # client must have async disconnect
    client = MagicMock()
    client.is_connected.return_value = client_connected
    client.disconnect = AsyncMock()
    client.session = MagicMock()
    ss.client = client

    ss.is_logged_in = is_logged_in
    ss.group_id = 123
    ss.api_id = 456
    service._shared_state = ss

    # Sub-services mock
    file_svc = MagicMock()
    file_svc.defrag_worker = MagicMock()
    file_svc.cleanup_expired_trash = AsyncMock()
    service._file_service = file_svc

    main_db = MagicMock()
    main_db.sync_manager = MagicMock()
    service.db_handler = main_db

    transfer_svc = MagicMock()
    transfer_svc.controller = MagicMock()
    service._transfer_service = transfer_svc

    service.thumb_manager = MagicMock()
    service.video_player = MagicMock()
    service.video_player.stop = AsyncMock()

    service.metadata_manager = MagicMock()
    service.metadata_manager.sync_db_to_cloud = AsyncMock()

    return service


# ─── Tests: close() ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_close_normal_shutdown_syncs_and_disconnects():
    service = _make_service(client_connected=True, is_logged_in=True)

    with patch("core_app.presentation.web_bridge.app_service.SessionManager"):
        await service.close()

    service.metadata_manager.sync_db_to_cloud.assert_awaited_once()
    service._shared_state.client.disconnect.assert_awaited_once()


@pytest.mark.asyncio
async def test_close_client_not_connected_skips_sync():
    service = _make_service(client_connected=False, is_logged_in=True)

    await service.close()

    service.metadata_manager.sync_db_to_cloud.assert_not_awaited()
    service._shared_state.client.disconnect.assert_not_awaited()


@pytest.mark.asyncio
async def test_close_not_logged_in_skips_sync():
    service = _make_service(client_connected=True, is_logged_in=False)

    await service.close()

    service.metadata_manager.sync_db_to_cloud.assert_not_awaited()
    # client is connected so disconnect is still called
    service._shared_state.client.disconnect.assert_awaited_once()


@pytest.mark.asyncio
async def test_close_sync_exception_still_disconnects():
    service = _make_service(client_connected=True, is_logged_in=True)
    service.metadata_manager.sync_db_to_cloud = AsyncMock(side_effect=Exception("sync failed"))

    with patch("core_app.presentation.web_bridge.app_service.SessionManager"):
        await service.close()

    # Despite sync failure, disconnect is still attempted
    service._shared_state.client.disconnect.assert_awaited_once()


@pytest.mark.asyncio
async def test_close_stops_all_services():
    service = _make_service(client_connected=False, is_logged_in=False)

    await service.close()

    service._file_service.defrag_worker.stop.assert_called_once()
    service.db_handler.sync_manager.stop.assert_called_once()
    service._transfer_service.shutdown.assert_called_once()
    service.video_player.stop.assert_awaited_once()
    service.thumb_manager.close.assert_called_once()
    service._transfer_service.controller.save_pending_traffic_stats.assert_called_once()


@pytest.mark.asyncio
async def test_close_disconnects_worker_bots_and_clears_pool():
    service = _make_service(client_connected=True, is_logged_in=False)
    bot_connected = MagicMock()
    bot_connected.is_connected.return_value = True
    bot_connected.disconnect = AsyncMock()

    bot_disconnected = MagicMock()
    bot_disconnected.is_connected.return_value = False
    bot_disconnected.disconnect = AsyncMock()

    service._shared_state.clients_pool = [bot_connected, bot_disconnected]

    await service.close()

    bot_connected.disconnect.assert_awaited_once()
    bot_disconnected.disconnect.assert_not_awaited()
    assert service._shared_state.clients_pool == []
    service._shared_state.client.disconnect.assert_awaited_once()


@pytest.mark.asyncio
async def test_close_cancels_background_tasks():
    service = _make_service(client_connected=False, is_logged_in=False)

    mock_task = MagicMock()
    mock_task.done.return_value = False
    service._shared_state.background_tasks = {mock_task}

    await service.close()

    mock_task.cancel.assert_called_once()


@pytest.mark.asyncio
async def test_close_skips_current_task_and_awaits_cancelled_background_tasks():
    """close() must not cancel its own running task and must drain other tasks before disconnect."""
    service = _make_service(client_connected=True, is_logged_in=True)
    events = []

    async def slow_bg_task():
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            await asyncio.sleep(0)
            events.append("bg_cancelled_finished")
            raise

    bg_task = asyncio.create_task(slow_bg_task())
    await asyncio.sleep(0)
    current = asyncio.current_task()
    service._shared_state.background_tasks = {bg_task}
    if current is not None:
        service._shared_state.background_tasks.add(current)

    async def tracked_disconnect():
        events.append("client_disconnected")

    service._shared_state.client.disconnect = AsyncMock(side_effect=tracked_disconnect)

    with patch("core_app.presentation.web_bridge.app_service.SessionManager"):
        await service.close()

    assert bg_task.cancelled() or bg_task.done()
    assert events == ["bg_cancelled_finished", "client_disconnected"]
    service.metadata_manager.sync_db_to_cloud.assert_awaited_once()
    service._shared_state.client.disconnect.assert_awaited_once()


@pytest.mark.asyncio
async def test_transfer_service_shutdown_does_not_cancel_current_task():
    """TransferService.shutdown() must skip current_task when cancelling background_tasks."""
    from core_app.application.transfer.transfer_service import TransferService

    ts = TransferService.__new__(TransferService)
    ts.sleep_inhibitor = MagicMock()
    ts.watcher = MagicMock()
    ts._refresh_timer_task = None
    ts._active_sub_tasks = {}

    bg_task = asyncio.create_task(asyncio.sleep(60))
    current = asyncio.current_task()
    ts.shared_state = MagicMock()
    ts.shared_state.background_tasks = {bg_task}
    if current is not None:
        ts.shared_state.background_tasks.add(current)

    try:
        ts.shutdown()
        await asyncio.sleep(0)
        ts.sleep_inhibitor.release.assert_called_once()
        assert bg_task.cancelled() or bg_task.done()
        assert current is None or not current.cancelling()
    finally:
        if not bg_task.done():
            bg_task.cancel()
        await asyncio.gather(bg_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_main_shutdown_remaining_resources_closes_live_clients_and_drains_tasks():
    """Verify main._shutdown_remaining_resources closes live clients and cancels pending tasks."""
    import main as main_mod

    loop = asyncio.get_running_loop()
    service = _make_service(client_connected=True, is_logged_in=False)
    service._shared_state.clients_pool = []

    controller = MagicMock()
    controller.tdrive_service = service

    leftover_task = asyncio.create_task(asyncio.sleep(60))

    assert main_mod._has_live_clients(service) is True
    await main_mod._shutdown_remaining_resources(controller, loop)

    service._shared_state.client.disconnect.assert_awaited_once()
    assert leftover_task.cancelled() or leftover_task.done()


@pytest.mark.asyncio
async def test_close_cancels_db_upload_timer():
    service = _make_service(client_connected=False, is_logged_in=False)
    timer = MagicMock()
    service._shared_state.db_upload_timer = timer

    await service.close()

    timer.cancel.assert_called_once()
    assert service._shared_state.db_upload_timer is None


# ─── Tests: start_background_services() ──────────────────────────────────────


@pytest.mark.asyncio
async def test_start_background_services_schedules_trash_cleanup():
    service = _make_service()
    service._schedule_background_task = MagicMock()

    await service.start_background_services()

    assert service._schedule_background_task.call_count >= 1
    first_call_arg = service._schedule_background_task.call_args_list[0][0][0]
    assert asyncio.iscoroutine(first_call_arg)
    for call in service._schedule_background_task.call_args_list:
        if call.args and asyncio.iscoroutine(call.args[0]):
            call.args[0].close()


@pytest.mark.asyncio
async def test_start_background_services_bot_import_error_not_raised():
    """BotManager import failure should be silently caught."""
    service = _make_service()
    service._schedule_background_task = MagicMock()

    with patch.dict("sys.modules", {"core_app.infrastructure.telegram.bot_manager": None}):
        await service.start_background_services()

    assert service._schedule_background_task.call_count >= 1
    for call in service._schedule_background_task.call_args_list:
        if call.args and asyncio.iscoroutine(call.args[0]):
            call.args[0].close()


@pytest.mark.asyncio
async def test_close_skips_cloud_sync_when_no_pending_db_changes(tmp_path):
    """Real SyncManager + TransactionLogger with zero writes skips redundant shutdown DB upload."""
    from core_app.application.sync.sync_manager import SyncManager
    from core_app.infrastructure.database.main_db.transaction_logger import TransactionLogger

    service = _make_service(client_connected=True, is_logged_in=True)
    service.db_handler.sync_manager = SyncManager()
    service.db_handler.transaction_logger = TransactionLogger(log_path=str(tmp_path / "pending_ops.bin"))

    with patch("core_app.presentation.web_bridge.app_service.SessionManager"):
        await service.close()

    service.metadata_manager.sync_db_to_cloud.assert_not_awaited()
    service._shared_state.client.disconnect.assert_awaited_once()


@pytest.mark.asyncio
async def test_close_syncs_cloud_when_sync_manager_is_dirty(tmp_path):
    """Real SyncManager with pending changes triggers shutdown cloud DB sync."""
    from core_app.application.sync.sync_manager import SyncManager
    from core_app.infrastructure.database.main_db.transaction_logger import TransactionLogger

    service = _make_service(client_connected=True, is_logged_in=True)
    service.db_handler.sync_manager = SyncManager()
    service.db_handler.sync_manager.add_change(1)
    service.db_handler.transaction_logger = TransactionLogger(log_path=str(tmp_path / "pending_ops.bin"))

    with patch("core_app.presentation.web_bridge.app_service.SessionManager"):
        await service.close()

    service.metadata_manager.sync_db_to_cloud.assert_awaited_once()


@pytest.mark.asyncio
async def test_start_background_services_prevents_duplicate_memory_cleanup_loops(qapp):
    """Calling start_background_services repeatedly keeps a single _memory_cache_cleanup_loop."""
    loop = asyncio.get_running_loop()
    service = TDriveService(loop=loop)
    try:
        with (
            patch.object(service._file_service, "cleanup_expired_trash", new=AsyncMock()),
            patch("core_app.infrastructure.telegram.bot_manager.BotManager", side_effect=ImportError("skip")),
        ):
            await service.start_background_services()
            first_task = service._memory_cache_cleanup_task
            await service.start_background_services()
            second_task = service._memory_cache_cleanup_task

        assert first_task is not None and not first_task.done()
        assert second_task is first_task
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_logout_resets_db_and_relogin_reopens_caches(qapp):
    """logout() resets in-memory DB & caches; post-login init reopens caches & SyncManager callback."""
    loop = asyncio.get_running_loop()
    service = TDriveService(loop=loop)
    try:
        service.folder_repo.add_folder(1, "AccountA_Private")
        assert any(r["name"] == "AccountA_Private" for r in service.get_folder_tree_data())

        with (
            patch.object(service._auth_service, "perform_logout", AsyncMock(return_value={"success": True})),
            patch.object(service.video_player, "stop", AsyncMock()),
        ):
            await service.logout()

        assert not any(r["name"] == "AccountA_Private" for r in service.get_folder_tree_data())
        assert service.thumb_manager.conn is None
        assert service._preview_cache._closed is True

        with patch.object(service._auth_service, "initialize_drive", AsyncMock(return_value={"success": False})):
            await service.perform_post_login_initialization()

        assert service.thumb_manager.conn is not None
        assert service._preview_cache._closed is False
        assert service.db_handler.sync_manager._sync_callback is not None
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_logout_syncs_unsynced_dbs_and_closes_transfer_db_handles():
    """P0 1.9: logout() syncs unsynced main/share DBs and closes TransferDatabaseConnection before perform_logout()."""
    service = _make_service(client_connected=True, is_logged_in=True)
    service._has_unsynced_db_changes = MagicMock(return_value=True)
    service._has_unsynced_share_db_changes = MagicMock(return_value=True)
    service.share_metadata_manager = MagicMock()
    service.share_metadata_manager.sync_db_to_cloud = AsyncMock(return_value=True)
    service.share_db_handler = MagicMock()
    service._auth_service = MagicMock()

    events = []

    async def sync_main(*a, **kw):
        events.append("sync_main")
        return True

    async def sync_share(*a, **kw):
        events.append("sync_share")
        return True

    async def do_logout():
        events.append("perform_logout")
        return {"success": True}

    service.metadata_manager.sync_db_to_cloud = AsyncMock(side_effect=sync_main)
    service.share_metadata_manager.sync_db_to_cloud = AsyncMock(side_effect=sync_share)
    service._auth_service.perform_logout = AsyncMock(side_effect=do_logout)

    with patch(
        "core_app.presentation.web_bridge.app_service.TransferDatabaseConnection.close_all",
        side_effect=lambda: events.append("close_all"),
    ):
        res = await service.logout()

    assert res == {"success": True}
    assert events.index("sync_main") < events.index("perform_logout")
    assert events.index("sync_share") < events.index("perform_logout")
    assert events.index("close_all") < events.index("perform_logout")


@pytest.mark.asyncio
async def test_p1_force_cloud_sync_reports_false_when_either_db_fails():
    """P1 2.9: force_cloud_sync must return success=False when main or share DB upload returns False."""
    service = _make_service(client_connected=True, is_logged_in=True)
    service._shared_state.relay_channel_id = -100999
    service.metadata_manager.sync_db_to_cloud = AsyncMock(return_value=True)
    service.share_metadata_manager = MagicMock()
    service.share_metadata_manager.sync_db_to_cloud = AsyncMock(return_value=False)

    res = await service.force_cloud_sync()
    assert res["success"] is False
    assert res["synced_main"] is True
    assert res["synced_share"] is False


@pytest.mark.asyncio
async def test_cancel_and_drain_tasks_drains_tasks_spawned_by_transfer_shutdown():
    """Tasks scheduled by TransferService.shutdown() must be captured, cancelled, and awaited."""
    service = _make_service(client_connected=False, is_logged_in=False)
    spawned_tasks = []

    async def shutdown_cleanup():
        await asyncio.sleep(60)

    def fake_shutdown():
        t = asyncio.create_task(shutdown_cleanup())
        service._shared_state.background_tasks.add(t)
        spawned_tasks.append(t)

    service._transfer_service.shutdown = MagicMock(side_effect=fake_shutdown)

    await service._cancel_and_drain_tasks()
    assert len(spawned_tasks) == 1
    assert spawned_tasks[0].done() is True
    assert spawned_tasks[0].cancelled() is True


@pytest.mark.asyncio
async def test_logout_cancels_downloads_skips_traffic_save_and_blocks_reentrancy():
    """logout() cancels vendor/update downloads, skips redundant traffic DB write, and guards re-entrancy."""
    from core_app.core.errors import ErrorCode

    service = _make_service(client_connected=True, is_logged_in=True)
    service._has_unsynced_db_changes = MagicMock(return_value=False)
    service._has_unsynced_share_db_changes = MagicMock(return_value=False)
    service.vendor_manager = MagicMock()
    service.update_manager = MagicMock()
    service._auth_service = MagicMock()

    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_perform_logout():
        started.set()
        await release.wait()
        return {"success": True}

    service._auth_service.perform_logout = AsyncMock(side_effect=slow_perform_logout)

    with patch("core_app.presentation.web_bridge.app_service.TransferDatabaseConnection.close_all"):
        first_task = asyncio.create_task(service.logout())
        await started.wait()

        second_res = await service.logout()
        assert second_res == {"success": False, "error_code": ErrorCode.BUSY}

        release.set()
        first_res = await first_task

    assert first_res == {"success": True}
    assert service._is_logging_out is False
    service.vendor_manager.cancel_all.assert_called_once()
    service.update_manager.cancel_download.assert_called_once()
    service._transfer_service.controller.save_pending_traffic_stats.assert_not_called()


@pytest.mark.asyncio
async def test_close_enforces_timeouts_is_idempotent_closes_dbs_and_rechecks_wal(tmp_path):
    """close() is idempotent, enforces sync/disconnect timeouts, rechecks post-drain WAL ops, and closes SQLite DBs."""
    from core_app.infrastructure.database.main_db.transaction_logger import TransactionLogger

    service = _make_service(client_connected=True, is_logged_in=True)
    service.CLOSE_SYNC_TIMEOUT_SECONDS = 0.05
    service.CLOSE_DISCONNECT_TIMEOUT_SECONDS = 0.05
    service.share_metadata_manager = MagicMock()
    service.share_metadata_manager.sync_db_to_cloud = AsyncMock(return_value=True)
    service.share_db_handler = MagicMock()
    service.share_db_handler.sync_manager = MagicMock()
    service.share_db_handler.sync_manager.has_pending_changes.return_value = False
    service.share_db_handler.transaction_logger = TransactionLogger(log_path=str(tmp_path / "share_pending_ops.bin"))

    # Start clean before _cancel_and_drain_tasks(), then simulate a WAL write occurring while draining tasks.
    service.db_handler.sync_manager = MagicMock()
    service.db_handler.sync_manager.has_pending_changes.return_value = False
    txn_logger = TransactionLogger(log_path=str(tmp_path / "pending_ops.bin"))
    service.db_handler.transaction_logger = txn_logger

    async def write_wal_during_drain():
        txn_logger.append("INSERT INTO folders(name) VALUES (?)", ("late",))

    drain_task = asyncio.create_task(write_wal_during_drain())
    await drain_task
    # Simulate snapshot check seeing False before WAL flush, while post-drain recheck sees pending ops
    with patch.object(service, "_has_unsynced_db_changes", return_value=False):

        async def hang_forever(*args, **kwargs):
            await asyncio.sleep(10)

        service.metadata_manager.sync_db_to_cloud = AsyncMock(side_effect=hang_forever)
        service._shared_state.client.disconnect = AsyncMock(side_effect=hang_forever)

        with (
            patch("core_app.presentation.web_bridge.app_service.SessionManager"),
            patch(
                "core_app.presentation.web_bridge.app_service.TransferDatabaseConnection.close_all"
            ) as mock_close_all,
        ):
            await service.close()
            # Second close() must be a fast idempotent no-op
            await service.close()

    service.metadata_manager.sync_db_to_cloud.assert_awaited_once()
    service.db_handler.close.assert_called_once()
    service.share_db_handler.close.assert_called_once()
    mock_close_all.assert_called_once()


@pytest.mark.asyncio
async def test_cancel_and_drain_tasks_cancels_in_flight_sync_manager_futures():
    """Real SyncManager in-flight futures spawned via run_coroutine_threadsafe must be cancelled and drained."""
    from core_app.application.sync.sync_manager import SyncManager

    service = _make_service(client_connected=False, is_logged_in=False)
    sm = SyncManager()
    service.db_handler.sync_manager = sm

    sync_started = asyncio.Event()
    sync_cancelled = False

    async def slow_sync():
        nonlocal sync_cancelled
        sync_started.set()
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            sync_cancelled = True
            raise

    loop = asyncio.get_running_loop()
    sm.set_callback(slow_sync, loop)
    sm.add_change(SyncManager.SCORE_THRESHOLD_IMMEDIATE)
    await sync_started.wait()

    await service._cancel_and_drain_tasks()
    assert sync_cancelled is True
    assert sm.get_active_sync_futures() == []


def test_resume_transfer_preserves_progress_and_adapter_flushes_deltas():
    """resume_transfer emits -1 transferred on queued update and adapter flushes buffered deltas on status updates."""
    service = TDriveService.__new__(TDriveService)
    controller = MagicMock()
    controller.get_today_traffic.return_value = 512
    transfer_svc = MagicMock()
    transfer_svc.controller = controller
    service._transfer_service = transfer_svc
    service._schedule_background_task = lambda coro: coro.close()

    emitted = []
    service.resume_transfer("t_res_1", emitted.append)
    assert emitted == [
        {
            "id": "t_res_1",
            "name": "",
            "status": "queued",
            "speed": 0,
            "is_folder": False,
            "error_code": "",
            "todayTraffic": 512,
        }
    ]

    stream_events = []
    adapter = service._create_progress_adapter(stream_events.append)
    adapter("t_2", "a.bin", 0, 100, "transferring", 0)
    adapter("t_2", 25, 100)  # throttled because < 0.1s elapsed
    adapter("t_2", "a.bin", -1, -1, "transferring", 100)  # non-terminal status update within throttle window
    assert len(stream_events) == 1
    # Advance to pause: paused is terminal status change, so should_emit=True and buffered delta is flushed
    adapter("t_2", "a.bin", -1, -1, "paused", 0)
    assert len(stream_events) == 2
    assert stream_events[-1]["status"] == "paused"
    assert stream_events[-1]["delta"] == 25


@pytest.mark.asyncio
async def test_handle_network_disconnect_and_restore_cycle():
    """Active disconnect pauses transfers, shields UI, reconnects, restores UI, and resumes paused tasks."""
    service = TDriveService.__new__(TDriveService)
    events = []
    ss = SimpleNamespace(
        client=MagicMock(),
        is_logged_in=True,
        connection_emitter=events.append,
        create_background_task=lambda coro: asyncio.create_task(coro),
    )
    service._shared_state = ss
    service._schedule_background_task = lambda coro: asyncio.create_task(coro)
    transfer_svc = MagicMock()
    transfer_svc.pause_all_for_disconnect = MagicMock(return_value=["t1"])
    transfer_svc.resume_network_paused_transfers = MagicMock(return_value=["t1"])
    service._transfer_service = transfer_svc
    service._is_network_offline = False
    service._network_reconnect_task = None

    reconnected_client = MagicMock()
    reconnected_client.is_connected.return_value = True

    with (
        patch("core_app.core.utils.ensure_client_connected", AsyncMock(return_value=reconnected_client)),
        patch("core_app.infrastructure.telegram.bot_manager.BotManager.recover_lost_bots", AsyncMock()),
    ):
        service.handle_network_disconnected(reason="test")
        # Duplicate disconnect while reconnect is in flight is idempotent
        service.handle_network_disconnected(reason="duplicate")
        reconn_task = service._network_reconnect_task
        assert reconn_task is not None
        await reconn_task
        await asyncio.sleep(0)

    assert events == ["lost", "restored"]
    transfer_svc.pause_all_for_disconnect.assert_called_once()
    transfer_svc.resume_network_paused_transfers.assert_called_once()
    assert service._is_network_offline is False


def test_transfer_service_auto_pause_and_selective_auto_resume():
    """Only network-paused tasks are auto-resumed; manually paused tasks remain paused."""
    from core_app.application.transfer.transfer_service import TransferService
    from core_app.core.errors import ErrorCode

    svc = TransferService.__new__(TransferService)
    svc.shared_state = SimpleNamespace(loop=None, active_tasks={}, create_background_task=lambda c: c.close())
    svc._active_sub_tasks = {}
    svc._network_paused_task_ids = set()
    svc._cancelled_task_ids = set()
    emitted = []
    svc._progress_callback = lambda *a, **kw: emitted.append((a, kw))

    tasks = {
        "uploads": {
            "u_active": {"status": "transferring", "file_path": "a.bin"},
            "u_manual": {"status": "paused", "file_path": "b.bin"},
        },
        "downloads": {
            "d_queued": {"status": "queued", "file_details": {"name": "c.bin"}},
        },
    }
    ctrl = MagicMock()
    ctrl.get_incomplete_transfers.return_value = tasks
    ctrl.get_task.side_effect = lambda tid: {
        "u_active": {"status": "paused", "name": "a.bin"},
        "u_manual": {"status": "paused", "name": "b.bin"},
        "d_queued": {"status": "paused", "name": "c.bin"},
    }.get(tid)
    svc.controller = ctrl

    paused = svc.pause_all_for_disconnect()
    assert set(paused) == {"u_active", "d_queued"}
    assert svc._network_paused_task_ids == {"u_active", "d_queued"}
    assert any(kw.get("error_code") == ErrorCode.CONNECTION_FAILED and a[4] == "paused" for a, kw in emitted)

    # Manual pause clears auto-resume eligibility for d_queued
    svc.pause_transfer("d_queued")
    assert svc._network_paused_task_ids == {"u_active"}

    resumed = svc.resume_network_paused_transfers()
    assert resumed == ["u_active"]
