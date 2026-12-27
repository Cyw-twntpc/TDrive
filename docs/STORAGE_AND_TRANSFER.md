# Storage & Transfer Engine

TDrive implements a **"Cloud-as-Database"** architecture that keeps interactive file-tree queries instantaneous in memory while durably persisting state across encrypted Telegram storage groups.

---

## Three-Database Persistence Model

| Database | Engine / Location | Thread Safety | Purpose & Cloud Sync |
| :--- | :--- | :--- | :--- |
| **`main_db`** (`DatabaseConnection`) | `:memory:` SQLite singleton | `threading.RLock` + `locked_connection()` | Stores `folders`, `files`, `file_folder_map`, `trash_metadata`, and FTS5 full-text search indexes. Synced to Telegram as encrypted binary snapshots via `MetadataManager`. |
| **`share_db`** (`ShareDatabaseConnection`) | `:memory:` SQLite singleton | `threading.RLock` + `locked_connection()` | Tracks created/imported share records and relay deduplication independently from `main_db`. Synced via `ShareMetadataManager` (`#tdrive_share_db_snapshot`). |
| **`transfer_db`** (`TransferDatabaseConnection`) | `file/user_data/transfer_history.db` (or `%LOCALAPPDATA%\TDrive\user_data\` when frozen) | SQLite connection pooling | Persists active/paused/completed upload & download tasks, chunk checkpoints, and daily traffic statistics. |

> **Singleton Note:** Both `DatabaseConnection` and `ShareDatabaseConnection` enforce singleton instantiation via `__new__`. In automated tests, singletons are reset explicitly via `DatabaseConnection._instance = None` and `ShareDatabaseConnection._instance = None`.

### Batch Write Coalescing (`batch_write()`)

Bulk operations (such as recursive folder uploads, batch deletes, and share imports) execute inside `DatabaseConnection.batch_write()` (or `ShareDatabaseConnection.batch_write()`):
1. Increments `_batch_depth` and sets `SyncManager.set_busy(True)` on the outermost context.
2. Wraps `TransactionLogger` writes in `transaction_logger.batch()`, coalescing disk fsyncs into a single flush.
3. Commits once and submits the accumulated `_pending_batch_score` to `SyncManager.add_change()` upon exit.

---

## Crash-Safe WAL & Adaptive Cloud Sync

### `TransactionLogger` (Write-Ahead Log)
Every mutating SQL statement executed through `_execute_write()` is appended to a binary WAL before execution:
* `main_db` logs to `file/user_data/pending_ops.bin` (or frozen `%LOCALAPPDATA%\TDrive\user_data\pending_ops.bin`).
* `share_db` logs to `file/user_data/share_pending_ops.bin`.
* On startup (`MetadataManager.initialize_db()`), TDrive downloads and restores the latest encrypted cloud snapshot and then replays any un-synced WAL entries (`_replay_pending_transactions`), recovering cleanly after an unexpected crash or power loss.

### `SyncManager` (`core_app/application/sync/sync_manager.py`)
`SyncManager` prevents redundant Telegram snapshot uploads during rapid edits using an adaptive score-based debounce:

| Parameter / Constant | Value | Behavior |
| :--- | :--- | :--- |
| `SCORE_THRESHOLD_IMMEDIATE` | `20` | Normal edits accumulate score and debounce; reaching `20` triggers immediate cloud sync. |
| `FORCE_SYNC_SCORE` | `1000` | Safety ceiling that forces a sync even while `_busy_count > 0` (e.g., long bulk import). |
| `DEBOUNCE_DELAY` | `2.0` seconds | Timer delay before syncing low-score mutations. |
| `RETRY_BASE_DELAY` / `RETRY_MAX_DELAY` | `5.0s` / `60.0s` | Exponential backoff on failed sync uploads, up to `MAX_RETRY_ATTEMPTS = 5`. |

### `MetadataManager`, Immutable WebP Thumbnail Packs & Health Maintenance
* **`MetadataManager` (`core_app/infrastructure/telegram/metadata_manager.py`):** Coalesces concurrent `_trigger_background_sync()` requests under an `asyncio.Lock` (`_sync_pending`), maintains an LRU cache (`_cache_size = 20`) of decrypted folder map files, and scans rotated storage groups during login to locate the newest snapshot.
* **Immutable Binary Thumbnail Packs (`TDTP`, `core_app/application/file_system/thumbnail/pack_codec.py`, `pack_publisher.py`):** New static thumbnails are encoded as WebP (`quality=75`, `method=4`) and packed into uncompressed immutable `TDTP` binary packs capped at **1 MB** (`[12B header: magic "TDTP", version uint16, flags uint16, entry_count uint32][16B * N sorted directory: file_id uint64, offset uint32, length uint32][raw WebP payloads]`). Pack metadata lives in `main_db.thumb_packs` and per-file spans live in `files.thumb_pack_msg_id`, `thumb_offset`, and `thumb_length` (schema migration v5). Legacy `v2` `folders.thumbs_db_msg_id` packages remain readable and are lazily migrated to WebP packs.
* **Pack GC & Compaction (`core_app/application/health/`):** Deleting or overwriting pack-backed thumbnails notifies `HealthMaintenanceService.notify_packs_mutated()`. Empty packs (0 live entries) are deleted immediately from Telegram without downloading; packs exceeding **50%** dead bytes are compacted into new <= 1 MB packs, and old Telegram pack messages are deleted only **after** `metadata_manager.sync_db_to_cloud()` confirms success.
* **`PreviewCacheManager` Unified Thumbnail Tier:** Local thumbnails reside in `local_previews.db`'s `thumbnail_cache` BLOB table with an independent **200 MB** disk quota (never evicted by video/audio/document chunks) and a **50 MB** in-memory LRU. Legacy `local_thumbs.db` files are imported once via `core_app/migrations/thumbnail_compat.py` and renamed to `.migrated.<ts>`.
* **`DefragWorker` (`core_app/application/file_system/defrag_worker.py`):** Retained only as a legacy fallback when `health_service` is absent; immutable `TDTP` packs are maintained exclusively by `HealthMaintenanceService`.

---

## Multi-Group Storage Rotation & 64-Bit Global Message IDs

To scale beyond a single Telegram group's practical message/history density, TDrive distributes chunks and metadata across rotated private Telegram storage groups and encodes each cloud reference as a single **64-bit bit-packed global message ID** (`core_app/core/utils.py`):

```text
 63                  32 31                           0
┌──────────────────────┬──────────────────────────────┐
│  group_index (31-bit)│     raw_msg_id (32-bit)      │
│     (must be >= 1)   │      (0 .. 0xFFFFFFFF)       │
└──────────────────────┴──────────────────────────────┘
```

* **`encode_global_msg_id(group_index, raw_msg_id)`:** `(group_index << 32) | (raw_msg_id & 0xFFFFFFFF)`
  * Validates `1 <= group_index <= 0x7FFFFFFF` and `0 <= raw_msg_id <= 0xFFFFFFFF`.
* **`decode_global_msg_id(global_id)`:** Returns `(global_id >> 32, global_id & 0xFFFFFFFF)`, enforcing `group_index >= 1`.
* **Zero Backward Compatibility:** Legacy raw un-packed message IDs without a valid `group_index >= 1` are rejected by design.

---

## Parallel Transfer Engine & Worker Bot Pool

### Concurrency & Dynamic Queue Priority (`TransferService`)
`TransferService` (`core_app/application/transfer/transfer_service.py`) schedules uploads and downloads through **`PrioritySemaphore`**, a custom `asyncio.Semaphore` subclass:
* Configurable concurrency from **`MIN_CONCURRENCY = 1`** to **`MAX_CONCURRENCY = 10`** (default **`DEFAULT_CONCURRENCY = 3`**).
* `PrioritySemaphore.reorder_waiters(ordered_task_ids)` re-sorts queued waiter futures tagged with `_tdrive_main_task_id` so drag-and-drop queue reordering in the UI immediately promotes prioritized tasks ahead of waiting items while preserving FIFO order among sibling subfiles.

### Chunk Pipeline, Failover & Staging (`TransferDispatcher`)
`TransferDispatcher` (`core_app/application/transfer/dispatcher.py`) coordinates chunk-level encryption, upload, download, and rate-limit recovery:

* **8 MB Encrypted Chunks:** `file_processor.CHUNK_SIZE = 8 * 1024 * 1024` bytes. Empty (0-byte) files produce a single encrypted empty block (`part 1`) so zero-byte files round-trip cleanly.
* **SHA-256 Deduplication:** Before uploading chunks, `UploadStrategy` hashes the source file (`_HASH_BUFFER_SIZE = 1 MB` streaming read) and checks `main_db` for an identical existing file hash, linking metadata immediately when present.
* **Memory Backpressure:** Global per-event-loop semaphores bound in-flight chunk buffers to `MAX_INFLIGHT_UPLOAD_CHUNKS = 12` and `MAX_INFLIGHT_DOWNLOAD_CHUNKS = 12`.
* **Worker Bot Pool & `FloodWait` Failover:** `BotManager` (`infrastructure/telegram/bot_manager.py`) manages helper bots (including automated creation/setup helpers via `BotFatherClient` and group membership checks). `TransferDispatcher._select_failover_clients()` rotates healthy connected bots and falls back to the primary user client, tracking per-client `FloodWaitError` cooldown timestamps (`bot_cooldown_until`) across up to `MAX_CHUNK_FAILOVER_ATTEMPTS = 3` attempts.
* **Safe Download Staging & NTFS Sparse I/O:** Downloads write to `<target>.tdrive.part` (`PART_SUFFIX = ".tdrive.part"`), pre-allocating files on Windows NTFS with `FSCTL_SET_SPARSE` (`0x000900C4`) for zero-overhead random-offset chunk writes, and atomically rename on completion. Resuming a paused or interrupted transfer skips already-recorded parts cleanly.
* **UI Progress Throttling:** `TDriveService._create_progress_adapter()` throttles repeated progress updates to **`0.10` seconds** (100 ms) per task while guaranteeing immediate emission on critical status transitions (`completed`, `failed`, `cancelled`, `paused`, `queued`, `transferring`).
