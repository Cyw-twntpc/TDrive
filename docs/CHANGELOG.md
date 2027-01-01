# Changelog

All notable changes to TDrive are documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and Semantic Versioning (`MAJOR.MINOR.PATCH`).

## [Unreleased]

## [2.14.0] - 2027-01-02

### New Features
- **Standalone Two-Column Media Ingest Dialog & Size-Based Recommendations**: Replaced the embedded `QSplitter` sidebar in `WebBrowserWorkspace` with a modeless two-column `DownloadPanelWidget` (`QDialog`, `840x580`, draggable header, `Esc` to close) so web pages keep 100% canvas width and the candidate list never stretches or jumps as streams arrive. Added fixed-height (`56px`) candidate cards with a `Recommended` badge, automatic sorting that prioritizes the largest non-DRM main stream (`>= 512 KB`) while demoting tiny ads and DRM streams, and manual selection protection against background re-ranking.
- **End-to-End File Size Probing & Live Previews**: Extended `_RESPONSE_SNIFF_HOOK_JS` to forward `content_length`, upgraded `SniffWorker.inspect_candidate()` with `HEAD` / `Range: bytes=0-0` probing for direct media plus HLS/DASH bandwidth-duration estimation, updated `format_catalog.build_format_options()` to estimate missing sizes from `tbr`/`abr * duration` and display sizes on default preset options, and added live size preview badges and footer summaries responding to quality, track mode, clip range, and batch checkbox changes across all 11 locales.
- **Bilingual Public Website (`website/`)**: Added the Astro + Starlight bilingual public website with optimized fonts/contrast/animations, Google Search Console verification, live deployment configuration, and direct installer links.

### Bug Fixes & Stability
- **Built-in Browser Media Playback & Sniffing Performance**: Enabled `FullScreenSupportEnabled` across `IsolatedBrowserContext`, `create_page()`, and `_IsolatedWebPage`, wiring `fullScreenRequested` through `MainWindow.set_video_fullscreen()`. Rewrote `_RESPONSE_SNIFF_HOOK_JS` to peek only the first 256 bytes via `resp.body.getReader()` + `reader.cancel()` instead of cloning full responses, gated MSE `view.slice()` behind `state.enabled || needInit`, derived the desktop User-Agent dynamically by stripping `QtWebEngine/<ver>`, and paused background HTML5 media on `hideEvent()`.
- **Web Ingest Lifecycle, Multi-Tab Attribution & Telegram UI Fixes**: Marshaled MSE capture UI state updates safely via `_mse_state_changed` Qt signal, normalized Strategy 2 `encrypting` progress events to `uploading` on both backend and `TransferView`, awaited async `MseCaptureSession.acleanup()` inside `mse_mux_runner.py` to prevent pending `_write_loop` tasks, surfaced `ITEM_ALREADY_EXISTS` duplicate warnings and enqueue errors on `DownloadPanelWidget`, matched background sniffed candidates to their owning tab without overwriting active batch/playlist lists, preserved `#page-telegram` `.selected` state across page switches (and removed dead `#trash-floating-toolbar` lookup), and force-refreshed Telegram folder options after inline folder creation.

### Security, CI & Dependencies
- **Supply-Chain Security & Automation**: Added CodeQL analysis, OpenSSF Scorecard, Dependabot configuration, `SECURITY.md`, scoped release token permissions, and an optional VirusTotal scan upload step in `release.yml`.
- **Dependency & Workflow Upgrades**: Upgraded `aiohttp`, `cryptography`, `Pillow`, `pypdf`, `opencv-python` (`5.1.0.95`), `pyinstaller` (`6.22.3`), `qasync` (`0.29.1`), `flake8` (`7.5.0`), `actions/download-artifact` (`v8.0.2`), and `github/codeql-action` (`v4.39.7`).

## [2.13.0] - 2026-12-30

### New Features
- **Sender-Aware Persistent Routing & Map `"s"` Field (`main_db` Schema v8)**: Added idempotent `main_add_files_map_sender_id` migration (`version=8`) appending nullable `files.map_sender_id` at the tail of `files` (preserving legacy positional SQL dump restores) with partial index `idx_files_missing_map_sender`. Map JSON entries now record an optional sibling `"s": {"<global_msg_id>": <sender_id>}` chunk-sender map across all upload paths (`file_batch.py`, `stream_ingest.py`, `forward_importer.py`, and `video_subblock_compat.py`), automatically hydrated into `client_hub.sender_cache` on read so restarts hit the owning bot directly with zero probe RPCs.
- **Priority-Gated Read Routing (No Read Round-Robin)**: Removed blind worker-bot round-robin polling for all cloud reads while preserving round-robin for uploads. Unknown senders now route directly to `Main_Account` (never truncated by `max_attempts`), while known bot-owned messages gate `Main_Account` borrowing/failover by `ClientPriority` (`P0`-`P2` spill/failover, `P3` fail over on cooldown/error, `P4`-`P5` fall back only on `MessageNotVisibleError` or offline sender).
- **Legacy Map Sender Backfill Executor & Localization**: Added `core_app/application/health/map_sender_repair_executor.py` wired into both L2 background slices (`P5`) and manual file repair (`P1`), supporting DB-only backfill (Case A) and safe Map re-upload with optimistic `map_msg_id` locking and sync-before-delete (Case B). Added `issue_missing_map_sender` across all 11 locale files.

