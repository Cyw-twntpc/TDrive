"""Declarative settings normalization and runtime side-effect coordinator."""

from dataclasses import dataclass, field
import json
from typing import Any, Callable, Dict, Optional

from core_app.application.system import autostart_manager, graphics_mode_manager
from core_app.application.transfer.rate_limiter import (
    clamp_realtime_idle_seconds,
    clamp_realtime_throttle_mbps,
    clamp_speed_limit_mbps,
)
from core_app.application.transfer.transfer_service import _clamp_concurrency_limit
from core_app.core.settings_manager import SettingsManager


def parse_setting_raw_value(raw_value: Any) -> Any:
    """Decode JSON-encoded setting strings while leaving plain strings and native values intact."""
    if isinstance(raw_value, str):
        try:
            return json.loads(raw_value)
        except json.JSONDecodeError:
            return raw_value
    return raw_value


def normalize_bool(value: Any) -> bool:
    """Normalize native booleans and lowercase/mixed-case 'true' strings to bool."""
    return (value is True) or (isinstance(value, str) and value.lower() == "true")


def clamp_preview_cache_limit_gb(value: Any, default: int = 3) -> int:
    """Parse an integer GB cache limit and clamp it into [1, 10], falling back to default."""
    if isinstance(value, bool):
        parsed = default
    else:
        try:
            parsed = int(value)
        except (TypeError, ValueError):
            parsed = default
    return max(1, min(10, parsed))


def normalize_theme(value: Any) -> str:
    """Normalize theme names strictly to 'dark' or 'light'."""
    return "dark" if value == "dark" else "light"


SUPPORTED_LANGUAGES = frozenset(
    {
        "zh-TW",
        "zh-CN",
        "en-US",
        "ja-JP",
        "ko-KR",
        "de-DE",
        "fr-FR",
        "es-ES",
        "pt-PT",
        "ru-RU",
        "hi-IN",
    }
)


def normalize_language(value: Any) -> str:
    """Normalize UI language code against supported locales, defaulting to 'en-US'."""
    lang = str(value or "en-US").strip()
    return lang if lang in SUPPORTED_LANGUAGES else "en-US"


def normalize_ingest_proxy(value: Any) -> str:
    """Normalize ingest proxy URI by trimming surrounding whitespace."""
    return str(value or "").strip()


def normalize_view_mode_scope(value: Any) -> str:
    """Normalize view mode scope strictly to 'global' or 'per_path'."""
    return "global" if value == "global" else "per_path"


def normalize_folder_view_modes(value: Any) -> Dict[str, Dict[str, str]]:
    """Sanitize nested account -> folderId -> view mode mapping, dropping invalid entries."""
    if not isinstance(value, dict):
        return {}
    sanitized: Dict[str, Dict[str, str]] = {}
    for account_key, folder_map in value.items():
        if not isinstance(account_key, str) or not account_key or not isinstance(folder_map, dict):
            continue
        clean_folders: Dict[str, str] = {}
        for folder_id, mode in folder_map.items():
            if not isinstance(folder_id, (str, int)) or isinstance(folder_id, bool):
                continue
            folder_key = str(folder_id).strip()
            if not folder_key:
                continue
            if mode in ("grid", "list"):
                clean_folders[folder_key] = mode
        if clean_folders:
            sanitized[account_key] = clean_folders
    return sanitized


@dataclass(frozen=True)
class SettingSpec:
    """Declarative rule defining normalization, runtime side effect, and UI signal for a setting."""

    normalizer: Callable[[Any], Any]
    runtime_applier: Optional[Callable[[Any, Any], Any]] = None
    ui_signal: Optional[str] = None
    apply_proxy: bool = False


@dataclass(frozen=True)
class SettingApplyResult:
    """Outcome of applying a single setting, ready for presentation-layer signal dispatch."""

    key: str
    value: Any
    ui_signals: Dict[str, Any] = field(default_factory=dict)
    ingest_proxy: Optional[str] = None


@dataclass(frozen=True)
class SettingsRestoreResult:
    """Outcome of restoring default settings, ready for presentation-layer signal dispatch."""

    ui_signals: Dict[str, Any]
    ingest_proxy: str


