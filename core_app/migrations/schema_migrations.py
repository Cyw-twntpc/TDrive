"""Declarative SQLite schema migrations for main_db and share_db (v2 baseline)."""

import sqlite3
from typing import List, Tuple

from core_app.migrations.registry import SchemaMigration, run_schema_migrations

# Clean v2 baseline: all pre-v2 (v1) column additions have been retired.
# Future v3+ schema migrations must be appended here as idempotent SchemaMigration steps.
MAIN_DB_MIGRATIONS: Tuple[SchemaMigration, ...] = ()
SHARE_DB_MIGRATIONS: Tuple[SchemaMigration, ...] = ()


def migrate_main_db(cursor: sqlite3.Cursor) -> List[str]:
    """Apply registered v2+ schema migrations to main_db prior to index/trigger setup."""
    return run_schema_migrations(cursor, MAIN_DB_MIGRATIONS, db_name="main_db")


def migrate_share_db(cursor: sqlite3.Cursor) -> List[str]:
    """Apply registered v2+ schema migrations to share_db prior to index/trigger setup."""
    return run_schema_migrations(cursor, SHARE_DB_MIGRATIONS, db_name="share_db")
