"""Contract tests for v2 migrations floor/idempotency and diagnostics secret redaction."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

from core_app.infrastructure.database.transfer_db.queue_repository import QueueRepository
from core_app.infrastructure.database.transfer_db.transfer_database import TransferDatabaseConnection
from core_app.migrations import (
    CURRENT_DATA_VERSION,
    MIN_SUPPORTED_DATA_VERSION,
    clear_runtime_schema_migrations,
    migrate_transfer_db_compat,
    register_schema_migration,
    repair_v230_stalled_transfer_queue,
    run_schema_migrations,
    SchemaMigration,
)
from core_app.presentation.web_bridge.service_diagnostics import collect_system_diagnostics


class TestMigrationFloorContracts:
    """Verify v2 minimum floor enforcement and idempotent transfer compat hooks."""

    def test_v1_schema_migrations_are_rejected(self, in_memory_db):
        conn = in_memory_db.main_db._get_conn()
        cursor = conn.cursor()
        try:
            clear_runtime_schema_migrations()
            called = []
            register_schema_migration(
                "main_db",
                SchemaMigration(
                    version=1,
                    name="invalid_v1",
                    apply=lambda _cur: called.append(True),
                ),
            )
            assert MIN_SUPPORTED_DATA_VERSION == 2
            assert CURRENT_DATA_VERSION >= MIN_SUPPORTED_DATA_VERSION
            applied = run_schema_migrations(cursor, (), db_name="main_db")
            assert applied == []
            assert called == []
        finally:
            clear_runtime_schema_migrations()

    def test_transfer_compat_repair_is_idempotent(self, tmp_path):
        # Arrange: seed stalled tasks mimicking v2.3.0 state
        tdb = TransferDatabaseConnection(db_path=str(tmp_path / "compat_transfer.db"))
        repo = QueueRepository(tdb)
        repo.create_main_task(
            {
                "task_id": "stalled-1",
                "type": "upload",
                "is_folder": False,
                "status": "transferring",
                "total_size": 500,
                "created_at": 1.0,
                "updated_at": 1.0,
                "local_path": str(tmp_path / "a.bin"),
                "remote_id": 1,
            }
        )
        repo.create_sub_tasks_bulk(
            [
                {
                    "sub_task_id": "stalled-1",
                    "main_task_id": "stalled-1",
                    "status": "transferring",
                    "local_path": str(tmp_path / "a.bin"),
                    "remote_id": 1,
                    "total_size": 500,
                    "file_hash": "h1",
                }
            ]
        )

        # Act: apply compat migrations twice using a real SQLite cursor
        with tdb.locked_connection() as conn:
            cur = conn.cursor()
            migrate_transfer_db_compat(cur)
            conn.commit()
            second = repair_v230_stalled_transfer_queue(cur)
            conn.commit()
            status = conn.execute("SELECT status FROM main_tasks WHERE task_id = 'stalled-1'").fetchone()["status"]

        # Assert
        assert status == "paused"
        assert second == {
            "reconciled_completed": 0,
            "paused_main_tasks": 0,
            "paused_sub_tasks": 0,
        }


class TestDiagnosticsRedactionContract:
    """Verify collect_system_diagnostics() never leaks credentials, tokens, keys, or private paths."""

    def test_diagnostics_payload_excludes_all_canary_secrets(self, tmp_path):
        # Arrange: populate realistic canary secrets across state, mocks, and error messages
        canaries = [
            "CANARY_SESSION_STRING_999",
            "CANARY_API_HASH_abcdef123456",
            "123456789:CANARY_BOT_TOKEN_xyz",
            "CANARY_INVITE_HASH_secret",
            "CANARY_64_HEX_" + "a" * 50,
            str(tmp_path / "secret_local_thumbs.db"),
        ]
        bot = MagicMock()
        bot.is_connected.return_value = True
        client = MagicMock()
        client.is_connected.return_value = True
        client.session.save.return_value = canaries[0]

        preview_cache = MagicMock()
        preview_cache.get_total_size.side_effect = RuntimeError(f"boom {canaries[2]} {canaries[5]}")

        thumb_path = tmp_path / "secret_local_thumbs.db"
        thumb_path.write_bytes(b"sqlite")

        state = SimpleNamespace(
            client=client,
            clients_pool=[bot],
            api_id=123456,
            api_hash=canaries[1],
            phone="+15551234567",
            relay_channel_id=-100999,
            relay_invite_hash=canaries[3],
            group_id_map={1: -100111},
            active_group_index=1,
            current_group_msg_count=12,
            max_group_messages=995000,
        )
        service = SimpleNamespace(
            _shared_state=state,
            _preview_cache=preview_cache,
            thumb_manager=SimpleNamespace(db_path=str(thumb_path)),
            _has_unsynced_db_changes=lambda: False,
            _has_unsynced_share_db_changes=lambda: False,
            _has_unsynced_forward_db_changes=lambda: False,
            vendor_manager=SimpleNamespace(get_all_statuses=lambda: {"vlc": {"installed": False}}),
            ingest_service=SimpleNamespace(get_ingest_tools_status=lambda: {"ytdlp": {"installed": False}}),
        )

        # Act
        payload = collect_system_diagnostics(service)
        serialized = json.dumps(payload, ensure_ascii=False)

        # Assert: zero canary secrets or phone numbers appear anywhere in JSON output
        assert payload["success"] is True
        assert payload["relay_ready"] is True
        assert payload["worker_bots_connected"] == 1
        assert "+15551234567" not in serialized
        for secret in canaries:
            assert secret not in serialized, f"Leaked secret in diagnostics: {secret}"