### Bug Fixes & Stability
- **`TelegramClientHub.open_stream` Lifecycle & `FloodWaitError` Cooldown**: Hardened `open_stream()` with `handed_off` / `held_slot` outer `try ... finally` cleanup so cancellations, timeouts, and exceptions always release slots, scheduler entries, and download throttle refcounts; added dedicated `FloodWaitError` cooldown marking and main-account failover.
- **Off-Loop MSE Capture & Proxy Credential Redaction**: Moved MSE Base64 decoding, per-track chunk disk writes, and temporary directory cleanup off the Qt UI / `qasync` event loop using a thread-safe per-session FIFO background queue (`enqueue_b64_batch`, `flush_pending_writes`, `acleanup`/`cleanup_async`). Redacted `userinfo@` credentials (including malformed ports) in `apply_ingest_proxy()` warning logs.
- **Map & Thumbnail Pack Hub Routing, TD512 Throttling & Async FS I/O**: Routed `MetadataManager.save_map_file_with_sender()` (`ClientOp.SEND_TEXT` / `ClientOp.UPLOAD_BYTES`, `ThrottleLane.UPLOAD`, `hub._main_user_id` fallback) and `ThumbnailPackPublisher.publish_thumbnails()` through `TelegramClientHub` with `FloodWaitError` failover and `record_uploaded_message()`. Fixed TD512 streaming download tail-byte rate-limiter accounting via `streamed_bytes_ref`, moved synchronous filesystem calls in `DownloadStrategy` to `asyncio.to_thread()`, promoted `retire_messages_after_sync()` to `health/_common.py`, replaced dynamic `# type: ignore[attr-defined]` injections in `service_factory.py` with explicit constructor/public-method DI, added `FolderExistenceChecker` `Protocol` for `FileStatusWatcher`, and synced `docs/README.md` and `docs/STORAGE_AND_TRANSFER.md` to the four-database v2.13 architecture.

### Compatibility & Testing
- **Sub-Block Upgrade & Regression Coverage**: Updated `video_subblock_compat.py` to backfill missing chunk senders before stamping `map_sender_id` (keeping `NULL` when incomplete so L2 picks it up). Added unit tests covering Schema v8 trailing-column positional restore, 5-bot unknown sender routing, full `P0`-`P5` matrix, Map `"s"` zero-probe reads, `map_sender_repair_executor` Case A/B/optimistic rollback, `open_stream` timeout/FloodWait cleanup, Map upload failover, proxy credential redaction, async MSE FIFO ordering, TD512 tail-byte throttling, and thumbnail pack Hub slot recording.

## [2.12.1] - 2026-12-29

### Bug Fixes & Stability
- **`PriorityClientScheduler` Per-Entry Wakeup & Failover Priority Protection**: Replaced the shared wake event with per-entry `wake_event` and cached candidate lists to eliminate wake races and 50 ms polling overhead. Added `requeue()` (preserving original `enqueued_at` and active failover `preferred_clients`) inside `wait_for_entry_slot()` so failover retries remain visible to `notify()` and continue blocking lower-priority peers.
- **Healthy Main Account Priority Ahead of Cooled-Down Bots**: Extracted pure routing logic into `core_app/infrastructure/telegram/client_hub/routing.py` and updated `_order_bots_and_main()` to order healthy worker bots -> healthy `main_client` -> cooled-down worker bots -> cooled-down `main_client`, preventing cooled-down bots from evicting a healthy main account under `max_attempts`.
- **Stream Cancellation, Health Priority Propagation & Forwarded Repair Routing**: Wired `priority` and `cancel_group` through `TelegramClientHub.acquire_slot()`, `ProgressiveChunkFetcher`, `StreamBuffer`, `MetadataManager`, `media_repair_executor`, and `HealthMaintenanceService` (including `forward_key` repair reads via `TelegramClientHub` and explicit `ClientCancelledError` propagation). Avoided double download throttling when `client_hub` is active and converged `TransferDispatcher` candidate selection onto `TelegramClientHub`.
- **Compatibility Fixes & Regression Tests**: Updated `ClientOp.DOWNLOAD_BYTES` to prefer `msg.download_media()` when callable, attached `main_client` to `client_hub` in the `web_bridge` fixture, cleaned obsolete `health-lease` / `leased` docstrings, and added regression tests (`test_case17`–`test_case22`).

