"""Versioned migration registry and runner for TDrive (v2 minimum compatibility floor)."""

import sqlite3
from dataclasses import dataclass
from typing import Callable, Iterable, List

# Minimum stored-data baseline version supported by TDrive.
# Pre-v2 (v1) data formats are retired and intentionally unsupported.
MIN_SUPPORTED_DATA_VERSION = 2
CURRENT_DATA_VERSION = 2


@dataclass(frozen=True)
class SchemaMigration:
    """Declarative SQLite schema migration targeting versions strictly above v2."""

    version: int
    name: str
    apply: Callable[[sqlite3.Cursor], None]


_RUNTIME_SCHEMA_MIGRATIONS: dict[str, list[SchemaMigration]] = {
    "main_db": [],
    "share_db": [],
    "forward_db": [],
    "transfer_db": [],
}


def register_schema_migration(db_name: str, migration: SchemaMigration) -> None:
    """Register an extension/test schema migration for main_db, share_db, forward_db, or transfer_db."""
    if db_name not in _RUNTIME_SCHEMA_MIGRATIONS:
        raise ValueError(f"Unknown migration target database: {db_name!r}")
    _RUNTIME_SCHEMA_MIGRATIONS[db_name].append(migration)


def clear_runtime_schema_migrations(db_name: str | None = None) -> None:
    """Remove dynamically registered schema migrations (for tests)."""
    if db_name is None:
        for entries in _RUNTIME_SCHEMA_MIGRATIONS.values():
            entries.clear()
        return
    if db_name in _RUNTIME_SCHEMA_MIGRATIONS:
        _RUNTIME_SCHEMA_MIGRATIONS[db_name].clear()


def run_schema_migrations(
    cursor: sqlite3.Cursor,
    migrations: Iterable[SchemaMigration],
    db_name: str | None = None,
) -> List[str]:
    """Execute idempotent schema migrations targeting version > MIN_SUPPORTED_DATA_VERSION."""
    combined = list(migrations)
    if db_name and db_name in _RUNTIME_SCHEMA_MIGRATIONS:
        combined.extend(_RUNTIME_SCHEMA_MIGRATIONS[db_name])

    applied: List[str] = []
    for entry in sorted(combined, key=lambda m: (m.version, m.name)):
        if entry.version <= MIN_SUPPORTED_DATA_VERSION:
            continue
        entry.apply(cursor)
        applied.append(entry.name)
    return applied
