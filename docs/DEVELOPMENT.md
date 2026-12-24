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

## Runtime Paths: Source vs. Frozen Builds

`core_app/core/utils.py` separates writable runtime directories depending on `sys.frozen`:

| Artifact / Directory | Source Run (`python main.py`) | Frozen / Installed (`TDrive.exe`) |
| :--- | :--- | :--- |
| **App Data Root** (`get_app_data_dir()`) | Repository root (`./`) | `%LOCALAPPDATA%\TDrive\` |
| **User Data, DBs, WAL, Logs** | `./file/user_data/`, `./file/logs/` | `%LOCALAPPDATA%\TDrive\user_data\`, `logs\` |
| **Downloaded Updates** (`UpdateManager.updates_dir`) | `./updates/` | `%LOCALAPPDATA%\TDrive\updates\` |
| **Writable Vendor Engines** (`get_writable_vendor_dir()`) | `./core_app/vendor/` (`vlc/`, `LibreOffice/`) | `%LOCALAPPDATA%\TDrive\vendor\` |
| **Vendor Search Order** (`get_vendor_search_dirs()`) | Writable vendor dir → `_MEIPASS/core_app/vendor` | `%LOCALAPPDATA%\TDrive\vendor` → `<exe_dir>\vendor` → `_MEIPASS/core_app/vendor` |

---

## Packaging & Release Pipeline

TDrive uses a two-stage Windows build pipeline managed by **`scripts/build_installer.py`**, **`TDrive.spec`**, and **`installer/TDrive.iss`**, with the root **`VERSION`** file serving as the single source of truth read by `core_app/core/app_info.py`, PyInstaller, and Inno Setup.

### 1. PyInstaller Onedir Bundle (`TDrive.spec`)
* Bundles `main.py`, `core_app` submodules, and `web/` into `dist/TDrive/`.
* **Bundle Slimming (`_should_keep_bundle_entry`):** Prunes unused Qt6 DLLs (retaining only `_REQUIRED_QT6_DLLS`), QML trees (`pyside6/qml/`), `*.debug.pak` / `qtwebengine_devtools_resources.pak`, unused Qt plugin directories (`_DROP_PLUGIN_DIRS`), and non-target QtWebEngine/PDF.js locales (keeping `en-us`, `zh-tw`, `zh-cn`).
* **Externalized Heavy Runtimes:** `core_app/vendor/` (`vlc`, `LibreOffice`) is intentionally excluded from `dist/TDrive/` (`build_installer.py` asserts `_internal/core_app/vendor` has no leaked payloads).

### 2. Inno Setup 6 Installer (`installer/TDrive.iss`)
* Compiles `dist/TDrive/` into `dist/installer/TDrive-Setup-<APP_VERSION>.exe` using `lzma2/ultra64` solid compression.
* **Installation Modes:**
  * `full` (Recommended): Core app + optional **VLC Media Engine** (`~51 MB`) + **LibreOffice Document Engine** (`~178 MB`).
  * `compact`: Core app only (engines download on demand inside TDrive when needed).
  * `custom`: User-selectable components.
* **Verified Downloads:** Downloads `vlc.zip` and `LibreOffice.zip` from the GitHub `runtime-assets` release tag, verifies SHA-256 checksums, and extracts them atomically into `%LOCALAPPDATA%\TDrive\vendor\`.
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
uv run --frozen mypy core_app/core core_app/migrations core_app/application core_app/infrastructure
```

### 5. Environment Overrides (Testing Releases & Mirrors)
Defined in `core_app/core/app_info.py`:
* `TDRIVE_UPDATE_API_URL`: Override the GitHub Releases API endpoint queried by `UpdateManager`.
* `TDRIVE_VENDOR_BASE_URL`: Override the base URL used by `VendorComponentManager` to fetch `vlc.zip`, `LibreOffice.zip`, and `ffmpeg.zip`.

---

## Automated Testing

