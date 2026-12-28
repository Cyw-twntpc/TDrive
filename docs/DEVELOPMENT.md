# Development, Packaging & Testing Guide

This guide covers setting up a local development environment, understanding source vs. packaged runtime paths, building the Windows installer, running the test suite, and adding localizations.

---

## Development Setup

### Prerequisites
* **OS:** Windows 10 / 11 (x64)
* **Python:** **3.10+** (repo `.venv` / `venv` uses Python 3.12)
* **Optional Build Tool:** Inno Setup 6 (`ISCC.exe`) for compiling the Windows installer

### Environment Setup

```powershell
# 1. Install exact locked runtime + dev dependencies with uv
uv sync --frozen --group dev

# 2. Run TDrive from source
uv run --frozen python main.py
```

> **Note:** Always run checks, tests, and build scripts using `venv\Scripts\python.exe` rather than global system Python.

---

## Test Mode (Offline Mock Telegram Sandbox)

Run TDrive without logging in to Telegram using an isolated, persistent local mock backend:

```powershell
# Launch directly into MainWindow with simulated Telegram storage & sample data
uv run --frozen python main.py --test-mode

# Reset simulated Telegram data & local sandbox DBs (preserves test_config.json)
uv run --frozen python main.py --test-mode --test-reset

# Optional custom sandbox directory or config file
uv run --frozen python main.py --test-mode --test-data-dir .\file\my_sandbox --test-config .\my_test_config.json
```

You can also enable Test Mode via environment variables: `TDRIVE_TEST_MODE=1`, `TDRIVE_TEST_DATA_DIR`, and `TDRIVE_TEST_CONFIG`.

### Sandbox Layout (`file/test_mode/`)
* `test_config.json` — auto-generated configuration controlling mock account info, transfer speeds (`upload_speed_mb_per_sec`, `download_speed_mb_per_sec`), `rpc_latency_ms`, `progress_chunk_kb`, `worker_bot_count`, seeding flags, and optional `simulate_flood_wait_every_n_chunks`.
* `mock_telegram/store.db` & `mock_telegram/blobs/` — persistent SQLite WAL database and raw blob storage backing simulated chats, messages, zero-copy forwards, invites, topics, and file chunks.
* `file/user_data/` & `file/log/` — isolated local settings, caches, WAL files, and logs (real `file/user_data/` and Windows Registry entries are never touched; vendor engines under `core_app/vendor/` are reused).

### Maintenance Guidelines for Future Changes
Most day-to-day changes (UI, CSS, i18n, folder/trash/search/dedup logic, encryption, transfer scheduling/rate limiting, preview/playback logic, share link encoding) run through production code and **do not** require separate Test Mode updates.

Update the Test Mode layer only when touching these boundaries:
* **New Telethon methods or TL requests** — implement the matching stub on `MockTelegramClient` (`core_app/infrastructure/telegram/mock_backend/client.py`). Unhandled TL requests currently log at `DEBUG` and return `True`.
* **New local paths or OS registry writes** — paths routed through `utils.get_user_data_dir()`, `utils.get_logs_dir()`, or relative `./file/user_data/` are automatically isolated. Guard any new hardcoded absolute path or Windows Registry write with `is_test_mode_enabled()`.
* **New outbound HTTP/network checks** — guard new startup update/telemetry calls with `is_test_mode_enabled()` (or an option in `test_config.json`) so offline sandboxes stay clean.
* **Core DB schema or map file format changes** — update `core_app/infrastructure/telegram/mock_backend/seeder.py` if `FileRepository.add_file` arguments or map JSON keys change (`tests/integration/test_test_mode_e2e.py` verifies this contract).

---

## Runtime Paths: Source vs. Frozen Builds

`core_app/core/utils.py` separates writable runtime directories depending on `sys.frozen`:

| Artifact / Directory | Source Run (`python main.py`) | Frozen / Installed (`TDrive.exe`) |
| :--- | :--- | :--- |
| **App Data Root** (`get_app_data_dir()`) | Repository root (`./`) | `%LOCALAPPDATA%\TDrive\` |
| **User Data, DBs, WAL, Logs** | `./file/user_data/`, `./file/logs/` | `%LOCALAPPDATA%\TDrive\user_data\`, `logs\` |
| **Downloaded Updates** (`UpdateManager.updates_dir`) | `./updates/` | `%LOCALAPPDATA%\TDrive\updates\` |
| **Writable Vendor Engines** (`get_writable_vendor_dir()`) | `./core_app/vendor/` (`vlc/`, `ffmpeg/`, `LibreOffice/`) | `%LOCALAPPDATA%\TDrive\vendor\` |
| **Vendor Search Order** (`get_vendor_search_dirs()`) | Writable vendor dir → `_MEIPASS/core_app/vendor` | `%LOCALAPPDATA%\TDrive\vendor` → `<exe_dir>\vendor` → `_MEIPASS/core_app/vendor` |

---

## Packaging & Release Pipeline

TDrive uses a two-stage Windows build pipeline managed by **`scripts/build_installer.py`**, **`TDrive.spec`**, and **`installer/TDrive.iss`**, with the root **`VERSION`** file serving as the single source of truth read by `core_app/core/app_info.py`, PyInstaller, and Inno Setup.

### 1. PyInstaller Onedir Bundle (`TDrive.spec`)
* Bundles `main.py`, `core_app` submodules, and `web/` into `dist/TDrive/`.
* **Bundle Slimming (`_should_keep_bundle_entry`):** Prunes unused Qt6 DLLs (retaining only `_REQUIRED_QT6_DLLS`), QML trees (`pyside6/qml/`), `*.debug.pak` / `qtwebengine_devtools_resources.pak`, unused Qt plugin directories (`_DROP_PLUGIN_DIRS`), and non-target QtWebEngine/PDF.js locales (keeping `en-us`, `zh-tw`, `zh-cn`).
* **Externalized Heavy Runtimes:** `core_app/vendor/` (`vlc`, `ffmpeg`, `LibreOffice`) is intentionally excluded from `dist/TDrive/` (`build_installer.py` asserts `_internal/core_app/vendor` has no leaked payloads).

### 2. Inno Setup 6 Installer (`installer/TDrive.iss`)
* Compiles `dist/TDrive/` into `dist/installer/TDrive-Setup-<APP_VERSION>.exe` using `lzma2/ultra64` solid compression.
* **Installation Modes:**
  * `full` (Recommended): Core app + optional **VLC Media Engine** (`~51 MB`) + **FFmpeg Media Engine** (`~69 MB`) + **LibreOffice Document Engine** (`~178 MB`).
  * `compact`: Core app only (engines download on demand inside TDrive when needed).
  * `custom`: User-selectable components.
* **Verified Downloads:** Downloads `vlc.zip`, `ffmpeg.zip`, and `LibreOffice.zip` from the GitHub `runtime-assets` release tag, verifies SHA-256 checksums, and extracts them atomically into `%LOCALAPPDATA%\TDrive\vendor\`.
* **Protocol & Silent Upgrade:** Registers `HKCU\Software\Classes\tdrive` and supports silent in-app upgrades via `/SILENT /CLOSEAPPLICATIONS /RESTARTAPPLICATIONS /SP- /SUPPRESSMSGBOXES /SKIPVENDORDOWNLOAD /LAUNCHAFTER`.

### 3. Build Manifest, Delta Updates & Automated Cloud Release
* **Per-Build Manifest (`TDrive-Manifest-<APP_VERSION>.json`):** `scripts/build_installer.py` writes a deterministic SHA-256 + size manifest for every file under `dist/TDrive/` whenever the bundle exists (rejecting leaked `_internal/core_app/vendor/` entries).
* **Adjacent-Version Delta Installer (`installer/TDrive-Update.iss`):** When `--prev-manifest <path>` is provided, `scripts/build_installer.py` diffs manifests, stages only added/modified files plus a generated `[InstallDelete]` list for removed files, and compiles `dist/installer/TDrive-Update-<prev>-to-<next>.exe`. `InitializeSetup` verifies the installed version matches `PrevAppVersion`, and `UpdateManager` automatically selects the delta package only when `current_version == prev` and a verified GitHub `asset.digest` SHA-256 is present (falling back to the full installer otherwise).
* **Changelog & GitHub Actions Release Pipeline:** Maintain English release notes under `docs/CHANGELOG.md` using `## [X.Y.Z] - YYYY-MM-DD` headings. Pushing a `vX.Y.Z` tag (or running `.github/workflows/release.yml` via `workflow_dispatch`) runs reusable verification (`.github/workflows/release-verify.yml`), builds the full installer, manifest, and optional delta installer, extracts notes via `scripts/extract_changelog.py`, and publishes the GitHub Release.

### 4. Running the Build Script

```powershell
# Full build: PyInstaller Onedir + manifest + Inno Setup installer
uv run --frozen python scripts/build_installer.py

# Build with adjacent-version delta update installer
uv run --frozen python scripts/build_installer.py --prev-manifest prev/TDrive-Manifest-2.4.1.json

# Skip PyInstaller and compile Inno Setup only (specify ISCC.exe if not in PATH)
uv run --frozen python scripts/build_installer.py --skip-pyinstaller --iscc "C:\Program Files (x86)\Inno Setup 6\ISCC.exe"

# Run PyInstaller Onedir build + manifest only
uv run --frozen python scripts/build_installer.py --skip-inno

# Static type checking (enforced in CI)
uv run --frozen mypy core_app main.py scripts
```

