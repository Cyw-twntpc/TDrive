"""Windows HKCU startup registry manager and --autostart launch argument helpers."""

import logging
import sys
from pathlib import Path
from typing import Optional, Sequence

from core_app.core.app_info import APP_NAME
from core_app.core.settings_manager import SettingsManager

logger = logging.getLogger(__name__)

AUTOSTART_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
AUTOSTART_ARG = "--autostart"


def is_autostart_launch(argv: Sequence[str]) -> bool:
    """Return True when the process was invoked with the --autostart flag."""
    if not argv or len(argv) < 2:
        return False
    return any(str(arg).strip().lower() == AUTOSTART_ARG for arg in argv[1:])


def build_autostart_command(
    executable_path: Optional[str] = None,
    script_path: Optional[str] = None,
) -> str:
    """Build the command string stored in HKCU Run for starting TDrive silently on login."""
    if getattr(sys, "frozen", False):
        exe = str(Path(executable_path or sys.executable).resolve())
        return f'"{exe}" {AUTOSTART_ARG}'

    python_exe = Path(executable_path or sys.executable).resolve()
    pythonw = python_exe.with_name("pythonw.exe")
    launcher = pythonw if pythonw.is_file() else python_exe
    entry_script = (
        Path(script_path).resolve()
        if script_path
        else (Path(__file__).resolve().parents[3] / "main.py")
    )
    return f'"{launcher}" "{entry_script}" {AUTOSTART_ARG}'


def is_autostart_enabled(app_name: str = APP_NAME) -> bool:
    """Return True if the current-user Windows Run entry for TDrive is present and non-empty."""
    if sys.platform != "win32":
        return False
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART_RUN_KEY, 0, winreg.KEY_READ) as key:
            value, _ = winreg.QueryValueEx(key, app_name)
            return bool(str(value or "").strip())
    except FileNotFoundError:
        return False
    except OSError as exc:
        logger.warning("Failed to query Windows auto-start registry key: %s", exc)
        return False


def set_autostart_enabled(
    enabled: bool,
    app_name: str = APP_NAME,
    executable_path: Optional[str] = None,
    script_path: Optional[str] = None,
) -> bool:
    """Enable or disable the current-user Windows Run startup entry for TDrive."""
    if sys.platform != "win32":
        return False

    try:
        import winreg

        if enabled:
            cmd = build_autostart_command(executable_path=executable_path, script_path=script_path)
            with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, AUTOSTART_RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
                winreg.SetValueEx(key, app_name, 0, winreg.REG_SZ, cmd)
            logger.info("Enabled Windows auto-start entry for %s: %s", app_name, cmd)
            return True

        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART_RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
                winreg.DeleteValue(key, app_name)
            logger.info("Removed Windows auto-start entry for %s.", app_name)
        except FileNotFoundError:
            pass
        return True
    except OSError as exc:
        logger.warning("Failed to update Windows auto-start registry entry: %s", exc)
        return False


def sync_autostart_registry(enabled: bool, app_name: str = APP_NAME) -> bool:
    """Ensure the Windows Run registry entry matches the given enabled flag."""
    return set_autostart_enabled(bool(enabled), app_name=app_name)


def resolve_initial_autostart_setting(settings_manager: SettingsManager) -> bool:
    """Resolve and synchronize the auto-start preference on startup, honoring installer choice on first boot."""
    if settings_manager.has_explicit_key("autoStartOnBoot"):
        enabled = bool(settings_manager.get("autoStartOnBoot", True))
        if getattr(sys, "frozen", False):
            sync_autostart_registry(enabled)
        return enabled

    if getattr(sys, "frozen", False) and sys.platform == "win32":
        # Adopt whether the user kept or unchecked the Inno Setup auto-start task during installation.
        reg_enabled = is_autostart_enabled()
        settings_manager.set("autoStartOnBoot", reg_enabled)
        if reg_enabled:
            sync_autostart_registry(True)
        return reg_enabled

    return bool(settings_manager.get("autoStartOnBoot", True))
