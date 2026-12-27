"""Dedicated TDrive migration and backward-compatibility package (v2 minimum floor)."""

from core_app.migrations.crypto_migrations import (
    clear_legacy_key_caches,
    clear_legacy_key_providers,
    decrypt_secure_data_compat,
    decrypt_secure_payload_with_status,
    decrypt_with_migrations,
    derive_v200_cloud_db_key,
    derive_v200_file_chunk_key,
    derive_v200_local_key,
    ensure_v200_legacy_key_providers_registered,
    migrate_info_json_if_legacy,
    migrate_secure_file_if_legacy,
    register_legacy_key_provider,
    register_v200_legacy_key_providers,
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
    FORWARD_DB_MIGRATIONS,
    MAIN_DB_MIGRATIONS,
    SHARE_DB_MIGRATIONS,
    TRANSFER_DB_MIGRATIONS,
    migrate_forward_db,
    migrate_main_db,
    migrate_share_db,
    migrate_transfer_db,
)
from core_app.migrations.thumbnail_compat import (
    IMAGE_THUMBNAIL_EXTENSIONS,
    VIDEO_THUMBNAIL_EXTENSIONS,
    backfill_dedup_video_preview_if_missing,
    backfill_legacy_video_thumbs_and_previews,
    backfill_missing_media_thumbnails,
    backfill_missing_video_thumbnails,
    migrate_local_thumbs_db_to_preview_cache,
    read_legacy_folder_thumbs_package,
    recover_orphaned_task_thumbnails,
    repair_cross_folder_dedup_thumb_links,
    run_v230_post_login_compat_repairs,
)
from core_app.migrations.transfer_compat import (
    migrate_transfer_db_compat,
    repair_v230_stalled_transfer_queue,
)
from core_app.migrations.video_subblock_compat import (
    backfill_legacy_video_subblocks,
    upgrade_single_legacy_video_subblocks,
)

# Register v2.0.0 legacy key providers at import time so existing decrypt hooks
# (decrypt_with_migrations / secure payload fallback) can read old data seamlessly.
ensure_v200_legacy_key_providers_registered()

__all__ = [
    "CURRENT_DATA_VERSION",
    "FORWARD_DB_MIGRATIONS",
    "MIN_SUPPORTED_DATA_VERSION",
    "MAIN_DB_MIGRATIONS",
    "SHARE_DB_MIGRATIONS",
    "TRANSFER_DB_MIGRATIONS",
    "IMAGE_THUMBNAIL_EXTENSIONS",
    "VIDEO_THUMBNAIL_EXTENSIONS",
    "SchemaMigration",
    "backfill_dedup_video_preview_if_missing",
    "backfill_legacy_video_subblocks",
    "backfill_legacy_video_thumbs_and_previews",
    "backfill_missing_media_thumbnails",
    "backfill_missing_video_thumbnails",
    "clear_legacy_key_caches",
    "clear_legacy_key_providers",
    "clear_runtime_schema_migrations",
    "decrypt_secure_data_compat",
    "decrypt_secure_payload_with_status",
    "decrypt_with_migrations",
    "derive_v200_cloud_db_key",
    "derive_v200_file_chunk_key",
    "derive_v200_local_key",
    "ensure_v200_legacy_key_providers_registered",
    "migrate_forward_db",
    "migrate_info_json_if_legacy",
    "migrate_local_thumbs_db_to_preview_cache",
    "migrate_main_db",
    "migrate_secure_file_if_legacy",
    "migrate_share_db",
    "migrate_transfer_db",
    "migrate_transfer_db_compat",
    "read_legacy_folder_thumbs_package",
    "recover_orphaned_task_thumbnails",
    "register_legacy_key_provider",
    "register_schema_migration",
    "register_v200_legacy_key_providers",
    "repair_cross_folder_dedup_thumb_links",
    "repair_v230_stalled_transfer_queue",
    "run_schema_migrations",
    "run_v230_post_login_compat_repairs",
    "try_decrypt_legacy_secure_payload",
    "upgrade_single_legacy_video_subblocks",
]
