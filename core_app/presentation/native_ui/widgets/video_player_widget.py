import sys
import logging
import threading

from PySide6.QtWidgets import (QWidget, QVBoxLayout, QHBoxLayout, QGridLayout,
                               QPushButton, QSlider, QFrame, QLabel, QToolTip, QApplication,
                               QStyle, QStyleOptionSlider, QSizePolicy, QMenu)
from PySide6.QtCore import Qt, QTimer, Signal, QEvent, QRectF, QPropertyAnimation, QVariantAnimation, QParallelAnimationGroup, QPauseAnimation, QSequentialAnimationGroup
from PySide6.QtGui import QAction, QCursor, QPainter, QColor, QPen, QPalette

from core_app.application.preview import vlc_runtime
from core_app.core.settings_manager import get_localized_text

logger = logging.getLogger(__name__)


def _load_vlc_module():
    """Delegate lazy VLC binary extraction and import to the shared runtime loader."""
    return vlc_runtime.load_vlc_module()

class LoadingSpinner(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.angle = 0
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.rotate)
        self.timer.setInterval(16)
        self.setFixedSize(60, 60)
        
    def rotate(self):
        self.angle = (self.angle + 6) % 360
        self.update()
        
    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        # Draw subtle slate ring
        pen_bg = QPen(QColor(255, 255, 255, 32), 4)
        painter.setPen(pen_bg)
        painter.drawEllipse(6, 6, 48, 48)

        # Draw spinning cerulean arc
        pen_fg = QPen(QColor(79, 134, 232, 255), 4)
        pen_fg.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(pen_fg)

        rect = QRectF(6, 6, 48, 48)
        painter.drawArc(rect, -self.angle * 16, 115 * 16)

