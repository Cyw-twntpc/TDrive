"""Unit tests for gui_utils, LoginWindow, and SplashScreen native UI components."""

"""
Exhaustive unit tests for TDrive presentation layer:
- web_bridge/ (api_bridge.py, app_service.py)
- native_ui/ (gui_utils.py)
"""

import asyncio
from unittest.mock import MagicMock, patch
from PySide6.QtWidgets import QFileDialog

from core_app.presentation.native_ui import gui_utils


class TestGuiUtils:
    def test_reveal_in_explorer_non_existent_path(self):
        result = gui_utils.reveal_in_explorer("/invalid/non_existent_path_xyz")
        assert result is False

    def test_reveal_in_explorer_existing_path(self, tmp_path):
        sample_file = tmp_path / "test.txt"
        sample_file.write_text("dummy")

        with (
            patch("ctypes.windll.shell32.SHOpenFolderAndSelectItems", return_value=0),
            patch("ctypes.windll.ole32.CoInitialize", return_value=None),
            patch("ctypes.windll.ole32.CoUninitialize", return_value=None),
        ):
            res = gui_utils.reveal_in_explorer(str(sample_file))
            assert res is True

    def test_core_select_files(self):
        with (
            patch.object(QFileDialog, "getOpenFileName", return_value=("/tmp/file.txt", "All Files (*)")),
            patch.object(
                QFileDialog, "getOpenFileNames", return_value=(["/tmp/f1.txt", "/tmp/f2.txt"], "All Files (*)")
            ),
        ):
            single = gui_utils.core_select_files(multiple=False)
            assert single == ["/tmp/file.txt"]

            multiple = gui_utils.core_select_files(multiple=True)
            assert multiple == ["/tmp/f1.txt", "/tmp/f2.txt"]

    def test_core_select_directory(self):
        with patch.object(QFileDialog, "getExistingDirectory", return_value="/tmp/selected_dir"):
            dir_path = gui_utils.core_select_directory()
            assert dir_path == "/tmp/selected_dir"


class TestNativeLoginAndSplash:
    def test_login_window_localized_title_and_safe_prefill_escaping(self, qapp):
        from core_app.core.settings_manager import SettingsManager
        from core_app.presentation.native_ui.windows.login_window import LoginWindow

        sm = SettingsManager()
        win = None
        try:
            sm.set("language", "en-US")
            mock_service = MagicMock()
            mock_service._transfer_service = MagicMock()
            win = LoginWindow(mock_service, asyncio.new_event_loop(), api_id="12345", api_hash="ab'c\\d\";alert(1)")
            assert win.windowTitle() == "TDrive - Login"

            with patch.object(win.web_view.page(), "runJavaScript") as mock_run_js:
                win.on_load_finished(True)
                mock_run_js.assert_called_once()
                js_stmt = mock_run_js.call_args[0][0]
                assert js_stmt == ('window.prefill_api_credentials("12345", "ab\'c\\\\d\\";alert(1)");')
        finally:
            if win is not None:
                loop_to_close = getattr(win, "_loop", None)
                win._is_ready_to_close = True
                win.close()
                if loop_to_close and not loop_to_close.is_closed():
                    loop_to_close.close()
            sm.restore_defaults()

    def test_splash_screen_uses_cool_porcelain_light_palette(self, qapp):
        from PySide6.QtGui import QPixmap
        from PySide6.QtCore import Qt
        from core_app.presentation.native_ui.windows.splash_screen import SplashScreen

        splash = SplashScreen()
        try:
            assert SplashScreen.PALETTE["card_top"] == "#EBF0F7"
            assert SplashScreen.PALETTE["card_bottom"] == "#D5DFEC"
            assert SplashScreen.PALETTE["accent"] == "#1D4ED8"

            splash.opacity_effect.setOpacity(1.0)
            pixmap = QPixmap(splash.size())
            pixmap.fill(Qt.GlobalColor.transparent)
            splash.render(pixmap)
            pixel = pixmap.toImage().pixelColor(40, 40)
            assert 200 <= pixel.red() <= 242
            assert 210 <= pixel.green() <= 246
            assert 220 <= pixel.blue() <= 252
        finally:
            splash.close()

    def test_login_css_uses_cool_porcelain_light_theme(self):
        from pathlib import Path

        css_text = Path("web/css/login.css").read_text(encoding="utf-8")
        assert "#EBF0F7" in css_text
        assert "#D5DFEC" in css_text
        assert "var(--text-primary)" in css_text
        assert "var(--accent-hover)" in css_text
        assert "#0F172A" not in css_text
        assert "#131C31" not in css_text
        assert "#0B1120" not in css_text
