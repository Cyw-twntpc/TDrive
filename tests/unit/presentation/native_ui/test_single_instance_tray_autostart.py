"""Unit tests for single-instance mutex locking, system tray controls, video auto-pause, and Windows auto-start."""

import asyncio
import json
import sys
import types
import uuid
from unittest.mock import MagicMock, patch

import pytest
from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import QMessageBox, QSystemTrayIcon

from core_app.application.file_system.preview_cache_manager import PreviewCacheManager
from core_app.application.system import autostart_manager
from core_app.core.settings_manager import SettingsManager
from core_app.presentation.native_ui.link_handler import SingleInstanceBridge
from core_app.presentation.native_ui.tray_manager import SystemTrayManager
from core_app.presentation.native_ui.windows.main_window import MainWindow


def test_single_instance_mutex_exclusivity():
    """Verify acquire_instance_lock allows one holder per mutex name and releases on close."""
    unique_mutex = f"Local\\TDrive_Test_Mutex_{uuid.uuid4().hex}"
    primary = SingleInstanceBridge(
        server_name=f"TDrive_Srv_{uuid.uuid4().hex}",
        mutex_name=unique_mutex,
    )
    secondary = SingleInstanceBridge(
        server_name=f"TDrive_Srv_{uuid.uuid4().hex}",
        mutex_name=unique_mutex,
    )
    try:
        assert primary.acquire_instance_lock() is True
        # Re-acquiring on the same primary holder is idempotent
        assert primary.acquire_instance_lock() is True
        # Second instance cannot acquire the same lock
        assert secondary.acquire_instance_lock() is False
    finally:
        secondary.close()
        primary.close()

    # After primary closes and releases the lock, another instance can acquire it
    third = SingleInstanceBridge(
        server_name=f"TDrive_Srv_{uuid.uuid4().hex}",
        mutex_name=unique_mutex,
    )
    try:
        assert third.acquire_instance_lock() is True
    finally:
        third.close()


def test_autostart_manager_registry_and_command(monkeypatch):
    """Verify Windows HKCU Run command generation and mocked registry enable/disable/query."""
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "frozen", False, raising=False)

    src_cmd = autostart_manager.build_autostart_command(
        executable_path=r"C:\Python\python.exe",
        script_path=r"D:\TDrive\main.py",
    )
    assert 'main.py" --autostart' in src_cmd

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    frozen_cmd = autostart_manager.build_autostart_command(executable_path=r"C:\Program Files\TDrive\TDrive.exe")
    assert frozen_cmd.endswith(r'TDrive.exe" --autostart')

    assert autostart_manager.is_autostart_launch(["TDrive.exe", "--autostart"]) is True
    assert autostart_manager.is_autostart_launch(["TDrive.exe"]) is False

    reg_store = {}

    class _FakeRegKey:
        def __init__(self, path):
            self.path = path
            reg_store.setdefault(path, {})

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

    def _open_key(root, subkey, res, sam):
        full = f"{root}\\{subkey}"
        if full not in reg_store:
            raise FileNotFoundError(full)
        return _FakeRegKey(full)

    def _query_val(key, name):
        bucket = reg_store.get(key.path, {})
        if name not in bucket:
            raise FileNotFoundError(name)
        return bucket[name], 1

    def _del_val(key, name):
        bucket = reg_store.get(key.path, {})
        if name not in bucket:
            raise FileNotFoundError(name)
        del bucket[name]

    fake_winreg = types.SimpleNamespace(
        HKEY_CURRENT_USER="HKCU",
        KEY_READ=0x20019,
        KEY_SET_VALUE=0x0002,
        REG_SZ=1,
        CreateKeyEx=lambda root, subkey, res, sam: _FakeRegKey(f"{root}\\{subkey}"),
        OpenKey=_open_key,
        SetValueEx=lambda key, name, res, rtype, val: reg_store[key.path].__setitem__(name, val),
        QueryValueEx=_query_val,
        DeleteValue=_del_val,
    )
    monkeypatch.setitem(sys.modules, "winreg", fake_winreg)

    orig_set = getattr(autostart_manager, "_orig_set_autostart_enabled", autostart_manager.set_autostart_enabled)
    orig_is = getattr(autostart_manager, "_orig_is_autostart_enabled", autostart_manager.is_autostart_enabled)

    assert orig_is("TDrive") is False
    assert orig_set(True, app_name="TDrive", executable_path=r"C:\App\TDrive.exe") is True
    assert orig_is("TDrive") is True
    assert reg_store[f"HKCU\\{autostart_manager.AUTOSTART_RUN_KEY}"]["TDrive"].endswith('TDrive.exe" --autostart')

    assert orig_set(False, app_name="TDrive") is True
    assert orig_is("TDrive") is False


