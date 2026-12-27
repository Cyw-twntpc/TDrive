"""Unit tests for SettingsCoordinator declarative normalization and dispatch."""

from unittest.mock import MagicMock, patch

import pytest

from core_app.application.system.settings_coordinator import (
    SettingsCoordinator,
    clamp_preview_cache_limit_gb,
    normalize_bool,
    normalize_folder_view_modes,
    normalize_ingest_proxy,
    normalize_language,
    normalize_theme,
    normalize_view_mode_scope,
    parse_setting_raw_value,
)


pytestmark = pytest.mark.unit


class _FakeSettingsManager:
    def __init__(self, initial=None):
        self.data = dict(initial or {})
        self.restore_called = False

    def set(self, key, value):
        self.data[key] = value

    def get(self, key, default=None):
        return self.data.get(key, default)

    def restore_defaults(self):
        self.restore_called = True
        self.data = {
            "theme": "light",
            "language": "zh-TW",
            "autoDetectClipboardShare": True,
            "clipboardWatchMediaUrls": False,
            "autoStartOnBoot": True,
            "gpuRenderingEnabled": True,
            "ingestProxy": "  http://127.0.0.1:7890  ",
            "previewCacheLimitGb": 3,
            "maxConcurrentTransfers": 3,
            "transferSpeedLimitEnabled": False,
            "uploadSpeedLimitMbps": 0.0,
            "downloadSpeedLimitMbps": 0.0,
            "preventSleepDuringTransfer": True,
            "realtimeDemandThrottleEnabled": True,
            "realtimeDemandThrottleMbps": 1.0,
            "realtimeDemandIdleSeconds": 3.0,
        }


def test_pure_normalizers():
    assert parse_setting_raw_value("true") is True
    assert parse_setting_raw_value("5") == 5
    assert parse_setting_raw_value("plain-text") == "plain-text"
    assert parse_setting_raw_value(42) == 42

    for truthy in (True, "true", "TRUE", "True"):
        assert normalize_bool(truthy) is True
    for falsy in (False, "false", "1", 1, 0, None):
        assert normalize_bool(falsy) is False

    assert clamp_preview_cache_limit_gb("not-an-int") == 3
    assert clamp_preview_cache_limit_gb(None) == 3
    assert clamp_preview_cache_limit_gb(True) == 3
    assert clamp_preview_cache_limit_gb(0) == 1
    assert clamp_preview_cache_limit_gb(99) == 10
    assert clamp_preview_cache_limit_gb("6") == 6

    assert normalize_theme("dark") == "dark"
    assert normalize_theme("sepia") == "light"
    assert normalize_language("") == "en-US"
    assert normalize_language("invalid-XX") == "en-US"
    assert normalize_language("en-US") == "en-US"
    assert normalize_language("ja-JP") == "ja-JP"
    assert normalize_ingest_proxy("  socks5://127.0.0.1:1080  ") == "socks5://127.0.0.1:1080"
    assert normalize_view_mode_scope("global") == "global"
    assert normalize_view_mode_scope("per_path") == "per_path"
    assert normalize_view_mode_scope("invalid") == "per_path"
    assert normalize_folder_view_modes("bad") == {}
    assert normalize_folder_view_modes(
        {
            "123": {"10": "grid", "11": "list", "12": "bogus", "": "grid"},
            "empty": {"1": "invalid"},
            "": {"2": "grid"},
            "non_dict": ["grid"],
        }
    ) == {"123": {"10": "grid", "11": "list"}}


