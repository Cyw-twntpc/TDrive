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
