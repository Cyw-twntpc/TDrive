"""Native system tray icon with live transfer status, music playback controls, and window restoration."""

import logging
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from PySide6.QtCore import QObject, Signal
from PySide6.QtGui import QAction, QIcon
from PySide6.QtWidgets import QMenu, QSystemTrayIcon

from core_app.core.settings_manager import SettingsManager, get_localized_text
from core_app.core.utils import get_resource_path

logger = logging.getLogger(__name__)


def _truncate_label(text: str, max_len: int = 36) -> str:
    """Clamp long track or status names for compact tray menu display."""
    clean = str(text or "").strip()
    if len(clean) <= max_len:
        return clean
    return clean[: max_len - 1] + "…"


class SystemTrayManager(QObject):
    """Manages the persistent OS tray icon, dynamic context menu, and single-click restore."""

    menu_about_to_show = Signal()
    open_requested = Signal()
    view_transfers_requested = Signal()
    toggle_transfers_requested = Signal(str)
    audio_action_requested = Signal(str)
    exit_requested = Signal()

    def __init__(
        self,
        icon_path: Optional[str] = None,
        state_provider: Optional[Callable[[], Dict[str, Any]]] = None,
        parent=None,
    ):
        super().__init__(parent)
        self._state_provider = state_provider
        self._notified_minimized_once = False
        self._pending_transfer_action = "idle"
        self._tray_available = bool(QSystemTrayIcon.isSystemTrayAvailable())
        self._tray_icon: Optional[QSystemTrayIcon] = None
        self._menu: Optional[QMenu] = None

        self._open_action: Optional[QAction] = None
        self._transfers_action: Optional[QAction] = None
        self._toggle_transfers_action: Optional[QAction] = None
        self._music_menu: Optional[QMenu] = None
        self._music_status_action: Optional[QAction] = None
        self._music_toggle_action: Optional[QAction] = None
        self._music_prev_action: Optional[QAction] = None
        self._music_next_action: Optional[QAction] = None
        self._music_studio_action: Optional[QAction] = None
        self._exit_action: Optional[QAction] = None

        if not self._tray_available:
            logger.info("System tray is unavailable in this environment; tray icon disabled.")
            return

        resolved_icon = Path(icon_path) if icon_path else get_resource_path("web/icon.ico")
        tray = QSystemTrayIcon(QIcon(str(resolved_icon)), self)
        tray.setToolTip("TDrive")
        tray.activated.connect(self._on_activated)

        menu = QMenu()
        menu.aboutToShow.connect(self.menu_about_to_show.emit)
        menu.aboutToShow.connect(self.refresh_state)

        self._open_action = menu.addAction("")
        self._open_action.triggered.connect(self.open_requested.emit)

        menu.addSeparator()

        self._transfers_action = menu.addAction("")
        self._transfers_action.triggered.connect(self.view_transfers_requested.emit)

        self._toggle_transfers_action = menu.addAction("")
        self._toggle_transfers_action.triggered.connect(self._on_toggle_transfers_triggered)

        menu.addSeparator()

        self._music_menu = menu.addMenu("")
        self._music_status_action = self._music_menu.addAction("")
        self._music_status_action.setEnabled(False)
        self._music_menu.addSeparator()

        self._music_toggle_action = self._music_menu.addAction("")
        self._music_toggle_action.triggered.connect(lambda: self.audio_action_requested.emit("toggle"))

        self._music_prev_action = self._music_menu.addAction("")
        self._music_prev_action.triggered.connect(lambda: self.audio_action_requested.emit("prev"))

        self._music_next_action = self._music_menu.addAction("")
        self._music_next_action.triggered.connect(lambda: self.audio_action_requested.emit("next"))

        self._music_menu.addSeparator()
        self._music_studio_action = self._music_menu.addAction("")
        self._music_studio_action.triggered.connect(lambda: self.audio_action_requested.emit("open_studio"))

        menu.addSeparator()

        self._exit_action = menu.addAction("")
        self._exit_action.triggered.connect(self.exit_requested.emit)

        tray.setContextMenu(menu)
        self._tray_icon = tray
        self._menu = menu
        self.refresh_labels()
        self.refresh_state()

    def is_available(self) -> bool:
        """Return True if an OS system tray is available and initialized."""
        return self._tray_available and self._tray_icon is not None

    def show(self) -> None:
        """Display the tray icon if available."""
        if self._tray_icon is not None:
            self._tray_icon.show()

    def hide(self) -> None:
        """Hide the tray icon and close any open context menu before application exit."""
        if self._menu is not None:
            self._menu.close()
        if self._tray_icon is not None:
            self._tray_icon.hide()

    def cleanup(self) -> None:
        """Hide tray icon and schedule unparented context menu deletion on exit."""
        self.hide()
        if self._tray_icon is not None:
            self._tray_icon.setContextMenu(None)  # type: ignore[arg-type]
        if self._menu is not None:
            self._menu.deleteLater()
            self._menu = None

    def set_state_provider(self, provider: Optional[Callable[[], Dict[str, Any]]]) -> None:
        """Attach or replace the runtime state callback queried whenever the tray menu opens."""
        self._state_provider = provider
        self.refresh_state()

    def _on_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self.open_requested.emit()

    def _on_toggle_transfers_triggered(self) -> None:
        if self._pending_transfer_action in ("pause_all", "resume_all"):
            self.toggle_transfers_requested.emit(self._pending_transfer_action)

    def refresh_labels(self) -> None:
        """Refresh static localized menu item texts after initialization or language switch."""
        if not self.is_available():
            return
        if self._open_action is not None:
            self._open_action.setText(get_localized_text("native.tray_open", "Open TDrive"))
        if self._music_menu is not None:
            self._music_menu.setTitle(get_localized_text("native.tray_music_menu", "Music Playback"))
        if self._music_prev_action is not None:
            self._music_prev_action.setText(get_localized_text("native.tray_music_prev", "Previous Track"))
        if self._music_next_action is not None:
            self._music_next_action.setText(get_localized_text("native.tray_music_next", "Next Track"))
        if self._music_studio_action is not None:
            self._music_studio_action.setText(get_localized_text("native.tray_music_open_studio", "Open Music Studio"))
        if self._exit_action is not None:
            self._exit_action.setText(get_localized_text("native.tray_exit", "Quit TDrive"))
        self.refresh_state()

    def refresh_state(self) -> None:
        """Refresh dynamic transfer counts and audio playback controls from state_provider."""
        if not self.is_available():
            return

        state: Dict[str, Any] = {}
        if self._state_provider is not None:
            try:
                state = self._state_provider() or {}
            except Exception as exc:
                logger.debug("Tray state_provider failed: %s", exc)

        is_logged_in = bool(state.get("is_logged_in", False))
        transfers = state.get("transfers") or {}
        active_count = int(transfers.get("active", 0) or 0)
        paused_count = int(transfers.get("paused", 0) or 0)

        if self._transfers_action is not None:
            self._transfers_action.setEnabled(is_logged_in)
        if self._music_menu is not None:
            self._music_menu.setEnabled(is_logged_in)

        if active_count > 0:
            tpl = get_localized_text("native.tray_view_transfers_active", "View Transfers ({count} active)")
            if self._transfers_action is not None:
                self._transfers_action.setText(tpl.replace("{count}", str(active_count)))
            if self._toggle_transfers_action is not None:
                self._toggle_transfers_action.setText(
                    get_localized_text("native.tray_pause_transfers", "Pause All Transfers")
                )
                self._toggle_transfers_action.setEnabled(is_logged_in)
            self._pending_transfer_action = "pause_all"
        elif paused_count > 0:
            tpl = get_localized_text("native.tray_view_transfers_paused", "View Transfers ({count} paused)")
            if self._transfers_action is not None:
                self._transfers_action.setText(tpl.replace("{count}", str(paused_count)))
            if self._toggle_transfers_action is not None:
                self._toggle_transfers_action.setText(
                    get_localized_text("native.tray_resume_transfers", "Resume All Transfers")
                )
                self._toggle_transfers_action.setEnabled(is_logged_in)
            self._pending_transfer_action = "resume_all"
        else:
            if self._transfers_action is not None:
                self._transfers_action.setText(get_localized_text("native.tray_view_transfers", "View Transfers"))
            if self._toggle_transfers_action is not None:
                self._toggle_transfers_action.setText(
                    get_localized_text("native.tray_transfers_idle", "Pause / Resume Transfers (Idle)")
                )
                self._toggle_transfers_action.setEnabled(False)
            self._pending_transfer_action = "idle"

        audio = state.get("audio") or {}
        audio_state = str(audio.get("state") or "stopped").lower()
        track_name = _truncate_label(str(audio.get("file_name") or ""))
        has_track = bool(audio.get("file_id") or track_name) and audio_state != "stopped"

        if has_track and audio_state in ("playing", "opening", "buffering"):
            tpl = get_localized_text("native.tray_music_playing", "Playing: {name}")
            if self._music_status_action is not None:
                self._music_status_action.setText(tpl.replace("{name}", track_name or "..."))
            if self._music_toggle_action is not None:
                self._music_toggle_action.setText(get_localized_text("native.tray_music_pause", "Pause"))
        elif has_track and audio_state == "paused":
            tpl = get_localized_text("native.tray_music_paused", "Paused: {name}")
            if self._music_status_action is not None:
                self._music_status_action.setText(tpl.replace("{name}", track_name or "..."))
            if self._music_toggle_action is not None:
                self._music_toggle_action.setText(get_localized_text("native.tray_music_play", "Play"))
        else:
            if self._music_status_action is not None:
                self._music_status_action.setText(get_localized_text("native.tray_music_idle", "No track playing"))
            if self._music_toggle_action is not None:
                self._music_toggle_action.setText(get_localized_text("native.tray_music_play", "Play"))

        if self._music_toggle_action is not None:
            self._music_toggle_action.setEnabled(is_logged_in)
        if self._music_prev_action is not None:
            self._music_prev_action.setEnabled(is_logged_in and has_track)
        if self._music_next_action is not None:
            self._music_next_action.setEnabled(is_logged_in and has_track)
        if self._music_studio_action is not None:
            self._music_studio_action.setEnabled(is_logged_in)

    def notify_minimized_once(self) -> None:
        """Show an informational tray notification the first time the window is hidden to tray."""
        if not self.is_available() or self._notified_minimized_once or self._tray_icon is None:
            return
        if not bool(SettingsManager().get("showTrayMinimizeNotification", True)):
            return
        self._notified_minimized_once = True
        try:
            self._tray_icon.showMessage(
                "TDrive",
                get_localized_text(
                    "native.tray_minimized_msg",
                    "TDrive has been minimized to the system tray and continues running in the background.",
                ),
                QSystemTrayIcon.MessageIcon.Information,
                3000,
            )
        except Exception as exc:
            logger.debug("Tray balloon notification failed: %s", exc)