### 5. Environment Overrides (Testing Releases & Mirrors)
Defined in `core_app/core/app_info.py`:
* `TDRIVE_UPDATE_API_URL`: Override the GitHub Releases API endpoint queried by `UpdateManager`.
* `TDRIVE_VENDOR_BASE_URL`: Override the base URL used by `VendorComponentManager` to fetch `vlc.zip`, `LibreOffice.zip`, and `ffmpeg.zip`.

---

## Automated Testing

The test suite lives under `tests/` (currently **143 test files / 1860 tests** — 1796 pytest + 64 Node.js — refreshed 2026-12-28 via `uv run --frozen pytest --collect-only -q` and `node --test tests/frontend_js/*.test.mjs`; see `tests/TESTING.md`).

```powershell
# Run full Python test suite (run frontend separately on Windows)
uv run --frozen pytest tests/ --ignore=tests/frontend -v --tb=short

# Run by category
uv run --frozen pytest tests/unit/ -v          # Unit tests (99 files, 1375 tests)
uv run --frozen pytest tests/integration/ -v   # Integration E2E flows (19 files, 169 tests)
uv run --frozen pytest tests/e2e/ -v           # Critical offline E2E flows (1 file, 3 tests)
uv run --frozen pytest tests/frontend/ -p no:randomly -v  # QWebEnginePage JS tests (13 files, 217 tests; NO --cov on Windows)
uv run --frozen pytest tests/property/ -v      # Hypothesis property tests (2 files, 32 tests)
node --test tests/frontend_js/*.test.mjs       # Node.js pure-JS unit tests (9 files, 64 tests)

# Measure non-frontend Python coverage (do NOT combine --cov with tests/frontend/ on Windows due to IOCP crash)
uv run --frozen pytest tests/ --ignore=tests/frontend --cov=core_app --cov-report=term-missing -q

# Measure main.py coverage separately
uv run --frozen pytest tests/unit/presentation/native_ui/test_single_instance_tray_autostart.py tests/unit/presentation/web_bridge/test_app_service_lifecycle.py --cov=main --cov-report=term-missing -q
```

### Coverage Acceptance Thresholds
Pytest configuration lives in `pyproject.toml` (`[tool.pytest.ini_options]`, including strict markers and strict asyncio mode). CI enforces coverage via `--cov-fail-under=55` on `unit-and-property` and combines `.coverage.unit` + `.coverage.integration` in the `coverage-gate` job (`--fail-under=80` across `core_app` + `main`, excluding `tests/frontend/` to avoid the Windows IOCP crash). Target thresholds: `core_app` overall >= 85% (every module >= 50%), `infrastructure/telegram` >= 75%, `presentation/web_bridge` >= 80%, `application/preview` >= 80%, `application/ingest` >= 80%, `application/file_system` >= 80%, `presentation/native_ui` >= 82%, `main.py` >= 70%, `scripts/build_installer.py` >= 50%, and explicit contract/behavioral coverage across all 53 TDrive JS modules under `web/js/` (excluding third-party `qwebchannel.js`).

### Key Test Isolation Guards (`tests/conftest.py`)
* `isolated_user_data_paths` (session autouse): Redirects all runtime data/settings paths to temporary directories so `file/user_data/` is never touched.
* `backup_and_restore_guard` (session autouse): Records a read-only SHA-256 manifest of `file/` before/after tests and warns on unexpected mutations without overwriting live SQLite WAL files.
* `strict_network_guard` (session autouse): Blocks outbound network I/O; Telethon, `aiohttp`, and sockets are mocked.
* `in_memory_db` & `web_bridge`: Provide isolated `:memory:` databases (resetting `DatabaseConnection._instance = None` and `ShareDatabaseConnection._instance = None`) and a full mocked `TDriveService` + `Bridge`.

---

## Localization (i18n)

* **Supported Locales:** `zh-TW` (`web/locales/zh-TW.json`, default) and `en-US` (`web/locales/en-US.json`).
* **DOM Binding:** Static HTML elements use `data-i18n`, `data-i18n-placeholder`, and `data-i18n-tooltip` attributes translated by `I18nManager` (`web/js/i18n.js`).
* **Dynamic Updates:** Changing language persists via `SettingsManager` (`language` key) and dispatches the `i18nChanged` `CustomEvent` so controllers (`FileTreeHandler`, `FileListHandler`, `TrashHandler`, `ShareController`, `AudioPlayerHandler`, `HelpCenter`, `SystemManager`) re-render localized strings without reloading.
* **Adding a New Locale:** Create `web/locales/<locale>.json` matching the key hierarchy of `zh-TW.json` and register it in the Settings language selector (`web/index.html`).
