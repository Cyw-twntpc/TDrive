"""Unit tests for Bridge core primitives and all six domain mixin success/error paths."""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from PySide6.QtCore import QCoreApplication
from PySide6.QtNetwork import QNetworkProxy
from PySide6.QtWidgets import QApplication

from core_app.core.errors import ErrorCode
from core_app.core.settings_manager import SettingsManager
from core_app.presentation.native_ui.workspace.isolated_profile import apply_ingest_proxy
from core_app.presentation.web_bridge.api_bridge import Bridge


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _make_bridge(tmp_path, attach_runtime_callbacks: bool = False):
    """Create a Bridge backed by a MagicMock service and isolated asyncio event loop."""
    loop = asyncio.new_event_loop()
    tasks: list[asyncio.Task] = []

    def _create_bg(coro):
        t = loop.create_task(coro)
        tasks.append(t)
        return t

    service = MagicMock()
    service._shared_state = MagicMock()
    service._shared_state.create_background_task.side_effect = _create_bg
    service._shared_state.connection_emitter = None
    service._transfer_service = MagicMock()
    service._transfer_service.watcher = MagicMock()
    service._share_service = MagicMock()
    service.audio_player = MagicMock()
    service.ingest_service = MagicMock()
    service.ingest_service.ytdlp_manager = MagicMock()
    service.vendor_manager = MagicMock()
    service._preview_cache = MagicMock()

    bridge = Bridge(service, loop, attach_runtime_callbacks=attach_runtime_callbacks)
    sm = SettingsManager(settings_dir=str(tmp_path), settings_filename="bridge_settings.json")
    bridge._settings_manager = sm

    def _drain():
        if tasks:
            loop.run_until_complete(asyncio.gather(*tasks, return_exceptions=True))
            tasks.clear()

    def _close():
        try:
            _drain()
            bridge.detach()
            QCoreApplication.processEvents()
        finally:
            apply_ingest_proxy("")
            if not loop.is_closed():
                loop.close()

    return bridge, service, loop, _drain, _close


class TestBridgeCoreAndDetach:
    def test_retired_sync_wait_primitives_removed(self, qapp, tmp_path):
        bridge, _svc, _loop, _drain, close = _make_bridge(tmp_path)
        try:
            assert not hasattr(bridge, "_is_busy")
            assert not hasattr(bridge, "_wait_for_async")
            assert not hasattr(bridge, "_async_call")
        finally:
            close()

    def test_run_background_task_cancel_error_and_signals(self, qapp, tmp_path):
        bridge, svc, loop, drain, close = _make_bridge(tmp_path, attach_runtime_callbacks=True)
        try:
            results = []
            bridge.queryResultReady.connect(results.append)
            dropped = []
            bridge.external_paths_dropped.connect(dropped.append)
            drag = []
            bridge.external_drag_state_changed.connect(drag.append)
            comp = []
            bridge.component_progress_updated.connect(comp.append)

            bridge.emit_external_paths_dropped([])
            bridge.emit_external_paths_dropped(["C:/a.txt"])
            assert len(dropped) == 1
            bridge.emit_external_drag_state(True)
            assert drag == [True]

            # Component progress suppressed when active request exists
            bridge._active_component_requests["vlc"] = "req-1"
            bridge._emit_component_progress({"component": "vlc", "pct": 10})
            assert comp == []
            bridge._active_component_requests.clear()
            bridge._emit_component_progress({"component": "vlc", "pct": 50})
            assert comp == [{"component": "vlc", "pct": 50}]

            # Cancel unknown returns False
            assert bridge.cancel_request("missing") is False

            # Success, CancelledError, generic Exception
            async def _ok():
                return {"success": True}

            async def _hang():
                await asyncio.sleep(5)

            async def _fail():
                raise ValueError("bad")

            bridge._run_background_task(_ok(), bridge.queryResultReady, "r_ok")
            bridge._run_background_task(_hang(), bridge.queryResultReady, "r_can")
            loop.run_until_complete(asyncio.sleep(0))
            assert bridge.cancel_request("r_can") is True
            bridge._run_background_task(_fail(), bridge.queryResultReady, "r_err")
            drain()

            by_id = {r["request_id"]: r["data"] for r in results}
            assert by_id["r_ok"] == {"success": True}
            assert by_id["r_can"]["error_code"] == ErrorCode.CANCELLED
            assert by_id["r_err"]["error_code"] == ErrorCode.TASK_FAILED

            # Runtime callbacks and listeners detached cleanly via TDriveService facade
            bridge.detach()
            svc.detach_bridge_callbacks.assert_called_once_with(
                connection_emitter=bridge.connection_status_changed.emit,
                file_status_cb=bridge._emit_file_status,
                folder_refresh_cb=bridge._emit_folder_refresh,
                audio_state_cb=bridge._emit_audio_state,
                component_progress_cb=bridge._emit_component_progress,
            )

            # Calling after detach closes coroutine cleanly
            assert bridge._run_background_task(_ok(), bridge.queryResultReady, "r_after") is None
            assert bridge._fire_and_forget(_ok()) is None
        finally:
            close()


