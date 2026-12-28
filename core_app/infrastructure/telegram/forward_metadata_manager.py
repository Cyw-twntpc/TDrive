"""Cloud snapshot sync manager for the independent forward database."""

from core_app.infrastructure.telegram.base_snapshot_manager import BaseCloudSnapshotManager

FORWARD_SNAPSHOT_TAG = "#tdrive_forward_db_snapshot"


class ForwardMetadataManager(BaseCloudSnapshotManager):
    """Manages encrypted cloud snapshots of ForwardDatabaseConnection inside the user's storage group."""

    SNAPSHOT_TAG = FORWARD_SNAPSHOT_TAG
    DELTA_TAG = "#tdrive_forward_db_delta"
    CACHE_SCOPE = "forward_db"
    ENABLE_INCREMENTAL_SYNC = True
    ALLOWED_TABLES = frozenset({"forward_channels", "forwarded_media"})
    SNAPSHOT_FILENAME_PREFIX = "tdrive_forward_snapshot"
    DB_LABEL = "forward DB"
    _USE_RETRY_BACKOFF = True
    _RERAISE_SQL_RESTORE_ERROR = False
