"""Core unit tests for Bridge slots, TDriveService adapters, and video preview refresh."""

"""
Exhaustive unit tests for TDrive presentation layer:
- web_bridge/ (api_bridge.py, app_service.py)
- native_ui/ (gui_utils.py)
"""

import gc
import json
import asyncio
import warnings
import pytest
from unittest.mock import MagicMock, AsyncMock, patch

from core_app.presentation.web_bridge.app_service import TDriveService
from core_app.core.errors import ErrorCode


class TestApiBridge:
    def test_bridge_initialization_and_signals(self, web_bridge):
        bridge = web_bridge.bridge
        assert bridge is not None
        assert bridge._service == web_bridge.service

    def test_bridge_retired_sync_primitives(self, web_bridge):
        bridge = web_bridge.bridge
        assert not hasattr(bridge, "_is_busy")
        assert not hasattr(bridge, "_async_call")
        assert not hasattr(bridge, "_wait_for_async")

    def test_bridge_slots_settings(self, web_bridge):
        bridge = web_bridge.bridge
        results = {}

        def _capture(payload):
            if isinstance(payload, dict) and payload.get("request_id"):
                results[payload["request_id"]] = payload.get("data")

        bridge.queryResultReady.connect(_capture)
        try:
            async_loop = web_bridge.shared_state.loop

            def _fetch(req_id):
                bridge.get_settings_async(req_id)
                deadline = async_loop.time() + 5.0

                async def _wait():
                    while req_id not in results and async_loop.time() < deadline:
                        await asyncio.sleep(0.01)

                async_loop.run_until_complete(_wait())
                return results.get(req_id)

            parsed = _fetch("s1")
            assert isinstance(parsed, dict)
            assert "language" in parsed

            bridge.save_setting("theme", json.dumps("dark"))
            reloaded = _fetch("s2")
            assert reloaded["theme"] == "dark"

            bridge.restore_default_settings()
            restored = _fetch("s3")
            assert restored["theme"] == "light"
        finally:
            bridge.queryResultReady.disconnect(_capture)

    def test_bridge_slots_file_operations(self, web_bridge):
        bridge = web_bridge.bridge

        results = {}

        def _capture(payload):
            if isinstance(payload, dict) and payload.get("request_id"):
                results[payload["request_id"]] = payload.get("data")

        bridge.queryResultReady.connect(_capture)
        try:
            async_loop = web_bridge.shared_state.loop

            # Test get_folder_tree_data_async
            bridge.get_folder_tree_data_async("tree_init")

            async def _wait_tree():
                deadline = async_loop.time() + 5.0
                while "tree_init" not in results and async_loop.time() < deadline:
                    await asyncio.sleep(0.01)

            async_loop.run_until_complete(_wait_tree())
            tree = results.get("tree_init")
            assert isinstance(tree, list)
            assert len(tree) >= 1

            root_id = tree[0]["id"]
            folder_repo = web_bridge.service.folder_repo
            new_folder_id = folder_repo.add_folder(root_id, "BridgeTestFolder")
            assert new_folder_id is not None

            def _wait_req(req_id):
                if async_loop is not None and not async_loop.is_running():

                    async def _drain():
                        for _ in range(200):
                            if req_id in results:
                                return
                            await asyncio.sleep(0.01)

                    async_loop.run_until_complete(_drain())

            bridge.rename_item_async(new_folder_id, "RenamedBridgeFolder", "folder", "rn")
            _wait_req("rn")
            assert results.get("rn", {}).get("success") is True

            bridge.move_items_async([{"id": new_folder_id, "type": "folder"}], root_id, "mv")
            _wait_req("mv")
            assert results.get("mv", {}).get("success") is True

            bridge.delete_items_async([{"id": new_folder_id, "type": "folder"}], "dl")
            _wait_req("dl")
            assert results.get("dl", {}).get("success") is True

            bridge.get_trash_items_async("tr")
            _wait_req("tr")
            trash = results.get("tr", {})
            assert "folders" in trash or "files" in trash
        finally:
            bridge.queryResultReady.disconnect(_capture)

    @pytest.mark.asyncio
    async def test_bridge_slots_transfer(self, web_bridge):
        running_loop = asyncio.get_running_loop()
        web_bridge.shared_state.loop = running_loop
        bridge = web_bridge.bridge
        results = {}

        def _capture(payload):
            if isinstance(payload, dict) and payload.get("request_id"):
                results[payload["request_id"]] = payload.get("data")

        bridge.queryResultReady.connect(_capture)
        try:
            bridge.cancel_transfer_async("non_existent_task", "c1")
            bridge.pause_transfer_async("non_existent_task", "p1")
            bridge.resume_transfer_async("non_existent_task", "r1")
            bridge.remove_transfer_history_async("non_existent_task", "rm1")
            for _ in range(100):
                if {"c1", "p1", "r1", "rm1"}.issubset(results.keys()):
                    break
                await asyncio.sleep(0.01)
        finally:
            bridge.queryResultReady.disconnect(_capture)

        assert results.get("c1") == {"success": True}
        assert results.get("p1") == {"success": True}
        assert results.get("r1") == {"success": True}
        assert results.get("rm1") == {"success": True}

    def test_bridge_notify_logout_complete_emits_signal(self, web_bridge):
        bridge = web_bridge.bridge
        emitted = []
        bridge.logout_completed.connect(lambda: emitted.append(True))
        bridge.notify_logout_complete()
        assert emitted == [True]

    def test_bridge_closes_unstarted_coroutines_without_warning(self, web_bridge):
        """Rejected or cancelled unstarted coroutines must be closed without RuntimeWarning."""
        bridge = web_bridge.bridge

        async def sample_coro():
            return {"success": True}

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", RuntimeWarning)

            # Cancelled background task closes wrapped unstarted coroutine when drained
            bridge._run_background_task(sample_coro(), None, "req-cancel")
            pending = list(web_bridge.shared_state.background_tasks)
            assert len(pending) >= 1
            for task in pending:
                task.cancel()
            bridge._loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))

            # 4. Scheduling failure inside _fire_and_forget closes both task_wrapper() and inner coro
            with patch.object(
                web_bridge.shared_state,
                "create_background_task",
                side_effect=RuntimeError("Event loop is closed"),
            ):
                with pytest.raises(RuntimeError, match="Event loop is closed"):
                    bridge._run_background_task(sample_coro(), None, "req-closed-loop")

            gc.collect()

        runtime_warnings = [w for w in caught if issubclass(w.category, RuntimeWarning)]
        assert runtime_warnings == []


