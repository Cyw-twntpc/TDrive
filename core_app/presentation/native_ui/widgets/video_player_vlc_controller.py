"""VLC playback engine lifecycle, polling state machine, and subtitle import mixin."""

import logging
import os
import shutil
import sys
import tempfile
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QFileDialog

from core_app.application.preview import vlc_runtime as _default_vlc_runtime
from core_app.core.settings_manager import get_localized_text
from core_app.presentation.native_ui.widgets.video_subtitle_support import (
    SUBTITLE_FILE_DIALOG_FILTER,
    CloudSubtitlePickerDialog,
    is_subtitle_file,
    prepare_utf8_subtitle_bytes,
    prepare_utf8_subtitle_file,
)

logger = logging.getLogger(__name__)


def _resolve_vlc_runtime():
    mod = sys.modules.get("core_app.presentation.native_ui.widgets.video_player_widget")
    if mod is not None and hasattr(mod, "vlc_runtime"):
        return mod.vlc_runtime
    return _default_vlc_runtime


def _resolve_load_vlc_module():
    mod = sys.modules.get("core_app.presentation.native_ui.widgets.video_player_widget")
    if mod is not None and hasattr(mod, "_load_vlc_module"):
        return mod._load_vlc_module()
    return _resolve_vlc_runtime().load_vlc_module()


def _get_player_widget_cls() -> Any:
    """Resolve VideoPlayerWidget lazily to avoid circular imports while supporting unbound calls."""
    vpw = sys.modules.get("core_app.presentation.native_ui.widgets.video_player_widget")
    if vpw is None:
        raise RuntimeError("video_player_widget module is not loaded")
    return vpw.VideoPlayerWidget


