# TDrive Data Migrations & Backward Compatibility (`core_app/migrations/`)

This package centralizes TDrive data-structure migrations (schema migrations) and cryptographic/key-format backward compatibility logic. **Application modules must not embed legacy compatibility code directly.** All cross-version compatibility logic must be defined here and invoked by the application through public hooks.

---

## 1. Compatibility Policy & Minimum Supported Version

- **Minimum supported data version (`MIN_SUPPORTED_DATA_VERSION`): `v2`**
- **Current data format version (`CURRENT_DATA_VERSION`): `v2`**
- **v1 data policy:** All `v1` formats are no longer supported and are not retained in application code or migration lists. This includes non-bit-packed 32-bit message IDs (`group_index < 1` / unencoded IDs), early SQLite snapshots missing `v2` columns (`folder_type`, `icon_data`, `thumb_src_folder_id`, etc.), and pre-epoch WAL logs without `.bak.epoch`.
- **v2.0.0 crypto compatibility:** Early `v2.0.0` key-derivation formats (local `500,000`-iteration PBKDF2, cloud DB `100,000`-iteration PBKDF2 with fixed salt `b"TDRIVE_FIXED_SALT_V1"`, and `SHA-256(password + salt)` file chunks/caches) remain readable through external migration providers in `crypto_migrations.py` and are seamlessly upgraded to `v2.2+` on write/rewrap.

---

## 2. `v2` Baseline Format (Current `v2.2+`)

| Data Category | Current (`v2.2+`) Spec | Application Entry Point |
| :--- | :--- | :--- |
| **Local credentials & session** (`local`) | `PBKDF2-HMAC-SHA256`, `600,000` iterations, salt = `SHA-256("tdrive-salt-{api_id}")`, pepper + HWID, `AES-256-GCM` | `AuthService` -> `migrate_info_json_if_legacy()` / `decrypt_secure_data_compat()`; `SessionManager` -> `migrate_secure_file_if_legacy()`; `crypto_handler.decrypt_secure_data` -> `try_decrypt_legacy_secure_payload()` |
| **Cloud DB snapshots & map files** (`cloud_db`) | `PBKDF2-HMAC-SHA256`, `600,000` iterations, per-account domain salt `SHA-256("tdrive-cloud-db-v2:{api_id}")`, `AES-256-GCM` | `MetadataManager` / `ShareMetadataManager` / `ForwardMetadataManager` -> `decrypt_with_migrations(..., scope="cloud_db")` |
| **File chunks & encrypted cache** (`file_chunk`) | `HMAC-SHA256(key=salt, msg=b"tdrive-file-key-v2:" + password)`, `AES-256-GCM`; `PreviewCacheManager` hash index `SHA-256("tdrive-cache-v2:" + hash)` | `file_processor.decrypt_bytes_and_write(..., file_hash=...)` / `telegram_comms` / `StreamBuffer` / `PreviewCacheManager` -> `decrypt_with_migrations(..., scope="file_chunk", ...)` |
| **Global message ID** | 64-bit `(group_index << 32) \| raw_msg_id` (`group_index >= 1`) | `core_app/core/utils.py` |
| **SQLite schema** (`main_db` / `share_db` / `forward_db`) | Includes `folders.folder_type`, `folders.icon_data`, `folders.thumbs_db_*`, `files.thumb_src_folder_id`, `files.has_thumb`, `files.forward_key` (`idx_files_forward_key`), `forwarded_media.forward_key` (`idx_fwd_key`), and `idx_trash_type_item` | `DatabaseConnection._create_tables` -> `migrate_main_db(cursor)`; `ShareDatabaseConnection._create_tables` -> `migrate_share_db(cursor)`; `ForwardDatabaseConnection._create_tables` -> `migrate_forward_db(cursor)` |
| **WAL backup log** | Binary length + CRC32 frame format, with `PRAGMA user_version` and `.bak.epoch` | `TransactionLogger.replay()` |

---

## 3. Module Structure & Extension Rules (for future `v2 -> v3+`)

