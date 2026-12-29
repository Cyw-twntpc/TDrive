# Storage & Transfer Engine

TDrive implements a **"Cloud-as-Database"** architecture that keeps interactive file-tree queries instantaneous in memory while durably persisting state across encrypted Telegram storage groups.

---

## Four-Database Persistence Model

| Database | Engine / Location | Thread Safety | Purpose & Cloud Sync |
| :--- | :--- | :--- | :--- |
| **`main_db`** (`DatabaseConnection`) | `:memory:` SQLite singleton | `threading.RLock` + `locked_connection()` | Stores `folders`, `files`, `file_folder_map`, `trash_metadata`, `thumb_packs`, and FTS5 full-text search indexes. Synced to Telegram as encrypted TDDB v1 snapshots via `MetadataManager` (supports optional custom cloud DB password). |
| **`share_db`** (`ShareDatabaseConnection`) | `:memory:` SQLite singleton | `threading.RLock` + `locked_connection()` | Tracks created/imported share records and relay deduplication independently from `main_db`. Synced via `ShareMetadataManager` (`#tdrive_share_db_snapshot`, supports optional custom cloud DB password). |
| **`forward_db`** (`ForwardDatabaseConnection`) | `:memory:` SQLite singleton | `threading.RLock` + `locked_connection()` | Stores zero-traffic Telegram forwarded-media pointers (`forwarded_media.forward_key`) and rotating forward vault channel metadata. Synced via `ForwardMetadataManager` (`#tdrive_forward_db_snapshot`, supports optional custom cloud DB password). |
| **`transfer_db`** (`TransferDatabaseConnection`) | `file/user_data/transfer_history.db` (or `%LOCALAPPDATA%\TDrive\user_data\` when frozen) | SQLite connection pooling | Persists active/paused/completed upload & download tasks, chunk checkpoints, and daily traffic statistics. |

> **Singleton Note:** `DatabaseConnection`, `ShareDatabaseConnection`, and `ForwardDatabaseConnection` enforce singleton instantiation via `__new__`. In automated tests, singletons are reset explicitly via `DatabaseConnection._instance = None`, `ShareDatabaseConnection._instance = None`, and `ForwardDatabaseConnection._instance = None`.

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
* **TDDB v1 Page-Level Incremental Cloud Snapshots (`snapshot_codec.py`, `snapshot_chain.py`, `base_snapshot_manager.py`):**
  * **Pure `main` Schema & Temp FTS5:** `DatabaseConnection` isolates `search_index` (FTS5) and its 6 triggers in SQLite's `temp` schema (`temp.search_index` + `CREATE TEMP TRIGGER ... ON main.<table>`), so `conn.serialize(name="main")` and `conn.backup()` contain only pure business tables with pinned `PRAGMA page_size = 4096`.
  * **96-Byte TDDB v1 Envelope:** Every cloud Base (`kind=1`, `seq=0`) and Page Delta (`kind=2`, `seq=1..N`) wraps a gzip-compressed payload with magic `b"TDDB"`, version, epoch ID, sequence number, page size, target page count, `flags`, `prev_sha256`, and `target_sha256` before `AES-256-GCM` encryption (`cloud_db` key). `flags=0` is the default `api_id`-derived key mode; `FLAG_CUSTOM_PASSWORD` (`0x0001`) marks snapshots encrypted with a custom password (`generate_cloud_db_key`). Privacy-free routing captions (`#tdrive_db_snapshot v=1 k=base e=<hex> s=0` / `#tdrive_db_delta v=1 k=delta e=<hex> s=<seq>`) avoid downloading payloads during scans, and password-protected snapshots append `p=1` (`... p=1`) so locked startup can be detected without downloading payloads.
  * **Custom Cloud Database Encryption & Locked Unlock Flow:** `main_db`, `share_db`, and `forward_db` snapshots all honor the optional custom password (`SharedState.db_encryption_password`). On startup, `build_restore_plan()` marks candidates `password_protected` when their Base or any Delta in the epoch carries `p=1`; `initialize_db()` returns `RestoreOutcome(password_required=True)` without falling back to old cold backups or resetting to an empty DB when the password is missing or decryption fails. `AuthService.initialize_drive()` then sets `db_locked=True` and returns `{"success": True, "db_locked": True}`, while `main.py` and post-login initialization defer `start_background_services()` and all background/manual sync paths hard-guard on `db_locked` so an empty in-memory DB can never overwrite the encrypted remote snapshots. The main window shows a non-dismissible `#db-unlock-modal`; `unlock_cloud_db()` retries all three managers with the entered password, syncs storage groups, flips `db_locked=False`, persists the password into encrypted local `info.json`, and `unlock_db_encryption()` starts deferred background services. In **Settings → System**, enabling, changing, or disabling the password verifies the current password (when enabled), re-uploads fresh Bases for every initialized DB with `force_base=True, purge_old_bases=True` (deleting all previous Bases, Deltas, and stale cold backups), rolls back the in-memory password on upload failure, and rewrites `info.json` only after all uploads succeed. Logout clears the runtime password/lock fields, wipes `info.json` and `db_cache/`, and skips cloud sync while locked.
  * **Compaction & Two-Phase Safe GC:** Normal syncs never run `VACUUM`. A new Base epoch is published on first sync, storage-group rotation, `page_size` change, `seq >= 25`, `dirty_pages / total_pages >= 0.40`, cumulative delta size `>= max(64 KB, 0.25 * base_size)`, or `force_base=True` (including idle compaction via `HealthMaintenanceService` at `seq >= 15`). `VACUUM` runs only during compaction when `freelist_count / page_count >= 0.25` and outside active transactions/`batch_write()`. Compaction deletes all deltas from the previous epoch while keeping the previous Base as a cold backup (at most 2 Bases on Telegram).
  * **O(1) No-Op Skip, Pre-Push Guard & Conflict WAL Quarantine:** Before backing up, `BaseCloudSnapshotManager` skips unchanged DBs in O(1) via `(conn.total_changes, PRAGMA schema_version)`. Before uploading, the Pre-Push Guard checks only messages with `msg.id > last_known_msg_id` (preventing false conflicts from Telegram search indexing lag). On real remote conflict, pushing aborts, `_remote_conflict_detected` stops retry storms, and a `<wal_path>.conflict` marker causes the next startup to quarantine conflicting WAL files (`*.conflict.<ts>`) rather than replaying colliding PKs.
  * **Local Encrypted Snapshot Cache (`snapshot_cache.py`):** Materialized snapshots are stored atomically under `user_data/db_cache/` using per-DB HMAC sub-keys derived from the machine-bound local key. Exact `(epoch_id, seq)` hits start with zero network downloads; lagging caches fetch only missing deltas. Cache writes are fault-tolerant and cleared on logout.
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
* **Worker Bot Pool, `TelegramClientHub` & Sender-Aware Routing:** `BotManager` (`infrastructure/telegram/bot_manager.py`) manages helper bots (including automated creation/setup helpers via `BotFatherClient` and group membership checks). `TelegramClientHub` (`infrastructure/telegram/client_hub/`) coordinates per-client concurrency slots, priority scheduling (`P0`–`P5`), FloodWait cooldowns, directional upload/download throttling, and cancellation groups. **Uploads** rotate healthy worker bots round-robin (falling back to the main client), recording chunk `sender_id` values inside each Map entry's optional sibling `"s"` map and the Map message's own `sender_id` in `files.map_sender_id` (Schema v8). **Reads** avoid blind worker-bot round-robin: unknown senders route directly to the main account, while known bot-owned messages route to the owning worker bot first and gate main-account borrowing/failover by `ClientPriority` (`P0`–`P2` spill/failover, `P3` fail over on cooldown/error, `P4`–`P5` fall back only on `MessageNotVisibleError` or offline sender). Legacy maps missing `map_sender_id` or `"s"` are backfilled by `core_app/application/health/map_sender_repair_executor.py`.
* **Safe Download Staging & NTFS Sparse I/O:** Downloads write to `<target>.tdrive.part` (`PART_SUFFIX = ".tdrive.part"`), pre-allocating files on Windows NTFS with `FSCTL_SET_SPARSE` (`0x000900C4`) for zero-overhead random-offset chunk writes, and atomically rename on completion. Resuming a paused or interrupted transfer skips already-recorded parts cleanly.
* **UI Progress Throttling:** `TDriveService._create_progress_adapter()` throttles repeated progress updates to **`0.10` seconds** (100 ms) per task while guaranteeing immediate emission on critical status transitions (`completed`, `failed`, `cancelled`, `paused`, `queued`, `transferring`).
