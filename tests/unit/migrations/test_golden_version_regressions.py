"""Persistent golden historical fixture regressions for v2.0.0 and v2.3.0 compatibility."""

from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from core_app.core import crypto_handler
from core_app.migrations import (
    clear_legacy_key_caches,
    decrypt_secure_data_compat,
    decrypt_with_migrations,
    migrate_info_json_if_legacy,
    migrate_main_db,
    migrate_secure_file_if_legacy,
    migrate_transfer_db,
    recover_orphaned_task_thumbnails,
    repair_v230_stalled_transfer_queue,
)

GOLDEN_ROOT = Path(__file__).resolve().parents[2] / "fixtures" / "golden"
META_PATH = GOLDEN_ROOT / "v2.0.0" / "fixture_meta.json"


def _load_meta() -> dict:
    return json.loads(META_PATH.read_text(encoding="utf-8"))


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _patch_synthetic_keyring(monkeypatch, meta: dict) -> None:
    """Bind deterministic synthetic pepper/HWID so golden fixtures are machine-independent."""
    crypto_handler.clear_key_caches()
    clear_legacy_key_caches()
    monkeypatch.setattr(crypto_handler, "_get_pepper", lambda: meta["synthetic_pepper"].encode("utf-8"))
    monkeypatch.setattr(crypto_handler.machineid, "id", lambda: meta["synthetic_hwid"])
    monkeypatch.setattr(crypto_handler, "_is_real_keyring", lambda: False)


class TestGoldenFixtureImmutability:
    """Ensure checked-in golden archives are never mutated in place."""

    def test_golden_fixture_sha256_manifest_matches(self):
        meta = _load_meta()
        assert meta["sha256"], "Golden manifest must list fixture checksums"
        for rel_path, expected_digest in meta["sha256"].items():
            target = GOLDEN_ROOT / rel_path
            assert target.is_file(), f"Missing golden fixture: {rel_path}"
            assert _sha256_file(target) == expected_digest, f"Golden fixture modified: {rel_path}"


class TestGoldenV200CryptoRegressions:
    """Verify v2.0.0 encrypted session, info.json, and file chunks remain readable and rewrappable."""

    def test_v200_session_decrypts_and_rewraps_in_tmp_copy(self, tmp_path, monkeypatch):
        meta = _load_meta()
        _patch_synthetic_keyring(monkeypatch, meta)
        src = GOLDEN_ROOT / "v2.0.0" / "legacy_session.enc"
        work_copy = tmp_path / "session.enc"
        shutil.copy2(src, work_copy)
        original_text = work_copy.read_text(encoding="utf-8")

        decrypted_only = decrypt_secure_data_compat(original_text, meta["api_id"])
        assert decrypted_only == meta["expected_session_payload"]

        migrated = migrate_secure_file_if_legacy(str(work_copy), meta["api_id"])
        assert migrated == meta["expected_session_payload"]
        # Rewrapped ciphertext must differ from legacy v2.0.0 bytes and still decrypt cleanly.
        rewrapped_text = work_copy.read_text(encoding="utf-8")
        assert rewrapped_text != original_text
        assert crypto_handler.decrypt_secure_data(rewrapped_text, meta["api_id"]) == meta["expected_session_payload"]

    def test_v200_info_json_decrypts_and_rewraps_in_tmp_copy(self, tmp_path, monkeypatch):
        meta = _load_meta()
        _patch_synthetic_keyring(monkeypatch, meta)
        src = GOLDEN_ROOT / "v2.0.0" / "legacy_info.json"
        work_copy = tmp_path / "info.json"
        shutil.copy2(src, work_copy)
        original_blob = json.loads(work_copy.read_text(encoding="utf-8"))["secure_data_blob"]

        api_id_int, payload = migrate_info_json_if_legacy(str(work_copy))
        assert api_id_int == int(meta["api_id"])
        assert payload == meta["expected_info_payload"]

        new_blob = json.loads(work_copy.read_text(encoding="utf-8"))["secure_data_blob"]
        assert new_blob != original_blob
        assert crypto_handler.decrypt_secure_data(new_blob, meta["api_id"]) == meta["expected_info_payload"]

    def test_v200_file_chunk_decrypts_via_migration_hook(self):
        meta = _load_meta()
        chunk_bytes = (GOLDEN_ROOT / "v2.0.0" / "legacy_chunk.enc").read_bytes()
        primary_key = crypto_handler.generate_key(meta["chunk_password"], meta["chunk_salt"])

        plaintext = decrypt_with_migrations(
            chunk_bytes,
            primary_key,
            "file_chunk",
            meta["chunk_password"],
            meta["chunk_salt"],
        )
        assert plaintext.decode("utf-8") == meta["expected_chunk_plaintext_utf8"]