def test_save_setting_declarative_specs_and_unknown_key():
    mgr = _FakeSettingsManager()
    svc = MagicMock()
    coord = SettingsCoordinator(mgr, svc)

    with (
        patch("core_app.application.system.settings_coordinator.autostart_manager.set_autostart_enabled") as mock_auto,
        patch(
            "core_app.application.system.settings_coordinator.graphics_mode_manager.apply_windows_gpu_preference"
        ) as mock_gpu_pref,
    ):
        res_theme = coord.save_setting("theme", '"dark"')
        assert res_theme.value == "dark"
        assert res_theme.ui_signals == {"theme_changed": "dark"}
        assert res_theme.ingest_proxy is None

        res_lang = coord.save_setting("language", '"en-US"')
        assert res_lang.ui_signals == {"language_changed": "en-US"}

        res_clip = coord.save_setting("autoDetectClipboardShare", "true")
        assert res_clip.ui_signals == {"clipboard_monitor_toggled": True}

        res_media = coord.save_setting("clipboardWatchMediaUrls", "FALSE")
        assert res_media.ui_signals == {"clipboard_media_watch_toggled": False}

        res_proxy = coord.save_setting("ingestProxy", '"  http://127.0.0.1:8080  "')
        assert res_proxy.ingest_proxy == "http://127.0.0.1:8080"
        assert res_proxy.ui_signals == {"ingest_proxy_changed": "http://127.0.0.1:8080"}

        res_cache = coord.save_setting("previewCacheLimitGb", "99")
        assert res_cache.value == 10
        svc.set_preview_cache_limit_gb.assert_called_once_with(10)

        coord.save_setting("maxConcurrentTransfers", "5")
        svc.set_transfer_concurrency_limit.assert_called_once()

        coord.save_setting("transferSpeedLimitEnabled", "true")
        svc.apply_transfer_speed_limits.assert_any_call(enabled=True)

        coord.save_setting("uploadSpeedLimitMbps", "12.5")
        coord.save_setting("downloadSpeedLimitMbps", "25")
        coord.save_setting("realtimeDemandThrottleEnabled", "true")
        coord.save_setting("realtimeDemandThrottleMbps", "2")
        coord.save_setting("realtimeDemandIdleSeconds", "4")
        coord.save_setting("preventSleepDuringTransfer", "false")
        svc.set_transfer_prevent_sleep.assert_called_once_with(False)

        coord.save_setting("autoStartOnBoot", "true")
        mock_auto.assert_called_once_with(True)

        coord.save_setting("gpuRenderingEnabled", "false")
        assert mgr.get("gpuRenderingEnabled") is False
        mock_gpu_pref.assert_called_once_with(True)

        coord.save_setting("minimizeToTrayOnClose", "true")
        assert mgr.get("minimizeToTrayOnClose") is True

        res_unknown = coord.save_setting("customKey", '{"nested": 1}')
        assert res_unknown.value == {"nested": 1}
        assert res_unknown.ui_signals == {}
        assert res_unknown.ingest_proxy is None
        assert mgr.get("customKey") == {"nested": 1}


def test_restore_defaults_returns_all_signals_and_dispatches_runtime():
    mgr = _FakeSettingsManager()
    svc = MagicMock()
    coord = SettingsCoordinator(mgr, svc)

    with (
        patch("core_app.application.system.settings_coordinator.autostart_manager.set_autostart_enabled") as mock_auto,
        patch(
            "core_app.application.system.settings_coordinator.graphics_mode_manager.apply_windows_gpu_preference"
        ) as mock_gpu_pref,
    ):
        result = coord.restore_defaults()

    assert mgr.restore_called is True
    mock_auto.assert_called_once_with(True)
    mock_gpu_pref.assert_called_once_with(False)
    svc.apply_default_runtime_settings.assert_called_once()
    assert result.ingest_proxy == "http://127.0.0.1:7890"
    assert result.ui_signals == {
        "theme_changed": "light",
        "language_changed": "zh-TW",
        "clipboard_monitor_toggled": True,
        "clipboard_media_watch_toggled": False,
        "ingest_proxy_changed": "http://127.0.0.1:7890",
    }


def test_settings_manager_dict_deep_copy_and_scope_normalization(tmp_path):
    from core_app.core.settings_manager import SettingsManager

    mgr = SettingsManager(settings_dir=str(tmp_path), settings_filename="settings_test.json")
    data = mgr.get_all()
    assert data["viewModeScope"] == "per_path"
    assert data["folderViewModes"] == {}

    # Mutating returned dict must not leak into DEFAULT_SETTINGS or cache.
    data["folderViewModes"]["acc"] = {"1": "grid"}
    assert SettingsManager.DEFAULT_SETTINGS["folderViewModes"] == {}
    assert mgr.get_all()["folderViewModes"] == {}

    mgr.set("viewModeScope", "invalid")
    assert mgr.get("viewModeScope") == "per_path"
    mgr.set("viewModeScope", "global")
    assert mgr.get("viewModeScope") == "global"
    mgr.set("folderViewModes", "not-a-dict")
    assert mgr.get("folderViewModes") == {}

    mgr.restore_defaults()
    assert mgr.get("viewModeScope") == "per_path"
    assert mgr.get("folderViewModes") == {}
