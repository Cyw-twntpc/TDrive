"""Unit and regression tests for v2.9.0 -> v2.10.0 snapshot_compat and FTS5 migration."""

from __future__ import annotations

from datetime import datetime, timezone
import gzip
import sqlite3
from unittest.mock import AsyncMock, MagicMock

import pytest

from core_app.core import crypto_handler as cr
from core_app.core.shared_state import SharedState
from core_app.infrastructure.database.main_db.transaction_logger import TransactionLogger
from core_app.infrastructure.telegram.metadata_manager import MetadataManager
from core_app.infrastructure.telegram.snapshot_codec import parse_snapshot_caption
from core_app.migrations import (
    LEGACY_MAIN_FTS_TRIGGERS,
    decode_legacy_snapshot_payload,
    strip_legacy_main_fts5_objects,
)


def _make_state(group_id: int = -1001, api_id: int = 123456) -> SharedState:
    state = SharedState()
    state.api_id = api_id
    state.group_id = group_id
    state.group_id_map = {1: group_id}
    state.is_logged_in = True
    return state


def _create_legacy_v290_main_db_bytes() -> bytes:
    """Build a synthetic v2.9.0 main_db SQLite binary with main-schema FTS5 and thumb_packs."""
    src = sqlite3.connect(":memory:")
    src.executescript(
        """
        CREATE TABLE folders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            parent_id INTEGER,
            name TEXT NOT NULL,
            total_size REAL DEFAULT 0,
            modif_date REAL,
            thumbs_db_msg_id INTEGER,
            thumbs_db_hash TEXT,
            folder_type TEXT DEFAULT 'normal',
            icon_data TEXT DEFAULT NULL,
            UNIQUE (parent_id, name)
        );
        CREATE TABLE files (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            hash TEXT UNIQUE NOT NULL,
            size REAL NOT NULL,
            preview_msg_id INTEGER,
            preview_hash TEXT,
            preview_ver INTEGER DEFAULT NULL,
            format_ver TEXT DEFAULT NULL,
            map_msg_id INTEGER,
            thumb_src_folder_id INTEGER,
            has_thumb BOOLEAN DEFAULT 0,
            thumb_pack_msg_id INTEGER DEFAULT NULL,
            thumb_offset INTEGER DEFAULT NULL,
            thumb_length INTEGER DEFAULT NULL
        );
        CREATE TABLE thumb_packs (
            msg_id INTEGER PRIMARY KEY,
            pack_hash TEXT NOT NULL,
            total_entries INTEGER NOT NULL,
            total_bytes INTEGER NOT NULL,
            created_at REAL NOT NULL
        );
        CREATE TABLE file_folder_map (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            folder_id INTEGER NOT NULL,
            file_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            modif_date REAL,
            UNIQUE (folder_id, name)
        );
        CREATE TABLE trash_metadata (
            item_id INTEGER NOT NULL,
            item_type TEXT NOT NULL,
            original_parent_id INTEGER,
            original_name TEXT NOT NULL,
            trashed_date REAL NOT NULL,
            PRIMARY KEY (item_id, item_type)
        );
        CREATE TABLE worker_bots (
            bot_id INTEGER PRIMARY KEY,
            token TEXT UNIQUE NOT NULL,
            username TEXT NOT NULL,
            group_joined BOOLEAN DEFAULT 0
        );
        CREATE TABLE storage_groups (
            group_index INTEGER PRIMARY KEY,
            telegram_group_id INTEGER NOT NULL UNIQUE,
            group_name TEXT NOT NULL,
            created_at TEXT NOT NULL,
            msg_count INTEGER DEFAULT 0,
            is_active INTEGER DEFAULT 0
        );
        CREATE VIRTUAL TABLE main.search_index USING fts5(
            name, item_type UNINDEXED, item_id UNINDEXED, folder_id UNINDEXED,
            tokenize='porter unicode61'
        );
        CREATE TRIGGER main.folders_ai AFTER INSERT ON folders BEGIN
            INSERT INTO search_index(rowid, name, item_type, item_id, folder_id)
            VALUES ((new.id << 1), new.name, 'folder', new.id, new.parent_id);
        END;
        CREATE TRIGGER main.folders_ad AFTER DELETE ON folders BEGIN
            DELETE FROM search_index WHERE rowid = (old.id << 1);
        END;
        CREATE TRIGGER main.folders_au AFTER UPDATE OF name, parent_id ON folders BEGIN
            UPDATE search_index SET name=new.name, folder_id=new.parent_id WHERE rowid = (new.id << 1);
        END;
        CREATE TRIGGER main.files_ai AFTER INSERT ON file_folder_map BEGIN
            INSERT INTO search_index(rowid, name, item_type, item_id, folder_id)
            VALUES (((new.id << 1) | 1), new.name, 'file', new.id, new.folder_id);
        END;
        CREATE TRIGGER main.files_ad AFTER DELETE ON file_folder_map BEGIN
            DELETE FROM search_index WHERE rowid = ((old.id << 1) | 1);
        END;
        CREATE TRIGGER main.files_au AFTER UPDATE OF name, folder_id ON file_folder_map BEGIN
            UPDATE search_index SET name=new.name, folder_id=new.folder_id WHERE rowid = ((new.id << 1) | 1);
        END;
        INSERT INTO folders (id, parent_id, name, modif_date, folder_type) VALUES (1, NULL, 'TDrive', 100.0, 'normal');
        INSERT INTO folders (id, parent_id, name, modif_date, folder_type) VALUES (2, 1, 'LegacyDocs', 101.0, 'normal');
        INSERT INTO thumb_packs (msg_id, pack_hash, total_entries, total_bytes, created_at)
            VALUES (5001, 'packhash', 1, 128, 100.0);
        INSERT INTO files (id, hash, size, has_thumb, thumb_pack_msg_id, thumb_offset, thumb_length, format_ver)
            VALUES (10, 'abc123', 42, 1, 5001, 0, 128, '2.9.0');
        INSERT INTO file_folder_map (id, folder_id, file_id, name, modif_date)
            VALUES (20, 2, 10, 'notes.txt', 102.0);
        """
    )
    raw = src.serialize(name="main")
    src.close()
    return raw


