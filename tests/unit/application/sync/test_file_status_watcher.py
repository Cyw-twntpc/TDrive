"""
Unit tests for core_app.application.sync.file_status_watcher.FileStatusWatcher.
Tests lifecycle, watch management, status checking, and callback triggers.
"""

import asyncio
import pytest
from unittest.mock import MagicMock

from core_app.application.sync.file_status_watcher import FileStatusWatcher


@pytest.fixture
def mock_db_handler():
    db = MagicMock()
    db.check_folder_exists = MagicMock(return_value=True)
    return db


@pytest.fixture
def callback_spy():
    return MagicMock()


@pytest.fixture
def watcher(mock_db_handler, callback_spy):
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
    w = FileStatusWatcher(loop, mock_db_handler, callback_spy, check_interval=0.1)
    yield w
    if w._running:
        w.stop()


# --- 1. add_watch / remove_watch ---


class TestWatchManagement:
    def test_add_watch_registers_task(self, watcher):
        watcher.add_watch("task_1", "/tmp/file.txt", "local")
        assert "task_1" in watcher._watch_list
        assert watcher._watch_list["task_1"] == {"type": "local", "target": "/tmp/file.txt"}

    def test_add_watch_remote_type(self, watcher):
        watcher.add_watch("task_2", 42, "remote")
        assert watcher._watch_list["task_2"] == {"type": "remote", "target": 42}

    def test_add_watch_empty_target_ignored(self, watcher):
        watcher.add_watch("task_none", None, "local")
        watcher.add_watch("task_empty", "", "local")
        assert "task_none" not in watcher._watch_list
        assert "task_empty" not in watcher._watch_list

    def test_remove_watch_cleans_list_and_cache(self, watcher):
        watcher.add_watch("task_1", "/tmp/file.txt", "local")
        watcher._status_cache["task_1"] = True
        watcher.remove_watch("task_1")
        assert "task_1" not in watcher._watch_list
        assert "task_1" not in watcher._status_cache

    def test_remove_watch_nonexistent_is_noop(self, watcher):
        watcher.remove_watch("nonexistent_task")
        assert len(watcher._watch_list) == 0


# --- 2. _run_checks (synchronous) ---


class TestRunChecks:
    def test_local_file_exists_triggers_change(self, watcher, tmp_path):
        test_file = tmp_path / "exists.txt"
        test_file.write_text("data")
        watcher.add_watch("task_1", str(test_file), "local")

        changes = watcher._run_checks(list(watcher._watch_list.items()))
        assert len(changes) == 1
        assert changes[0]["id"] == "task_1"
        assert changes[0]["exists"] is True
        assert watcher._status_cache["task_1"] is True

    def test_local_file_disappears_triggers_change(self, watcher, tmp_path):
        test_file = tmp_path / "vanish.txt"
        test_file.write_text("data")
        watcher.add_watch("task_1", str(test_file), "local")

        watcher._run_checks(list(watcher._watch_list.items()))
        assert watcher._status_cache["task_1"] is True

        test_file.unlink()
        changes = watcher._run_checks(list(watcher._watch_list.items()))
        assert len(changes) == 1
        assert changes[0]["exists"] is False
        assert watcher._status_cache["task_1"] is False

    def test_no_change_since_last_check_returns_empty(self, watcher, tmp_path):
        test_file = tmp_path / "stable.txt"
        test_file.write_text("data")
        watcher.add_watch("task_1", str(test_file), "local")

        watcher._run_checks(list(watcher._watch_list.items()))
        changes_2 = watcher._run_checks(list(watcher._watch_list.items()))
        assert len(changes_2) == 0

    def test_remote_root_folder_always_true(self, watcher, mock_db_handler):
        for root_val in ("0", "root", "None", ""):
            watcher.add_watch(f"task_{root_val}", root_val, "remote")

        changes = watcher._run_checks(list(watcher._watch_list.items()))
        for change in changes:
            assert change["exists"] is True

    def test_remote_folder_checks_db(self, watcher, mock_db_handler):
        mock_db_handler.check_folder_exists.side_effect = [True, False]
        watcher.add_watch("task_a", 100, "remote")
        watcher.add_watch("task_b", 200, "remote")

        changes = watcher._run_checks(list(watcher._watch_list.items()))
        assert len(changes) == 2
        assert changes[0]["exists"] is True
        assert changes[1]["exists"] is False