## [2.12.0] - 2026-12-29

### New Features
- **Unified `TelegramClientHub` (`core_app/infrastructure/telegram/client_hub/`)**: Introduced a centralized Telegram client hub with structured `ClientRequest` forms (`dataclass` + `from_dict()`/`to_dict()`/`validate()`), sender-aware `OWNER_BOT_OR_MAIN` routing backed by `SenderMetadataCache`, per-client slot pooling, shared bot cooldown tracking, and zero-I/O `get_diagnostics_snapshot()` observability.
- **6-Tier Priority Scheduling & Thread-Safe Cancellation**: Added `PriorityClientScheduler` (`P0`–`P5` FIFO `deque` queues with live dispatch-time aging capped at `P3`, `P0` reserved main control slot, and no cross-client head-of-line blocking) along with `ClientCancelToken` and group-scoped cancellation marshaled safely onto the owning event loop via `call_soon_threadsafe`.
- **Directionally Isolated Automatic Throttling**: Added `DirectionalThrottleController` separating `ThrottleLane.DOWNLOAD` and `ThrottleLane.UPLOAD` so download/preview/stream demand caps only the download limiter and never throttles uploads. Added reusable session `reset()` (on logout) distinct from permanent `shutdown()` (on app exit).

### Bug Fixes & Stability
- **Megagroup Bot-to-Bot `MessageEmpty` Fix in Health & Repair**: Routed `MetadataManager` map saves/fetches, `HealthMaintenanceService`, `media_repair_executor`, `pack_gc_executor`, `TransferDispatcher`, `StreamBuffer`, `ProgressiveChunkFetcher`, `ForwardedStreamReader`, `PreviewService`, `share/relay_helpers`, `share/share_service`, and legacy migrations through `TelegramClientHub` with write-through sender caching and `main_client` fallback.
- **Granular Stream Prewarm Cancellation & Manual Repair Abort**: Split `StreamBuffer` cancellation groups into `stream:prewarm:{file_id}` vs `stream:active:{file_id}` so seeks never cancel active playback, cleaned up prewarm child tasks on hover switch, mapped background reads (`realtime_demand=False`) to `P5` without triggering throttling, and wired `health:manual:{run_id}` cancellation on manual repair abort.
- **Legacy `client_lease.py` & Dead-Code Removal**: Removed the retired `HealthClientLeaseManager` (`core_app/application/health/client_lease.py`) and all residual lease/reservation paths, removed unused code across ingest/transfer/UI modules, replaced `# noqa: F401` re-export suppressions with explicit `__all__` declarations, and removed obsolete plan documents.

## [2.11.0] - 2026-12-29

### New Features
- **Pre-Faststart `source_hash` (Schema v7) & Legacy Faststart Compatibility**: Added idempotent `main_add_files_source_hash` migration (`version=7`) with partial index `idx_files_source_hash` and `core_app/migrations/video_faststart_compat.py`. Upload pre-checks match `hash` and `source_hash` in O(1), Option B deduplication skips FFmpeg remux and chunk uploads when `source_hash` matches existing content, cloud-to-cloud moves cross-match `(hash, source_hash)`, and legacy `source_hash IS NULL` MP4 upload collisions lazily backfill `source_hash` while keeping download pre-checks exact on `hash`.
- **Hourly Background Update Checks with `ETag` & Rate-Limit Backoff**: Added a 1-hour background update check interval (`UPDATE_CHECK_INTERVAL_MS`) with in-flight guarding and repeat-toast deduplication (keeping badges visible). Automatic checks send `If-None-Match` so HTTP `304 Not Modified` responses do not consume GitHub API primary quota, and honor `Retry-After` / `X-RateLimit-Reset` backoff without affecting manual checks.

### Bug Fixes & Stability
- **Conflict Pre-Checks & Folder Merge Safeguards**: Hardened upload, move, and download conflict pre-checks to fail closed on pre-check errors, catch intra-batch folder and case-insensitive path collisions, prevent duplicate conflict entries when moving folders that collide with both the destination and the same batch, preserve unexpected post-check download collisions via non-destructive rename, and skip source-folder deletion only when explicit `skip` policies explain remaining items.
- **Faststart Hash Alignment & `autoFaststartOnUpload` Consistency**: Resolved canonical `files.hash` / `files.size` via `FileRepository.get_file_content_meta()` on Option B `source_hash` deduplication, re-hashed remuxed output when a caller supplies a pre-remux `pre_calculated_hash`, and stopped auto-skipping via `remote_source_hash` when `autoFaststartOnUpload` is disabled.
- **SQL Dump Restore & Cross-Group Snapshot Purge**: Qualified `DROP TABLE` / `DROP TRIGGER` / `DROP VIEW` statements with `main.` in `_drop_objects_before_sql_restore()` and invoked `strip_legacy_main_fts5_objects()` after SQL restores so `temp.search_index` and temp triggers are never dropped. Updated `purge_old_bases` cleanup to scan all known storage groups using per-group high-water marks so concurrent writes are preserved.

