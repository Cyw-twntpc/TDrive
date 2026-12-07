"""Dedicated TDrive migration and backward-compatibility package (v2 minimum floor)."""

from core_app.migrations.crypto_migrations import (
    clear_legacy_key_providers,
    decrypt_with_migrations,
    register_legacy_key_provider,
    try_decrypt_legacy_secure_payload,
)
from core_app.migrations.registry import (
    CURRENT_DATA_VERSION,
    MIN_SUPPORTED_DATA_VERSION,
    SchemaMigration,
    clear_runtime_schema_migrations,
    register_schema_migration,
    run_schema_migrations,
)
from core_app.migrations.schema_migrations import (
    MAIN_DB_MIGRATIONS,
    SHARE_DB_MIGRATIONS,
    migrate_main_db,
    migrate_share_db,
)

__all__ = [
    "CURRENT_DATA_VERSION",
    "MIN_SUPPORTED_DATA_VERSION",
    "MAIN_DB_MIGRATIONS",
    "SHARE_DB_MIGRATIONS",
    "SchemaMigration",
    "clear_legacy_key_providers",
    "clear_runtime_schema_migrations",
    "decrypt_with_migrations",
    "migrate_main_db",
    "migrate_share_db",
    "register_legacy_key_provider",
    "register_schema_migration",
    "run_schema_migrations",
    "try_decrypt_legacy_secure_payload",
]
