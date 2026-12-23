"""Unit tests for Help Center active session log reading, filtering, redaction, and bridge signal."""

import asyncio
import json
import os
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from core_app.core import logger_config
from core_app.presentation.web_bridge.bridge_mixins.system_mixin import SystemBridgeMixin
from core_app.presentation.web_bridge.service_diagnostics import _sanitize_log_text, read_session_logs


def _write_jsonl(path, entries):
    with open(path, "w", encoding="utf-8") as fh:
        for item in entries:
            if isinstance(item, str):
                fh.write(item + "\n")
            else:
                fh.write(json.dumps(item, ensure_ascii=False) + "\n")


class TestActiveLogPath:
    def test_prefers_active_debug_path_when_present(self, tmp_path, monkeypatch):
        log_dir = tmp_path / "logs"
        log_dir.mkdir()
        active = log_dir / "tdrive_2026-01-01_10-00-00.json.log"
        newer = log_dir / "tdrive_2026-01-02_10-00-00.json.log"
        active.write_text("", encoding="utf-8")
        newer.write_text("", encoding="utf-8")
        os.utime(active, (time.time() - 100, time.time() - 100))
        os.utime(newer, (time.time(), time.time()))
        monkeypatch.setattr(logger_config, "LOG_DIR", str(log_dir))
        monkeypatch.setattr(logger_config, "_ACTIVE_DEBUG_LOG_PATH", str(active))
        assert logger_config.get_active_log_path() == str(active)

    def test_fallback_excludes_info_log_and_picks_newest(self, tmp_path, monkeypatch):
        log_dir = tmp_path / "logs"
        log_dir.mkdir()
        older = log_dir / "tdrive_2026-01-01_10-00-00.json.log"
        newest = log_dir / "tdrive_2026-01-02_10-00-00.json.log"
        info_log = log_dir / "tdrive_2026-01-03_10-00-00_info.json.log"
        older.write_text("", encoding="utf-8")
        newest.write_text("", encoding="utf-8")
        info_log.write_text("", encoding="utf-8")
        now = time.time()
        os.utime(older, (now - 200, now - 200))
        os.utime(newest, (now - 50, now - 50))
        os.utime(info_log, (now, now))
        monkeypatch.setattr(logger_config, "LOG_DIR", str(log_dir))
        monkeypatch.setattr(logger_config, "_ACTIVE_DEBUG_LOG_PATH", None)
        assert logger_config.get_active_log_path() == str(newest)

    def test_returns_none_for_missing_or_empty_dir(self, tmp_path, monkeypatch):
        missing = tmp_path / "nonexistent"
        monkeypatch.setattr(logger_config, "LOG_DIR", str(missing))
        monkeypatch.setattr(logger_config, "_ACTIVE_DEBUG_LOG_PATH", None)
        assert logger_config.get_active_log_path() is None