class TestAuthAndIngestMixins:
    def test_auth_mixin_sync_and_async_error_paths(self, qapp, tmp_path):
        bridge, svc, _loop, drain, close = _make_bridge(tmp_path)
        try:
            for name in (
                "verify_api_credentials",
                "start_qr_login",
                "send_code_request",
                "submit_verification_code",
                "submit_password",
                "perform_post_login_initialization",
                "get_user_info",
                "get_user_avatar",
                "reset_client_for_new_login_method",
                "logout",
                "detect_country_by_ip",
            ):
                setattr(svc, name, AsyncMock(side_effect=RuntimeError(f"{name} fail")))

            removed_sync_slots = (
                "verify_api_credentials",
                "start_qr_login",
                "send_code_request",
                "submit_verification_code",
                "submit_password",
                "perform_post_login_initialization",
                "get_user_info",
                "get_user_avatar",
                "reset_client_for_new_login_method",
                "logout",
            )
            for name in removed_sync_slots:
                assert not hasattr(bridge, name), f"Removed sync auth slot still present: {name}"

            login_emits, logout_emits = [], []
            bridge.login_and_initialization_complete.connect(lambda: login_emits.append(1))
            bridge.logout_completed.connect(lambda: logout_emits.append(1))
            bridge._pending_share_link = "tdrive://share/x"
            bridge.notify_login_complete()
            bridge.notify_logout_complete()
            assert login_emits == [1]
            assert logout_emits == [1]
            assert bridge._pending_share_link is None

            results = []
            bridge.queryResultReady.connect(results.append)
            bridge.detect_country_by_ip_async("a1")
            bridge.get_user_info_async("a2")
            bridge.get_user_avatar_async("a3")
            bridge.logout_async("a4")
            bridge.verify_api_credentials_async(1, "h", "a5")
            bridge.start_qr_login_async("a6")
            bridge.send_code_request_async("+1", "a7")
            bridge.submit_verification_code_async("123", "a8")
            bridge.submit_password_async("pw", "a9")
            bridge.perform_post_login_initialization_async("a10")
            bridge.reset_client_for_new_login_method_async("a11")
            drain()
            assert len(results) == 11
            assert all(r["data"]["error_code"] == ErrorCode.TASK_FAILED for r in results)
        finally:
            close()

    def test_ingest_mixin_all_slots_and_error_paths(self, qapp, tmp_path):
        bridge, svc, _loop, drain, close = _make_bridge(tmp_path)
        try:
            nav_events, ws_events, trans_events, jump_events, play_events, results = [], [], [], [], [], []
            bridge.nav_rail_state_changed.connect(nav_events.append)
            bridge.open_workspace_requested.connect(lambda w, p: ws_events.append((w, p)))
            bridge.page_transition_ready.connect(trans_events.append)
            bridge.telegram_jump_requested.connect(jump_events.append)
            bridge.play_video_requested.connect(lambda u, t: play_events.append((u, t)))
            bridge.queryResultReady.connect(results.append)

            bridge.sync_nav_rail_state('{"activePage": "files"}')
            bridge.sync_nav_rail_state("not-json")
            bridge.sync_nav_rail_state("[1,2]")
            assert nav_events == [{"activePage": "files"}, {}]

            bridge.open_web_browser_workspace("https://example.com")
            bridge.notify_page_transition_ready(7)
            bridge.request_telegram_jump("-1001", 42)
            bridge.request_telegram_link_jump("https://t.me/chan/9")
            assert ws_events == [("browser", json.dumps({"url": "https://example.com"}))]
            assert trans_events == [7]
            assert len(jump_events) == 2

            svc.list_tg_dialogs = AsyncMock(return_value={"success": True, "dialogs": []})
            svc.list_tg_forum_topics = AsyncMock(return_value={"success": True, "topics": []})
            svc.list_tg_messages = AsyncMock(return_value={"success": True, "messages": []})
            svc.resolve_tg_target = AsyncMock(
                side_effect=[None, {"chat_id": None, "username": "u"}, {"chat_id": -1001, "msg_id": 5}]
            )
            svc.get_original_tg_source = MagicMock(return_value={"chat_id": -1001, "msg_id": 5})
            svc.prepare_tg_video_preview = AsyncMock(
                return_value={"success": True, "url": "http://127.0.0.1:9/tg_preview/1/2", "title": "Vid"}
            )
            svc.enqueue_telegram_ingest = AsyncMock(return_value={"success": True})
            svc.parse_ingest_url = AsyncMock(return_value={"success": True})
            svc.enqueue_web_ingest = AsyncMock(return_value={"success": True})
            svc.cancel_ingest_task = AsyncMock(return_value={"success": True})
            svc.get_ingest_tools_status = MagicMock(return_value={"ffmpeg": {}})
            svc.update_ytdlp_tool = AsyncMock(return_value={"success": True})
            svc.get_ingest_task_log = MagicMock(return_value={"success": True, "log": ""})
            svc.recover_unfinished_ingests = AsyncMock(return_value={"success": True})

            bridge.list_tg_dialogs_async("q", "i1")
            bridge.list_tg_forum_topics_async("bad", "i2")
            bridge.list_tg_forum_topics_async("-1001", "i3")
            bridge.list_tg_messages_async("bad", "{}", "i4")
            bridge.list_tg_messages_async("-1001", '{"limit": 10}', "i5")
            bridge.resolve_tg_link_async("https://t.me/none", "i6")
            bridge.resolve_tg_link_async("https://t.me/offline", "i7")
            bridge.resolve_tg_link_async("https://t.me/ok/5", "i8")
            bridge.get_original_tg_source_async(1, "i9")
            bridge.play_tg_preview_video_async("bad", 1, "t", "i10")
            bridge.play_tg_preview_video_async("-1001", 2, "Vid", "i11")
            bridge.enqueue_telegram_ingest_async('{"items": [], "mode": "forward"}', "i12")
            bridge.parse_ingest_url_async('{"url": "https://example.com"}', "i13")
            bridge.enqueue_web_ingest_async('{"url": "https://example.com", "time_frame": [1, 10]}', "i14")
            bridge.cancel_ingest_task_async("t1", "i15")
            bridge.get_ingest_tools_status_async("i16")
            bridge.update_ytdlp_async(True, "i17")
            bridge.get_ingest_task_log_async("t1", "i18")
            bridge.recover_unfinished_ingests_async("i19")
            drain()

            by_id = {r["request_id"]: r["data"] for r in results}
            assert by_id["i2"]["error_code"] == ErrorCode.INVALID_OPERATION
            assert by_id["i4"]["error_code"] == ErrorCode.INVALID_OPERATION
            assert by_id["i6"]["error_code"] == ErrorCode.INGEST_SOURCE_UNAVAILABLE
            assert by_id["i7"]["error_code"] == ErrorCode.CONNECTION_FAILED
            assert by_id["i8"]["success"] is True
            assert by_id["i10"]["error_code"] == ErrorCode.INVALID_OPERATION
            assert play_events == [("http://127.0.0.1:9/tg_preview/1/2", "Vid")]
            assert svc.enqueue_web_ingest.call_args.kwargs["time_frame"] == (1, 10)
        finally:
            close()