class TestSnapshotCompatHooks:
    def test_decode_legacy_snapshot_payload_detects_binary_and_sql_dump(self):
        raw_sqlite = _create_legacy_v290_main_db_bytes()
        kind, payload = decode_legacy_snapshot_payload(gzip.compress(raw_sqlite))
        assert kind == "sqlite_binary"
        assert payload == raw_sqlite

        sql_text = "INSERT INTO folders VALUES (1, NULL, 'TDrive', 0, 1.0, NULL, NULL, 'normal', NULL);\n"
        kind_sql, payload_sql = decode_legacy_snapshot_payload(gzip.compress(sql_text.encode("utf-8")))
        assert kind_sql == "sql_dump"
        assert payload_sql == sql_text

    def test_strip_legacy_main_fts5_objects_only_drops_main_schema_and_is_idempotent(self):
        conn = sqlite3.connect(":memory:")
        try:
            conn.execute("CREATE TABLE main.folders (id INTEGER PRIMARY KEY, parent_id INTEGER, name TEXT)")
            conn.execute("CREATE VIRTUAL TABLE main.search_index USING fts5(name)")
            conn.execute("CREATE VIRTUAL TABLE temp.search_index USING fts5(name)")
            for trig in LEGACY_MAIN_FTS_TRIGGERS:
                conn.execute(
                    f"CREATE TRIGGER main.{trig} AFTER INSERT ON folders BEGIN "
                    "INSERT INTO search_index(name) VALUES (new.name); END"
                )
            conn.execute(
                "CREATE TEMP TRIGGER folders_ai AFTER INSERT ON main.folders BEGIN "
                "INSERT INTO search_index(name) VALUES (new.name); END"
            )
            conn.execute("INSERT INTO temp.search_index(name) VALUES ('keep_me')")

            assert strip_legacy_main_fts5_objects(conn) is True
            assert strip_legacy_main_fts5_objects(conn) is False

            main_tables = {
                r[0] for r in conn.execute("SELECT name FROM main.sqlite_master WHERE type='table'").fetchall()
            }
            main_triggers = {
                r[0] for r in conn.execute("SELECT name FROM main.sqlite_master WHERE type='trigger'").fetchall()
            }
            temp_tables = {
                r[0] for r in conn.execute("SELECT name FROM temp.sqlite_master WHERE type='table'").fetchall()
            }
            temp_triggers = {
                r[0] for r in conn.execute("SELECT name FROM temp.sqlite_master WHERE type='trigger'").fetchall()
            }

            assert "search_index" not in main_tables
            assert not (set(LEGACY_MAIN_FTS_TRIGGERS) & main_triggers)
            assert "search_index" in temp_tables
            assert "folders_ai" in temp_triggers
            assert conn.execute("SELECT name FROM temp.search_index").fetchall() == [("keep_me",)]
        finally:
            conn.close()


