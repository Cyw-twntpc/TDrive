"""Ephemeral per-task Netscape cookies.txt and yt-dlp config-file lifecycle manager."""

import logging
import os
import secrets
import stat
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from core_app.core import utils

logger = logging.getLogger(__name__)


def _default_cookie_staging_dir() -> Path:
    return utils.get_user_data_dir() / "ingest_temp" / ".cookies"


def format_netscape_cookies(cookies: Iterable[Dict[str, Any]]) -> str:
    """Serialize cookie dictionaries into standard Netscape HTTP Cookie File format."""
    lines: List[str] = [
        "# Netscape HTTP Cookie File",
        "# Ephemeral TDrive ingest cookie jar; deleted immediately after task completion.",
    ]
    for item in cookies or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        value = str(item.get("value") or "")
        domain = str(item.get("domain") or "").strip()
        if not name or not domain:
            continue
        # Sanitize control characters / newlines so cookie records cannot inject extra lines.
        name = name.replace("\r", "").replace("\n", "").replace("\t", " ")
        value = value.replace("\r", "").replace("\n", "").replace("\t", " ")
        domain = domain.replace("\r", "").replace("\n", "").replace("\t", " ")
        include_subdomains = "TRUE" if domain.startswith(".") else "FALSE"
        path = str(item.get("path") or "/").replace("\r", "").replace("\n", "")
        secure = "TRUE" if bool(item.get("secure", False)) else "FALSE"
        try:
            expiry = int(float(item.get("expiry") or 0))
        except (TypeError, ValueError):
            expiry = 0
        if bool(item.get("http_only", False)) and not domain.startswith("#HttpOnly_"):
            domain_field = f"#HttpOnly_{domain}"
        else:
            domain_field = domain
        lines.append(f"{domain_field}\t{include_subdomains}\t{path}\t{secure}\t{expiry}\t{name}\t{value}")
    return "\n".join(lines) + "\n"


def _restrict_file_acl(path: Path) -> None:
    """Best-effort restriction of file permissions to the current user."""
    try:
        os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
    except OSError:
        pass


def _secure_delete_file(path: Path) -> bool:
    """Zero-overwrite file contents and unlink path safely."""
    try:
        if not path.exists():
            return False
        try:
            os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            pass
        size = path.stat().st_size
        if size > 0:
            with open(path, "r+b") as fh:
                fh.seek(0)
                remaining = size
                zero_block = b"\x00" * min(65536, size)
                while remaining > 0:
                    chunk = zero_block[:min(len(zero_block), remaining)]
                    fh.write(chunk)
                    remaining -= len(chunk)
                fh.flush()
                try:
                    os.fsync(fh.fileno())
                except OSError:
                    pass
        path.unlink()
        return True
    except OSError as exc:
        logger.debug("Failed secure-deleting ephemeral file %s: %s", path, exc)
        return False


def sweep_stale_cookie_files(base_dir: Optional[Path] = None) -> int:
    """Zero-overwrite and remove any orphaned ephemeral cookie or config files from prior crashes."""
    target_dir = Path(base_dir) if base_dir is not None else _default_cookie_staging_dir()
    if not target_dir.is_dir():
        return 0
    removed = 0
    for entry in list(target_dir.iterdir()):
        if entry.is_file() and (entry.name.startswith("cookies_") or entry.name.startswith("ytdlp_cfg_")):
            if _secure_delete_file(entry):
                removed += 1
    return removed


class EphemeralCookieFile:
    """Context manager writing an ACL-restricted cookie jar and yt-dlp config file, wiped on exit."""

    def __init__(
        self,
        cookies: Iterable[Dict[str, Any]],
        staging_dir: Optional[Path] = None,
    ):
        self._cookies = list(cookies or [])
        self._staging_dir = Path(staging_dir) if staging_dir is not None else _default_cookie_staging_dir()
        self.cookie_path: Optional[Path] = None
        self.config_path: Optional[Path] = None

    def __enter__(self) -> "EphemeralCookieFile":
        if not self._cookies:
            return self
        self._staging_dir.mkdir(parents=True, exist_ok=True)
        token = secrets.token_hex(12)
        self.cookie_path = self._staging_dir / f"cookies_{token}.txt"
        self.config_path = self._staging_dir / f"ytdlp_cfg_{token}.conf"

        payload = format_netscape_cookies(self._cookies)
        self.cookie_path.write_text(payload, encoding="utf-8")
        _restrict_file_acl(self.cookie_path)

        # Reference cookie jar via config file rather than exposing paths on process CLI arguments.
        escaped = str(self.cookie_path).replace("\\", "\\\\").replace('"', '\\"')
        self.config_path.write_text(f'--cookies "{escaped}"\n', encoding="utf-8")
        _restrict_file_acl(self.config_path)
        return self

    def cleanup(self) -> None:
        """Zero-overwrite and unlink ephemeral cookie and config files."""
        if self.config_path is not None:
            _secure_delete_file(self.config_path)
            self.config_path = None
        if self.cookie_path is not None:
            _secure_delete_file(self.cookie_path)
            self.cookie_path = None

    def __exit__(self, exc_type, exc, tb) -> None:
        self.cleanup()