class TestReadSessionLogs:
    def test_level_filtering_counts_truncation_and_raw_lines(self, tmp_path, monkeypatch):
        log_dir = tmp_path / "logs"
        log_dir.mkdir()
        log_file = log_dir / "tdrive_session.json.log"
        _write_jsonl(
            log_file,
            [
                {"timestamp": "12-23 01:00:01", "level": "DEBUG", "name": "a", "message": "dbg"},
                {"timestamp": "12-23 01:00:02", "level": "INFO", "name": "b", "message": "inf1"},
                "plain non-json line",
                {"timestamp": "12-23 01:00:03", "level": "WARNING", "name": "c", "message": "warn"},
                {"timestamp": "12-23 01:00:04", "level": "ERROR", "name": "d", "message": "err1"},
                {"timestamp": "12-23 01:00:05", "level": "CRITICAL", "name": "e", "message": "crit"},
            ],
        )
        monkeypatch.setattr(logger_config, "LOG_DIR", str(log_dir))
        monkeypatch.setattr(logger_config, "_ACTIVE_DEBUG_LOG_PATH", str(log_file))

        res_all = read_session_logs(level="invalid_lvl", limit=500)
        assert res_all["success"] is True
        assert res_all["level"] == "ALL"
        assert res_all["file_name"] == "tdrive_session.json.log"
        assert "/" not in res_all["file_name"] and "\\" not in res_all["file_name"]
        assert res_all["total_lines"] == 6
        assert res_all["level_counts"] == {
            "ALL": 6,
            "DEBUG": 1,
            "INFO": 2,
            "WARNING": 1,
            "ERROR": 2,
        }
        assert res_all["entries"][2]["name"] == "raw"

        res_err = read_session_logs(level="ERROR", limit=500)
        assert [e["level"] for e in res_err["entries"]] == ["ERROR", "CRITICAL"]

        res_trunc = read_session_logs(level="ALL", limit=2)
        assert res_trunc["truncated"] is True
        assert res_trunc["matched_count"] == 6
        assert [e["message"] for e in res_trunc["entries"]] == ["err1", "crit"]

    def test_missing_log_file_returns_empty_success(self, tmp_path, monkeypatch):
        empty_dir = tmp_path / "empty_logs"
        empty_dir.mkdir()
        monkeypatch.setattr(logger_config, "LOG_DIR", str(empty_dir))
        monkeypatch.setattr(logger_config, "_ACTIVE_DEBUG_LOG_PATH", None)
        res = read_session_logs("DEBUG", 100)
        assert res["success"] is True
        assert res["file_name"] == ""
        assert res["entries"] == []
        assert res["total_lines"] == 0

    def test_sanitizes_tokens_proxy_creds_and_auth_headers(self, tmp_path, monkeypatch):
        raw = (
            "GET http://127.0.0.1:9999/stream/1?token=secretTok123&foo=bar "
            "via socks5://alice:s3cr3t@proxy.local:1080 "
            "Authorization: Bearer abc.def.ghi"
        )
        sanitized = _sanitize_log_text(raw)
        assert "secretTok123" not in sanitized
        assert "alice" not in sanitized and "s3cr3t" not in sanitized
        assert "abc.def.ghi" not in sanitized
        assert "?token=***" in sanitized
        assert "socks5://***:***@proxy.local:1080" in sanitized
        assert "Authorization: Bearer ***" in sanitized

        log_dir = tmp_path / "logs"
        log_dir.mkdir()
        log_file = log_dir / "tdrive_redact.json.log"
        _write_jsonl(
            log_file,
            [
                {
                    "timestamp": "12-23 02:00:00",
                    "level": "ERROR",
                    "name": "net",
                    "message": raw,
                    "exception": "Traceback http://user:pw@host:8080/x?a=1&token=XYZ999",
                }
            ],
        )
        monkeypatch.setattr(logger_config, "LOG_DIR", str(log_dir))
        monkeypatch.setattr(logger_config, "_ACTIVE_DEBUG_LOG_PATH", str(log_file))
        res = read_session_logs("ERROR", 50)
        entry = res["entries"][0]
        assert "secretTok123" not in entry["message"]
        assert "XYZ999" not in entry["exception"]
        assert "user:pw" not in entry["exception"]

    def test_invalid_utf8_bytes_are_replaced(self, tmp_path, monkeypatch):
        log_dir = tmp_path / "logs"
        log_dir.mkdir()
        log_file = log_dir / "tdrive_bin.json.log"
        log_file.write_bytes(b"hello \xff\xfe world\n")
        monkeypatch.setattr(logger_config, "LOG_DIR", str(log_dir))
        monkeypatch.setattr(logger_config, "_ACTIVE_DEBUG_LOG_PATH", str(log_file))
        res = read_session_logs("ALL", 50)
        assert res["success"] is True
        assert len(res["entries"]) == 1
        assert "hello" in res["entries"][0]["message"]


@pytest.mark.asyncio
async def test_system_bridge_get_session_logs_async_emits_result():
    emitted = {}

    class _DummyBridge(SystemBridgeMixin):
        def __init__(self):
            self.queryResultReady = MagicMock()
            self._service = SimpleNamespace(
                get_session_logs=lambda level, limit: {
                    "success": True,
                    "level": level,
                    "limit": limit,
                    "entries": [],
                }
            )

        def _run_background_task(self, coro, signal, request_id):
            emitted["signal"] = signal
            emitted["request_id"] = request_id
            emitted["coro"] = coro

    bridge = _DummyBridge()
    bridge.get_session_logs_async("WARNING", 120, "req-logs-1")
    result = await emitted["coro"]
    assert emitted["signal"] is bridge.queryResultReady
    assert emitted["request_id"] == "req-logs-1"
    assert result == {"success": True, "level": "WARNING", "limit": 120, "entries": []}
    await asyncio.sleep(0)
