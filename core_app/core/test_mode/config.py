"""Configuration schema, CLI/env parsing, and sandbox runtime for TDrive Test Mode."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import logging
import os
from pathlib import Path
import shutil
import threading
from typing import Any, ClassVar, Mapping, Optional, Sequence

logger = logging.getLogger(__name__)

_TRUTHY_ENV_VALUES = frozenset({"1", "true", "yes", "on"})
_MAX_WORKER_BOTS = 5
_MIN_PROGRESS_CHUNK_KB = 64
_MAX_PROGRESS_CHUNK_KB = 8192


def _as_bool(value: Any, default: bool) -> bool:
    """Coerce a JSON value to bool while falling back cleanly to default."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in _TRUTHY_ENV_VALUES:
            return True
        if lowered in ("0", "false", "no", "off"):
            return False
    return default


def _as_int(value: Any, default: int, *, minimum: int = 0, maximum: Optional[int] = None) -> int:
    """Coerce a JSON value to an int clamped to [minimum, maximum]."""
    if isinstance(value, bool):
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    if parsed < minimum:
        parsed = minimum
    if maximum is not None and parsed > maximum:
        parsed = maximum
    return parsed


def _as_float(value: Any, default: float, *, minimum: float = 0.0) -> float:
    """Coerce a JSON value to a finite non-negative float."""
    if isinstance(value, bool):
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    if parsed != parsed or parsed in (float("inf"), float("-inf")):
        return default
    return max(minimum, parsed)


def _as_str(value: Any, default: str) -> str:
    """Return a non-empty stripped string or fall back to default."""
    if isinstance(value, str):
        stripped = value.strip()
        if stripped:
            return stripped
    return default


@dataclass(frozen=True)
class TestAccountConfig:
    """Simulated Telegram account identity used when Test Mode bypasses login."""

    api_id: int = 999999
    api_hash: str = "tdrive_test_mode_mock_api_hash_000000"
    user_id: int = 1000001
    first_name: str = "TDrive"
    last_name: str = "Tester"
    username: str = "tdrive_tester"
    phone: str = "886900000000"

    def to_dict(self) -> dict[str, Any]:
        return {
            "api_id": self.api_id,
            "api_hash": self.api_hash,
            "user_id": self.user_id,
            "first_name": self.first_name,
            "last_name": self.last_name,
            "username": self.username,
            "phone": self.phone,
        }

    @classmethod
    def from_dict(cls, raw: Any) -> "TestAccountConfig":
        data = raw if isinstance(raw, dict) else {}
        return cls(
            api_id=_as_int(data.get("api_id"), cls.api_id, minimum=1),
            api_hash=_as_str(data.get("api_hash"), cls.api_hash),
            user_id=_as_int(data.get("user_id"), cls.user_id, minimum=1),
            first_name=_as_str(data.get("first_name"), cls.first_name),
            last_name=str(data.get("last_name", cls.last_name)).strip()
            if isinstance(data.get("last_name"), str)
            else cls.last_name,
            username=_as_str(data.get("username"), cls.username),
            phone=_as_str(data.get("phone"), cls.phone),
        )


@dataclass(frozen=True)
class TestTransferConfig:
    """Simulated transfer throughput, RPC latency, and worker bot pool settings."""

    __test__: ClassVar[bool] = False

    upload_speed_mb_per_sec: float = 0.0
    download_speed_mb_per_sec: float = 0.0
    rpc_latency_ms: int = 10
    progress_chunk_kb: int = 512
    worker_bot_count: int = 3

    def to_dict(self) -> dict[str, Any]:
        return {
            "upload_speed_mb_per_sec": self.upload_speed_mb_per_sec,
            "download_speed_mb_per_sec": self.download_speed_mb_per_sec,
            "rpc_latency_ms": self.rpc_latency_ms,
            "progress_chunk_kb": self.progress_chunk_kb,
            "worker_bot_count": self.worker_bot_count,
        }

    @classmethod
    def from_dict(cls, raw: Any) -> "TestTransferConfig":
        data = raw if isinstance(raw, dict) else {}
        return cls(
            upload_speed_mb_per_sec=_as_float(data.get("upload_speed_mb_per_sec"), cls.upload_speed_mb_per_sec),
            download_speed_mb_per_sec=_as_float(data.get("download_speed_mb_per_sec"), cls.download_speed_mb_per_sec),
            rpc_latency_ms=_as_int(data.get("rpc_latency_ms"), cls.rpc_latency_ms, minimum=0, maximum=60000),
            progress_chunk_kb=_as_int(
                data.get("progress_chunk_kb"),
                cls.progress_chunk_kb,
                minimum=_MIN_PROGRESS_CHUNK_KB,
                maximum=_MAX_PROGRESS_CHUNK_KB,
            ),
            worker_bot_count=_as_int(
                data.get("worker_bot_count"),
                cls.worker_bot_count,
                minimum=0,
                maximum=_MAX_WORKER_BOTS,
            ),
        )


