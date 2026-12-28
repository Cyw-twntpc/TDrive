"""Unit tests for MainWindow Win32 frameless shell, request interceptor, and video fullscreen."""

"""
Exhaustive unit tests for TDrive presentation layer:
- web_bridge/ (api_bridge.py, app_service.py)
- native_ui/ (gui_utils.py)
"""

import os
import gc
import json
import asyncio
import pytest
from unittest.mock import MagicMock, AsyncMock, patch

from core_app.presentation.web_bridge.api_bridge import Bridge


def _teardown_qt_window(win, qapp) -> None:
    """Deterministically detach WebEngine/WebChannel hooks and flush C++ deletion before exit."""
    if win is None:
        return
    if hasattr(win, "_is_logging_out"):
        win._is_logging_out = True
    if hasattr(win, "_is_ready_to_close"):
        win._is_ready_to_close = True
    for method in (
        "_disconnect_app_state_signal",
        "_detach_request_interceptor",
        "_detach_web_channel",
        "_dispose_web_view",
    ):
        fn = getattr(win, method, None)
        if callable(fn):
            try:
                fn()
            except Exception:
                pass
    try:
        win.close()
    except Exception:
        pass
    try:
        win.deleteLater()
    except Exception:
        pass
    if qapp is not None:
        qapp.processEvents()
    gc.collect()