class TestV290SnapshotRestoreRegressions:
    @pytest.mark.asyncio
    async def test_restore_v290_binary_strips_main_fts5_preserves_thumb_packs_and_upgrades_to_tddb(
        self, in_memory_db, tmp_path
    ):
        db = in_memory_db["main_db"]
        # Isolate WAL so session-scoped pending_ops.bin written by earlier tests is never replayed here.
        db.transaction_logger = TransactionLogger(str(tmp_path / "pending_ops.bin"))
        state = _make_state()
        mgr = MetadataManager(db, state)

        raw_v290 = _create_legacy_v290_main_db_bytes()
        enc_v290 = cr.encrypt(gzip.compress(raw_v290), cr.generate_cloud_db_key("123456", None))

        legacy_msg = MagicMock()
        legacy_msg.id = 50
        legacy_msg.text = MetadataManager.SNAPSHOT_TAG
        legacy_msg.date = datetime.fromtimestamp(50.0, tz=timezone.utc)
        legacy_msg.download_media = AsyncMock(return_value=enc_v290)

        sent: list[tuple[int, str, bytes]] = []

        async def _send_file(gid, file=None, caption=""):
            data = file.read() if hasattr(file, "read") else bytes(file)
            msg = MagicMock()
            msg.id = 60
            msg.text = caption
            sent.append((gid, caption, data))
            return msg

        client = MagicMock()
        client.is_connected = MagicMock(return_value=True)
        client.iter_messages = MagicMock(side_effect=lambda *_a, **_kw: _async_iter([legacy_msg]))
        client.get_messages = AsyncMock(return_value=[])
        client.send_file = AsyncMock(side_effect=_send_file)
        client.delete_messages = AsyncMock()

        assert await mgr.initialize_db(client, group_id=[-1001], api_id=123456) is True
        conn = db._get_conn()
        assert (
            conn.execute("SELECT 1 FROM main.sqlite_master WHERE type='table' AND name='search_index'").fetchone()
            is None
        )
        assert (
            conn.execute("SELECT 1 FROM main.sqlite_master WHERE type='trigger' AND name='folders_ai'").fetchone()
            is None
        )
        assert [tuple(r) for r in conn.execute("SELECT msg_id FROM thumb_packs").fetchall()] == [(5001,)]
        assert [
            tuple(r)
            for r in conn.execute("SELECT name FROM temp.search_index WHERE search_index MATCH 'LegacyDocs'").fetchall()
        ] == [("LegacyDocs",)]
        assert [
            tuple(r)
            for r in conn.execute("SELECT name FROM temp.search_index WHERE search_index MATCH 'notes'").fetchall()
        ] == [("notes.txt",)]

        # Next sync must promote the legacy v2.9.0 snapshot into a TDDB v1 BASE.
        assert await mgr.sync_db_to_cloud(client, -1001, 123456) is True
        assert len(sent) == 1
        parsed = parse_snapshot_caption(
            sent[0][1], base_tag=MetadataManager.SNAPSHOT_TAG, delta_tag=MetadataManager.DELTA_TAG
        )
        assert parsed is not None and not parsed.is_legacy and parsed.seq == 0

    def test_sql_dump_restore_uses_main_schema_drops_without_corrupting_fts5(self, in_memory_db):
        db = in_memory_db["main_db"]
        mgr = MetadataManager(db, _make_state())
        conn = db._get_conn()

        # Simulate stale main-schema FTS5 table and trigger coexisting with temp.search_index.
        conn.execute("CREATE VIRTUAL TABLE main.search_index USING fts5(name)")
        conn.execute(
            "CREATE TRIGGER main.folders_ai AFTER INSERT ON folders BEGIN "
            "INSERT INTO search_index(name) VALUES (new.name); END"
        )
        conn.commit()

        sql_dump = "\n".join(
            [
                "INSERT INTO folders (id, parent_id, name, total_size, modif_date, folder_type) "
                "VALUES (1, NULL, 'TDrive', 0, 1.0, 'normal');",
                "INSERT INTO folders (id, parent_id, name, total_size, modif_date, folder_type) "
                "VALUES (2, 1, 'SqlRestored', 0, 2.0, 'normal');",
                "INSERT INTO thumb_packs (msg_id, pack_hash, total_entries, total_bytes, created_at) "
                "VALUES (7001, 'sqlpack', 1, 64, 2.0);",
            ]
        )
        mgr._apply_snapshot_sql(conn, sql_dump)

        assert (
            conn.execute("SELECT 1 FROM main.sqlite_master WHERE type='table' AND name='search_index'").fetchone()
            is None
        )
        assert (
            conn.execute("SELECT 1 FROM main.sqlite_master WHERE type='trigger' AND name='folders_ai'").fetchone()
            is None
        )
        assert (
            conn.execute("SELECT 1 FROM temp.sqlite_master WHERE type='table' AND name='search_index'").fetchone()
            is not None
        )
        assert (
            conn.execute("SELECT 1 FROM temp.sqlite_master WHERE type='trigger' AND name='folders_ai'").fetchone()
            is not None
        )
        assert [tuple(r) for r in conn.execute("SELECT msg_id FROM thumb_packs").fetchall()] == [(7001,)]
        assert [
            tuple(r)
            for r in conn.execute(
                "SELECT name FROM temp.search_index WHERE search_index MATCH 'SqlRestored'"
            ).fetchall()
        ] == [("SqlRestored",)]


async def _async_iter(items):
    for item in items:
        yield item
