# TDrive Test System

## Quick Start

```bash
# Run daily fast unit loop (seconds-level, no GUI/integration/slow/os_real)
uv run --frozen pytest -m "not integration and not slow and not frontend and not e2e and not gui and not os_real" -q

# Run zero-dependency Node.js JS unit tests (web/js/ logic in real JS runtime)
node --test tests/frontend_js/*.test.mjs

# Run all non-frontend tests with coverage
uv run --frozen pytest tests/ --ignore=tests/frontend --cov=core_app --cov=main -q

# Run a specific test category
uv run --frozen pytest tests/unit/ -v           # Unit tests only
uv run --frozen pytest tests/integration/ -v    # Integration tests only
uv run --frozen pytest tests/e2e/ -v            # Critical offline E2E flows
uv run --frozen pytest tests/frontend/ -p no:randomly -v  # Frontend (JS) tests only (shared QWebEnginePage DOM; NO --cov on Windows)
uv run --frozen pytest tests/property/ -v       # Hypothesis property & stateful machine tests
uv run --frozen pytest -m os_real -v            # Real Windows OS boundary tests (subprocess tree, IPC, keyring, tray)

# Run pre-release frozen executable smoke test (source check)
uv run --frozen python main.py --smoke-test

# Run mutation score gate (after mutmut or cosmic-ray run)
uv run --frozen python scripts/check_mutation_score.py --cosmic-ray-db <path.cr.sqlite> --min-score 75.0

# Run a single test file
uv run --frozen pytest tests/unit/core/test_core.py -v

# Run a single test
uv run --frozen pytest tests/unit/core/test_core.py::TestCryptoHandler::test_encrypt_decrypt_roundtrip -v

# Stop on first failure
uv run --frozen pytest tests/ -x

# Random-order determinism verification
uv run --frozen pytest tests/ --ignore=tests/frontend --randomly-seed=42 -q
```

**Requirements:** Use `uv run --frozen ...` (locked to Python `3.12.10` in `.python-version`, `pyproject.toml`, and `uv.lock`). On Windows, `tests/conftest.py` automatically sets `QTWEBENGINE_CHROMIUM_FLAGS="--no-sandbox --disable-gpu"` (matching CI so Chromium GPU/sandbox helpers do not hang at exit) and defaults `QT_QPA_PLATFORM=offscreen` for pure-widget tests (which call `.show()`) so native windows do not pop up; runs that include QtWebEngine (`tests/frontend/`, `test_main_window_frameless.py`, `test_web_browser_workspace.py`, or broad `tests/`/`tests/unit/presentation` runs) keep the `windows` platform to avoid PySide6 6.10.1 offscreen C++ teardown crashes/hangs. Explicit env var overrides are always honored.

---

## Test Inventory

| Category | Directory | Files | Tests | Description |
|----------|-----------|-------|-------|-------------|
| Unit | `tests/unit/` | 99 | 1375 | Pure-logic, contract, DI, symmetry, security, degradation, and mutation boundary tests mirroring `core_app/` |
| Integration | `tests/integration/` | 19 | 169 | Multi-component, SQLite WAL, filesystem, loopback, and real Windows OS (`os_real`) boundary flows |
| E2E | `tests/e2e/` | 1 | 3 | Critical offline end-to-end user flows wired through `TDriveService`, `Bridge`, and `ShareService` |
| Frontend (QtWebEngine) | `tests/frontend/` | 13 | 217 | JS/bridge behavior via `QWebEnginePage` + real bridge (`frontend_e2e` marks critical flows; NO `--cov` on Windows) |
| Frontend (Node.js) | `tests/frontend_js/` | 9 | 64 | Zero-dependency `node:test` pure-JS unit tests for `web/js/` logic |
| Property-Based | `tests/property/` | 2 | 32 | Hypothesis property-based & 5 `RuleBasedStateMachine` stateful tests |
| **Total** | | **143** | **1860** | |

