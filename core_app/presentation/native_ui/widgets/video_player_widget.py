"""Embedded VLC video player widget composing icon, control, and VLC controller mixins."""

import logging
import sys
import threading

from PySide6.QtCore import (
    QEasingCurve,
    QEvent,
    QPoint,
    QPropertyAnimation,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import QCursor, QPalette
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QGridLayout,
    QMenu as QMenu,
    QStyle,
    QStyleOptionSlider,
    QToolTip,
    QWidget,
)

from core_app.application.preview import vlc_runtime
from core_app.core.settings_manager import get_localized_text
from core_app.presentation.native_ui.widgets.video_player_controls import (
    PLAYBACK_SPEED_PRESETS as PLAYBACK_SPEED_PRESETS,
    LoadingOverlay as LoadingOverlay,
    LoadingSpinner as LoadingSpinner,
    StateOverlay as StateOverlay,
    VideoPlayerControlsMixin,
    _CinemaBottomCapsule as _CinemaBottomCapsule,
    _CinemaBottomOverlay as _CinemaBottomOverlay,
    _CinemaSlider as _CinemaSlider,
    _CinemaTopBar as _CinemaTopBar,
    _CollapseHandleOverlay,
    _PlayerOsdOverlay,
    _TimePreviewOverlay as _TimePreviewOverlay,
)
from core_app.presentation.native_ui.widgets.video_player_icons import (
    _PlayPauseGlyph as _PlayPauseGlyph,
    _VectorIconButton as _VectorIconButton,
    _render_player_icon as _render_player_icon,
)
from core_app.presentation.native_ui.widgets.video_player_theme import (
    build_player_button_styles,
    build_player_root_stylesheet,
    get_video_player_palette,
    normalize_player_theme,
)
from core_app.presentation.native_ui.widgets.video_player_vlc_controller import VideoPlayerVlcMixin
from core_app.presentation.native_ui.widgets.video_subtitle_support import is_subtitle_file

logger = logging.getLogger(__name__)

__all__ = [
    "PLAYBACK_SPEED_PRESETS",
    "LoadingOverlay",
    "LoadingSpinner",
    "QMenu",
    "StateOverlay",
    "VideoPlayerWidget",
    "_CinemaBottomCapsule",
    "_CinemaBottomOverlay",
    "_CinemaSlider",
    "_CinemaTopBar",
    "_PlayPauseGlyph",
    "_TimePreviewOverlay",
    "_VectorIconButton",
    "_render_player_icon",
]


def _load_vlc_module():
    """Delegate lazy VLC binary extraction and import to the shared runtime loader."""
    return vlc_runtime.load_vlc_module()


