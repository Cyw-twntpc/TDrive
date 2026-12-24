"""Versioned yt-dlp + deno runtime manager with atomic active_version.txt switching."""

import asyncio
import json
import logging
import os
import shutil
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
import zipfile

import aiohttp

from core_app.application.ingest.proxy_utils import create_aiohttp_session, is_socks_proxy
from core_app.application.system.resumable_download import (
    compute_file_sha256,
    download_with_resume,
    fetch_text_with_timeout,
    parse_sha256_manifest,
)
from core_app.core import utils
from core_app.core.app_info import APP_VERSION, is_trusted_download_url
from core_app.core.errors import ErrorCode

logger = logging.getLogger(__name__)

DEFAULT_YTDLP_UPDATE_INTERVAL_SEC = 12 * 3600
_YTDLP_LATEST_API_URL = "https://api.github.com/repos/yt-dlp/yt-dlp/releases/latest"
_DENO_LATEST_API_URL = "https://api.github.com/repos/denoland/deno/releases/latest"


def get_ytdlp_release_api_url() -> str:
    """Return GitHub Releases API endpoint for yt-dlp, allowing test/local override via env."""
    override = os.environ.get("TDRIVE_YTDLP_API_URL", "").strip()
    return override or _YTDLP_LATEST_API_URL


def get_deno_release_api_url() -> str:
    """Return GitHub Releases API endpoint for Deno runtime, allowing test/local override via env."""
    override = os.environ.get("TDRIVE_DENO_API_URL", "").strip()
    return override or _DENO_LATEST_API_URL


