"""Phase 6 unit tests for StyledTooltipManager, WorkspaceTransitionVeil, NewTabWidget, and main.py AppController."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QRect
from PySide6.QtGui import QColor, QPixmap
from PySide6.QtWidgets import QApplication, QInputDialog, QPushButton, QWidget

import main as app_main
from core_app.presentation.native_ui.workspace.new_tab_widget import NewTabWidget
from core_app.presentation.native_ui.workspace.styled_tooltip import StyledTooltipManager, set_styled_tooltip
from core_app.presentation.native_ui.workspace.transition_veil import WorkspaceTransitionVeil


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


class TestStyledTooltip:
    def test_bubble_placements_themes_paint_and_edge_flips(self, qapp):
        mgr = StyledTooltipManager()
        host = QWidget()
        host.setGeometry(100, 100, 300, 200)
        btn = QPushButton("Target", host)
        btn.setGeometry(10, 10, 60, 24)
        btn.setToolTip("native strip")
        host.show()
        try:
            mgr.set(None, "ignored")
            set_styled_tooltip(btn, "Hello Tooltip", placement="top")
            assert btn.toolTip() == ""

            # Invalid placement falls back to top; test all 4 placements & edge flips + paintEvent in light/dark
            for theme in ("light", "dark"):
                mgr.set_theme(theme)
                for placement, bounds in (
                    ("top", QRect(100, 105, 300, 200)),  # forces flip to bottom
                    ("bottom", QRect(100, 0, 300, 140)),  # forces flip to top
                    ("left", QRect(105, 100, 300, 200)),  # forces flip to right
                    ("right", QRect(0, 100, 175, 200)),  # forces flip to left
                    ("invalid", QRect(0, 0, 800, 600)),  # fallback to top
                ):
                    btn.setProperty("_tdrive_tooltip_pos", placement)
                    with patch.object(mgr, "_get_bounds_rect", return_value=bounds):
                        mgr.show_for(btn, immediate=True)
                        assert mgr.is_visible() is True
                        assert mgr.current_text() == "Hello Tooltip"
                        assert mgr.current_placement() in ("top", "bottom", "left", "right")
                        mgr._bubble.grab()  # triggers paintEvent and arrow path rendering

            # Delayed timeout path
            mgr.hide_tooltip()
            mgr._last_hidden_monotonic = 0.0
            mgr.show_for(btn, immediate=False)
            assert mgr._pending_target is btn
            mgr._on_show_timeout()
            assert mgr.is_visible() is True

            # eventFilter handles ToolTip, Enter, Leave, MouseButtonPress
            tt_ev = QEvent(QEvent.Type.ToolTip)
            assert mgr.eventFilter(btn, tt_ev) is True
            assert tt_ev.isAccepted()
            mgr.eventFilter(btn, QEvent(QEvent.Type.Leave))
            assert mgr.is_visible() is False
            mgr.eventFilter(btn, QEvent(QEvent.Type.Enter))
            mgr._on_show_timeout()
            mgr.eventFilter(btn, QEvent(QEvent.Type.WindowDeactivate))
            assert mgr.is_visible() is False

            # Hidden widget / empty text hides
            btn.setProperty("_tdrive_tooltip_text", "")
            mgr.show_for(btn, immediate=True)
            assert mgr.is_visible() is False
            mgr.show_for(None, immediate=True)
        finally:
            mgr.hide_tooltip()
            if mgr._bubble is not None:
                mgr._bubble.close()
                mgr._bubble.deleteLater()
            host.close()
            host.deleteLater()
            QCoreApplication.processEvents()


class TestWorkspaceTransitionVeilAndNewTab:
    def test_transition_veil_cover_paint_sync_and_cancel(self, qapp):
        parent = QWidget()
        parent.setGeometry(50, 50, 400, 300)
        target = QWidget(parent)
        target.setGeometry(0, 0, 400, 300)
        veil = WorkspaceTransitionVeil(target, parent)
        try:
            # Hidden parent returns False
            assert veil.cover("light") is False
            assert veil.current_opacity() == 0.0

            parent.show()
            QCoreApplication.processEvents()

            rail_pm = QPixmap(56, 200)
            rail_pm.fill(QColor("#112233"))
            canvas_pm = QPixmap(300, 200)
            canvas_pm.fill(QColor("#445566"))

            # Rail + canvas pixmap
            assert veil.cover("dark", rail_pixmap=rail_pm, canvas_pixmap=canvas_pm) is True
            assert veil.current_opacity() == 1.0
            veil.grab()
            veil.set_theme("light")
            veil.sync_geometry()

            # Rail-only pixmap fallback rounded rect
            assert veil.cover("light", rail_pixmap=rail_pm, canvas_pixmap=None) is True
            veil.grab()

            # Entering browser mode (no pixmaps)
            assert veil.cover("dark") is True
            veil.grab()
            veil.sync_geometry()

            # fade_out cancels in 0ms
            veil.fade_out(0)
            assert veil.isVisible() is False
            assert veil.current_opacity() == 0.0
        finally:
            veil.cancel()
            veil.close()
            veil.deleteLater()
            parent.close()
            parent.deleteLater()
            QCoreApplication.processEvents()

    def test_new_tab_widget_bookmarks_batch_and_theme(self, qapp):
        nt = NewTabWidget()
        clicked, changed, batch = [], [], []
        nt.bookmark_clicked.connect(clicked.append)
        nt.bookmarks_changed.connect(changed.append)
        nt.batch_urls_submitted.connect(batch.append)
        try:
            nt.set_bookmarks([{"title": "Example", "url": "https://example.com"}])
            assert len(nt.get_bookmarks()) == 1
            nt.apply_theme("dark")
            nt.apply_theme("light")

            with patch.object(
                QInputDialog,
                "getText",
                side_effect=[("https://docs.python.org", True), ("Docs", True)],
            ):
                nt._on_add_bookmark()
            assert len(nt.get_bookmarks()) == 2
            assert len(changed) == 1

            nt._remove_bookmark(0)
            assert len(nt.get_bookmarks()) == 1
            assert len(changed) == 2

            urls = nt.submit_batch_text("https://a.example/v1.mp4\nhttps://b.example/v2.mp4")
            assert len(urls) == 2
            assert len(batch) == 1
            nt.play_enter_animation(16)
        finally:
            nt.close()
            nt.deleteLater()
            QCoreApplication.processEvents()


class TestMainAppController:
    def test_app_controller_activation_clipboard_tray_and_exit(self, qapp):
        loop = asyncio.new_event_loop()
        fake_app = MagicMock()
        tray = MagicMock()
        tray.is_available.return_value = True
        clip = MagicMock()
        single = MagicMock()
        svc = MagicMock()
        svc._shared_state = MagicMock(is_logged_in=True, background_tasks=[])
        svc._transfer_service = MagicMock(
            get_tray_transfer_summary=MagicMock(return_value={"active": 1, "paused": 0, "total": 1})
        )
        svc.audio_player = MagicMock(
            get_state=MagicMock(return_value={"state": "stopped", "file_id": None, "file_name": ""})
        )
        svc._is_logging_out = False

        try:
            with patch.object(app_main, "TDriveService", return_value=svc):
                ctrl = app_main.AppController(
                    fake_app,
                    loop,
                    splash=MagicMock(),
                    single_instance=single,
                    clipboard_monitor=clip,
                    tray_manager=tray,
                    autostart_launch=False,
                )

            # No windows yet -> pending activation & request_exit quits app
            ctrl.show_or_activate_window()
            assert ctrl._pending_external_activation is True
            ctrl.handle_external_activation("tdrive://share/1")
            assert ctrl._pending_share_link == "tdrive://share/1"
            ctrl.handle_ingest_activation("bad-json")
            ctrl.handle_ingest_activation(json.dumps({"url": "https://example.com/v.mp4", "title": "V"}))
            assert ctrl._pending_ingest_payload["url"] == "https://example.com/v.mp4"
            ctrl.handle_tray_view_transfers()
            ctrl.request_exit()
            tray.hide.assert_called_once()
            fake_app.quit.assert_called_once()

            # With main_window present
            mw = MagicMock()
            mw._is_logging_out = False
            mw.bridge = MagicMock()
            ctrl.main_window = mw
            state = ctrl._collect_tray_state()
            assert state["is_logged_in"] is True and state["transfers"]["active"] == 1

            ctrl.handle_external_activation("tdrive://share/2")
            mw.bridge.deliver_share_link.assert_called_with("tdrive://share/2")
            ctrl.handle_ingest_activation(json.dumps({"url": "https://example.com/v2.mp4", "title": "V2"}))
            mw.open_ingest_url.assert_called_with("https://example.com/v2.mp4", "V2")
            ctrl.handle_clipboard_media_url("https://example.com/v3.mp4")
            mw.show_clipboard_prompt.assert_called_with("https://example.com/v3.mp4")
            ctrl.handle_clipboard_share_link("tdrive://share/3")
            ctrl.handle_tray_view_transfers()
            ctrl._on_tray_menu_about_to_show()
            ctrl.handle_tray_toggle_transfers("pause_all")
            ctrl.handle_tray_toggle_transfers("resume_all")
            ctrl.handle_tray_audio_action("toggle")
            ctrl._on_audio_state_changed_for_tray(json.dumps({"state": "playing", "file_id": 1, "file_name": "a.mp3"}))
            ctrl._on_audio_state_changed_for_tray(json.dumps({"state": "playing", "file_id": 1, "file_name": "a.mp3"}))
            ctrl._on_audio_state_changed_for_tray("not-json")
            ctrl.request_exit(force_no_prompt=True)
            mw.request_quit.assert_called_once_with(force_no_prompt=True)

            # Logging out guards ignore clipboard triggers
            mw._is_logging_out = True
            mw.show_clipboard_prompt.reset_mock()
            ctrl.handle_clipboard_media_url("https://example.com/ignored.mp4")
            mw.show_clipboard_prompt.assert_not_called()

            # Startup branches: offline abort vs logged in vs logged out
            svc.check_startup_login = AsyncMock(
                return_value={"logged_in": False, "network_error": True, "error_code": "CONNECTION_FAILED"}
            )
            ctrl.splash = MagicMock()
            with (
                patch.object(ctrl, "_show_startup_offline_dialog") as show_offline,
                patch.object(ctrl, "show_login_window") as show_login,
                patch.object(ctrl, "show_main_window") as show_main,
            ):
                ctrl.start()
                show_offline.assert_called_once()
                show_login.assert_not_called()
                show_main.assert_not_called()
                assert ctrl._startup_aborted is True
                assert ctrl.splash is None
            ctrl._startup_aborted = False

            svc.check_startup_login = AsyncMock(return_value={"logged_in": False, "api_id": 1, "api_hash": "h"})
            with patch.object(ctrl, "show_login_window") as show_login:
                ctrl.start()
                show_login.assert_called_once_with(api_id=1, api_hash="h")

            svc.check_startup_login = AsyncMock(return_value={"logged_in": True})
            svc.start_background_services = MagicMock(return_value="bg_coro")
            with patch.object(ctrl, "show_main_window") as show_main:
                ctrl.start()
                show_main.assert_called_once()
                svc._shared_state.create_background_task.assert_called_once_with("bg_coro")

            # Login / logout transitions & proactor helpers
            assert app_main._resolve_app_root()
            assert (
                app_main._has_pending_proactor_handles(SimpleNamespace(_proactor=SimpleNamespace(_cache={}))) is False
            )
            fake_fut = MagicMock()
            fake_proactor = SimpleNamespace(_cache={1: (fake_fut,)}, _poll=MagicMock(side_effect=OSError("done")))
            assert (
                app_main._drain_stale_proactor_handles(SimpleNamespace(_proactor=fake_proactor), max_wait_sec=0.05) == 1
            )
            fake_fut.cancel.assert_called_once()
            assert app_main._has_live_clients(SimpleNamespace(_shared_state=None)) is False
        finally:
            loop.close()