- `registry.py`: Defines `MIN_SUPPORTED_DATA_VERSION`, `CURRENT_DATA_VERSION`, the `SchemaMigration` data structure, and `run_schema_migrations()` (runs only steps where `version > MIN_SUPPORTED_DATA_VERSION`).
- `schema_migrations.py`: Holds `MAIN_DB_MIGRATIONS`, `SHARE_DB_MIGRATIONS`, `FORWARD_DB_MIGRATIONS`, and `TRANSFER_DB_MIGRATIONS`. All SQL migration functions must be **idempotent** (for example, check `PRAGMA table_info` before running `ALTER TABLE`).
- `crypto_migrations.py`: Manages legacy key-derivation providers by domain (`local`, `cloud_db`, `file_chunk`). When upgrading algorithms to a future `v3`, move the current `v2` key-derivation logic here and register it as a fallback provider. Do not add fallback branches directly to `crypto_handler.py`, `metadata_manager.py`, or `dispatcher.py`.
- `transfer_compat.py`: Houses idempotent `transfer_db` queue-state compatibility repair hooks (no schema changes) invoked by `TransferDatabaseConnection` and `QueueRepository.reset_zombie_tasks()`.
- `thumbnail_compat.py`: Houses orphaned `task_thumbnails` recovery, active post-login missing video-thumbnail backfill invoked by `LifecycleServiceMixin.start_background_services()`, and the idempotent `v2.4.0+` legacy video `25%` thumbnail + Animated WebP preview backfill (`backfill_legacy_video_thumbs_and_previews`, `backfill_dedup_video_preview_if_missing`). Post-login repair executes `backfill_legacy_video_thumbs_and_previews` ahead of `backfill_missing_media_thumbnails` so legacy image decode stalls do not starve video hover preview backfill; `VideoThumbnailGenerator.generate_with_preview` uses managed FFmpeg first on HTTP Range streams.

> When adding a migration function or changing `MIN_SUPPORTED_DATA_VERSION`, update the compatibility history below in the same change.

---

## 4. Compatibility & Migration History

| Data Version | Release / Change Date | Compatibility Scope & Core Format | Status | Notes |
| :--- | :--- | :--- | :--- | :--- |
| **`v1`** | 2025 - 2026-12 | Non-bit-packed 32-bit message IDs; early SQLite snapshots without `folder_type` / `thumb_src_folder_id` columns and without `.bak.epoch` WAL | **Dropped / unsupported** | Removed after the project minimum compatibility baseline was raised to `v2` on 2026-12-08. |
| **`v2`** | 2026-12-08 | 64-bit global message IDs (`group_index >= 1`); complete `folders`/`files`/`trash_metadata` indexes and `VACUUM` + WAL epoch mechanism; `v2.2+` strengthened KDFs (`600,000` iterations, domain-separated cloud salt `tdrive-cloud-db-v2:{api_id}`, `HMAC-SHA256` chunks) | **Current baseline & minimum supported version** | Application code uses hooks in `core_app/migrations/`, preserving an extension surface for future `v3+`. |
| **`v2+ (forward_key)`** | 2026-12-20 | Idempotent `main_add_files_forward_key` migration adding immutable `files.forward_key TEXT DEFAULT NULL` + `idx_files_forward_key`, plus `forwarded_media.forward_key TEXT NOT NULL UNIQUE` and `migrate_forward_db` hook for `forward_db` (replaces unreleased `forward_ref_id` autoincrement cross-DB key) | **Active schema extension** | Backward-compatible with existing `v2` snapshots (`forward_key` defaults to `NULL`). |
| **`v2.3.0 -> v2.4.0+ (queue & thumbnail compat)`** | 2026-12-21 | `transfer_compat.repair_v230_stalled_transfer_queue()` reconciles all-completed parent tasks and normalizes orphaned `queued`/`pending`/`transferring` tasks to `paused` (preserving `task_progress`); `thumbnail_compat` repairs cross-folder dedup `thumb_src_folder_id` links, flushes orphaned `task_thumbnails` rows, and actively backfills missing cloud video & image thumbnails (hydrating cloud `thumbs.db` first, prefix-first video download with bounded EOF-`moov` retry) | **Active compatibility repair** | Idempotent, no schema changes; keeps `transfer_db` compatible with `v2.3.0` snapshots and repairs missing video/image thumbnails automatically post-login. Pass 1 defers non-Shared-Zone legacy videos (`preview_msg_id IS NULL`) to Pass 2 (`backfill_legacy_video_thumbs_and_previews`) so both the 25% cover and Animated WebP are generated in one pass, and falls back to local HTTP Range streaming via `VideoStreamer` for large (`> max_fallback_full_bytes`) non-faststart `.mp4`/`.mov`/`.m4v` videos whose prefix decode produces no thumbnail. |
| **`v2.4.0+ (video 25% thumbnail & animated WebP backfill)`** | 2026-12-22 | Legacy `v2` videos (`files.preview_msg_id IS NULL`) gracefully fall back to their existing static cover thumbnail before backfill completes; post-login `thumbnail_compat.backfill_legacy_video_thumbs_and_previews()` streams each active non-Shared-Zone legacy video via the local proxy to generate a refreshed `25%` static cover (replacing legacy `10%` covers) plus an 8-frame Animated WebP preview, uploads the WebP to Telegram, updates `files.preview_msg_id` / `files.preview_hash` / `files.has_thumb`, overwrites local and cloud folder `thumbs.db`, and `backfill_dedup_video_preview_if_missing()` performs the same upgrade from the local file on upload dedup hits | **Active compatibility repair** | Idempotent, zero schema changes; reuses existing `v2` columns (`files.preview_msg_id`, `files.preview_hash`, `files.has_thumb`). Older `v2` clients ignore `preview_msg_id` on videos and continue streaming `file_chunks` normally; Shared Zone and trashed videos are never mutated. |

