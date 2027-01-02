"""Phase 6 integration tests for isolated WebBrowserWorkspace, NewTabWidget, DownloadPanelWidget, and MainWindow."""

import asyncio
import base64
import json
from unittest.mock import MagicMock

import pytest
from PySide6.QtCore import QBuffer, QCoreApplication, QEvent, QIODevice, QSize, QUrl
from PySide6.QtGui import QColor, QHelpEvent, QImage
from PySide6.QtWebEngineCore import QWebEngineSettings
from PySide6.QtWidgets import QApplication, QWidget

from core_app.core import utils
from core_app.presentation.native_ui.workspace.isolated_profile import IsolatedBrowserContext
from core_app.presentation.native_ui.workspace.styled_tooltip import StyledTooltipManager
from core_app.presentation.native_ui.workspace.web_browser_workspace import WebBrowserWorkspace


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


class TestIsolatedBrowserContext:
    def test_profile_security_and_interceptor_blocks_file_and_flags_media(self, qapp, tmp_path):
        ctx = IsolatedBrowserContext(profile_dir=tmp_path / "bp")
        captured = []
        ctx.candidate_captured.connect(lambda first, url: captured.append((first, url)))

        try:
            assert ctx.profile.storageName() == "tdrive_browser_profile"
            page = ctx.create_page()
            try:
                assert (
                    page.settings().testAttribute(QWebEngineSettings.WebAttribute.LocalContentCanAccessFileUrls)
                    is False
                )
                assert page.webChannel() is None

                # Verify interceptor blocks file:// and tdrive:// while capturing media URLs
                file_info = MagicMock()
                file_info.requestUrl.return_value = QUrl("file:///C:/Windows/win.ini")
                ctx.interceptor.interceptRequest(file_info)
                file_info.block.assert_called_once_with(True)

                tdrive_info = MagicMock()
                tdrive_info.requestUrl.return_value = QUrl("tdrive://ingest?url=https://evil.com")
                ctx.interceptor.interceptRequest(tdrive_info)
                tdrive_info.block.assert_called_once_with(True)

                media_info = MagicMock()
                media_info.requestUrl.return_value = QUrl("https://cdn.example.com/hls/master.m3u8")
                media_info.firstPartyUrl.return_value = QUrl("https://example.com/watch")
                ctx.interceptor.interceptRequest(media_info)
                media_info.block.assert_not_called()
                assert captured == [("https://example.com/watch", "https://cdn.example.com/hls/master.m3u8")]

                seg_info = MagicMock()
                seg_info.requestUrl.return_value = QUrl("https://cdn.example.com/hls/seg01.ts")
                ctx.interceptor.interceptRequest(seg_info)
                assert len(captured) == 1

                # Raw googlevideo.com adaptive chunks must be ignored so YouTube pages parse cleanly
                gv_info = MagicMock()
                gv_info.requestUrl.return_value = QUrl(
                    "https://rr8---sn.googlevideo.com/videoplayback?expire=1797280&ei=abc"
                )
                ctx.interceptor.interceptRequest(gv_info)
                assert len(captured) == 1
            finally:
                page.deleteLater()
                QCoreApplication.processEvents()
        finally:
            ctx.dispose()
            QCoreApplication.processEvents()

    def test_isolated_page_suppresses_third_party_console_spam_while_preserving_drm(self, qapp, tmp_path, monkeypatch):
        from PySide6.QtWebEngineCore import QWebEnginePage
        from core_app.presentation.native_ui.workspace.web_browser_workspace import _IsolatedWebPage

        ctx = IsolatedBrowserContext(profile_dir=tmp_path / "bp_console")
        ws = MagicMock()
        page = _IsolatedWebPage(ctx, ws)
        super_calls = []
        drm_events = []
        page.drm_detected.connect(drm_events.append)
        monkeypatch.setattr(
            QWebEnginePage,
            "javaScriptConsoleMessage",
            lambda *args, **kwargs: super_calls.append(args),
        )
        try:
            level = QWebEnginePage.JavaScriptConsoleMessageLevel.WarningMessageLevel
            page.javaScriptConsoleMessage(level, "Unrecognized feature: 'web-share'.", 1, "https://example.com")
            page.javaScriptConsoleMessage(level, "Failed to create WebGPU Context Provider", 2, "https://example.com")
            page.javaScriptConsoleMessage(level, "[TDRIVE_DRM] widevine-detected", 3, "https://example.com")
            assert super_calls == []
            assert drm_events == ["[TDRIVE_DRM] widevine-detected"]
        finally:
            page.deleteLater()
            QCoreApplication.processEvents()
            ctx.dispose()
            QCoreApplication.processEvents()


