"""Centralized application metadata, GitHub release endpoints, and vendor component definitions."""

import os
import sys
from pathlib import Path
from typing import Dict, Tuple
from urllib.parse import urlparse


def load_app_version() -> str:
    """Resolve the semantic application version from the root/bundled VERSION file."""
    candidates: list[Path] = []
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", "")
        if meipass:
            candidates.append(Path(meipass) / "VERSION")
        candidates.append(Path(sys.executable).resolve().parent / "VERSION")
    else:
        candidates.append(Path(__file__).resolve().parents[2] / "VERSION")

    for path in candidates:
        if path.is_file():
            raw = path.read_text(encoding="utf-8").strip().lstrip("vV")
            if raw:
                return raw
            raise RuntimeError(f"Application VERSION file is empty: {path}")

    searched = ", ".join(str(p) for p in candidates)
    raise RuntimeError(f"Application VERSION file not found (searched: {searched})")


APP_NAME = "TDrive"
APP_VERSION = load_app_version()
APP_PUBLISHER = "TDrive"
APP_DESCRIPTION = "Telegram-Powered Unlimited Cloud Storage"
APP_COPYRIGHT = "Copyright (c) 2025-2026 TDrive"

GITHUB_OWNER = "Cyw-twntpc"
GITHUB_REPO = "TDrive"
RUNTIME_ASSETS_TAG = "runtime-assets"

# Office extensions that require LibreOffice headless conversion before PDF rendering.
OFFICE_DOCUMENT_EXTENSIONS = frozenset({
    ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".odt", ".ods", ".odp"
})

# Pinned runtime component specifications hosted under the dedicated GitHub Release tag.
VENDOR_COMPONENTS: Dict[str, Dict] = {
    "vlc": {
        "id": "vlc",
        "archive_name": "vlc.zip",
        "marker_files": ("libvlc.dll", "libvlccore.dll"),
        "approx_size_bytes": 50873695,
        "sha256": "8cd6d4818fa2a50cffe1dfacaaac2463c415ca9f94a8f03ebfa722b8c769df92",
    },
    "LibreOffice": {
        "id": "LibreOffice",
        "archive_name": "LibreOffice.zip",
        "marker_files": ("App/libreoffice/program/soffice.exe",),
        "approx_size_bytes": 177678889,
        "sha256": "8a1e991f37e28847ac2b80cb022256a531b99fba08be1da9ed2caac74e929817",
    },
    "ffmpeg": {
        "id": "ffmpeg",
        "archive_name": "ffmpeg.zip",
        "marker_files": ("ffmpeg.exe", "ffprobe.exe"),
        "approx_size_bytes": 68788764,
        "sha256": "6d0a9d6c1bcd236d40959d52b1d07a1e452e27b681dde452b8eec0bca06fc671",
    },
}


def get_app_version_tuple(version_str: str = APP_VERSION) -> Tuple[int, int, int, int]:
    """Convert a semantic version string into a 4-part Windows version tuple."""
    clean = str(version_str or "0.0.0").strip().lstrip("vV")
    parts = []
    for seg in clean.split(".")[:4]:
        digits = "".join(ch for ch in seg if ch.isdigit())
        parts.append(int(digits) if digits else 0)
    while len(parts) < 4:
        parts.append(0)
    return tuple(parts[:4])  # type: ignore[return-value]


TRUSTED_DOWNLOAD_HOSTS = frozenset({
    "github.com",
    "api.github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
    "github-releases.githubusercontent.com",
    "raw.githubusercontent.com",
})


def is_trusted_download_url(url: str, *, allow_local: bool = False) -> bool:
    """Validate that a download or checksum URL uses HTTPS on an allowlisted GitHub host."""
    if not isinstance(url, str) or not url.strip():
        return False
    parsed = urlparse(url.strip())
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if allow_local and not getattr(sys, "frozen", False):
        if scheme in ("http", "https") and host in ("127.0.0.1", "localhost"):
            return True
    if scheme != "https":
        return False
    return host in TRUSTED_DOWNLOAD_HOSTS


def get_github_releases_api_url() -> str:
    """Return the GitHub Releases API endpoint, allowing non-frozen test/HTTPS mirror override via env."""
    override = os.environ.get("TDRIVE_UPDATE_API_URL", "").strip()
    if override:
        if not getattr(sys, "frozen", False) or override.lower().startswith("https://"):
            return override
    return f"https://api.github.com/repos/{GITHUB_OWNER}/{GITHUB_REPO}/releases?per_page=15"


def get_github_releases_page_url() -> str:
    """Return the public GitHub Releases web URL."""
    return f"https://github.com/{GITHUB_OWNER}/{GITHUB_REPO}/releases"


def get_vendor_base_url() -> str:
    """Return the base download URL for runtime vendor archives."""
    override = os.environ.get("TDRIVE_VENDOR_BASE_URL", "").strip()
    if override:
        if not getattr(sys, "frozen", False) or override.lower().startswith("https://"):
            return override.rstrip("/")
    return f"https://github.com/{GITHUB_OWNER}/{GITHUB_REPO}/releases/download/{RUNTIME_ASSETS_TAG}"


def get_vendor_release_api_url() -> str:
    """Return the GitHub Releases API endpoint for the runtime-assets tag."""
    return f"https://api.github.com/repos/{GITHUB_OWNER}/{GITHUB_REPO}/releases/tags/{RUNTIME_ASSETS_TAG}"


def get_vendor_download_url(component_name: str) -> str:
    """Resolve the direct archive download URL for a registered vendor component."""
    spec = VENDOR_COMPONENTS.get(component_name)
    archive_name = spec["archive_name"] if spec else f"{component_name}.zip"
    return f"{get_vendor_base_url()}/{archive_name}"
