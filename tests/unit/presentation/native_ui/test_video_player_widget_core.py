"""Unit tests for VideoPlayerWidget controls, speed menu, fullscreen, and overlays."""

"""
Exhaustive unit tests for TDrive presentation layer:
- web_bridge/ (api_bridge.py, app_service.py)
- native_ui/ (gui_utils.py)
"""

import asyncio
import pytest
from unittest.mock import MagicMock, patch

from core_app.core.errors import ErrorCode


class TestVideoPlayerWidget:
    def test_seek_relative_uses_milliseconds_not_ratio(self):
        """Regression test: seek_relative must call player.set_time(ms) rather than set_position(ms)."""
        from core_app.presentation.native_ui.widgets.video_player_widget import VideoPlayerWidget

        widget = VideoPlayerWidget.__new__(VideoPlayerWidget)
        widget.player = MagicMock()
        widget.player.get_time.return_value = 10000
        widget.player.get_length.return_value = 60000
        widget.position_slider = MagicMock()
        widget.position_slider.maximum.return_value = 1000
        widget.time_label = MagicMock()
        widget.show_controls = MagicMock()
        widget.set_position = MagicMock()
        widget.is_seeking = False
        widget.stuck_ticks = 0
        widget.seek_wait_ticks = 0

        widget.seek_relative(5000)
        widget.player.set_time.assert_called_once_with(15000)
        widget.set_position.assert_not_called()
        widget.position_slider.setValue.assert_called_once_with(250)

        # Verify clamping to [0, length]
        widget.player.set_time.reset_mock()
        widget.player.get_time.return_value = 2000
        widget.seek_relative(-5000)
        widget.player.set_time.assert_called_once_with(0)

        widget.player.set_time.reset_mock()
        widget.player.get_time.return_value = 58000
        widget.seek_relative(5000)
        widget.player.set_time.assert_called_once_with(60000)

    def test_loading_overlay_and_splash_screen_use_localized_text(self, qapp):
        from PySide6.QtWidgets import QWidget
        from core_app.core.settings_manager import SettingsManager
        from core_app.presentation.native_ui.widgets.video_player_widget import LoadingOverlay
        from core_app.presentation.native_ui.windows.splash_screen import SplashScreen

        sm = SettingsManager()
        host = QWidget()
        splash = None
        try:
            sm.set("language", "en-US")
            overlay = LoadingOverlay(host)
            assert overlay.label.text() == "Loading..."
            splash = SplashScreen()
            assert splash._status_text == "Initializing..."
        finally:
            if splash is not None:
                splash.close()
            host.close()
            sm.restore_defaults()

    def test_video_player_ended_error_replay_and_shortcuts(self, qapp):
        """Verify Ended/Error states stop spinner, enable replay, and Esc/M/Up/Down shortcuts work."""
        from types import SimpleNamespace
        from PySide6.QtCore import Qt, QEvent
        from PySide6.QtGui import QKeyEvent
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
        fake_instance.media_new.return_value = MagicMock()

        VideoPlayerWidget._saved_volume = 100
        VideoPlayerWidget._saved_muted = False

        with (
            patch(
                "core_app.presentation.native_ui.widgets.video_player_widget._load_vlc_module", return_value=fake_vlc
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
            widget = VideoPlayerWidget(
                "http://127.0.0.1:9999/stream/1?token=t", "A_Very_Long_Video_Filename_For_Layout_Test.mkv"
            )
            try:
                # 1. Ended state stops loading overlay, resets is_playing, and updates slider/clock
                widget.loading_overlay.show()
                fake_player.get_state.return_value = fake_vlc.State.Ended
                widget.update_ui()
                assert widget.is_playing is False
                assert widget._has_ended is True
                assert widget.loading_overlay.isHidden() is True
                assert widget.play_button.icon_kind() == widget.play_icon
                assert widget.position_slider.value() == widget.position_slider.maximum()

                # Replay from Ended calls stop() before play()
                fake_player.stop.reset_mock()
                fake_player.play.reset_mock()
                widget.toggle_play()
                fake_player.stop.assert_called_once()
                fake_player.play.assert_called_once()
                assert widget.is_playing is True
                assert widget._has_ended is False

                # 2. Error state hides spinner and reveals localized error_label
                fake_player.get_state.return_value = fake_vlc.State.Error
                widget.update_ui()
                assert widget.is_playing is False
                assert widget._has_error is True
                assert widget.loading_overlay.isHidden() is True
                assert widget.error_label.isHidden() is False

                # 3. Hover-aware hide_controls keeps controls visible when pointer is over bottom_bar
                with patch.object(widget, "_is_cursor_over_controls", return_value=True):
                    widget.is_playing = True
                    widget.top_bar.show()
                    widget.bottom_bar.show()
                    widget.hide_controls()
                    assert widget.bottom_bar.isHidden() is False

                # 4. Slider drag debounces seek until sliderReleased
                widget.set_position = MagicMock()
                widget.handle_time_drag(420)
                widget.set_position.assert_not_called()
                widget._commit_pending_seek()
                widget.set_position.assert_called_once_with(420)

                # 5. Keyboard shortcuts: M toggles mute, Up/Down adjusts volume, Esc closes once
                with (
                    patch.object(widget, "isVisible", return_value=True),
                    patch.object(widget, "window", return_value=MagicMock(isActiveWindow=lambda: True)),
                ):
                    ev_m = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_M, Qt.KeyboardModifier.NoModifier)
                    assert widget.eventFilter(widget, ev_m) is True
                    assert widget.is_muted is True

                    ev_up = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Up, Qt.KeyboardModifier.NoModifier)
                    assert widget.eventFilter(widget, ev_up) is True
                    assert widget.is_muted is False
                    assert widget._target_volume == 5

                    ev_esc = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier)
                    emitted = []
                    widget.closed.connect(lambda: emitted.append(True))
                    assert widget.eventFilter(widget, ev_esc) is True
                    widget.close_player()  # Second call must be a no-op
                    assert emitted == [True]
            finally:
                VideoPlayerWidget._saved_volume = 100
                VideoPlayerWidget._saved_muted = False
                widget.close_player()
                widget.deleteLater()

    @pytest.mark.asyncio
    async def test_play_video_rejects_missing_or_empty_file_and_stop_video_stream(self, qapp, web_bridge):
        """TDriveService.play_video returns PATH_NOT_FOUND for missing/zero-byte files and stop_video_stream cancels tasks."""
        service = web_bridge.service
        with patch.object(service.vendor_manager, "is_installed", return_value=True):
            res_missing = await service.play_video(999999)
            assert res_missing == {"success": False, "error_code": ErrorCode.PATH_NOT_FOUND}

            # Zero-byte active file must also be rejected cleanly
            root_id = service.get_folder_tree_data()[0]["id"]
            _, zero_map_id = service.file_repo.add_file(root_id, "empty.mp4", 1.0, file_hash="hz", size=0)
            res_zero = await service.play_video(zero_map_id)
            assert res_zero == {"success": False, "error_code": ErrorCode.PATH_NOT_FOUND}

        # Verify stop_video_stream cancels prewarm task and buffer readaheads
        prewarm_task = asyncio.create_task(asyncio.sleep(60))
        service._video_prewarm_task = prewarm_task
        service._active_video_content_id = 77
        with patch.object(service.buffer, "cancel_readaheads") as mock_cancel_ra:
            service.stop_video_stream()
        await asyncio.sleep(0)
        assert prewarm_task.cancelled() or prewarm_task.done()
        mock_cancel_ra.assert_called_once_with(77)
        assert service._active_video_content_id is None