def test_system_tray_manager_dynamic_states(qapp):
    """Verify SystemTrayManager updates transfer counts, pause/resume toggle, and music controls."""
    if not QSystemTrayIcon.isSystemTrayAvailable():
        pytest.skip("System tray unavailable in headless runner")

    state = {
        "is_logged_in": False,
        "transfers": {"active": 0, "paused": 0, "total": 0},
        "audio": {"state": "stopped", "file_id": None, "file_name": ""},
    }
    tray = SystemTrayManager(state_provider=lambda: state)
    try:
        assert tray.is_available() is True
        assert tray._transfers_action.isEnabled() is False
        assert tray._music_menu.isEnabled() is False

        # Logged in with active transfers & playing audio
        state["is_logged_in"] = True
        state["transfers"] = {"active": 3, "paused": 0, "total": 3}
        state["audio"] = {"state": "playing", "file_id": 42, "file_name": "Ocean_Waves.flac"}
        tray.refresh_state()

        assert "3" in tray._transfers_action.text()
        assert tray._toggle_transfers_action.isEnabled() is True
        assert tray._pending_transfer_action == "pause_all"
        assert "Ocean_Waves.flac" in tray._music_status_action.text()
        assert tray._music_prev_action.isEnabled() is True
        assert tray._music_next_action.isEnabled() is True

        emitted_transfer_actions = []
        tray.toggle_transfers_requested.connect(emitted_transfer_actions.append)
        tray._toggle_transfers_action.trigger()
        assert emitted_transfer_actions == ["pause_all"]

        # Paused transfers & paused audio -> switches to resume_all
        state["transfers"] = {"active": 0, "paused": 2, "total": 2}
        state["audio"] = {"state": "paused", "file_id": 42, "file_name": "Ocean_Waves.flac"}
        tray.refresh_state()

        assert "2" in tray._transfers_action.text()
        assert tray._pending_transfer_action == "resume_all"
        tray._toggle_transfers_action.trigger()
        assert emitted_transfer_actions == ["pause_all", "resume_all"]

        # Idle transfers -> toggle disabled
        state["transfers"] = {"active": 0, "paused": 0, "total": 0}
        tray.refresh_state()
        assert tray._toggle_transfers_action.isEnabled() is False
        assert tray._pending_transfer_action == "idle"
    finally:
        tray.hide()
        tray.deleteLater()