The test suite lives under `tests/` (currently **87 test files / 1181 tests**, refreshed 2026-12-21 via `pytest --collect-only -q`; see `tests/TESTING.md`).

```powershell
# Run full test suite
venv\Scripts\python.exe -m pytest tests/ -v --tb=short

# Run by category
venv\Scripts\python.exe -m pytest tests/unit/ -v          # Unit tests (54 files, 787 tests)
venv\Scripts\python.exe -m pytest tests/integration/ -v   # Integration E2E flows (17 files, 136 tests)
venv\Scripts\python.exe -m pytest tests/frontend/ -v      # QWebEnginePage JS tests (12 files, 188 tests)
venv\Scripts\python.exe -m pytest tests/property/ -v      # Hypothesis property tests (1 file, 27 tests)
venv\Scripts\python.exe -m pytest tests/test_conftest_fixtures.py tests/test_empirical_challenger.py tests/test_share_feature.py -v  # Root fixture/feature suites (3 files, 43 tests)

# Measure non-frontend Python coverage (do NOT combine --cov with tests/frontend/ on Windows due to IOCP crash)
venv\Scripts\python.exe -m pytest tests/unit/ tests/integration/ tests/property/ tests/test_conftest_fixtures.py tests/test_empirical_challenger.py tests/test_share_feature.py --cov=core_app --cov-report=term-missing -q

# Measure main.py coverage separately
venv\Scripts\python.exe -m pytest tests/unit/test_single_instance_tray_autostart.py tests/unit/test_app_service_lifecycle.py --cov=main --cov-report=term-missing -q
```

### Coverage Acceptance Thresholds
No pytest config file (`pytest.ini` / `pyproject.toml`) is used; pass `--cov` flags directly on the CLI. Target thresholds: `core_app` overall >= 85% (every module >= 50%), `infrastructure/telegram` >= 75%, `presentation/web_bridge` >= 80%, `application/preview` >= 80%, `application/ingest` >= 80%, `application/file_system` >= 80%, `presentation/native_ui` >= 82%, `main.py` >= 70%, `scripts/build_installer.py` >= 50%, and explicit behavioral assertions for all 39 JS modules under `web/js/`. Frontend tests (`tests/frontend/`) run in a separate command without `--cov` because combining coverage tracing with `QWebEnginePage` loops triggers a Windows IOCP fatal exception.

### Key Test Isolation Guards (`tests/conftest.py`)
* `isolated_user_data_paths` (session autouse): Redirects all runtime data/settings paths to temporary directories so `file/user_data/` is never touched.
* `backup_and_restore_guard` (session autouse): Snapshots `file/` via SHA-256 + ZIP and auto-restores if altered.
* `strict_network_guard` (session autouse): Blocks outbound network I/O; Telethon, `aiohttp`, and sockets are mocked.
* `in_memory_db` & `web_bridge`: Provide isolated `:memory:` databases (resetting `DatabaseConnection._instance = None` and `ShareDatabaseConnection._instance = None`) and a full mocked `TDriveService` + `Bridge`.

---

## Localization (i18n)

* **Supported Locales:** `zh-TW` (`web/locales/zh-TW.json`, default) and `en-US` (`web/locales/en-US.json`).
* **DOM Binding:** Static HTML elements use `data-i18n`, `data-i18n-placeholder`, and `data-i18n-tooltip` attributes translated by `I18nManager` (`web/js/i18n.js`).
* **Dynamic Updates:** Changing language persists via `SettingsManager` (`language` key) and dispatches the `i18nChanged` `CustomEvent` so controllers (`FileTreeHandler`, `FileListHandler`, `TrashHandler`, `ShareController`, `AudioPlayerHandler`, `HelpCenter`, `SystemManager`) re-render localized strings without reloading.
* **Adding a New Locale:** Create `web/locales/<locale>.json` matching the key hierarchy of `zh-TW.json` and register it in the Settings language selector (`web/index.html`).
