"""Negative security and sensitive-temp-file cleanup contract tests."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

import pytest

from core_app.application.ingest.ephemeral_cookies import (
    EphemeralCookieFile,
    sweep_stale_cookie_files,
)
from core_app.infrastructure.database.transfer_db.queue_repository import QueueRepository
from core_app.infrastructure.database.transfer_db.transfer_database import TransferDatabaseConnection


def _raw_sqlite_bytes(db_path: Path) -> bytes:
    """Read main SQLite file plus any WAL/SHM sidecars for raw byte leak scanning."""
    chunks = []
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(f"{db_path}{suffix}")
        if candidate.is_file():
            chunks.append(candidate.read_bytes())
    return b"".join(chunks)


class TestPersistentSecurityNegativeContracts:
    """Ensure credentials, session cookies, and tokens never enter persisted DBs or logs."""

    def test_canary_secrets_absent_from_transfer_db_rows_and_raw_bytes(self, tmp_path, caplog):
        caplog.set_level(logging.DEBUG)
        db_path = tmp_path / "transfer_history.db"
        tdb = TransferDatabaseConnection(db_path=str(db_path))
        repo = QueueRepository(tdb)

        canary_cookie = "CANARY_NETSCAPE_SESSION_TOKEN_8f9e0d"
        canary_auth = "CANARY_BEARER_HEADER_SECRET_776655"
        canary_session = "CANARY_TELETHON_STRING_SESSION_443322"

        # Persist a sanitized web-ingest task record mimicking IngestService metadata.
        repo.create_main_task(
            {
                "task_id": "ingest-sec-1",
                "type": "web_ingest",
                "is_folder": False,
                "status": "queued",
                "total_size": 1024,
                "created_at": 1700000000.0,
                "updated_at": 1700000000.0,
                "local_path": "",
                "remote_id": 1,
            }
        )
        repo.create_sub_tasks_bulk(
            [
                {
                    "sub_task_id": "ingest-sec-1",
                    "main_task_id": "ingest-sec-1",
                    "status": "queued",
                    "stage": "resolving",
                    "local_path": "",
                    "remote_id": 1,
                    "total_size": 1024,
                    "file_hash": "",
                    "file_details_json": json.dumps(
                        {
                            "name": "clip.mp4",
                            "ingest_strategy": "ytdlp_mux",
                            "source_domain": "example.com",
                            "last_log": "Resolved media metadata successfully.",
                        }
                    ),
                }
            ]
        )

        # Also exercise ephemeral cookie formatting while capturing logs.
        cookies = [
            {
                "name": "SID",
                "value": canary_cookie,
                "domain": ".example.com",
                "path": "/",
                "secure": True,
                "http_only": True,
            }
        ]
        with EphemeralCookieFile(cookies, staging_dir=tmp_path / ".cookies") as jar:
            assert jar.cookie_path is not None and jar.cookie_path.is_file()
            assert canary_cookie.encode("utf-8") in jar.cookie_path.read_bytes()

        # Assert: zero canary secrets appear in SQL rows, raw SQLite/WAL bytes, or captured logs.
        with tdb.locked_connection() as conn:
            dump = "\n".join(conn.iterdump())
        raw_bytes = _raw_sqlite_bytes(db_path)
        logs_text = caplog.text

        for canary in (canary_cookie, canary_auth, canary_session):
            assert canary not in dump
            assert canary.encode("utf-8") not in raw_bytes
            assert canary not in logs_text


class TestEphemeralCookieCleanupContracts:
    """Ensure temporary cookie jars and yt-dlp configs are wiped even on abnormal termination."""

    @pytest.mark.parametrize(
        "exc_cls",
        [RuntimeError, KeyboardInterrupt, asyncio.CancelledError],
    )
    def test_cookie_and_config_removed_on_abnormal_exit(self, tmp_path, exc_cls):
        staging = tmp_path / ".cookies"
        cookies = [{"name": "AUTH", "value": "SUPER_SECRET_COOKIE_VAL", "domain": "example.org"}]
        captured_cookie_path = None
        captured_config_path = None

        with pytest.raises(exc_cls):
            with EphemeralCookieFile(cookies, staging_dir=staging) as jar:
                captured_cookie_path = jar.cookie_path
                captured_config_path = jar.config_path
                assert captured_cookie_path is not None and captured_cookie_path.exists()
                assert captured_config_path is not None and captured_config_path.exists()
                raise exc_cls("simulated crash")

        assert captured_cookie_path is not None and not captured_cookie_path.exists()
        assert captured_config_path is not None and not captured_config_path.exists()
        assert list(staging.glob("*")) == []

    def test_sweep_stale_cookie_files_cleans_orphans_and_preserves_unrelated_files(self, tmp_path):
        staging = tmp_path / ".cookies"
        staging.mkdir(parents=True)
        stale_cookie = staging / "cookies_orphan_123.txt"
        stale_cfg = staging / "ytdlp_cfg_orphan_123.conf"
        unrelated = staging / "keep_me.txt"

        stale_cookie.write_text("SECRET_ORPHAN_COOKIE", encoding="utf-8")
        stale_cfg.write_text("--cookies stale", encoding="utf-8")
        unrelated.write_text("safe", encoding="utf-8")

        removed = sweep_stale_cookie_files(base_dir=staging)

        assert removed == 2
        assert not stale_cookie.exists()
        assert not stale_cfg.exists()
        assert unrelated.exists()