def test_main_window_close_to_tray_and_video_pause(qapp, web_bridge):
    """Verify MainWindow hides to tray on close, pauses playing video, and exits cleanly on request_quit."""
    fake_tray = MagicMock()
    fake_tray.is_available.return_value = True

    SettingsManager().set("minimizeToTrayOnClose", True)
    win = MainWindow(web_bridge.service, web_bridge.bridge._loop, tray_manager=fake_tray)
    try:
        # 1. Closing with tray enabled hides window, pauses video, and does NOT shut down
        fake_player = MagicMock()
        win.player_widget = fake_player
        with (
            patch.object(win, "_graceful_shutdown", new_callable=MagicMock) as mock_shutdown,
            patch.object(win, "hide") as mock_hide,
        ):
            ev = QCloseEvent()
            win.closeEvent(ev)
            assert ev.isAccepted() is False
            mock_hide.assert_called_once()
            fake_player.pause_for_background.assert_called_once()
            fake_player.close_player.assert_not_called()
            fake_tray.notify_minimized_once.assert_called_once()
            mock_shutdown.assert_not_called()

        # 2. request_quit bypasses tray minimize and triggers shutdown (confirm No resets _force_quit)
        with (
            patch.object(web_bridge.service._transfer_service, "has_active_transfers", return_value=True),
            patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.No),
            patch.object(win, "bring_to_front"),
            patch.object(win, "_graceful_shutdown", new_callable=MagicMock) as mock_shutdown,
        ):
            win.request_quit()
            assert win._force_quit is False
            mock_shutdown.assert_not_called()

        # 3. request_quit with idle transfers hides tray, closes player, and runs shutdown
        fake_task = MagicMock()
        with (
            patch.object(web_bridge.service._transfer_service, "has_active_transfers", return_value=False),
            patch("asyncio.create_task", return_value=fake_task),
            patch.object(win, "_graceful_shutdown", new_callable=MagicMock) as mock_shutdown,
            patch.object(win, "hide"),
        ):
            win.request_quit()
            fake_tray.hide.assert_called_once()
            fake_player.close_player.assert_called_once()
            mock_shutdown.assert_called_once()
            web_bridge.shared_state.background_tasks.discard(fake_task)
    finally:
        win.player_widget = None
        win._is_logging_out = True
        win.close()
        win.deleteLater()


def test_bridge_save_setting_tray_autostart_and_language(web_bridge, monkeypatch):
    """Verify Bridge.save_setting persists new toggles, invokes autostart sync, and emits language_changed."""
    calls = []
    monkeypatch.setattr(autostart_manager, "set_autostart_enabled", lambda enabled: calls.append(enabled) or True)

    langs = []
    web_bridge.bridge.language_changed.connect(langs.append)

    web_bridge.bridge.save_setting("minimizeToTrayOnClose", json.dumps(False))
    assert SettingsManager().get("minimizeToTrayOnClose") is False

    web_bridge.bridge.save_setting("autoStartOnBoot", json.dumps(False))
    assert SettingsManager().get("autoStartOnBoot") is False
    assert calls == [False]

    web_bridge.bridge.save_setting("language", json.dumps("en-US"))
    assert langs == ["en-US"]


def test_video_pause_for_background_and_tray_transfer_summary(qapp, web_bridge):
    """Verify VideoPlayerWidget.pause_for_background pauses playback/overlays and TransferService summarizes counts."""
    from core_app.presentation.native_ui.widgets.video_player_widget import VideoPlayerWidget

    # 1. VideoPlayerWidget.pause_for_background (using lightweight instance stub)
    widget = VideoPlayerWidget.__new__(VideoPlayerWidget)
    widget.is_playing = True
    widget.pause = MagicMock()
    widget.loading_overlay = MagicMock()
    widget.state_overlay = MagicMock()
    assert VideoPlayerWidget.pause_for_background(widget) is True
    widget.pause.assert_called_once()
    widget.loading_overlay.hide.assert_called_once()
    widget.state_overlay.hide.assert_called_once()

    widget.is_playing = False
    widget.pause.reset_mock()
    assert VideoPlayerWidget.pause_for_background(widget) is False
    widget.pause.assert_not_called()

    # 2. TransferService.get_tray_transfer_summary
    ts = web_bridge.service._transfer_service
    with patch.object(
        ts.controller,
        "get_incomplete_transfers",
        return_value={
            "t1": {"status": "transferring"},
            "t2": {"status": "queued"},
            "t3": {"status": "paused"},
            "t4": {"status": "failed"},
            "t5": {"status": "completed"},
        },
    ):
        summary = ts.get_tray_transfer_summary()
        assert summary == {"active": 2, "paused": 2, "total": 4}


