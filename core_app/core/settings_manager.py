import copy
import json
import math
import os
import logging
import threading
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from core_app.core.utils import get_resource_path

logger = logging.getLogger(__name__)

_CACHE_LOCK = threading.RLock()
_ACTIVE_LANG_CACHE: Optional[Tuple[str, int, int, str]] = None
_LOCALE_JSON_CACHE: Dict[Path, Tuple[int, int, Dict[str, Any]]] = {}
_SETTINGS_CACHE: Dict[str, Tuple[int, int, Dict[str, Any]]] = {}

class SettingsManager:
    """Manages application settings stored in a physical JSON file."""
    
    DEFAULT_SETTINGS = {
        "language": "en-US",
        "languageExplicit": False,
        "theme": "light",
        "defaultDownloadPath": "",
        "useDefaultDownloadPath": False,
        "maxConcurrentTransfers": 3,
        "transferSpeedLimitEnabled": False,
        "uploadSpeedLimitMbps": 0.0,
        "downloadSpeedLimitMbps": 0.0,
        "realtimeDemandThrottleEnabled": True,
        "realtimeDemandThrottleMbps": 1.0,
        "realtimeDemandIdleSeconds": 3.0,
        "preventSleepDuringTransfer": True,
        "autoFaststartOnUpload": True,
        "autoDetectClipboardShare": True,
        "autoCheckUpdates": True,
        "minimizeToTrayOnClose": True,
        "showTrayMinimizeNotification": True,
        "autoPauseVideoInBackground": True,
        "autoPauseAudioInBackground": False,
        "confirmExitOnActiveTransfer": True,
        "autoStartOnBoot": True,
        "startMinimizedOnBoot": True,
        "gpuRenderingEnabled": True,
        "previewCacheLimitGb": 3,
        "skippedUpdateVersion": "",
        "onboardingCompleted": False,
        "viewMode": "list",
        "viewModeScope": "per_path",
        "folderViewModes": {},
        "sortKey": "name",
        "sortOrder": "asc",
        "sidebarCollapsed": False,
        "ingestTempDir": "",
        "lastIngestFolderId": None,
        "ingestProxy": "",
        "clipboardWatchMediaUrls": False,
        "ytdlpAutoUpdate": True,
        "defaultIngestSubtitleMode": "embed",
        "ingestEmbedMetadata": True,
        "ingestEmbedChapters": True,
        "ingestEmbedThumbnail": True,
        "ingestCropAudioThumbnail": True,
        "ingestRemoveSourceData": False,
        "ingestSponsorBlock": False,
        "ingestIncludeAutoSubs": True,
        "ingestSpeedLimitKbps": 0,
        "lastIngestTrackMode": "av",
        "lastIngestSaveMode": "cloud",
        "lastIngestSubtitleMode": "",
        "lastIngestSubtitleLangs": [],
        "lastIngestSplitChapters": False
    }

    def __init__(self, settings_dir="file/user_data", settings_filename="settings.json"):
        # Resolve the absolute path based on the current working directory
        self.settings_dir = os.path.abspath(os.path.join(os.getcwd(), settings_dir))
        self.settings_file = os.path.join(self.settings_dir, settings_filename)
        self._ensure_file_exists()

    def _ensure_file_exists(self):
        """Ensures the settings directory and file exist, initializing with defaults if necessary."""
        if not os.path.exists(self.settings_dir):
            try:
                os.makedirs(self.settings_dir, exist_ok=True)
            except Exception as e:
                logger.error(f"Failed to create settings directory {self.settings_dir}: {e}")
                
        if not os.path.exists(self.settings_file):
            logger.info("Settings file not found. Creating default settings file.")
            initial = copy.deepcopy(self.DEFAULT_SETTINGS)
            # Omit autoStartOnBoot on true first boot so startup resolver can inspect installer registry choice
            initial.pop("autoStartOnBoot", None)
            self._save(initial)

    @classmethod
    def _normalize_value(cls, key: str, value: Any) -> Any:
        """Coerce a stored or incoming value to the type declared by DEFAULT_SETTINGS."""
        if key not in cls.DEFAULT_SETTINGS:
            return value
        default = cls.DEFAULT_SETTINGS[key]
        if isinstance(default, bool):
            # Booleans are checked before int because bool subclasses int in Python.
            if isinstance(value, bool):
                return value
            if isinstance(value, str):
                lowered = value.strip().lower()
                if lowered == "true":
                    return True
                if lowered == "false":
                    return False
                return default
            if isinstance(value, int):
                return bool(value)
            if isinstance(value, float) and math.isfinite(value):
                return bool(value)
            return default
        if isinstance(default, int):
            if isinstance(value, bool):
                return default
            try:
                return int(value)
            except (TypeError, ValueError, OverflowError):
                return default
        if isinstance(default, float):
            if isinstance(value, bool):
                return default
            try:
                coerced = float(value)
            except (TypeError, ValueError):
                return default
            return coerced if math.isfinite(coerced) else default
        if isinstance(default, str):
            if key == "viewModeScope":
                return "global" if value == "global" else "per_path"
            if value is None:
                return default
            return str(value)
        if isinstance(default, list):
            return list(value) if isinstance(value, list) else list(default)
        if isinstance(default, dict):
            return copy.deepcopy(value) if isinstance(value, dict) else {}
        return value

    @classmethod
    def _normalize_settings_dict(cls, raw: Dict[str, Any]) -> Dict[str, Any]:
        """Normalize every key of a settings mapping against DEFAULT_SETTINGS."""
        return {key: cls._normalize_value(key, value) for key, value in raw.items()}

    def get_all(self):
        """Returns all current settings as a dictionary using mtime/size cache."""
        try:
            if not os.path.exists(self.settings_file):
                self._ensure_file_exists()
            stat = os.stat(self.settings_file)
            with _CACHE_LOCK:
                cached = _SETTINGS_CACHE.get(self.settings_file)
                if cached is not None and cached[0] == stat.st_mtime_ns and cached[1] == stat.st_size:
                    result = {
                        k: (copy.deepcopy(v) if isinstance(v, (list, dict)) else v)
                        for k, v in self.DEFAULT_SETTINGS.items()
                    }
                    result.update({
                        k: (copy.deepcopy(v) if isinstance(v, (list, dict)) else v)
                        for k, v in cached[2].items()
                    })
                    return result

            with open(self.settings_file, "r", encoding="utf-8") as f:
                settings = json.load(f)

            if isinstance(settings, dict):
                settings = self._normalize_settings_dict(settings)
                with _CACHE_LOCK:
                    _SETTINGS_CACHE[self.settings_file] = (stat.st_mtime_ns, stat.st_size, copy.deepcopy(settings))
            # Merge with defaults to ensure missing keys are present
            result = {
                k: (copy.deepcopy(v) if isinstance(v, (list, dict)) else v)
                for k, v in self.DEFAULT_SETTINGS.items()
            }
            if isinstance(settings, dict):
                result.update({
                    k: (copy.deepcopy(v) if isinstance(v, (list, dict)) else v)
                    for k, v in settings.items()
                })
            return result
        except Exception as e:
            logger.error(f"Error reading settings file: {e}")
            return {
                k: (copy.deepcopy(v) if isinstance(v, (list, dict)) else v)
                for k, v in self.DEFAULT_SETTINGS.items()
            }

    def get(self, key, default=None):
        """Gets a specific setting value."""
        settings = self.get_all()
        return settings.get(key, default if default is not None else self.DEFAULT_SETTINGS.get(key))

    def has_explicit_key(self, key: str) -> bool:
        """Return True if key is explicitly persisted in the physical settings JSON file."""
        try:
            if not os.path.exists(self.settings_file):
                return False
            with open(self.settings_file, "r", encoding="utf-8") as f:
                raw = json.load(f)
            return isinstance(raw, dict) and key in raw
        except Exception as exc:
            logger.debug("Failed checking explicit settings key '%s': %s", key, exc)
            return False

    def set(self, key, value):
        """Updates a specific setting value and saves to file."""
        with _CACHE_LOCK:
            settings = self.get_all()
            settings[key] = self._normalize_value(key, value)
            self._save(settings)

    def set_many(self, updates: Dict[str, Any]):
        """Updates multiple setting values in a single atomic write."""
        if not updates:
            return
        with _CACHE_LOCK:
            settings = self.get_all()
            settings.update(self._normalize_settings_dict(updates))
            self._save(settings)

    def _save(self, settings):
        """Atomically writes the settings dictionary to the physical file."""
        global _ACTIVE_LANG_CACHE
        tmp_path = f"{self.settings_file}.{os.getpid()}.{threading.get_ident()}.tmp"
        with _CACHE_LOCK:
            try:
                os.makedirs(self.settings_dir, exist_ok=True)
                with open(tmp_path, "w", encoding="utf-8") as f:
                    json.dump(settings, f, ensure_ascii=False, indent=4)
                    f.flush()
                os.replace(tmp_path, self.settings_file)
                stat = os.stat(self.settings_file)
                _SETTINGS_CACHE[self.settings_file] = (stat.st_mtime_ns, stat.st_size, copy.deepcopy(settings))
                _ACTIVE_LANG_CACHE = None
            except Exception as e:
                logger.error(f"Error saving settings file: {e}")
                if os.path.exists(tmp_path):
                    try:
                        os.remove(tmp_path)
                    except OSError:
                        pass

    def restore_defaults(self):
        """Restores all settings to their default values and saves to file."""
        self._save(copy.deepcopy(self.DEFAULT_SETTINGS))
        logger.info("Settings restored to default values.")