class TestMainWindowFramelessAndProxy:
    def test_main_window_webengine_attrs_and_exit_confirmation(self, qapp, web_bridge):
        from PySide6.QtGui import QCloseEvent
        from PySide6.QtWidgets import QMessageBox
        from PySide6.QtWebEngineCore import QWebEngineSettings
        from core_app.presentation.native_ui.windows.main_window import LocalMediaRequestInterceptor, MainWindow

        win = MainWindow(web_bridge.service, web_bridge.bridge._loop)
        try:
            settings = win.web_view.page().settings()
            assert settings.testAttribute(QWebEngineSettings.WebAttribute.AllowRunningInsecureContent) is False
            assert settings.testAttribute(QWebEngineSettings.WebAttribute.LocalContentCanAccessRemoteUrls) is True
            assert isinstance(win._request_interceptor, LocalMediaRequestInterceptor)

            # 1. Active transfers + user cancels exit -> event ignored, shutdown not started
            with (
                patch.object(web_bridge.service._transfer_service, "has_active_transfers", return_value=True),
                patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.No) as mock_q,
                patch.object(win, "_graceful_shutdown", new_callable=MagicMock) as mock_shutdown,
            ):
                ev = QCloseEvent()
                win.closeEvent(ev)
                assert ev.isAccepted() is False
                mock_q.assert_called_once()
                mock_shutdown.assert_not_called()

            # 2. Active transfers + user confirms exit -> triggers graceful shutdown
            fake_task = MagicMock()
            with (
                patch.object(web_bridge.service._transfer_service, "has_active_transfers", return_value=True),
                patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes),
                patch("asyncio.create_task", return_value=fake_task) as mock_create_task,
                patch.object(win, "_graceful_shutdown", new_callable=MagicMock) as mock_shutdown,
                patch.object(win, "hide"),
            ):
                ev = QCloseEvent()
                win.closeEvent(ev)
                assert ev.isAccepted() is False
                mock_shutdown.assert_called_once()
                mock_create_task.assert_called_once()
                web_bridge.shared_state.background_tasks.discard(fake_task)

            # 3. Idle transfers -> no confirmation prompt, proceeds directly to shutdown
            fake_task_idle = MagicMock()
            with (
                patch.object(web_bridge.service._transfer_service, "has_active_transfers", return_value=False),
                patch.object(QMessageBox, "question") as mock_q,
                patch("asyncio.create_task", return_value=fake_task_idle) as mock_create_task,
                patch.object(win, "_graceful_shutdown", new_callable=MagicMock) as mock_shutdown,
                patch.object(win, "hide"),
            ):
                ev = QCloseEvent()
                win.closeEvent(ev)
                mock_q.assert_not_called()
                mock_shutdown.assert_called_once()
                mock_create_task.assert_called_once()
                web_bridge.shared_state.background_tasks.discard(fake_task_idle)
        finally:
            _teardown_qt_window(win, qapp)

    def test_bridge_classify_paths_concurrency_and_reorder(self, web_bridge, tmp_path):
        bridge = web_bridge.bridge
        transfer_service = web_bridge.service._transfer_service
        orig_limit = transfer_service.concurrency_limit

        sample_file = tmp_path / "doc.txt"
        sample_file.write_text("hello", encoding="utf-8")
        sample_dir = tmp_path / "folder_a"
        sample_dir.mkdir()
        missing_path = tmp_path / "does_not_exist.txt"

        try:
            classified = json.loads(
                bridge.classify_local_paths(json.dumps([str(sample_file), str(sample_dir), str(missing_path)]))
            )
            assert classified == {"files": [str(sample_file)], "folders": [str(sample_dir)]}
            assert json.loads(bridge.classify_local_paths("{bad json")) == {"files": [], "folders": []}

            with patch.object(
                transfer_service, "set_concurrency_limit", wraps=transfer_service.set_concurrency_limit
            ) as mock_set_limit:
                # Increase from default 3 to 7 avoids async drain task scheduling
                bridge.save_setting("maxConcurrentTransfers", "7")
                mock_set_limit.assert_called_with(7)
                assert transfer_service.concurrency_limit == 7

                # Restore back to 3 using patched semaphore acquire waitfree drain cleanup
                with patch.object(web_bridge.shared_state, "create_background_task", side_effect=lambda c: c.close()):
                    bridge.restore_default_settings()
                assert transfer_service.concurrency_limit == 3

            results = {}

            def _capture(payload):
                if isinstance(payload, dict) and payload.get("request_id"):
                    results[payload["request_id"]] = payload.get("data")

            bridge.queryResultReady.connect(_capture)
            try:
                with patch.object(
                    web_bridge.service, "reorder_queued_tasks", return_value={"success": True, "reordered": 2}
                ) as mock_reorder:
                    bridge.reorder_transfers_async(json.dumps(["t2", "t1"]), "ro_ok")
                    bridge.reorder_transfers_async("{bad-json", "ro_bad")
                    async_loop = web_bridge.shared_state.loop
                    if async_loop is not None and not async_loop.is_running():

                        async def _drain():
                            for _ in range(100):
                                if {"ro_ok", "ro_bad"}.issubset(results.keys()):
                                    return
                                await asyncio.sleep(0.01)

                        async_loop.run_until_complete(_drain())
                    assert results.get("ro_ok") == {"success": True, "reordered": 2}
                    mock_reorder.assert_called_once_with(["t2", "t1"])
                    assert results.get("ro_bad") == {"success": False, "reordered": 0}
            finally:
                bridge.queryResultReady.disconnect(_capture)
        finally:
            transfer_service.concurrency_limit = orig_limit

    def test_main_window_external_drop_emits_only_for_local_paths(self, qapp, web_bridge, tmp_path):
        from PySide6.QtCore import QPoint, QPointF, QMimeData, Qt, QUrl
        from PySide6.QtGui import QDragEnterEvent, QDropEvent
        from core_app.presentation.native_ui.windows.main_window import MainWindow, TDriveWebEngineView

        local_file = tmp_path / "dropped.txt"
        local_file.write_text("payload", encoding="utf-8")

        win = MainWindow(web_bridge.service, web_bridge.bridge._loop)
        emitted_payloads = []
        win.bridge.external_paths_dropped.connect(emitted_payloads.append)
        try:
            assert isinstance(win.web_view, TDriveWebEngineView)

            local_mime = QMimeData()
            local_mime.setUrls([QUrl.fromLocalFile(str(local_file)), QUrl("https://example.com/ignored")])
            assert TDriveWebEngineView.extract_local_paths(local_mime) == [
                QUrl.fromLocalFile(str(local_file)).toLocalFile()
            ]

            drag_ev = QDragEnterEvent(
                QPoint(10, 10),
                Qt.DropAction.CopyAction,
                local_mime,
                Qt.MouseButton.LeftButton,
                Qt.KeyboardModifier.NoModifier,
            )
            win.web_view.dragEnterEvent(drag_ev)
            assert drag_ev.isAccepted() is True

            drop_ev = QDropEvent(
                QPointF(10, 10),
                Qt.DropAction.CopyAction,
                local_mime,
                Qt.MouseButton.LeftButton,
                Qt.KeyboardModifier.NoModifier,
            )
            win.web_view.dropEvent(drop_ev)
            assert drop_ev.isAccepted() is True
            assert len(emitted_payloads) == 1
            assert json.loads(emitted_payloads[0]) == [QUrl.fromLocalFile(str(local_file)).toLocalFile()]

            # Internal plain-text drag must not be intercepted as external file upload
            internal_mime = QMimeData()
            internal_mime.setText("internal_task_id")
            assert TDriveWebEngineView.extract_local_paths(internal_mime) == []
            internal_drop = QDropEvent(
                QPointF(10, 10),
                Qt.DropAction.MoveAction,
                internal_mime,
                Qt.MouseButton.LeftButton,
                Qt.KeyboardModifier.NoModifier,
            )
            with patch("PySide6.QtWebEngineWidgets.QWebEngineView.dropEvent") as mock_super_drop:
                win.web_view.dropEvent(internal_drop)
                mock_super_drop.assert_called_once()
            assert len(emitted_payloads) == 1
        finally:
            _teardown_qt_window(win, qapp)

    @pytest.mark.asyncio
    async def test_main_window_graceful_shutdown_disconnects_client_without_self_cancelling(self, qapp, web_bridge):
        """Regression test: MainWindow._graceful_shutdown must await service.close() and disconnect client even when tracked in background_tasks."""
        from core_app.presentation.native_ui.windows.main_window import MainWindow

        loop = asyncio.get_running_loop()
        web_bridge.shared_state.loop = loop
        web_bridge.shared_state.client.is_connected.return_value = True
        web_bridge.shared_state.client.disconnect = AsyncMock()

        win = MainWindow(web_bridge.service, loop)
        try:
            with (
                patch("PySide6.QtWidgets.QApplication.instance") as mock_app_inst,
                patch.object(web_bridge.service.metadata_manager, "sync_db_to_cloud", AsyncMock()),
                patch("core_app.presentation.web_bridge.service_mixins.lifecycle_mixin.SessionManager"),
            ):
                mock_app = MagicMock()
                mock_app_inst.return_value = mock_app
                shutdown_task = asyncio.create_task(win._graceful_shutdown())
                web_bridge.shared_state.background_tasks.add(shutdown_task)
                shutdown_task.add_done_callback(web_bridge.shared_state.background_tasks.discard)
                await shutdown_task

            web_bridge.shared_state.client.disconnect.assert_awaited_once()
            mock_app.quit.assert_called_once()
        finally:
            _teardown_qt_window(win, qapp)

    @pytest.mark.asyncio
    async def test_login_window_close_event_closes_service_when_loop_running(self, qapp, web_bridge):
        """Regression test: closing LoginWindow before login completes shuts down TDriveService before quitting."""
        from PySide6.QtGui import QCloseEvent
        from core_app.presentation.native_ui.windows.login_window import LoginWindow

        loop = asyncio.get_running_loop()
        web_bridge.shared_state.loop = loop
        web_bridge.shared_state.client.is_connected.return_value = True
        web_bridge.shared_state.client.disconnect = AsyncMock()

        win = LoginWindow(web_bridge.service, loop)
        try:
            with (
                patch("PySide6.QtWidgets.QApplication.instance") as mock_app_inst,
                patch.object(win, "hide") as mock_hide,
                patch.object(web_bridge.service.metadata_manager, "sync_db_to_cloud", AsyncMock()),
                patch("core_app.presentation.web_bridge.service_mixins.lifecycle_mixin.SessionManager"),
            ):
                mock_app = MagicMock()
                mock_app_inst.return_value = mock_app
                ev = QCloseEvent()
                win.closeEvent(ev)
                assert ev.isAccepted() is False
                mock_hide.assert_called_once()
                assert win._shutdown_task is not None
                await win._shutdown_task

            web_bridge.shared_state.client.disconnect.assert_awaited_once()
            mock_app.quit.assert_called_once()
        finally:
            _teardown_qt_window(win, qapp)

    def test_main_window_win32_nccalcsize_and_nchittest(self, qapp, web_bridge):
        """Verify Win32 WM_NCCALCSIZE maximized insets and WM_NCHITTEST edge/caption hit routing."""
        import ctypes
        import ctypes.wintypes as wt
        import sys

        if sys.platform != "win32":
            pytest.skip("Win32 frameless helpers only run on Windows")

        from core_app.presentation.native_ui.windows import main_window as mw_mod
        from core_app.presentation.native_ui.windows.main_window import MainWindow

        win = MainWindow(web_bridge.service, web_bridge.bridge._loop)
        try:
            # 1. WM_NCCALCSIZE when normal keeps exact client rect; when maximized trims frame overhang + auto-hide 1px
            params = mw_mod._NCCALCSIZE_PARAMS()
            params.rgrc[0] = wt.RECT(0, 0, 1920, 1080)
            lparam = ctypes.addressof(params)

            fake_user32 = MagicMock()
            fake_user32.IsZoomed.return_value = 0
            with patch.object(mw_mod, "_user32", fake_user32):
                handled, res = win._handle_win32_nccalcsize(1234, lparam)
            assert (handled, res) == (True, 0)
            assert (params.rgrc[0].left, params.rgrc[0].top, params.rgrc[0].right, params.rgrc[0].bottom) == (
                0,
                0,
                1920,
                1080,
            )

            def fake_get_monitor_info(_mon, info_ptr):
                info_obj = ctypes.cast(info_ptr, ctypes.POINTER(mw_mod._MONITORINFO)).contents
                info_obj.rcMonitor = wt.RECT(0, 0, 1920, 1080)
                info_obj.rcWork = wt.RECT(0, 0, 1920, 1080)
                return 1

            fake_user32.IsZoomed.return_value = 1
            fake_user32.GetDpiForWindow.return_value = 96
            fake_user32.GetSystemMetricsForDpi.side_effect = lambda metric, _dpi: 4
            fake_user32.MonitorFromWindow.return_value = 999
            fake_user32.GetMonitorInfoW.side_effect = fake_get_monitor_info
            with patch.object(mw_mod, "_user32", fake_user32):
                handled, res = win._handle_win32_nccalcsize(1234, lparam)
            assert (handled, res) == (True, 0)
            # frame_x = 4+4=8, frame_y = 4+4=8, bottom trimmed extra 1px for auto-hide taskbar
            assert (params.rgrc[0].left, params.rgrc[0].top, params.rgrc[0].right, params.rgrc[0].bottom) == (
                8,
                8,
                1912,
                1071,
            )

            # 2. WM_NCHITTEST checks edge resize hit codes and titlebar HTCAPTION vs caption buttons
            win.title_bar.resize(1000, 36)
            win.title_bar.layout().activate()
            assert win.title_bar.min_btn.geometry().left() > 800

            def pack_lparam(px: int, py: int) -> int:
                return ((py & 0xFFFF) << 16) | (px & 0xFFFF)

            def fake_window_rect(_hwnd, rect_ptr):
                r = ctypes.cast(rect_ptr, ctypes.POINTER(wt.RECT)).contents
                r.left, r.top, r.right, r.bottom = 100, 50, 1100, 650
                return 1

            def fake_screen_to_client(_hwnd, pt_ptr):
                pt = ctypes.cast(pt_ptr, ctypes.POINTER(wt.POINT)).contents
                pt.x -= 100
                pt.y -= 50
                return 1

            fake_hit_user32 = MagicMock()
            fake_hit_user32.IsZoomed.return_value = 0
            fake_hit_user32.GetDpiForWindow.return_value = 96
            fake_hit_user32.GetSystemMetricsForDpi.return_value = 4
            fake_hit_user32.GetWindowRect.side_effect = fake_window_rect
            fake_hit_user32.ScreenToClient.side_effect = fake_screen_to_client

            with (
                patch.object(mw_mod, "_user32", fake_hit_user32),
                patch.object(win, "devicePixelRatioF", return_value=1.0),
            ):
                # Top-left corner -> HTTOPLEFT
                assert win._handle_win32_nchittest(1234, pack_lparam(101, 51)) == (True, mw_mod._HTTOPLEFT)
                # Left border -> HTLEFT
                assert win._handle_win32_nchittest(1234, pack_lparam(102, 200)) == (True, mw_mod._HTLEFT)
                # Bottom-right corner -> HTBOTTOMRIGHT
                assert win._handle_win32_nchittest(1234, pack_lparam(1098, 648)) == (True, mw_mod._HTBOTTOMRIGHT)
                # Drag area inside CustomTitleBar (left of minimize button) -> HTCAPTION
                drag_x = 100 + 80
                drag_y = 50 + 16
                assert win._handle_win32_nchittest(1234, pack_lparam(drag_x, drag_y)) == (True, mw_mod._HTCAPTION)
                # Caption button area (minimize button) -> None (Qt handles click/hover)
                btn_x = 100 + win.title_bar.min_btn.geometry().left() + 10
                assert win._handle_win32_nchittest(1234, pack_lparam(btn_x, drag_y)) is None
                # Client web area below titlebar -> None
                assert win._handle_win32_nchittest(1234, pack_lparam(drag_x, 50 + win.title_bar.height() + 20)) is None

            # 3. nativeEvent suppresses WM_ERASEBKGND, WM_NCACTIVATE frame flash, and WM_NCCALCSIZE(wParam=0)
            msg = wt.MSG()
            msg.hWnd = 1234
            msg_ptr = ctypes.addressof(msg)
            win._win32_frameless_applied = True

            msg.message = mw_mod._WM_ERASEBKGND
            assert win.nativeEvent(b"windows_generic_MSG", msg_ptr) == (True, 1)

            msg.message = mw_mod._WM_NCACTIVATE
            fake_activate_user32 = MagicMock()
            fake_activate_user32.IsIconic.return_value = 0
            with patch.object(mw_mod, "_user32", fake_activate_user32):
                assert win.nativeEvent(b"windows_generic_MSG", msg_ptr) == (True, 1)

            msg.message = mw_mod._WM_NCCALCSIZE
            msg.wParam = 0
            assert win.nativeEvent(b"windows_generic_MSG", msg_ptr) == (True, 0)
        finally:
            _teardown_qt_window(win, qapp)

    def test_local_media_request_interceptor_allowlist(self):
        from PySide6.QtCore import QUrl
        from core_app.presentation.native_ui.windows.main_window import LocalMediaRequestInterceptor

        mock_player = MagicMock()
        mock_player.port = 54321
        mock_service = MagicMock()
        mock_service.video_player = mock_player

        interceptor = LocalMediaRequestInterceptor(mock_service)

        allowed_urls = [
            "file:///D:/python_project/TDrive/web/index.html",
            "data:image/jpeg;base64,/9j/4AAQ",
            "blob:file:///12345",
            "qrc:/qtwebchannel/qwebchannel.js",
            "about:blank",
            "devtools://devtools/bundled/inspector.html",
            "http://127.0.0.1:54321/thumb/1?token=abc",
            "http://127.0.0.1:54321/preview/img/2?token=abc",
            "http://127.0.0.1:54321/preview/doc/3?full=0&token=abc",
            "http://127.0.0.1:54321/stream/4?token=abc",
        ]
        for raw_url in allowed_urls:
            info = MagicMock()
            info.requestUrl.return_value = QUrl(raw_url)
            assert interceptor.is_url_allowed(QUrl(raw_url)) is True, raw_url
            interceptor.interceptRequest(info)
            info.block.assert_not_called()

        blocked_urls = [
            "https://example.com/pixel.png",
            "http://example.com/pixel.png",
            "http://localhost:54321/thumb/1?token=abc",
            "http://127.0.0.1:54322/thumb/1?token=abc",
            "https://127.0.0.1:54321/thumb/1?token=abc",
            "http://127.0.0.1:54321/admin",
            "http://127.0.0.1:54321/thumb",
        ]
        for raw_url in blocked_urls:
            info = MagicMock()
            info.requestUrl.return_value = QUrl(raw_url)
            assert interceptor.is_url_allowed(QUrl(raw_url)) is False, raw_url
            interceptor.interceptRequest(info)
            info.block.assert_called_once_with(True)

        # When proxy port is unset, all HTTP localhost URLs must be blocked
        mock_player.port = None
        info = MagicMock()
        info.requestUrl.return_value = QUrl("http://127.0.0.1:54321/thumb/1?token=abc")
        interceptor.interceptRequest(info)
        info.block.assert_called_once_with(True)

    def test_main_window_loads_localhost_thumb_and_blocks_external_urls(self, qapp, web_bridge):
        import json
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer
        from PySide6.QtCore import QCoreApplication, QEventLoop, QTimer
        from core_app.presentation.native_ui.windows.main_window import MainWindow

        png_1x1 = bytes.fromhex(
            "89504e470d0a1a0a0000000d4948445200000001000000010802000000907753de"
            "0000000c4944415408d763f8cfc000000301010018dd8db00000000049454e44ae426082"
        )
        hits = []

        class _ThumbHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                hits.append(self.path)
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.write(png_1x1)

            def log_message(self, *_args):
                pass

        srv = HTTPServer(("127.0.0.1", 0), _ThumbHandler)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()

        orig_port = web_bridge.service.video_player.port
        web_bridge.service.video_player.port = port
        win = MainWindow(web_bridge.service, web_bridge.bridge._loop)
        try:
            load_loop = QEventLoop()
            win.web_view.loadFinished.connect(lambda _ok: load_loop.quit())
            t_load = QTimer()
            t_load.setSingleShot(True)
            t_load.timeout.connect(load_loop.quit)
            t_load.start(5000)
            load_loop.exec()

            win.web_view.page().runJavaScript("window.__thumb_done = false; window.__thumb_res = null;")
            win.web_view.page().runJavaScript(f"""
                (async function() {{
                    const loadImg = (src) => new Promise((resolve) => {{
                        const img = document.createElement('img');
                        img.onload = () => resolve('LOADED:' + img.naturalWidth);
                        img.onerror = () => resolve('ERROR');
                        img.src = src;
                        document.body.appendChild(img);
                    }});
                    const localRes = await loadImg('http://127.0.0.1:{port}/thumb/1?token=test');
                    const externalRes = await loadImg('https://example.com/pixel.png');
                    const wrongPortRes = await loadImg('http://127.0.0.1:{port + 1}/thumb/1?token=test');
                    window.__thumb_res = JSON.stringify({{ localRes, externalRes, wrongPortRes }});
                    window.__thumb_done = true;
                }})();
            """)

            wait_loop = QEventLoop()

            def _poll():
                QCoreApplication.processEvents()
                win.web_view.page().runJavaScript(
                    "Boolean(window.__thumb_done)",
                    lambda done: wait_loop.quit() if done else None,
                )

            poll_timer = QTimer()
            poll_timer.timeout.connect(_poll)
            poll_timer.start(30)
            timeout_timer = QTimer()
            timeout_timer.setSingleShot(True)
            timeout_timer.timeout.connect(wait_loop.quit)
            timeout_timer.start(5000)
            wait_loop.exec()
            poll_timer.stop()

            res_holder = {"val": None}
            get_loop = QEventLoop()
            win.web_view.page().runJavaScript(
                "window.__thumb_res", lambda val: (res_holder.update({"val": val}), get_loop.quit())
            )
            get_loop.exec()

            parsed = json.loads(res_holder["val"])
            assert parsed["localRes"] == "LOADED:1"
            assert parsed["externalRes"] == "ERROR"
            assert parsed["wrongPortRes"] == "ERROR"
            assert hits == ["/thumb/1?token=test"]
        finally:
            web_bridge.service.video_player.port = orig_port
            _teardown_qt_window(win, qapp)
            srv.shutdown()
            srv.server_close()

    def test_vlc_runtime_shared_video_instance_reuse_and_release(self, qapp):
        from core_app.application.preview import vlc_runtime
        from core_app.presentation.native_ui.widgets.video_player_widget import VideoPlayerWidget

        mock_instance = MagicMock()
        mock_player = MagicMock()
        mock_media = MagicMock()
        mock_instance.media_player_new.return_value = mock_player
        mock_instance.media_new.return_value = mock_media
        mock_vlc = MagicMock()
        mock_vlc.Instance.return_value = mock_instance

        orig_mod = vlc_runtime._vlc_module
        orig_shared = vlc_runtime._shared_video_instance
        widget = None
        try:
            vlc_runtime._vlc_module = mock_vlc
            vlc_runtime._shared_video_instance = None

            inst1 = vlc_runtime.get_shared_video_instance(mock_vlc)
            inst2 = vlc_runtime.get_shared_video_instance(mock_vlc)
            assert inst1 is mock_instance
            assert inst2 is mock_instance
            assert mock_vlc.Instance.call_count == 1
            mock_vlc.Instance.assert_called_once_with(
                "--no-xlib",
                "--network-caching=250",
                "--file-caching=250",
                "--avcodec-hw=any",
                "--no-video-title-show",
                "--http-reconnect",
                "--no-sub-autodetect-file",
                "--no-metadata-network-access",
                "--no-auto-preparse",
                "--no-media-library",
                "--no-stats",
                "--quiet",
            )
            from core_app.application.preview.vlc_runtime import VLC_VIDEO_INSTANCE_ARGS

            for flag in (
                "--no-sub-autodetect-file",
                "--no-metadata-network-access",
                "--no-auto-preparse",
            ):
                assert flag in VLC_VIDEO_INSTANCE_ARGS
            assert vlc_runtime.is_shared_video_instance(inst1) is True

            # VideoPlayerWidget.close_player must not release the shared instance
            with patch(
                "core_app.presentation.native_ui.widgets.video_player_widget._load_vlc_module", return_value=mock_vlc
            ):
                widget = VideoPlayerWidget("http://127.0.0.1:9999/stream/1?token=t", "demo.mp4")
                assert widget.instance is mock_instance
                widget.close_player()
                vlc_runtime.wait_for_video_cleanup_threads()

            mock_player.stop.assert_called_once()
            mock_player.release.assert_called_once()
            mock_media.release.assert_called_once()
            mock_instance.release.assert_not_called()

            # Explicit shutdown release destroys the shared instance once
            vlc_runtime.release_shared_video_instance()
            mock_instance.release.assert_called_once()
            assert vlc_runtime._shared_video_instance is None
        finally:
            if widget is not None:
                from PySide6.QtCore import QCoreApplication

                widget.deleteLater()
                QCoreApplication.processEvents()
            vlc_runtime._vlc_module = orig_mod
            vlc_runtime._shared_video_instance = orig_shared

    def test_video_streamer_and_main_window_load_pdfjs_via_localhost_proxy(self, qapp, web_bridge):
        """Verify VideoStreamer OPTIONS/Range + RAM cache and live PDF.js rendering inside MainWindow."""
        import threading
        import urllib.request
        from urllib.parse import quote
        import fitz
        from PySide6.QtCore import QCoreApplication, QEventLoop, QTimer, QUrl
        from core_app.application.preview.video.player import VideoStreamer
        from core_app.presentation.native_ui.windows.main_window import MainWindow

        doc = fitz.open()
        for page_idx in range(2):
            page = doc.new_page()
            page.insert_text((72, 72), f"TDrive Live PDF Page {page_idx + 1}")
        pdf_bytes = doc.tobytes()
        doc.close()

        streamer = VideoStreamer(web_bridge.service.buffer, web_bridge.main_db)
        streamer.attach_file_service(web_bridge.service._file_service)

        srv_loop = asyncio.new_event_loop()
        started_ev = threading.Event()

        def _run_server():
            asyncio.set_event_loop(srv_loop)
            srv_loop.run_until_complete(streamer.start())
            started_ev.set()
            srv_loop.run_forever()

        srv_thread = threading.Thread(target=_run_server, daemon=True)
        srv_thread.start()
        assert started_ev.wait(timeout=5)
        assert streamer.port is not None

        orig_vp = web_bridge.service.video_player
        web_bridge.service.video_player = streamer
        console_errors = []

        get_calls = {"count": 0}

        async def _fake_get_preview_bytes(map_id, fs, full=False):
            get_calls["count"] += 1
            return pdf_bytes, True, "demo.pdf"

        win = MainWindow(web_bridge.service, web_bridge.bridge._loop)
        orig_console = win.web_view.page().javaScriptConsoleMessage

        def _capture_console(level, msg, line, src):
            console_errors.append((str(level), msg))
            return orig_console(level, msg, line, src)

        win.web_view.page().javaScriptConsoleMessage = _capture_console
        win.resize(900, 700)

        try:
            with patch(
                "core_app.application.preview.document.viewer.DocumentPreviewer.get_preview_bytes",
                side_effect=_fake_get_preview_bytes,
            ):
                doc_url = streamer.get_doc_preview_url(12, full=True)

                # 1. Verify OPTIONS preflight + Range GET hit RAM cache on second call
                opt_req = urllib.request.Request(doc_url, method="OPTIONS")
                with urllib.request.urlopen(opt_req, timeout=3) as opt_resp:
                    assert opt_resp.status == 204
                    assert "Range" in (opt_resp.headers.get("Access-Control-Allow-Headers") or "")

                range_req = urllib.request.Request(doc_url, headers={"Range": "bytes=0-127"})
                with urllib.request.urlopen(range_req, timeout=3) as range_resp:
                    assert range_resp.status == 206
                    assert range_resp.headers.get("Content-Range", "").startswith(f"bytes 0-127/{len(pdf_bytes)}")
                    assert len(range_resp.read()) == 128

                second_req = urllib.request.Request(doc_url, headers={"Range": "bytes=128-255"})
                with urllib.request.urlopen(second_req, timeout=3) as second_resp:
                    assert second_resp.status == 206
                assert get_calls["count"] == 1

                # 2. Load real PDF.js viewer.html pointing at http://127.0.0.1:<port>/preview/doc/...
                viewer_url = QUrl.fromLocalFile(os.path.abspath("web/vendor/pdfjs/web/viewer.html"))
                viewer_url.setQuery("file=" + quote(doc_url, safe=""))

                load_loop = QEventLoop()
                win.web_view.loadFinished.connect(lambda _ok: load_loop.quit())
                t_load = QTimer()
                t_load.setSingleShot(True)
                t_load.timeout.connect(load_loop.quit)
                t_load.start(5000)
                win.web_view.setUrl(viewer_url)
                load_loop.exec()

                state_holder = {"val": None}
                wait_loop = QEventLoop()

                def _poll_pdf():
                    QCoreApplication.processEvents()
                    win.web_view.page().runJavaScript(
                        "(() => { const a = window.PDFViewerApplication; const v = a && a.pdfViewer; const p1 = v && v._pages && v._pages[0]; return JSON.stringify({ pagesCount: v ? v.pagesCount : 0, p1State: p1 ? p1.renderingState : -1 }); })()",
                        lambda raw: (
                            state_holder.update({"val": json.loads(raw)}) if raw else None,
                            wait_loop.quit() if (raw and json.loads(raw).get("pagesCount") == 2) else None,
                        ),
                    )

                poll_timer = QTimer()
                poll_timer.timeout.connect(_poll_pdf)
                poll_timer.start(50)
                max_timer = QTimer()
                max_timer.setSingleShot(True)
                max_timer.timeout.connect(wait_loop.quit)
                max_timer.start(4000)
                wait_loop.exec()
                poll_timer.stop()

            assert state_holder["val"] is not None
            assert state_holder["val"]["pagesCount"] == 2
            assert not any("file origin does not match viewer's" in m for _lvl, m in console_errors)
        finally:
            web_bridge.service.video_player = orig_vp
            _teardown_qt_window(win, qapp)
            asyncio.run_coroutine_threadsafe(streamer.stop(), srv_loop).result(timeout=3)
            srv_loop.call_soon_threadsafe(srv_loop.stop)
            srv_thread.join(timeout=3)
            if not srv_loop.is_closed():
                srv_loop.close()

    def test_main_window_audio_playing_pauses_embedded_video(self):
        """Regression test: starting audio playback must pause active embedded video."""
        from core_app.presentation.native_ui.windows.main_window import MainWindow

        win = MainWindow.__new__(MainWindow)
        win.player_widget = None
        win._on_audio_state_changed(json.dumps({"state": "playing"}))

        mock_widget = MagicMock()
        win.player_widget = mock_widget

        win._on_audio_state_changed("not-json")
        win._on_audio_state_changed(json.dumps({"state": "paused"}))
        win._on_audio_state_changed(json.dumps({"state": "stopped"}))
        mock_widget.pause_for_background.assert_not_called()

        win._on_audio_state_changed(json.dumps({"state": "buffering"}))
        win._on_audio_state_changed(json.dumps({"state": "playing"}))
        assert mock_widget.pause_for_background.call_count == 2

    def test_vlc_release_waits_for_cleanup_thread_before_instance_release(self, qapp):
        """release_shared_video_instance must wait for pending VideoPlayerWidget cleanup threads first."""
        import threading
        from core_app.application.preview import vlc_runtime
        from core_app.presentation.native_ui.widgets.video_player_widget import VideoPlayerWidget

        order = []
        player_gate = threading.Event()
        mock_instance = MagicMock()
        mock_instance.release.side_effect = lambda: order.append("instance_release")
        mock_player = MagicMock()
        mock_player.stop.side_effect = lambda: player_gate.wait(timeout=1.5)
        mock_player.release.side_effect = lambda: order.append("player_release")
        mock_media = MagicMock()
        mock_instance.media_player_new.return_value = mock_player
        mock_instance.media_new.return_value = mock_media
        mock_vlc = MagicMock()
        mock_vlc.Instance.return_value = mock_instance

        orig_mod = vlc_runtime._vlc_module
        orig_shared = vlc_runtime._shared_video_instance
        widget = None
        try:
            vlc_runtime._vlc_module = mock_vlc
            vlc_runtime._shared_video_instance = None
            inst = vlc_runtime.get_shared_video_instance(mock_vlc)
            with patch(
                "core_app.presentation.native_ui.widgets.video_player_widget._load_vlc_module", return_value=mock_vlc
            ):
                widget = VideoPlayerWidget("http://127.0.0.1:9999/stream/1?token=t", "demo.mp4")
                widget.close_player()

            # Allow cleanup thread ~40ms in stop() before releasing shared instance
            timer = threading.Timer(0.04, player_gate.set)
            timer.start()
            vlc_runtime.release_shared_video_instance()
            timer.join(timeout=1.0)
            assert inst is mock_instance
            assert order == ["player_release", "instance_release"]
        finally:
            player_gate.set()
            if widget is not None:
                from PySide6.QtCore import QCoreApplication

                widget.deleteLater()
                QCoreApplication.processEvents()
            vlc_runtime._vlc_module = orig_mod
            vlc_runtime._shared_video_instance = orig_shared

    @pytest.mark.asyncio
    async def test_bridge_detach_clears_callbacks_cancels_tasks_and_login_window_skips_watcher(self, qapp, web_bridge):
        """Bridge.detach cancels active tasks and clears callbacks; LoginWindow disables runtime callbacks."""
        from PySide6.QtGui import QCloseEvent
        from core_app.presentation.native_ui.windows.login_window import LoginWindow
        from core_app.presentation.native_ui.windows.main_window import MainWindow

        loop = asyncio.get_running_loop()
        orig_loop = web_bridge.service._shared_state.loop
        web_bridge.service._shared_state.loop = loop
        try:
            # 1. LoginWindow must NOT attach runtime watcher/audio callbacks on startup
            watcher = web_bridge.service._transfer_service.watcher
            watcher.start = MagicMock()
            login_win = LoginWindow(web_bridge.service, loop)
            try:
                assert login_win.bridge._attached_runtime_callbacks is False
                watcher.start.assert_not_called()
            finally:
                login_win._is_ready_to_close = True
                login_win.closeEvent(QCloseEvent())
                assert login_win.bridge._detached is True

            # 2. Bridge.detach cancels pending bg tasks and clears service emitters
            bridge = Bridge(web_bridge.service, loop)
            web_bridge.service._shared_state.connection_emitter = bridge.connection_status_changed.emit
            pending_task = asyncio.create_task(asyncio.sleep(60))
            bridge._active_bg_tasks["req_1"] = pending_task

            assert bridge.cancel_request("req_1") is True
            bridge.detach()
            await asyncio.gather(pending_task, return_exceptions=True)

            assert bridge._detached is True
            assert web_bridge.service._shared_state.connection_emitter is None
            assert web_bridge.service._transfer_service._refresh_callback is None
            assert web_bridge.service._transfer_service.watcher._callback is None
            assert web_bridge.service.audio_player._state_callback is None

            # 3. MainWindow.closeEvent detaches web channel and request interceptor immediately
            win = MainWindow(web_bridge.service, loop)
            try:
                with (
                    patch("core_app.presentation.native_ui.windows.main_window.SettingsManager") as mock_sm,
                    patch.object(win, "_detach_request_interceptor") as mock_det_int,
                    patch.object(win, "_detach_web_channel") as mock_det_wc,
                    patch.object(win.tdrive_service, "close", AsyncMock()),
                ):
                    mock_sm.return_value.get.side_effect = lambda k, d=None: (
                        False if k in ("minimizeToTrayOnClose", "confirmExitOnActiveTransfer") else d
                    )
                    ev = QCloseEvent()
                    win.closeEvent(ev)
                    mock_det_int.assert_called_once()
                    mock_det_wc.assert_called_once()
                    if getattr(win, "_shutdown_task", None) is not None:
                        await win._shutdown_task
            finally:
                _teardown_qt_window(win, qapp)
        finally:
            web_bridge.service._shared_state.loop = orig_loop

    @pytest.mark.asyncio
    async def test_iocp_proactor_drain_guard_and_service_vendor_task_drain(self, web_bridge):
        from types import SimpleNamespace
        import main as app_main

        loop = asyncio.get_running_loop()

        # 1. Cancellable IOCP futures are cancelled & polled cleanly
        fut = loop.create_future()
        fake_cache = {1: (fut, MagicMock(), MagicMock(), MagicMock())}

        def _poll_cancelling(_ms):
            for key in [k for k, v in list(fake_cache.items()) if v[0].cancelled()]:
                fake_cache.pop(key, None)

        fake_proactor = SimpleNamespace(_cache=fake_cache, _poll=_poll_cancelling)
        fake_loop = SimpleNamespace(_proactor=fake_proactor)
        assert app_main._has_pending_proactor_handles(fake_loop) is True
        assert app_main._drain_stale_proactor_handles(fake_loop, max_wait_sec=0.3) == 0
        assert fut.cancelled() is True
        assert app_main._has_pending_proactor_handles(fake_loop) is False

        # 2. Genuinely stuck IOCP handles are force-cleared after bounded timeout
        stuck_fut = loop.create_future()
        stuck_cache = {99: (stuck_fut, MagicMock(), MagicMock(), MagicMock())}
        stuck_proactor = SimpleNamespace(_cache=stuck_cache, _poll=lambda _ms: None)
        stuck_loop = SimpleNamespace(_proactor=stuck_proactor)
        cleared = app_main._drain_stale_proactor_handles(stuck_loop, max_wait_sec=0.1)
        assert cleared == 1
        assert len(stuck_cache) == 0

        # 3. TDriveService._cancel_and_drain_tasks drains active vendor_manager & ingest_service tasks
        svc = web_bridge.service
        orig_loop = svc._shared_state.loop
        svc._shared_state.loop = loop
        try:
            v_task = asyncio.create_task(asyncio.sleep(60))
            i_task = asyncio.create_task(asyncio.sleep(60))
            svc.vendor_manager._active_tasks["ffmpeg"] = v_task
            svc.ingest_service._active_ingest_tasks["ingest_1"] = i_task
            await svc._cancel_and_drain_tasks()
            assert v_task.done() and v_task.cancelled()
            assert i_task.done() and i_task.cancelled()
        finally:
            svc.vendor_manager._active_tasks.pop("ffmpeg", None)
            svc.ingest_service._active_ingest_tasks.pop("ingest_1", None)
            svc._shared_state.loop = orig_loop