class TestGoldenDatabaseRegressions:
    """Verify v2.0.0 main_db and v2.3.0 transfer_history.db upgrade cleanly without data loss."""

    def test_v200_main_db_adds_forward_key_and_preserves_rows(self, tmp_path):
        src = GOLDEN_ROOT / "v2.0.0" / "legacy_main_db.sqlite"
        work_db = tmp_path / "main_db.sqlite"
        shutil.copy2(src, work_db)

        conn = sqlite3.connect(work_db)
        try:
            cur = conn.cursor()
            applied_first = migrate_main_db(cur)
            conn.commit()
            cols = {row[1] for row in cur.execute("PRAGMA table_info(files)").fetchall()}
            indexes = {row[1] for row in cur.execute("PRAGMA index_list(files)").fetchall()}
            file_row = cur.execute("SELECT id, size, hash FROM files WHERE id = 10").fetchone()
            applied_second = migrate_main_db(cur)
        finally:
            conn.close()

        assert "forward_key" in cols
        assert "preview_ver" in cols
        assert "format_ver" in cols
        assert "source_hash" in cols
        assert "thumb_pack_msg_id" in cols
        assert "thumb_offset" in cols
        assert "thumb_length" in cols
        assert "idx_files_forward_key" in indexes
        assert "idx_files_thumb_pack" in indexes
        assert "idx_files_format_ver" in indexes
        assert "idx_files_source_hash" in indexes
        assert file_row == (10, 4096, "abc123")
        assert applied_first == [
            "main_add_files_forward_key",
            "main_add_files_preview_ver",
            "main_add_thumb_packs",
            "main_add_files_format_ver",
            "main_add_files_source_hash",
            "main_add_files_map_sender_id",
        ]
        assert applied_second == [
            "main_add_files_forward_key",
            "main_add_files_preview_ver",
            "main_add_thumb_packs",
            "main_add_files_format_ver",
            "main_add_files_source_hash",
            "main_add_files_map_sender_id",
        ]

    @pytest.mark.asyncio
    async def test_v230_transfer_db_repairs_stalled_queue_and_recovers_thumbnail(self, tmp_path):
        src_tdb = GOLDEN_ROOT / "v2.3.0" / "stalled_transfer_history.db"
        work_tdb = tmp_path / "transfer_history.db"
        shutil.copy2(src_tdb, work_tdb)

        src_mdb = GOLDEN_ROOT / "v2.0.0" / "legacy_main_db.sqlite"
        work_mdb = tmp_path / "main_db.sqlite"
        shutil.copy2(src_mdb, work_mdb)

        tconn = sqlite3.connect(work_tdb)
        tconn.row_factory = sqlite3.Row
        try:
            cur = tconn.cursor()
            migrate_transfer_db(cur)
            tconn.commit()
            main_status = cur.execute("SELECT status FROM main_tasks WHERE task_id = 'golden-stalled-1'").fetchone()[
                "status"
            ]
            sub_status = cur.execute("SELECT status FROM sub_tasks WHERE sub_task_id = 'golden-stalled-1'").fetchone()[
                "status"
            ]
            second_repair = repair_v230_stalled_transfer_queue(cur)
            tconn.commit()
        finally:
            tconn.close()

        assert main_status == "paused"
        assert sub_status == "paused"
        assert second_repair == {"reconciled_completed": 0, "paused_main_tasks": 0, "paused_sub_tasks": 0}

        # Verify orphaned task_thumbnails row from v2.3.0 recovers into local thumb cache & main_db.
        class _DbCtx:
            def __init__(self, path: Path):
                self._path = path

            def locked_connection(self):
                return _ConnCtx(self._path)

            def batch_write(self):
                return _NoopCtx()

            def transaction(self):
                return _ConnCtx(self._path)

        class _NoopCtx:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        class _ConnCtx:
            def __init__(self, path: Path):
                self._path = path
                self._conn = None

            def __enter__(self):
                self._conn = sqlite3.connect(self._path)
                self._conn.row_factory = sqlite3.Row
                return self._conn

            def __exit__(self, exc_type, *_args):
                if exc_type is None:
                    self._conn.commit()
                else:
                    self._conn.rollback()
                self._conn.close()
                return False

        thumb_manager = MagicMock()
        queue_repo = MagicMock(db=_DbCtx(work_tdb), get_all_task_thumbnails=None, delete_task_thumbnails_by_ids=None)
        main_db = _DbCtx(work_mdb)
        shared_state = MagicMock(group_id=None, client=None)

        stats = await recover_orphaned_task_thumbnails(
            queue_repo=queue_repo,
            main_db=main_db,
            thumb_manager=thumb_manager,
            metadata_manager=None,
            client=None,
            shared_state=shared_state,
        )
        assert stats["recovered_files"] == 1
        assert stats["purged_stale"] == 0
        thumb_manager.save_thumbnails.assert_called_once_with({10: b"\xff\xd8\xff\xe0"})
