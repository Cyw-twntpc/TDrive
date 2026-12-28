"""
Unit tests for core_app/presentation/web_bridge/api_bridge.py QWebChannel bridge handlers and mutex lock behavior.
"""

import asyncio
import json
import pytest
from unittest.mock import patch


def _collect_query_results(bridge, trigger_fn, expected_ids, timeout_s=5.0):
    """Trigger async bridge slots and wait for their queryResultReady payloads."""
    from PySide6.QtCore import QEventLoop, QTimer

    results = {}

    def _capture(payload):
        if isinstance(payload, dict) and payload.get("request_id") in expected_ids:
            results[payload["request_id"]] = payload.get("data")

    bridge.queryResultReady.connect(_capture)
    try:
        trigger_fn()
        async_loop = getattr(bridge, "_loop", None)
        if async_loop is not None and not async_loop.is_running():

            async def _drain():
                deadline = async_loop.time() + timeout_s
                while not expected_ids.issubset(results.keys()) and async_loop.time() < deadline:
                    await asyncio.sleep(0.01)

            async_loop.run_until_complete(_drain())
        elif not expected_ids.issubset(results.keys()):
            loop = QEventLoop()
            timer = QTimer()
            timer.setSingleShot(True)
            timer.timeout.connect(loop.quit)
            poll = QTimer()
            poll.timeout.connect(lambda: loop.quit() if expected_ids.issubset(results.keys()) else None)
            poll.start(20)
            timer.start(int(timeout_s * 1000))
            loop.exec()
            poll.stop()
            timer.stop()
    finally:
        bridge.queryResultReady.disconnect(_capture)
    return results


# --- 1. Test Retired Sync Primitives ---


def test_bridge_sync_primitives_removed(web_bridge):
    bridge = web_bridge.bridge
    assert not hasattr(bridge, "_is_busy")
    assert not hasattr(bridge, "_async_call")
    assert not hasattr(bridge, "_wait_for_async")
    assert not hasattr(bridge, "create_folder")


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

    with patch(
        "core_app.presentation.web_bridge.bridge_mixins.system_mixin.core_select_files", return_value=["/path/file.txt"]
    ):
        files = bridge.select_files(False, "Select File")
        assert files == ["/path/file.txt"]

    with patch(
        "core_app.presentation.web_bridge.bridge_mixins.system_mixin.core_select_directory", return_value="/path/dir"
    ):
        directory = bridge.select_directory("Select Dir")
        assert directory == "/path/dir"

    with patch("core_app.presentation.web_bridge.bridge_mixins.system_mixin.reveal_in_explorer", return_value=True):
        assert bridge.show_item_in_folder("/path/file.txt") is True

    with patch("core_app.presentation.web_bridge.bridge_mixins.system_mixin.check_path_exists", return_value=True):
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

    tree_res = _collect_query_results(
        bridge,
        lambda: bridge.get_folder_tree_data_async("tree1"),
        {"tree1"},
    )
    tree = tree_res.get("tree1")
    assert isinstance(tree, list)

    created = _collect_query_results(
        bridge,
        lambda: bridge.create_folder_async(1, "New Test Folder", "cf1"),
        {"cf1"},
    )
    res_create = created.get("cf1")
    assert isinstance(res_create, dict)
    assert res_create.get("success") is True

    new_folder_id = res_create.get("folder_id")

    if new_folder_id:
        renamed = _collect_query_results(
            bridge,
            lambda: bridge.rename_item_async(new_folder_id, "Renamed Folder", "folder", "rn1"),
            {"rn1"},
        )
        assert isinstance(renamed.get("rn1"), dict)

    results = _collect_query_results(
        bridge,
        lambda: (
            bridge.get_folder_contents_recursive_async(1, "rec1"),
            bridge.get_file_extended_details_async(1, "det1"),
            bridge.get_trash_items_async("tr1"),
            bridge.empty_trash_async("et1"),
        ),
        {"rec1", "det1", "tr1", "et1"},
    )
    assert isinstance(results.get("rec1"), dict)
    assert isinstance(results.get("det1"), dict)
    assert isinstance(results.get("tr1"), dict)
    assert isinstance(results.get("et1"), dict)


# --- 6. Test Transfer Service Slots ---


@pytest.mark.asyncio
async def test_transfer_slots(web_bridge):
    web_bridge.shared_state.loop = asyncio.get_running_loop()
    bridge = web_bridge.bridge

    received = {}

    def _capture(payload):
        if isinstance(payload, dict) and payload.get("request_id"):
            received[payload["request_id"]] = payload.get("data")

    bridge.queryResultReady.connect(_capture)
    try:
        bridge.get_incomplete_transfers_async("t_inc")
        bridge.get_all_file_statuses_async("t_st")
        bridge.get_initial_stats_async("t_cfg")
        bridge.cancel_transfer_async("task_123", "t_can")
        bridge.pause_transfer_async("task_123", "t_pau")
        bridge.resume_transfer_async("task_123", "t_res")
        for _ in range(100):
            if {"t_inc", "t_st", "t_cfg", "t_can", "t_pau", "t_res"}.issubset(received.keys()):
                break
            await asyncio.sleep(0.01)
    finally:
        bridge.queryResultReady.disconnect(_capture)

    assert isinstance(received.get("t_inc"), dict)
    assert isinstance(received.get("t_st"), dict)
    assert isinstance(received.get("t_cfg"), dict)
    assert received.get("t_can") == {"success": True}
    assert received.get("t_pau") == {"success": True}
    assert received.get("t_res") == {"success": True}


# --- 7. Test Settings Management Slots ---


def test_settings_slots(web_bridge):
    bridge = web_bridge.bridge

    initial_res = _collect_query_results(
        bridge,
        lambda: bridge.get_settings_async("set1"),
        {"set1"},
    )
    settings = initial_res.get("set1")
    assert isinstance(settings, dict)

    bridge.save_setting("theme", json.dumps("dark"))
    updated_res = _collect_query_results(
        bridge,
        lambda: bridge.get_settings_async("set2"),
        {"set2"},
    )
    updated_settings = updated_res.get("set2")
    assert isinstance(updated_settings, dict)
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
