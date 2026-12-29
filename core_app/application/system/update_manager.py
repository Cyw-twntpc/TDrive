"""User-controlled GitHub Releases version checker, installer downloader, and launcher."""

import asyncio
import ctypes
import logging
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

import aiohttp

from core_app.application.system.resumable_download import (
    clear_partial_download,
    compute_file_sha256,
    download_with_resume,
    parse_github_asset_sha256,
)
from core_app.core.app_info import (
    APP_VERSION,
    RUNTIME_ASSETS_TAG,
    get_github_releases_api_url,
    get_github_releases_page_url,
    is_trusted_download_url,
)
from core_app.core.errors import ErrorCode
from core_app.core.settings_manager import SettingsManager
from core_app.core.utils import get_app_data_dir

logger = logging.getLogger(__name__)

_SEMVER_RE = re.compile(r"^[vV]?(\d+)\.(\d+)\.(\d+)$")


def parse_semver(version_str: Optional[str]) -> Optional[Tuple[int, int, int]]:
    """Parse a strict semantic version (vX.Y.Z or X.Y.Z), returning None for non-release tags."""
    if not isinstance(version_str, str):
        return None
    match = _SEMVER_RE.match(version_str.strip())
    if not match:
        return None
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


_DELTA_ASSET_RE = re.compile(r"^TDrive-Update-(\d+\.\d+\.\d+)-to-(\d+\.\d+\.\d+)\.exe$", re.IGNORECASE)


def parse_delta_update_asset(name: str) -> Optional[Tuple[str, str]]:
    """Parse (from_version, to_version) from a delta updater filename, or return None."""
    match = _DELTA_ASSET_RE.match(str(name or "").strip())
    if not match:
        return None
    return match.group(1), match.group(2)


def _select_installer_assets(assets: list) -> Optional[dict]:
    """Pick the primary Windows full setup .exe asset (never a delta update package)."""
    exe_assets = []
    for asset in assets or []:
        if not isinstance(asset, dict):
            continue
        name = str(asset.get("name") or "")
        if not name.lower().endswith(".exe"):
            continue
        if parse_delta_update_asset(name) is not None:
            continue
        exe_assets.append(asset)

    for asset in exe_assets:
        if "setup" in str(asset.get("name") or "").lower():
            return asset
    return exe_assets[0] if exe_assets else None


def _select_best_update_asset(
    assets: list,
    current_version: str,
    target_version: str,
) -> Tuple[Optional[dict], Optional[dict], str]:
    """Select an adjacent-version verified delta asset when eligible, else fall back to full installer."""
    full_asset = _select_installer_assets(assets)
    clean_current = str(current_version or "").strip().lstrip("vV")
    clean_target = str(target_version or "").strip().lstrip("vV")
    curr_tuple = parse_semver(clean_current)
    target_tuple = parse_semver(clean_target)

    if curr_tuple is not None and target_tuple is not None and curr_tuple < target_tuple:
        for asset in assets or []:
            if not isinstance(asset, dict):
                continue
            parsed_delta = parse_delta_update_asset(str(asset.get("name") or ""))
            if parsed_delta is None:
                continue
            from_ver, to_ver = parsed_delta
            if from_ver != clean_current or to_ver != clean_target:
                continue
            dl_url = str(asset.get("browser_download_url") or "").strip()
            sha256 = parse_github_asset_sha256(asset)
            if dl_url and sha256:
                return asset, full_asset, "delta"

    return full_asset, full_asset, "full"


