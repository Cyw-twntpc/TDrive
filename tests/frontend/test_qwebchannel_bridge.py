"""
Unit tests for core_app/presentation/web_bridge/api_bridge.py QWebChannel bridge handlers and mutex lock behavior.
"""

import asyncio
import json
import pytest
from unittest.mock import patch


from core_app.core.errors import ErrorCode


# --- 1. Test _is_busy Mutex Lock Behavior ---


def test_bridge_is_busy_mutex_blocking(web_bridge):
    bridge = web_bridge.bridge

    async def sample_coro():
        return {"success": True}

    # 1. Normal execution when not busy
    res1 = bridge._async_call(sample_coro())
    assert res1 == {"success": True}

    # 2. Set mutex lock _is_busy = True to simulate in-flight operation
    bridge._is_busy = True

    # 3. Calling _async_call while busy returns ErrorCode.BUSY
    res_busy = bridge._async_call(sample_coro())
    assert res_busy == {"success": False, "error_code": ErrorCode.BUSY}

    # 4. Sync slot calls like create_folder return ErrorCode.BUSY
    res_slot_busy = bridge.create_folder(1, "busy_test")
    assert res_slot_busy == {"success": False, "error_code": ErrorCode.BUSY}

    # 5. Release lock and verify normal operation resumes
    bridge._is_busy = False
    res2 = bridge._async_call(sample_coro())
    assert res2 == {"success": True}


# --- 2. Test Window Control Slots & Signals ---


def test_window_control_slots(web_bridge):
    bridge = web_bridge.bridge

    received_actions = []
    bridge.window_action.connect(received_actions.append)

    bridge.minimize_window()
    assert received_actions == ["minimize"]

    bridge.close_window()
    assert received_actions == ["minimize", "close"]

    drag_starts = []
    drag_moves = []
    drag_ends = []

    bridge.drag_start.connect(lambda x, y: drag_starts.append((x, y)))
    bridge.drag_window.connect(lambda x, y: drag_moves.append((x, y)))
    bridge.drag_end.connect(lambda: drag_ends.append(True))

    bridge.handle_drag_start(100, 200)
    bridge.handle_drag_move(150, 250)
    bridge.handle_drag_end()

    assert drag_starts == [(100, 200)]
    assert drag_moves == [(150, 250)]
    assert drag_ends == [True]


# --- 3. Test Native Dialog Slots ---


def test_native_dialog_slots(web_bridge):
    bridge = web_bridge.bridge

    assert bridge.get_os_sep() in ("/", "\\")

    with patch("core_app.presentation.web_bridge.api_bridge.core_select_files", return_value=["/path/file.txt"]):
        files = bridge.select_files(False, "Select File")
        assert files == ["/path/file.txt"]

    with patch("core_app.presentation.web_bridge.api_bridge.core_select_directory", return_value="/path/dir"):
        directory = bridge.select_directory("Select Dir")
        assert directory == "/path/dir"

    with patch("core_app.presentation.web_bridge.api_bridge.reveal_in_explorer", return_value=True):
        assert bridge.show_item_in_folder("/path/file.txt") is True

    with patch("core_app.presentation.web_bridge.api_bridge.check_path_exists", return_value=True):
        assert bridge.check_local_exists("/path/file.txt") is True


# --- 4. Test Authentication Service Slots ---


def test_auth_service_slots(web_bridge):
    import asyncio
    from PySide6.QtCore import QEventLoop, QTimer

    bridge = web_bridge.bridge
    results = {}

    def _capture(payload):
        if isinstance(payload, dict) and payload.get("request_id"):
            results[payload["request_id"]] = payload.get("data")

    bridge.queryResultReady.connect(_capture)
    try:
        bridge.get_user_info_async("u1")
        bridge.get_user_avatar_async("u2")
        async_loop = getattr(bridge, "_loop", None) or getattr(web_bridge.shared_state, "loop", None)
        if async_loop is not None and not async_loop.is_running():

            async def _drain():
                deadline = async_loop.time() + 5.0
                while not {"u1", "u2"}.issubset(results.keys()) and async_loop.time() < deadline:
                    await asyncio.sleep(0.01)

            async_loop.run_until_complete(_drain())
        elif not {"u1", "u2"}.issubset(results.keys()):
            loop = QEventLoop()
            timer = QTimer()
            timer.setSingleShot(True)
            timer.timeout.connect(loop.quit)
            poll = QTimer()
            poll.timeout.connect(lambda: loop.quit() if {"u1", "u2"}.issubset(results.keys()) else None)
            poll.start(20)
            timer.start(5000)
            loop.exec()
            poll.stop()
            timer.stop()
    finally:
        bridge.queryResultReady.disconnect(_capture)

    assert isinstance(results.get("u1"), dict)
    assert isinstance(results.get("u2"), dict)

    login_complete_emitted = []
    bridge.login_and_initialization_complete.connect(lambda: login_complete_emitted.append(True))
    bridge.notify_login_complete()
    assert login_complete_emitted == [True]