class TestWebBrowserWorkspaceIntegration:
    @pytest.fixture(autouse=True)
    def _clean_browser_state(self):
        state_file = utils.get_user_data_dir() / "browser_state.json"
        if state_file.exists():
            state_file.unlink()
        yield
        if state_file.exists():
            state_file.unlink()

    def test_workspace_tabs_bookmarks_batch_panel_and_lazy_restore(self, qapp, in_memory_db):
        loop = asyncio.new_event_loop()
        try:
            # Seed browser_state.json with 2 tabs so second tab restores lazily as placeholder
            state_file = utils.get_user_data_dir() / "browser_state.json"
            state_file.parent.mkdir(parents=True, exist_ok=True)
            state_file.write_text(
                json.dumps(
                    {
                        "bookmarks": [],
                        "active_index": 0,
                        "tabs": [
                            {"url": "", "title": ""},
                            {"url": "https://example.com/saved", "title": "Saved Tab"},
                        ],
                    }
                ),
                encoding="utf-8",
            )

            mock_service = MagicMock()
            mock_service.get_folder_tree_data.return_value = [{"id": 1, "name": "TDrive", "parent_id": None}]
            mock_service.ingest_service = MagicMock()
            mock_service.ingest_service.resolve_default_target_folder_id.return_value = 1

            ws = WebBrowserWorkspace(mock_service, loop)
            try:
                # 1. Outer shell margins match web .app-container (0, 8, 8, 8) and 56px rail
                m = ws.layout().contentsMargins()
                assert (m.left(), m.top(), m.right(), m.bottom()) == (0, 8, 8, 8)
                assert ws.nav_rail.width() == 56
                assert all(
                    btn.text() == ""
                    and not btn.isCheckable()
                    and btn.iconSize() == QSize(16, 16)
                    and not btn.icon().isNull()
                    for btn in ws.nav_rail._nav_buttons.values()
                )

                # 1b. Clicking another nav item leaves ONLY browser active (zero selection ghost)
                nav_events = []
                ws.return_to_web_nav.connect(nav_events.append)
                ws.nav_rail._nav_buttons["trash"].click()
                assert nav_events == ["trash"]
                assert ws.nav_rail._nav_buttons["browser"].property("active") is True
                assert all(
                    ws.nav_rail._nav_buttons[pid].property("active") is False
                    for pid in ("files", "transfer", "shared", "trash", "telegram")
                )

                # 1c. Avatar decoding accepts raw base64, normal data URLs, and double-prefixed URLs; persists across partial updates
                img = QImage(32, 32, QImage.Format.Format_ARGB32)
                img.fill(QColor("#2563EB"))
                buf = QBuffer()
                buf.open(QIODevice.OpenModeFlag.WriteOnly)
                img.save(buf, "PNG")
                b64_str = base64.b64encode(bytes(buf.data())).decode("ascii")
                buf.close()

                for avatar_payload in (
                    f"data:image/png;base64,{b64_str}",
                    f"data:image/jpeg;base64,data:image/png;base64,{b64_str}",
                    b64_str,
                ):
                    ws.nav_rail._avatar_bytes = None
                    ws.update_nav_rail_state({"avatarDataUrl": avatar_payload})
                    assert ws.nav_rail._avatar_bytes is not None
                    assert ws.nav_rail._user_btn.iconSize() == QSize(30, 30)

                ws.update_nav_rail_state({"transferBadgeCount": 1})
                assert ws.nav_rail._avatar_bytes is not None
                assert ws.nav_rail._user_btn.iconSize() == QSize(30, 30)

                # 1d. Zero native Qt toolTip strings anywhere; custom frontend-matched tooltip reveals & intercepts QHelpEvent
                for child in ws.findChildren(QWidget):
                    assert child.toolTip() == ""
                assert ws.nav_rail._help_btn.property("_tdrive_tooltip_text") in (None, "")
                assert ws.nav_rail._settings_btn.property("_tdrive_tooltip_text") in (None, "")
                assert ws.nav_rail._user_btn.property("_tdrive_tooltip_text") in (None, "")

                ws.show()
                QCoreApplication.processEvents()
                tip_mgr = StyledTooltipManager.instance()
                files_btn = ws.nav_rail._nav_buttons["files"]
                tip_mgr.show_for(files_btn, immediate=True)
                assert tip_mgr.is_visible() is True
                assert tip_mgr.current_text() == str(files_btn.property("_tdrive_tooltip_text"))
                assert tip_mgr.current_placement() == "right"
                help_evt = QHelpEvent(
                    QEvent.Type.ToolTip, files_btn.rect().center(), files_btn.mapToGlobal(files_btn.rect().center())
                )
                assert QCoreApplication.sendEvent(files_btn, help_evt) is True
                tip_mgr.hide_tooltip()
                assert tip_mgr.is_visible() is False

                # 2. Right panel starts collapsed by default & no built-in default bookmarks exist
                assert ws.download_panel.isVisible() is False
                new_tab = ws._tabs[0]["widget"]
                assert new_tab.get_bookmarks() == []
                assert new_tab._bm_empty_card.isHidden() is False

                # 3. Tab 0 is active NewTabWidget (using custom pill chip); Tab 1 is lazy unmaterialized placeholder
                assert len(ws._tabs) == 2
                assert len(ws._tab_chips) == 2
                assert ws._tabs[1]["lazy"] is True
                assert ws._tabs[1]["view"] is None

                # 4. NavRailState projection syncs badges, themes, and i18n retranslate
                ws.update_nav_rail_state(
                    {
                        "activePage": "browser",
                        "transferBadgeCount": 3,
                        "hasUpdateDot": True,
                        "theme": "dark",
                    }
                )
                ws.retranslate_ui()
                assert ws.nav_rail.get_state()["transferBadgeCount"] == 3
                assert ws.nav_rail._transfer_badge.isHidden() is False
                assert ws.nav_rail._update_dot.isHidden() is False

                # 5. Submitting multi-line batch URLs auto-expands the right panel
                urls = new_tab.submit_batch_text("https://a.example.com/1.mp4\nhttps://b.example.com/2.mp4")
                assert len(urls) == 2
                assert ws.download_panel.isHidden() is False
                assert ws.download_panel._items_list.count() == 2

                # 6. Closing panel hides it again; t.me/ omnibox link routes to Telegram signal
                ws.download_panel.collapse_requested.emit()
                assert ws.download_panel.isVisible() is False

                tg_links = []
                ws.telegram_link_requested.connect(tg_links.append)
                route_res = ws.route_and_open("https://t.me/mychannel/42")
                assert route_res["route"] == "telegram"
                assert tg_links == ["https://t.me/mychannel/42"]
            finally:
                ws.dispose()
                ws.deleteLater()
                QCoreApplication.processEvents()
        finally:
            loop.close()

    def test_main_window_mounts_workspace_return_widget_and_clipboard_card(self, web_bridge):
        service = web_bridge.service
        from core_app.presentation.native_ui.windows.main_window import MainWindow

        mw = MainWindow(service, service._shared_state.loop)
        try:
            # Show clipboard card inside MainWindow
            mw.show_clipboard_prompt("https://youtu.be/clip99")
            assert mw._clipboard_prompt.isHidden() is False

            # Switch to WebBrowserWorkspace via bridge signal
            mw.bridge.open_web_browser_workspace("")
            QCoreApplication.processEvents()
            assert mw.browser_workspace is not None
            assert mw.stacked_widget.currentWidget() is mw.browser_workspace

            # Switching theme & language updates both MainWindow and browser_workspace
            mw.apply_theme("dark")
            assert mw.browser_workspace._theme == "dark"
            mw.bridge.language_changed.emit("en-US")
            QCoreApplication.processEvents()

            # Routing a t.me link from WebBrowserWorkspace switches back to web_view & requests TG jump
            jumps = []
            mw.bridge.telegram_jump_requested.connect(lambda p: jumps.append(json.loads(p)))
            mw.browser_workspace.route_and_open("https://t.me/c/1234/56")
            QCoreApplication.processEvents()
            assert mw.stacked_widget.currentWidget() is mw.web_view
            assert jumps == [{"chat_id": "-1001234", "msg_id": 56}]
        finally:
            mw._is_logging_out = True
            mw.close()
            mw.deleteLater()
            QCoreApplication.processEvents()

    def test_workspace_transition_veil_prevents_page1_flash_on_visible_return(self, web_bridge, monkeypatch):
        from PySide6.QtCore import Qt
        from PySide6.QtGui import QPixmap
        from core_app.presentation.native_ui.windows.main_window import MainWindow

        service = web_bridge.service
        mw = MainWindow(service, service._shared_state.loop)
        try:
            mw.resize(1024, 680)
            mw.show()
            QCoreApplication.processEvents()

            veil = mw._transition_veil
            assert bool(veil.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)) is True
            assert bool(veil.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)) is True
            assert bool(veil.windowFlags() & Qt.WindowType.NoDropShadowWindowHint) is True
            assert not hasattr(veil, "_fade_anim")

            # Verify bridge notify_page_transition_ready signal emits token cleanly
            ready_tokens = []
            mw.bridge.page_transition_ready.connect(ready_tokens.append)
            mw.bridge.notify_page_transition_ready(99)
            assert ready_tokens == [99]

            # Enter WebBrowserWorkspace via bridge signal: NO Tool veil on Browser entry (zero gray shadow)
            from PySide6.QtCore import QPoint

            mw.bridge.open_web_browser_workspace("")
            QCoreApplication.processEvents()
            assert mw.stacked_widget.currentWidget() is mw.browser_workspace
            assert veil.isVisible() is False

            # Verify divider wrapper preserves exact 10px CSS gap from theme_btn and help_btn (6px + 4px margin)
            rail = mw.browser_workspace.nav_rail
            theme_y = rail._theme_btn.mapTo(rail, QPoint(0, 0)).y()
            div_y = rail._divider.mapTo(rail, QPoint(0, 0)).y()
            help_y = rail._help_btn.mapTo(rail, QPoint(0, 0)).y()
            assert div_y - (theme_y + rail._theme_btn.height()) == 10
            assert help_y - (div_y + rail._divider.height()) == 10

            # Stub page.runJavaScript so we can assert prepare runs BEFORE stacked_widget switches back
            js_calls = []
            stacked_during_prepare = []
            page = mw.web_view.page()

            def _fake_run_js(script, cb=None):
                js_calls.append(script)
                if cb is not None:
                    stacked_during_prepare.append(mw.stacked_widget.currentWidget() is mw.browser_workspace)
                    cb(True)

            monkeypatch.setattr(page, "runJavaScript", _fake_run_js)
            monkeypatch.setattr(mw.browser_workspace.nav_rail, "grab", lambda: QPixmap(56, 600))

            mw.browser_workspace.return_to_web_nav.emit("trash")
            QCoreApplication.processEvents()

            # During prepareNativePageReturn callback, stacked_widget was still protected behind opaque veil
            assert stacked_during_prepare == [True]
            assert any("prepareNativePageReturn" in s for s in js_calls)
            assert any("commitNativePageReturn" in s for s in js_calls)
            assert mw.stacked_widget.currentWidget() is mw.web_view
            assert veil.isVisible() is True
            token = mw._transition_token

            # Stale token must NOT hide current opaque veil
            mw.bridge.notify_page_transition_ready(token - 1)
            assert mw._transition_fallback_timer.isActive() is True
            assert veil.isVisible() is True

            # Matching token stops fallback timer & drops the opaque veil immediately in 0ms
            mw.bridge.notify_page_transition_ready(token)
            assert mw._transition_fallback_timer.isActive() is False
            assert veil.isVisible() is False
        finally:
            mw._is_logging_out = True
            mw.close()
            mw.deleteLater()
            QCoreApplication.processEvents()

    def test_browser_utility_theme_toggles_in_place_and_settings_uses_overlay(self, web_bridge, monkeypatch):
        import base64
        from PySide6.QtGui import QImage, QPixmap
        from core_app.presentation.native_ui.windows.main_window import MainWindow

        service = web_bridge.service
        mw = MainWindow(service, service._shared_state.loop)
        try:
            mw.resize(1024, 680)
            mw.show()
            QCoreApplication.processEvents()

            mw.apply_theme("light")
            mw.bridge.open_web_browser_workspace("")
            QCoreApplication.processEvents()
            assert mw.stacked_widget.currentWidget() is mw.browser_workspace

            # Verify lossless PNG canvas snapshot grab returns non-black browser pixels
            snap_url = mw._capture_browser_canvas_data_url()
            assert snap_url.startswith("data:image/png;base64,")
            snap_img = QImage.fromData(base64.b64decode(snap_url.split(",", 1)[1]))
            assert not snap_img.isNull()
            assert snap_img.pixelColor(snap_img.width() // 2, snap_img.height() // 2).lightness() > 20

            # Spy page.runJavaScript cleanly across theme toggle, stale nav sync, and settings overlay
            js_calls = []
            page = mw.web_view.page()

            def _fake_run_js(script, cb=None):
                js_calls.append(script)
                if cb is not None:
                    cb(True)

            monkeypatch.setattr(page, "runJavaScript", _fake_run_js)
            monkeypatch.setattr(mw.browser_workspace.nav_rail, "grab", lambda: QPixmap(56, 600))

            # 1. Theme toggle stays on WebBrowserWorkspace and invokes applyThemeFromNative("dark")
            mw.browser_workspace.return_to_web_utility.emit("theme")
            QCoreApplication.processEvents()
            assert mw.stacked_widget.currentWidget() is mw.browser_workspace
            assert mw._current_theme == "dark"
            assert mw.browser_workspace._theme == "dark"
            assert mw._browser_utility_overlay_active is False
            assert any("applyThemeFromNative" in s and '"dark"' in s for s in js_calls)

            # Stale nav_rail_state from web view must NEVER revert MainWindow/WorkspaceNavRail theme
            mw.bridge.sync_nav_rail_state(json.dumps({"activePage": "files", "theme": "light"}))
            QCoreApplication.processEvents()
            assert mw.browser_workspace.nav_rail._theme == "dark"

            # 2. Settings utility uses real canvas_pixmap & 0ms veil drop (zero white/black flash)
            js_calls.clear()
            mw.browser_workspace.return_to_web_utility.emit("settings")
            QCoreApplication.processEvents()
            assert mw._browser_utility_overlay_active is True
            assert mw.stacked_widget.currentWidget() is mw.web_view
            assert mw._transition_veil._canvas_pixmap is not None
            assert mw._transition_fade_duration_ms == 0
            assert any("openBrowserUtilityOverlay" in s and '"settings"' in s for s in js_calls)
            assert not any("openNavActionFromNative" in s for s in js_calls)
            mw.bridge.notify_page_transition_ready(mw._transition_token)
            assert mw._transition_veil.isVisible() is False

            # 3. Closing settings returns to WebBrowserWorkspace first, then runs cleanupBrowserUtilityOverlay
            js_calls.clear()
            mw.bridge.open_web_browser_workspace("")
            QCoreApplication.processEvents()
            assert mw._browser_utility_overlay_active is False
            assert mw.stacked_widget.currentWidget() is mw.browser_workspace
            assert any("cleanupBrowserUtilityOverlay" in s for s in js_calls)
        finally:
            mw._is_logging_out = True
            mw.close()
            mw.deleteLater()
            QCoreApplication.processEvents()

    def test_download_panel_clamps_long_urls_popups_strategies_and_youtube_shorts(self, qapp, in_memory_db):
        import threading
        import time

        loop = asyncio.new_event_loop()
        th = threading.Thread(target=lambda: (asyncio.set_event_loop(loop), loop.run_forever()), daemon=True)
        th.start()
        try:
            mock_service = MagicMock()
            mock_service.get_folder_tree_data.return_value = [{"id": 1, "name": "TDrive", "parent_id": None}]
            mock_service.ingest_service = MagicMock()
            mock_service.ingest_service.resolve_default_target_folder_id.return_value = 1

            async def _fake_parse(url):
                return {
                    "success": True,
                    "strategy": "ytdlp_mux",
                    "url": url,
                    "title": "別人都畫薯片，她卻拿了一包真正的薯片",
                    "formats": [{"format_id": "137+140", "height": 1080, "ext": "mp4"}],
                    "default_folder_id": 1,
                }

            mock_service.parse_ingest_url = _fake_parse

            ws = WebBrowserWorkspace(mock_service, loop)
            try:
                ws.resize(1280, 800)
                ws.show()
                QCoreApplication.processEvents()

                # 1. Tab chip elides long CJK titles cleanly with ellipsis inside 210px width
                chip = ws._tab_chips[0]
                chip.set_title("別人都畫薯片，她卻拿了一包真正的薯片超長標題測試內容")
                QCoreApplication.processEvents()
                assert chip.width() <= 210
                assert chip._title_lbl.text().endswith(("...", "…"))

                # 2. Long unbroken URL must never inflate dpBody, push cloud picker offscreen, or break custom QComboBox popup
                long_url = "https://cdn.example.com/videoplayback?" + ("a=1234567890&" * 40) + "end=1"
                ws.set_panel_expanded(True)
                panel = ws.download_panel
                panel.show_sniffed_candidates([{"url": long_url, "label": "Sample Stream"}])
                QCoreApplication.processEvents()

                assert panel._body.width() <= panel.width()
                assert panel._current_strategy == "ytdlp_mux"
                assert panel._format_combo.count() >= 1
                assert panel._choose_cloud_btn.isVisible() is True
                assert (
                    panel._choose_cloud_btn.mapTo(panel, panel._choose_cloud_btn.rect().bottomRight()).x()
                    <= panel.width()
                )
                assert panel._cloud_path_card.height() >= 30

                panel._sub_combo.showPopup()
                QCoreApplication.processEvents()
                popup = panel._sub_combo.popup_window()
                assert popup.isVisible() is True
                assert popup.width() == panel._sub_combo.width()
                assert panel._sub_combo._popup_list.hasAutoScroll() is False
                assert popup.height() == (3 * 32 + 2 * 2 + 10)
                assert popup.geometry().left() >= panel.mapToGlobal(panel.rect().topLeft()).x() - 2
                assert popup.geometry().right() <= panel.mapToGlobal(panel.rect().topRight()).x() + 2
                panel._sub_combo._on_popup_item_clicked(panel._sub_combo._popup_list.item(1))
                assert panel._sub_combo.currentData() == "embed"
                assert popup.isVisible() is False

                # 3. Navigating active tab to YouTube Shorts registers playable page, parses formats, and pre-fills filename
                rec = ws._tabs[0]
                shorts_url = "https://www.youtube.com/shorts/nXflhOaqEps"
                ws._on_tab_url_changed(rec, shorts_url)
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline and not rec.get("parsed_meta"):
                    QCoreApplication.processEvents()
                    time.sleep(0.02)

                assert rec.get("parsed_meta") is not None
                assert panel._current_url == shorts_url
                assert panel._media_title_lbl.text() == "別人都畫薯片，她卻拿了一包真正的薯片"
                assert panel._filename_input.text() == "別人都畫薯片，她卻拿了一包真正的薯片"
                assert panel._current_strategy == "ytdlp_mux"
                assert panel._format_combo.count() >= 2
                assert panel._items_list.isVisible() is False

                # 4. Custom filename + Local destination mode emits local_dir, save_mode="local", and custom title
                submitted = []
                panel.ingest_submitted.connect(submitted.append)
                panel._filename_input.setText("自訂短片:名稱?")
                panel._filename_input.textEdited.emit("自訂短片:名稱?")
                panel._dest_local_btn.click()
                local_dest = str(utils.get_user_data_dir() / "local_exports")
                panel._local_path_input.setText(local_dest)
                assert panel._cloud_dest_widget.isVisible() is False
                assert panel._local_dest_widget.isVisible() is True
                panel._submit_btn.click()

                assert len(submitted) == 1
                assert submitted[0]["save_mode"] == "local"
                assert submitted[0]["local_dir"] == local_dest
                assert submitted[0]["target_folder_id"] is None
                assert submitted[0]["title"] == "自訂短片_名稱_"
            finally:
                ws.dispose()
                ws.deleteLater()
                QCoreApplication.processEvents()
        finally:
            loop.call_soon_threadsafe(loop.stop)
            th.join(timeout=2)
            loop.close()

    def test_cloud_folder_picker_dialog_tree_search_and_subfolder_creation(self, qapp, monkeypatch):
        from PySide6.QtWidgets import QInputDialog
        from core_app.presentation.native_ui.workspace.cloud_folder_picker_dialog import (
            CloudFolderPickerDialog,
            build_folder_path_str,
        )

        folders = [
            {"id": 1, "name": "TDrive", "parent_id": None},
            {"id": 2, "name": "Media", "parent_id": 1},
            {"id": 3, "name": "YouTube", "parent_id": 2},
            {"id": 4, "name": "Archive", "parent_id": 1},
        ]
        assert build_folder_path_str(folders, 3) == "TDrive / Media / YouTube"

        dlg = CloudFolderPickerDialog(folders=folders, selected_folder_id=3, theme="dark")
        try:
            # Zero native QWidget toolTip() calls anywhere inside picker dialog
            for child in dlg.findChildren(QWidget):
                assert child.toolTip() == ""

            assert dlg.selected_folder_id() == 3
            assert dlg.selected_folder_path() == "TDrive / Media / YouTube"

            # Search filter keeps matching node + ancestors visible while hiding unrelated Archive
            dlg._search_input.setText("youtube")
            QCoreApplication.processEvents()
            assert dlg._items_by_id[3].isHidden() is False
            assert dlg._items_by_id[2].isHidden() is False
            assert dlg._items_by_id[1].isHidden() is False
            assert dlg._items_by_id[4].isHidden() is True

            # Creating subfolder under currently selected node selects the newly added folder when refreshed
            dlg._search_input.setText("")
            created_reqs = []
            dlg.folder_create_requested.connect(lambda name, pid: created_reqs.append((name, pid)))
            monkeypatch.setattr(QInputDialog, "getText", lambda *_a, **_kw: ("Shorts", True))
            dlg._new_sub_btn.click()
            assert created_reqs == [("Shorts", 3)]

            dlg.set_folders(folders + [{"id": 5, "name": "Shorts", "parent_id": 3}])
            assert dlg.selected_folder_id() == 5
            assert dlg.selected_folder_path() == "TDrive / Media / YouTube / Shorts"
        finally:
            dlg.close()
            dlg.deleteLater()
            QCoreApplication.processEvents()

    def test_download_panel_three_track_modes_dedup_and_locale_parity(self, qapp):
        from pathlib import Path
        from core_app.presentation.native_ui.workspace.download_panel_widget import DownloadPanelWidget

        # 1. Locale parity check between zh-TW.json and en-US.json for browser keys
        root = Path(__file__).resolve().parents[3]
        zh = json.loads((root / "web" / "locales" / "zh-TW.json").read_text(encoding="utf-8"))
        en = json.loads((root / "web" / "locales" / "en-US.json").read_text(encoding="utf-8"))
        assert set(zh["browser"].keys()) == set(en["browser"].keys())

        panel = DownloadPanelWidget()
        try:
            panel.resize(360, 720)
            panel.show()
            QCoreApplication.processEvents()

            # Zero native QWidget toolTip() anywhere in panel
            for child in panel.findChildren(QWidget):
                assert child.toolTip() == ""

            # Build realistic YouTube formats (>20 entries including storyboards, 4K/1080p60/1080p/720p/480p/360p, M4A & Opus)
            formats = (
                [
                    {"format_id": f"sb{i}", "ext": "mhtml", "protocol": "mhtml", "vcodec": "none", "acodec": "none"}
                    for i in range(6)
                ]
                + [
                    {
                        "format_id": "243",
                        "ext": "webm",
                        "height": 360,
                        "fps": 30,
                        "vcodec": "vp9",
                        "acodec": "none",
                        "filesize": 6_000_000,
                    },
                    {
                        "format_id": "18",
                        "ext": "mp4",
                        "height": 360,
                        "fps": 30,
                        "vcodec": "avc1.42001E",
                        "acodec": "mp4a.40.2",
                        "filesize": 9_000_000,
                    },
                    {
                        "format_id": "135",
                        "ext": "mp4",
                        "height": 480,
                        "fps": 30,
                        "vcodec": "avc1.4d401f",
                        "acodec": "none",
                        "filesize": 12_000_000,
                    },
                    {
                        "format_id": "136",
                        "ext": "mp4",
                        "height": 720,
                        "fps": 30,
                        "vcodec": "avc1.4d401f",
                        "acodec": "none",
                        "filesize": 22_000_000,
                    },
                    {
                        "format_id": "298",
                        "ext": "mp4",
                        "height": 1080,
                        "fps": 60,
                        "vcodec": "avc1.64002a",
                        "acodec": "none",
                        "filesize": 45_000_000,
                    },
                    {
                        "format_id": "137",
                        "ext": "mp4",
                        "height": 1080,
                        "fps": 30,
                        "vcodec": "avc1.640028",
                        "acodec": "none",
                        "filesize": 35_000_000,
                    },
                    {
                        "format_id": "271",
                        "ext": "webm",
                        "height": 1440,
                        "fps": 30,
                        "vcodec": "vp9",
                        "acodec": "none",
                        "filesize": 75_000_000,
                    },
                    {
                        "format_id": "313",
                        "ext": "webm",
                        "height": 2160,
                        "fps": 30,
                        "vcodec": "vp9",
                        "acodec": "none",
                        "filesize": 150_000_000,
                    },
                    {
                        "format_id": "139",
                        "ext": "m4a",
                        "vcodec": "none",
                        "acodec": "mp4a.40.5",
                        "abr": 48,
                        "filesize": 1_200_000,
                    },
                    {
                        "format_id": "140",
                        "ext": "m4a",
                        "vcodec": "none",
                        "acodec": "mp4a.40.2",
                        "abr": 128,
                        "filesize": 3_200_000,
                    },
                    {
                        "format_id": "251",
                        "ext": "webm",
                        "vcodec": "none",
                        "acodec": "opus",
                        "abr": 160,
                        "filesize": 3_800_000,
                    },
                ]
                + [
                    {
                        "format_id": f"23{i}",
                        "ext": "mp4",
                        "height": 480,
                        "fps": 30,
                        "vcodec": "avc1.4d401f",
                        "acodec": "none",
                        "filesize": 10_000_000,
                    }
                    for i in range(10)
                ]
            )

            panel.show_parsed_result(
                {
                    "success": True,
                    "url": "https://www.youtube.com/watch?v=demo1234",
                    "title": "4K Demo Clip",
                    "formats": formats,
                    "default_folder_id": 1,
                }
            )
            QCoreApplication.processEvents()

            av_labels = [panel._format_combo.itemText(i) for i in range(panel._format_combo.count())]
            av_specs = [panel._format_combo.itemData(i) for i in range(panel._format_combo.count())]
            assert panel._sub_combo.isVisible() is True
            assert all(
                "mhtml" not in lbl.lower() and not s["format_id"].startswith("sb")
                for lbl, s in zip(av_labels, av_specs)
            )
            assert any("2160p 4K" in lbl for lbl in av_labels)
            assert any("1080p 60fps" in lbl for lbl in av_labels)
            # DASH 1080p60 video-only track paired cleanly with +bestaudio
            f1080_60 = next(s for s in av_specs if s["format_id"].startswith("298"))
            assert "+bestaudio" in f1080_60["format_id"]

            # Switch to Audio-Only mode
            submitted = []
            panel.ingest_submitted.connect(submitted.append)
            panel._track_audio_btn.click()
            QCoreApplication.processEvents()
            assert panel._sub_combo.isVisible() is False
            aud_specs = [panel._format_combo.itemData(i) for i in range(panel._format_combo.count())]
            aud_labels = [panel._format_combo.itemText(i) for i in range(panel._format_combo.count())]
            assert any("Opus" in lbl and "160 kbps" in lbl for lbl in aud_labels)
            assert any("AAC" in lbl and "128 kbps" in lbl for lbl in aud_labels)
            # Select M4A AAC 128k track
            m4a_idx = next(i for i, s in enumerate(aud_specs) if s["format_id"] == "140")
            panel._format_combo.setCurrentIndex(m4a_idx)
            panel._submit_btn.click()
            assert submitted[-1]["track_mode"] == "audio"
            assert submitted[-1]["format_id"] == "140"
            assert submitted[-1]["vcodec"] == "none"
            assert submitted[-1]["subtitle_mode"] == "none"

            # Switch to Video-Only (Muted) mode
            panel._track_video_btn.click()
            QCoreApplication.processEvents()
            assert panel._sub_combo.isVisible() is False
            vid_specs = [panel._format_combo.itemData(i) for i in range(panel._format_combo.count())]
            assert all("+bestaudio" not in s["format_id"] for s in vid_specs)
            f4k_idx = next(i for i, s in enumerate(vid_specs) if s["format_id"] == "313")
            panel._format_combo.setCurrentIndex(f4k_idx)
            panel._submit_btn.click()
            assert submitted[-1]["track_mode"] == "video"
            assert submitted[-1]["format_id"] == "313"
            assert submitted[-1]["acodec"] == "none"
            assert submitted[-1]["subtitle_mode"] == "none"
        finally:
            panel.close()
            panel.deleteLater()
            QCoreApplication.processEvents()


def test_browser_state_store_roundtrip_and_corrupt_json_resilience(tmp_path):
    """BrowserStateStore handles missing files, save/load roundtrips, and corrupt JSON cleanly."""
    from core_app.presentation.native_ui.workspace.browser_state_store import BrowserStateStore

    state_file = tmp_path / "nested" / "browser_state.json"
    store = BrowserStateStore(state_file)

    empty = store.load()
    assert empty == {"bookmarks": [], "tabs": [], "active_index": 0}

    bookmarks = [{"title": "YouTube", "url": "https://www.youtube.com"}]
    tabs = [{"url": "https://example.com", "title": "Example"}, {"url": "", "title": ""}]
    assert store.save(bookmarks, tabs, active_index=1) is True
    assert state_file.is_file()

    restored = store.load()
    assert restored["bookmarks"] == bookmarks
    assert restored["active_index"] == 1
    assert restored["tabs"] == [
        {"url": "https://example.com", "title": "Example"},
        {"url": "", "title": "New Tab"},
    ]

    state_file.write_text("{corrupt-json", encoding="utf-8")
    fallback = store.load()
    assert fallback == {"bookmarks": [], "tabs": [], "active_index": 0}


def test_download_panel_parabolic_features_multilang_timeframe_chapters_and_batch_pipes():
    """Verify multi-language/-sr format curation, timeframe/split-chapters/sub-lang UI, pref persistence, and batch pipes."""
    from PySide6.QtCore import QCoreApplication
    from core_app.application.ingest.url_router import IngestUrlRouter
    from core_app.core.settings_manager import SettingsManager
    from core_app.presentation.native_ui.workspace.download_panel_widget import DownloadPanelWidget
    from core_app.presentation.native_ui.workspace.format_catalog import build_format_options

    # 1. Multi-language + AD audio track preservation and -sr filtering
    raw_formats = [
        {"format_id": "270-sr", "ext": "mp4", "height": 2160, "vcodec": "avc1", "acodec": "none"},
        {"format_id": "137", "ext": "mp4", "height": 1080, "vcodec": "avc1", "acodec": "none", "filesize": 10_000_000},
        {
            "format_id": "140-en",
            "ext": "m4a",
            "vcodec": "none",
            "acodec": "mp4a.40.2",
            "abr": 128,
            "language": "en",
            "filesize": 2_000_000,
        },
        {
            "format_id": "140-ja",
            "ext": "m4a",
            "vcodec": "none",
            "acodec": "mp4a.40.2",
            "abr": 128,
            "language": "ja",
            "filesize": 2_000_000,
        },
        {
            "format_id": "140-en-audiodesc",
            "ext": "m4a",
            "vcodec": "none",
            "acodec": "mp4a.40.2",
            "abr": 128,
            "language": "en",
            "has_audio_desc": True,
            "filesize": 2_000_000,
        },
    ]
    av_opts = build_format_options(raw_formats, track_mode="av")
    assert all("270-sr" not in opt["format_id"] for opt in av_opts)
    aud_opts = build_format_options(raw_formats, track_mode="audio")
    aud_fids = [o["format_id"] for o in aud_opts]
    assert "140-en" in aud_fids
    assert "140-ja" in aud_fids
    assert "140-en-audiodesc" in aud_fids
    ad_opt = next(o for o in aud_opts if o["format_id"] == "140-en-audiodesc")
    assert "en (AD)" in ad_opt["label"]

    panel = DownloadPanelWidget()
    panel_restored = None
    try:
        panel._track_av_btn.click()
        panel._dest_cloud_btn.click()
        panel.set_folders(
            [
                {"id": 1, "parent_id": None, "name": "TDrive"},
                {"id": 12, "parent_id": 1, "name": "Podcasts"},
            ]
        )
        panel.show_parsed_result(
            {
                "success": True,
                "strategy": "ytdlp_mux",
                "url": "https://www.youtube.com/watch?v=parabolic",
                "title": "Chaptered Video",
                "duration": 600,
                "formats": raw_formats,
                "subtitles": ["en"],
                "auto_subtitles": ["zh-Hant"],
                "subtitle_entries": [
                    {"lang": "en", "is_auto": False},
                    {"lang": "zh-Hant", "is_auto": True},
                ],
            }
        )
        QCoreApplication.processEvents()

        # Select embed subtitles + specific auto language + time frame + split chapters
        embed_idx = panel._sub_combo.findData("embed")
        assert embed_idx >= 0
        panel._sub_combo.setCurrentIndex(embed_idx)
        zh_idx = panel._sub_lang_combo.findData("zh-Hant")
        assert zh_idx >= 0
        panel._sub_lang_combo.setCurrentIndex(zh_idx)
        panel._time_start_input.setText("00:10")
        panel._time_end_input.setText("01:30")
        panel._split_chapters_check.setChecked(True)
        QCoreApplication.processEvents()

        submitted = []
        panel.ingest_submitted.connect(submitted.append)
        panel._submit_btn.click()

        assert len(submitted) == 1
        sub = submitted[0]
        assert sub["subtitle_mode"] == "embed"
        assert sub["subtitle_langs"] == ["zh-Hant"]
        assert list(sub["time_frame"]) == [10.0, 90.0]
        assert sub["split_chapters"] is True

        # Verify preferences were persisted and restored on a fresh panel instance
        sm = SettingsManager()
        assert sm.get("lastIngestSubtitleMode") == "embed"
        assert sm.get("lastIngestSplitChapters") is True
        panel_restored = DownloadPanelWidget()
        assert panel_restored._sub_combo.currentData() == "embed"
        assert panel_restored._split_chapters_check.isChecked() is True

        # 2. Verify URL | folder | filename batch pipe syntax maps to cloud folder & custom title
        entries = IngestUrlRouter.parse_batch_entries(
            "https://example.com/a.mp4 | Podcasts | Custom Episode 1\nhttps://example.com/b.mp4 | | Custom Episode 2\n"
        )
        panel.show_batch_urls(entries)
        submitted.clear()
        panel._submit_btn.click()
        assert len(submitted) == 2
        assert submitted[0]["target_folder_id"] == 12
        assert submitted[0]["title"] == "Custom Episode 1"
        assert submitted[1]["target_folder_id"] == 1
        assert submitted[1]["title"] == "Custom Episode 2"
    finally:
        SettingsManager().set_many(
            {
                "lastIngestTrackMode": "av",
                "lastIngestSaveMode": "cloud",
                "lastIngestSubtitleMode": "",
                "lastIngestSubtitleLangs": [],
                "lastIngestSplitChapters": False,
            }
        )
        if panel_restored is not None:
            panel_restored.close()
            panel_restored.deleteLater()
        panel.close()
        panel.deleteLater()
        QCoreApplication.processEvents()


def test_download_panel_parsing_state_guard_and_failure_retry():
    """Verify parsing banner, sniffed-candidate isolation during parse, and retry banner on failure."""
    from PySide6.QtCore import QCoreApplication
    from core_app.presentation.native_ui.workspace.download_panel_widget import DownloadPanelWidget

    panel = DownloadPanelWidget()
    try:
        watch_url = "https://www.youtube.com/watch?v=abc123&list=RDabc123&start_radio=1"
        panel.show_parsing_state(watch_url, title="Mix Video")
        assert panel._is_parsing is True
        assert not panel._tool_banner.isHidden()
        assert panel._tool_banner.property("state") == "info"
        assert panel._tool_retry_btn.isHidden()

        # Sniffed adaptive segment arriving mid-parse must not overwrite the active page source
        panel.show_sniffed_candidates(
            [
                {
                    "url": "https://rr1---sn.googlevideo.com/videoplayback?mime=video/mp4",
                    "label": "videoplayback",
                    "strategy": "ytdlp_mux",
                }
            ]
        )
        assert panel._current_url == watch_url

        # Failed parse shows error banner + Retry button and clears _is_parsing
        retried = []
        panel.tools_retry_requested.connect(lambda: retried.append(True))
        panel.show_parsed_result({"success": False, "url": watch_url, "strategy": "ytdlp_mux"})
        assert panel._is_parsing is False
        assert not panel._tool_banner.isHidden()
        assert panel._tool_banner.property("state") == "error"
        assert not panel._tool_retry_btn.isHidden()
        panel._tool_retry_btn.click()
        assert len(retried) == 1

        # Re-entering parsing clears the old error banner to info, then success hides it and fills qualities
        panel.show_parsing_state(watch_url, title="Mix Video")
        assert panel._tool_banner.property("state") == "info"
        assert panel._tool_retry_btn.isHidden()

        panel.show_parsed_result(
            {
                "success": True,
                "url": watch_url,
                "strategy": "ytdlp_mux",
                "title": "Mix Video",
                "formats": [
                    {"format_id": "137", "ext": "mp4", "height": 1080, "vcodec": "avc1", "acodec": "none"},
                    {"format_id": "136", "ext": "mp4", "height": 720, "vcodec": "avc1", "acodec": "none"},
                    {"format_id": "140", "ext": "m4a", "vcodec": "none", "acodec": "mp4a.40.2", "abr": 128},
                ],
            }
        )
        QCoreApplication.processEvents()
        assert panel._is_parsing is False
        assert panel._tool_banner.isHidden()
        assert panel._format_combo.count() >= 3
    finally:
        panel.close()
        panel.deleteLater()
        QCoreApplication.processEvents()


def test_sniffer_false_positive_filtering_and_cookie_forwarding(qapp, tmp_path):
    """Verify sniffer ignores thumbnails/pixels, context exports cookies, and workspace forwards context + handles fallback_web."""
    import threading
    from PySide6.QtNetwork import QNetworkCookie

    ctx = IsolatedBrowserContext(profile_dir=tmp_path / "bp_cookies")
    captured = []
    ctx.candidate_captured.connect(lambda first, url: captured.append((first, url)))
    try:
        # 1. Sniffer ignores .mp4.jpg thumbnails and tracking ?file=foo.mp4, keeps real media
        for bogus in (
            "https://cdn.example.com/thumb/clip.mp4.jpg",
            "https://analytics.example.com/pixel?file=promo.mp4",
        ):
            info = MagicMock()
            info.requestUrl.return_value = QUrl(bogus)
            info.firstPartyUrl.return_value = QUrl("https://example.com/")
            ctx.interceptor.interceptRequest(info)
        assert captured == []

        for valid in (
            "https://cdn.example.com/video/clip.mp4?token=1",
            "https://cdn.example.com/stream?manifest=master.m3u8&v=2",
        ):
            info = MagicMock()
            info.requestUrl.return_value = QUrl(valid)
            info.firstPartyUrl.return_value = QUrl("https://example.com/watch")
            ctx.interceptor.interceptRequest(info)
        assert len(captured) == 2

        # 2. Cookie store domain matching & expiry filtering
        c_ok = QNetworkCookie(b"SESSDATA", b"bili_secret")
        c_ok.setDomain(".bilibili.com")
        c_ok.setPath("/")
        c_ok.setSecure(True)
        ctx._on_cookie_added(c_ok)
        matched = ctx.get_cookies_for_url("https://www.bilibili.com/video/BV1xx")
        assert len(matched) == 1 and matched[0]["name"] == "SESSDATA"
        assert ctx.get_cookies_for_url("http://www.bilibili.com/video/BV1xx") == []
        assert ctx.get_cookies_for_url("https://example.com/") == []
    finally:
        ctx.dispose()
        QCoreApplication.processEvents()

    # 3. Workspace manual parse, candidate click parse, cookie/referer forwarding, and fallback_web navigation
    loop = asyncio.new_event_loop()
    th = threading.Thread(target=lambda: (asyncio.set_event_loop(loop), loop.run_forever()), daemon=True)
    th.start()
    try:
        mock_service = MagicMock()
        mock_service.get_folder_tree_data.return_value = [{"id": 1, "name": "TDrive", "parent_id": None}]
        mock_service.ingest_service = MagicMock()
        mock_service.ingest_service.resolve_default_target_folder_id.return_value = 1
        seen_parse_calls = []

        async def _fake_parse_ctx(url, cookies=None, headers=None):
            seen_parse_calls.append({"url": url, "cookies": cookies, "headers": headers})
            if "fail-fallback" in url:
                return {"success": False, "url": url, "fallback_web": True, "strategy": "ytdlp_mux"}
            return {
                "success": True,
                "url": url,
                "strategy": "sniffed_hls" if ".m3u8" in url else "ytdlp_mux",
                "title": "Parsed Custom Site",
                "formats": [{"format_id": "720p", "height": 720, "ext": "mp4"}],
            }

        mock_service.parse_ingest_url = _fake_parse_ctx
        ws = WebBrowserWorkspace(mock_service, loop)
        try:
            ws._browser_ctx._on_cookie_added(c_ok)
            c_custom = QNetworkCookie(b"AUTH_TOKEN", b"custom_secret")
            c_custom.setDomain(".custom-site.example.org")
            c_custom.setPath("/")
            ws._browser_ctx._on_cookie_added(c_custom)
            ws.set_panel_expanded(True)

            # Seed a custom non-allowlisted tab and click manual parse button
            idx1 = ws.open_new_tab()
            ws._set_current_tab(idx1)
            seen_parse_calls.clear()
            rec = ws._tabs[idx1]
            rec["url"] = "https://custom-site.example.org/watch/ep1"
            rec["title"] = "Custom Video"
            ws.download_panel._parse_page_btn.click()
            import time

            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and not rec.get("parsed_meta"):
                QCoreApplication.processEvents()
                time.sleep(0.02)

            assert len(seen_parse_calls) == 1
            assert seen_parse_calls[0]["headers"]["Referer"] == "https://custom-site.example.org/watch/ep1"
            assert any(c["name"] == "AUTH_TOKEN" for c in seen_parse_calls[0]["cookies"])

            # Clicking a sniffed m3u8 stream item triggers parsing with active tab Referer
            ws._on_candidate_captured(
                "https://custom-site.example.org/watch/ep1",
                "https://cdn.example.com/live/master.m3u8",
            )
            ws.download_panel._on_list_item_clicked(ws.download_panel._items_list.item(0))
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and len(seen_parse_calls) < 2:
                QCoreApplication.processEvents()
                time.sleep(0.02)
            assert len(seen_parse_calls) == 2
            assert seen_parse_calls[1]["url"] == "https://cdn.example.com/live/master.m3u8"
            assert seen_parse_calls[1]["headers"]["Referer"] == "https://custom-site.example.org/watch/ep1"

            # fallback_web=True navigates blank tab automatically when direct omnibox parse fails
            idx2 = ws.open_new_tab()
            ws._set_current_tab(idx2)
            blank_rec = ws._tabs[idx2]
            ws._on_parse_result_ready(
                "https://www.youtube.com/watch?v=fail-fallback",
                {"success": False, "url": "https://www.youtube.com/watch?v=fail-fallback", "fallback_web": True},
            )
            assert blank_rec["url"] == "https://www.youtube.com/watch?v=fail-fallback"
        finally:
            ws.dispose()
            ws.close()
            ws.deleteLater()
            QCoreApplication.processEvents()
    finally:
        loop.call_soon_threadsafe(loop.stop)
        th.join(timeout=2)
        loop.close()


def test_layer1_response_dom_sniffing_and_layer2_mse_capture_workspace(qapp, tmp_path):
    """Verify JS Content-Type sniffer, DOM/iframe scanner, MSE capture chunking, DRM abort, and state non-persistence."""
    import threading
    from unittest.mock import AsyncMock
    from PySide6.QtCore import Qt

    loop = asyncio.new_event_loop()
    th = threading.Thread(target=lambda: (asyncio.set_event_loop(loop), loop.run_forever()), daemon=True)
    th.start()
    try:
        mock_service = MagicMock()
        mock_service.get_folder_tree_data.return_value = [{"id": 1, "name": "TDrive", "parent_id": None}]
        mock_service.ingest_service = MagicMock()
        mock_service.ingest_service.resolve_default_target_folder_id.return_value = 1
        mock_service.ingest_service.ytdlp_pipeline.resolve_temp_root.return_value = tmp_path / "ingest_temp"
        seen_parse = []

        async def _fake_parse(url, cookies=None, headers=None):
            seen_parse.append({"url": url, "cookies": cookies, "headers": headers})
            return {"success": True, "url": url, "strategy": "sniffed_hls", "title": "Token Stream", "formats": []}

        mock_service.parse_ingest_url = _fake_parse
        mock_service.enqueue_mse_mux_ingest = AsyncMock(return_value={"success": True, "task_id": "mse_t1"})

        ws = WebBrowserWorkspace(mock_service, loop)
        try:
            idx = ws.open_new_tab("about:blank")
            ws._set_current_tab(idx)
            ws.set_panel_expanded(True)
            rec = ws._tabs[idx]
            rec["url"] = "https://course.example.com/lesson/1"
            page = rec["page"]

            # 1. Verify _IsolatedWebPage.javaScriptConsoleMessage parses [TDRIVE_SNIFF] extensionless + disguised manifests
            sniff_payload = {
                "url": "https://cdn.example.com/api/stream/9988?sig=xyz",
                "kind": "hls",
                "content_type": "image/jpeg",
                "referer": "https://course.example.com/lesson/1",
                "origin": "https://course.example.com",
                "headers": {"authorization": "Bearer secret_tok"},
            }
            page.javaScriptConsoleMessage(0, "[TDRIVE_SNIFF] " + json.dumps(sniff_payload), 1, "sniff")
            QCoreApplication.processEvents()

            found = next((c for c in rec["candidates"] if c["url"] == sniff_payload["url"]), None)
            assert found is not None
            assert found["strategy"] == "sniffed_hls"
            assert found["headers"]["authorization"] == "Bearer secret_tok"

            # Verify clicking that sniffed item forwards auth & Origin headers, while browser_state.json omits secrets
            for i in range(ws.download_panel._items_list.count()):
                it = ws.download_panel._items_list.item(i)
                if it.data(Qt.ItemDataRole.UserRole) == sniff_payload["url"]:
                    ws.download_panel._on_list_item_clicked(it)
                    break
            import time

            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and not seen_parse:
                QCoreApplication.processEvents()
                time.sleep(0.02)
            assert len(seen_parse) == 1
            assert seen_parse[0]["headers"]["authorization"] == "Bearer secret_tok"
            assert seen_parse[0]["headers"]["Referer"] == "https://course.example.com/lesson/1"
            ws._save_state()
            saved_raw = ws._state_path.read_text(encoding="utf-8")
            assert "secret_tok" not in saved_raw

            # 2. Verify DOM/iframe scan populates embedded <video> and player <iframe>
            ws._apply_dom_scan_result(
                rec,
                json.dumps(
                    {
                        "media": [
                            {"url": "https://cdn.example.com/direct/raw", "kind": "video", "label": "Lesson MP4"}
                        ],
                        "iframes": [{"url": "https://player-b.example.org/embed/42", "label": "Embed Player"}],
                        "page_url": "https://course.example.com/lesson/1",
                        "origin": "https://course.example.com",
                    }
                ),
            )
            cand_urls = {c["url"] for c in rec["candidates"]}
            assert "https://cdn.example.com/direct/raw" in cand_urls
            assert "https://player-b.example.org/embed/42" in cand_urls

            # 3. Verify MSE Capture flow (chunk drain -> live stats -> non-DRM save mux)
            ws._start_mse_capture()
            assert ws.download_panel._mse_active is True
            ws._on_mse_drain_result(
                rec,
                json.dumps(
                    {
                        "drm": False,
                        "chunks": [
                            {
                                "trackId": "t_1",
                                "mime": 'video/mp4; codecs="avc1.640028"',
                                "b64": base64.b64encode(b"VIDEO123").decode(),
                            },
                            {
                                "trackId": "t_2",
                                "mime": 'audio/mp4; codecs="mp4a.40.2"',
                                "b64": base64.b64encode(b"AUDIO456").decode(),
                            },
                        ],
                    }
                ),
            )
            sess = rec["mse_session"]
            write_deadline = time.monotonic() + 2.0
            while time.monotonic() < write_deadline and sess.total_bytes < 16:
                QCoreApplication.processEvents()
                time.sleep(0.01)
            assert sess.total_bytes == 16
            assert not ws.download_panel._mse_cancel_btn.isHidden()

            # Detach viewless session path for immediate save test without pending JS callback race
            rec["page"] = None
            ws._stop_and_save_mse_capture({"save_mode": "local", "local_dir": str(tmp_path), "title": "Saved MSE"})
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and mock_service.enqueue_mse_mux_ingest.await_count < 1:
                QCoreApplication.processEvents()
                time.sleep(0.02)
            assert mock_service.enqueue_mse_mux_ingest.await_count == 1
            rec["page"] = page

            # 4. Verify DRM mid-capture immediately aborts & deletes temp directory
            ws._start_mse_capture()
            ws._on_mse_drain_result(
                rec,
                json.dumps(
                    {
                        "drm": False,
                        "chunks": [{"trackId": "t_1", "mime": "video/mp4", "b64": base64.b64encode(b"BYTES").decode()}],
                    }
                ),
            )
            drm_dir = rec["mse_session"].session_dir
            dir_deadline = time.monotonic() + 2.0
            while time.monotonic() < dir_deadline and not drm_dir.is_dir():
                QCoreApplication.processEvents()
                time.sleep(0.01)
            assert drm_dir.is_dir()
            ws._on_tab_drm_detected(rec, "com.widevine.alpha")
            assert rec.get("mse_session") is None
            clean_deadline = time.monotonic() + 2.0
            while time.monotonic() < clean_deadline and drm_dir.exists():
                QCoreApplication.processEvents()
                time.sleep(0.01)
            assert not drm_dir.exists()
            assert ws.download_panel._mse_active is False
        finally:
            ws.dispose()
            ws.close()
            ws.deleteLater()
            QCoreApplication.processEvents()
    finally:
        loop.call_soon_threadsafe(loop.stop)
        th.join(timeout=2)
        loop.close()


def test_multitab_sniffing_attribution_and_batch_guard():
    import asyncio
    from PySide6.QtCore import QCoreApplication
    from core_app.presentation.native_ui.workspace.web_browser_workspace import WebBrowserWorkspace

    loop = asyncio.new_event_loop()
    try:
        ws = WebBrowserWorkspace(None, loop)
        try:
            idx_a = ws.open_new_tab("https://alpha.example/watch", switch_to=True)
            idx_b = ws.open_new_tab("https://beta.example/page", switch_to=True)
            ws._tabs[idx_a]["url"] = "https://alpha.example/watch"
            ws._tabs[idx_b]["url"] = "https://beta.example/page"
            ws._tabs[idx_a]["candidates"] = []
            ws._tabs[idx_b]["candidates"] = []

            # Background tab A stream must be attributed to tab A, not active tab B
            ws._on_candidate_captured("https://alpha.example/watch", "https://cdn.alpha.example/a.m3u8")
            assert len(ws._tabs[idx_a]["candidates"]) == 1
            assert ws._tabs[idx_a]["candidates"][0]["url"] == "https://cdn.alpha.example/a.m3u8"
            assert ws._tabs[idx_b]["candidates"] == []

            # Active batch queue must not be wiped when new sniffed candidates arrive
            ws.set_panel_expanded(True)
            ws.download_panel.show_batch_urls(["https://example.com/1.mp4", "https://example.com/2.mp4"])
            ws._on_candidate_captured("https://beta.example/page", "https://cdn.beta.example/b.mp4")
            assert ws.download_panel._batch_urls == ["https://example.com/1.mp4", "https://example.com/2.mp4"]
            assert ws.download_panel._items_list.count() == 2
        finally:
            ws.dispose()
            ws.deleteLater()
            QCoreApplication.processEvents()
    finally:
        loop.close()


def test_ingest_submit_surfaces_duplicate_and_error_feedback():
    import asyncio
    import threading
    import time
    from unittest.mock import AsyncMock, MagicMock
    from PySide6.QtCore import QCoreApplication
    from core_app.core.errors import ErrorCode
    from core_app.presentation.native_ui.workspace.web_browser_workspace import WebBrowserWorkspace

    loop = asyncio.new_event_loop()
    th = threading.Thread(target=loop.run_forever, daemon=True)
    th.start()
    try:
        mock_svc = MagicMock()
        mock_svc._settings_manager = None
        mock_svc.enqueue_web_ingest = AsyncMock(
            return_value={
                "success": False,
                "error_code": ErrorCode.ITEM_ALREADY_EXISTS,
                "duplicate": {"file_name": "existing_video.mp4"},
            }
        )
        ws = WebBrowserWorkspace(mock_svc, loop)
        try:
            ws.set_panel_expanded(True)
            ws._on_ingest_submitted({"url": "https://example.com/video.mp4", "save_mode": "cloud"})
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and ws.download_panel._dup_file_name != "existing_video.mp4":
                QCoreApplication.processEvents()
                time.sleep(0.01)
            assert ws.download_panel._dup_file_name == "existing_video.mp4"
            assert not ws.download_panel._dup_banner.isHidden()

            mock_svc.enqueue_web_ingest = AsyncMock(
                return_value={"success": False, "error_code": ErrorCode.TASK_FAILED, "detail": "boom"}
            )
            ws._on_ingest_submitted({"url": "https://example.com/fail.mp4", "save_mode": "cloud"})
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and "boom" not in ws.download_panel._tool_banner_lbl.text():
                QCoreApplication.processEvents()
                time.sleep(0.01)
            assert not ws.download_panel._tool_banner.isHidden()
            assert ErrorCode.TASK_FAILED in ws.download_panel._tool_banner_lbl.text()

            # Verify MSE signal marshaling updates panel cleanly
            ws._mse_state_changed.emit(True, 1024, 512, 1536, "")
            QCoreApplication.processEvents()
            assert ws.download_panel._mse_active is True
            assert ws.download_panel._mse_total_bytes == 1536
        finally:
            ws.dispose()
            ws.deleteLater()
            QCoreApplication.processEvents()
    finally:
        loop.call_soon_threadsafe(loop.stop)
        th.join(timeout=2)
        loop.close()


def test_workspace_fullscreen_toggle_and_page_attribute(qapp):
    import asyncio
    from PySide6.QtCore import QCoreApplication
    from PySide6.QtWebEngineCore import QWebEngineSettings
    from core_app.presentation.native_ui.workspace.web_browser_workspace import WebBrowserWorkspace

    loop = asyncio.new_event_loop()
    try:
        ws = WebBrowserWorkspace(None, loop)
        try:
            idx = ws.open_new_tab("https://example.com/video", switch_to=True)
            page = ws._tabs[idx]["page"]
            assert page.settings().testAttribute(QWebEngineSettings.WebAttribute.FullScreenSupportEnabled) is True
            ua = ws._browser_ctx.get_user_agent()
            assert "Chrome/" in ua
            assert "QtWebEngine/" not in ua
            assert (
                ws._browser_ctx.profile.settings().testAttribute(
                    QWebEngineSettings.WebAttribute.FullScreenSupportEnabled
                )
                is True
            )

            ws.set_panel_expanded(True)
            events = []
            ws.fullscreen_toggled.connect(events.append)

            ws._set_web_fullscreen(True)
            assert events == [True]
            assert ws.nav_rail.isHidden() is True
            assert ws._tab_row.isHidden() is True
            assert ws._nav_row.isHidden() is True
            assert ws.download_panel.isHidden() is True

            ws._set_web_fullscreen(False)
            assert events == [True, False]
            assert ws.nav_rail.isHidden() is False
            assert ws._tab_row.isHidden() is False
            assert ws._nav_row.isHidden() is False
            assert ws.download_panel.isHidden() is False
        finally:
            ws.dispose()
            ws.deleteLater()
            QCoreApplication.processEvents()
    finally:
        loop.close()


def test_download_dialog_fixed_layout_size_preview_and_ranking(qapp):
    import asyncio
    from PySide6.QtCore import QCoreApplication
    from PySide6.QtWidgets import QDialog
    from core_app.presentation.native_ui.workspace.download_panel_formats import rank_and_recommend_candidates
    from core_app.presentation.native_ui.workspace.format_catalog import build_format_options
    from core_app.presentation.native_ui.workspace.web_browser_workspace import WebBrowserWorkspace

    # 1. Ranking promotes largest non-DRM main stream, demotes tiny files and DRM
    ranked = rank_and_recommend_candidates(
        [
            {
                "url": "https://a.example/tiny.mp4",
                "label": "ad.mp4",
                "strategy": "memory_stream",
                "size_bytes": 120_000,
            },
            {
                "url": "https://a.example/drm.mpd",
                "label": "drm.mpd",
                "strategy": "sniffed_hls",
                "size_bytes": 900_000_000,
                "is_drm": True,
            },
            {"url": "https://a.example/page", "label": "Video Page", "strategy": "ytdlp_mux", "is_page": True},
            {
                "url": "https://a.example/main.mp4",
                "label": "main.mp4",
                "strategy": "memory_stream",
                "size_bytes": 80_000_000,
            },
            {
                "url": "https://a.example/sub.mp4",
                "label": "sub.mp4",
                "strategy": "memory_stream",
                "size_bytes": 15_000_000,
            },
        ]
    )
    assert ranked[0]["url"] == "https://a.example/main.mp4"
    assert ranked[0]["recommended"] is True
    assert sum(1 for c in ranked if c.get("recommended")) == 1
    assert ranked[-1]["is_drm"] is True

    # 2. Format options estimate size from tbr * duration when filesize is missing
    opts = build_format_options(
        [{"format_id": "22", "ext": "mp4", "height": 720, "vcodec": "avc1", "acodec": "mp4a", "tbr": 2000.0}],
        track_mode="av",
        duration=120.0,
    )
    assert opts[0]["estimated_bytes"] == int(2000.0 * 1000.0 / 8.0 * 120.0)
    assert "MB" in opts[0]["label"]

    # 3. DownloadPanelWidget is a standalone modeless QDialog and never stretches when candidates grow
    loop = asyncio.new_event_loop()
    try:
        ws = WebBrowserWorkspace(None, loop)
        try:
            assert not hasattr(ws, "_splitter")
            assert isinstance(ws.download_panel, QDialog)
            assert ws.download_panel.isModal() is False

            ws.download_panel.reset_source()
            ws.set_panel_expanded(True)
            QCoreApplication.processEvents()
            size_0 = ws.download_panel.size()
            assert ws.download_panel._list_stack.currentIndex() == 0

            ws.download_panel.reset_source()
            ws.download_panel.show_sniffed_candidates(
                [
                    {
                        "url": f"https://cdn.example/v{i}.mp4",
                        "label": f"Video {i}",
                        "strategy": "memory_stream",
                        "size_bytes": (i + 1) * 1_000_000,
                    }
                    for i in range(10)
                ]
            )
            QCoreApplication.processEvents()
            assert ws.download_panel._list_stack.currentIndex() == 1
            assert ws.download_panel._items_list.count() == 10
            assert ws.download_panel.size() == size_0
            # Top recommended item is auto-selected; manual selection is preserved across re-ranking
            assert ws.download_panel._current_url == "https://cdn.example/v9.mp4"
            ws.download_panel._on_list_item_clicked(ws.download_panel._items_list.item(3))
            chosen = ws.download_panel._current_url
            ws.download_panel.show_sniffed_candidates(
                [
                    {
                        "url": "https://cdn.example/huge.mp4",
                        "label": "Huge",
                        "strategy": "memory_stream",
                        "size_bytes": 500_000_000,
                    },
                    {"url": chosen, "label": "Chosen", "strategy": "memory_stream", "size_bytes": 2_000_000},
                ]
            )
            assert ws.download_panel._current_url == chosen

            # Size preview updates on format / time range changes
            ws.download_panel.show_parsed_result(
                {
                    "success": True,
                    "url": "https://example.com/watch?v=1",
                    "title": "Demo",
                    "strategy": "ytdlp_mux",
                    "duration": 100.0,
                    "formats": [
                        {
                            "format_id": "137",
                            "ext": "mp4",
                            "height": 1080,
                            "vcodec": "avc1",
                            "acodec": "none",
                            "filesize": 100_000_000,
                        },
                        {"format_id": "140", "ext": "m4a", "vcodec": "none", "acodec": "mp4a", "filesize": 10_000_000},
                    ],
                }
            )
            QCoreApplication.processEvents()
            assert not ws.download_panel._size_preview_badge.isHidden()
            full_text = ws.download_panel._size_preview_badge.text()
            ws.download_panel._time_start_input.setText("00:00")
            ws.download_panel._time_end_input.setText("00:50")
            QCoreApplication.processEvents()
            clipped_text = ws.download_panel._size_preview_badge.text()
            assert clipped_text != full_text
        finally:
            ws.dispose()
            ws.deleteLater()
            QCoreApplication.processEvents()
    finally:
        loop.close()


def test_default_filename_prefers_webpage_title(qapp):
    import asyncio
    from PySide6.QtCore import QCoreApplication
    from core_app.presentation.native_ui.workspace.download_panel_formats import (
        is_meaningful_title,
        resolve_default_filename,
    )
    from core_app.presentation.native_ui.workspace.web_browser_workspace import WebBrowserWorkspace

    assert is_meaningful_title("master.m3u8") is False
    assert is_meaningful_title("[HLS] index.m3u8") is False
    assert is_meaningful_title("https://cdn.example/video.mp4") is False
    assert is_meaningful_title("我的紀錄片 EP01") is True
    assert resolve_default_filename("我的紀錄片 EP01: 測試?", "[HLS] master.m3u8") == "我的紀錄片 EP01_ 測試_"
    assert resolve_default_filename("", "[HLS] episode_03.m3u8") == "episode_03"

    loop = asyncio.new_event_loop()
    try:
        ws = WebBrowserWorkspace(None, loop)
        try:
            idx = ws.open_new_tab("https://example.com/article", switch_to=True)
            rec = ws._tabs[idx]
            rec["title"] = "精彩紀錄片 EP01"
            ws.download_panel.reset_source()
            ws.set_panel_expanded(True)

            # Sniffed HLS stream should keep its descriptive list label while defaulting filename to page title
            ws.download_panel.show_sniffed_candidates(
                [
                    {
                        "url": "https://cdn.example/hls/master.m3u8",
                        "label": "[HLS] master.m3u8",
                        "strategy": "sniffed_hls",
                        "size_bytes": 50_000_000,
                    }
                ],
                page_title=ws._get_tab_page_title(rec),
            )
            assert ws.download_panel._filename_input.text() == "精彩紀錄片 EP01"
            assert ws.download_panel._items_list.item(0).text() == "[HLS] master.m3u8"

            # Generic yt-dlp title ("master") should fall back to webpage title
            ws.download_panel.show_parsed_result(
                {
                    "success": True,
                    "url": "https://cdn.example/hls/master.m3u8",
                    "title": "master",
                    "strategy": "sniffed_hls",
                }
            )
            assert ws.download_panel._filename_input.text() == "精彩紀錄片 EP01"

            # Manual user edits must not be overwritten by later title updates
            ws.download_panel._filename_input.setText("手動命名")
            ws.download_panel._filename_input.textEdited.emit("手動命名")
            ws.download_panel.set_page_title("另一個網頁標題")
            assert ws.download_panel._filename_input.text() == "手動命名"
        finally:
            ws.dispose()
            ws.deleteLater()
            QCoreApplication.processEvents()
    finally:
        loop.close()


def test_clear_session_button_requires_confirmation_and_panel_button_dedup(qapp, monkeypatch):
    import asyncio
    from unittest.mock import MagicMock
    from PySide6.QtCore import QCoreApplication
    from PySide6.QtWidgets import QMessageBox
    from core_app.presentation.native_ui.workspace.web_browser_workspace import WebBrowserWorkspace

    loop = asyncio.new_event_loop()
    try:
        ws = WebBrowserWorkspace(None, loop)
        try:
            # Duplicate panel toggle button removed; sniff badge toggles dialog
            assert not hasattr(ws, "_toggle_panel_btn")
            ws._sniff_badge_btn.click()
            assert ws.download_panel.isVisible() is True
            ws._sniff_badge_btn.click()
            assert ws.download_panel.isVisible() is False

            # Clear Session prompts confirmation; Cancel keeps session, Yes clears it
            ws._browser_ctx.clear_browser_session = MagicMock()
            monkeypatch.setattr(QMessageBox, "question", lambda *_a, **_kw: QMessageBox.StandardButton.Cancel)
            ws._clear_session_btn.click()
            ws._browser_ctx.clear_browser_session.assert_not_called()

            monkeypatch.setattr(QMessageBox, "question", lambda *_a, **_kw: QMessageBox.StandardButton.Yes)
            ws._clear_session_btn.click()
            ws._browser_ctx.clear_browser_session.assert_called_once()
        finally:
            ws.dispose()
            ws.deleteLater()
            QCoreApplication.processEvents()
    finally:
        loop.close()