@dataclass(frozen=True)
class TestSeedConfig:
    """Controls which sample datasets are seeded into a brand-new sandbox."""

    seed_drive_samples: bool = True
    seed_telegram_browser_samples: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "seed_drive_samples": self.seed_drive_samples,
            "seed_telegram_browser_samples": self.seed_telegram_browser_samples,
        }

    @classmethod
    def from_dict(cls, raw: Any) -> "TestSeedConfig":
        data = raw if isinstance(raw, dict) else {}
        return cls(
            seed_drive_samples=_as_bool(data.get("seed_drive_samples"), cls.seed_drive_samples),
            seed_telegram_browser_samples=_as_bool(
                data.get("seed_telegram_browser_samples"),
                cls.seed_telegram_browser_samples,
            ),
        )


@dataclass(frozen=True)
class TestNetworkConfig:
    """Controls offline isolation and optional FloodWait fault injection."""

    __test__: ClassVar[bool] = False

    disable_update_checks: bool = True
    disable_ingest_tool_auto_update: bool = True
    simulate_flood_wait_every_n_chunks: int = 0
    simulate_flood_wait_seconds: int = 2

    def to_dict(self) -> dict[str, Any]:
        return {
            "disable_update_checks": self.disable_update_checks,
            "disable_ingest_tool_auto_update": self.disable_ingest_tool_auto_update,
            "simulate_flood_wait_every_n_chunks": self.simulate_flood_wait_every_n_chunks,
            "simulate_flood_wait_seconds": self.simulate_flood_wait_seconds,
        }

    @classmethod
    def from_dict(cls, raw: Any) -> "TestNetworkConfig":
        data = raw if isinstance(raw, dict) else {}
        return cls(
            disable_update_checks=_as_bool(data.get("disable_update_checks"), cls.disable_update_checks),
            disable_ingest_tool_auto_update=_as_bool(
                data.get("disable_ingest_tool_auto_update"),
                cls.disable_ingest_tool_auto_update,
            ),
            simulate_flood_wait_every_n_chunks=_as_int(
                data.get("simulate_flood_wait_every_n_chunks"),
                cls.simulate_flood_wait_every_n_chunks,
                minimum=0,
            ),
            simulate_flood_wait_seconds=_as_int(
                data.get("simulate_flood_wait_seconds"),
                cls.simulate_flood_wait_seconds,
                minimum=1,
                maximum=300,
            ),
        )