class YtDlpManager:
    """Manages versioned yt-dlp.exe and full deno.exe deployments outside locked Windows executables."""

    def __init__(
        self,
        vendor_dir: Optional[Path] = None,
        session_factory: Optional[Callable[[], aiohttp.ClientSession]] = None,
    ):
        self._custom_vendor_dir = Path(vendor_dir) if vendor_dir is not None else None
        self._session_factory = session_factory
        self._update_lock = asyncio.Lock()
        self._progress_listeners: List[Callable[[Dict[str, Any]], None]] = []
        self._states: Dict[str, Dict[str, Any]] = {}

    def add_progress_listener(self, callback: Callable[[Dict[str, Any]], None]) -> None:
        """Register a listener notified on yt-dlp and Deno download/verify/extract state changes."""
        if callback not in self._progress_listeners:
            self._progress_listeners.append(callback)

    def remove_progress_listener(self, callback: Callable[[Dict[str, Any]], None]) -> None:
        """Remove a previously registered progress listener if present."""
        try:
            self._progress_listeners.remove(callback)
        except ValueError:
            pass

    def _emit_state(
        self,
        payload: Dict[str, Any],
        extra_cb: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> None:
        comp = str(payload.get("component") or "").strip()
        if comp:
            self._states[comp] = dict(payload)
        if extra_cb is not None:
            try:
                extra_cb(dict(payload))
            except Exception as exc:
                logger.debug("Ingest tool progress extra callback failed: %s", exc)
        for listener in list(self._progress_listeners):
            try:
                listener(dict(payload))
            except Exception as exc:
                logger.debug("Ingest tool progress listener failed: %s", exc)

    def get_component_state(self, comp_name: str) -> Dict[str, Any]:
        """Return live + installed status snapshot for 'yt-dlp' or 'deno'."""
        comp = str(comp_name or "").strip().lower()
        is_ytdlp = comp in ("yt-dlp", "ytdlp")
        key = "yt-dlp" if is_ytdlp else "deno"
        path = (self.get_ytdlp_path() if is_ytdlp else self.get_deno_path()) or ""
        installed = bool(path)
        runtime = self._states.get(key, {})
        runtime_status = str(runtime.get("status") or "")
        is_busy = self._update_lock.locked() and runtime_status in ("downloading", "verifying", "extracting")

        if is_busy:
            status = runtime_status
        elif installed:
            status = "installed"
        elif runtime_status == "error":
            status = "error"
        else:
            status = "missing"

        res: Dict[str, Any] = {
            "id": key,
            "installed": installed,
            "path": path,
            "status": status,
            "progress": float(runtime.get("progress") or 0.0) if is_busy else (100.0 if installed else 0.0),
            "downloaded_bytes": int(runtime.get("downloaded_bytes") or 0) if is_busy else 0,
            "total_bytes": int(runtime.get("total_bytes") or 0) if is_busy else 0,
            "speed_bps": int(runtime.get("speed_bps") or 0) if is_busy else 0,
            "error_code": str(runtime.get("error_code") or "") if not installed else "",
        }
        if is_ytdlp:
            res["version"] = self.get_active_version() or str(runtime.get("version") or "")
        return res

    @property
    def base_dir(self) -> Path:
        root = self._custom_vendor_dir if self._custom_vendor_dir is not None else utils.get_writable_vendor_dir()
        return root / "yt-dlp"

    @property
    def versions_dir(self) -> Path:
        return self.base_dir / "versions"

    @property
    def active_pointer_path(self) -> Path:
        return self.base_dir / "active_version.txt"

    @property
    def update_meta_path(self) -> Path:
        return self.base_dir / "update_meta.json"

    @property
    def deno_exe_path(self) -> Path:
        return self.base_dir / "deno" / "deno.exe"

    def get_active_version(self) -> Optional[str]:
        """Return the currently active yt-dlp version tag recorded in active_version.txt."""
        try:
            if not self.active_pointer_path.is_file():
                return None
            ver = self.active_pointer_path.read_text(encoding="utf-8").strip()
            return ver or None
        except OSError as exc:
            logger.debug("Failed reading active_version.txt: %s", exc)
            return None

    def set_active_version(self, version_tag: str) -> None:
        """Atomically update active_version.txt without touching running binary executables."""
        self.base_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = self.base_dir / f".active_version_{os.getpid()}.tmp"
        tmp_path.write_text(str(version_tag).strip() + "\n", encoding="utf-8")
        os.replace(tmp_path, self.active_pointer_path)

    def get_ytdlp_path(self) -> Optional[str]:
        """Locate the active yt-dlp.exe (or yt-dlp binary) if installed."""
        active_ver = self.get_active_version()
        if active_ver:
            ver_dir = self.versions_dir / active_ver
            for name in ("yt-dlp.exe", "yt-dlp"):
                candidate = ver_dir / name
                if candidate.is_file():
                    return str(candidate)

        if self.versions_dir.is_dir():
            for sub in sorted(self.versions_dir.iterdir(), reverse=True):
                if not sub.is_dir():
                    continue
                for name in ("yt-dlp.exe", "yt-dlp"):
                    candidate = sub / name
                    if candidate.is_file():
                        return str(candidate)
        return None

    def get_deno_path(self) -> Optional[str]:
        """Locate full deno.exe (>= 2.3.0) for YouTube EJS runtime execution."""
        for candidate in (
            self.deno_exe_path,
            self.base_dir / "deno" / "deno",
        ):
            if candidate.is_file():
                return str(candidate)
        return None

    def is_ready(self) -> bool:
        """Return True if an active yt-dlp binary is present."""
        return self.get_ytdlp_path() is not None

    def get_status(self) -> Dict[str, Any]:
        """Return installation status for yt-dlp and deno."""
        ytdlp_path = self.get_ytdlp_path()
        deno_path = self.get_deno_path()
        return {
            "installed": ytdlp_path is not None,
            "active_version": self.get_active_version() or "",
            "ytdlp_path": ytdlp_path or "",
            "deno_installed": deno_path is not None,
            "deno_path": deno_path or "",
        }

    def should_check_for_update(
        self,
        min_interval_sec: float = DEFAULT_YTDLP_UPDATE_INTERVAL_SEC,
        now: Optional[float] = None,
    ) -> bool:
        """Throttle periodic background update checks to once per min_interval_sec (default 12 hours)."""
        current = float(now) if now is not None else time.time()
        try:
            if not self.update_meta_path.is_file():
                return True
            meta = json.loads(self.update_meta_path.read_text(encoding="utf-8"))
            last_check = float(meta.get("last_checked_at") or 0.0)
            return (current - last_check) >= float(min_interval_sec)
        except Exception as exc:
            logger.debug("Reading yt-dlp update_meta.json failed (%s): %s", self.update_meta_path, exc)
            return True

    def record_update_check(self, version_tag: Optional[str] = None, now: Optional[float] = None) -> None:
        """Persist timestamp of the most recent update check."""
        self.base_dir.mkdir(parents=True, exist_ok=True)
        current = float(now) if now is not None else time.time()
        payload: Dict[str, Any] = {"last_checked_at": current}
        if version_tag:
            payload["last_version"] = version_tag
        tmp_path = self.base_dir / f".update_meta_{os.getpid()}.tmp"
        tmp_path.write_text(json.dumps(payload), encoding="utf-8")
        os.replace(tmp_path, self.update_meta_path)

    def cleanup_unused_versions(self) -> int:
        """Remove inactive yt-dlp version directories at startup (skipping locked files gracefully)."""
        if not self.versions_dir.is_dir():
            return 0
        active = self.get_active_version()
        removed = 0
        for entry in list(self.versions_dir.iterdir()):
            if not entry.is_dir():
                continue
            if active and entry.name == active:
                continue
            try:
                shutil.rmtree(entry)
                removed += 1
            except OSError as exc:
                logger.debug("Skipping locked yt-dlp version directory '%s': %s", entry, exc)
        return removed

    def _create_session(self, proxy: str = "") -> aiohttp.ClientSession:
        timeout = aiohttp.ClientTimeout(total=120, connect=20)
        session, _http_proxy = create_aiohttp_session(
            proxy, timeout=timeout, session_factory=self._session_factory
        )
        return session

    @staticmethod
    def _effective_http_proxy(proxy: str = "") -> str:
        raw = str(proxy or "").strip()
        return "" if is_socks_proxy(raw) else raw

    async def _fetch_release_json(
        self,
        session: aiohttp.ClientSession,
        api_url: str,
        proxy: str = "",
    ) -> Optional[Dict[str, Any]]:
        if not is_trusted_download_url(api_url, allow_local=True):
            logger.warning("Untrusted release metadata API URL blocked: %s", api_url)
            return None
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": f"TDrive/{APP_VERSION}",
        }
        raw_text = await fetch_text_with_timeout(
            session,
            api_url,
            headers=headers,
            timeout_seconds=15.0,
            max_bytes=1024 * 1024,
            proxy=self._effective_http_proxy(proxy),
        )
        if not raw_text:
            return None
        try:
            data = json.loads(raw_text)
            return data if isinstance(data, dict) else None
        except ValueError as exc:
            logger.warning("Invalid release JSON from %s: %s", api_url, exc)
            return None

    async def install_or_update_ytdlp(
        self,
        version_tag: str,
        download_url: str,
        sums_url: str,
        binary_filename: str = "yt-dlp.exe",
        proxy: str = "",
        progress_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> Dict[str, Any]:
        """Download yt-dlp binary into versions/<version_tag>/, verify SHA-256, and switch active_version.txt."""
        clean_ver = str(version_tag or "").strip()
        if not clean_ver or "/" in clean_ver or "\\" in clean_ver or ".." in clean_ver:
            return {"success": False, "error_code": ErrorCode.COMPONENT_VERIFY_FAILED}

        if not is_trusted_download_url(download_url, allow_local=True) or not is_trusted_download_url(
            sums_url, allow_local=True
        ):
            logger.warning("Untrusted yt-dlp download or checksum URL blocked.")
            return {"success": False, "error_code": ErrorCode.COMPONENT_DOWNLOAD_FAILED}

        ver_dir = self.versions_dir / clean_ver
        stage_dir = self.versions_dir / f".stage_{clean_ver}_{os.getpid()}"
        stage_dir.mkdir(parents=True, exist_ok=True)
        part_path = stage_dir / f"{binary_filename}.part"
        meta_path = stage_dir / f"{binary_filename}.meta.json"
        final_bin = ver_dir / binary_filename
        headers = {"User-Agent": f"TDrive/{APP_VERSION}"}

        def _on_prog(prog: Dict[str, Any]) -> None:
            self._emit_state(
                {
                    "component": "yt-dlp",
                    "status": "downloading",
                    "progress": float(prog.get("progress", 0.0)),
                    "downloaded_bytes": int(prog.get("downloaded_bytes", 0)),
                    "total_bytes": int(prog.get("total_bytes", 0)),
                    "speed_bps": int(prog.get("speed_bps", 0)),
                    "version": clean_ver,
                },
                progress_callback,
            )

        self._emit_state(
            {
                "component": "yt-dlp",
                "status": "downloading",
                "progress": 0.0,
                "downloaded_bytes": 0,
                "total_bytes": 0,
                "speed_bps": 0,
                "version": clean_ver,
            },
            progress_callback,
        )

        try:
            eff_proxy = self._effective_http_proxy(proxy)
            async with self._create_session(proxy=proxy) as session:
                sums_text = await fetch_text_with_timeout(
                    session,
                    sums_url,
                    headers=headers,
                    proxy=eff_proxy,
                )
                checksums = parse_sha256_manifest(sums_text or "")
                expected_sha = checksums.get(binary_filename) or checksums.get("*")
                if not expected_sha:
                    self._emit_state(
                        {
                            "component": "yt-dlp",
                            "status": "error",
                            "progress": 0.0,
                            "error_code": ErrorCode.COMPONENT_VERIFY_FAILED,
                        },
                        progress_callback,
                    )
                    return {"success": False, "error_code": ErrorCode.COMPONENT_VERIFY_FAILED}

                dl_res = await download_with_resume(
                    session,
                    download_url,
                    part_path,
                    meta_path,
                    headers=headers,
                    on_progress=_on_prog,
                    proxy=eff_proxy,
                )
                if not dl_res.get("success") or not part_path.is_file():
                    self._emit_state(
                        {
                            "component": "yt-dlp",
                            "status": "error",
                            "progress": 0.0,
                            "error_code": ErrorCode.COMPONENT_DOWNLOAD_FAILED,
                        },
                        progress_callback,
                    )
                    return {"success": False, "error_code": ErrorCode.COMPONENT_DOWNLOAD_FAILED}

            total_bytes = int(dl_res.get("total_bytes") or part_path.stat().st_size or 0)
            self._emit_state(
                {
                    "component": "yt-dlp",
                    "status": "verifying",
                    "progress": 100.0,
                    "downloaded_bytes": total_bytes,
                    "total_bytes": total_bytes,
                    "speed_bps": 0,
                    "version": clean_ver,
                },
                progress_callback,
            )
            actual_sha = compute_file_sha256(part_path).lower()
            if actual_sha != expected_sha.lower():
                logger.error("yt-dlp SHA-256 mismatch: expected %s, got %s", expected_sha, actual_sha)
                self._emit_state(
                    {
                        "component": "yt-dlp",
                        "status": "error",
                        "progress": 0.0,
                        "error_code": ErrorCode.COMPONENT_VERIFY_FAILED,
                    },
                    progress_callback,
                )
                return {"success": False, "error_code": ErrorCode.COMPONENT_VERIFY_FAILED}

            ver_dir.mkdir(parents=True, exist_ok=True)
            os.replace(part_path, final_bin)
            self.set_active_version(clean_ver)
            self.record_update_check(clean_ver)
            self._emit_state(
                {
                    "component": "yt-dlp",
                    "status": "installed",
                    "progress": 100.0,
                    "downloaded_bytes": total_bytes,
                    "total_bytes": total_bytes,
                    "speed_bps": 0,
                    "version": clean_ver,
                },
                progress_callback,
            )
            return {
                "success": True,
                "version": clean_ver,
                "path": str(final_bin),
                "sha256": actual_sha,
            }
        except Exception as exc:
            logger.error("Failed installing yt-dlp %s: %s", clean_ver, exc, exc_info=True)
            self._emit_state(
                {
                    "component": "yt-dlp",
                    "status": "error",
                    "progress": 0.0,
                    "error_code": ErrorCode.COMPONENT_DOWNLOAD_FAILED,
                },
                progress_callback,
            )
            return {"success": False, "error_code": ErrorCode.COMPONENT_DOWNLOAD_FAILED}
        finally:
            shutil.rmtree(stage_dir, ignore_errors=True)

    async def ensure_deno(
        self,
        proxy: str = "",
        progress_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> Dict[str, Any]:
        """Ensure Deno runtime binary (>= 2.3.0) exists under vendor/yt-dlp/deno/deno.exe."""
        existing = self.get_deno_path()
        if existing:
            return {"success": True, "path": existing, "already_installed": True}

        stage_dir = self.base_dir / f".stage_deno_{os.getpid()}"
        stage_dir.mkdir(parents=True, exist_ok=True)
        asset_name = "deno-x86_64-pc-windows-msvc.zip"
        part_path = stage_dir / f"{asset_name}.part"
        meta_path = stage_dir / f"{asset_name}.meta.json"
        headers = {"User-Agent": f"TDrive/{APP_VERSION}"}

        def _on_prog(prog: Dict[str, Any]) -> None:
            self._emit_state(
                {
                    "component": "deno",
                    "status": "downloading",
                    "progress": float(prog.get("progress", 0.0)),
                    "downloaded_bytes": int(prog.get("downloaded_bytes", 0)),
                    "total_bytes": int(prog.get("total_bytes", 0)),
                    "speed_bps": int(prog.get("speed_bps", 0)),
                },
                progress_callback,
            )

        self._emit_state(
            {
                "component": "deno",
                "status": "downloading",
                "progress": 0.0,
                "downloaded_bytes": 0,
                "total_bytes": 0,
                "speed_bps": 0,
            },
            progress_callback,
        )

        try:
            eff_proxy = self._effective_http_proxy(proxy)
            async with self._create_session(proxy=proxy) as session:
                rel = await self._fetch_release_json(session, get_deno_release_api_url(), proxy=proxy)
                if not rel:
                    self._emit_state(
                        {
                            "component": "deno",
                            "status": "error",
                            "progress": 0.0,
                            "error_code": ErrorCode.COMPONENT_DOWNLOAD_FAILED,
                        },
                        progress_callback,
                    )
                    return {"success": False, "error_code": ErrorCode.COMPONENT_DOWNLOAD_FAILED}
                assets = {
                    str(a.get("name") or ""): str(a.get("browser_download_url") or "")
                    for a in (rel.get("assets") or [])
                    if isinstance(a, dict)
                }
                zip_url = assets.get(asset_name, "")
                sums_url = assets.get(f"{asset_name}.sha256sum", "")
                if not zip_url or not is_trusted_download_url(zip_url, allow_local=True):
                    self._emit_state(
                        {
                            "component": "deno",
                            "status": "error",
                            "progress": 0.0,
                            "error_code": ErrorCode.COMPONENT_DOWNLOAD_FAILED,
                        },
                        progress_callback,
                    )
                    return {"success": False, "error_code": ErrorCode.COMPONENT_DOWNLOAD_FAILED}

                expected_sha = ""
                if sums_url and is_trusted_download_url(sums_url, allow_local=True):
                    sums_txt = await fetch_text_with_timeout(session, sums_url, headers=headers, proxy=eff_proxy)
                    parsed_sums = parse_sha256_manifest(sums_txt or "")
                    expected_sha = parsed_sums.get(asset_name) or parsed_sums.get("*") or ""

                dl_res = await download_with_resume(
                    session,
                    zip_url,
                    part_path,
                    meta_path,
                    headers=headers,
                    on_progress=_on_prog,
                    proxy=eff_proxy,
                )
                if not dl_res.get("success") or not part_path.is_file():
                    self._emit_state(
                        {
                            "component": "deno",
                            "status": "error",
                            "progress": 0.0,
                            "error_code": ErrorCode.COMPONENT_DOWNLOAD_FAILED,
                        },
                        progress_callback,
                    )
                    return {"success": False, "error_code": ErrorCode.COMPONENT_DOWNLOAD_FAILED}

            total_bytes = int(dl_res.get("total_bytes") or part_path.stat().st_size or 0)
            if expected_sha:
                self._emit_state(
                    {
                        "component": "deno",
                        "status": "verifying",
                        "progress": 100.0,
                        "downloaded_bytes": total_bytes,
                        "total_bytes": total_bytes,
                        "speed_bps": 0,
                    },
                    progress_callback,
                )
                actual_sha = compute_file_sha256(part_path).lower()
                if actual_sha != expected_sha.lower():
                    logger.error("Deno SHA-256 mismatch: expected %s, got %s", expected_sha, actual_sha)
                    self._emit_state(
                        {
                            "component": "deno",
                            "status": "error",
                            "progress": 0.0,
                            "error_code": ErrorCode.COMPONENT_VERIFY_FAILED,
                        },
                        progress_callback,
                    )
                    return {"success": False, "error_code": ErrorCode.COMPONENT_VERIFY_FAILED}

            self._emit_state(
                {
                    "component": "deno",
                    "status": "extracting",
                    "progress": 100.0,
                    "downloaded_bytes": total_bytes,
                    "total_bytes": total_bytes,
                    "speed_bps": 0,
                },
                progress_callback,
            )
            extracted_bin = stage_dir / "deno.exe"
            with zipfile.ZipFile(part_path, "r") as zf:
                member = next(
                    (
                        info
                        for info in zf.infolist()
                        if not info.is_dir()
                        and not Path(info.filename).is_absolute()
                        and ".." not in Path(info.filename).parts
                        and os.path.basename(info.filename).lower() == "deno.exe"
                    ),
                    None,
                )
                if member is None:
                    self._emit_state(
                        {
                            "component": "deno",
                            "status": "error",
                            "progress": 0.0,
                            "error_code": ErrorCode.COMPONENT_VERIFY_FAILED,
                        },
                        progress_callback,
                    )
                    return {"success": False, "error_code": ErrorCode.COMPONENT_VERIFY_FAILED}
                with zf.open(member, "r") as src_f, open(extracted_bin, "wb") as dst_f:
                    shutil.copyfileobj(src_f, dst_f)

            self.deno_exe_path.parent.mkdir(parents=True, exist_ok=True)
            os.replace(extracted_bin, self.deno_exe_path)
            self._emit_state(
                {
                    "component": "deno",
                    "status": "installed",
                    "progress": 100.0,
                    "downloaded_bytes": total_bytes,
                    "total_bytes": total_bytes,
                    "speed_bps": 0,
                },
                progress_callback,
            )
            return {
                "success": True,
                "path": str(self.deno_exe_path),
                "version": str(rel.get("tag_name") or ""),
            }
        except Exception as exc:
            logger.warning("Failed installing Deno runtime: %s", exc)
            self._emit_state(
                {
                    "component": "deno",
                    "status": "error",
                    "progress": 0.0,
                    "error_code": ErrorCode.COMPONENT_DOWNLOAD_FAILED,
                },
                progress_callback,
            )
            return {"success": False, "error_code": ErrorCode.COMPONENT_DOWNLOAD_FAILED}
        finally:
            shutil.rmtree(stage_dir, ignore_errors=True)

    async def update_ytdlp(
        self,
        force: bool = True,
        proxy: str = "",
        progress_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> Dict[str, Any]:
        """Fetch latest yt-dlp GitHub release (+ Deno runtime), verify SHA-256, and update atomically."""
        async with self._update_lock:
            if self.is_ready() and not force and not self.should_check_for_update():
                if not self.get_deno_path():
                    await self.ensure_deno(proxy=proxy, progress_callback=progress_callback)
                return {
                    "success": True,
                    "up_to_date": True,
                    "version": self.get_active_version() or "",
                    "path": self.get_ytdlp_path() or "",
                    "deno_installed": bool(self.get_deno_path()),
                    "deno_path": self.get_deno_path() or "",
                }

            self._emit_state(
                {
                    "component": "yt-dlp",
                    "status": "downloading",
                    "progress": 0.0,
                    "downloaded_bytes": 0,
                    "total_bytes": 0,
                    "speed_bps": 0,
                },
                progress_callback,
            )
            async with self._create_session(proxy=proxy) as session:
                rel = await self._fetch_release_json(session, get_ytdlp_release_api_url(), proxy=proxy)
            if not rel:
                self._emit_state(
                    {
                        "component": "yt-dlp",
                        "status": "error",
                        "progress": 0.0,
                        "error_code": ErrorCode.COMPONENT_DOWNLOAD_FAILED,
                    },
                    progress_callback,
                )
                return {"success": False, "error_code": ErrorCode.COMPONENT_DOWNLOAD_FAILED}

            tag_name = str(rel.get("tag_name") or "").strip()
            assets = {
                str(a.get("name") or ""): str(a.get("browser_download_url") or "")
                for a in (rel.get("assets") or [])
                if isinstance(a, dict)
            }
            exe_url = assets.get("yt-dlp.exe", "")
            sums_url = assets.get("SHA2-256SUMS", "")
            if not tag_name or not exe_url or not sums_url:
                self._emit_state(
                    {
                        "component": "yt-dlp",
                        "status": "error",
                        "progress": 0.0,
                        "error_code": ErrorCode.COMPONENT_DOWNLOAD_FAILED,
                    },
                    progress_callback,
                )
                return {"success": False, "error_code": ErrorCode.COMPONENT_DOWNLOAD_FAILED}

            if self.is_ready() and self.get_active_version() == tag_name:
                self.record_update_check(tag_name)
                self._emit_state(
                    {
                        "component": "yt-dlp",
                        "status": "installed",
                        "progress": 100.0,
                        "version": tag_name,
                    },
                    progress_callback,
                )
                if not self.get_deno_path():
                    await self.ensure_deno(proxy=proxy, progress_callback=progress_callback)
                return {
                    "success": True,
                    "up_to_date": True,
                    "version": tag_name,
                    "path": self.get_ytdlp_path() or "",
                    "deno_installed": bool(self.get_deno_path()),
                    "deno_path": self.get_deno_path() or "",
                }

            install_res = await self.install_or_update_ytdlp(
                tag_name,
                exe_url,
                sums_url,
                binary_filename="yt-dlp.exe",
                proxy=proxy,
                progress_callback=progress_callback,
            )
            if not install_res.get("success"):
                return install_res

            deno_res = await self.ensure_deno(proxy=proxy, progress_callback=progress_callback)
            return {
                "success": True,
                "up_to_date": False,
                "version": tag_name,
                "path": install_res.get("path") or "",
                "sha256": install_res.get("sha256") or "",
                "deno_installed": bool(self.get_deno_path()),
                "deno_path": self.get_deno_path() or "",
                "deno_error": "" if deno_res.get("success") else deno_res.get("error_code", ""),
            }