def _get_cached_active_language() -> str:
    """Return the active language code, caching settings.json reads by file mtime and size."""
    global _ACTIVE_LANG_CACHE
    try:
        manager = SettingsManager()
        settings_path = manager.settings_file
        stat = os.stat(settings_path)
        with _CACHE_LOCK:
            if (
                _ACTIVE_LANG_CACHE is not None
                and _ACTIVE_LANG_CACHE[0] == settings_path
                and _ACTIVE_LANG_CACHE[1] == stat.st_mtime_ns
                and _ACTIVE_LANG_CACHE[2] == stat.st_size
            ):
                return _ACTIVE_LANG_CACHE[3]

        lang = manager.get("language", "en-US") or "en-US"
        stat_after = os.stat(settings_path)
        with _CACHE_LOCK:
            _ACTIVE_LANG_CACHE = (settings_path, stat_after.st_mtime_ns, stat_after.st_size, lang)
        return lang
    except Exception as e:
        logger.warning(f"Failed to read language setting: {e}")
        return "en-US"


def _load_locale_json(locale_path: Path) -> Optional[Dict[str, Any]]:
    """Load and mtime-cache a locale JSON dictionary from disk."""
    stat = locale_path.stat()
    resolved = locale_path.resolve()
    with _CACHE_LOCK:
        cached = _LOCALE_JSON_CACHE.get(resolved)
        if cached is not None and cached[0] == stat.st_mtime_ns and cached[1] == stat.st_size:
            return cached[2]

    with locale_path.open("r", encoding="utf-8") as f:
        data = json.load(f)
    if isinstance(data, dict):
        with _CACHE_LOCK:
            _LOCALE_JSON_CACHE[resolved] = (stat.st_mtime_ns, stat.st_size, data)
        return data
    return None


def get_localized_text(key: str, fallback: str = "", locale_dir: Optional[str] = None) -> str:
    """Resolve a dotted i18n key using the active language setting and locale JSON files."""
    if not key:
        return fallback

    lang = _get_cached_active_language()

    base_dir = Path(locale_dir) if locale_dir else get_resource_path("web/locales")
    candidates = [base_dir / f"{lang}.json"]
    if lang != "en-US":
        candidates.append(base_dir / "en-US.json")
    if lang != "zh-TW":
        candidates.append(base_dir / "zh-TW.json")

    for locale_path in candidates:
        if not locale_path.is_file():
            continue
        try:
            data = _load_locale_json(locale_path)
            if data is None:
                continue
            current: Any = data
            for part in key.split("."):
                if isinstance(current, dict) and part in current:
                    current = current[part]
                else:
                    current = None
                    break
            if isinstance(current, str):
                return current
        except Exception as e:
            logger.warning(f"Failed to load localized key '{key}' from {locale_path}: {e}")

    return fallback