### Testing
- **Snapshot Compat & Cross-Platform Regression Coverage**: Added `tests/unit/migrations/test_snapshot_compat.py` with isolated WAL paths, expanded conflict/faststart/update-manager Python and Node.js unit tests, and normalized Windows path comparisons in download path reservation tests.

## [2.10.0] - 2026-12-29

### New Features
- **TDDB v1 Page-Level Incremental Cloud Snapshots**: Added `snapshot_codec.py`, `snapshot_chain.py`, and `core_app/migrations/snapshot_compat.py` to replace full-DB uploads with 96-byte framed `TDDB` v1 Base/Delta envelopes using 4 KB BLAKE2b page diffs, SHA-256 verification, two-phase safe GC (retaining 1 cold-backup Base), monotonic `msg.id` Pre-Push Guard conflict detection, conflict WAL quarantine on restart, and `HealthMaintenanceService` idle compaction (`seq >= 15`).
- **Local Machine-Bound Encrypted Snapshot Cache (`db_cache/`)**: Added `snapshot_cache.py` using per-DB HMAC sub-keys derived from the machine-bound local key for zero-download cold starts, delta catch-up, fault-tolerant writes, and logout isolation across `main_db`, `share_db`, and `forward_db`.
- **Optional Custom Cloud DB Encryption Password**: Added support for configuring, changing, and disabling an optional custom password to add a zero-knowledge encryption layer for cloud metadata databases (`Settings -> System -> Cloud Database Encryption`).
- **Manual File Check & Repair Modal Workflow**: Added a right-click `Repair Files` context menu action (files only, supporting multi-selection without folders) backed by `HealthMaintenanceService.inspect_and_repair_targets()` and `repair_files_async`, with a live progress and results modal that continues running in the background when closed and provides an explicit `Abort Repair` button.
- **Offline Test Mode**: Added an offline mock Telegram backend, sandbox configuration, login bypass, isolation hooks, and `[TEST MODE]` window title indicator for local development and automated testing.

### Performance
- **Temp-Schema FTS5 Isolation & O(1) No-Op Sync Skip**: Moved `main_db` `search_index` and its 6 triggers into SQLite's `temp` schema (removing forced `VACUUM` from normal syncs) and added an O(1) `(conn.total_changes, PRAGMA schema_version)` skip path to avoid unnecessary backups and uploads.

### Bug Fixes & Stability
- **Accurate Date Sorting**: Exposed numeric `modif_date_ts` timestamps across folder/file repositories and `FileService` so file list date sorting works reliably across locales and formats.
- **Video Thumbnail Refresh & Cloud Sync Hardening**: Added `thumb_packs` to `MetadataManager.ALLOWED_TABLES`, forced `sync_cloud_db=True` on manual video thumbnail refreshes, logged warnings on failed cloud syncs, and detected/re-fetched stale thumbnail packs.
- **Modal Close Behavior, Audio Crispness & Onboarding Layout**: Unified modal backdrop-close behavior and removed redundant cancel buttons where close (`×`) buttons exist, prevented the settings password modal from closing its parent Settings popover, removed the `Remind Later` button from the update modal, sharpened expanded audio player typography, and fixed button overflow in onboarding step 6.
- **Window Detach Idempotency & Cross-Platform Typing**: Made window detach idempotent and guarded Win32-only `ctypes` symbols for Linux `mypy` checks.

### Build, CI & Documentation
- **Full `mypy` Coverage & Stable Qt Teardown**: Expanded CI `mypy` checks to `core_app`, `main.py`, and `scripts`, and stabilized Windows Qt/WebEngine test teardown.
- **Documentation & Test Coverage**: Documented TDDB v1 snapshots, `db_cache/`, `mutmut` targets, and offline test mode usage/guidelines, and added unit/frontend/E2E tests for manual file repair, UI fixes, and test mode.

## [2.9.0] - 2026-12-28

