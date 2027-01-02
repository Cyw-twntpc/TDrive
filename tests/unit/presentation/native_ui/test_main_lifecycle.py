"""Unit tests for main.py lifecycle, proactor drain, smoke test, and AppController wiring."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import main as main_mod


class _FakeSignal:
    def __init__(self) -> None:
        self.slots: list = []

    def connect(self, fn) -> None:
        self.slots.append(fn)

    def emit(self, *args, **kwargs) -> None:
        for fn in list(self.slots):
            fn(*args, **kwargs)


class TestMainHelperFunctions:
    """Tests for client liveness, proactor draining, and app root resolution helpers."""

    def test_has_live_clients(self):
        assert main_mod._has_live_clients(SimpleNamespace()) is False

        main_live = SimpleNamespace(
            _shared_state=SimpleNamespace(
                client=SimpleNamespace(is_connected=lambda: True),
                clients_pool=[],
            )
        )
        assert main_mod._has_live_clients(main_live) is True

        worker_live = SimpleNamespace(
            _shared_state=SimpleNamespace(
                client=SimpleNamespace(is_connected=lambda: False),
                clients_pool=[SimpleNamespace(is_connected=lambda: True)],
            )
        )
        assert main_mod._has_live_clients(worker_live) is True

        none_live = SimpleNamespace(
            _shared_state=SimpleNamespace(
                client=SimpleNamespace(is_connected=lambda: False),
                clients_pool=[SimpleNamespace(is_connected=lambda: False)],
            )
        )
        assert main_mod._has_live_clients(none_live) is False

    def test_has_pending_proactor_handles(self):
        assert main_mod._has_pending_proactor_handles(SimpleNamespace()) is False
        assert main_mod._has_pending_proactor_handles(SimpleNamespace(_proactor=SimpleNamespace(_cache={}))) is False
        assert (
            main_mod._has_pending_proactor_handles(SimpleNamespace(_proactor=SimpleNamespace(_cache={1: "h"}))) is True
        )

    def test_drain_stale_proactor_handles_normal_and_wait_cancel(self):
        empty_loop = SimpleNamespace(_proactor=SimpleNamespace(_cache={}))
        assert main_mod._drain_stale_proactor_handles(empty_loop) == 0

        class _WaitCancelFuture:
            def __init__(self) -> None:
                self.cancelled = False

            def cancel(self) -> None:
                self.cancelled = True

        wait_fut = _WaitCancelFuture()
        normal_fut = MagicMock()
        cache = {1: (normal_fut, None), 2: (wait_fut, None)}

        def _poll(_timeout: float) -> None:
            cache.clear()

        loop = SimpleNamespace(_proactor=SimpleNamespace(_cache=cache, _poll=_poll))
        assert main_mod._drain_stale_proactor_handles(loop, max_wait_sec=0.5) == 0
        normal_fut.cancel.assert_called_once()
        assert wait_fut.cancelled is False

    def test_drain_stale_proactor_handles_timeout_and_os_error(self):
        bad_fut = MagicMock()
        bad_fut.cancel.side_effect = OSError("closed")
        cache = {1: bad_fut}

        def _poll_err(_timeout: float) -> None:
            raise OSError("poll failed")

        loop = SimpleNamespace(_proactor=SimpleNamespace(_cache=cache, _poll=_poll_err))
        cleared = main_mod._drain_stale_proactor_handles(loop, max_wait_sec=0.2)
        assert cleared == 1
        assert cache == {}

    def test_resolve_app_root_modes(self, tmp_path: Path, monkeypatch):
        active_test = SimpleNamespace(sandbox_root=tmp_path / "sandbox", ensure_directories=MagicMock())
        monkeypatch.setattr(main_mod, "get_active_test_mode", lambda: active_test)
        assert main_mod._resolve_app_root() == str(tmp_path / "sandbox")
        active_test.ensure_directories.assert_called_once()

        monkeypatch.setattr(main_mod, "get_active_test_mode", lambda: None)
        monkeypatch.setattr(main_mod.sys, "frozen", True, raising=False)
        frozen_dir = tmp_path / "frozen_data"
        monkeypatch.setattr(main_mod, "get_app_data_dir", lambda: frozen_dir)
        assert main_mod._resolve_app_root() == str(frozen_dir)
        assert frozen_dir.is_dir()

        monkeypatch.setattr(main_mod.sys, "frozen", False, raising=False)
        assert main_mod._resolve_app_root() == str(Path(main_mod.__file__).resolve().parent)


@pytest.mark.asyncio
class TestShutdownRemainingResources:
    """Tests for _shutdown_remaining_resources cleanup flow."""

    async def test_shutdown_closes_service_cancels_pending_and_handles_errors(self):
        loop = asyncio.get_running_loop()
        pending = asyncio.create_task(asyncio.sleep(60))
        service = SimpleNamespace(_closed=False, close=AsyncMock(side_effect=RuntimeError("close boom")))
        controller = SimpleNamespace(tdrive_service=service)

        await main_mod._shutdown_remaining_resources(controller, loop)
        service.close.assert_awaited_once()
        assert pending.cancelled()


class TestRunSmokeTest:
    """Tests for _run_smoke_test exit codes with mocked QtWebEngine."""

    def test_smoke_test_aes_failure_returns_3(self, monkeypatch):
        monkeypatch.setattr(main_mod, "_sanitize_telethon_cryptg", lambda: False)
        with (
            patch("telethon.crypto.aes.AES.encrypt_ige", return_value=b"enc"),
            patch("telethon.crypto.aes.AES.decrypt_ige", return_value=b"wrong"),
        ):
            assert main_mod._run_smoke_test() == 3

    def test_smoke_test_missing_resource_returns_2(self, tmp_path: Path, monkeypatch):
        monkeypatch.setattr(main_mod, "_sanitize_telethon_cryptg", lambda: False)
        with patch("core_app.core.utils.get_resource_path", side_effect=lambda rel: tmp_path / rel):
            assert main_mod._run_smoke_test() == 2

    def test_smoke_test_success_returns_0(self, tmp_path: Path, monkeypatch, capsys):
        monkeypatch.setattr(main_mod, "_sanitize_telethon_cryptg", lambda: False)
        for rel in ("VERSION", "web/index.html", "web/locales/zh-TW.json", "web/locales/en-US.json"):
            p = tmp_path / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("ok", encoding="utf-8")

        fake_app = MagicMock()
        fake_page = MagicMock()
        fake_profile = MagicMock()
        with (
            patch("core_app.core.utils.get_resource_path", side_effect=lambda rel: tmp_path / rel),
            patch.object(main_mod.QApplication, "setAttribute"),
            patch.object(main_mod.QApplication, "instance", return_value=fake_app),
            patch("PySide6.QtWebEngineCore.QWebEngineProfile", return_value=fake_profile),
            patch("PySide6.QtWebEngineCore.QWebEnginePage", return_value=fake_page),
        ):
            code = main_mod._run_smoke_test()
        assert code == 0
        assert "TDRIVE_SMOKE_OK" in capsys.readouterr().out
        fake_page.setHtml.assert_called_once()
        fake_page.deleteLater.assert_called_once()
        fake_profile.deleteLater.assert_called_once()


class TestAppControllerWindowFlow:
    """Tests for AppController login/main/logout transitions with stubbed windows."""

    def _make_controller(self):
        ctrl = main_mod.AppController.__new__(main_mod.AppController)
        ctrl.loop = MagicMock()
        ctrl.tdrive_service = SimpleNamespace(_shared_state=SimpleNamespace(), audio_player=object())
        ctrl.login_window = None
        ctrl.main_window = None
        ctrl.splash = None
        ctrl._tray_manager = MagicMock()
        ctrl._clipboard_monitor = MagicMock()
        ctrl._pending_share_link = None
        ctrl._pending_ingest_payload = None
        ctrl._pending_external_activation = False
        ctrl._last_tray_audio_sig = "sig"
        return ctrl

    def test_show_login_window_and_on_logout(self, monkeypatch):
        ctrl = self._make_controller()
        fake_login = MagicMock()
        fake_login.login_successful = _FakeSignal()
        fake_main = MagicMock()
        ctrl.main_window = fake_main

        new_service = SimpleNamespace(_shared_state=SimpleNamespace())
        monkeypatch.setattr(main_mod, "LoginWindow", lambda *a, **kw: fake_login)
        monkeypatch.setattr(main_mod, "TDriveService", lambda loop=None: new_service)

        ctrl.on_logout()
        fake_main.close.assert_called_once()
        fake_main.deleteLater.assert_called_once()
        assert ctrl.main_window is None
        assert ctrl._last_tray_audio_sig is None
        assert ctrl.tdrive_service is new_service
        assert ctrl.login_window is fake_login
        ctrl._tray_manager.refresh_labels.assert_called_once()
        ctrl._tray_manager.show.assert_called_once()
        fake_login.show.assert_called_once()

    def test_show_main_window_wires_signals_pending_links_and_start_hidden(self, monkeypatch):
        ctrl = self._make_controller()
        old_login = MagicMock()
        ctrl.login_window = old_login
        ctrl._pending_share_link = "tdrive://share/abc"
        ctrl._pending_ingest_payload = {"url": "https://example.com/v", "title": "Vid"}

        bridge = SimpleNamespace(
            connection_status_changed=_FakeSignal(),
            clipboard_copied_by_app=_FakeSignal(),
            clipboard_monitor_toggled=_FakeSignal(),
            clipboard_media_watch_toggled=_FakeSignal(),
            language_changed=_FakeSignal(),
            audio_state_changed=_FakeSignal(),
            set_pending_share_link=MagicMock(),
        )
        fake_main = MagicMock()
        fake_main.logged_out = _FakeSignal()
        fake_main.bridge = bridge
        fake_main.clipboard_media_ignored = _FakeSignal()
        monkeypatch.setattr(main_mod, "MainWindow", lambda *a, **kw: fake_main)

        svc = SimpleNamespace(_shared_state=SimpleNamespace(connection_emitter=None), audio_player=object())
        ctrl.show_main_window(svc, start_hidden=True)

        old_login.close.assert_called_once()
        old_login.deleteLater.assert_called_once()
        assert ctrl.login_window is None
        assert ctrl.main_window is fake_main
        bridge.set_pending_share_link.assert_called_once_with("tdrive://share/abc")
        fake_main.open_ingest_url.assert_called_once_with("https://example.com/v", "Vid")
        assert ctrl._pending_share_link is None
        assert ctrl._pending_ingest_payload is None
        assert fake_main._pending_show_maximized is True
        fake_main.showMaximized.assert_not_called()

        # Also test non-hidden launch path via on_login_successful
        fake_main_2 = MagicMock()
        fake_main_2.logged_out = _FakeSignal()
        fake_main_2.bridge = bridge
        monkeypatch.setattr(main_mod, "MainWindow", lambda *a, **kw: fake_main_2)
        ctrl.on_login_successful(svc)
        fake_main_2.showMaximized.assert_called_once()