# --- 5. Test File and Folder Slots ---


def test_file_folder_slots(web_bridge):
    bridge = web_bridge.bridge

    tree = bridge.get_folder_tree_data()
    assert isinstance(tree, list)

    res_create = bridge.create_folder(1, "New Test Folder")
    assert isinstance(res_create, dict)
    assert res_create.get("success") is True

    new_folder_id = res_create.get("folder_id")

    if new_folder_id:
        res_rename = bridge.rename_item(new_folder_id, "Renamed Folder", "folder")
        assert isinstance(res_rename, dict)

    res_rec = bridge.get_folder_contents_recursive(1)
    assert isinstance(res_rec, dict)

    details_json = bridge.get_file_extended_details(1)
    assert isinstance(details_json, str)
    details = json.loads(details_json)
    assert isinstance(details, dict)

    trash = bridge.get_trash_items()
    assert isinstance(trash, dict)

    empty_res = bridge.empty_trash()
    assert isinstance(empty_res, dict)


# --- 6. Test Transfer Service Slots ---


@pytest.mark.asyncio
async def test_transfer_slots(web_bridge):
    web_bridge.shared_state.loop = asyncio.get_running_loop()
    bridge = web_bridge.bridge

    incomplete = bridge.get_incomplete_transfers()
    assert isinstance(incomplete, dict)

    statuses = bridge.get_all_file_statuses()
    assert isinstance(statuses, dict)

    stats = bridge.get_initial_stats()
    assert isinstance(stats, dict)

    res_cancel = bridge.cancel_transfer("task_123")
    assert res_cancel == {"success": True}

    res_pause = bridge.pause_transfer("task_123")
    assert res_pause == {"success": True}

    res_resume = bridge.resume_transfer("task_123")
    assert res_resume == {"success": True}
    await asyncio.sleep(0.05)


# --- 7. Test Settings Management Slots ---


def test_settings_slots(web_bridge):
    bridge = web_bridge.bridge

    settings_str = bridge.get_settings()
    assert isinstance(settings_str, str)
    settings = json.loads(settings_str)
    assert isinstance(settings, dict)

    bridge.save_setting("theme", json.dumps("dark"))
    updated_settings = json.loads(bridge.get_settings())
    assert updated_settings.get("theme") == "dark"

    bridge.restore_default_settings()


# --- 8. Test Background Task & Event Slots ---


@pytest.mark.asyncio
async def test_background_task_slots(web_bridge):
    bridge = web_bridge.bridge
    running_loop = asyncio.get_running_loop()
    web_bridge.shared_state.loop = running_loop
    bridge._loop = running_loop

    received_signals = []
    bridge.queryResultReady.connect(received_signals.append)

    bridge.get_folder_contents(1, "req_1001")
    bridge.get_thumbnails(1, "req_1002")

    for _ in range(20):
        if len(received_signals) >= 2:
            break
        await asyncio.sleep(0.05)

    assert isinstance(received_signals, list)
    assert len(received_signals) == 2


@pytest.mark.asyncio
async def test_nonblocking_async_mutation_slots(web_bridge):
    bridge = web_bridge.bridge
    running_loop = asyncio.get_running_loop()
    web_bridge.shared_state.loop = running_loop
    bridge._loop = running_loop

    received_signals = []
    bridge.queryResultReady.connect(received_signals.append)

    bridge.create_folder_async(1, "AsyncFolder", "req_async_cf")
    bridge.get_trash_items_async("req_async_trash")

    for _ in range(30):
        if len(received_signals) >= 2:
            break
        await asyncio.sleep(0.05)

    by_id = {p["request_id"]: p["data"] for p in received_signals}
    assert by_id["req_async_cf"]["success"] is True
    assert "folders" in by_id["req_async_trash"]