@dataclass(frozen=True)
class TestModeConfig:
    """Root configuration persisted in ``test_config.json``."""

    __test__: ClassVar[bool] = False

    version: int = 1
    account: TestAccountConfig = field(default_factory=TestAccountConfig)
    transfer: TestTransferConfig = field(default_factory=TestTransferConfig)
    seed: TestSeedConfig = field(default_factory=TestSeedConfig)
    network: TestNetworkConfig = field(default_factory=TestNetworkConfig)

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "account": self.account.to_dict(),
            "transfer": self.transfer.to_dict(),
            "seed": self.seed.to_dict(),
            "network": self.network.to_dict(),
        }

    @classmethod
    def from_dict(cls, raw: Any) -> "TestModeConfig":
        data = raw if isinstance(raw, dict) else {}
        return cls(
            version=_as_int(data.get("version"), cls.version, minimum=1),
            account=TestAccountConfig.from_dict(data.get("account")),
            transfer=TestTransferConfig.from_dict(data.get("transfer")),
            seed=TestSeedConfig.from_dict(data.get("seed")),
            network=TestNetworkConfig.from_dict(data.get("network")),
        )


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """Write JSON atomically using a temporary file and ``os.replace``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / f".{path.name}.tmp.{os.getpid()}.{threading.get_ident()}"
    try:
        with open(tmp_path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def load_or_create_test_config(config_path: Path) -> TestModeConfig:
    """Load ``test_config.json`` merging missing defaults, or create it with defaults."""
    resolved = Path(config_path).resolve()
    if not resolved.is_file():
        default_cfg = TestModeConfig()
        _atomic_write_json(resolved, default_cfg.to_dict())
        logger.info("Created default Test Mode config at %s", resolved)
        return default_cfg

    try:
        with open(resolved, "r", encoding="utf-8") as handle:
            raw = json.load(handle)
        if not isinstance(raw, dict):
            raise ValueError("Test Mode config root must be a JSON object")
        return TestModeConfig.from_dict(raw)
    except Exception as exc:
        logger.warning("Failed reading Test Mode config %s (%s); using defaults.", resolved, exc)
        return TestModeConfig()


@dataclass(frozen=True)
class TestModeLaunchSpec:
    """Parsed CLI/environment specification for launching Test Mode."""

    enabled: bool
    sandbox_root: Path
    config_path: Path
    reset_data: bool = False


def _extract_flag_value(argv: Sequence[str], flag: str) -> Optional[str]:
    """Extract value from ``--flag VALUE`` or ``--flag=VALUE`` in argv."""
    prefix = f"{flag}="
    for idx, arg in enumerate(argv):
        if arg.startswith(prefix):
            return arg[len(prefix) :].strip()
        if arg == flag and idx + 1 < len(argv):
            return str(argv[idx + 1]).strip()
    return None


def parse_test_mode_args(
    argv: Sequence[str],
    base_app_root: Path | str,
    env: Optional[Mapping[str, str]] = None,
) -> Optional[TestModeLaunchSpec]:
    """Parse Test Mode flags/env vars; returns None when Test Mode is not requested."""
    active_env = env if env is not None else os.environ
    env_enabled = active_env.get("TDRIVE_TEST_MODE", "").strip().lower() in _TRUTHY_ENV_VALUES
    cli_enabled = "--test-mode" in argv
    if not (cli_enabled or env_enabled):
        return None

    base_root = Path(base_app_root).resolve()
    raw_data_dir = _extract_flag_value(argv, "--test-data-dir") or active_env.get("TDRIVE_TEST_DATA_DIR", "").strip()
    if raw_data_dir:
        sandbox_root = Path(raw_data_dir).expanduser().resolve()
    else:
        import sys

        sandbox_root = (base_root / "test_mode") if getattr(sys, "frozen", False) else (base_root / "file" / "test_mode")

    raw_cfg_path = _extract_flag_value(argv, "--test-config") or active_env.get("TDRIVE_TEST_CONFIG", "").strip()
    config_path = Path(raw_cfg_path).expanduser().resolve() if raw_cfg_path else (sandbox_root / "test_config.json")
    reset_data = "--test-reset" in argv

    return TestModeLaunchSpec(
        enabled=True,
        sandbox_root=sandbox_root,
        config_path=config_path,
        reset_data=reset_data,
    )


class TestModeRuntime:
    """Owns isolated sandbox directories, configuration, and the lazy MockTelegramStore."""

    __test__: ClassVar[bool] = False

    def __init__(self, spec: TestModeLaunchSpec):
        self.sandbox_root: Path = Path(spec.sandbox_root).resolve()
        self.config_path: Path = Path(spec.config_path).resolve()
        self.user_data_dir: Path = self.sandbox_root / "file" / "user_data"
        self.logs_dir: Path = self.sandbox_root / "file" / "log"
        self.updates_dir: Path = self.sandbox_root / "updates"
        self.mock_telegram_dir: Path = self.sandbox_root / "mock_telegram"
        self._store: Any = None
        self._lock = threading.RLock()

        if spec.reset_data:
            self.reset_sandbox_data()
        else:
            self.ensure_directories()

        self.config: TestModeConfig = load_or_create_test_config(self.config_path)

    def ensure_directories(self) -> None:
        """Create all isolated sandbox subdirectories if they do not exist."""
        for directory in (
            self.sandbox_root,
            self.user_data_dir,
            self.logs_dir,
            self.updates_dir,
            self.mock_telegram_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)

    def reset_sandbox_data(self) -> None:
        """Delete simulated Telegram and local user_data files while keeping test_config.json."""
        with self._lock:
            self.close()
            for target in (self.mock_telegram_dir, self.sandbox_root / "file", self.updates_dir):
                if target.exists():
                    shutil.rmtree(target, ignore_errors=False)
            self.ensure_directories()
        logger.info("Reset Test Mode sandbox data under %s (config preserved at %s).", self.sandbox_root, self.config_path)

    def get_store(self):
        """Lazily open and return the persistent MockTelegramStore for this sandbox."""
        with self._lock:
            if self._store is None:
                from core_app.infrastructure.telegram.mock_backend.store import MockTelegramStore

                self._store = MockTelegramStore(self.mock_telegram_dir, self.config)
            return self._store

    def create_main_client(self):
        """Instantiate a MockTelegramClient acting as the signed-in primary user."""
        from core_app.infrastructure.telegram.mock_backend.client import MockTelegramClient

        return MockTelegramClient(self.get_store(), self.config, is_bot=False)

    def create_worker_client(self, bot_id: int, username: str, token: str):
        """Instantiate a MockTelegramClient acting as a worker bot in clients_pool."""
        from core_app.infrastructure.telegram.mock_backend.client import MockTelegramClient

        return MockTelegramClient(
            self.get_store(),
            self.config,
            is_bot=True,
            worker_id=bot_id,
            worker_name=username,
            bot_token=token,
        )

    def close(self) -> None:
        """Close the active MockTelegramStore cleanly."""
        with self._lock:
            if self._store is not None:
                try:
                    self._store.close()
                except Exception as exc:
                    logger.warning("Failed closing MockTelegramStore cleanly: %s", exc)
                finally:
                    self._store = None