def test_background_auto_pause_video_and_audio_all_triggers(qapp, web_bridge):
    """Verify MainWindow auto-pauses video/audio when unfocused, minimized, or hidden to tray."""
    fake_tray = MagicMock()
    fake_tray.is_available.return_value = True

    settings = SettingsManager()
    settings.set("minimizeToTrayOnClose", True)
    settings.set("autoPauseVideoInBackground", True)
    settings.set("autoPauseAudioInBackground", True)

    win = MainWindow(web_bridge.service, web_bridge.bridge._loop, tray_manager=fake_tray)
    try:
        fake_player = MagicMock()
        win.player_widget = fake_player
        mock_audio = MagicMock()
        mock_audio.get_state.return_value = {"state": "playing", "file_id": 10}
        web_bridge.service.audio_player = mock_audio

        # 1. Window loses focus (not top-level active window)
        win._on_application_state_changed(Qt.ApplicationState.ApplicationInactive)
        assert fake_player.pause_for_background.call_count == 1
        assert mock_audio.dispatch_control.call_args_list[-1][0] == ("pause",)

        # Active state does NOT trigger background pause
        win._on_application_state_changed(Qt.ApplicationState.ApplicationActive)
        assert fake_player.pause_for_background.call_count == 1
        assert mock_audio.dispatch_control.call_count == 1

        # 2. Minimized WindowStateChange triggers background pause
        with patch.object(win, "isMinimized", return_value=True):
            win.changeEvent(QEvent(QEvent.Type.WindowStateChange))
        assert fake_player.pause_for_background.call_count == 2
        assert mock_audio.dispatch_control.call_count == 2

        # 3. Minimize to tray via closeEvent triggers background pause
        with patch.object(win, "hide"):
            ev = QCloseEvent()
            win.closeEvent(ev)
        assert fake_player.pause_for_background.call_count == 3
        assert mock_audio.dispatch_control.call_count == 3

        # 4. Disabling both auto-pause flags skips pausing
        settings.set("autoPauseVideoInBackground", False)
        settings.set("autoPauseAudioInBackground", False)
        win._on_application_state_changed(Qt.ApplicationState.ApplicationInactive)
        assert fake_player.pause_for_background.call_count == 3
        assert mock_audio.dispatch_control.call_count == 3
    finally:
        win.player_widget = None
        win._is_logging_out = True
        win._disconnect_app_state_signal()
        win.close()
        win.deleteLater()


def test_confirm_exit_disabled_and_tray_notify_disabled(qapp, web_bridge):
    """Verify confirmExitOnActiveTransfer=False skips exit dialog and showTrayMinimizeNotification=False skips balloon."""
    SettingsManager().set("showTrayMinimizeNotification", False)
    if QSystemTrayIcon.isSystemTrayAvailable():
        tray = SystemTrayManager()
        try:
            with patch.object(tray._tray_icon, "showMessage") as mock_msg:
                tray.notify_minimized_once()
                mock_msg.assert_not_called()
        finally:
            tray.hide()
            tray.deleteLater()

    SettingsManager().set("minimizeToTrayOnClose", False)
    SettingsManager().set("confirmExitOnActiveTransfer", False)
    win = MainWindow(web_bridge.service, web_bridge.bridge._loop)
    try:
        fake_task = MagicMock()
        with (
            patch.object(web_bridge.service._transfer_service, "has_active_transfers", return_value=True),
            patch.object(QMessageBox, "question") as mock_q,
            patch("asyncio.create_task", return_value=fake_task),
            patch.object(win, "_graceful_shutdown", new_callable=MagicMock) as mock_shutdown,
            patch.object(win, "hide"),
        ):
            ev = QCloseEvent()
            win.closeEvent(ev)
            mock_q.assert_not_called()
            mock_shutdown.assert_called_once()
            web_bridge.shared_state.background_tasks.discard(fake_task)
    finally:
        win._is_logging_out = True
        win._disconnect_app_state_signal()
        win.close()
        win.deleteLater()