class TestVideoPlayerSpeedFullscreenAndIcons:
    @staticmethod
    def _fake_vlc():
        from types import SimpleNamespace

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
        fake_instance.media_new.return_value = MagicMock()
        return fake_vlc, fake_player, fake_instance

    def test_set_playback_rate_validation_and_label_updates(self):
        from core_app.presentation.native_ui.widgets.video_player_widget import (
            PLAYBACK_SPEED_PRESETS,
            VideoPlayerWidget,
        )

        assert PLAYBACK_SPEED_PRESETS == (0.5, 0.75, 1.0, 1.25, 1.5, 2.0)
        assert VideoPlayerWidget._format_speed_label(1.0) == "1.0x"
        assert VideoPlayerWidget._format_speed_label(2.0) == "2.0x"
        assert VideoPlayerWidget._format_speed_label(0.5) == "0.5x"
        assert VideoPlayerWidget._format_speed_label(0.75) == "0.75x"
        assert VideoPlayerWidget._format_speed_label(1.25) == "1.25x"

        widget = VideoPlayerWidget.__new__(VideoPlayerWidget)
        widget.player = MagicMock()
        widget.speed_button = MagicMock()
        widget._playback_rate = 1.0

        widget.set_playback_rate(1.5)
        widget.player.set_rate.assert_called_once_with(1.5)
        widget.speed_button.setText.assert_called_once_with("1.5x")
        assert widget._playback_rate == 1.5

        # Invalid, zero, and negative rates are ignored without touching libVLC or label.
        widget.player.set_rate.reset_mock()
        widget.speed_button.setText.reset_mock()
        for bad_rate in (0, -1, -0.25, "not-a-number", None):
            widget.set_playback_rate(bad_rate)
        widget.player.set_rate.assert_not_called()
        widget.speed_button.setText.assert_not_called()
        assert widget._playback_rate == 1.5

        # libVLC set_rate failures are logged and swallowed while the label still updates.
        widget.player.set_rate = MagicMock(side_effect=RuntimeError("rate unsupported"))
        widget.set_playback_rate(0.75)
        assert widget._playback_rate == 0.75
        widget.speed_button.setText.assert_called_with("0.75x")

        # Attribute guards allow lightweight shells without player/button widgets.
        bare = VideoPlayerWidget.__new__(VideoPlayerWidget)
        bare._playback_rate = 1.0
        bare.set_playback_rate(0.5)
        assert bare._playback_rate == 0.5

    def test_speed_menu_presets_and_closed_guard(self, qapp):
        from PySide6.QtWidgets import QMenu
        from core_app.presentation.native_ui.widgets.video_player_widget import VideoPlayerWidget

        seen_menus = []

        class _RecordingMenu(QMenu):
            def exec(self, *args, **kwargs):
                seen_menus.append(
                    {
                        "menu": self,
                        "actions": list(self.actions()),
                        "args": args,
                        "kwargs": kwargs,
                        "menu_open_flag": widget._track_menu_open,
                    }
                )
                return None

        fake_vlc, fake_player, fake_instance = self._fake_vlc()
        VideoPlayerWidget._saved_volume = 100
        VideoPlayerWidget._saved_muted = False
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
                widget = VideoPlayerWidget("http://127.0.0.1:9999/stream/1?token=t", "demo.mp4", auto_start=False)
                assert widget.speed_button.text() == "1.0x"
                assert widget.play_button.icon_kind() == widget.play_icon == "play"
                assert widget.volume_button.icon_kind() == "volume"

                with patch(
                    "core_app.presentation.native_ui.widgets.video_player_widget.QMenu",
                    _RecordingMenu,
                ):
                    widget._show_speed_menu()

                assert len(seen_menus) == 1
                entry = seen_menus[0]
                actions = entry["actions"]
                assert [a.text() for a in actions] == ["0.5x", "0.75x", "1.0x", "1.25x", "1.5x", "2.0x"]
                assert all(a.isCheckable() for a in actions)
                assert [a.isChecked() for a in actions] == [False, False, True, False, False, False]
                assert entry["menu_open_flag"] is True
                assert len(entry["args"]) == 1
                assert entry["args"][0] == widget.speed_button.mapToGlobal(widget.speed_button.rect().topLeft())
                assert widget._track_menu_open is False

                # Triggering 1.5x preset applies playback rate and refreshes label.
                actions[4].trigger()
                assert widget._playback_rate == 1.5
                fake_player.set_rate.assert_called_with(1.5)
                assert widget.speed_button.text() == "1.5x"

                # Open track menus keep hide_controls from fading the floating bars.
                widget._track_menu_open = True
                widget.is_playing = True
                widget._fade_bar = MagicMock()
                widget._is_cursor_over_controls = MagicMock(return_value=False)
                widget.hide_controls()
                widget._fade_bar.assert_not_called()
                widget._track_menu_open = False
                widget.hide_controls()
                assert widget._fade_bar.call_count == 2

                # Closed widgets ignore speed menu requests entirely.
                closed_widget = VideoPlayerWidget.__new__(VideoPlayerWidget)
                closed_widget._is_closed = True
                with patch(
                    "core_app.presentation.native_ui.widgets.video_player_widget.QMenu",
                    MagicMock(),
                ) as mock_menu_cls:
                    closed_widget._show_speed_menu()
                mock_menu_cls.assert_not_called()
        finally:
            VideoPlayerWidget._saved_volume = 100
            VideoPlayerWidget._saved_muted = False
            if widget is not None:
                widget.close_player()
                widget.deleteLater()

    def test_fullscreen_toggle_icons_and_keyboard_shortcuts(self, qapp):
        from PySide6.QtCore import Qt, QEvent
        from PySide6.QtGui import QKeyEvent
        from core_app.core.settings_manager import get_localized_text
        from core_app.presentation.native_ui.widgets.video_player_widget import VideoPlayerWidget

        fake_vlc, _fake_player, fake_instance = self._fake_vlc()
        VideoPlayerWidget._saved_volume = 100
        VideoPlayerWidget._saved_muted = False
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
                widget = VideoPlayerWidget("http://127.0.0.1:9999/stream/1?token=t", "demo.mp4", auto_start=False)
                toggled = []
                closed = []
                widget.fullscreen_toggled.connect(toggled.append)
                widget.closed.connect(lambda: closed.append(True))

                assert widget._is_fullscreen is False
                assert widget.fullscreen_button.icon_kind() == "fullscreen"
                assert widget.fullscreen_button.toolTip() == get_localized_text("native.video_fullscreen", "Fullscreen")

                # First toggle enters fullscreen and emits state change.
                widget.toggle_fullscreen()
                assert widget._is_fullscreen is True
                assert toggled == [True]
                assert widget.fullscreen_button.icon_kind() == "fullscreen_exit"
                assert widget.fullscreen_button.toolTip() == get_localized_text(
                    "native.video_exit_fullscreen", "Exit Fullscreen"
                )

                # Host-driven state sync updates icon without emitting a duplicate signal.
                widget.set_fullscreen_state(False)
                assert widget._is_fullscreen is False
                assert widget.fullscreen_button.icon_kind() == "fullscreen"
                assert toggled == [True]
                widget.set_fullscreen_state(True)
                assert widget._is_fullscreen is True
                assert toggled == [True]

                # Fullscreen toggle works through F key and double-click on the surface.
                with (
                    patch.object(widget, "isVisible", return_value=True),
                    patch.object(widget, "window", return_value=MagicMock(isActiveWindow=lambda: True)),
                ):
                    widget.set_fullscreen_state(False)
                    ev_f = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_F, Qt.KeyboardModifier.NoModifier)
                    assert widget.eventFilter(widget, ev_f) is True
                    assert widget._is_fullscreen is True
                    assert toggled == [True, True]

                    ev_esc_fs = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier)
                    assert widget.eventFilter(widget, ev_esc_fs) is True
                    assert widget._is_fullscreen is False
                    assert toggled == [True, True, False]
                    assert closed == []
                    assert widget._is_closed is False

                    # Hidden widgets ignore keyboard shortcuts.
                    with (
                        patch.object(widget, "isVisible", return_value=False),
                        patch.object(widget, "window", return_value=MagicMock(isActiveWindow=lambda: True)),
                    ):
                        assert widget.eventFilter(widget, ev_f) is False
                    assert widget._is_fullscreen is False

                    # Inactive windows ignore keyboard shortcuts.
                    with (
                        patch.object(widget, "isVisible", return_value=True),
                        patch.object(widget, "window", return_value=MagicMock(isActiveWindow=lambda: False)),
                    ):
                        assert widget.eventFilter(widget, ev_f) is False
                    assert widget._is_fullscreen is False
                    assert toggled == [True, True, False]

                    # Escape outside fullscreen closes the player instead.
                    ev_esc_close = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier)
                    assert widget.eventFilter(widget, ev_esc_close) is True
                    assert closed == [True]
                    assert widget._is_closed is True

                # Closed widget ignores toggle requests.
                toggled_at_close = list(toggled)
                widget.toggle_fullscreen()
                assert toggled == toggled_at_close
        finally:
            VideoPlayerWidget._saved_volume = 100
            VideoPlayerWidget._saved_muted = False
            if widget is not None:
                widget.close_player()
                widget.deleteLater()

    def test_controls_use_translucent_tool_overlays_and_window_opacity_fades(self, qapp):
        from PySide6.QtCore import Qt
        from core_app.presentation.native_ui.widgets.video_player_widget import VideoPlayerWidget

        fake_vlc, _fake_player, fake_instance = self._fake_vlc()
        VideoPlayerWidget._saved_volume = 100
        VideoPlayerWidget._saved_muted = False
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
                widget = VideoPlayerWidget("http://127.0.0.1:9999/stream/1?token=t", "demo.mp4", auto_start=False)

            tool_flags = Qt.WindowType.FramelessWindowHint | Qt.WindowType.Tool
            for overlay in (widget.top_bar, widget.bottom_bar, widget.time_preview_label):
                flags = overlay.windowFlags()
                assert (flags & tool_flags) == tool_flags
                assert overlay.isWindow()
                assert overlay.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground) is True
                assert overlay.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating) is True
            assert widget.time_preview_label.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents) is True

            for child in (widget.bottom_capsule, widget.position_slider, widget.volume_slider):
                assert child.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground) is False

            for attr in ("top_bar", "bottom_bar"):
                bar = getattr(widget, attr)
                assert bar.graphicsEffect() is None
                effect, anim = widget._bar_animations[attr]
                assert effect is None
                assert bytes(anim.propertyName()) == b"windowOpacity"
                assert anim.targetObject() is bar

            # Hidden host must not spawn orphan visible Tool overlays on show_controls().
            widget.show_controls()
            assert widget.top_bar.isHidden() is True
            assert widget.bottom_bar.isHidden() is True
            assert widget._controls_visible is True
        finally:
            VideoPlayerWidget._saved_volume = 100
            VideoPlayerWidget._saved_muted = False
            if widget is not None:
                widget.close_player()
                widget.deleteLater()
                from PySide6.QtCore import QCoreApplication

                QCoreApplication.processEvents()

    def test_overlay_geometry_sync_hide_events_and_close_cleanup(self, qapp):
        from PySide6.QtCore import QCoreApplication, QEvent, QPoint
        from PySide6.QtGui import QHideEvent
        from shiboken6 import isValid
        from core_app.presentation.native_ui.widgets.video_player_widget import VideoPlayerWidget

        fake_vlc, _fake_player, fake_instance = self._fake_vlc()
        VideoPlayerWidget._saved_volume = 100
        VideoPlayerWidget._saved_muted = False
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
                widget = VideoPlayerWidget("http://127.0.0.1:9999/stream/1?token=t", "demo.mp4", auto_start=False)

            widget.resize(640, 480)
            widget.show()
            QCoreApplication.processEvents()

            with patch.object(widget, "_is_player_window_active", return_value=True):
                widget.sync_overlay_positions()
            QCoreApplication.processEvents()

            frame_origin = widget.video_frame.mapToGlobal(QPoint(0, 0))
            top_geo = widget.top_bar.geometry()
            bottom_geo = widget.bottom_bar.geometry()
            assert top_geo.left() == frame_origin.x()
            assert top_geo.top() == frame_origin.y()
            assert top_geo.width() == widget.video_frame.width()
            assert top_geo.height() >= 76
            assert bottom_geo.left() == frame_origin.x()
            assert bottom_geo.width() == widget.video_frame.width()
            assert bottom_geo.height() >= 124
            assert bottom_geo.top() + bottom_geo.height() == frame_origin.y() + widget.video_frame.height()
            assert widget.top_bar.isHidden() is False
            assert widget.bottom_bar.isHidden() is False

            overlays = (
                widget.top_bar,
                widget.bottom_bar,
                widget.time_preview_label,
                widget.loading_overlay,
                widget.state_overlay,
            )

            widget.hide_overlays()
            assert all(overlay.isHidden() for overlay in overlays)

            # hideEvent hides every overlay even when all five were visible.
            for overlay in overlays:
                overlay.show()
            QCoreApplication.processEvents()
            widget.hideEvent(QHideEvent())
            assert all(overlay.isHidden() for overlay in overlays)

            # ApplicationDeactivate must hide control overlays too.
            widget.top_bar.show()
            widget.bottom_bar.show()
            QCoreApplication.processEvents()
            assert widget.top_bar.isHidden() is False
            assert widget.bottom_bar.isHidden() is False
            widget.eventFilter(widget, QEvent(QEvent.Type.ApplicationDeactivate))
            assert all(overlay.isHidden() for overlay in overlays)

            refs = list(overlays)
            widget.close_player()
            assert widget.top_bar is None
            assert widget.bottom_bar is None
            assert widget.time_preview_label is None
            assert widget.loading_overlay is None
            assert widget.state_overlay is None
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            QCoreApplication.processEvents()
            assert all(not isValid(overlay) for overlay in refs)
        finally:
            VideoPlayerWidget._saved_volume = 100
            VideoPlayerWidget._saved_muted = False
            if widget is not None:
                widget.close_player()
                widget.deleteLater()
                from PySide6.QtCore import QCoreApplication

                QCoreApplication.processEvents()

    def test_is_player_window_active_allows_shortcuts_when_bottom_bar_is_active(self, qapp):
        from PySide6.QtCore import QEvent, Qt
        from PySide6.QtGui import QKeyEvent
        from core_app.presentation.native_ui.widgets.video_player_widget import VideoPlayerWidget

        fake_vlc, _fake_player, fake_instance = self._fake_vlc()
        VideoPlayerWidget._saved_volume = 100
        VideoPlayerWidget._saved_muted = False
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
                widget = VideoPlayerWidget("http://127.0.0.1:9999/stream/1?token=t", "demo.mp4", auto_start=False)

            with patch.object(widget, "window", return_value=MagicMock(isActiveWindow=lambda: False)):
                assert widget._is_player_window_active() is False

                with (
                    patch.object(widget.bottom_bar, "isVisible", return_value=True),
                    patch.object(widget.bottom_bar, "isActiveWindow", return_value=True),
                    patch.object(widget, "isVisible", return_value=True),
                ):
                    assert widget._is_player_window_active() is True

                    ev_space = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Space, Qt.KeyboardModifier.NoModifier)
                    assert widget.eventFilter(widget, ev_space) is True
                    assert widget.is_playing is True

                    ev_f = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_F, Qt.KeyboardModifier.NoModifier)
                    assert widget.eventFilter(widget, ev_f) is True
                    assert widget._is_fullscreen is True

                    ev_esc = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier)
                    assert widget.eventFilter(widget, ev_esc) is True
                    assert widget._is_fullscreen is False
                    assert getattr(widget, "_is_closed", False) is False

                    ev_esc_close = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier)
                    assert widget.eventFilter(widget, ev_esc_close) is True
                    assert widget._is_closed is True
        finally:
            VideoPlayerWidget._saved_volume = 100
            VideoPlayerWidget._saved_muted = False
            if widget is not None:
                widget.close_player()
                widget.deleteLater()
                from PySide6.QtCore import QCoreApplication

                QCoreApplication.processEvents()