class TestAppService:
    @pytest.mark.asyncio
    async def test_app_service_initialization(self, qapp):
        loop = asyncio.get_running_loop()
        service = TDriveService(loop=loop)
        try:
            assert service._shared_state.loop == loop
            assert service.db_handler is not None
            assert service.metadata_manager is not None
        finally:
            await service.close()

    def test_progress_adapter(self, web_bridge):
        service = web_bridge.service
        emitted_signals = []

        def mock_signal_emitter(data):
            emitted_signals.append(data)

        adapter = service._create_progress_adapter(mock_signal_emitter)

        # Emit status update
        adapter("task_100", "test.txt", 500, 1000, "transferring", 100)
        assert len(emitted_signals) == 1
        assert emitted_signals[0]["id"] == "task_100"
        assert emitted_signals[0]["status"] == "transferring"

        # Emit delta update
        adapter("task_100", 500, 100)
        assert len(emitted_signals) >= 1

    @pytest.mark.asyncio
    async def test_check_startup_login(self, web_bridge):
        service = web_bridge.service
        with patch.object(service._auth_service, "check_startup_login", AsyncMock(return_value={"logged_in": False})):
            res = await service.check_startup_login()
            assert res == {"logged_in": False}

    @pytest.mark.asyncio
    async def test_logout_cancels_timer_and_background_tasks(self, qapp):
        """Verify logout cancels debounced upload timer and background tasks without cancelling itself."""
        loop = asyncio.get_running_loop()
        service = TDriveService(loop=loop)
        bg_task = asyncio.create_task(asyncio.sleep(60))
        current = asyncio.current_task()
        mock_timer = MagicMock()
        try:
            service._shared_state.db_upload_timer = mock_timer
            service._shared_state.background_tasks.add(bg_task)
            if current is not None:
                service._shared_state.background_tasks.add(current)

            with (
                patch.object(
                    service._auth_service, "perform_logout", AsyncMock(return_value={"success": True})
                ) as mock_logout,
                patch.object(service._transfer_service, "shutdown"),
                patch.object(service.video_player, "stop", AsyncMock()),
            ):
                res = await service.logout()
                await asyncio.sleep(0)

            assert res == {"success": True}
            mock_timer.cancel.assert_called_once()
            assert service._shared_state.db_upload_timer is None
            assert bg_task.cancelled() or bg_task.done()
            assert current is None or not current.cancelling()
            mock_logout.assert_awaited_once()
        finally:
            if current is not None:
                service._shared_state.background_tasks.discard(current)
            await service.close()