### New Features
- **Semantic File Format Versioning (`files.format_ver`) & Schema v6**: Added idempotent `main_add_files_format_ver` migration (`version=6`) adding `files.format_ver TEXT DEFAULT NULL` and `idx_files_format_ver`, plus a declarative `FILE_FORMAT_MIGRATION_RULES` table supporting multi-version format alignment (`SUBBLOCK_FORMAT_VERSION = "2.5.0"`). Legacy `m.sb_v >= 1` markers are treated as read-only for zero-reupload backfills, writing `m.sb_v` is retired across all write paths, and replaced cloud messages are deleted only after confirmed `sync_db_to_cloud()` completion.
- **Active `moov` & `sb_parts` Streaming Metadata**: Added `MetadataManager.get_file_map_entry()` and `StreamBuffer._chunk_meta_cache` so persisted `m.moov` drives prewarm decisions (`faststart`/`non_mp4` skip tail probe; `moov_after_mdat` fetches head + tail in parallel immediately) and `m.sb_parts` gates progressive sub-block decoding with legacy fallbacks.
- **Unified `format_ver` Stamping & Sub-Block Stream Ingest**: Stamped `APP_VERSION` on newly uploaded, stream-ingested, forward-ingested, and share-imported files (leaving legacy un-upgraded shared videos without `"name"` / sub-block proof at `NULL`), and aligned `StreamIngestPipeline` to encrypt video head/tail chunks with 512 KB sub-blocks directly during upload via `TransferDispatcher.dispatch_upload_stream(..., chunk_encryptor=...)`.

### Performance
- **Batched Format Migration & Sender Probes**: Updated `video_subblock_compat.backfill_legacy_video_subblocks()` to batch-prefetch cloud map entries (`_fetch_map_files_batch`, 100 IDs per slice), fast-stamp `m.sb_v >= 1` videos in bulk, batch-probe chunk `sender_id` metadata via `main_client.get_messages()`, and consolidate cloud DB snapshot sync and old-message deletion per slice.
- **Batched Thumbnail Repair Chunk Lookups**: Updated `media_repair_executor.repair_missing_thumbnails_batch()` to prefetch chunk lists once per batch via `get_files_chunks_batch()`.
- **Transfer Progress Batching & Streaming TD512 Decryption**: Batched transfer progress writes and streamed TD512 chunk decryption to reduce overhead and peak memory during transfers.

### Bug Fixes & Stability
- **Repository Size Formatting Hardening**: Hardened `BaseRepository._format_size` against edge-case inputs.

### Refactoring & Architecture
- **Web Bridge Async Cleanup**: Retired remaining blocking sync audio, tree, and settings bridge slots in favor of async flows.

### Build, CI & Documentation
- **Combined Coverage Gate & Cross-OS Combine Fix**: Enabled `relative_files = true` for cross-OS coverage combining, added a combined coverage gate (`>= 80%`), and expanded `mutmut` targets.
- **Test Suite & Documentation Sync**: Split monolithic UI tests, added phase 1–6 contract tests, and synced architecture, README, development, and testing inventory documentation.

## [2.8.1] - 2026-12-28

### Bug Fixes & Stability
- **Health-Leased Owner-Bot Routing & Duplicate RPC Guard**: Respected `sender_cache` when `use_health_lease` is active in `ProgressiveChunkFetcher.select_stream_clients_for_chunk()` so worker bots do not query messages sent by other bots (preventing `no message returned` / empty chunk failover loops during background streaming). Scoped missing-message tracking inside the retry policy so immediate encrypted fallback after `download_chunk_progressive()` skips a duplicate `get_messages` RPC, and added `client=` to the missing-message warning log.
- **Video Sub-Block Backfill Sender Routing**: Updated `_download_raw_chunk_for_backfill()` in `core_app/migrations/video_subblock_compat.py` to probe chunk metadata once via `main_client`, route directly to the owning worker bot or `main_client` (reusing `prefetched_msg`), and return `None` immediately when a message is missing instead of probing blind worker bots.

## [2.8.0] - 2026-12-28

### New Features
- **TDTP Immutable Thumbnail Packs & Schema v5**: Added the immutable binary `TDTP` thumbnail pack subsystem, `thumb_packs` schema v5 migration, unified `thumbnail_cache` BLOB storage with independent 200 MB disk quota and 50 MB memory LRU, and WebP thumbnail MIME handling.
- **Derived-Data Health Maintenance Service**: Added `HealthMaintenanceService` with leased worker-bot capacity, background pack compaction/GC, database corruption salvage, and reactive single-flight repair hooks.

