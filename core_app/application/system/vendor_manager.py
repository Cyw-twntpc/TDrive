"""Runtime vendor component manager with resumable SHA-256 downloads and atomic extraction."""

import asyncio
import logging
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import aiohttp

from core_app.application.system.resumable_download import (
    clear_partial_download,
    compute_file_sha256,
    download_with_resume,
    fetch_github_release_asset_digests,
)
from core_app.core.app_info import (
    APP_VERSION,
    VENDOR_COMPONENTS,
    get_vendor_download_url,
    get_vendor_release_api_url,
    is_trusted_download_url,
)
from core_app.core.errors import ErrorCode
from core_app.core.utils import (
    extract_zip_safely,
    find_installed_vendor_dir,
    get_vendor_search_dirs,
    get_writable_vendor_dir,
    invalidate_vendor_cache,
    is_vendor_dir_valid,
)

logger = logging.getLogger(__name__)


class VendorComponentManager:
    """Manages optional heavy runtime engines (VLC, LibreOffice) stored outside the install dir."""

    def __init__(
        self,
        vendor_dir: Optional[Path] = None,
        search_dirs: Optional[List[Path]] = None,
        session_factory: Optional[Callable[[], aiohttp.ClientSession]] = None,
    ):
        self._custom_vendor_dir = Path(vendor_dir) if vendor_dir is not None else None
        self._custom_search_dirs = [Path(d) for d in search_dirs] if search_dirs is not None else None
        self._session_factory = session_factory
        self._locks: Dict[str, asyncio.Lock] = {}
        self._active_tasks: Dict[str, asyncio.Task] = {}
        self._progress_listeners: List[Callable[[Dict[str, Any]], None]] = []
        self._states: Dict[str, Dict[str, Any]] = {}
        self._github_asset_digests: Optional[Dict[str, str]] = None

    @property
    def vendor_dir(self) -> Path:
        """Writable base directory where downloaded runtime components are extracted."""
        return self._custom_vendor_dir if self._custom_vendor_dir is not None else get_writable_vendor_dir()

    @property
    def downloads_dir(self) -> Path:
        """Staging directory for .part archives and resume metadata."""
        return self.vendor_dir / ".downloads"

    def _get_search_dirs(self) -> List[Path]:
        if self._custom_search_dirs is not None:
            return self._custom_search_dirs
        if self._custom_vendor_dir is not None:
            return [self._custom_vendor_dir]
        return get_vendor_search_dirs()

    def _get_lock(self, name: str) -> asyncio.Lock:
        lock = self._locks.get(name)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[name] = lock
        return lock

    def _get_part_path(self, name: str) -> Path:
        return self.downloads_dir / f"{name}.zip.part"

    def _get_meta_path(self, name: str) -> Path:
        return self.downloads_dir / f"{name}.zip.meta.json"

    def add_progress_listener(self, callback: Callable[[Dict[str, Any]], None]) -> None:
        """Register a listener notified on every component download/extract state transition."""
        if callback not in self._progress_listeners:
            self._progress_listeners.append(callback)

    def remove_progress_listener(self, callback: Callable[[Dict[str, Any]], None]) -> None:
        """Remove a previously registered progress listener if present."""
        try:
            self._progress_listeners.remove(callback)
        except ValueError:
            pass

    def _emit_state(self, payload: Dict[str, Any], extra_cb: Optional[Callable[[Dict[str, Any]], None]] = None) -> None:
        comp = payload.get("component")
        if comp:
            self._states[comp] = dict(payload)
        if extra_cb is not None:
            try:
                extra_cb(dict(payload))
            except Exception as exc:
                logger.debug("Component extra progress callback error: %s", exc)
        for listener in list(self._progress_listeners):
            try:
                listener(dict(payload))
            except Exception as exc:
                logger.debug("Component progress listener error: %s", exc)

    def get_component_path(self, name: str) -> Optional[str]:
        """Return the installed directory path when valid, or None if missing/incomplete."""
        if name not in VENDOR_COMPONENTS:
            return None
        return find_installed_vendor_dir(name, search_dirs=self._get_search_dirs())

    def is_installed(self, name: str) -> bool:
        """Return True if the specified vendor component exists and passes marker validation."""
        return self.get_component_path(name) is not None

    def get_component_status(self, name: str) -> Dict[str, Any]:
        """Return current installation, partial-resume, and active download state for a component."""
        spec = VENDOR_COMPONENTS.get(name, {})
        installed_path = self.get_component_path(name)
        installed = installed_path is not None
        part_path = self._get_part_path(name)
        partial_bytes = part_path.stat().st_size if part_path.is_file() else 0

        active_task = self._active_tasks.get(name)
        is_active = active_task is not None and not active_task.done()
        runtime = self._states.get(name, {})

        if is_active:
            status = runtime.get("status", "downloading")
        elif installed:
            status = "installed"
        elif runtime.get("status") in ("error", "cancelled"):
            status = runtime["status"]
        else:
            status = "missing"

        approx_size = int(spec.get("approx_size_bytes") or 0)
        total_bytes = int(runtime.get("total_bytes") or approx_size)
        downloaded_bytes = int(runtime.get("downloaded_bytes") or partial_bytes)
        progress = float(runtime.get("progress") or 0.0)
        if not is_active and installed:
            progress = 100.0
        elif not is_active and partial_bytes > 0 and total_bytes > 0:
            progress = min(99.9, round(partial_bytes / total_bytes * 100.0, 2))

        return {
            "id": name,
            "installed": installed,
            "status": status,
            "path": installed_path or "",
            "approx_size_bytes": approx_size,
            "partial_bytes": partial_bytes,
            "resumable": partial_bytes > 0 and not installed,
            "downloaded_bytes": downloaded_bytes,
            "total_bytes": total_bytes,
            "progress": progress,
            "speed_bps": int(runtime.get("speed_bps") or 0) if is_active else 0,
            "error_code": runtime.get("error_code", "") if not installed else "",
            "error_message": runtime.get("error_message", "") if not installed else "",
        }

    def get_all_statuses(self) -> Dict[str, Dict[str, Any]]:
        """Return status dictionaries keyed by component id for all registered vendor engines."""
        return {name: self.get_component_status(name) for name in VENDOR_COMPONENTS}

    async def _resolve_expected_sha256(self, session: aiohttp.ClientSession, name: str) -> str:
        """Resolve expected SHA-256 from build-pinned digest first, falling back to GitHub release asset.digest."""
        spec = VENDOR_COMPONENTS.get(name, {})
        pinned = str(spec.get("sha256") or "").strip().lower()
        if pinned:
            return pinned

        if self._github_asset_digests is None:
            api_url = get_vendor_release_api_url()
            if not is_trusted_download_url(api_url):
                logger.error("Rejected untrusted vendor release API URL: %s", api_url)
                return ""
            digests = await fetch_github_release_asset_digests(
                session,
                api_url,
                headers={
                    "Accept": "application/vnd.github+json",
                    "User-Agent": f"TDrive/{APP_VERSION}",
                },
                timeout_seconds=10.0,
            )
            if digests:
                self._github_asset_digests = digests

        archive_name = spec.get("archive_name", f"{name}.zip")
        if self._github_asset_digests and archive_name in self._github_asset_digests:
            return self._github_asset_digests[archive_name]
        return ""

    def _build_session(self) -> aiohttp.ClientSession:
        if self._session_factory is not None:
            return self._session_factory()
        return aiohttp.ClientSession(headers={"User-Agent": f"TDrive/{APP_VERSION}"})

    async def ensure_component(
        self,
        name: str,
        *,
        reinstall: bool = False,
        progress_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> Dict[str, Any]:
        """Download (with Range resume), SHA-256 verify, and atomically extract a vendor component."""
        if name not in VENDOR_COMPONENTS:
            return {
                "success": False,
                "component": name,
                "error_code": ErrorCode.INVALID_OPERATION,
                "error_message": f"Unknown component: {name}",
            }

        if not reinstall:
            existing_path = self.get_component_path(name)
            if existing_path:
                payload = {
                    "component": name,
                    "status": "installed",
                    "progress": 100.0,
                    "downloaded_bytes": VENDOR_COMPONENTS[name]["approx_size_bytes"],
                    "total_bytes": VENDOR_COMPONENTS[name]["approx_size_bytes"],
                    "speed_bps": 0,
                    "resumed": False,
                    "resumable": False,
                }
                self._emit_state(payload, progress_callback)
                return {"success": True, "component": name, "path": existing_path}

        # Single-flight lock joins concurrent callers onto the same active download task
        active = self._active_tasks.get(name)
        if active is not None and not active.done():
            if progress_callback is not None:
                self.add_progress_listener(progress_callback)
            try:
                return await active
            finally:
                if progress_callback is not None:
                    self.remove_progress_listener(progress_callback)

        lock = self._get_lock(name)
        async with lock:
            if not reinstall:
                existing_path = self.get_component_path(name)
                if existing_path:
                    return {"success": True, "component": name, "path": existing_path}

            coro = self._run_download_and_install(name, reinstall=reinstall, progress_callback=progress_callback)
            task = asyncio.create_task(coro)
            self._active_tasks[name] = task
            try:
                return await task
            finally:
                if self._active_tasks.get(name) is task:
                    self._active_tasks.pop(name, None)

    async def _run_download_and_install(
        self,
        name: str,
        *,
        reinstall: bool,
        progress_callback: Optional[Callable[[Dict[str, Any]], None]],
    ) -> Dict[str, Any]:
        spec = VENDOR_COMPONENTS[name]
        approx_size = int(spec.get("approx_size_bytes") or 0)
        part_path = self._get_part_path(name)
        meta_path = self._get_meta_path(name)
        target_dir = self.vendor_dir / name
        url = get_vendor_download_url(name)
        part_bytes = part_path.stat().st_size if part_path.is_file() else 0
        init_pct = min(99.9, round(part_bytes / approx_size * 100.0, 2)) if (part_bytes > 0 and approx_size > 0) else 0.0
        self._emit_state(
            {
                "component": name,
                "status": "downloading",
                "progress": init_pct,
                "downloaded_bytes": part_bytes,
                "total_bytes": approx_size,
                "speed_bps": 0,
                "resumed": False,
                "resumable": part_bytes > 0,
            },
            progress_callback,
        )

        try:
            async with self._build_session() as session:
                expected_sha256 = await self._resolve_expected_sha256(session, name)
                if not expected_sha256:
                    logger.error("Aborting component %s download: missing expected SHA-256 checksum (fail-closed).", name)
                    clear_partial_download(part_path, meta_path)
                    err_msg = "Missing expected SHA-256 checksum for component"
                    self._emit_state(
                        {
                            "component": name,
                            "status": "error",
                            "progress": 0.0,
                            "downloaded_bytes": 0,
                            "total_bytes": approx_size,
                            "speed_bps": 0,
                            "resumable": False,
                            "error_code": ErrorCode.COMPONENT_VERIFY_FAILED,
                            "error_message": err_msg,
                        },
                        progress_callback,
                    )
                    return {
                        "success": False,
                        "component": name,
                        "error_code": ErrorCode.COMPONENT_VERIFY_FAILED,
                        "error_message": err_msg,
                        "resumable": False,
                    }

                def _on_dl_progress(prog: Dict[str, Any]) -> None:
                    self._emit_state(
                        {
                            "component": name,
                            "status": "downloading",
                            "progress": prog.get("progress", 0.0),
                            "downloaded_bytes": prog.get("downloaded_bytes", 0),
                            "total_bytes": prog.get("total_bytes") or approx_size,
                            "speed_bps": prog.get("speed_bps", 0),
                            "resumed": bool(prog.get("resumed")),
                            "resumable": True,
                        },
                        progress_callback,
                    )

                dl_res = await download_with_resume(
                    session,
                    url,
                    part_path,
                    meta_path,
                    on_progress=_on_dl_progress,
                )

                if not dl_res.get("success"):
                    part_bytes = part_path.stat().st_size if part_path.is_file() else 0
                    err_msg = dl_res.get("error") or "Component download failed"
                    self._emit_state(
                        {
                            "component": name,
                            "status": "error",
                            "progress": min(99.9, round(part_bytes / approx_size * 100.0, 2)) if approx_size > 0 else 0.0,
                            "downloaded_bytes": part_bytes,
                            "total_bytes": approx_size,
                            "speed_bps": 0,
                            "resumable": part_bytes > 0,
                            "error_code": ErrorCode.COMPONENT_DOWNLOAD_FAILED,
                            "error_message": err_msg,
                        },
                        progress_callback,
                    )
                    return {
                        "success": False,
                        "component": name,
                        "error_code": ErrorCode.COMPONENT_DOWNLOAD_FAILED,
                        "error_message": err_msg,
                        "resumable": part_bytes > 0,
                        "downloaded_bytes": part_bytes,
                    }

                total_bytes = int(dl_res.get("total_bytes") or approx_size)
                if expected_sha256:
                    self._emit_state(
                        {
                            "component": name,
                            "status": "verifying",
                            "progress": 100.0,
                            "downloaded_bytes": total_bytes,
                            "total_bytes": total_bytes,
                            "speed_bps": 0,
                            "resumed": bool(dl_res.get("resumed")),
                            "resumable": True,
                        },
                        progress_callback,
                    )
                    actual_sha256 = await asyncio.to_thread(compute_file_sha256, part_path)
                    if actual_sha256 != expected_sha256.lower():
                        logger.error(
                            "SHA-256 mismatch for %s: expected %s, got %s. Discarding corrupt archive.",
                            name, expected_sha256, actual_sha256,
                        )
                        clear_partial_download(part_path, meta_path)
                        err_msg = "SHA-256 verification failed"
                        self._emit_state(
                            {
                                "component": name,
                                "status": "error",
                                "progress": 0.0,
                                "downloaded_bytes": 0,
                                "total_bytes": total_bytes,
                                "speed_bps": 0,
                                "resumable": False,
                                "error_code": ErrorCode.COMPONENT_VERIFY_FAILED,
                                "error_message": err_msg,
                            },
                            progress_callback,
                        )
                        return {
                            "success": False,
                            "component": name,
                            "error_code": ErrorCode.COMPONENT_VERIFY_FAILED,
                            "error_message": err_msg,
                            "resumable": False,
                        }

            # Extraction phase
            self._emit_state(
                {
                    "component": name,
                    "status": "extracting",
                    "progress": 100.0,
                    "downloaded_bytes": total_bytes,
                    "total_bytes": total_bytes,
                    "speed_bps": 0,
                    "resumable": False,
                },
                progress_callback,
            )

            try:
                await asyncio.to_thread(extract_zip_safely, part_path, target_dir, name)
            except PermissionError as exc:
                logger.warning("Component %s extraction blocked by locked files: %s", name, exc)
                err_msg = "Component files are currently in use. Please restart TDrive and try reinstalling again."
                self._emit_state(
                    {
                        "component": name,
                        "status": "error",
                        "progress": 0.0,
                        "downloaded_bytes": part_path.stat().st_size if part_path.is_file() else 0,
                        "total_bytes": total_bytes,
                        "speed_bps": 0,
                        "resumable": part_path.is_file(),
                        "error_code": ErrorCode.COMPONENT_EXTRACT_FAILED,
                        "error_message": err_msg,
                    },
                    progress_callback,
                )
                return {
                    "success": False,
                    "component": name,
                    "error_code": ErrorCode.COMPONENT_EXTRACT_FAILED,
                    "error_message": err_msg,
                    "resumable": part_path.is_file(),
                }
            except Exception as exc:
                logger.error("Failed to extract component %s: %s", name, exc, exc_info=True)
                self._emit_state(
                    {
                        "component": name,
                        "status": "error",
                        "progress": 0.0,
                        "downloaded_bytes": part_path.stat().st_size if part_path.is_file() else 0,
                        "total_bytes": total_bytes,
                        "speed_bps": 0,
                        "resumable": part_path.is_file(),
                        "error_code": ErrorCode.COMPONENT_EXTRACT_FAILED,
                        "error_message": str(exc),
                    },
                    progress_callback,
                )
                return {
                    "success": False,
                    "component": name,
                    "error_code": ErrorCode.COMPONENT_EXTRACT_FAILED,
                    "error_message": str(exc),
                    "resumable": part_path.is_file(),
                }

            clear_partial_download(part_path, meta_path)
            invalidate_vendor_cache(name)

            if not is_vendor_dir_valid(name, target_dir):
                return {
                    "success": False,
                    "component": name,
                    "error_code": ErrorCode.COMPONENT_EXTRACT_FAILED,
                    "error_message": "Component markers missing after extraction",
                }

            self._emit_state(
                {
                    "component": name,
                    "status": "installed",
                    "progress": 100.0,
                    "downloaded_bytes": total_bytes,
                    "total_bytes": total_bytes,
                    "speed_bps": 0,
                    "resumable": False,
                    "path": str(target_dir),
                },
                progress_callback,
            )
            logger.info("Component '%s' installed cleanly at %s", name, target_dir)
            return {"success": True, "component": name, "path": str(target_dir)}

        except asyncio.CancelledError:
            # Preserve .part and .meta.json so the user can resume seamlessly later
            part_bytes = part_path.stat().st_size if part_path.is_file() else 0
            self._emit_state(
                {
                    "component": name,
                    "status": "cancelled",
                    "progress": min(99.9, round(part_bytes / approx_size * 100.0, 2)) if approx_size > 0 else 0.0,
                    "downloaded_bytes": part_bytes,
                    "total_bytes": approx_size,
                    "speed_bps": 0,
                    "resumable": part_bytes > 0,
                    "error_code": ErrorCode.CANCELLED,
                },
                progress_callback,
            )
            logger.info("Download cancelled for component '%s' (preserved %d partial bytes)", name, part_bytes)
            return {
                "success": False,
                "component": name,
                "error_code": ErrorCode.CANCELLED,
                "resumable": part_bytes > 0,
                "downloaded_bytes": part_bytes,
            }

    def cancel_download(self, name: str) -> bool:
        """Cancel an in-flight component download while preserving partial progress for resume."""
        task = self._active_tasks.get(name)
        if task is not None and not task.done():
            task.cancel()
            return True
        return False

    def cancel_all(self) -> None:
        """Cancel all active component downloads (e.g. during application shutdown)."""
        for task in list(self._active_tasks.values()):
            if not task.done():
                task.cancel()
