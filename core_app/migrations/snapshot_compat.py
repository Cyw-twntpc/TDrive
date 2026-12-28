"""Backward-compatibility hooks for pre-TDDB cloud snapshots and legacy main-schema FTS5."""

import gzip
import sqlite3

LEGACY_MAIN_FTS_TRIGGERS: tuple[str, ...] = (
    "folders_ai",
    "folders_ad",
    "folders_au",
    "files_ai",
    "files_ad",
    "files_au",
)


def decode_legacy_snapshot_payload(decrypted_bytes: bytes) -> tuple[str, bytes | str]:
    """Decode a pre-TDDB v2.9.0 gzip snapshot into binary SQLite bytes or a UTF-8 SQL dump."""
    raw_bytes = gzip.decompress(decrypted_bytes)
    if raw_bytes.startswith(b"SQLite format 3\x00"):
        return "sqlite_binary", raw_bytes
    return "sql_dump", raw_bytes.decode("utf-8")


def strip_legacy_main_fts5_objects(conn: sqlite3.Connection) -> bool:
    """Remove legacy FTS5 table and triggers from the ``main`` schema after restoring old snapshots.

    Returns True when at least one legacy object was dropped.
    """
    dropped = False
    cursor = conn.cursor()
    existing_triggers = {
        str(row[0]) for row in cursor.execute("SELECT name FROM main.sqlite_master WHERE type = 'trigger'").fetchall()
    }
    for trig in LEGACY_MAIN_FTS_TRIGGERS:
        if trig in existing_triggers:
            cursor.execute(f"DROP TRIGGER IF EXISTS main.{trig}")
            dropped = True

    has_main_fts = cursor.execute(
        "SELECT 1 FROM main.sqlite_master WHERE type = 'table' AND name = 'search_index' LIMIT 1"
    ).fetchone()
    if has_main_fts is not None:
        cursor.execute("DROP TABLE IF EXISTS main.search_index")
        dropped = True

    if dropped:
        conn.commit()
    return dropped
