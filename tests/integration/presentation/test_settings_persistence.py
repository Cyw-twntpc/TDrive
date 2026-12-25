import pytest
import os
import json

from core_app.core.settings_manager import SettingsManager


class TestSettingsPersistenceE2E:
    @pytest.fixture(autouse=True)
    def setup(self, tmp_path):
        self.tmp_path = tmp_path
        self.settings_dir = str(tmp_path / "settings")
        os.makedirs(self.settings_dir, exist_ok=True)

    def _make_manager(self):
        return SettingsManager(settings_dir=self.settings_dir)

    def test_save_and_verify_physical_file(self):
        mgr = self._make_manager()
        mgr.set("language", "en-US")

        settings_file = os.path.join(self.settings_dir, "settings.json")
        assert os.path.exists(settings_file)

        with open(settings_file, "r", encoding="utf-8") as f:
            data = json.load(f)
        assert data["language"] == "en-US"

    def test_new_instance_reads_persisted_values(self):
        mgr1 = self._make_manager()
        mgr1.set("theme", "dark")
        mgr1.set("language", "ja-JP")

        mgr2 = self._make_manager()
        assert mgr2.get("theme") == "dark"
        assert mgr2.get("language") == "ja-JP"

    def test_missing_settings_file_restores_defaults(self):
        mgr = self._make_manager()
        settings_file = os.path.join(self.settings_dir, "settings.json")

        os.remove(settings_file)

        result = mgr.get_all()
        assert result["language"] == SettingsManager.DEFAULT_SETTINGS["language"]
        assert result["theme"] == SettingsManager.DEFAULT_SETTINGS["theme"]

    def test_corrupted_json_restores_defaults(self):
        mgr = self._make_manager()
        settings_file = os.path.join(self.settings_dir, "settings.json")

        with open(settings_file, "w", encoding="utf-8") as f:
            f.write("{invalid json content!!!")

        result = mgr.get_all()
        assert result == SettingsManager.DEFAULT_SETTINGS

    def test_multiple_keys_persisted(self):
        mgr = self._make_manager()
        mgr.set("language", "ko-KR")
        mgr.set("theme", "auto")
        mgr.set("defaultDownloadPath", "/downloads")
        mgr.set("useDefaultDownloadPath", True)

        mgr2 = self._make_manager()
        assert mgr2.get("language") == "ko-KR"
        assert mgr2.get("theme") == "auto"
        assert mgr2.get("defaultDownloadPath") == "/downloads"
        assert mgr2.get("useDefaultDownloadPath") is True

    def test_get_all_normalizes_legacy_types_and_preserves_custom_keys(self):
        settings_path = os.path.join(self.settings_dir, "settings.json")
        payload = {
            "useDefaultDownloadPath": "true",
            "autoCheckUpdates": "false",
            "maxConcurrentTransfers": "5",
            "previewCacheLimitGb": "not-an-int",
            "uploadSpeedLimitMbps": "2.5",
            "downloadSpeedLimitMbps": float("nan"),
            "showTrayMinimizeNotification": "bogus",
            "language": None,
            "lastIngestFolderId": 42,
            "lastIngestSubtitleLangs": ["en", "zh"],
            "customKey": "customVal",
        }
        with open(settings_path, "w", encoding="utf-8") as f:
            json.dump(payload, f)

        mgr = self._make_manager()
        settings = mgr.get_all()
        assert settings["useDefaultDownloadPath"] is True
        assert settings["autoCheckUpdates"] is False
        assert settings["maxConcurrentTransfers"] == 5
        assert settings["previewCacheLimitGb"] == 3
        assert settings["uploadSpeedLimitMbps"] == 2.5
        assert settings["downloadSpeedLimitMbps"] == 0.0
        assert settings["showTrayMinimizeNotification"] is True
        assert settings["language"] == "zh-TW"
        assert settings["lastIngestFolderId"] == 42
        assert settings["lastIngestSubtitleLangs"] == ["en", "zh"]
        assert settings["customKey"] == "customVal"
        assert mgr.get("useDefaultDownloadPath") is True
        assert mgr.get("autoCheckUpdates") is False

        # Cached reads must not share list instances with callers.
        settings["lastIngestSubtitleLangs"].append("mutated")
        assert "mutated" not in mgr.get_all()["lastIngestSubtitleLangs"]

    def test_set_and_set_many_normalize_values(self):
        mgr = self._make_manager()
        mgr.set("maxConcurrentTransfers", "6")
        mgr.set("uploadSpeedLimitMbps", "1.25")
        mgr.set("autoCheckUpdates", "false")
        mgr.set("customKey", "customVal")
        mgr.set_many(
            {
                "useDefaultDownloadPath": "true",
                "maxConcurrentTransfers": True,
                "downloadSpeedLimitMbps": "NaN",
                "previewCacheLimitGb": "not-an-int",
                "lastIngestSubtitleLangs": ["en", "ja"],
                "lastIngestFolderId": 99,
                "anotherCustom": 123,
            }
        )

        settings = mgr.get_all()
        assert settings["maxConcurrentTransfers"] == 3
        assert settings["uploadSpeedLimitMbps"] == 1.25
        assert settings["autoCheckUpdates"] is False
        assert settings["useDefaultDownloadPath"] is True
        assert settings["downloadSpeedLimitMbps"] == 0.0
        assert settings["previewCacheLimitGb"] == 3
        assert settings["lastIngestSubtitleLangs"] == ["en", "ja"]
        assert settings["lastIngestFolderId"] == 99
        assert settings["customKey"] == "customVal"
        assert settings["anotherCustom"] == 123

        mgr2 = self._make_manager()
        persisted = mgr2.get_all()
        assert persisted["useDefaultDownloadPath"] is True
        assert persisted["autoCheckUpdates"] is False
        assert persisted["lastIngestFolderId"] == 99
        assert persisted["anotherCustom"] == 123
