"""Cloud snapshot sync manager for the independent share database."""

from core_app.infrastructure.telegram.base_snapshot_manager import BaseCloudSnapshotManager

SHARE_SNAPSHOT_TAG = "#tdrive_share_db_snapshot"


class ShareMetadataManager(BaseCloudSnapshotManager):
    """Manages encrypted cloud snapshots of ShareDatabaseConnection inside the user's storage group."""

    SNAPSHOT_TAG = SHARE_SNAPSHOT_TAG
    DELTA_TAG = "#tdrive_share_db_delta"
    CACHE_SCOPE = "share_db"
    ENABLE_INCREMENTAL_SYNC = True
    ALLOWED_TABLES = frozenset({"shares", "relay_files", "share_file_refs"})
    SNAPSHOT_FILENAME_PREFIX = "tdrive_share_snapshot"
    DB_LABEL = "share DB"
    _USE_RETRY_BACKOFF = True
    _RERAISE_SQL_RESTORE_ERROR = False