class LoadingOverlay(QWidget):
    def __init__(self, target_widget):
        parent_win = target_widget.window() if target_widget is not None else None
        super().__init__(parent_win)
        self.target_widget = target_widget
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.Tool)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setFixedSize(172, 138)
        self.setStyleSheet(
            "QWidget { background: rgba(21, 24, 31, 0.90); border: 1px solid rgba(210, 220, 238, 0.12); border-radius: 14px; }"
        )

        layout = QVBoxLayout(self)
        layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.setSpacing(12)

        self.spinner = LoadingSpinner()
        self.spinner.setStyleSheet("background: transparent; border: none;")
        layout.addWidget(self.spinner, 0, Qt.AlignmentFlag.AlignHCenter)

        self.label = QLabel(get_localized_text("main.loading", "Loading..."))
        self.label.setStyleSheet("color: #C6CDD8; font-weight: 600; font-size: 13px; background: transparent; border: none;")
        layout.addWidget(self.label, 0, Qt.AlignmentFlag.AlignHCenter)

    def update_position(self):
        if not self.target_widget:
            return
        win = self.target_widget.window()
        if not self.target_widget.isVisible() or win is None or not win.isVisible() or win.isMinimized():
            if not self.isHidden():
                self.hide()
            return
        center = self.target_widget.mapToGlobal(self.target_widget.rect().center())
        self.move(center.x() - self.width() // 2, center.y() - self.height() // 2)
        
    def showEvent(self, event):
        self.spinner.timer.start()
        self.update_position()
        super().showEvent(event)
        
    def hideEvent(self, event):
        self.spinner.timer.stop()
        super().hideEvent(event)

class StateOverlay(QWidget):
    def __init__(self, target_widget):
        parent_win = target_widget.window() if target_widget is not None else None
        super().__init__(parent_win)
        self.target_widget = target_widget
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.Tool)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setFixedSize(140, 140)
        self.setStyleSheet(
            "QWidget { background: rgba(21, 24, 31, 0.76); border: 1px solid rgba(210, 220, 238, 0.14); border-radius: 70px; }"
        )

        layout = QVBoxLayout(self)
        layout.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.icon_label = QLabel()
        self.icon_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._update_style(52)
        layout.addWidget(self.icon_label, 0, Qt.AlignmentFlag.AlignHCenter)

        self.opacity_group = QSequentialAnimationGroup(self)
        self.pause_anim = QPauseAnimation(360)
        self.fade_anim = QPropertyAnimation(self, b"windowOpacity")
        self.fade_anim.setDuration(260)
        self.fade_anim.setStartValue(1.0)
        self.fade_anim.setEndValue(0.0)
        self.opacity_group.addAnimation(self.pause_anim)
        self.opacity_group.addAnimation(self.fade_anim)

        self.font_anim = QVariantAnimation(self)
        self.font_anim.setDuration(140)
        self.font_anim.setStartValue(42)
        self.font_anim.setEndValue(54)
        self.font_anim.valueChanged.connect(self._update_style)

        self.animation_group = QParallelAnimationGroup(self)
        self.animation_group.addAnimation(self.opacity_group)
        self.animation_group.addAnimation(self.font_anim)
        self.animation_group.finished.connect(self.hide)

    def _update_style(self, size):
        self.icon_label.setStyleSheet(
            f"color: rgba(208, 215, 226, 235); font-size: {size}px; font-weight: bold; background: transparent; border: none;"
        )

    def update_position(self):
        if not self.target_widget:
            return
        win = self.target_widget.window()
        if not self.target_widget.isVisible() or win is None or not win.isVisible() or win.isMinimized():
            if not self.isHidden():
                self.hide()
            return
        center = self.target_widget.mapToGlobal(self.target_widget.rect().center())
        self.move(center.x() - self.width() // 2, center.y() - self.height() // 2)

    def show_state(self, is_playing):
        if not self.target_widget:
            return
        win = self.target_widget.window()
        if not self.target_widget.isVisible() or win is None or not win.isVisible() or win.isMinimized():
            return
        if is_playing:
            self.icon_label.setText("►")
        else:
            self.icon_label.setText("❚❚")
            
        self.update_position()
        self.setWindowOpacity(1.0)
        self.show()
        
        self.animation_group.stop()
        self.animation_group.start()

class VideoPlayerWidget(QWidget):
    closed = Signal()
    _saved_volume: int = 100
    _saved_muted: bool = False

    def __init__(self, stream_url: str, file_name: str = "Video", auto_start: bool = True):
        super().__init__()
        self._is_closed = False
        self._has_ended = False
        self._has_error = False
        self._volume_dirty = True
        self._target_volume = int(self._saved_volume)
        self.is_muted = bool(self._saved_muted)
        self.previous_volume = max(1, self._target_volume) if self._target_volume > 0 else 100
        self._pending_seek_pos = None
        self._seek_debounce_timer = QTimer(self)
        self._seek_debounce_timer.setSingleShot(True)
        self._seek_debounce_timer.setInterval(150)
        self._seek_debounce_timer.timeout.connect(self._commit_pending_seek)

        self._apply_base_styles()
        self._init_video_surface()
        self._build_top_bar(file_name)
        self._build_bottom_bar()
        self.layout.addWidget(self.top_bar, 0, 0, Qt.AlignmentFlag.AlignTop)
        self.layout.addWidget(self.bottom_bar, 0, 0, Qt.AlignmentFlag.AlignBottom)
        self._install_interaction_filters()
        self._init_vlc_player(stream_url, auto_start=auto_start)

    def _apply_base_styles(self) -> None:
        """Apply root Obsidian Slate cinema surface and tooltip stylesheets."""
        self.setStyleSheet("""
            VideoPlayerWidget { background-color: #0B0E14; }
            QToolTip {
                color: #C6CDD8;
                background-color: rgba(28, 32, 41, 242);
                border: 1px solid rgba(210, 220, 238, 36);
                padding: 5px 9px;
                border-radius: 6px;
                font-family: 'Segoe UI Variable', 'Segoe UI', sans-serif;
            }
        """)

    def _init_video_surface(self) -> None:
        """Create the native video frame, loading/state overlays, and time preview."""
        self.layout = QGridLayout(self)
        self.layout.setContentsMargins(0, 0, 0, 0)
        self.layout.setSpacing(0)

        self.video_frame = QFrame()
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

        self.layout.addWidget(self.video_frame, 0, 0)

        self.loading_overlay = LoadingOverlay(self.video_frame)
        self.state_overlay = StateOverlay(self.video_frame)
        self.is_seeking = False
        self.stuck_ticks = 0
        self.last_time = -1

        self.time_preview_label = QLabel(self)
        self.time_preview_label.setStyleSheet(
            "background-color: rgba(28, 32, 41, 238); color: #C6CDD8; border: 1px solid rgba(210, 220, 238, 32); padding: 4px 8px; border-radius: 6px; font-size: 12px; font-weight: 600;"
        )
        self.time_preview_label.hide()

    def _build_top_bar(self, file_name: str) -> None:
        """Build the overlay header displaying the title and close button."""
        self.top_bar = QWidget()
        self.top_bar.setStyleSheet(
            "background-color: rgba(21, 24, 31, 228); border-bottom: 1px solid rgba(210, 220, 238, 18);"
        )
        self.top_layout = QHBoxLayout(self.top_bar)
        self.top_layout.setContentsMargins(20, 10, 20, 10)

        self.title_label = QLabel(file_name)
        self.title_label.setToolTip(file_name)
        self.title_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.title_label.setStyleSheet("color: #C6CDD8; font-weight: 600; font-size: 14px; background: transparent; border: none;")

        self.error_label = QLabel()
        self.error_label.setStyleSheet(
            "color: #FECACA; background: rgba(225, 29, 72, 0.25); "
            "border: 1px solid rgba(251, 113, 133, 0.45); border-radius: 6px; "
            "padding: 3px 10px; font-size: 12px; font-weight: 600;"
        )
        self.error_label.hide()

        self.close_button = QPushButton("✕")
        self.close_button.setToolTip(get_localized_text("native.video_back", "Back"))
        self.close_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.close_button.setFixedSize(32, 32)
        self.close_button.setStyleSheet("""
            QPushButton {
                background: rgba(210, 220, 238, 0.08);
                color: #C6CDD8;
                font-size: 15px;
                border: 1px solid rgba(210, 220, 238, 0.12);
                border-radius: 8px;
            }
            QPushButton:hover {
                background: rgba(225, 29, 72, 0.85);
                border-color: rgba(251, 113, 133, 0.5);
                color: #E6ECF5;
            }
        """)
        self.close_button.clicked.connect(self.close_player)
        self.top_layout.addWidget(self.title_label, 1)
        self.top_layout.addWidget(self.error_label)
        self.top_layout.addWidget(self.close_button)

    def _build_bottom_bar(self) -> None:
        """Build transport controls: play/pause, seek slider, clock, and volume."""
        self.bottom_bar = QWidget()
        self.bottom_bar.setStyleSheet(
            "background-color: rgba(21, 24, 31, 228); border-top: 1px solid rgba(210, 220, 238, 18);"
        )
        self.bottom_layout = QHBoxLayout(self.bottom_bar)
        self.bottom_layout.setContentsMargins(20, 10, 20, 10)
        self.bottom_layout.setSpacing(12)

        self.play_icon = "►"
        self.pause_icon = "❚❚"

        self.play_button = QPushButton(self.pause_icon)
        self.play_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.play_button.setFixedSize(36, 36)
        self.play_button.setStyleSheet("""
            QPushButton {
                background: #4F86E8;
                color: #E6ECF5;
                font-size: 13px;
                border: none;
                border-radius: 18px;
            }
            QPushButton:hover {
                background: #6496EE;
            }
        """)
        self.play_button.clicked.connect(self.toggle_play)
        self.bottom_layout.addWidget(self.play_button)

        self.position_slider = QSlider(Qt.Orientation.Horizontal)
        self.position_slider.setMouseTracking(True)
        self.position_slider.setMaximum(1000)
        self.position_slider.setCursor(Qt.CursorShape.PointingHandCursor)
        self.position_slider.setStyleSheet("""
            QSlider { background: transparent; border: none; height: 24px; }
            QSlider::groove:horizontal {
                border: none; height: 4px; background: rgba(210, 220, 238, 0.18); border-radius: 2px;
            }
            QSlider::sub-page:horizontal {
                background: #4F86E8; border-radius: 2px;
            }
            QSlider::handle:horizontal {
                background: #D0D7E2; border: 2px solid #4F86E8; width: 12px; height: 12px; margin: -5px 0; border-radius: 7px;
            }
            QSlider::handle:horizontal:hover {
                background: #E6ECF5;
            }
        """)
        self.position_slider.sliderMoved.connect(self.handle_time_drag)
        self.position_slider.sliderReleased.connect(self._commit_pending_seek)
        self.bottom_layout.addWidget(self.position_slider)

        self.time_label = QLabel("00:00 / 00:00")
        self.time_label.setFixedWidth(118)
        self.time_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.time_label.setStyleSheet("color: #909AA8; font-family: 'Consolas', monospace; font-size: 12.5px; background: transparent; border: none;")
        self.bottom_layout.addWidget(self.time_label)

        self.volume_button = QPushButton("🔇" if self.is_muted else "🔊")
        self.volume_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.volume_button.setFixedSize(32, 32)
        self.volume_button.setStyleSheet("""
            QPushButton {
                background: transparent;
                color: #C6CDD8;
                font-size: 15px;
                border: none;
                border-radius: 8px;
            }
            QPushButton:hover {
                background: rgba(210, 220, 238, 0.10);
            }
        """)
        self.volume_button.clicked.connect(self.toggle_mute)
        self.bottom_layout.addWidget(self.volume_button)

        self.volume_slider = QSlider(Qt.Orientation.Horizontal)
        self.volume_slider.setFixedWidth(84)
        self.volume_slider.setRange(0, 100)
        self.volume_slider.setValue(0 if self.is_muted else self._target_volume)
        self.volume_slider.setCursor(Qt.CursorShape.PointingHandCursor)
        self.volume_slider.setStyleSheet("""
            QSlider { background: transparent; border: none; height: 22px; }
            QSlider::groove:horizontal {
                border: none; height: 4px; background: rgba(210, 220, 238, 0.18); border-radius: 2px;
            }
            QSlider::sub-page:horizontal {
                background: #4F86E8; border-radius: 2px;
            }
            QSlider::handle:horizontal {
                background: #D0D7E2; border: 2px solid #4F86E8; width: 10px; height: 10px; margin: -4px 0; border-radius: 6px;
            }
            QSlider::handle:horizontal:hover {
                background: #E6ECF5;
            }
        """)
        self.volume_slider.sliderMoved.connect(self.handle_volume_drag)
        self.bottom_layout.addWidget(self.volume_slider)

        track_btn_style = """
            QPushButton {
                background: rgba(210, 220, 238, 0.08);
                color: #C6CDD8;
                font-size: 11.5px;
                font-weight: 600;
                border: 1px solid rgba(210, 220, 238, 0.14);
                border-radius: 7px;
                padding: 3px 8px;
            }
            QPushButton:hover {
                background: rgba(79, 134, 232, 0.25);
                border-color: rgba(79, 134, 232, 0.55);
                color: #E6ECF5;
            }
        """
        self._track_menu_open = False
        self.audio_track_button = QPushButton(get_localized_text("native.video_audio_track", "Audio"))
        self.audio_track_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.audio_track_button.setStyleSheet(track_btn_style)
        self.audio_track_button.clicked.connect(self._show_audio_track_menu)
        self.audio_track_button.hide()
        self.bottom_layout.addWidget(self.audio_track_button)

        self.subtitle_track_button = QPushButton(get_localized_text("native.video_subtitle_track", "CC"))
        self.subtitle_track_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.subtitle_track_button.setStyleSheet(track_btn_style)
        self.subtitle_track_button.clicked.connect(self._show_subtitle_track_menu)
        self.subtitle_track_button.hide()
        self.bottom_layout.addWidget(self.subtitle_track_button)

    @staticmethod
    def _decode_track_descriptions(raw_tracks) -> list[tuple[int, str]]:
        """Normalize libVLC (track_id, name_bytes) tuples into [(id, str_label)]."""
        tracks: list[tuple[int, str]] = []
        for entry in raw_tracks or []:
            if not isinstance(entry, (list, tuple)) or len(entry) < 2:
                continue
            tid = int(entry[0])
            raw_label = entry[1]
            label = raw_label.decode("utf-8", errors="replace") if isinstance(raw_label, (bytes, bytearray)) else str(raw_label or "")
            tracks.append((tid, label or f"Track {tid}"))
        return tracks

    def refresh_track_menus(self) -> None:
        """Update Audio and Subtitle selector button visibility based on active VLC track lists."""
        player = getattr(self, "player", None)
        if not player:
            return
        try:
            audio_tracks = self._decode_track_descriptions(player.audio_get_track_description())
            active_audio = [t for t in audio_tracks if t[0] >= 0]
            self.audio_track_button.setVisible(len(active_audio) > 1)
        except Exception:
            self.audio_track_button.hide()

        try:
            spu_tracks = self._decode_track_descriptions(player.video_get_spu_description())
            active_spu = [t for t in spu_tracks if t[0] >= 0]
            self.subtitle_track_button.setVisible(len(active_spu) > 0)
        except Exception:
            self.subtitle_track_button.hide()

    def _build_track_menu(self, tracks: list[tuple[int, str]], current_id: int, on_select) -> QMenu:
        menu = QMenu(self)
        menu.setStyleSheet("""
            QMenu {
                background-color: #1C2029;
                color: #C6CDD8;
                border: 1px solid rgba(210, 220, 238, 0.18);
                border-radius: 8px;
                padding: 4px;
            }
            QMenu::item {
                padding: 6px 14px;
                border-radius: 5px;
            }
            QMenu::item:selected {
                background-color: rgba(79, 134, 232, 0.28);
                color: #E6ECF5;
            }
        """)
        for tid, label in tracks:
            act = QAction(label, menu)
            act.setCheckable(True)
            act.setChecked(tid == current_id)
            act.triggered.connect(lambda _checked=False, selected_id=tid: on_select(selected_id))
            menu.addAction(act)
        return menu

    def _show_audio_track_menu(self) -> None:
        player = getattr(self, "player", None)
        if not player:
            return
        tracks = self._decode_track_descriptions(player.audio_get_track_description())
        if not tracks:
            return
        current = int(player.audio_get_track()) if hasattr(player, "audio_get_track") else -1
        menu = self._build_track_menu(tracks, current, self.select_audio_track)
        self._track_menu_open = True
        try:
            menu.exec(self.audio_track_button.mapToGlobal(self.audio_track_button.rect().topLeft()))
        finally:
            self._track_menu_open = False

    def _show_subtitle_track_menu(self) -> None:
        player = getattr(self, "player", None)
        if not player:
            return
        tracks = self._decode_track_descriptions(player.video_get_spu_description())
        if not tracks:
            return
        current = int(player.video_get_spu()) if hasattr(player, "video_get_spu") else -1
        menu = self._build_track_menu(tracks, current, self.select_subtitle_track)
        self._track_menu_open = True
        try:
            menu.exec(self.subtitle_track_button.mapToGlobal(self.subtitle_track_button.rect().topLeft()))
        finally:
            self._track_menu_open = False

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
        if QApplication.instance():
            QApplication.instance().installEventFilter(self)

        self.hide_timer = QTimer(self)
        self.hide_timer.setInterval(3000)
        self.hide_timer.timeout.connect(self.hide_controls)
        self.hide_timer.start()

    def _init_vlc_player(self, stream_url: str, auto_start: bool = True) -> None:
        """Bind libVLC instance to the native window surface and optionally start playback."""
        vlc = _load_vlc_module()
        if not hasattr(self, 'instance') or self.instance is None:
            self.instance = vlc_runtime.get_shared_video_instance(vlc)
            self.player = self.instance.media_player_new()

        self.player.video_set_mouse_input(False)
        self.player.video_set_key_input(False)

        self.media = self.instance.media_new(stream_url)
        self.player.set_media(self.media)

        self.ui_timer = QTimer(self)
        self.ui_timer.setInterval(200)
        self.ui_timer.timeout.connect(self.update_ui)

        self.is_playing = False
        if auto_start:
            self.start_playback()

    def start_playback(self) -> None:
        """Attach native window handle and start playback once parented inside MainWindow."""
        if getattr(self, "_is_closed", False) or not getattr(self, "player", None):
            return
        if sys.platform.startswith('linux'):
            self.player.set_xwindow(self.video_frame.winId())
        elif sys.platform == "win32":
            self.player.set_hwnd(int(self.video_frame.winId()))
        elif sys.platform == "darwin":
            self.player.set_nsobject(int(self.video_frame.winId()))
        self._apply_audio_settings()
        self.play()

    def sync_overlay_positions(self) -> None:
        """Re-align floating loading/state overlays to the current video frame geometry."""
        for overlay_attr in ("loading_overlay", "state_overlay"):
            overlay = getattr(self, overlay_attr, None)
            if overlay is not None and hasattr(overlay, "update_position"):
                overlay.update_position()

    def hide_overlays(self) -> None:
        """Hide any floating loading or state overlays."""
        for overlay_attr in ("loading_overlay", "state_overlay"):
            overlay = getattr(self, overlay_attr, None)
            if overlay is not None:
                try:
                    overlay.hide()
                except Exception as exc:
                    logger.debug("Failed hiding video %s: %s", overlay_attr, exc)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.loading_overlay.update_position()
        self.state_overlay.update_position()
        
    def moveEvent(self, event):
        super().moveEvent(event)
        self.loading_overlay.update_position()
        self.state_overlay.update_position()
        
    def showEvent(self, event):
        super().showEvent(event)
        self.loading_overlay.update_position()
        self.state_overlay.update_position()
        if (
            getattr(self, "is_playing", False)
            and getattr(self, "last_time", -1) <= 0
            and self.window().isActiveWindow()
            and self.loading_overlay.isHidden()
        ):
            self.loading_overlay.show()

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
            self.volume_button.setText("🔊")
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
            self.volume_button.setText("🔇")

    def handle_volume_drag(self, value):
        clamped = max(0, min(100, int(value)))
        self._target_volume = clamped
        VideoPlayerWidget._saved_volume = clamped
        if clamped > 0:
            self.previous_volume = clamped
            if self.is_muted:
                self.is_muted = False
                VideoPlayerWidget._saved_muted = False
                self.volume_button.setText("🔊")
        elif not self.is_muted:
            self.is_muted = True
            VideoPlayerWidget._saved_muted = True
            self.volume_button.setText("🔇")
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
            if event.type() == QEvent.Type.MouseButtonPress:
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
                    local_pos = self.mapFromGlobal(global_pos)
                    self.time_preview_label.move(local_pos.x() - self.time_preview_label.width() // 2, local_pos.y() - 35)
                    self.time_preview_label.raise_()
                    self.time_preview_label.show()
            elif event.type() == QEvent.Type.Leave:
                self.time_preview_label.hide()
                
        if obj == self.volume_slider and event.type() == QEvent.Type.MouseButtonPress:
            if event.button() == Qt.MouseButton.LeftButton:
                w = self.volume_slider.width()
                if w > 0:
                    raw = int((event.position().x() / w) * self.volume_slider.maximum())
                    val = max(0, min(self.volume_slider.maximum(), raw))
                    self.volume_slider.setValue(val)
                    self.handle_volume_drag(val)

        if obj == self.video_frame and event.type() == QEvent.Type.MouseButtonPress:
            if event.button() == Qt.MouseButton.LeftButton:
                self.toggle_play()
                return True

        if event.type() == QEvent.Type.MouseMove:
            self.show_controls()
            
        if event.type() == QEvent.Type.ApplicationDeactivate:
            if not self.loading_overlay.isHidden():
                self.loading_overlay.hide()
            if not self.state_overlay.isHidden():
                self.state_overlay.hide()
                
        if event.type() == QEvent.Type.KeyPress and self.window().isActiveWindow() and self.isVisible():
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
                self.close_player()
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

    def show_controls(self):
        self.top_bar.show()
        self.bottom_bar.show()
        self.hide_timer.start()
        self.setCursor(Qt.CursorShape.ArrowCursor)

    def _is_cursor_over_controls(self) -> bool:
        """Return True if the pointer hovers over the top/bottom bars or a slider is pressed."""
        pos = QCursor.pos()
        for bar_attr in ("top_bar", "bottom_bar"):
            bar = getattr(self, bar_attr, None)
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
            self.top_bar.hide()
            self.bottom_bar.hide()
            self.setCursor(Qt.CursorShape.BlankCursor)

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
        self.ui_timer.start()
        self.play_button.setText(self.pause_icon)
        self.is_playing = True
        self.hide_timer.start()

    def pause(self):
        if hasattr(self.player, "set_pause"):
            self.player.set_pause(1)
        else:
            self.player.pause()
        self.play_button.setText(self.play_icon)
        self.is_playing = False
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
        vlc = _load_vlc_module()

        if state == vlc.State.Ended:
            self.is_playing = False
            self._has_ended = True
            self.is_seeking = False
            self.stuck_ticks = 0
            if getattr(self, "loading_overlay", None) is not None and not self.loading_overlay.isHidden():
                self.loading_overlay.hide()
            self.show_controls()
            if getattr(self, "hide_timer", None) is not None:
                self.hide_timer.stop()
            self.play_button.setText(self.play_icon)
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
            self.show_controls()
            if getattr(self, "hide_timer", None) is not None:
                self.hide_timer.stop()
            self.play_button.setText(self.play_icon)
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
            self.play_button.setText(self.play_icon)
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

        is_active = self.window().isActiveWindow()
        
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

    def close_player(self):
        if getattr(self, "_is_closed", False):
            return
        self._is_closed = True

        app = QApplication.instance()
        if app:
            app.removeEventFilter(self)
            
        for timer_attr in ("ui_timer", "hide_timer", "_seek_debounce_timer"):
            timer = getattr(self, timer_attr, None)
            if timer is not None:
                timer.stop()

        for overlay_attr in ("loading_overlay", "state_overlay"):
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
        
        owns_instance = not vlc_runtime.is_shared_video_instance(instance)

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
        vlc_runtime.register_video_cleanup_thread(cleanup_thread)

        self.closed.emit()