_SETTING_SPECS: Dict[str, SettingSpec] = {
    "maxConcurrentTransfers": SettingSpec(
        normalizer=_clamp_concurrency_limit,
        runtime_applier=lambda svc, v: svc.set_transfer_concurrency_limit(v),
    ),
    "theme": SettingSpec(
        normalizer=normalize_theme,
        ui_signal="theme_changed",
    ),
    "autoDetectClipboardShare": SettingSpec(
        normalizer=normalize_bool,
        ui_signal="clipboard_monitor_toggled",
    ),
    "clipboardWatchMediaUrls": SettingSpec(
        normalizer=normalize_bool,
        ui_signal="clipboard_media_watch_toggled",
    ),
    "minimizeToTrayOnClose": SettingSpec(normalizer=normalize_bool),
    "showTrayMinimizeNotification": SettingSpec(normalizer=normalize_bool),
    "autoPauseVideoInBackground": SettingSpec(normalizer=normalize_bool),
    "autoPauseAudioInBackground": SettingSpec(normalizer=normalize_bool),
    "confirmExitOnActiveTransfer": SettingSpec(normalizer=normalize_bool),
    "startMinimizedOnBoot": SettingSpec(normalizer=normalize_bool),
    "ytdlpAutoUpdate": SettingSpec(normalizer=normalize_bool),
    "transferSpeedLimitEnabled": SettingSpec(
        normalizer=normalize_bool,
        runtime_applier=lambda svc, v: svc.apply_transfer_speed_limits(enabled=v),
    ),
    "uploadSpeedLimitMbps": SettingSpec(
        normalizer=clamp_speed_limit_mbps,
        runtime_applier=lambda svc, v: svc.apply_transfer_speed_limits(upload_mbps=v),
    ),
    "downloadSpeedLimitMbps": SettingSpec(
        normalizer=clamp_speed_limit_mbps,
        runtime_applier=lambda svc, v: svc.apply_transfer_speed_limits(download_mbps=v),
    ),
    "realtimeDemandThrottleEnabled": SettingSpec(
        normalizer=normalize_bool,
        runtime_applier=lambda svc, v: svc.apply_realtime_throttle_settings(enabled=v),
    ),
    "realtimeDemandThrottleMbps": SettingSpec(
        normalizer=clamp_realtime_throttle_mbps,
        runtime_applier=lambda svc, v: svc.apply_realtime_throttle_settings(throttle_mbps=v),
    ),
    "realtimeDemandIdleSeconds": SettingSpec(
        normalizer=clamp_realtime_idle_seconds,
        runtime_applier=lambda svc, v: svc.apply_realtime_throttle_settings(idle_seconds=v),
    ),
    "preventSleepDuringTransfer": SettingSpec(
        normalizer=normalize_bool,
        runtime_applier=lambda svc, v: svc.set_transfer_prevent_sleep(v),
    ),
    "previewCacheLimitGb": SettingSpec(
        normalizer=clamp_preview_cache_limit_gb,
        runtime_applier=lambda svc, v: svc.set_preview_cache_limit_gb(v),
    ),
    "autoStartOnBoot": SettingSpec(
        normalizer=normalize_bool,
        runtime_applier=lambda _svc, v: autostart_manager.set_autostart_enabled(v),
    ),
    "gpuRenderingEnabled": SettingSpec(
        normalizer=normalize_bool,
        runtime_applier=lambda _svc, v: graphics_mode_manager.apply_windows_gpu_preference(not v),
    ),
    "language": SettingSpec(
        normalizer=normalize_language,
        ui_signal="language_changed",
    ),
    "languageExplicit": SettingSpec(normalizer=normalize_bool),
    "ingestProxy": SettingSpec(
        normalizer=normalize_ingest_proxy,
        ui_signal="ingest_proxy_changed",
        apply_proxy=True,
    ),
    "viewModeScope": SettingSpec(
        normalizer=normalize_view_mode_scope,
    ),
    "folderViewModes": SettingSpec(
        normalizer=normalize_folder_view_modes,
    ),
}


class SettingsCoordinator:
    """Persists normalized settings and executes non-UI runtime side effects."""

    def __init__(self, settings_manager: SettingsManager, service: Any):
        self._settings_manager = settings_manager
        self._service = service

    def save_setting(self, key: str, raw_value: Any) -> SettingApplyResult:
        """Normalize, persist, and apply runtime effects for a single setting key."""
        parsed = parse_setting_raw_value(raw_value)
        spec = _SETTING_SPECS.get(key)
        if spec is None:
            self._settings_manager.set(key, parsed)
            return SettingApplyResult(key=key, value=parsed)

        normalized = spec.normalizer(parsed)
        self._settings_manager.set(key, normalized)

        if spec.runtime_applier is not None:
            spec.runtime_applier(self._service, normalized)

        ui_signals: Dict[str, Any] = {}
        if spec.ui_signal is not None:
            ui_signals[spec.ui_signal] = normalized

        ingest_proxy = normalized if spec.apply_proxy else None
        return SettingApplyResult(
            key=key,
            value=normalized,
            ui_signals=ui_signals,
            ingest_proxy=ingest_proxy,
        )

    def restore_defaults(self) -> SettingsRestoreResult:
        """Restore default settings, sync autostart/runtime services, and return UI dispatch data."""
        self._settings_manager.restore_defaults()
        autostart_manager.set_autostart_enabled(bool(self._settings_manager.get("autoStartOnBoot", True)))
        graphics_mode_manager.apply_windows_gpu_preference(
            not bool(self._settings_manager.get("gpuRenderingEnabled", True))
        )
        proxy_str = normalize_ingest_proxy(self._settings_manager.get("ingestProxy", ""))
        self._service.apply_default_runtime_settings(
            preview_cache_limit_gb=int(self._settings_manager.get("previewCacheLimitGb", 3) or 3),
            max_concurrent_transfers=self._settings_manager.get("maxConcurrentTransfers", 3),
            speed_limit_enabled=bool(self._settings_manager.get("transferSpeedLimitEnabled", False)),
            upload_speed_limit_mbps=self._settings_manager.get("uploadSpeedLimitMbps", 0.0),
            download_speed_limit_mbps=self._settings_manager.get("downloadSpeedLimitMbps", 0.0),
            prevent_sleep_during_transfer=bool(self._settings_manager.get("preventSleepDuringTransfer", True)),
            realtime_demand_throttle_enabled=bool(self._settings_manager.get("realtimeDemandThrottleEnabled", True)),
            realtime_demand_throttle_mbps=self._settings_manager.get("realtimeDemandThrottleMbps", 1.0),
            realtime_demand_idle_seconds=self._settings_manager.get("realtimeDemandIdleSeconds", 3.0),
        )
        ui_signals = {
            "theme_changed": self._settings_manager.get("theme", "light"),
            "language_changed": self._settings_manager.get("language", "en-US"),
            "clipboard_monitor_toggled": bool(self._settings_manager.get("autoDetectClipboardShare", True)),
            "clipboard_media_watch_toggled": bool(self._settings_manager.get("clipboardWatchMediaUrls", False)),
            "ingest_proxy_changed": proxy_str,
        }
        return SettingsRestoreResult(ui_signals=ui_signals, ingest_proxy=proxy_str)