def test_preview_cache_limit_setting_and_bridge(tmp_path, web_bridge):
    """Verify PreviewCacheManager.set_max_cache_size_gb clamps and Bridge updates all new settings."""
    cache = PreviewCacheManager(db_path=str(tmp_path / "test_previews.db"))
    try:
        assert cache.set_max_cache_size_gb(5) == 5
        assert cache._resolve_total_cap() == 5 * 1024 * 1024 * 1024
        assert cache.set_max_cache_size_gb(99) == 10
        assert cache.set_max_cache_size_gb(0) == 1
    finally:
        cache.close()

    web_bridge.service._preview_cache = MagicMock()
    try:
        web_bridge.bridge.save_setting("autoPauseVideoInBackground", json.dumps(False))
        web_bridge.bridge.save_setting("autoPauseAudioInBackground", json.dumps(True))
        web_bridge.bridge.save_setting("startMinimizedOnBoot", json.dumps(False))
        web_bridge.bridge.save_setting("showTrayMinimizeNotification", json.dumps(False))
        web_bridge.bridge.save_setting("confirmExitOnActiveTransfer", json.dumps(False))
        web_bridge.bridge.save_setting("previewCacheLimitGb", json.dumps(5))

        s = SettingsManager()
        assert s.get("autoPauseVideoInBackground") is False
        assert s.get("autoPauseAudioInBackground") is True
        assert s.get("startMinimizedOnBoot") is False
        assert s.get("showTrayMinimizeNotification") is False
        assert s.get("confirmExitOnActiveTransfer") is False
        assert s.get("previewCacheLimitGb") == 5
        web_bridge.service._preview_cache.set_max_cache_size_gb.assert_called_once_with(5)
    finally:
        SettingsManager().restore_defaults()


def test_p1_tray_nested_summary_and_first_boot_autostart(web_bridge, tmp_path, monkeypatch):
    """P1 2.1 & 2.5: Tray summary reads nested uploads/downloads dicts and first boot leaves autoStartOnBoot unset."""
    ts = web_bridge.service._transfer_service
    with patch.object(
        ts.controller,
        "get_incomplete_transfers",
        return_value={
            "uploads": {"u1": {"status": "transferring"}, "u2": {"status": "paused"}},
            "downloads": {"d1": {"status": "queued"}, "d2": {"status": "failed"}},
        },
    ):
        assert ts.get_tray_transfer_summary() == {"active": 2, "paused": 2, "total": 4}

    fresh_dir = tmp_path / "fresh_settings"
    sm = SettingsManager(settings_dir=str(fresh_dir))
    assert sm.has_explicit_key("autoStartOnBoot") is False
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "platform", "win32")
    with patch.object(autostart_manager, "is_autostart_enabled", return_value=False):
        resolved = autostart_manager.resolve_initial_autostart_setting(sm)
    assert resolved is False
    assert sm.has_explicit_key("autoStartOnBoot") is True
    assert sm.get("autoStartOnBoot") is False