*Counts refreshed via `uv run --frozen pytest --collect-only -q` and `node --test tests/frontend_js/*.test.mjs` (2026-12-28). Zero flat `test_*.py` files remain in `tests/`, `tests/unit/`, or `tests/integration/`, and all 15 legacy umbrella/extend/regression filenames have been renamed to mirror `core_app/`.*

---

## Directory Structure

```text
tests/
  conftest.py                          # Shared fixtures, lazy Qt imports, auto-marker taxonomy
  TESTING.md                           # This document
  fixtures/
    golden/                            # Persistent read-only synthetic v2.0.0 & v2.3.0 regression fixtures + SHA-256 manifest
      v2.0.0/                          # legacy_session.enc, legacy_info.json, legacy_chunk.enc, legacy_main_db.sqlite
      v2.3.0/                          # stalled_transfer_history.db
  unit/        (99 files, 1375 tests) # Mirrors core_app/{core,migrations,application,infrastructure,presentation}
    core/
    migrations/
    application/{auth,file_system,ingest,preview,sync,system,transfer}/
    infrastructure/{database,local_fs,telegram}/
    presentation/{native_ui,web_bridge}/
  integration/ (19 files, 169 tests)   # Mirrors core_app/{application,infrastructure,presentation} + real OS boundaries
    application/{file_system,ingest,share,sync,transfer}/
    infrastructure/
    presentation/
    system/                            # @pytest.mark.os_real real Windows subprocess tree, IPC, keyring, tray tests
  e2e/         ( 1 file,    3 tests)   # Critical offline end-to-end flows through TDriveService & Bridge
  frontend/    (13 files, 217 tests)   # JS behavior via QWebEnginePage + real bridge (no --cov on Windows)
  frontend_js/ ( 9 files,  64 tests)   # Zero-dependency Node.js (node:test) unit tests for web/js/ logic
  property/    ( 2 files,  32 tests)   # Hypothesis properties & 5 stateful state machines
```

For the current per-file inventory, run `pytest --collect-only -q` or list `tests/<category>/test_*.py`.

---

## Test Infrastructure

### Shared Fixtures (`conftest.py`)

| Fixture | Scope | Description |
|---------|-------|-------------|
| `qapp` | session | QApplication instance (required for PySide6) |
| `in_memory_db` | function | Isolated in-memory SQLite database (resets singleton) |
| `web_bridge` | function | Full `TDriveService` + `Bridge` with mocked Telegram client |
| `isolated_user_data_paths` | session (autouse) | Redirects all production file paths to temp directories |
| `backup_and_restore_guard` | session (autouse) | Read-only SHA-256 manifest guard for `file/` directory; emits `UserWarning` if modified without overwriting live WAL files |
| `strict_network_guard` | session (autouse) | Blocks all real network; mocks Telethon, aiohttp, sockets |
| `performance_tracker` | function | Tracks test execution time for performance assertions |

### How Isolation Works

Every test runs in a fully isolated environment:

1. **Database**: In-memory SQLite — no disk I/O, no cross-test contamination
2. **File system**: All paths redirected to temp directories via `isolated_user_data_paths`
3. **Network**: All external connections blocked by `strict_network_guard`
4. **Telegram client**: Mocked — no real API calls
5. **Production files**: Verified via read-only SHA-256 manifest (`backup_and_restore_guard`) to detect unexpected mutations without corrupting live SQLite WAL files

This means tests are safe to run at any time — they never touch production data or make network calls.

### Frontend Test Helper (`JSEnv`)

Frontend tests use a `JSEnv` helper class that wraps `QWebEnginePage` for evaluating JavaScript:

```python
env = JSEnv(page)
result = env.eval("AppState.currentPage")  # Sync evaluation
result = env.eval_promise("return await someAsync()")  # Async evaluation
```

Each frontend test file creates its own `js_env` / `js_page` fixture that:
- Creates an `asyncio` event loop in a daemon thread
- Instantiates `TDriveService` and `Bridge`
- Loads `web/index.html` (or `login.html`) into a `QWebEnginePage`
- Binds the bridge via `QWebChannel`
- Properly cleans up event loops and resources on teardown

---

## Test Categories Explained

### Unit Tests