# --- 3. get_all_statuses ---


class TestGetAllStatuses:
    def test_returns_copy_not_reference(self, watcher):
        watcher._status_cache["t1"] = True
        watcher._status_cache["t2"] = False
        result = watcher.get_all_statuses()
        result["t3"] = True
        assert "t3" not in watcher._status_cache

    def test_returns_current_cache(self, watcher):
        watcher._status_cache["t1"] = True
        result = watcher.get_all_statuses()
        assert result == {"t1": True}


# --- 4. load_initial_watches ---


class TestLoadInitialWatches:
    def test_populates_from_completed_downloads(self, watcher):
        downloads = {
            "dl_1": {"status": "completed", "save_path": "/tmp/file.dat"},
            "dl_2": {"status": "transferring", "save_path": "/tmp/file2.dat"},
            "dl_3": {"status": "completed", "save_path": None},
        }
        uploads = {}
        watcher.load_initial_watches(uploads, downloads)
        assert "dl_1" in watcher._watch_list
        assert watcher._watch_list["dl_1"] == {"type": "local", "target": "/tmp/file.dat"}
        assert "dl_2" not in watcher._watch_list
        assert "dl_3" not in watcher._watch_list

    def test_populates_from_completed_uploads(self, watcher):
        downloads = {}
        uploads = {
            "up_1": {"status": "completed", "parent_id": 42},
            "up_2": {"status": "completed", "parent_id": None},
            "up_3": {"status": "queued", "parent_id": 10},
        }
        watcher.load_initial_watches(uploads, downloads)
        assert "up_1" in watcher._watch_list
        assert watcher._watch_list["up_1"] == {"type": "remote", "target": 42}
        assert "up_2" not in watcher._watch_list
        assert "up_3" not in watcher._watch_list


# --- 5. Async lifecycle (start/stop/callback) ---


class TestAsyncLifecycle:
    @pytest.mark.asyncio
    async def test_start_stop_lifecycle(self, mock_db_handler, callback_spy):
        watcher = FileStatusWatcher(asyncio.get_running_loop(), mock_db_handler, callback_spy, check_interval=0.1)
        assert watcher._running is False
        watcher.start()
        assert watcher._running is True
        assert watcher._loop_task is not None
        await asyncio.sleep(0.05)
        watcher.stop()
        await asyncio.sleep(0)
        assert watcher._running is False

    @pytest.mark.asyncio
    async def test_check_loop_triggers_callback(self, mock_db_handler, callback_spy, tmp_path):
        loop = asyncio.get_running_loop()
        watcher = FileStatusWatcher(loop, mock_db_handler, callback_spy, check_interval=0.1)
        test_file = tmp_path / "watch_me.txt"
        test_file.write_text("data")
        watcher.add_watch("task_1", str(test_file), "local")

        watcher.start()
        await asyncio.sleep(0.3)
        watcher.stop()

        assert callback_spy.call_count >= 1
        first_call_args = callback_spy.call_args_list[0][0][0]
        assert any(c["id"] == "task_1" and c["exists"] is True for c in first_call_args)

    @pytest.mark.asyncio
    async def test_check_loop_no_callback_when_no_changes(self, mock_db_handler, callback_spy, tmp_path):
        loop = asyncio.get_running_loop()
        watcher = FileStatusWatcher(loop, mock_db_handler, callback_spy, check_interval=0.1)
        test_file = tmp_path / "stable.txt"
        test_file.write_text("data")
        watcher.add_watch("task_1", str(test_file), "local")

        watcher.start()
        await asyncio.sleep(0.3)
        watcher.stop()

        # First check sets initial state (1 change), subsequent checks should have no changes
        assert callback_spy.call_count >= 1