class UpdateManager:
    """Checks GitHub Releases for newer versions and downloads/launches installers only on user consent."""

    def __init__(
        self,
        current_version: str = APP_VERSION,
        updates_dir: Optional[Path] = None,
        settings_manager: Optional[SettingsManager] = None,
        session_factory: Optional[Callable[[], aiohttp.ClientSession]] = None,
    ):
        self.current_version = str(current_version or APP_VERSION).lstrip("vV")
        self._custom_updates_dir = Path(updates_dir) if updates_dir is not None else None
        self._settings_manager = settings_manager
        self._session_factory = session_factory
        self._last_check_result: Optional[Dict[str, Any]] = None
        self._download_lock = asyncio.Lock()
        self._active_download_task: Optional[asyncio.Task] = None
        self._downloaded_installer_path: Optional[Path] = None
        self._expected_installer_sha256: str = ""
        self._last_api_url: str = ""
        self._last_etag: str = ""
        self._rate_limit_until: float = 0.0

    @property
    def updates_dir(self) -> Path:
        """Writable directory where user-approved update installers are staged."""
        if self._custom_updates_dir is not None:
            return self._custom_updates_dir
        return get_app_data_dir() / "updates"

    def _get_settings(self) -> SettingsManager:
        if self._settings_manager is None:
            self._settings_manager = SettingsManager()
        return self._settings_manager

    def _build_session(self) -> aiohttp.ClientSession:
        if self._session_factory is not None:
            return self._session_factory()
        return aiohttp.ClientSession(
            headers={
                "Accept": "application/vnd.github+json",
                "User-Agent": f"TDrive/{self.current_version}",
            }
        )

    async def check_for_updates(self, force: bool = False) -> Dict[str, Any]:
        """Query GitHub Releases API to detect if a newer stable release is available (no auto-download)."""
        from core_app.core.test_mode import get_active_test_mode

        active_test = get_active_test_mode()
        if active_test is not None and active_test.config.network.disable_update_checks:
            result = {
                "success": True,
                "current_version": self.current_version,
                "latest_version": self.current_version,
                "update_available": False,
                "is_skipped": False,
                "release_name": "",
                "release_notes": "",
                "published_at": "",
                "release_url": get_github_releases_page_url(),
                "asset_name": "",
                "asset_size": 0,
                "asset_sha256": "",
                "download_url": "",
                "update_package_type": "full",
                "full_installer_name": "",
                "full_installer_size": 0,
                "full_installer_sha256": "",
                "full_installer_url": "",
                "is_frozen": bool(getattr(sys, "frozen", False)),
                "downloaded_installer_path": "",
            }
            self._last_check_result = result
            return result

        api_url = get_github_releases_api_url()
        current_tuple = parse_semver(self.current_version) or (0, 0, 0)

        allow_local_override = bool(os.environ.get("TDRIVE_UPDATE_API_URL", "").strip())
        if not is_trusted_download_url(api_url, allow_local=allow_local_override):
            logger.error("Rejected untrusted update API URL: %s", api_url)
            return {
                "success": False,
                "error_code": ErrorCode.UPDATE_CHECK_FAILED,
                "error_message": "Untrusted update API URL rejected.",
                "current_version": self.current_version,
            }

        if not force and time.monotonic() < self._rate_limit_until:
            return {
                "success": False,
                "error_code": ErrorCode.UPDATE_CHECK_FAILED,
                "error_message": "Rate limit backoff active.",
                "current_version": self.current_version,
            }

        req_headers: Dict[str, str] = {}
        can_use_etag = (
            not force
            and api_url == self._last_api_url
            and bool(self._last_etag)
            and self._last_check_result is not None
        )
        if can_use_etag:
            req_headers["If-None-Match"] = self._last_etag

        response_etag = ""
        try:
            async with self._build_session() as session:
                timeout = aiohttp.ClientTimeout(total=15)
                get_kwargs: Dict[str, Any] = {"timeout": timeout, "allow_redirects": True}
                if req_headers:
                    get_kwargs["headers"] = req_headers
                async with session.get(api_url, **get_kwargs) as resp:
                    headers = getattr(resp, "headers", None) or {}
                    if resp.status == 304 and can_use_etag and self._last_check_result is not None:
                        cached = dict(self._last_check_result)
                        skipped_version = str(self._get_settings().get("skippedUpdateVersion", "") or "").lstrip("vV")
                        cached["is_skipped"] = bool(
                            cached.get("update_available") and skipped_version == cached.get("latest_version")
                        )
                        self._last_check_result = cached
                        return dict(cached)
                    if resp.status != 200:
                        if resp.status in (403, 429):
                            retry_after_raw = str(headers.get("Retry-After") or headers.get("retry-after") or "").strip()
                            reset_raw = str(
                                headers.get("X-RateLimit-Reset") or headers.get("x-ratelimit-reset") or ""
                            ).strip()
                            remaining_raw = str(
                                headers.get("X-RateLimit-Remaining") or headers.get("x-ratelimit-remaining") or ""
                            ).strip()
                            backoff_sec = 0.0
                            if retry_after_raw.isdigit():
                                backoff_sec = float(int(retry_after_raw))
                            elif (resp.status == 429 or remaining_raw == "0") and reset_raw.isdigit():
                                backoff_sec = max(0.0, float(int(reset_raw)) - time.time())
                            if backoff_sec > 0:
                                self._rate_limit_until = time.monotonic() + min(backoff_sec, 6 * 3600.0)
                        logger.warning("Update check HTTP %s from %s", resp.status, api_url)
                        return {
                            "success": False,
                            "error_code": ErrorCode.UPDATE_CHECK_FAILED,
                            "error_message": f"HTTP {resp.status}",
                            "current_version": self.current_version,
                        }
                    response_etag = str(headers.get("ETag") or headers.get("etag") or "").strip()
                    releases = await resp.json()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Failed to check for updates: %s", exc)
            return {
                "success": False,
                "error_code": ErrorCode.UPDATE_CHECK_FAILED,
                "error_message": str(exc),
                "current_version": self.current_version,
            }
        self._last_api_url = api_url
        self._last_etag = response_etag
        self._rate_limit_until = 0.0

        if isinstance(releases, dict):
            releases = [releases]
        if not isinstance(releases, list):
            releases = []

        best_tuple: Optional[Tuple[int, int, int]] = None
        best_release: Optional[Dict[str, Any]] = None

        for rel in releases:
            if not isinstance(rel, dict):
                continue
            if rel.get("draft") or rel.get("prerelease"):
                continue
            tag_name = str(rel.get("tag_name") or "").strip()
            if not tag_name or tag_name == RUNTIME_ASSETS_TAG:
                continue
            parsed = parse_semver(tag_name)
            if parsed is None:
                continue
            if best_tuple is None or parsed > best_tuple:
                best_tuple = parsed
                best_release = rel

        if best_release is None or best_tuple is None:
            result = {
                "success": True,
                "current_version": self.current_version,
                "latest_version": self.current_version,
                "update_available": False,
                "is_skipped": False,
                "release_name": "",
                "release_notes": "",
                "published_at": "",
                "release_url": get_github_releases_page_url(),
                "asset_name": "",
                "asset_size": 0,
                "asset_sha256": "",
                "download_url": "",
                "update_package_type": "full",
                "full_installer_name": "",
                "full_installer_size": 0,
                "full_installer_sha256": "",
                "full_installer_url": "",
                "is_frozen": bool(getattr(sys, "frozen", False)),
                "downloaded_installer_path": "",
            }
            self._last_check_result = result
            return result

        latest_version = f"{best_tuple[0]}.{best_tuple[1]}.{best_tuple[2]}"
        update_available = best_tuple > current_tuple
        skipped_version = str(self._get_settings().get("skippedUpdateVersion", "") or "").lstrip("vV")
        is_skipped = bool(update_available and not force and skipped_version == latest_version)

        exe_asset, full_asset, package_type = _select_best_update_asset(
            best_release.get("assets") or [],
            self.current_version,
            latest_version,
        )
        asset_name = str(exe_asset.get("name") or "") if exe_asset else ""
        asset_size = int(exe_asset.get("size") or 0) if exe_asset else 0
        asset_sha256 = parse_github_asset_sha256(exe_asset)
        download_url = str(exe_asset.get("browser_download_url") or "") if exe_asset else ""
        full_installer_name = str(full_asset.get("name") or "") if full_asset else ""
        full_installer_size = int(full_asset.get("size") or 0) if full_asset else 0
        full_installer_sha256 = parse_github_asset_sha256(full_asset)
        full_installer_url = str(full_asset.get("browser_download_url") or "") if full_asset else ""

        existing_ready_path = ""
        if asset_name:
            candidate = self.updates_dir / os.path.basename(asset_name)
            if candidate.is_file() and (asset_size <= 0 or candidate.stat().st_size == asset_size):
                if asset_sha256:
                    actual_sha = await asyncio.to_thread(compute_file_sha256, candidate)
                    if actual_sha == asset_sha256.lower():
                        existing_ready_path = str(candidate)
                        self._downloaded_installer_path = candidate
                        self._expected_installer_sha256 = asset_sha256.lower()
                    else:
                        logger.warning("Cached installer %s failed SHA-256 check; removing stale file.", candidate)
                        try:
                            candidate.unlink(missing_ok=True)
                        except OSError as exc:
                            logger.warning("Could not delete corrupted cached installer %s: %s", candidate, exc)
                else:
                    logger.warning("Cached installer %s lacks expected SHA-256 checksum; failing closed.", candidate)

        result = {
            "success": True,
            "current_version": self.current_version,
            "latest_version": latest_version,
            "update_available": update_available,
            "is_skipped": is_skipped,
            "release_name": str(best_release.get("name") or f"v{latest_version}"),
            "release_notes": str(best_release.get("body") or ""),
            "published_at": str(best_release.get("published_at") or ""),
            "release_url": str(best_release.get("html_url") or get_github_releases_page_url()),
            "asset_name": asset_name,
            "asset_size": asset_size,
            "asset_sha256": asset_sha256,
            "download_url": download_url,
            "update_package_type": package_type,
            "full_installer_name": full_installer_name,
            "full_installer_size": full_installer_size,
            "full_installer_sha256": full_installer_sha256,
            "full_installer_url": full_installer_url,
            "is_frozen": bool(getattr(sys, "frozen", False)),
            "downloaded_installer_path": existing_ready_path,
        }
        self._last_check_result = result
        return result

    def skip_version(self, version: str) -> Dict[str, Any]:
        """Persist a version string so non-forced background checks suppress its toast/badge."""
        clean = str(version or "").strip().lstrip("vV")
        self._get_settings().set("skippedUpdateVersion", clean)
        if self._last_check_result and self._last_check_result.get("latest_version") == clean:
            self._last_check_result["is_skipped"] = True
        return {"success": True, "skipped_version": clean}

    async def download_update(
        self,
        download_url: str = "",
        asset_name: str = "",
        expected_sha256: str = "",
        progress_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> Dict[str, Any]:
        """Download the installer executable after explicit user confirmation."""
        cached = self._last_check_result or {}
        url = str(download_url or cached.get("download_url") or "").strip()
        raw_name = str(asset_name or cached.get("asset_name") or "").strip()
        direct_sha256 = str(expected_sha256 or cached.get("asset_sha256") or "").strip().lower()
        expected_size = int(cached.get("asset_size") or 0)

        if not url or not raw_name:
            return {
                "success": False,
                "error_code": ErrorCode.UPDATE_DOWNLOAD_FAILED,
                "error_message": "No downloadable installer asset found for this release.",
            }

        safe_name = os.path.basename(raw_name)
        if not safe_name.lower().endswith(".exe"):
            return {
                "success": False,
                "error_code": ErrorCode.INVALID_OPERATION,
                "error_message": "Installer asset must be a .exe file.",
            }

        if self._active_download_task is not None and not self._active_download_task.done():
            return await self._active_download_task

        async with self._download_lock:
            task = asyncio.create_task(
                self._run_download(
                    url=url,
                    safe_name=safe_name,
                    direct_sha256=direct_sha256,
                    expected_size=expected_size,
                    progress_callback=progress_callback,
                )
            )
            self._active_download_task = task
            try:
                return await task
            finally:
                if self._active_download_task is task:
                    self._active_download_task = None

    async def _run_download(
        self,
        *,
        url: str,
        safe_name: str,
        direct_sha256: str,
        expected_size: int,
        progress_callback: Optional[Callable[[Dict[str, Any]], None]],
    ) -> Dict[str, Any]:
        self.updates_dir.mkdir(parents=True, exist_ok=True)
        final_path = self.updates_dir / safe_name
        part_path = self.updates_dir / f"{safe_name}.part"
        meta_path = self.updates_dir / f"{safe_name}.meta.json"

        def _emit(payload: Dict[str, Any]) -> None:
            if progress_callback is not None:
                try:
                    progress_callback(dict(payload))
                except Exception as exc:
                    logger.debug("Update progress callback error: %s", exc)

        allow_local_override = bool(os.environ.get("TDRIVE_UPDATE_API_URL", "").strip())
        if not is_trusted_download_url(url, allow_local=allow_local_override):
            logger.error("Rejected untrusted update download URL: %s", url)
            return {
                "success": False,
                "error_code": ErrorCode.UPDATE_DOWNLOAD_FAILED,
                "error_message": "Untrusted installer download URL rejected.",
            }

        try:
            async with self._build_session() as session:
                # GitHub's native asset.digest is the sole SHA-256 source for installers.
                expected_sha256 = direct_sha256

                if not expected_sha256:
                    logger.error("Aborting update download for %s: no expected SHA-256 checksum available (fail-closed).", safe_name)
                    clear_partial_download(part_path, meta_path)
                    _emit({
                        "status": "error",
                        "progress": 0.0,
                        "downloaded_bytes": 0,
                        "total_bytes": expected_size,
                        "speed_bps": 0,
                        "error_code": ErrorCode.UPDATE_VERIFY_FAILED,
                        "error_message": "Missing expected SHA-256 checksum for installer",
                    })
                    return {
                        "success": False,
                        "error_code": ErrorCode.UPDATE_VERIFY_FAILED,
                        "error_message": "Missing expected SHA-256 checksum for installer",
                    }

                def _on_prog(prog: Dict[str, Any]) -> None:
                    _emit({
                        "status": "downloading",
                        "progress": prog.get("progress", 0.0),
                        "downloaded_bytes": prog.get("downloaded_bytes", 0),
                        "total_bytes": prog.get("total_bytes") or expected_size,
                        "speed_bps": prog.get("speed_bps", 0),
                        "resumed": bool(prog.get("resumed")),
                    })

                dl_res = await download_with_resume(
                    session,
                    url,
                    part_path,
                    meta_path,
                    on_progress=_on_prog,
                )

                if not dl_res.get("success"):
                    part_bytes = part_path.stat().st_size if part_path.is_file() else 0
                    err_msg = dl_res.get("error") or "Update download failed"
                    _emit({
                        "status": "error",
                        "progress": 0.0,
                        "downloaded_bytes": part_bytes,
                        "total_bytes": expected_size,
                        "speed_bps": 0,
                        "resumable": part_bytes > 0,
                        "error_code": ErrorCode.UPDATE_DOWNLOAD_FAILED,
                        "error_message": err_msg,
                    })
                    return {
                        "success": False,
                        "error_code": ErrorCode.UPDATE_DOWNLOAD_FAILED,
                        "error_message": err_msg,
                        "resumable": part_bytes > 0,
                    }

                total_bytes = int(dl_res.get("total_bytes") or expected_size)
                if expected_sha256:
                    _emit({
                        "status": "verifying",
                        "progress": 100.0,
                        "downloaded_bytes": total_bytes,
                        "total_bytes": total_bytes,
                        "speed_bps": 0,
                    })
                    actual_sha256 = await asyncio.to_thread(compute_file_sha256, part_path)
                    if actual_sha256 != expected_sha256.lower():
                        logger.error(
                            "Installer SHA-256 mismatch for %s: expected %s, got %s",
                            safe_name, expected_sha256, actual_sha256,
                        )
                        clear_partial_download(part_path, meta_path)
                        _emit({
                            "status": "error",
                            "progress": 0.0,
                            "downloaded_bytes": 0,
                            "total_bytes": total_bytes,
                            "speed_bps": 0,
                            "error_code": ErrorCode.UPDATE_VERIFY_FAILED,
                            "error_message": "Installer SHA-256 verification failed",
                        })
                        return {
                            "success": False,
                            "error_code": ErrorCode.UPDATE_VERIFY_FAILED,
                            "error_message": "Installer SHA-256 verification failed",
                        }

            os.replace(part_path, final_path)
            clear_partial_download(part_path, meta_path)
            self._downloaded_installer_path = final_path
            self._expected_installer_sha256 = expected_sha256.lower()
            if self._last_check_result is not None:
                self._last_check_result["downloaded_installer_path"] = str(final_path)

            _emit({
                "status": "ready",
                "progress": 100.0,
                "downloaded_bytes": total_bytes,
                "total_bytes": total_bytes,
                "speed_bps": 0,
                "installer_path": str(final_path),
            })
            return {"success": True, "installer_path": str(final_path)}

        except asyncio.CancelledError:
            part_bytes = part_path.stat().st_size if part_path.is_file() else 0
            _emit({
                "status": "cancelled",
                "progress": 0.0,
                "downloaded_bytes": part_bytes,
                "total_bytes": expected_size,
                "speed_bps": 0,
                "resumable": part_bytes > 0,
                "error_code": ErrorCode.CANCELLED,
            })
            return {
                "success": False,
                "error_code": ErrorCode.CANCELLED,
                "resumable": part_bytes > 0,
            }

    def cancel_download(self) -> bool:
        """Cancel an in-flight update installer download while preserving partial progress."""
        if self._active_download_task is not None and not self._active_download_task.done():
            self._active_download_task.cancel()
            return True
        return False

    def validate_installer(self, installer_path: Optional[str] = None) -> Dict[str, Any]:
        """Verify that the target installer resides inside updates_dir, is an .exe, and matches expected SHA-256."""
        raw_path = str(installer_path or self._downloaded_installer_path or "").strip()
        if not raw_path:
            return {
                "success": False,
                "error_code": ErrorCode.UPDATE_LAUNCH_FAILED,
                "error_message": "Installer path is missing.",
            }

        target = Path(raw_path).resolve()
        updates_root = self.updates_dir.resolve()
        if target != updates_root and updates_root not in target.parents:
            return {
                "success": False,
                "error_code": ErrorCode.INVALID_OPERATION,
                "error_message": "Refusing to execute installer outside the updates directory.",
            }
        if not target.is_file() or target.suffix.lower() != ".exe":
            return {
                "success": False,
                "error_code": ErrorCode.UPDATE_LAUNCH_FAILED,
                "error_message": "Downloaded installer executable not found.",
            }

        expected_sha = str(self._expected_installer_sha256 or "").strip().lower()
        if not expected_sha and self._last_check_result:
            if os.path.basename(str(self._last_check_result.get("asset_name") or "")) == target.name:
                expected_sha = str(self._last_check_result.get("asset_sha256") or "").strip().lower()
        if not expected_sha:
            return {
                "success": False,
                "error_code": ErrorCode.UPDATE_VERIFY_FAILED,
                "error_message": "Missing verified SHA-256 checksum for installer.",
            }

        actual_sha = compute_file_sha256(target)
        if actual_sha != expected_sha:
            logger.error("Installer integrity verification failed before launch (%s != %s).", actual_sha, expected_sha)
            return {
                "success": False,
                "error_code": ErrorCode.UPDATE_VERIFY_FAILED,
                "error_message": "Installer SHA-256 verification failed.",
            }

        return {"success": True, "installer_path": str(target)}

    def _execute_installer(self, target: Path) -> Dict[str, Any]:
        """Execute a validated Inno Setup installer on Windows with silent upgrade flags."""
        args = "/SILENT /CLOSEAPPLICATIONS /SP- /SUPPRESSMSGBOXES /SKIPVENDORDOWNLOAD /LAUNCHAFTER"
        if sys.platform != "win32":
            return {
                "success": False,
                "error_code": ErrorCode.UPDATE_LAUNCH_FAILED,
                "error_message": "Installer execution is only supported on Windows.",
            }

        try:
            shell32 = ctypes.windll.shell32
            shell32.ShellExecuteW.argtypes = [
                ctypes.c_void_p,
                ctypes.c_wchar_p,
                ctypes.c_wchar_p,
                ctypes.c_wchar_p,
                ctypes.c_wchar_p,
                ctypes.c_int,
            ]
            shell32.ShellExecuteW.restype = ctypes.c_void_p
            raw_ret = shell32.ShellExecuteW(None, "open", str(target), args, str(target.parent), 1)
            ret = int(raw_ret or 0)
            if ret <= 32:
                cancelled = ret in (5, 1223)
                logger.warning("ShellExecuteW failed launching installer %s with code %d", target, ret)
                return {
                    "success": False,
                    "error_code": ErrorCode.UPDATE_LAUNCH_FAILED,
                    "cancelled_by_user": cancelled,
                    "shell_code": ret,
                }
            logger.info("Launched update installer: %s", target)
            return {"success": True, "installer_path": str(target)}
        except Exception as exc:
            logger.error("Failed to launch installer %s: %s", target, exc, exc_info=True)
            return {
                "success": False,
                "error_code": ErrorCode.UPDATE_LAUNCH_FAILED,
                "error_message": str(exc),
            }

    def launch_prepared_installer(self, installer_path: Optional[str] = None) -> Dict[str, Any]:
        """Launch an installer already SHA-256 verified by prepare_update_install without re-hashing."""
        raw_path = str(installer_path or self._downloaded_installer_path or "").strip()
        if not raw_path:
            return {
                "success": False,
                "error_code": ErrorCode.UPDATE_LAUNCH_FAILED,
                "error_message": "Installer path is missing.",
            }
        target = Path(raw_path).resolve()
        updates_root = self.updates_dir.resolve()
        if target != updates_root and updates_root not in target.parents:
            return {
                "success": False,
                "error_code": ErrorCode.INVALID_OPERATION,
                "error_message": "Refusing to execute installer outside the updates directory.",
            }
        if not target.is_file() or target.suffix.lower() != ".exe":
            return {
                "success": False,
                "error_code": ErrorCode.UPDATE_LAUNCH_FAILED,
                "error_message": "Downloaded installer executable not found.",
            }
        return self._execute_installer(target)

    def launch_installer(self, installer_path: Optional[str] = None) -> Dict[str, Any]:
        """Launch the verified downloaded Inno Setup installer to upgrade and restart TDrive."""
        validation = self.validate_installer(installer_path)
        if not validation.get("success"):
            return validation
        return self._execute_installer(Path(validation["installer_path"]))