class TestMainWindowVideoFullscreen:
    def test_set_video_fullscreen_hides_title_bar_restores_window_state_and_syncs_player(self):
        from core_app.presentation.native_ui.windows.main_window import MainWindow

        class _StubWindow(MainWindow):
            def __init__(self, maximized):
                self._maximized = maximized
                self.window_calls = []

            def isMaximized(self):
                return self._maximized

            def showFullScreen(self):
                self.window_calls.append("fullscreen")

            def showMaximized(self):
                self.window_calls.append("maximized")

            def showNormal(self):
                self.window_calls.append("normal")

        win = _StubWindow.__new__(_StubWindow)
        _StubWindow.__init__(win, maximized=True)
        win.title_bar = MagicMock()
        player_widget = MagicMock()
        win.player_widget = player_widget

        win.set_video_fullscreen(True)
        win.title_bar.hide.assert_called_once()
        win.title_bar.show.assert_not_called()
        assert win._video_fullscreen_active is True
        assert win._pre_video_fs_maximized is True
        assert win.window_calls == ["fullscreen"]
        player_widget.set_fullscreen_state.assert_called_once_with(True)
        player_widget.sync_overlay_positions.assert_called_once()

        # Repeated enable requests only resynchronize the player state and geometry.
        win.set_video_fullscreen(True)
        assert win.window_calls == ["fullscreen"]
        assert player_widget.set_fullscreen_state.call_count == 2
        assert player_widget.sync_overlay_positions.call_count == 2
        win.title_bar.hide.assert_called_once()

        # Exiting restores maximized state and reveals the title bar again.
        win.set_video_fullscreen(False)
        win.title_bar.show.assert_called_once()
        assert win._video_fullscreen_active is False
        assert win.window_calls == ["fullscreen", "maximized"]
        assert player_widget.set_fullscreen_state.call_args_list[-1].args == (False,)
        assert player_widget.sync_overlay_positions.call_count == 3

        # Non-maximized windows restore to normal geometry.
        win2 = _StubWindow.__new__(_StubWindow)
        _StubWindow.__init__(win2, maximized=False)
        win2.title_bar = MagicMock()
        win2.player_widget = None
        win2.set_video_fullscreen(True)
        assert win2._pre_video_fs_maximized is False
        win2.set_video_fullscreen(False)
        assert win2.window_calls == ["fullscreen", "normal"]

    def test_close_player_exits_fullscreen_stops_stream_and_restores_web_view(self):
        from core_app.presentation.native_ui.windows.main_window import MainWindow

        class _StubWindow(MainWindow):
            def __init__(self):
                self.window_calls = []

            def isMaximized(self):
                return True

            def showFullScreen(self):
                self.window_calls.append("fullscreen")

            def showMaximized(self):
                self.window_calls.append("maximized")

            def showNormal(self):
                self.window_calls.append("normal")

        win = _StubWindow.__new__(_StubWindow)
        _StubWindow.__init__(win)
        win.title_bar = MagicMock()
        player_widget = MagicMock()
        win.player_widget = player_widget
        win.web_view = object()
        win._return_widget = None
        win._current_theme = "dark"
        win._apply_chrome_theme = MagicMock()
        win.stacked_widget = MagicMock()
        win.stacked_widget.indexOf.return_value = -1
        win.tdrive_service = MagicMock()

        win.set_video_fullscreen(True)
        player_widget.reset_mock()
        win.close_player()

        assert win._video_fullscreen_active is False
        win.title_bar.show.assert_called_once()
        assert win.window_calls == ["fullscreen", "maximized"]
        win.tdrive_service.stop_video_stream.assert_called_once()
        win.stacked_widget.setCurrentWidget.assert_called_once_with(win.web_view)
        win.stacked_widget.removeWidget.assert_not_called()
        player_widget.deleteLater.assert_not_called()
        player_widget.reset_for_reuse.assert_called_once()
        assert win.player_widget is player_widget
        win._apply_chrome_theme.assert_called_once_with("dark")

    def test_handle_play_video_reuses_widget_and_player_then_close_resets(self, qapp):
        from types import SimpleNamespace
        from PySide6.QtWidgets import QStackedWidget, QWidget
        from core_app.presentation.native_ui.windows.main_window import MainWindow
        from core_app.presentation.native_ui.widgets.video_player_widget import VideoPlayerWidget

        fake_vlc = SimpleNamespace(
            State=SimpleNamespace(Opening=1, Buffering=2, Playing=3, Paused=4, Stopped=5, Ended=6, Error=7)
        )
        fake_player = MagicMock()
        fake_player.get_state.return_value = fake_vlc.State.Playing
        fake_player.get_time.return_value = 1000
        fake_player.get_length.return_value = 60000
        fake_player.get_position.return_value = 0.1
        fake_instance = MagicMock()
        fake_instance.media_player_new.return_value = fake_player
        fake_instance.media_new.side_effect = lambda _url: MagicMock()

        class _StubWindow(MainWindow):
            def __init__(self):
                self.stacked_widget = QStackedWidget()
                self.web_view = QWidget()
                self.stacked_widget.addWidget(self.web_view)
                self.player_widget = None
                self._return_widget = None
                self._current_theme = "dark"
                self._apply_chrome_theme = MagicMock()
                self._video_fullscreen_active = False
                self._pre_video_fs_maximized = False
                self.tdrive_service = MagicMock()

        VideoPlayerWidget._saved_volume = 100
        VideoPlayerWidget._saved_muted = False
        win = _StubWindow()
        widget = None
        try:
            with (
                patch(
                    "core_app.presentation.native_ui.widgets.video_player_widget._load_vlc_module",
                    return_value=fake_vlc,
                ),
                patch(
                    "core_app.presentation.native_ui.widgets.video_player_widget.vlc_runtime.get_shared_video_instance",
                    return_value=fake_instance,
                ),
                patch(
                    "core_app.presentation.native_ui.widgets.video_player_widget.vlc_runtime.is_shared_video_instance",
                    return_value=True,
                ),
            ):
                win.handle_play_video("http://127.0.0.1:9999/stream/1?token=t", "first.mp4")
                widget = win.player_widget
                assert widget is not None
                assert widget.instance is fake_instance
                assert widget.player is fake_player
                assert fake_instance.media_player_new.call_count == 1
                assert win.stacked_widget.currentWidget() is widget

                win.handle_play_video("http://127.0.0.1:9999/stream/2?token=t", "second.mp4")
                assert win.player_widget is widget
                assert widget.player is fake_player
                assert fake_instance.media_player_new.call_count == 1
                assert widget.title_label.text() == "second.mp4"
                assert win.stacked_widget.count() == 2
                media_urls = [call.args[0] for call in fake_instance.media_new.call_args_list]
                assert media_urls == [
                    "http://127.0.0.1:9999/stream/1?token=t",
                    "http://127.0.0.1:9999/stream/2?token=t",
                ]

                # Normal close hides/resets to standby without destroying widget or player.
                win.close_player()
                assert win.player_widget is widget
                assert widget._is_standby is True
                assert widget._is_closed is False
                assert win.stacked_widget.currentWidget() is win.web_view
                assert win.stacked_widget.indexOf(widget) >= 0
                assert widget.player is fake_player
                assert win.tdrive_service.stop_video_stream.call_count == 1
                if widget._stop_thread is not None:
                    widget._stop_thread.join(timeout=1.0)
                fake_player.release.assert_not_called()
                fake_instance.release.assert_not_called()

                # Reopening after standby reuses the same widget and MediaPlayer instance.
                win.handle_play_video("http://127.0.0.1:9999/stream/3?token=t", "third.mp4")
                assert win.player_widget is widget
                assert widget._is_standby is False
                assert widget.player is fake_player
                assert fake_instance.media_player_new.call_count == 1
                assert widget.title_label.text() == "third.mp4"
        finally:
            try:
                if widget is not None:
                    widget.close_player(destroy=True)
                    if getattr(widget, "_stop_thread", None) is not None:
                        widget._stop_thread.join(timeout=1.0)
                    win.stacked_widget.removeWidget(widget)
                    widget.deleteLater()
                win.web_view.deleteLater()
                qapp.processEvents()
                gc.collect()
            finally:
                VideoPlayerWidget._saved_volume = 100
                VideoPlayerWidget._saved_muted = False

    def test_close_event_destroys_video_player_widget_cleanly(self):
        from PySide6.QtGui import QCloseEvent
        from core_app.presentation.native_ui.windows.main_window import MainWindow

        class _StubWindow(MainWindow):
            def __init__(self):
                self.player_widget = MagicMock()
                self.stacked_widget = MagicMock()
                self._is_logging_out = True
                self._cancel_workspace_transition = MagicMock()
                self._dispose_browser_workspace = MagicMock()
                self._detach_request_interceptor = MagicMock()
                self._detach_web_channel = MagicMock()

        win = _StubWindow()
        player_widget = win.player_widget
        ev = QCloseEvent()

        win.closeEvent(ev)

        assert ev.isAccepted() is True
        win._cancel_workspace_transition.assert_called_once_with(dispose=True)
        win._dispose_browser_workspace.assert_called_once()
        win._detach_request_interceptor.assert_called_once()
        win._detach_web_channel.assert_called_once()
        player_widget.close_player.assert_called_once_with(destroy=True)
        win.stacked_widget.removeWidget.assert_called_once_with(player_widget)
        player_widget.deleteLater.assert_called_once()
        assert win.player_widget is None
