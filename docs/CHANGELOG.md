# Changelog

All notable changes to TDrive are documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and Semantic Versioning (`MAJOR.MINOR.PATCH`).

## [Unreleased]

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