Test individual functions and classes in isolation. Dependencies are mocked. Fast execution (~2 seconds total).

**Example**: `test_core.py::TestCryptoHandler` tests AES-256-GCM encrypt/decrypt without any Telegram or network interaction.

### Integration Tests

Test multi-component flows end-to-end. Multiple real components interact, but external services (Telegram, network) are still mocked. Slower (~5 seconds each).

**Example**: `test_e2e_file_lifecycle.py` tests the full upload workflow: file selection → encrypt → DB register → queue → progress callback → cloud sync — all with mocked Telegram.

### Frontend Tests

Verify JavaScript module behavior by loading real HTML pages into a headless `QWebEnginePage`. The Python bridge is fully functional; only Telegram is mocked.

**Example**: `test_js_controllers.py` tests `FileTreeHandler.compareAndSwitch()` by building a folder tree in JS and verifying the tree diff logic produces correct open/close operations.

### Property-Based Tests

Use the Hypothesis library to generate thousands of random inputs and verify invariants hold. Catches edge cases that hand-written tests miss.

**Example**: `test_properties.py` verifies `_format_size()` never raises exceptions for any positive integer input, and that `CryptoHandler` encrypt/decrypt is always reversible.

---

## Coverage Acceptance Thresholds & Mutation Gate

Tooling and pytest markers (`unit`, `integration`, `e2e`, `frontend`, `frontend_e2e`, `property`, `slow`, `gui`, `windows_only`, `os_real`) are centralized in `pyproject.toml` with `--strict-markers --strict-config`. Frontend tests (`tests/frontend/`) must be executed separately **without** `--cov` due to the Windows IOCP tracing crash documented under Known Issues.

**Three-tier verification cadence:**
- **Tier 1 (during dev):** Fast daily unit loop (`-m "not integration and not slow and not frontend and not e2e and not gui and not os_real"`) + `node --test tests/frontend_js/*.test.mjs`.
- **Tier 2 (pre-merge CI — `.github/workflows/ci.yml`):** Independent jobs for `lint`, `format`, `typecheck`, `unit-and-property` (`--cov-fail-under=55`), `integration-and-e2e`, `coverage-gate` (combines `.coverage.unit` + `.coverage.integration` and enforces `--fail-under=80` across `core_app` + `main`), `frontend-js-unit`, `frontend`, `packaging-contract`, and scheduled/manual `mutation` (enforced via `scripts/check_mutation_score.py --min-score 75.0`).
- **Tier 3 (pre-release — `.github/workflows/release-verify.yml`):** Builds PyInstaller onedir (`--skip-inno`), runs `scripts/verify_frozen_build.py` (executes `TDrive.exe --smoke-test` from an isolated temp copy with isolated `LOCALAPPDATA`), and runs `pytest -m os_real -v`.

| Scope | Target Threshold |
|-------|------------------|
| CI combined hard gate (`core_app` + `main.py`, `coverage-gate` job) | >= 80% (enforced in CI via `--fail-under=80`) |
| `core_app` long-term quality target (overall line coverage) | >= 85% |
| Core pure-logic mutation kill rate (`crypto_handler`, `share_crypto`, `url_router`, `file_processor`, `errors`, `pack_codec`, `priority_semaphore`, `settings_coordinator`) | >= 75% CI gate (sampled >= 80% verified) |
| Every individual `core_app` module | >= 50% |
| `core_app/infrastructure/telegram` | >= 75% |
| `core_app/presentation/web_bridge` | >= 80% |
| `core_app/application/preview` | >= 80% |
| `core_app/application/ingest` | >= 80% |
| `core_app/application/file_system` | >= 80% |
| `core_app/presentation/native_ui` | >= 82% |
| `main.py` | >= 70% |
| `scripts/build_installer.py` | >= 50% |
| Frontend JS modules under `web/js/` (excluding third-party `qwebchannel.js`) | All 53 modules have explicit contract/behavioral coverage |

---

## Known Issues

### Frontend Coverage Tracing Crash (Windows IOCP)

**Status**: Open (known limitation)

