"""Unit tests for Test Mode configuration, CLI/env parsing, and sandbox lifecycle."""

import json
from pathlib import Path

from core_app.core.test_mode import (
    TestModeConfig,
    TestModeRuntime,
    activate_test_mode,
    deactivate_test_mode,
    get_active_test_mode,
    is_test_mode_enabled,
    load_or_create_test_config,
    parse_test_mode_args,
)


class TestTestModeConfigAndParsing:
    def test_parse_returns_none_when_disabled(self, tmp_path: Path):
        assert parse_test_mode_args([], tmp_path, env={}) is None
        assert parse_test_mode_args(["--foo"], tmp_path, env={"TDRIVE_TEST_MODE": "0"}) is None

    def test_parse_cli_flags_and_env(self, tmp_path: Path):
        spec = parse_test_mode_args(
            ["--test-mode", "--test-reset", "--test-data-dir", str(tmp_path / "sb")],
            tmp_path,
            env={},
        )
        assert spec is not None
        assert spec.enabled is True
        assert spec.reset_data is True
        assert spec.sandbox_root == (tmp_path / "sb").resolve()
        assert spec.config_path == (tmp_path / "sb" / "test_config.json").resolve()

        env_spec = parse_test_mode_args(
            [],
            tmp_path,
            env={"TDRIVE_TEST_MODE": "1", "TDRIVE_TEST_CONFIG": str(tmp_path / "custom.json")},
        )
        assert env_spec is not None
        assert env_spec.config_path == (tmp_path / "custom.json").resolve()

    def test_load_or_create_merges_defaults_and_clamps(self, tmp_path: Path):
        cfg_path = tmp_path / "test_config.json"
        created = load_or_create_test_config(cfg_path)
        assert cfg_path.is_file()
        assert created == TestModeConfig()

        cfg_path.write_text(
            json.dumps(
                {
                    "transfer": {"worker_bot_count": 99, "rpc_latency_ms": -5, "upload_speed_mb_per_sec": 12.5},
                    "seed": {"seed_drive_samples": False},
                }
            ),
            encoding="utf-8",
        )
        loaded = load_or_create_test_config(cfg_path)
        assert loaded.transfer.worker_bot_count == 5
        assert loaded.transfer.rpc_latency_ms == 0
        assert loaded.transfer.upload_speed_mb_per_sec == 12.5
        assert loaded.seed.seed_drive_samples is False
        assert loaded.seed.seed_telegram_browser_samples is True

    def test_runtime_reset_preserves_config_and_clears_data(self, tmp_path: Path):
        spec = parse_test_mode_args(["--test-mode", "--test-data-dir", str(tmp_path / "sandbox")], tmp_path, env={})
        assert spec is not None
        runtime = TestModeRuntime(spec)
        try:
            marker_user = runtime.user_data_dir / "marker.txt"
            marker_user.write_text("old", encoding="utf-8")
            marker_blob = runtime.mock_telegram_dir / "stale.bin"
            marker_blob.write_bytes(b"stale")
            runtime.config_path.write_text(json.dumps({"transfer": {"rpc_latency_ms": 0}}), encoding="utf-8")

            runtime.reset_sandbox_data()
            assert runtime.config_path.is_file()
            assert not marker_user.exists()
            assert not marker_blob.exists()
            assert runtime.user_data_dir.is_dir()
            assert runtime.logs_dir.is_dir()
            assert runtime.mock_telegram_dir.is_dir()
        finally:
            runtime.close()

    def test_activation_lifecycle(self, tmp_path: Path):
        spec = parse_test_mode_args(["--test-mode", "--test-data-dir", str(tmp_path / "act")], tmp_path, env={})
        assert spec is not None
        runtime = TestModeRuntime(spec)
        assert is_test_mode_enabled() is False
        try:
            activate_test_mode(runtime)
            assert is_test_mode_enabled() is True
            assert get_active_test_mode() is runtime
        finally:
            deactivate_test_mode()
            runtime.close()
        assert is_test_mode_enabled() is False