class TestFilesTransferShareSystemMixins:
    def test_transfer_mixin_sync_async_and_errors(self, qapp, tmp_path):
        bridge, svc, _loop, drain, close = _make_bridge(tmp_path)
        try:
            svc.upload_files = MagicMock(return_value={"success": True})
            svc.upload_folder = MagicMock(return_value={"success": True})
            svc.download_items = MagicMock(return_value={"success": True})
            svc.cancel_transfer = MagicMock(side_effect=RuntimeError("cancel fail"))
            svc.pause_transfer = MagicMock(side_effect=RuntimeError("pause fail"))
            svc.resume_transfer = MagicMock(side_effect=RuntimeError("resume fail"))
            svc.remove_transfer_history = MagicMock(return_value={"success": True})
            svc.remove_transfer_history_async = AsyncMock(side_effect=RuntimeError("rm fail"))
            svc.get_incomplete_transfers = MagicMock(return_value={"success": True})
            svc.get_all_file_statuses = MagicMock(return_value={"success": True})
            svc.get_transfer_config = MagicMock(return_value={"success": True})
            svc.reorder_queued_tasks = MagicMock(return_value={"success": True, "reordered": 2})

            results = []
            bridge.queryResultReady.connect(results.append)
            bridge.get_incomplete_transfers_async("t1")
            bridge.get_all_file_statuses_async("t2")
            bridge.get_initial_stats_async("t3")
            bridge.upload_files_async(1, ["a"], "t4")
            bridge.upload_folder_async(1, "d", "tid", "t5")
            bridge.download_items_async([], "d", "t6")
            bridge.cancel_transfer_async("tid", "t7")
            bridge.pause_transfer_async("tid", "t8")
            bridge.resume_transfer_async("tid", "t9")
            bridge.remove_transfer_history_async("tid", "t10")
            bridge.reorder_transfers_async("bad-json", "t11")
            bridge.reorder_transfers_async('["a", "b"]', "t12")
            drain()

            by_id = {r["request_id"]: r["data"] for r in results}
            assert by_id["t7"]["error_code"] == ErrorCode.TASK_FAILED
            assert by_id["t8"]["error_code"] == ErrorCode.TASK_FAILED
            assert by_id["t9"]["error_code"] == ErrorCode.TASK_FAILED
            assert by_id["t10"]["error_code"] == ErrorCode.TASK_FAILED
            assert by_id["t11"] == {"success": False, "reordered": 0}
            assert by_id["t12"]["reordered"] == 2
        finally:
            close()

    def test_files_mixin_all_slots_and_errors(self, qapp, tmp_path):
        bridge, svc, _loop, drain, close = _make_bridge(tmp_path)
        try:
            svc.get_media_server_info = MagicMock(return_value={"port": 1234})
            svc.get_thumbnail_urls = AsyncMock(return_value={"success": True})
            svc.preload_image = AsyncMock()
            svc.get_thumbnails = AsyncMock(return_value={"success": True})
            svc.get_preview = AsyncMock(return_value={"success": True})
            svc.get_preview_file = AsyncMock(return_value={"success": True})
            svc.load_full_document = AsyncMock(return_value={"success": True})
            svc.get_preview_text = AsyncMock(return_value={"success": True})
            svc.get_text_page = AsyncMock(return_value={"success": True})
            svc.play_video = AsyncMock(
                side_effect=[
                    {"success": True, "stale": False, "stream_url": "http://127.0.0.1/s", "file_name": "a.mp4"},
                    {"success": True, "stale": True, "stream_url": "http://127.0.0.1/stale"},
                    RuntimeError("vlc boom"),
                ]
            )
            svc.play_audio = AsyncMock(return_value={"success": True})
            svc.control_audio = MagicMock(return_value={"success": True})
            svc.preload_audio = AsyncMock()
            svc.get_all_audio_files = MagicMock(return_value={"success": True, "items": []})
            svc.get_playlists = MagicMock(return_value={"success": True, "playlists": []})
            svc.get_playlist_items = MagicMock(return_value={"success": True, "items": []})
            svc.create_playlist = MagicMock(return_value={"success": True})
            svc.rename_playlist = MagicMock(return_value={"success": True})
            svc.delete_playlist = MagicMock(return_value={"success": True})
            svc.add_to_playlist = MagicMock(return_value={"success": True})
            svc.remove_from_playlist = MagicMock(return_value={"success": True})
            svc.reorder_playlist_items = MagicMock(return_value={"success": True})
            svc.get_folder_contents = AsyncMock(return_value={"success": True})
            svc.search_db_items = AsyncMock()
            svc.get_folder_tree_data = MagicMock(return_value=[{"id": 1}])
            svc.get_folder_contents_recursive = AsyncMock(return_value={"success": True})
            svc.get_file_extended_details = AsyncMock(return_value={"success": True})
            for fn in (
                "create_folder",
                "rename_item",
                "delete_items",
                "restore_items",
                "delete_items_permanently",
                "empty_trash",
                "get_trash_items",
                "move_items",
            ):
                setattr(svc, fn, AsyncMock(return_value={"success": True}))

            play_events, results = [], []
            bridge.play_video_requested.connect(lambda u, n: play_events.append((u, n)))
            bridge.queryResultReady.connect(results.append)

            assert bridge.get_media_server_info() == {"port": 1234}
            bridge.preload_image(1)
            bridge.preload_audio(2)
            assert bridge.control_audio("pause", 0)["success"] is True
            assert bridge.get_all_audio_files()["success"] is True
            assert bridge.get_playlists()["success"] is True
            assert bridge.get_playlist_items("p1")["success"] is True
            assert bridge.create_playlist("p1")["success"] is True
            assert bridge.rename_playlist("p1", "p2")["success"] is True
            assert bridge.delete_playlist("p1")["success"] is True
            assert bridge.add_to_playlist("p1", "bad-json")["success"] is True
            assert bridge.remove_from_playlist("p1", 1)["success"] is True
            assert bridge.reorder_playlist_items("p1", "[1,2]")["success"] is True
            assert bridge.get_folder_tree_data() == [{"id": 1}]

            bridge.get_thumbnail_urls(1, "f1")
            bridge.get_thumbnails(1, "f2")
            bridge.get_preview(1, "f3")
            bridge.get_preview_file(1, "f4")
            bridge.load_full_document(1, "f5")
            bridge.get_preview_text(1, "f6")
            bridge.get_text_page(1, 0, "f7")
            bridge.play_video(1, "pv_ok")
            bridge.play_video(2, "pv_stale")
            bridge.play_video(3, "pv_err")
            bridge.play_audio(1, "f8")
            bridge.control_audio_async("play", 0, "f9")
            bridge.get_all_audio_files_async("f10")
            bridge.get_playlists_async("f11")
            bridge.get_playlist_items_async("p1", "f12")
            bridge.create_playlist_async("p1", "f13")
            bridge.rename_playlist_async("p1", "p2", "f14")
            bridge.delete_playlist_async("p1", "f15")
            bridge.add_to_playlist_async("p1", "[1]", "f16")
            bridge.remove_from_playlist_async("p1", 1, "f17")
            bridge.reorder_playlist_items_async("p1", "[1]", "f18")
            bridge.get_folder_contents(1, "f19")
            bridge.search_db_items(1, "q", "f20")
            bridge.get_folder_tree_data_async("f21")
            bridge.get_folder_contents_recursive_async(1, "f22")
            bridge.create_folder_async(1, "n", "f23")
            bridge.rename_item_async(1, "n", "file", "f24")
            bridge.delete_items_async([], "f25")
            bridge.restore_items_async([], "f26")
            bridge.delete_items_permanently_async([], "f27")
            bridge.empty_trash_async("f28")
            bridge.get_trash_items_async("f29")
            bridge.move_items_async([], 1, "f30")
            bridge.get_file_extended_details_async(1, "f31")
            drain()

            assert play_events == [("http://127.0.0.1/s", "a.mp4")]
            by_id = {r["request_id"]: r["data"] for r in results}
            assert by_id["pv_err"]["error_code"] == ErrorCode.TASK_FAILED
            assert by_id["f31"]["success"] is True
        finally:
            close()

    def test_share_mixin_lifecycle_progress_and_cancel(self, qapp, tmp_path):
        bridge, svc, loop, drain, close = _make_bridge(tmp_path)
        try:
            links, progress, finished, results = [], [], [], []
            bridge.share_link_received.connect(links.append)
            bridge.share_progress_updated.connect(progress.append)
            bridge.share_operation_finished.connect(finished.append)
            bridge.queryResultReady.connect(results.append)

            bridge.set_pending_share_link("  tdrive://share/abc  ")
            assert bridge.consume_pending_share_link() == "tdrive://share/abc"
            assert bridge.consume_pending_share_link() == ""
            bridge.deliver_share_link("   ")
            bridge.deliver_share_link("tdrive://share/xyz")
            assert links == ["tdrive://share/xyz"]

            async def _create(items, progress_callback=None):
                progress_callback({"pct": 50})
                return {"success": True, "count": len(items)}

            async def _slow(_link, progress_callback=None):
                progress_callback({"pct": 10})
                await asyncio.sleep(5)

            svc.create_share = AsyncMock(side_effect=_create)
            svc.preview_share = AsyncMock(side_effect=_slow)
            svc.import_share = AsyncMock(side_effect=RuntimeError("import fail"))
            svc.get_shares = AsyncMock(return_value={"success": True, "shares": []})
            svc.delete_share = AsyncMock(return_value={"success": True})

            bridge.create_share_async('[{"id": 1}]', "s1")
            bridge.preview_share_async("tdrive://share/x", "s2")
            loop.run_until_complete(asyncio.sleep(0))
            assert bridge.cancel_share_operation("s2") is True
            assert bridge.cancel_share_operation("unknown") is False
            bridge.import_share_async("tdrive://share/bad", "s3")
            bridge.get_shares_async("s4")
            bridge.delete_share_async(9, "s5")
            drain()

            fin_by_id = {f["request_id"]: f["data"] for f in finished}
            assert fin_by_id["s1"] == {"success": True, "count": 1}
            assert fin_by_id["s2"]["error_code"] == ErrorCode.CANCELLED
            assert fin_by_id["s3"]["error_code"] == ErrorCode.TASK_FAILED
            assert fin_by_id["s5"]["success"] is True
            assert any(p["request_id"] == "s1" and p["pct"] == 50 for p in progress)
            assert results[0]["request_id"] == "s4"
        finally:
            close()

    def test_system_mixin_settings_dialogs_updates_and_components(self, qapp, tmp_path):
        bridge, svc, _loop, drain, close = _make_bridge(tmp_path)
        try:
            win_actions, themes, langs, results, comp_prog, comp_fin, upd_prog, upd_fin, install_req = (
                [],
                [],
                [],
                [],
                [],
                [],
                [],
                [],
                [],
            )
            bridge.window_action.connect(win_actions.append)
            bridge.theme_changed.connect(themes.append)
            bridge.language_changed.connect(langs.append)
            bridge.queryResultReady.connect(results.append)
            bridge.component_progress_updated.connect(comp_prog.append)
            bridge.component_operation_finished.connect(comp_fin.append)
            bridge.update_progress_updated.connect(upd_prog.append)
            bridge.update_operation_finished.connect(upd_fin.append)
            bridge.update_install_requested.connect(lambda: install_req.append(1))

            bridge.minimize_window()
            bridge.close_window()
            bridge.handle_drag_start(1, 2)
            bridge.handle_drag_move(3, 4)
            bridge.handle_drag_end()
            assert win_actions == ["minimize", "close"]
            assert bridge.get_os_sep()

            sample_file = tmp_path / "f.txt"
            sample_file.write_text("hi", encoding="utf-8")
            classified = json.loads(bridge.classify_local_paths(json.dumps([str(sample_file), str(tmp_path), "", 123])))
            assert classified["files"] == [str(sample_file)]
            assert classified["folders"] == [str(tmp_path)]
            assert json.loads(bridge.classify_local_paths("bad-json")) == {"files": [], "folders": []}

            with (
                patch(
                    "core_app.presentation.web_bridge.bridge_mixins.system_mixin.core_select_files", return_value=["a"]
                ),
                patch(
                    "core_app.presentation.web_bridge.bridge_mixins.system_mixin.core_select_directory",
                    return_value="d",
                ),
                patch(
                    "core_app.presentation.web_bridge.bridge_mixins.system_mixin.reveal_in_explorer", return_value=True
                ),
                patch(
                    "core_app.presentation.web_bridge.bridge_mixins.system_mixin.check_path_exists", return_value=True
                ),
                patch(
                    "core_app.presentation.web_bridge.bridge_mixins.system_mixin.QDesktopServices.openUrl",
                    return_value=True,
                ),
                patch("core_app.application.system.autostart_manager.set_autostart_enabled") as auto_mock,
                patch("os.startfile", create=True),
            ):
                assert bridge.select_files(True, "t") == ["a"]
                assert bridge.select_directory("t") == "d"
                assert bridge.show_item_in_folder("p") is True
                assert bridge.check_local_exists("p") is True
                assert bridge.open_external_url("https://example.com") is True
                assert bridge.open_external_url("http://insecure.example.com") is False
                assert bridge.open_logs_folder() is True

                # Save every special setting branch
                bridge.save_setting("maxConcurrentTransfers", "5")
                bridge.save_setting("theme", "dark")
                bridge.save_setting("autoDetectClipboardShare", "true")
                bridge.save_setting("clipboardWatchMediaUrls", "true")
                bridge.save_setting("minimizeToTrayOnClose", "false")
                bridge.save_setting("transferSpeedLimitEnabled", "true")
                bridge.save_setting("uploadSpeedLimitMbps", "10")
                bridge.save_setting("downloadSpeedLimitMbps", "20")
                bridge.save_setting("preventSleepDuringTransfer", "true")
                bridge.save_setting("previewCacheLimitGb", "not-an-int")
                bridge.save_setting("autoStartOnBoot", "true")
                bridge.save_setting("language", "en-US")
                bridge.save_setting("ingestProxy", "http://127.0.0.1:8888")
                bridge.save_setting("customKey", "customVal")
                assert json.loads(bridge.get_settings())["customKey"] == "customVal"
                assert QNetworkProxy.applicationProxy().port() == 8888
                auto_mock.assert_called()

                bridge.restore_default_settings()
                assert QNetworkProxy.applicationProxy().type() == QNetworkProxy.ProxyType.NoProxy

            # Clipboard normal & exception branches
            fake_cb = MagicMock()
            fake_cb.text.return_value = "hello"
            with patch(
                "core_app.presentation.web_bridge.bridge_mixins.system_mixin.QApplication.clipboard",
                return_value=fake_cb,
            ):
                assert bridge.copy_to_clipboard("abc") is True
                assert bridge.read_from_clipboard() == "hello"
            with patch(
                "core_app.presentation.web_bridge.bridge_mixins.system_mixin.QApplication.clipboard",
                side_effect=RuntimeError("cb fail"),
            ):
                assert bridge.copy_to_clipboard("abc") is False
                assert bridge.read_from_clipboard() == ""

            # Async system, component, and update slots
            svc.get_system_diagnostics = MagicMock(return_value={"ok": True})
            svc.force_cloud_sync = AsyncMock(return_value={"success": True})
            svc.clear_preview_cache = MagicMock(return_value={"success": True})
            svc.get_components_status = MagicMock(return_value={"vlc": {}})

            async def _dl_comp(name, reinstall=False, progress_callback=None):
                progress_callback({"component": name, "pct": 75})
                return {"success": True}

            async def _dl_upd(progress_callback=None):
                progress_callback({"pct": 90})
                return {"success": True}

            svc.download_component = AsyncMock(side_effect=_dl_comp)
            svc.cancel_component_download = MagicMock(return_value={"success": True})
            svc.check_for_updates = AsyncMock(return_value={"success": True})
            svc.download_update = AsyncMock(side_effect=_dl_upd)
            svc.cancel_update_download = MagicMock(return_value={"success": True})
            svc.skip_update_version = MagicMock(return_value={"success": True})
            svc.prepare_update_install = MagicMock(side_effect=[{"success": False}, {"success": True}])

            bridge.get_settings_async("sys1")
            bridge.get_system_diagnostics_async("sys2")
            bridge.force_cloud_sync_async("sys3")
            bridge.clear_preview_cache_async("sys4")
            bridge.get_components_status_async("sys5")
            bridge.download_component_async("ffmpeg", True, "cmp1")
            assert bridge.cancel_component_download("ffmpeg")["success"] is True
            bridge.check_for_updates_async(True, "sys6")
            bridge.download_update_async("upd1")
            assert bridge.cancel_update_download()["success"] is True
            assert bridge.skip_update_version("9.9.9")["success"] is True
            bridge.install_update_async("bad.exe", "inst1")
            bridge.install_update_async("good.exe", "inst2")
            drain()

            assert comp_prog and comp_prog[0]["request_id"] == "cmp1"
            assert "ffmpeg" not in bridge._active_component_requests
            assert comp_fin[0]["data"]["success"] is True
            assert upd_prog and upd_prog[0]["request_id"] == "upd1"
            assert upd_fin[0]["data"]["success"] is True
            assert install_req == [1]
        finally:
            close()