### Bug Fixes & Stability
- **Low-Disk Thumbnail Eviction Guard**: Fixed `ThumbnailCacheStore.evict_for_incoming_locked` to commit and run `PRAGMA incremental_vacuum(64)` after each deletion batch and abort after two non-improving rounds instead of wiping all thumbnails.
- **Off-Loop Pack Validation & Partial Pack Repair**: Combined TDTP pack decoding and Pillow WebP validation inside a single `asyncio.to_thread` call in `PreviewService._download_missing_thumb_packs`, and scheduled reactive `thumbnail` repairs for missing or corrupt entries inside otherwise valid packs.
- **Batch Thumbnail Cache Efficiency**: Updated `put_thumbnails_batch` to run a single eviction pass with `executemany` upserts and `get_thumbnails_batch` to debounce access-timestamp flushes once per batch.
- **Cross-Platform CI & Typing Fixes**: Added non-Windows fallback stubs in `win32_frameless.py`, resolved all `mypy` errors across `file_repository.py`, `transfer_database.py`, and `preview_service.py`, and aligned WebP static thumbnail and legacy defrag worker test assertions.

### Refactoring & Architecture
- **Web Bridge Async Hardening**: Retired legacy blocking sync `@Slot` methods using `_async_call` / `QtEventLoop` across `files_mixin.py` and `transfer_mixin.py`, cleaned unused re-exports from `api_bridge.py`, split event-loop memory state from off-loop SQLite I/O for transfer controls, and updated `docs/ARCHITECTURE.md`.
- **Core, Cache & Preview Decomposition**: Introduced `BaseCloudSnapshotManager` across Main/Share/Forward metadata managers, extracted `PrioritySemaphore`, `HealthQueryRepository`, `ThumbnailCacheStore`, `PreviewBlobStore`, `DocumentRangeCache`, `TelegramMediaProxyHandler`, `ProgressiveChunkFetcher`, and `ForwardedStreamReader`, introduced `YtDlpDownloadOptions` with URL log redaction, and consolidated legacy `local_thumbs.db` compatibility into `core_app/migrations/thumbnail_compat.py`.
- **Native UI & Frontend JS Decomposition**: Split `VideoPlayerWidget` into icon, controls, and VLC controller modules, split `MainWindow` into `win32_frameless.py` and `caption_bar.py`, and split `TelegramBrowser` and `SettingsHandler` into focused dialog, ingest, and tab helper scripts while preserving facade compatibility.

## [2.7.0] - 2026-12-27

### New Features
- **11-Language UI & Auto-Detection**: Expanded localization to 11 languages (`en-US`, `zh-TW`, `zh-CN`, `ja-JP`, `ko-KR`, `de-DE`, `fr-FR`, `es-ES`, `pt-PT`, `ru-RU`, `hi-IN`) with `en-US` as the default locale, country-based initial auto-detection (`languageExplicit` tracking), dropdown language switchers in login and onboarding, full locale parity checks, and updated `TDrive.spec` bundle rules.
- **GPU / iGPU Rendering Mode & Frame-Drop Monitor**: Added DXGI adapter detection and Windows HKCU GPU preference management (`graphics_mode_manager.py`), a dedicated balanced iGPU CSS effects suite (`_igpu_effects.css`), an idle-aware sustained frame-drop detector (`frame_drop_monitor.js`) with a one-time Settings toast reminder, and a Settings toggle with confirmation and clean relaunch.
- **Telegram Browser Redesign & Bidirectional Paging**: Redesigned `#page-telegram` with scroll anchor stabilization, an improved file modal, unread message boundaries (`unread_after_msg_id`), media dimensions, and bidirectional paging (`min_id`).
- **Batch Rename Modal & Per-Path View Modes**: Added an atomic `batch_rename_files` database operation, a batch rename modal, `viewModeScope`, and per-account `folderViewModes` persistence.
- **Native Video Player Enhancements**: Added light/dark theme synchronization, lock-hide controls, context menu, subtitle file/folder lookup queries, and matching localization strings.
- **Transfer Prioritization & Seamless Folder Merging**: Prioritized in-progress transfer tasks and enabled seamless folder merging with hash checks across uploads, moves, and external drops.
- **480px Animated WebP Hover Previews**: Upgraded video animated WebP previews to 480px with a `files.preview_ver` migration and compatibility backfill, and centered fixed-size hover preview cards on grid items with smooth transitions.

### Bug Fixes & Stability
- **Disconnected Sync & Safe Telethon Shutdown**: Added `is_client_disconnected()` and `safe_disconnect_client()` to cancel untracked `MTProtoSender._reconnect()` tasks, retained strong references for keepalive ping tasks, deferred cloud DB sync while disconnected, aborted `_retry_with_backoff()` on disconnect errors, and flushed pending DB syncs on reconnect.
- **Corrupt Thumbnail DB Recovery**: Quarantined and rebuilt corrupt `local_thumbs.db` files on initialization while salvaging intact rows from backups.
- **Clean Update Installer Launch**: Disposed WebEngine before exiting and launched prepared update installers after the Qt event loop finishes shutting down.
- **File List & Toolbar UI Fixes**: Formatted sidebar transfer speed, included subfolder sizes in totals, fixed sort icons, and anchored the floating selection toolbar inside the main content viewport.

