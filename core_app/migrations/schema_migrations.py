"""Declarative SQLite schema migrations for main_db, share_db, forward_db, and transfer_db (v2 baseline)."""

import sqlite3
from typing import List, Tuple

from core_app.migrations.registry import SchemaMigration, run_schema_migrations
from core_app.migrations.transfer_compat import migrate_transfer_db_compat


def _migrate_main_add_files_forward_key(cursor: sqlite3.Cursor) -> None:
    """Idempotently add immutable files.forward_key column and partial lookup index."""
    existing_cols = {row[1] for row in cursor.execute("PRAGMA table_info(files)").fetchall()}
    if "forward_key" not in existing_cols:
        cursor.execute("ALTER TABLE files ADD COLUMN forward_key TEXT DEFAULT NULL")
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_files_forward_key "
        "ON files(forward_key) WHERE forward_key IS NOT NULL"
    )


def _migrate_main_add_files_preview_ver(cursor: sqlite3.Cursor) -> None:
    """Idempotently add files.preview_ver INTEGER DEFAULT NULL to track video preview spec versions."""
    existing_cols = {row[1] for row in cursor.execute("PRAGMA table_info(files)").fetchall()}
    if "preview_ver" not in existing_cols:
        cursor.execute("ALTER TABLE files ADD COLUMN preview_ver INTEGER DEFAULT NULL")


# Clean v2 baseline: all pre-v2 (v1) column additions have been retired.
# Future v3+ schema migrations must be appended here as idempotent SchemaMigration steps.
MAIN_DB_MIGRATIONS: Tuple[SchemaMigration, ...] = (
    SchemaMigration(
        version=3,
        name="main_add_files_forward_key",
        apply=_migrate_main_add_files_forward_key,
    ),
    SchemaMigration(
        version=4,
        name="main_add_files_preview_ver",
        apply=_migrate_main_add_files_preview_ver,
    ),
)
SHARE_DB_MIGRATIONS: Tuple[SchemaMigration, ...] = ()
FORWARD_DB_MIGRATIONS: Tuple[SchemaMigration, ...] = ()
TRANSFER_DB_MIGRATIONS: Tuple[SchemaMigration, ...] = (
    SchemaMigration(
        version=3,
        name="transfer_repair_v230_stalled_queue",
        apply=migrate_transfer_db_compat,
    ),
)


def migrate_main_db(cursor: sqlite3.Cursor) -> List[str]:
    """Apply registered v2+ schema migrations to main_db prior to index/trigger setup."""
    return run_schema_migrations(cursor, MAIN_DB_MIGRATIONS, db_name="main_db")


def migrate_share_db(cursor: sqlite3.Cursor) -> List[str]:
    """Apply registered v2+ schema migrations to share_db prior to index/trigger setup."""
    return run_schema_migrations(cursor, SHARE_DB_MIGRATIONS, db_name="share_db")


def migrate_forward_db(cursor: sqlite3.Cursor) -> List[str]:
    """Apply registered v2+ schema migrations to forward_db prior to index setup."""
    return run_schema_migrations(cursor, FORWARD_DB_MIGRATIONS, db_name="forward_db")


def migrate_transfer_db(cursor: sqlite3.Cursor) -> List[str]:
    """Apply registered v2+ compatibility migrations to transfer_db after schema setup."""
    return run_schema_migrations(cursor, TRANSFER_DB_MIGRATIONS, db_name="transfer_db")