class TestPhase1AsyncHardeningRegressions:
    def test_batch_rename_files_async_empty_emits_dict_payload(self, qapp, tmp_path):
        bridge, _svc, _loop, _drain, close = _make_bridge(tmp_path)
        try:
            results = []
            bridge.queryResultReady.connect(results.append)
            bridge.batch_rename_files_async("[]", "br_empty")
            bridge.batch_rename_files_async("not-json", "br_bad")
            assert len(results) == 2
            for payload, req_id in zip(results, ("br_empty", "br_bad")):
                assert isinstance(payload, dict)
                assert payload["request_id"] == req_id
                assert payload["data"] == {"success": False, "error_code": ErrorCode.INVALID_OPERATION}
        finally:
            close()

    def test_reorder_transfers_async_runs_on_event_loop_thread(self, qapp, tmp_path):
        import threading

        bridge, svc, _loop, drain, close = _make_bridge(tmp_path)
        try:
            loop_thread_id = threading.get_ident()
            seen_threads = []

            def _record_reorder(ordered_ids):
                seen_threads.append(threading.get_ident())
                return {"success": True, "reordered": len(ordered_ids)}

            svc.reorder_queued_tasks = _record_reorder
            results = []
            bridge.queryResultReady.connect(results.append)
            bridge.reorder_transfers_async('["t2", "t1"]', "ro_thread")
            drain()

            assert seen_threads == [loop_thread_id]
            assert results[0]["data"] == {"success": True, "reordered": 2}
        finally:
            close()

    @pytest.mark.asyncio
    async def test_transfer_async_control_preserves_on_loop_vs_off_loop_order(self):
        import threading
        from core_app.application.transfer.transfer_service import TransferService

        loop_thread_id = threading.get_ident()
        events = []

        ts = TransferService.__new__(TransferService)
        ts._cancelled_task_ids = set()
        ts._network_paused_task_ids = {"t1"}
        ts._active_sub_tasks = {"t1": {"s1"}}
        ts.shared_state = MagicMock()
        ts.shared_state.loop = asyncio.get_running_loop()
        ts.shared_state.active_tasks = {}
        ts.shared_state.create_background_task = lambda coro: coro.close()
        ts.sync_sleep_inhibition = lambda: events.append(("sync_sleep", threading.get_ident()))
        ts.watcher = MagicMock()
        ts.watcher.remove_watch = lambda tid: events.append(("remove_watch", tid, threading.get_ident()))
        ts.watcher.add_watch = lambda tid, pid, wtype: events.append(("add_watch", tid, threading.get_ident()))

        ctrl = MagicMock()
        ctrl.mark_paused = lambda tid, **kw: events.append(("mark_paused_db", tid, threading.get_ident()))
        ctrl.pause_all_sub_tasks = MagicMock(side_effect=lambda tid: asyncio.sleep(0))
        ctrl.get_task = lambda tid: {"task_id": tid, "type": "upload"}
        ctrl.get_created_artifacts = lambda tid: []
        ctrl.remove_task = lambda tid: events.append(("remove_task_db", tid, threading.get_ident()))
        ctrl.get_incomplete_transfers = lambda: {
            "uploads": {
                "u1": {
                    "is_folder": False,
                    "status": "paused",
                    "file_path": "a.bin",
                    "parent_id": 1,
                    "total_size": 10,
                    "file_hash": "abc",
                    "transferred_parts": [],
                }
            },
            "downloads": {},
        }
        ctrl.queue_repo = None
        ctrl.mark_sub_task_completed = lambda tid, sid: events.append(("mark_done_db", tid, threading.get_ident()))
        ts.controller = ctrl
        ts._is_upload_persisted_in_main_db = lambda *args, **kwargs: True
        ts._cleanup_task_data = AsyncMock()

        res = await ts.cancel_transfer_async("t1")
        assert res == {"success": True}
        assert "t1" in ts._cancelled_task_ids
        assert "t1" not in ts._network_paused_task_ids
        assert "t1" not in ts._active_sub_tasks

        # DB writes must have run off the event loop thread; watcher/sleep on the event loop thread.
        by_op = {ev[0]: ev[-1] for ev in events}
        assert by_op["mark_paused_db"] != loop_thread_id
        assert by_op["remove_task_db"] != loop_thread_id
        assert by_op["remove_watch"] == loop_thread_id
        assert by_op["sync_sleep"] == loop_thread_id

        events.clear()
        all_tasks = await ts.get_incomplete_transfers_async()
        assert all_tasks["uploads"]["u1"]["status"] == "completed"
        by_op = {ev[0]: ev[-1] for ev in events}
        assert by_op["mark_done_db"] != loop_thread_id
        assert by_op["add_watch"] == loop_thread_id