### Build & CI
- **GitHub Actions Node.js 24 Upgrade**: Upgraded CI and release workflow actions to Node.js 24 compatible releases.
- **Cross-Platform Typing & Test Alignment**: Guarded DXGI `ctypes` helpers for non-Windows `mypy` checks and aligned packaging, locale, and timestamp test assertions with the 11-locale `en-US` default.

## [2.6.0] - 2026-12-26

### New Features
- **512 KB Sub-Block Framed AES-GCM & MP4 Faststart**: Added 512 KB sub-block framed AES-GCM encryption and automatic MP4 faststart remuxing during upload, controlled by a new upload setting (`autoFaststart`).
- **Legacy Video Sub-Block Backfill**: Added a post-login background compatibility backfill (`core_app/migrations/video_subblock_compat.py`) to upgrade legacy video uploads to 512 KB sub-block framing.
- **Hover Video Prewarming**: Added video hover prewarming in the web UI to reduce playback startup latency.

### Performance
- **Progressive Streaming & Persistent Chunk-Map Cache**: Added progressive video streaming, a persistent chunk-map cache, and a tiered head LRU cache in the preview layer.
- **Video Player Reuse**: Reused `VideoPlayerWidget` and `MediaPlayer` instances and trimmed redundant libVLC probing overhead.
- **Deduplicated ffprobe Pass**: Eliminated duplicate `ffprobe` passes during video thumbnail generation.

### Bug Fixes & Stability
- **Backfill Stream Contention & Cleanup**: Prevented stream contention during legacy backfill and ensured active streams are properly cleaned up.
- **Background Stream Cancellation**: Added background stream flags and aborted in-flight stream fetches when clients disconnect.
- **Upload Retry Resilience**: Added retries for transient `FilePartMissingError` failures during Telegram chunk uploads.
- **Log Redaction**: Redacted sensitive stream tokens in thumbnail logs and logged URLs in ingest modules.
- **Settings Normalization & Trash Cleanup**: Normalized setting types with unified JSON serialization, cleaned up `TrashService`, and propagated child iframe DRM aborts to the top frame.
- **Frontend Localization & Collators**: Refreshed ingest tools on language changes and updated five frontend collators to rebuild with locale-aware sorting.

### Build & Documentation
- **Architectural Decoupling**: Removed blocking sync auth bridge slots, extracted `service_factory.py`, extracted the declarative `settings_coordinator.py`, decoupled the preview layer with ports/Pillow/paginator helpers, extracted the pure WAL frame parser, extracted ingest candidate classification, and switched log/preview cache paths to lazy resolution.
- **Packaging & Documentation Sync**: Hardened `TDrive-Update.iss` contract tests, aligned vendor/`cryptg` comments, and synced FFmpeg engine, `VideoStreamer` routes, and test inventory counts across docs.

## [2.5.0] - 2026-12-25

### New Features
- **Incremental Delta Updates**: Added per-build SHA-256 file manifests (`TDrive-Manifest-<version>.json`), adjacent-version Inno Setup delta installers (`TDrive-Update-<prev>-to-<next>.exe`), and automatic delta package selection in `UpdateManager` with fail-closed full-installer fallback.
- **Automated Cloud Release Pipeline**: Added `docs/CHANGELOG.md`, `scripts/extract_changelog.py`, and a tag-triggered GitHub Actions release workflow publishing verified installers, manifests, and release notes directly.
- **Realtime Frontend-Demand Throttling**: Added configurable settings (`realtimeDemandThrottleEnabled`, `realtimeDemandThrottleMbps`, `realtimeDemandIdleSeconds`) that temporarily cap active background transfers (including in-flight chunks) whenever remote thumbnails, previews, or streams are fetched, restoring user limits after the configured idle window.
- **Same-Name Conflict Policies**: Added end-to-end `overwrite`, `rename`, and `skip` handling with an interactive conflict dialog ("Apply to all") across cloud uploads, cloud moves (soft-deleting overwritten files to Recycle Bin and merging folders), and local downloads (atomic `.tdrive.part` replacement).

### Performance
- **Main-Account Failover Concurrency Cap**: Enforced an independent shared upload+download semaphore (`MAX_MAIN_ACCOUNT_FAILOVER_CHUNKS = 2`) for chunk RPCs falling back to the main Telegram account.

### Bug Fixes & Stability
- **Test Log Directory Isolation**: Redirected both `logger_config.LOG_DIR` and `api_bridge.LOG_DIR` in test fixtures and automatically closed newly attached root `FileHandler` instances on test teardown.
- **Expanded Static Type Checking**: Expanded CI `mypy` coverage to include all of `core_app/core`, `core_app/migrations`, `core_app/application`, and `core_app/infrastructure`.

