import pytest
import os
import sqlite3
import struct
import json

from core_app.infrastructure.database.main_db.transaction_logger import TransactionLogger


class TestTransactionLoggerE2E:
    @pytest.fixture(autouse=True)
    def setup(self, tmp_path):
        self.tmp_path = tmp_path
        self.log_path = str(tmp_path / "pending_ops.bin")
        self.logger = TransactionLogger(log_path=self.log_path)

    def _make_test_db(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute("""
            CREATE TABLE test_data (
                id INTEGER PRIMARY KEY,
                name TEXT,
                value INTEGER
            )
        """)
        conn.commit()
        return conn

    def test_append_and_replay(self):
        conn = self._make_test_db()

        self.logger.append("INSERT INTO test_data (name, value) VALUES (?, ?)", ("alice", 100))
        self.logger.append("INSERT INTO test_data (name, value) VALUES (?, ?)", ("bob", 200))
        self.logger.append("INSERT INTO test_data (name, value) VALUES (?, ?)", ("charlie", 300))

        self.logger.rotate()
        self.logger.replay(conn)

        rows = conn.execute("SELECT * FROM test_data ORDER BY id").fetchall()
        assert len(rows) == 3
        assert rows[0]["name"] == "alice"
        assert rows[1]["name"] == "bob"
        assert rows[2]["name"] == "charlie"
        conn.close()

    def test_corrupted_crc_stops_replay(self):
        conn = self._make_test_db()

        self.logger.append("INSERT INTO test_data (name, value) VALUES (?, ?)", ("valid", 1))

        with open(self.log_path, "ab") as f:
            data = json.dumps(["INSERT INTO test_data (name, value) VALUES (?, ?)", ["bad_crc", 2]]).encode("utf-8")
            header = struct.pack("<I", len(data))
            bad_crc = struct.pack("<I", 0xDEADBEEF)
            f.write(header)
            f.write(data)
            f.write(bad_crc)

        self.logger.replay(conn)

        rows = conn.execute("SELECT * FROM test_data").fetchall()
        assert len(rows) == 1
        assert rows[0]["name"] == "valid"
        conn.close()

    def test_incomplete_file_safe_truncation(self):
        conn = self._make_test_db()

        with open(self.log_path, "ab") as f:
            header = struct.pack("<I", 100)
            f.write(header)
            f.write(b"short")

        self.logger.replay(conn)

        rows = conn.execute("SELECT * FROM test_data").fetchall()
        assert len(rows) == 0
        conn.close()

    def test_rotate_appends_to_bak(self):
        self.logger.append("INSERT INTO test_data (name, value) VALUES (?, ?)", ("before_rotate", 1))

        self.logger.rotate()

        assert os.path.exists(self.log_path + ".bak")
        assert os.path.getsize(self.log_path) == 0

        self.logger.append("INSERT INTO test_data (name, value) VALUES (?, ?)", ("after_rotate", 2))

        conn = self._make_test_db()
        self.logger.replay(conn)

        rows = conn.execute("SELECT * FROM test_data ORDER BY id").fetchall()
        assert len(rows) == 2
        assert rows[0]["name"] == "before_rotate"
        assert rows[1]["name"] == "after_rotate"
        conn.close()

    def test_empty_log_replay_noop(self):
        conn = self._make_test_db()

        self.logger.replay(conn)

        rows = conn.execute("SELECT * FROM test_data").fetchall()
        assert len(rows) == 0
        conn.close()

    def test_integrity_error_continues_replaying_subsequent_records(self):
        conn = self._make_test_db()
        conn.execute("INSERT INTO test_data (id, name, value) VALUES (1, 'already_in_snapshot', 10)")
        conn.commit()

        self.logger.append("INSERT INTO test_data (id, name, value) VALUES (?, ?, ?)", (1, "already_in_snapshot", 10))
        self.logger.append("INSERT INTO test_data (id, name, value) VALUES (?, ?, ?)", (2, "after_conflict", 20))
        self.logger.rotate()
        self.logger.replay(conn)

        rows = conn.execute("SELECT id, name, value FROM test_data ORDER BY id").fetchall()
        assert [(r["id"], r["name"], r["value"]) for r in rows] == [
            (1, "already_in_snapshot", 10),
            (2, "after_conflict", 20),
        ]
        conn.close()

    def test_json_wal_roundtrips_bytes_and_tracks_pending_ops(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute("CREATE TABLE blobs (id INTEGER PRIMARY KEY, raw BLOB)")
        conn.commit()

        assert self.logger.has_pending_ops() is False
        sample_blob = b"\x00\x01\xfftdrive-wal"
        self.logger.append("INSERT INTO blobs (id, raw) VALUES (?, ?)", (7, sample_blob))
        assert self.logger.has_pending_ops() is True

        self.logger.replay(conn)
        row = conn.execute("SELECT raw FROM blobs WHERE id = 7").fetchone()
        assert row["raw"] == sample_blob

        self.logger.reset_logs()
        assert self.logger.has_pending_ops() is False
        conn.close()

    def test_execute_write_error_and_batch_rollback_do_not_persist_wal(self, tmp_path):
        """P0 1.9: Failed SQL statements and rolled-back batch_write blocks must never append to WAL."""
        from core_app.infrastructure.database.main_db.database import DatabaseConnection

        DatabaseConnection._instance = None
        db = DatabaseConnection(db_path=":memory:")
        db.transaction_logger = TransactionLogger(log_path=str(tmp_path / "rollback_ops.bin"))
        try:
            with db.locked_connection() as conn:
                cur = conn.cursor()
                with pytest.raises(sqlite3.OperationalError):
                    db._execute_write(cur, "INSERT INTO nonexistent_table (x) VALUES (?)", (1,), score=1)
            assert db.transaction_logger.has_pending_ops() is False

            with pytest.raises(RuntimeError, match="abort batch"):
                with db.batch_write():
                    with db.locked_connection() as conn:
                        cur = conn.cursor()
                        db._execute_write(
                            cur,
                            "INSERT INTO folders (parent_id, name, total_size, modif_date) VALUES (?, ?, ?, ?)",
                            (1, "ShouldRollbackFolder", 0, 1.0),
                            score=5,
                        )
                    raise RuntimeError("abort batch")

            assert db.transaction_logger.has_pending_ops() is False
            with db.locked_connection() as conn:
                row = conn.execute("SELECT 1 FROM folders WHERE name = 'ShouldRollbackFolder'").fetchone()
                assert row is None
        finally:
            DatabaseConnection._instance = None