class VideoPlayerVlcMixin:
    """Manages subtitle temp files/imports, VLC media/player reuse, polling, and async teardown."""

    if TYPE_CHECKING:
        _apply_audio_settings: Any
        _attach_app_event_filter: Any
        _detach_app_event_filter: Any
        _format_speed_label: Any
        _is_player_window_active: Any
        _player_lock: Any
        _rebind_overlay_owners: Any
        _show_osd: Any
        closed: Any
        hide_overlays: Any
        hide_timer: Any
        isVisible: Any
        loading_overlay: Any
        position_slider: Any
        refresh_track_menus: Any
        set_controls_collapsed: Any
        show_controls: Any
        state_overlay: Any
        time_label: Any
        video_frame: Any
        instance: Any
        _stop_thread: Optional[threading.Thread]
        _subtitle_temp_dir: Optional[str]
        _bar_animations: dict[Any, Any]
        _bar_fade_direction: dict[Any, Any]

    def _ensure_subtitle_temp_dir(self) -> str:
        """Lazily create a temporary directory for UTF-8 normalized external subtitles."""
        temp_dir = getattr(self, "_subtitle_temp_dir", None)
        if not temp_dir or not os.path.isdir(temp_dir):
            temp_dir = tempfile.mkdtemp(prefix="tdrive_sub_")
            self._subtitle_temp_dir = temp_dir
        return temp_dir

    def _cleanup_subtitle_temp_dir(self) -> None:
        """Remove any temporary subtitle files created for the previous media session."""
        temp_dir = getattr(self, "_subtitle_temp_dir", None)
        self._subtitle_temp_dir = None
        if temp_dir and os.path.isdir(temp_dir):
            try:
                shutil.rmtree(temp_dir, ignore_errors=True)
            except Exception as exc:
                logger.debug("Failed removing subtitle temp dir %s: %s", temp_dir, exc)

    def set_cloud_subtitle_provider(self, list_cb, fetch_cb) -> None:
        """Register callbacks for listing and asynchronously fetching cloud subtitle files."""
        self._cloud_subtitle_list_cb = list_cb
        self._cloud_subtitle_fetch_cb = fetch_cb

    def attach_subtitle_file(
        self,
        local_path: str,
        display_name: str | None = None,
        *,
        auto_loaded: bool = False,
    ) -> bool:
        """Attach a local UTF-8 subtitle file to the active libVLC player."""
        player = getattr(self, "player", None)
        if player is None or getattr(self, "_is_closed", False):
            return False
        label = display_name or os.path.basename(local_path)
        attached = False
        try:
            vlc = _resolve_load_vlc_module()
            slave_type = getattr(getattr(vlc, "MediaSlaveType", None), "subtitle", None)
            if hasattr(player, "add_slave") and slave_type is not None:
                uri = Path(local_path).resolve().as_uri()
                res = player.add_slave(slave_type, uri, True)
                attached = res in (0, True, None) or int(res) >= 0
            elif hasattr(player, "video_set_subtitle_file"):
                res = player.video_set_subtitle_file(str(local_path))
                attached = bool(res)
        except Exception as exc:
            logger.warning("Failed attaching subtitle '%s': %s", label, exc)
            attached = False

        if attached:
            self.refresh_track_menus()
            key = "native.video_subtitle_auto_loaded_osd" if auto_loaded else "native.video_subtitle_loaded_osd"
            default_fmt = "Auto-loaded subtitle: {name}" if auto_loaded else "Loaded subtitle: {name}"
            self._show_osd(get_localized_text(key, default_fmt).format(name=label))
            return True
        self._show_osd(
            get_localized_text("native.video_subtitle_load_failed", "Failed to load subtitle: {name}").format(name=label)
        )
        return False

    def import_subtitle_from_path(self, file_path: str, *, auto_loaded: bool = False) -> bool:
        """Validate, normalize to UTF-8, and attach a local subtitle file."""
        if not file_path or not is_subtitle_file(file_path):
            return False
        try:
            normalized_path = prepare_utf8_subtitle_file(file_path, self._ensure_subtitle_temp_dir())
        except Exception as exc:
            logger.warning("Failed preparing local subtitle '%s': %s", file_path, exc)
            self._show_osd(
                get_localized_text("native.video_subtitle_load_failed", "Failed to load subtitle: {name}").format(
                    name=os.path.basename(file_path)
                )
            )
            return False
        return self.attach_subtitle_file(
            normalized_path,
            display_name=os.path.basename(file_path),
            auto_loaded=auto_loaded,
        )

    def import_subtitle_from_bytes(
        self,
        raw_bytes: bytes,
        file_name: str,
        *,
        auto_loaded: bool = False,
    ) -> bool:
        """Normalize raw cloud subtitle bytes to UTF-8 and attach them to the player."""
        if not raw_bytes:
            return False
        try:
            normalized_path = prepare_utf8_subtitle_bytes(
                raw_bytes, file_name, self._ensure_subtitle_temp_dir()
            )
        except Exception as exc:
            logger.warning("Failed preparing cloud subtitle '%s': %s", file_name, exc)
            self._show_osd(
                get_localized_text("native.video_subtitle_load_failed", "Failed to load subtitle: {name}").format(
                    name=file_name
                )
            )
            return False
        return self.attach_subtitle_file(
            normalized_path,
            display_name=file_name,
            auto_loaded=auto_loaded,
        )

    def import_local_subtitle(self) -> bool:
        """Open a native file dialog to pick and attach a local subtitle file."""
        self._track_menu_open = True
        try:
            file_path, _filter = QFileDialog.getOpenFileName(
                self,  # type: ignore[arg-type]
                get_localized_text("native.video_import_local_sub", "Import Local Subtitle..."),
                "",
                SUBTITLE_FILE_DIALOG_FILTER,
            )
        finally:
            self._track_menu_open = False
        if not file_path:
            return False
        return self.import_subtitle_from_path(file_path)

    def import_cloud_subtitle(self) -> None:
        """Open the themed CloudSubtitlePickerDialog and asynchronously attach the chosen subtitle."""
        list_cb = getattr(self, "_cloud_subtitle_list_cb", None)
        fetch_cb = getattr(self, "_cloud_subtitle_fetch_cb", None)
        if not callable(list_cb) or not callable(fetch_cb):
            return
        try:
            current_folder_id, rows = list_cb(getattr(self, "_current_stream_url", ""))
        except Exception as exc:
            logger.warning("Failed listing cloud subtitles: %s", exc)
            self._show_osd(
                get_localized_text("native.video_cloud_sub_load_failed", "Failed to load cloud subtitle list.")
            )
            return

        self._track_menu_open = True
        try:
            dialog = CloudSubtitlePickerDialog(
                rows,
                current_folder_id=current_folder_id,
                theme=getattr(self, "_theme", "dark"),
                parent=self,
            )
            accepted = dialog.exec() == int(dialog.DialogCode.Accepted)
            selected = dialog.selected_subtitle() if accepted else None
        finally:
            self._track_menu_open = False

        if not selected:
            return
        map_id = selected.get("id")
        file_name = str(selected.get("name") or "subtitle.srt")
        if map_id is None:
            return
        expected_gen = int(getattr(self, "_media_generation", 0))
        self._show_osd(
            get_localized_text("native.video_subtitle_downloading", "Loading subtitle: {name}...").format(
                name=file_name
            )
        )

        def _on_loaded(raw_bytes: bytes, loaded_name: str) -> None:
            if (
                getattr(self, "_is_closed", False)
                or getattr(self, "_is_standby", False)
                or int(getattr(self, "_media_generation", 0)) != expected_gen
            ):
                return
            self.import_subtitle_from_bytes(raw_bytes, loaded_name, auto_loaded=False)

        def _on_error(msg: str) -> None:
            if (
                getattr(self, "_is_closed", False)
                or getattr(self, "_is_standby", False)
                or int(getattr(self, "_media_generation", 0)) != expected_gen
            ):
                return
            logger.warning("Cloud subtitle fetch failed for %s: %s", file_name, msg)
            self._show_osd(
                get_localized_text("native.video_subtitle_load_failed", "Failed to load subtitle: {name}").format(
                    name=file_name
                )
            )

        fetch_cb(int(map_id), file_name, _on_loaded, _on_error)

    def _init_vlc_player(self, stream_url: str, auto_start: bool = True) -> None:
        """Bind libVLC instance to the native window surface and optionally start playback."""
        vlc = _resolve_load_vlc_module()
        if not hasattr(self, 'instance') or self.instance is None:
            self.instance = _resolve_vlc_runtime().get_shared_video_instance(vlc)
            self.player = self.instance.media_player_new()

        self.player.video_set_mouse_input(False)
        self.player.video_set_key_input(False)

        self.ui_timer = QTimer(self)  # type: ignore[arg-type]
        self.ui_timer.setInterval(200)
        self.ui_timer.timeout.connect(self.update_ui)

        self.is_playing = False
        self.media = None
        if stream_url:
            self.media = self._create_media(stream_url)
            self.player.set_media(self.media)
        if auto_start and stream_url:
            self.start_playback()

    def _create_media(self, stream_url: str):
        """Create a VLC media item with lightweight per-media network probe options."""
        media = self.instance.media_new(stream_url)
        add_option = getattr(media, "add_option", None)
        if callable(add_option):
            for option in (":no-sub-autodetect-file", ":network-caching=250"):
                try:
                    add_option(option)
                except Exception as exc:
                    logger.debug("VLC media option %s skipped: %s", option, exc)
        return media

    def _spawn_player_stop(self, player, media=None) -> None:
        """Stop VLC asynchronously without releasing the reusable player or shared instance."""
        if player is None and media is None:
            return

        def _run_stop() -> None:
            try:
                if player is not None:
                    player.stop()
            except Exception as exc:
                logger.debug("Reusable VLC player stop skipped: %s", exc)
            finally:
                if media is not None and hasattr(media, "release"):
                    try:
                        media.release()
                    except Exception as exc:
                        logger.debug("Reusable VLC media release skipped: %s", exc)

        stop_thread = threading.Thread(target=_run_stop, daemon=True)
        self._stop_thread = stop_thread
        stop_thread.start()
        _resolve_vlc_runtime().register_video_cleanup_thread(stop_thread)

    def _wait_or_recreate_player(self) -> None:
        """Wait briefly for a pending stop thread, replacing the player if VLC is still blocked."""
        thread = getattr(self, "_stop_thread", None)
        if thread is None:
            return
        if thread.is_alive():
            thread.join(timeout=0.2)
        if not thread.is_alive():
            self._stop_thread = None
            return
        old_player = self.player
        instance = getattr(self, "instance", None)
        if instance is None:
            return
        try:
            new_player = instance.media_player_new()
            new_player.video_set_mouse_input(False)
            new_player.video_set_key_input(False)
            with self._player_lock:
                self.player = new_player
        except Exception as exc:
            logger.debug("Failed replacing busy VLC player: %s", exc)
            return

        def _retire_stuck_player() -> None:
            try:
                thread.join(timeout=2.0)
                if old_player is not None:
                    if sys.platform == "win32":
                        old_player.set_hwnd(0)
                    elif sys.platform.startswith("linux"):
                        old_player.set_xwindow(0)
                    elif sys.platform == "darwin":
                        old_player.set_nsobject(0)
                    if hasattr(old_player, "release"):
                        old_player.release()
            except Exception as exc:
                logger.debug("Busy VLC player retirement skipped: %s", exc)

        retire_thread = threading.Thread(target=_retire_stuck_player, daemon=True)
        retire_thread.start()
        _resolve_vlc_runtime().register_video_cleanup_thread(retire_thread)

    def load_media(self, stream_url: str, file_name: str, auto_start: bool = True) -> None:
        """Load a new media URL into the existing VLC player for warm widget reuse."""
        if getattr(self, "_is_closed", False) or not getattr(self, "player", None):
            return
        self._is_standby = False
        self._wait_or_recreate_player()
        self._has_ended = False
        self._has_error = False
        self.is_seeking = False
        self.stuck_ticks = 0
        self.seek_wait_ticks = 0
        self.last_time = -1
        self._pending_seek_pos = None
        self._playback_rate = 1.0
        self._volume_dirty = True
        self._controls_visible = True
        self._controls_collapsed = False
        self._track_menu_open = False
        self._media_generation = int(getattr(self, "_media_generation", 0)) + 1
        self._current_stream_url = str(stream_url or "")
        self._current_file_name = str(file_name or "Video")
        self._cleanup_subtitle_temp_dir()
        collapse_handle = getattr(self, "collapse_handle", None)
        if collapse_handle is not None:
            try:
                collapse_handle.hide()
            except RuntimeError:
                pass

        title_label = getattr(self, "title_label", None)
        if title_label is not None:
            title_label.setText(file_name)
            title_label.setToolTip(file_name)
        error_label = getattr(self, "error_label", None)
        if error_label is not None:
            error_label.hide()
        state_overlay = getattr(self, "state_overlay", None)
        if state_overlay is not None:
            state_overlay.hide()
        slider = getattr(self, "position_slider", None)
        if slider is not None:
            slider.blockSignals(True)
            slider.setValue(0)
            slider.blockSignals(False)
        time_label = getattr(self, "time_label", None)
        if time_label is not None:
            time_label.setText("00:00 / 00:00")
        speed_button = getattr(self, "speed_button", None)
        if speed_button is not None:
            speed_button.setText(self._format_speed_label(1.0))
        self._is_fullscreen = False
        if hasattr(self, "fullscreen_button"):
            _get_player_widget_cls()._update_fullscreen_button(self)

        old_media = getattr(self, "media", None)
        if old_media is not None:
            try:
                if hasattr(old_media, "release"):
                    old_media.release()
            except Exception as exc:
                logger.debug("Previous VLC media release skipped: %s", exc)
            self.media = None
        try:
            new_media = self._create_media(stream_url)
            with self._player_lock:
                self.player.set_media(new_media)
            self.media = new_media
        except Exception as exc:
            logger.error("Failed loading VLC media: %s", exc, exc_info=True)
            return

        self._attach_app_event_filter()
        self._rebind_overlay_owners()
        _get_player_widget_cls()._update_play_button_icon(self)
        loading_overlay = getattr(self, "loading_overlay", None)
        if loading_overlay is not None:
            try:
                loading_overlay.update_position()
                loading_overlay.show()
            except RuntimeError:
                pass
        if auto_start:
            self.start_playback()

    def reset_for_reuse(self) -> None:
        """Return the reusable widget to warm standby without releasing its VLC player."""
        if getattr(self, "_is_closed", False) or getattr(self, "_is_standby", False):
            return
        self._is_standby = True
        for timer_attr in ("ui_timer", "hide_timer", "_seek_debounce_timer"):
            timer = getattr(self, timer_attr, None)
            if timer is not None:
                timer.stop()
        for attr, entry in list(getattr(self, "_bar_animations", {}).items()):
            try:
                anim = entry[1] if isinstance(entry, tuple) else entry
                anim.stop()
            except Exception as exc:
                logger.debug("Failed stopping bar animation %s during reset: %s", attr, exc)
        self.hide_overlays()
        self._detach_app_event_filter()
        self._cleanup_subtitle_temp_dir()
        self._cleanup_subtitle_temp_dir()
        self._controls_collapsed = False
        self._media_generation = int(getattr(self, "_media_generation", 0)) + 1
        player = getattr(self, "player", None)
        media = getattr(self, "media", None)
        self.media = None
        self.is_playing = False
        self.is_seeking = False
        self.stuck_ticks = 0
        _get_player_widget_cls()._update_play_button_icon(self)
        if player is not None:
            self._spawn_player_stop(player, media)
        elif media is not None and hasattr(media, "release"):
            try:
                media.release()
            except Exception as exc:
                logger.debug("Standby VLC media release skipped: %s", exc)
        self.closed.emit()

    def start_playback(self) -> None:
        """Attach native window handle and start playback once parented inside MainWindow."""
        if getattr(self, "_is_closed", False) or not getattr(self, "player", None):
            return
        self._wait_or_recreate_player()
        self._attach_app_event_filter()
        self._rebind_overlay_owners()
        if sys.platform.startswith('linux'):
            self.player.set_xwindow(self.video_frame.winId())
        elif sys.platform == "win32":
            self.player.set_hwnd(int(self.video_frame.winId()))
        elif sys.platform == "darwin":
            self.player.set_nsobject(int(self.video_frame.winId()))
        self._apply_audio_settings()
        self.play()

    def play(self):
        if not getattr(self, "player", None) or getattr(self, "_is_closed", False):
            return
        if getattr(self, "_has_ended", False) or getattr(self, "_has_error", False):
            try:
                self.player.stop()
            except Exception as exc:
                logger.debug("Player stop before replay skipped: %s", exc)
            self._has_ended = False
            self._has_error = False
            self.stuck_ticks = 0
            self.last_time = -1
            self._volume_dirty = True
            err_lbl = getattr(self, "error_label", None)
            if err_lbl is not None:
                err_lbl.hide()
        self.player.play()
        if hasattr(self.player, "set_rate") and abs(float(getattr(self, "_playback_rate", 1.0)) - 1.0) > 1e-6:
            try:
                self.player.set_rate(float(self._playback_rate))
            except Exception as exc:
                logger.debug("Re-applying playback rate skipped: %s", exc)
        self.ui_timer.start()
        self.is_playing = True
        _get_player_widget_cls()._update_play_button_icon(self)
        self.hide_timer.start()

    def pause(self):
        if hasattr(self.player, "set_pause"):
            self.player.set_pause(1)
        else:
            self.player.pause()
        self.is_playing = False
        _get_player_widget_cls()._update_play_button_icon(self)
        self.show_controls()

    def pause_for_background(self) -> bool:
        """Pause active video playback and hide floating overlays when minimizing window to tray."""
        was_playing = bool(getattr(self, "is_playing", False))
        if was_playing:
            self.pause()
        self.hide_overlays()
        return was_playing

    def toggle_play(self):
        if self.is_playing:
            self.pause()
        else:
            self.play()
        self.state_overlay.show_state(self.is_playing)

    def set_position(self, position):
        self.player.set_position(position / 1000.0)
        self.show_controls()
        
        self.is_seeking = True
        self.stuck_ticks = 0
        self.seek_wait_ticks = 0

    def update_ui(self):
        if not getattr(self, "player", None) or getattr(self, "_is_closed", False):
            return
        state = self.player.get_state()
        vlc = _resolve_load_vlc_module()

        if state == vlc.State.Ended:
            self.is_playing = False
            self._has_ended = True
            self.is_seeking = False
            self.stuck_ticks = 0
            if getattr(self, "loading_overlay", None) is not None and not self.loading_overlay.isHidden():
                self.loading_overlay.hide()
            if getattr(self, "_controls_collapsed", False):
                self.set_controls_collapsed(False, show_osd=False)
            self.show_controls()
            if getattr(self, "hide_timer", None) is not None:
                self.hide_timer.stop()
            _get_player_widget_cls()._update_play_button_icon(self)
            length_ms = self.player.get_length()
            if length_ms > 0:
                self.position_slider.blockSignals(True)
                self.position_slider.setValue(self.position_slider.maximum())
                self.position_slider.blockSignals(False)
                total_str = self.format_time(length_ms)
                self.time_label.setText(f"{total_str} / {total_str}")
            return

        if state == vlc.State.Error:
            self.is_playing = False
            self._has_error = True
            self.is_seeking = False
            self.stuck_ticks = 0
            if getattr(self, "loading_overlay", None) is not None and not self.loading_overlay.isHidden():
                self.loading_overlay.hide()
            if getattr(self, "_controls_collapsed", False):
                self.set_controls_collapsed(False, show_osd=False)
            self.show_controls()
            if getattr(self, "hide_timer", None) is not None:
                self.hide_timer.stop()
            _get_player_widget_cls()._update_play_button_icon(self)
            err_lbl = getattr(self, "error_label", None)
            if err_lbl is not None:
                err_lbl.setText(
                    get_localized_text("native.video_error", "Video playback failed. Please try again.")
                )
                err_lbl.show()
            return

        if state == vlc.State.Stopped and getattr(self, "is_playing", False) and not getattr(self, "is_seeking", False):
            self.is_playing = False
            self.stuck_ticks = 0
            if getattr(self, "loading_overlay", None) is not None and not self.loading_overlay.isHidden():
                self.loading_overlay.hide()
            self.show_controls()
            if getattr(self, "hide_timer", None) is not None:
                self.hide_timer.stop()
            _get_player_widget_cls()._update_play_button_icon(self)
            return

        if state == vlc.State.Playing and getattr(self, "_volume_dirty", False):
            self._apply_audio_settings()

        if state == vlc.State.Playing:
            self.refresh_track_menus()

        current_time = self.player.get_time()
        
        time_changed = (current_time != getattr(self, 'last_time', -1))
        
        # Check if video is stuck (time is not changing while it should be playing)
        if self.is_playing and not time_changed:
            self.stuck_ticks = getattr(self, 'stuck_ticks', 0) + 1
        else:
            self.stuck_ticks = 0
            
        self.last_time = current_time

        # If stuck for > 2 ticks (400ms) and playing, it's buffering!
        is_stuck = self.is_playing and self.stuck_ticks > 2
        
        if getattr(self, 'is_seeking', False):
            self.seek_wait_ticks = getattr(self, 'seek_wait_ticks', 0) + 1
            # Must wait at least 400ms (2 ticks), must not be stuck, must be Playing, and time must actually advance
            if self.seek_wait_ticks > 2 and not is_stuck and state == vlc.State.Playing and time_changed:
                self.is_seeking = False

        is_active = self._is_player_window_active()
        
        if not is_active and not self.state_overlay.isHidden():
            self.state_overlay.hide()

        if state in [vlc.State.Opening, vlc.State.Buffering] or getattr(self, 'is_seeking', False) or is_stuck:
            if self.loading_overlay.isHidden() and self.isVisible() and is_active:
                self.loading_overlay.update_position()
                self.loading_overlay.show()
            elif not is_active and not self.loading_overlay.isHidden():
                self.loading_overlay.hide()
                
            self.show_controls()
            self.hide_timer.stop()
        else:
            if not self.loading_overlay.isHidden():
                self.loading_overlay.hide()
                self.hide_timer.start()
        
        if not self.is_playing:
            return
            
        pos = self.player.get_position()
        if pos >= 0 and not self.position_slider.isSliderDown():
            self.position_slider.blockSignals(True)
            self.position_slider.setValue(int(pos * 1000))
            self.position_slider.blockSignals(False)
        
        time_ms = self.player.get_time()
        length_ms = self.player.get_length()
        if time_ms >= 0 and length_ms > 0 and not self.position_slider.isSliderDown():
            self.time_label.setText(f"{self.format_time(time_ms)} / {self.format_time(length_ms)}")

    def format_time(self, ms):
        s = round(ms / 1000)
        m, s = divmod(s, 60)
        h, m = divmod(m, 60)
        if h > 0:
            return f"{h:02d}:{m:02d}:{s:02d}"
        return f"{m:02d}:{s:02d}"

    def close_player(self, *, destroy: bool = True):
        """Destroy the video player, or reset to warm standby when destroy=False."""
        if not destroy:
            self.reset_for_reuse()
            return
        if getattr(self, "_is_closed", False):
            return
        self._is_closed = True

        self._detach_app_event_filter()
        self._cleanup_subtitle_temp_dir()
            
        for timer_attr in ("ui_timer", "hide_timer", "_seek_debounce_timer"):
            timer = getattr(self, timer_attr, None)
            if timer is not None:
                timer.stop()

        for attr, entry in list(getattr(self, "_bar_animations", {}).items()):
            try:
                anim = entry[1] if isinstance(entry, tuple) else entry
                anim.stop()
                # Break the C++ signal -> lambda -> self cycle so the widget can be collected.
                anim.finished.disconnect()
            except Exception as exc:
                logger.debug("Failed stopping bar animation %s during close: %s", attr, exc)
        self._bar_animations: dict[Any, Any] = {}
        self._bar_fade_direction: dict[Any, Any] = {}

        for overlay_attr in (
            "top_bar",
            "bottom_bar",
            "time_preview_label",
            "loading_overlay",
            "state_overlay",
            "collapse_handle",
            "osd_overlay",
        ):
            overlay = getattr(self, overlay_attr, None)
            if overlay is not None:
                setattr(self, overlay_attr, None)
                try:
                    overlay.close()
                    overlay.deleteLater()
                except RuntimeError:
                    pass
        
        player = self.player
        instance = self.instance
        media = self.media
        
        self.player = None
        self.instance = None
        self.media = None
        
        owns_instance = not _resolve_vlc_runtime().is_shared_video_instance(instance)

        def _cleanup_vlc(p, i, m, owns_inst):
            try:
                if p is not None:
                    if sys.platform.startswith('linux'):
                        p.set_xwindow(0)
                    elif sys.platform == "win32":
                        p.set_hwnd(0)
                    elif sys.platform == "darwin":
                        p.set_nsobject(0)

                    p.stop()
                    if hasattr(p, "release"):
                        p.release()
                if m is not None and hasattr(m, "release"):
                    m.release()
                if owns_inst and i is not None and hasattr(i, "release"):
                    i.release()
            except Exception as e:
                logger.error(f"Error releasing VLC resources: {e}")

        cleanup_thread = threading.Thread(target=_cleanup_vlc, args=(player, instance, media, owns_instance))
        cleanup_thread.daemon = True
        cleanup_thread.start()
        _resolve_vlc_runtime().register_video_cleanup_thread(cleanup_thread)

        self.closed.emit()