class VideoPlayerWidget(VideoPlayerControlsMixin, VideoPlayerVlcMixin, QWidget):
    closed = Signal()
    fullscreen_toggled = Signal(bool)
    _saved_volume: int = 100
    _saved_muted: bool = False

    def __init__(
        self,
        stream_url: str = "",
        file_name: str = "Video",
        auto_start: bool = True,
        theme: str = "dark",
    ):
        super().__init__()
        self._is_closed = False
        self._is_standby = False
        self._reusable_mode = False
        self._app_filter_installed = False
        self._player_lock = threading.Lock()
        self._stop_thread: threading.Thread | None = None
        self._has_ended = False
        self._has_error = False
        self._volume_dirty = True
        self._target_volume = int(self._saved_volume)
        self.is_muted = bool(self._saved_muted)
        self.previous_volume = max(1, self._target_volume) if self._target_volume > 0 else 100
        self._pending_seek_pos = None
        self._playback_rate = 1.0
        self._is_fullscreen = False
        self._track_menu_open = False
        self._controls_collapsed = False
        self._theme = normalize_player_theme(theme)
        self._media_generation = 0
        self._subtitle_temp_dir: str | None = None
        self._cloud_subtitle_list_cb = None
        self._cloud_subtitle_fetch_cb = None
        self._current_stream_url = str(stream_url or "")
        self._current_file_name = str(file_name or "Video")
        self._bar_animations = {}
        self._bar_fade_direction = {}
        self._controls_visible = True
        self._seek_debounce_timer = QTimer(self)
        self._seek_debounce_timer.setSingleShot(True)
        self._seek_debounce_timer.setInterval(150)
        self._seek_debounce_timer.timeout.connect(self._commit_pending_seek)

        self.setAcceptDrops(True)
        self._apply_base_styles()
        self._init_video_surface()
        self._build_top_bar(file_name)
        self._build_bottom_bar()
        self.collapse_handle = _CollapseHandleOverlay(
            self.video_frame,
            on_expand=lambda: self.set_controls_collapsed(False),
        )
        self.collapse_handle.hide()
        self.osd_overlay = _PlayerOsdOverlay(self.video_frame)
        self.osd_overlay.hide()
        self._setup_bar_fade_animations()
        self._install_interaction_filters()
        self._init_vlc_player(stream_url, auto_start=auto_start)
        VideoPlayerWidget._update_play_button_icon(self)
        VideoPlayerWidget._update_volume_button_icon(self)
        VideoPlayerWidget._update_fullscreen_button(self)
        self.apply_theme(self._theme)

    def _apply_base_styles(self) -> None:
        """Apply root cinema surface and themed glass tooltip stylesheets."""
        self.setStyleSheet(build_player_root_stylesheet(getattr(self, "_theme", "dark")))

    def apply_theme(self, theme: str) -> None:
        """Synchronize all player bars, icons, sliders, tooltips, and overlays with the active app theme."""
        normalized = normalize_player_theme(theme)
        self._theme = normalized
        pal = get_video_player_palette(normalized)
        styles = build_player_button_styles(normalized)

        self.setStyleSheet(build_player_root_stylesheet(normalized))
        if getattr(self, "title_label", None) is not None:
            self.title_label.setStyleSheet(styles["title_label"])
        if getattr(self, "error_label", None) is not None:
            self.error_label.setStyleSheet(styles["error_label"])
        if getattr(self, "close_button", None) is not None:
            self.close_button.setStyleSheet(styles["close_button"])
            self.close_button.set_icon_kind("close", pal["icon_color"])
        if getattr(self, "play_button", None) is not None:
            self.play_button.setStyleSheet(styles["play_button"])
            self.play_button.set_icon_kind(self.play_button.icon_kind(), "#FFFFFF")
        if getattr(self, "time_label", None) is not None:
            self.time_label.setStyleSheet(styles["time_label"])
        if getattr(self, "_transport_divider", None) is not None:
            self._transport_divider.setStyleSheet(styles["divider"])
        if getattr(self, "speed_button", None) is not None:
            self.speed_button.setStyleSheet(styles["pill_btn"])
        for btn_attr in (
            "volume_button",
            "audio_track_button",
            "subtitle_track_button",
            "collapse_button",
            "fullscreen_button",
        ):
            btn = getattr(self, btn_attr, None)
            if btn is not None:
                btn.setStyleSheet(styles["icon_btn"])
                btn.set_icon_kind(btn.icon_kind(), pal["icon_color"])

        for themed_attr in (
            "position_slider",
            "volume_slider",
            "top_bar",
            "bottom_capsule",
            "time_preview_label",
            "loading_overlay",
            "state_overlay",
            "collapse_handle",
            "osd_overlay",
        ):
            widget = getattr(self, themed_attr, None)
            if widget is not None and hasattr(widget, "apply_theme"):
                try:
                    widget.apply_theme(normalized)
                except RuntimeError:
                    pass

    def retranslate_ui(self) -> None:
        """Refresh localized tooltips and overlay text after a runtime language change."""
        if getattr(self, "close_button", None) is not None:
            self.close_button.setToolTip(get_localized_text("native.video_back", "Back"))
        if getattr(self, "speed_button", None) is not None:
            self.speed_button.setToolTip(get_localized_text("native.video_speed", "Playback Speed"))
        if getattr(self, "audio_track_button", None) is not None:
            self.audio_track_button.setToolTip(get_localized_text("native.video_audio_track", "Audio"))
        if getattr(self, "subtitle_track_button", None) is not None:
            self.subtitle_track_button.setToolTip(get_localized_text("native.video_subtitle_track", "Subtitles"))
        if getattr(self, "collapse_button", None) is not None:
            self.collapse_button.setToolTip(
                get_localized_text("native.video_collapse_controls", "Hide Controls (H)")
            )
        if getattr(self, "loading_overlay", None) is not None and hasattr(self.loading_overlay, "label"):
            self.loading_overlay.label.setText(get_localized_text("main.loading", "Loading..."))
        if getattr(self, "collapse_handle", None) is not None and hasattr(self.collapse_handle, "retranslate_ui"):
            self.collapse_handle.retranslate_ui()
        VideoPlayerWidget._update_play_button_icon(self)
        VideoPlayerWidget._update_volume_button_icon(self)
        VideoPlayerWidget._update_fullscreen_button(self)

    def _init_video_surface(self) -> None:
        """Create the native video frame, loading/state overlays, and time preview."""
        layout = QGridLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self.video_frame = QFrame()
        self.video_frame.setAcceptDrops(True)
        # Force a pure black palette so it doesn't flash white before VLC renders
        palette = self.video_frame.palette()
        palette.setColor(QPalette.ColorRole.Window, Qt.GlobalColor.black)
        self.video_frame.setAutoFillBackground(True)
        self.video_frame.setPalette(palette)

        if sys.platform == "win32":
            self.video_frame.setAttribute(Qt.WidgetAttribute.WA_DontCreateNativeAncestors)
            self.video_frame.setAttribute(Qt.WidgetAttribute.WA_NativeWindow)
        else:
            self.video_frame.setStyleSheet("background-color: black;")

        layout.addWidget(self.video_frame, 0, 0)

        self.loading_overlay = LoadingOverlay(self.video_frame)
        self.state_overlay = StateOverlay(self.video_frame)
        self.is_seeking = False
        self.stuck_ticks = 0
        self.last_time = -1

        self.time_preview_label = _TimePreviewOverlay(self.video_frame)
        self.time_preview_label.hide()

    def _update_fullscreen_button(self) -> None:
        """Refresh fullscreen glyph and tooltip from current window fullscreen state."""
        button = getattr(self, "fullscreen_button", None)
        if button is None:
            return
        is_fs = bool(getattr(self, "_is_fullscreen", False))
        button.set_icon_kind("fullscreen_exit" if is_fs else "fullscreen")
        button.setToolTip(
            get_localized_text("native.video_exit_fullscreen", "Exit Fullscreen")
            if is_fs
            else get_localized_text("native.video_fullscreen", "Fullscreen")
        )

    def set_fullscreen_state(self, is_fullscreen: bool) -> None:
        """Sync internal fullscreen flag and icon without re-emitting fullscreen_toggled."""
        self._is_fullscreen = bool(is_fullscreen)
        VideoPlayerWidget._update_fullscreen_button(self)
        if hasattr(self, "show_controls"):
            self.show_controls()

    def toggle_fullscreen(self) -> None:
        """Toggle fullscreen state and notify the host window via fullscreen_toggled."""
        if getattr(self, "_is_closed", False):
            return
        new_state = not bool(getattr(self, "_is_fullscreen", False))
        self._is_fullscreen = new_state
        VideoPlayerWidget._update_fullscreen_button(self)
        self.fullscreen_toggled.emit(new_state)
        if hasattr(self, "show_controls"):
            self.show_controls()

    def _setup_bar_fade_animations(self) -> None:
        """Attach native windowOpacity fade animations to the floating control bars."""
        self._bar_animations = {}
        self._bar_fade_direction = {}
        for attr in ("top_bar", "bottom_bar"):
            bar = getattr(self, attr, None)
            if bar is None:
                continue
            try:
                anim = QPropertyAnimation(bar, b"windowOpacity", bar)
                anim.setEasingCurve(QEasingCurve.Type.OutCubic)
                anim.finished.connect(lambda attr=attr: self._on_bar_fade_finished(attr))
                self._bar_animations[attr] = (None, anim)
            except Exception as exc:
                logger.debug("Video overlay opacity animation unavailable for %s: %s", attr, exc)

    def _on_bar_fade_finished(self, attr: str) -> None:
        """Hide a floating bar only when the latest fade-out completed."""
        if self._bar_fade_direction.get(attr, True):
            return
        bar = getattr(self, attr, None)
        if bar is not None:
            try:
                bar.hide()
            except RuntimeError:
                pass

    def _fade_bar(self, attr: str, show: bool) -> None:
        """Fade a floating bar in (180ms ease-out) or out (260ms ease-in) via windowOpacity."""
        bar = getattr(self, attr, None)
        if bar is None:
            return
        if show:
            self._controls_visible = True
            win = self.window()
            host_ready = (
                self.isVisible()
                and win is not None
                and win.isVisible()
                and not win.isMinimized()
            )
            if not host_ready:
                try:
                    if not bar.isHidden():
                        bar.hide()
                except RuntimeError:
                    pass
                return
            try:
                if hasattr(bar, "update_position"):
                    bar.update_position()
            except RuntimeError:
                pass
        else:
            self._controls_visible = False
        entry = self._bar_animations.get(attr)
        if entry is None:
            try:
                if show:
                    bar.setWindowOpacity(1.0)
                    bar.show()
                else:
                    bar.hide()
            except RuntimeError:
                pass
            return
        _effect, anim = entry
        self._bar_fade_direction[attr] = bool(show)
        try:
            anim.stop()
            if show:
                bar.show()
                start = float(bar.windowOpacity())
                if start >= 0.999:
                    bar.setWindowOpacity(1.0)
                    return
                anim.setDuration(180)
                anim.setEasingCurve(QEasingCurve.Type.OutCubic)
                anim.setStartValue(start)
                anim.setEndValue(1.0)
                anim.start()
            else:
                if not bar.isVisible():
                    return
                start = float(bar.windowOpacity())
                if start <= 0.001:
                    bar.hide()
                    return
                anim.setDuration(260)
                anim.setEasingCurve(QEasingCurve.Type.InCubic)
                anim.setStartValue(start)
                anim.setEndValue(0.0)
                anim.start()
        except RuntimeError:
            try:
                if show:
                    bar.setWindowOpacity(1.0)
                    bar.show()
                else:
                    bar.hide()
            except RuntimeError:
                pass

    def _set_seekbar_expanded(self, expanded: bool) -> None:
        """Expand or collapse the seek slider groove on hover."""
        slider = getattr(self, "position_slider", None)
        if slider is None:
            return
        if bool(slider.property("expanded")) == bool(expanded):
            return
        slider.setProperty("expanded", bool(expanded))
        if hasattr(slider, "set_hovered"):
            slider.set_hovered(bool(expanded))
        else:
            style = slider.style()
            if style is not None:
                style.unpolish(slider)
                style.polish(slider)
        slider.update()

    def _update_play_button_icon(self) -> None:
        """Synchronize the play/pause button glyph and accessible tooltip."""
        button = getattr(self, "play_button", None)
        if button is None:
            return
        playing = bool(getattr(self, "is_playing", False))
        button.set_icon_kind(self.pause_icon if playing else self.play_icon)
        button.setToolTip(
            get_localized_text("native.video_pause", "Pause")
            if playing
            else get_localized_text("native.video_play", "Play")
        )

    def _update_volume_button_icon(self) -> None:
        """Synchronize the volume/mute button glyph and accessible tooltip."""
        button = getattr(self, "volume_button", None)
        if button is None:
            return
        muted = bool(getattr(self, "is_muted", False))
        button.set_icon_kind("muted" if muted else "volume")
        button.setToolTip(
            get_localized_text("native.video_unmute", "Unmute")
            if muted
            else get_localized_text("native.video_mute", "Mute")
        )

    def select_audio_track(self, track_id: int) -> None:
        """Switch active VLC audio track ID."""
        player = getattr(self, "player", None)
        if player and hasattr(player, "audio_set_track"):
            player.audio_set_track(int(track_id))

    def select_subtitle_track(self, spu_id: int) -> None:
        """Switch active VLC subtitle SPU track ID."""
        player = getattr(self, "player", None)
        if player and hasattr(player, "video_set_spu"):
            player.video_set_spu(int(spu_id))

    def _install_interaction_filters(self) -> None:
        """Enable mouse tracking, Qt event filters, and control auto-hide timer."""
        self.setMouseTracking(True)
        self.video_frame.setMouseTracking(True)
        self.top_bar.setMouseTracking(True)
        self.bottom_bar.setMouseTracking(True)
        self.loading_overlay.setMouseTracking(True)

        self.installEventFilter(self)
        self.video_frame.installEventFilter(self)
        self.position_slider.installEventFilter(self)
        self.volume_slider.installEventFilter(self)
        app_inst = QApplication.instance()
        if app_inst is not None:
            app_inst.installEventFilter(self)
            self._app_filter_installed = True

        self.hide_timer = QTimer(self)
        self.hide_timer.setInterval(3000)
        self.hide_timer.timeout.connect(self.hide_controls)
        self.hide_timer.start()

    def _attach_app_event_filter(self) -> None:
        """Ensure the global application event filter is installed while the player is active."""
        app = QApplication.instance()
        if app and not getattr(self, "_app_filter_installed", False):
            app.installEventFilter(self)
            self._app_filter_installed = True

    def _detach_app_event_filter(self) -> None:
        """Remove the global application event filter while the player is hidden in standby."""
        app = QApplication.instance()
        if app and getattr(self, "_app_filter_installed", True):
            try:
                app.removeEventFilter(self)
            except RuntimeError:
                pass
        self._app_filter_installed = False

    def _handle_user_close(self) -> None:
        """Close triggered by close button or Escape; reset reusable hosts instead of destroying."""
        if getattr(self, "_reusable_mode", False):
            self.reset_for_reuse()
        else:
            self.close_player(destroy=True)

    def _is_player_window_active(self) -> bool:
        """Return True when the host window or a visible control overlay is active."""
        win = self.window()
        if win is not None and win.isActiveWindow():
            return True
        for bar_attr in ("top_bar", "bottom_bar"):
            overlay = getattr(self, bar_attr, None)
            if overlay is None:
                continue
            try:
                if overlay.isVisible() and overlay.isActiveWindow():
                    return True
            except RuntimeError:
                pass
        return False

    def _rebind_overlay_owners(self) -> None:
        """Ensure owned Tool overlays follow the widget into its active top-level window."""
        owner_win = self.window()
        if owner_win is None or owner_win is self:
            return
        for overlay_attr in (
            "top_bar",
            "bottom_bar",
            "loading_overlay",
            "state_overlay",
            "time_preview_label",
            "collapse_handle",
            "osd_overlay",
        ):
            overlay = getattr(self, overlay_attr, None)
            if overlay is None:
                continue
            if hasattr(overlay, "rebind_owner"):
                try:
                    overlay.rebind_owner(owner_win)
                except RuntimeError:
                    pass
                continue
            if overlay.parentWidget() is owner_win:
                continue
            try:
                was_visible = overlay.isVisible()
                opacity = overlay.windowOpacity()
                overlay.setParent(owner_win, overlay.windowFlags())
                overlay.setWindowOpacity(opacity)
                if was_visible:
                    overlay.show()
            except RuntimeError:
                pass

    def sync_overlay_positions(self) -> None:
        """Re-align floating overlays and control bars to the current video frame geometry."""
        for overlay_attr in (
            "loading_overlay",
            "state_overlay",
            "top_bar",
            "bottom_bar",
            "collapse_handle",
            "osd_overlay",
        ):
            overlay = getattr(self, overlay_attr, None)
            if overlay is not None and hasattr(overlay, "update_position"):
                try:
                    overlay.update_position()
                except RuntimeError:
                    pass
        if getattr(self, "_controls_collapsed", False) or not getattr(self, "_controls_visible", False):
            return
        win = self.window()
        if (
            not self.isVisible()
            or win is None
            or not win.isVisible()
            or win.isMinimized()
            or not self._is_player_window_active()
        ):
            return
        for bar_attr in ("top_bar", "bottom_bar"):
            bar = getattr(self, bar_attr, None)
            if bar is None:
                continue
            try:
                bar.update_position()
                if not bar.isVisible():
                    bar.setWindowOpacity(1.0)
                    bar.show()
            except RuntimeError:
                pass

    def hide_overlays(self) -> None:
        """Stop bar fades and hide every floating control and status overlay."""
        for attr, entry in list(getattr(self, "_bar_animations", {}).items()):
            try:
                anim = entry[1] if isinstance(entry, tuple) else entry
                anim.stop()
            except Exception as exc:
                logger.debug("Failed stopping bar animation %s: %s", attr, exc)
        for overlay_attr in (
            "loading_overlay",
            "state_overlay",
            "top_bar",
            "bottom_bar",
            "time_preview_label",
            "collapse_handle",
            "osd_overlay",
        ):
            overlay = getattr(self, overlay_attr, None)
            if overlay is not None:
                try:
                    overlay.hide()
                except Exception as exc:
                    logger.debug("Failed hiding video %s: %s", overlay_attr, exc)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.sync_overlay_positions()

    def moveEvent(self, event):
        super().moveEvent(event)
        self.sync_overlay_positions()

    def showEvent(self, event):
        super().showEvent(event)
        self._rebind_overlay_owners()
        self.sync_overlay_positions()
        if getattr(self, "_controls_visible", True) and self._is_player_window_active():
            self.show_controls()
        if (
            getattr(self, "is_playing", False)
            and getattr(self, "last_time", -1) <= 0
            and self.window().isActiveWindow()
            and self.loading_overlay.isHidden()
        ):
            self.loading_overlay.show()

    def hideEvent(self, event):
        self.hide_overlays()
        super().hideEvent(event)

    def _apply_audio_settings(self) -> None:
        """Apply target mute and volume levels to the libVLC player safely."""
        player = getattr(self, "player", None)
        if not player:
            return
        muted = bool(getattr(self, "is_muted", False))
        vol = 0 if muted else int(getattr(self, "_target_volume", 100))
        if hasattr(player, "audio_set_mute"):
            try:
                player.audio_set_mute(muted)
            except Exception as exc:
                logger.debug("audio_set_mute skipped: %s", exc)
        if hasattr(player, "audio_set_volume"):
            try:
                player.audio_set_volume(vol)
            except Exception as exc:
                logger.debug("audio_set_volume skipped: %s", exc)
        self._volume_dirty = False

    def adjust_volume(self, delta: int) -> None:
        """Adjust playback volume by delta steps within [0, 100]."""
        current = 0 if getattr(self, "is_muted", False) else int(getattr(self, "_target_volume", self.volume_slider.value()))
        new_val = max(0, min(100, current + int(delta)))
        self.volume_slider.blockSignals(True)
        self.volume_slider.setValue(new_val)
        self.volume_slider.blockSignals(False)
        self.handle_volume_drag(new_val)

    def toggle_mute(self):
        if self.is_muted:
            self.is_muted = False
            restore_vol = max(1, int(getattr(self, "previous_volume", 100) or 100))
            self._target_volume = restore_vol
            VideoPlayerWidget._saved_muted = False
            VideoPlayerWidget._saved_volume = restore_vol
            self._apply_audio_settings()
            self.volume_slider.blockSignals(True)
            self.volume_slider.setValue(restore_vol)
            self.volume_slider.blockSignals(False)
        else:
            self.is_muted = True
            curr_vol = self.volume_slider.value()
            if curr_vol > 0:
                self.previous_volume = curr_vol
                self._target_volume = curr_vol
                VideoPlayerWidget._saved_volume = curr_vol
            VideoPlayerWidget._saved_muted = True
            self._apply_audio_settings()
            self.volume_slider.blockSignals(True)
            self.volume_slider.setValue(0)
            self.volume_slider.blockSignals(False)
        VideoPlayerWidget._update_volume_button_icon(self)

    def handle_volume_drag(self, value):
        clamped = max(0, min(100, int(value)))
        self._target_volume = clamped
        VideoPlayerWidget._saved_volume = clamped
        if clamped > 0:
            self.previous_volume = clamped
            if self.is_muted:
                self.is_muted = False
                VideoPlayerWidget._saved_muted = False
        elif not self.is_muted:
            self.is_muted = True
            VideoPlayerWidget._saved_muted = True
        VideoPlayerWidget._update_volume_button_icon(self)
        self._apply_audio_settings()
        QToolTip.showText(
            QCursor.pos(),
            get_localized_text("native.video_volume", "Volume: {value}%").format(value=clamped),
            self.volume_slider,
        )
        self.show_controls()

    def _commit_pending_seek(self):
        """Commit the latest debounced slider drag seek to libVLC."""
        pos = getattr(self, "_pending_seek_pos", None)
        if pos is None:
            return
        self._pending_seek_pos = None
        timer = getattr(self, "_seek_debounce_timer", None)
        if timer is not None:
            timer.stop()
        if getattr(self, "player", None) and not getattr(self, "_is_closed", False):
            self.set_position(pos)

    def handle_time_drag(self, position):
        self._pending_seek_pos = position
        length_ms = self.player.get_length() if self.player else -1
        if length_ms > 0:
            target_time_ms = int(length_ms * (position / 1000.0))
            time_str = self.format_time(target_time_ms)
            if hasattr(self, "time_label"):
                self.time_label.setText(f"{time_str} / {self.format_time(length_ms)}")
            QToolTip.showText(QCursor.pos(), time_str, self.position_slider)
        self.show_controls()
        timer = getattr(self, "_seek_debounce_timer", None)
        if timer is not None:
            timer.start()

    def get_slider_value_from_pos(self, x):
        if hasattr(self.position_slider, "value_from_x"):
            return self.position_slider.value_from_x(x)
        opt = QStyleOptionSlider()
        self.position_slider.initStyleOption(opt)
        style = self.position_slider.style()
        grc = style.subControlRect(QStyle.ComplexControl.CC_Slider, opt, QStyle.SubControl.SC_SliderGroove, self.position_slider)
        hrc = style.subControlRect(QStyle.ComplexControl.CC_Slider, opt, QStyle.SubControl.SC_SliderHandle, self.position_slider)
        
        length = grc.width() - hrc.width()
        pos = x - grc.x() - hrc.width() // 2
        
        if length > 0:
            val = (pos / length) * self.position_slider.maximum()
            return max(0, min(self.position_slider.maximum(), int(val)))
        return 0

    def eventFilter(self, obj, event):
        if not hasattr(self, 'position_slider') or not hasattr(self, 'volume_slider'):
            return super().eventFilter(obj, event)
            
        if obj == self.position_slider:
            if event.type() == QEvent.Type.Enter:
                self._set_seekbar_expanded(True)
            elif event.type() == QEvent.Type.MouseButtonPress:
                if event.button() == Qt.MouseButton.LeftButton:
                    val = self.get_slider_value_from_pos(event.position().x())
                    self.position_slider.setValue(val)
                    self._pending_seek_pos = None
                    if getattr(self, "_seek_debounce_timer", None) is not None:
                        self._seek_debounce_timer.stop()
                    self.set_position(val)
                    length_ms = self.player.get_length() if self.player else -1
                    if length_ms > 0:
                        target_time_ms = int(length_ms * (val / 1000.0))
                        self.time_label.setText(f"{self.format_time(target_time_ms)} / {self.format_time(length_ms)}")
            elif event.type() == QEvent.Type.MouseMove:
                if self.player and self.player.get_length() > 0:
                    val = self.get_slider_value_from_pos(event.position().x())
                    hover_time = int((val / self.position_slider.maximum()) * self.player.get_length())
                    self.time_preview_label.setText(self.format_time(hover_time))
                    self.time_preview_label.adjustSize()
                    global_pos = self.position_slider.mapToGlobal(event.position().toPoint())
                    frame_origin = self.video_frame.mapToGlobal(QPoint(0, 0))
                    label_w = self.time_preview_label.width()
                    min_x = frame_origin.x()
                    max_x = max(min_x, frame_origin.x() + self.video_frame.width() - label_w)
                    clamped_x = max(min_x, min(global_pos.x() - label_w // 2, max_x))
                    self.time_preview_label.move(
                        clamped_x, global_pos.y() - self.time_preview_label.height() - 14
                    )
                    self.time_preview_label.raise_()
                    self.time_preview_label.show()
            elif event.type() == QEvent.Type.Leave:
                self._set_seekbar_expanded(False)
                self.time_preview_label.hide()

        if obj == self.volume_slider and event.type() == QEvent.Type.MouseButtonPress:
            if event.button() == Qt.MouseButton.LeftButton:
                if hasattr(self.volume_slider, "value_from_x"):
                    val = self.volume_slider.value_from_x(event.position().x())
                else:
                    w = self.volume_slider.width()
                    val = max(0, min(self.volume_slider.maximum(), int((event.position().x() / w) * self.volume_slider.maximum()))) if w > 0 else 0
                self.volume_slider.setValue(val)
                self.handle_volume_drag(val)

        if obj == self.video_frame and event.type() == QEvent.Type.MouseButtonPress:
            if event.button() == Qt.MouseButton.LeftButton:
                self.toggle_play()
                return True
            if event.button() == Qt.MouseButton.RightButton:
                global_pos = (
                    event.globalPosition().toPoint()
                    if hasattr(event, "globalPosition")
                    else QCursor.pos()
                )
                self._show_context_menu(global_pos)
                return True

        if obj == self.video_frame and event.type() == QEvent.Type.ContextMenu:
            global_pos = event.globalPos() if hasattr(event, "globalPos") else QCursor.pos()
            self._show_context_menu(global_pos)
            return True

        if obj == self.video_frame and event.type() in (QEvent.Type.DragEnter, QEvent.Type.DragMove):
            if self._mime_has_subtitle(event.mimeData()):
                event.acceptProposedAction()
                return True

        if obj == self.video_frame and event.type() == QEvent.Type.Drop:
            if self._handle_subtitle_drop(event.mimeData()):
                event.acceptProposedAction()
                return True

        if obj == self.video_frame and event.type() == QEvent.Type.MouseButtonDblClick:
            if event.button() == Qt.MouseButton.LeftButton:
                self.toggle_fullscreen()
                return True

        if event.type() == QEvent.Type.MouseMove:
            player_controls = (
                self,
                getattr(self, "video_frame", None),
                getattr(self, "top_bar", None),
                getattr(self, "bottom_bar", None),
                getattr(self, "bottom_capsule", None),
                getattr(self, "position_slider", None),
                getattr(self, "volume_slider", None),
                getattr(self, "collapse_handle", None),
            )
            belongs_to_player = False
            current = obj
            while current is not None:
                if current in player_controls:
                    belongs_to_player = True
                    break
                if current is self:
                    break
                current = current.parentWidget() if hasattr(current, "parentWidget") else None
            if (
                belongs_to_player
                and self.isVisible()
                and self._is_player_window_active()
            ):
                if getattr(self, "_controls_collapsed", False):
                    self._update_collapse_handle_hover()
                else:
                    self.show_controls()

        if event.type() == QEvent.Type.ApplicationDeactivate:
            self.hide_overlays()

        if event.type() == QEvent.Type.ApplicationActivate:
            if self.isVisible() and not getattr(self, "_is_closed", False):
                self.sync_overlay_positions()
                self.show_controls()

        if event.type() == QEvent.Type.KeyPress and self._is_player_window_active() and self.isVisible():
            if event.key() == Qt.Key.Key_Space:
                self.toggle_play()
                return True
            elif event.key() == Qt.Key.Key_Right:
                self.seek_relative(5000)
                return True
            elif event.key() == Qt.Key.Key_Left:
                self.seek_relative(-5000)
                return True
            elif event.key() == Qt.Key.Key_Escape:
                if getattr(self, "_is_fullscreen", False):
                    self.toggle_fullscreen()
                else:
                    self._handle_user_close()
                return True
            elif event.key() == Qt.Key.Key_F:
                self.toggle_fullscreen()
                return True
            elif event.key() == Qt.Key.Key_M:
                self.toggle_mute()
                return True
            elif event.key() == Qt.Key.Key_Up:
                self.adjust_volume(5)
                return True
            elif event.key() == Qt.Key.Key_Down:
                self.adjust_volume(-5)
                return True
            elif event.key() == Qt.Key.Key_H:
                self.toggle_controls_collapsed()
                return True
            
        return super().eventFilter(obj, event)

    def seek_relative(self, ms_offset):
        """Seek relative to current playback time by ms_offset milliseconds."""
        if not self.player:
            return
        current_time = self.player.get_time()
        length = self.player.get_length()
        if current_time >= 0 and length > 0:
            new_time = int(max(0, min(current_time + ms_offset, length)))
            self.player.set_time(new_time)
            self.show_controls()
            self.is_seeking = True
            self.stuck_ticks = 0
            self.seek_wait_ticks = 0
            self.position_slider.blockSignals(True)
            self.position_slider.setValue(int((new_time / length) * self.position_slider.maximum()))
            self.position_slider.blockSignals(False)
            self.time_label.setText(f"{self.format_time(new_time)} / {self.format_time(length)}")

    @staticmethod
    def _mime_has_subtitle(mime_data) -> bool:
        """Return True if QMimeData contains at least one local subtitle file URL."""
        if mime_data is None or not mime_data.hasUrls():
            return False
        for url in mime_data.urls():
            if url.isLocalFile() and is_subtitle_file(url.toLocalFile()):
                return True
        return False

    def _handle_subtitle_drop(self, mime_data) -> bool:
        """Import the first dropped local subtitle file from QMimeData."""
        if mime_data is None or not mime_data.hasUrls():
            return False
        for url in mime_data.urls():
            if url.isLocalFile():
                local_path = url.toLocalFile()
                if is_subtitle_file(local_path):
                    return self.import_subtitle_from_path(local_path)
        return False

    def dragEnterEvent(self, event):
        if self._mime_has_subtitle(event.mimeData()):
            event.acceptProposedAction()
            return
        super().dragEnterEvent(event)

    def dropEvent(self, event):
        if self._handle_subtitle_drop(event.mimeData()):
            event.acceptProposedAction()
            return
        super().dropEvent(event)

    def _is_cursor_in_expand_hotzone(self) -> bool:
        """Return True when the pointer is within the bottom-center expand handle hotzone."""
        handle = getattr(self, "collapse_handle", None)
        pos = QCursor.pos()
        if handle is not None and handle.isVisible():
            if handle.rect().adjusted(-12, -12, 12, 12).contains(handle.mapFromGlobal(pos)):
                return True
        frame = getattr(self, "video_frame", None)
        if frame is None or not frame.isVisible():
            return False
        local = frame.mapFromGlobal(pos)
        w = frame.width()
        h = frame.height()
        hot_w = min(w, 240)
        hot_h = min(h, 68)
        left = (w - hot_w) // 2
        return left <= local.x() <= left + hot_w and (h - hot_h) <= local.y() <= h

    def _update_collapse_handle_hover(self) -> None:
        """Reveal or hide the floating expand pill while controls are manually lock-hidden."""
        handle = getattr(self, "collapse_handle", None)
        if handle is None:
            return
        if not getattr(self, "_controls_collapsed", False):
            handle.hide()
            return
        if self._is_cursor_in_expand_hotzone():
            handle.update_position()
            if handle.isHidden():
                handle.show()
                handle.raise_()
        elif not handle.isHidden():
            handle.hide()

    def set_controls_collapsed(self, collapsed: bool, *, show_osd: bool = True) -> None:
        """Lock-hide or unlock the top bar and bottom control capsule."""
        flag = bool(collapsed)
        self._controls_collapsed = flag
        handle = getattr(self, "collapse_handle", None)
        if flag:
            timer = getattr(self, "hide_timer", None)
            if timer is not None:
                timer.stop()
            self._controls_visible = False
            self._fade_bar("top_bar", False)
            self._fade_bar("bottom_bar", False)
            if handle is not None:
                handle.update_position()
                handle.hide()
            if show_osd:
                self._show_osd(
                    get_localized_text(
                        "native.video_controls_collapsed_osd",
                        "Controls locked hidden (press H to expand)",
                    )
                )
        else:
            if handle is not None:
                handle.hide()
            self.show_controls()
            if show_osd:
                self._show_osd(
                    get_localized_text(
                        "native.video_controls_expanded_osd",
                        "Controls expanded",
                    )
                )

    def toggle_controls_collapsed(self) -> None:
        """Toggle manual lock-hide state for player controls."""
        self.set_controls_collapsed(not bool(getattr(self, "_controls_collapsed", False)))

    def show_controls(self):
        if getattr(self, "_controls_collapsed", False):
            return
        self._fade_bar("top_bar", True)
        self._fade_bar("bottom_bar", True)
        if getattr(self, "hide_timer", None) is not None:
            self.hide_timer.start()
        self.setCursor(Qt.CursorShape.ArrowCursor)

    def _is_cursor_over_controls(self) -> bool:
        """Return True if the pointer hovers over the top bar, floating capsule, or an active slider."""
        pos = QCursor.pos()
        bottom_target = getattr(self, "bottom_capsule", None) or getattr(self, "bottom_bar", None)
        for bar in (getattr(self, "top_bar", None), bottom_target):
            if bar is not None and bar.isVisible():
                if bar.rect().contains(bar.mapFromGlobal(pos)):
                    return True
        for slider_attr in ("position_slider", "volume_slider"):
            slider = getattr(self, slider_attr, None)
            if slider is not None and slider.isSliderDown():
                return True
        return False

    def hide_controls(self):
        if getattr(self, "_track_menu_open", False):
            return
        if getattr(self, "is_playing", False):
            if self._is_cursor_over_controls():
                if getattr(self, "hide_timer", None) is not None:
                    self.hide_timer.start()
                return
            self._fade_bar("top_bar", False)
            self._fade_bar("bottom_bar", False)
            self.setCursor(Qt.CursorShape.BlankCursor)

