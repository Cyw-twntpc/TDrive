import json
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

class SettingsManager:
    """Manages application settings stored in a physical JSON file."""
    
    DEFAULT_SETTINGS = {
        "language": "zh-TW",
        "theme": "light",
        "defaultDownloadPath": "",
        "useDefaultDownloadPath": False,
        "maxConcurrentTransfers": 3,
        "autoDetectClipboardShare": True,
        "viewMode": "list",
        "sortKey": "name",
        "sortOrder": "asc",
        "sidebarCollapsed": False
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
                os.makedirs(self.settings_dir)
            except Exception as e:
                logger.error(f"Failed to create settings directory {self.settings_dir}: {e}")
                
        if not os.path.exists(self.settings_file):
            logger.info("Settings file not found. Creating default settings file.")
            self.restore_defaults()

    def get_all(self):
        """Returns all current settings as a dictionary."""
        try:
            if not os.path.exists(self.settings_file):
                self._ensure_file_exists()
            with open(self.settings_file, "r", encoding="utf-8") as f:
                settings = json.load(f)
                
            # Merge with defaults to ensure missing keys are present
            result = self.DEFAULT_SETTINGS.copy()
            result.update(settings)
            return result
        except Exception as e:
            logger.error(f"Error reading settings file: {e}")
            return self.DEFAULT_SETTINGS.copy()

    def get(self, key, default=None):
        """Gets a specific setting value."""
        settings = self.get_all()
        return settings.get(key, default if default is not None else self.DEFAULT_SETTINGS.get(key))

    def set(self, key, value):
        """Updates a specific setting value and saves to file."""
        settings = self.get_all()
        settings[key] = value
        self._save(settings)

    def _save(self, settings):
        """Writes the settings dictionary to the physical file."""
        global _ACTIVE_LANG_CACHE
        try:
            with open(self.settings_file, "w", encoding="utf-8") as f:
                json.dump(settings, f, ensure_ascii=False, indent=4)
            with _CACHE_LOCK:
                _ACTIVE_LANG_CACHE = None
        except Exception as e:
            logger.error(f"Error saving settings file: {e}")

    def restore_defaults(self):
        """Restores all settings to their default values and saves to file."""
        self._save(self.DEFAULT_SETTINGS.copy())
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

        lang = manager.get("language", "zh-TW") or "zh-TW"
        stat_after = os.stat(settings_path)
        with _CACHE_LOCK:
            _ACTIVE_LANG_CACHE = (settings_path, stat_after.st_mtime_ns, stat_after.st_size, lang)
        return lang
    except Exception as e:
        logger.warning(f"Failed to read language setting: {e}")
        return "zh-TW"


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
    if lang != "zh-TW":
        candidates.append(base_dir / "zh-TW.json")

    for locale_path in candidates:
        if not locale_path.is_file():
            continue
        try:
            data = _load_locale_json(locale_path)
            if data is None:
                continue
            current = data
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