### 4.1 v2.0.0 -> v2.2+ Seamless Crypto Migration (2026-12-09)

| Data | v2.0.0 Legacy Format (readable) | v2.2+ Current Format (new writes) | Migration Behavior |
| :--- | :--- | :--- | :--- |
| Local secure payload (`info.json` / `*.session.enc`) | PBKDF2-HMAC-SHA256 `500,000` iterations, salt = `SHA-256("tdrive-salt-{api_id}")`, pepper + HWID | PBKDF2-HMAC-SHA256 `600,000` iterations (same salt/pepper/HWID inputs) | `migrate_info_json_if_legacy()` (for `info.json`) and `migrate_secure_file_if_legacy()` (for `*.session.enc`) use `decrypt_secure_payload_with_status()`: when a legacy payload is decrypted successfully, it is atomically rewritten in the current format (seamless replacement). |
| Cloud DB / Share DB snapshots and maps (`cloud_db`) | PBKDF2-HMAC-SHA256 `100,000` iterations, fixed salt `b"TDRIVE_FIXED_SALT_V1"` | PBKDF2-HMAC-SHA256 `600,000` iterations, salt = `SHA-256("tdrive-cloud-db-v2:{api_id}")` | `decrypt_with_migrations(..., "cloud_db", api_id)` reads legacy data; new snapshots/maps are always written with the current key (naturally replaced on next sync). Existing Telegram messages are immutable, so legacy and new formats may coexist. |
| File chunks / preview cache blobs (`file_chunk`) | `SHA-256(password + salt)` | `HMAC-SHA256(key=salt, msg=b"tdrive-file-key-v2:" + password)` | `file_processor.decrypt_bytes_and_write(..., file_hash=...)`, `telegram_comms`, `StreamBuffer`, and `PreviewCacheManager` invoke `decrypt_with_migrations(..., "file_chunk", password, salt)` to read legacy data; newly uploaded chunks and newly written cache blobs use the current key. Existing remote chunks are immutable, so legacy and new formats may coexist. |

Implementation location: `crypto_migrations.py` (`derive_v200_*` + `register_v200_legacy_key_providers()` + `decrypt_secure_payload_with_status()` + `migrate_info_json_if_legacy()` + `migrate_secure_file_if_legacy()`); `__init__.py` registers providers idempotently on import. Application modules only call public migration hooks.