## [2.4.2] - 2026-12-23

### Highlights
TDrive v2.4.2 introduces a redesigned IINA-style video player, animated video hover previews, a desktop-style Telegram resource browser, SOCKS5 proxy support, offline auto-pause/resume resilience, and sender-bot chunk routing for megagroups.

### New Features
- **IINA-Style Video Player Redesign**: Added floating translucent Tool overlays, custom seek/volume sliders, playback speed controls, and improved fullscreen UX.
- **Animated Video Previews**: Added grid animated WebP hover previews, delayed 25% video cover extraction, manual random-timestamp thumbnail refresh, and legacy v2 video backfill.
- **Desktop Telegram Browser**: Redesigned `#page-telegram` with chat-style UI, server-side filters, pagination, jump-to-message, skeletons, cached avatars, full thumbnail endpoints, quick actions, and album selection.
- **Offline Resilience & Auto-Resume**: Added startup offline dialog, active network connectivity monitor, and automatic pause/resume for interrupted transfers.
- **SOCKS5 Proxy & Local Ingest**: Added SOCKS5 proxy support via `aiohttp-socks` with live proxy updates, routed local ingest saves to the Downloads tab, and added strategy badges plus SRT upload support.

### Performance
- **Faster Video Startup**: Reduced video startup latency through parallel chunk downloading, batched prefetching, and tuned VLC flags.

### Bug Fixes & Stability
- **Megagroup Chunk Routing**: Routed chunk downloads by original sender bot to eliminate bot-to-bot `MessageEmpty` errors in megagroups.
- **Local Media Proxy Hardening**: Added request deduplication, negative caching, timeouts, and graceful stream cancellation.
- **Lifecycle & Reconnect Hardening**: Improved ping-timeout reconnect handling and deferred compatibility repairs until worker bots are connected.
- **Forwarded Media & Large Video Backfill**: Added HTTP Range thumbnail fallback for large videos and support for `forward_key` previews and aligned resumable downloads.

### Build & Documentation
- **GitHub Native Digest Verification**: Replaced standalone `SHA256SUMS` manifests with GitHub's native `asset.digest` SHA-256 verification.
- **Session Logs Tab**: Added an in-app session logs viewer tab, fixed video hover preview regressions, and added encrypted Telegram history caching.

## [2.4.1] - 2026-12-21

### Highlights
TDrive v2.4.1 delivers modular codebase refactoring, a uv-locked multi-tier CI/verification pipeline, FFmpeg installer integration, and fast update mode.

### New Features
- **Installer & Fast Update Mode**: Added optional FFmpeg component installation, fast update mode preserving existing settings and engines, welcome page restoration, and stale `_internal` cleanup.
- **Build Verification & Smoke Testing**: Added `--smoke-test` CLI mode, frozen build verifier (`scripts/verify_frozen_build.py`), and mutation score gating.

### Performance
- **Cryptographic Acceleration**: Pinned `cryptg==0.5.2` and bundled it inside the PyInstaller spec for faster MTProto encryption.

### Bug Fixes & Stability
- **Cache Locking & Compat Backfill**: Hardened preview cache locking, added DI hooks, and added `v2.3.0` compatibility backfill for upload thumbnails.
- **Transfer Dispatcher Unification**: Unified chunk upload dispatching and exact resume byte calculation across upload strategies.
- **CI Runner Isolation**: Isolated headless Qt, keyring backends, and VLC vendor checks with explicit job timeouts.

### Build & Documentation
- **Modular Decomposition**: Split upload strategies, share helpers, ingest runners, web bridge service mixins, native browser widgets, and frontend shell controllers into focused modules.
- **Multi-Tier Quality Gates**: Adopted `uv` lockfile management, pre-commit hooks, mirrored Python test suites, golden baselines, Node.js JS tests, OS boundary tests, and updated development/testing guides.

## [2.4.0] - 2026-12-20

### Highlights
TDrive v2.4.0 introduces the integrated media ingest pipeline, native isolated web browser workspace, Telegram resource browser UI, and immutable `forward_key` Share v2 support.

### New Features
- **Media Ingest Pipeline**: Implemented web media ingest runners, streaming upload pipelines, and Share v2 forward support.
- **Native Web Browser Workspace**: Added an isolated native web browser workspace with clipboard media URL prompts and ingest IPC.
- **Telegram Resource Browser**: Added the `#page-telegram` browser UI, transfer ingest view, and localization keys.

### Build & Documentation
- **Database & Forward Architecture**: Added `forward_db`, immutable `forward_key` v3 migration hooks, and `SyncManagerPort` dependency injection.
- **Bridge Mixin Architecture**: Split `api_bridge.py` into domain mixins and updated development and media ingest design documentation.