class TestVideoPreviewRefreshBridgeAndService:
    def test_bridge_refresh_video_thumbnail_slot_schedules_background_task(self, web_bridge):
        bridge = web_bridge.bridge
        captured = {}

        def fake_run_task(coro, signal, request_id):
            captured["coro"] = coro
            captured["signal"] = signal
            captured["request_id"] = request_id

        with (
            patch.object(
                bridge._service,
                "refresh_video_thumbnail",
                new=AsyncMock(return_value={"success": True}),
            ) as mock_refresh,
            patch.object(bridge, "_run_background_task", side_effect=fake_run_task) as mock_run,
        ):
            bridge.refresh_video_thumbnail("42", "req-refresh")

        mock_refresh.assert_called_once_with(42)
        mock_run.assert_called_once()
        assert captured["signal"] == bridge.queryResultReady
        assert captured["request_id"] == "req-refresh"
        assert asyncio.run(asyncio.wait_for(captured["coro"], 1.0)) == {"success": True}

    @pytest.mark.asyncio
    async def test_refresh_video_thumbnail_missing_player_or_port_and_start_guard(self):
        from types import SimpleNamespace
        from core_app.presentation.web_bridge.service_mixins.media_preview_mixin import MediaPreviewServiceMixin

        method = MediaPreviewServiceMixin.refresh_video_thumbnail
        missing = SimpleNamespace(video_player=None)
        assert await method(missing, 7) == {"success": False, "error_code": ErrorCode.INTERNAL_ERROR}

        vp = MagicMock(runner=None, port=None)
        vp.start = AsyncMock()
        svc = SimpleNamespace(video_player=vp, _file_service=MagicMock())
        assert await method(svc, 7) == {"success": False, "error_code": ErrorCode.INTERNAL_ERROR}
        vp.start.assert_awaited_once()

        vp.start = AsyncMock(side_effect=RuntimeError("start boom"))
        assert await method(svc, 7) == {"success": False, "error_code": ErrorCode.INTERNAL_ERROR}

    @pytest.mark.asyncio
    async def test_refresh_video_thumbnail_starts_proxy_caches_and_invalidates(self):
        from types import SimpleNamespace
        from core_app.presentation.web_bridge.service_mixins.media_preview_mixin import MediaPreviewServiceMixin

        method = MediaPreviewServiceMixin.refresh_video_thumbnail
        vp = MagicMock()
        vp.runner = None
        vp.port = None
        vp.get_stream_url.return_value = "http://127.0.0.1:5555/stream/7?token=t"
        vp.get_thumb_url.return_value = "http://127.0.0.1:5555/thumb/7?token=t"

        async def _start():
            vp.runner = object()
            vp.port = 5555

        vp.start = AsyncMock(side_effect=_start)
        preview_service = MagicMock()
        preview_service.refresh_video_thumbnail = AsyncMock(return_value={"success": True, "version": 1700000000})
        svc = SimpleNamespace(
            video_player=vp,
            _file_service=SimpleNamespace(preview_service=preview_service),
        )

        res = await method(svc, 7)
        vp.start.assert_awaited_once()
        preview_service.refresh_video_thumbnail.assert_awaited_once_with(7, "http://127.0.0.1:5555/stream/7?token=t")
        vp.invalidate_file_info.assert_called_once_with(7)
        assert res == {
            "success": True,
            "version": 1700000000,
            "thumb_url": "http://127.0.0.1:5555/thumb/7?token=t&v=1700000000",
        }

        # Existing runner/port skips start; empty thumb URL and absent invalidate hook are guarded.
        preview_service.refresh_video_thumbnail = AsyncMock(return_value={"success": True, "version": 11})
        guarded_vp = SimpleNamespace(
            runner=object(),
            port=5555,
            get_stream_url=lambda _map_id: "http://127.0.0.1:5555/stream/7?token=g",
            get_thumb_url=lambda _map_id: "",
        )
        svc2 = SimpleNamespace(
            video_player=guarded_vp,
            _file_service=SimpleNamespace(preview_service=preview_service),
        )
        res2 = await method(svc2, 7)
        assert res2 == {"success": True, "version": 11}
        preview_service.refresh_video_thumbnail.assert_awaited_once_with(7, "http://127.0.0.1:5555/stream/7?token=g")

    @pytest.mark.asyncio
    async def test_refresh_video_thumbnail_failure_exception_and_cancellation(self):
        from types import SimpleNamespace
        from core_app.presentation.web_bridge.service_mixins.media_preview_mixin import MediaPreviewServiceMixin

        method = MediaPreviewServiceMixin.refresh_video_thumbnail
        vp = MagicMock()
        vp.runner = object()
        vp.port = 5555
        vp.get_stream_url.return_value = "http://127.0.0.1:5555/stream/9?token=t"
        vp.get_thumb_url.return_value = "http://127.0.0.1:5555/thumb/9?token=t"
        preview_service = MagicMock()
        preview_service.refresh_video_thumbnail = AsyncMock(
            return_value={"success": False, "error_code": ErrorCode.INVALID_OPERATION}
        )
        svc = SimpleNamespace(
            video_player=vp,
            _file_service=SimpleNamespace(preview_service=preview_service),
        )

        res = await method(svc, 9)
        assert res == {"success": False, "error_code": ErrorCode.INVALID_OPERATION}
        vp.invalidate_file_info.assert_not_called()

        preview_service.refresh_video_thumbnail = AsyncMock(side_effect=RuntimeError("cloud boom"))
        res_err = await method(svc, 9)
        assert res_err == {"success": False, "error_code": ErrorCode.INTERNAL_ERROR}
        vp.invalidate_file_info.assert_not_called()

        preview_service.refresh_video_thumbnail = AsyncMock(side_effect=asyncio.CancelledError())
        with pytest.raises(asyncio.CancelledError):
            await method(svc, 9)