Running `pytest` coverage tracing (`--cov`) together with `tests/frontend/` (`QWebEnginePage` daemon-thread loops) triggers a Windows IOCP fatal exception. Collect Python coverage on non-frontend suites only (`tests/unit/`, `tests/integration/`, `tests/property/`, and the 3 root suites), and run `tests/frontend/` in a separate invocation without `--cov`.

### Windows Fatal Exception (0x80000003)

**Status**: Fixed (2026-07-24)

The frontend test fixtures (`js_env` / `js_page`) create `asyncio` event loops in daemon threads. On Windows, `SharedState.__init__` also creates an event loop via `asyncio.new_event_loop()` that gets immediately overwritten and leaked. During garbage collection, the leaked `ProactorEventLoop.__del__` triggers IOCP self-pipe creation that collides with the daemon thread's IOCP, causing a Windows fatal exception.

**Fix**: All frontend fixtures now track created event loops via a temporary `asyncio.new_event_loop` patch, explicitly close orphaned loops after `TDriveService` construction, and properly `close()` the daemon thread's loop during teardown.

### Pytest-Asyncio Strict Mode

The project uses `pytest-asyncio` in strict mode. Async fixtures must be explicitly marked with `@pytest_asyncio.fixture`. Sync fixtures cannot call `asyncio.get_event_loop()` — they must use `asyncio.new_event_loop()` in setup and close it in teardown.

### DatabaseConnection & ShareDatabaseConnection Singletons

`DatabaseConnection` and `ShareDatabaseConnection` are singletons (using `__new__` guards). Tests that need isolated databases use the `in_memory_db` fixture or explicitly reset `DatabaseConnection._instance = None` and `ShareDatabaseConnection._instance = None`.

### Single-Instance IPC Test Failure

**Status**: Fixed (2026-11-30)

`tests/test_share_feature.py::test_single_instance_ipc_and_clipboard_monitor` previously failed intermittently (`assert received == [link1]` received `[]`) due to a Win32 named-pipe close-before-read race and cross-thread `QLocalSocket` usage inside `ThreadPoolExecutor`. Fixed by adding an `OK\n` ACK handshake in `SingleInstanceBridge` and running the client side in an isolated child process.

---

## Performance Benchmarks

Tests in `test_performance_profile.py` enforce these thresholds:

| Benchmark | Threshold | Description |
|-----------|-----------|-------------|
| Bulk DB insert | < 5s | 100 file inserts into SQLite |
| FTS rebuild + search | < 3s | Rebuild FTS5 index + 10 searches |
| Crypto chunk streaming | < 3s | 10MB AES-256-GCM encrypt + decrypt |

---

## Writing New Tests

### Guidelines

1. **Use existing fixtures** — `in_memory_db`, `web_bridge`, `strict_network_guard` handle isolation automatically
2. **Mock external services** — Never call real Telegram API, never use real network
3. **One assertion per concept** — Keep tests focused
4. **Name tests descriptively** — `test_upload_dedup_skips_existing_hash` not `test_upload_2`
5. **Use `pytest.mark.asyncio`** for async tests (strict mode requires this)

### Adding a Unit Test

```python
# tests/unit/core/test_my_module.py
import pytest
from core_app.my_module import MyFunction


class TestMyFunction:
    def test_basic_behavior(self):
        result = MyFunction("input")
        assert result == "expected"

    def test_edge_case(self):
        with pytest.raises(ValueError):
            MyFunction(None)
```

### Adding an Integration Test

```python
# tests/integration/application/test_my_flow.py
import pytest


class TestMyFlow:
    @pytest.mark.asyncio
    async def test_full_flow(self, in_memory_db):
        # in_memory_db provides isolated database
        # All network is mocked by strict_network_guard
        result = await some_async_operation()
        assert result.success is True
```

### Adding a Frontend Test

```python
# tests/frontend/test_my_module.py
def test_my_js_function(js_env):
    env = js_env  # QWebEnginePage with bridge bound
    result = env.eval("MyModule.myFunction('arg')")
    assert result == "expected"
```
