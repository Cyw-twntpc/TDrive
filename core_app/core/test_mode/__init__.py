"""Process-wide Test Mode activation state and public helpers."""

from __future__ import annotations

from typing import Optional

from core_app.core.test_mode.config import (
    TestAccountConfig,
    TestModeConfig,
    TestModeLaunchSpec,
    TestModeRuntime,
    TestNetworkConfig,
    TestSeedConfig,
    TestTransferConfig,
    load_or_create_test_config,
    parse_test_mode_args,
)

_ACTIVE_RUNTIME: Optional[TestModeRuntime] = None


def is_test_mode_enabled() -> bool:
    """Return True when a TestModeRuntime is currently active in this process."""
    return _ACTIVE_RUNTIME is not None


def get_active_test_mode() -> Optional[TestModeRuntime]:
    """Return the active TestModeRuntime, or None in normal production mode."""
    return _ACTIVE_RUNTIME


def activate_test_mode(runtime: TestModeRuntime) -> TestModeRuntime:
    """Activate the provided TestModeRuntime globally for this process."""
    global _ACTIVE_RUNTIME
    _ACTIVE_RUNTIME = runtime
    return runtime


def deactivate_test_mode() -> None:
    """Clear the active TestModeRuntime (used during shutdown and test teardown)."""
    global _ACTIVE_RUNTIME
    _ACTIVE_RUNTIME = None


__all__ = [
    "TestAccountConfig",
    "TestModeConfig",
    "TestModeLaunchSpec",
    "TestModeRuntime",
    "TestNetworkConfig",
    "TestSeedConfig",
    "TestTransferConfig",
    "activate_test_mode",
    "deactivate_test_mode",
    "get_active_test_mode",
    "is_test_mode_enabled",
    "load_or_create_test_config",
    "parse_test_mode_args",
]