def test_p2_tray_audio_dedup_inactive_pause_suppression_and_ipc_hardening(qapp, tmp_path):
    """P2 3.1 & 3.4: Tray audio dedup avoids redundant refreshes, tray menu suppresses inactive pause, VideoPlayer pause uses set_pause(1), IPC validates ACK/size, and Inno uses Exec."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    from PySide6.QtNetwork import QLocalServer, QLocalSocket
    import main as main_mod
    from core_app.presentation.native_ui.widgets.video_player_widget import VideoPlayerWidget

    # 1. AppController tray dedup & audio_toggle no-track bring_to_front
    fake_ctrl = SimpleNamespace(
        _last_tray_audio_sig=None,
        _tray_manager=MagicMock(),
        main_window=MagicMock(),
        tdrive_service=SimpleNamespace(audio_player=SimpleNamespace(get_state=lambda: {"state": "stopped"})),
    )

    main_mod.AppController._on_audio_state_changed_for_tray(
        fake_ctrl, {"state": "playing", "file_id": 7, "file_name": "a.mp3", "position_ms": 100}
    )
    main_mod.AppController._on_audio_state_changed_for_tray(
        fake_ctrl, {"state": "playing", "file_id": 7, "file_name": "a.mp3", "position_ms": 500}
    )
    assert fake_ctrl._tray_manager.refresh_state.call_count == 1

    main_mod.AppController.handle_tray_audio_action(fake_ctrl, "toggle")
    fake_ctrl.main_window.suppress_inactive_auto_pause.assert_called_with(1.5)
    fake_ctrl.main_window.bring_to_front.assert_called_once()

    # 2. MainWindow suppress_inactive_auto_pause suppresses _handle_entered_background('inactive')
    fake_win = SimpleNamespace(
        _is_logging_out=False,
        _shutdown_task=None,
        _suppress_inactive_pause_until=0.0,
        player_widget=MagicMock(),
        tdrive_service=SimpleNamespace(audio_player=None),
    )
    MainWindow.suppress_inactive_auto_pause(fake_win, 1.5)
    MainWindow._handle_entered_background(fake_win, "inactive")
    fake_win.player_widget.pause_for_background.assert_not_called()

    # 3. VideoPlayerWidget.pause uses set_pause(1) instead of toggle pause()
    fake_vp = SimpleNamespace(
        player=MagicMock(),
        play_button=MagicMock(),
        play_icon="play",
        show_controls=MagicMock(),
    )
    VideoPlayerWidget.pause(fake_vp)
    fake_vp.player.set_pause.assert_called_once_with(1)
    fake_vp.player.pause.assert_not_called()

    # 4. SingleInstanceBridge rejects server with missing ACK & rejects oversized (>16KB) payloads
    srv_name = f"TDrive_NoAck_{uuid.uuid4().hex}"
    bad_srv = QLocalServer()
    assert bad_srv.listen(srv_name) is True
    try:

        def _close_without_ack():
            s = bad_srv.nextPendingConnection()
            if s:
                s.readyRead.connect(lambda: (s.readAll(), s.disconnectFromServer()))

        bad_srv.newConnection.connect(_close_without_ack)
        # Pump Qt events inside socket test by failing fast when no ACK arrives
        assert (
            SingleInstanceBridge.try_forward_to_existing("tdrive://s/abc", server_name=srv_name, timeout_ms=120)
            is False
        )
    finally:
        bad_srv.close()

    bridge_srv = SingleInstanceBridge(
        server_name=f"TDrive_MaxCap_{uuid.uuid4().hex}", mutex_name=f"M_{uuid.uuid4().hex}"
    )
    received = []
    bridge_srv.activation_received.connect(received.append)
    assert bridge_srv.start_server() is True
    try:
        cli = QLocalSocket()
        cli.connectToServer(bridge_srv._server_name)
        assert cli.waitForConnected(500) is True
        cli.write(b"X" * 20000 + b"\n")
        cli.flush()
        cli.waitForBytesWritten(500)
        for _ in range(25):
            qapp.processEvents()
        assert received == []
        cli.close()
    finally:
        bridge_srv.close()

    # 5. Inno Setup contract: ExtractArchiveToVendor uses Exec (same elevation context as {tmp})
    from pathlib import Path

    iss_path = str(Path(__file__).resolve().parents[4] / "installer" / "TDrive.iss")
    with open(iss_path, "r", encoding="utf-8") as fh:
        iss_text = fh.read()
    extract_fn = iss_text.split("function ExtractArchiveToVendor", 1)[1].split("procedure CurStepChanged", 1)[0]
    assert "ExecAsOriginalUser(" not in extract_fn
    assert "Exec(" in extract_fn


def test_logout_resets_singletons_tray_state_and_main_window_ownership(qapp, web_bridge):
    """Verify on_logout resets main/share DB singletons, tray state, avoids duplicate connections, and MainWindow owns bridge/channel."""
    from PySide6.QtCore import QObject, Signal
    import main as main_mod
    from core_app.infrastructure.database.main_db.database import DatabaseConnection
    from core_app.infrastructure.database.share_db.share_database import ShareDatabaseConnection

    class FakeTray(QObject):
        menu_about_to_show = Signal()
        open_requested = Signal()
        view_transfers_requested = Signal()
        toggle_transfers_requested = Signal(str)
        audio_action_requested = Signal(str)
        exit_requested = Signal()

        def __init__(self):
            super().__init__()
            self.set_state_provider = MagicMock()
            self.show = MagicMock()
            self.hide = MagicMock()
            self.refresh_state = MagicMock()
            self.refresh_labels = MagicMock()
            self.is_available = MagicMock(return_value=True)

    loop = asyncio.new_event_loop()
    try:
        tray = FakeTray()
        with patch("main.TDriveService", return_value=web_bridge.service):
            ctrl = main_mod.AppController(qapp, loop, tray_manager=tray)
            with patch("main.MainWindow") as mock_mw_cls:
                for _ in range(2):
                    mock_mw = MagicMock()
                    mock_mw.bridge = MagicMock()
                    mock_mw_cls.return_value = mock_mw
                    ctrl.show_main_window(web_bridge.service)
            tray.menu_about_to_show.emit()
            ctrl.main_window.suppress_inactive_auto_pause.assert_called_once_with(1.5)

        # Verify on_logout resets both DatabaseConnection and ShareDatabaseConnection singletons and tray audio sig
        DatabaseConnection._instance = MagicMock()
        ShareDatabaseConnection._instance = MagicMock()
        ctrl._last_tray_audio_sig = ("playing", 1, "song.mp3")
        ctrl.main_window = MagicMock()
        ctrl.show_login_window = MagicMock()

        new_service = MagicMock()
        with patch("main.TDriveService", return_value=new_service):
            ctrl.on_logout()

        assert ctrl._last_tray_audio_sig is None
        assert DatabaseConnection._instance is None
        assert ShareDatabaseConnection._instance is None
        assert ctrl.tdrive_service is new_service
        tray.refresh_labels.assert_called_once()
        ctrl.show_login_window.assert_called_once()

        # Verify MainWindow bridge/channel Qt parent ownership and closeEvent rejection during _is_logging_out
        win = MainWindow(web_bridge.service, web_bridge.bridge._loop)
        try:
            assert win.bridge.parent() is win
            assert win.channel.parent() is win

            web_bridge.service._is_logging_out = True
            ev = QCloseEvent()
            win.closeEvent(ev)
            assert ev.isAccepted() is False
        finally:
            web_bridge.service._is_logging_out = False
            win._is_logging_out = True
            win._disconnect_app_state_signal()
            win.close()
            win.deleteLater()
    finally:
        if not loop.is_closed():
            loop.close()


def test_tray_audio_dedup_parses_json_str_and_clipboard_close_disconnects(qapp):
    """_on_audio_state_changed_for_tray deduplicates JSON Signal(str) payloads and ClipboardLinkMonitor.close detaches."""
    import json as _json
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    import main as main_mod
    from core_app.presentation.native_ui.link_handler import ClipboardLinkMonitor

    fake_ctrl = SimpleNamespace(
        _last_tray_audio_sig=None,
        _tray_manager=MagicMock(),
    )
    payload1 = _json.dumps({"state": "playing", "file_id": 9, "file_name": "track.flac", "current_ms": 1000})
    payload2 = _json.dumps({"state": "playing", "file_id": 9, "file_name": "track.flac", "current_ms": 2000})
    payload3 = _json.dumps({"state": "paused", "file_id": 9, "file_name": "track.flac", "current_ms": 2000})

    main_mod.AppController._on_audio_state_changed_for_tray(fake_ctrl, payload1)
    main_mod.AppController._on_audio_state_changed_for_tray(fake_ctrl, payload2)
    assert fake_ctrl._tray_manager.refresh_state.call_count == 1
    main_mod.AppController._on_audio_state_changed_for_tray(fake_ctrl, payload3)
    assert fake_ctrl._tray_manager.refresh_state.call_count == 2

    fake_clipboard = MagicMock()
    fake_clipboard.text.return_value = ""
    fake_app = MagicMock()
    fake_app.clipboard.return_value = fake_clipboard
    monitor = ClipboardLinkMonitor(app=fake_app, enabled=True)
    fake_clipboard.dataChanged.connect.assert_called_once_with(monitor._on_clipboard_changed)
    monitor.close()
    assert monitor._enabled is False
    assert monitor._clipboard is None
    fake_clipboard.dataChanged.disconnect.assert_called_once_with(monitor._on_clipboard_changed)
