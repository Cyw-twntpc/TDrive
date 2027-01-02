"""Pure helper utilities for DownloadPanelWidget formatting and strategy inference."""

import re
from typing import Any, Dict, List
from urllib.parse import urlparse

from core_app.application.ingest.url_router import IngestUrlRouter
from core_app.core.settings_manager import get_localized_text
from core_app.presentation.native_ui.workspace.format_catalog import format_file_size

_MIN_RECOMMEND_SIZE_BYTES = 512 * 1024

_HLS_OR_DASH_HINTS = (".m3u8", ".mpd")
_INVALID_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_LABEL_PREFIX_RE = re.compile(r"^\s*\[(?:DRM|HLS|DASH|iframe)\]\s*", re.IGNORECASE)
_MANIFEST_EXT_RE = re.compile(r"\.(?:m3u8|mpd)$", re.IGNORECASE)
_GENERIC_MEDIA_TITLES = frozenset({
    "master",
    "index",
    "playlist",
    "manifest",
    "video",
    "audio",
    "stream",
    "media",
    "untitled",
    "download",
    "player",
    "embedded player",
})


def _sanitize_filename_input(raw: str) -> str:
    """Strip filesystem-invalid characters and clamp custom filenames to 120 chars."""
    cleaned = _INVALID_FILENAME_RE.sub("_", str(raw or "")).strip().strip(".")
    return cleaned[:120]


def is_meaningful_title(raw: str) -> bool:
    """Return True when raw is a usable non-generic media/page title (not a URL or manifest stem)."""
    clean = str(raw or "").strip()
    if not clean:
        return False
    lower = clean.lower()
    if lower.startswith(("http://", "https://")):
        return False
    stripped = _MANIFEST_EXT_RE.sub("", _LABEL_PREFIX_RE.sub("", clean)).strip()
    if not stripped:
        return False
    return stripped.lower() not in _GENERIC_MEDIA_TITLES


def resolve_default_filename(page_title: str, fallback_label: str = "") -> str:
    """Prefer the sanitized webpage title as default filename, falling back to a cleaned candidate label."""
    if is_meaningful_title(page_title):
        return _sanitize_filename_input(page_title)
    cleaned_fallback = _MANIFEST_EXT_RE.sub("", _LABEL_PREFIX_RE.sub("", str(fallback_label or ""))).strip()
    return _sanitize_filename_input(cleaned_fallback or page_title)


def format_display_url(url: str) -> str:
    """Truncate long URLs and insert zero-width break hints for narrow panels."""
    clean = str(url or "").strip()
    if not clean:
        return ""
    truncated = f"{clean[:157]}..." if len(clean) > 160 else clean
    for sep in ("/", "?", "&", "=", "_", "-"):
        truncated = truncated.replace(sep, f"{sep}\u200b")
    return truncated


def format_mse_bytes(size: int) -> str:
    """Format captured MSE byte count into a compact B/KB/MB label."""
    val = max(0, int(size or 0))
    if val >= 1024 ** 2:
        return f"{val / (1024 ** 2):.1f} MB"
    if val >= 1024:
        return f"{val / 1024:.0f} KB"
    return f"{val} B"


def infer_strategy(url: str, explicit: str = "") -> str:
    """Infer default ingest strategy for a URL when not explicitly supplied."""
    clean_explicit = str(explicit or "").strip()
    if clean_explicit:
        return clean_explicit
    lower = str(url or "").lower()
    path = urlparse(lower).path or ""
    if any(hint in path or hint in lower for hint in _HLS_OR_DASH_HINTS):
        return "sniffed_hls"
    if IngestUrlRouter.classify(url).get("is_direct_file"):
        return "memory_stream"
    return "ytdlp_mux"


def format_strategy_badge(strategy: str) -> str:
    """Map strategy identifiers to localized badge strings."""
    mapping = {
        "ytdlp_mux": get_localized_text("browser.strategy_ytdlp", "yt-dlp Media"),
        "memory_stream": get_localized_text("browser.strategy_stream", "Direct Stream"),
        "sniffed_hls": get_localized_text("browser.strategy_hls", "HLS / DASH Stream"),
        "batch": get_localized_text("browser.strategy_batch", "Batch Queue"),
    }
    return mapping.get(strategy, strategy)


def track_option_labels() -> Dict[str, str]:
    """Return localized default track selection option labels."""
    return {
        "best_av": get_localized_text("browser.best_video_audio", "Best Video + Audio (Auto)"),
        "best_audio": get_localized_text("browser.best_audio_only", "Best Audio Only"),
        "best_video": get_localized_text("browser.best_video_only", "Best Video Only (Muted)"),
    }


def rank_and_recommend_candidates(candidates: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Sort detected media candidates so the largest non-DRM main stream is promoted and marked recommended."""
    items = [dict(c) for c in (candidates or []) if isinstance(c, dict)]

    def _sort_key(item: Dict[str, Any]):
        is_drm = bool(item.get("is_drm"))
        if is_drm:
            return (0, 0, 0)
        size = max(0, int(item.get("size_bytes") or item.get("estimated_bytes") or 0))
        is_page = bool(item.get("is_page"))
        strat = str(item.get("strategy") or "").lower()
        label_low = str(item.get("label") or "").lower()
        is_iframe = strat == "iframe" or label_low.startswith("[iframe]")

        if size >= _MIN_RECOMMEND_SIZE_BYTES:
            bucket = 4
        elif is_page:
            bucket = 3
        elif strat == "sniffed_hls" and size <= 0:
            bucket = 2
        elif strat == "memory_stream" and size <= 0:
            bucket = 1
        elif is_iframe:
            bucket = 0
        else:
            bucket = 0
        return (1, bucket, size)

    ranked = sorted(items, key=_sort_key, reverse=True)
    recommended_assigned = False
    for entry in ranked:
        if not recommended_assigned and not entry.get("is_drm"):
            entry["recommended"] = True
            recommended_assigned = True
        else:
            entry["recommended"] = False
    return ranked


def build_default_format_spec(
    strategy: str,
    mode: str,
    estimated_bytes: int = 0,
    is_estimated: bool = False,
) -> Dict[str, object]:
    """Build fallback format specification dict for the requested strategy and track mode."""
    est = max(0, int(estimated_bytes or 0))
    if strategy == "memory_stream":
        base_lbl = get_localized_text("browser.default_stream", "Default Stream")
        sz = format_file_size(est, estimated=is_estimated) if est > 0 else ""
        return {
            "label": f"{base_lbl} · {sz}" if sz else base_lbl,
            "format_id": "best",
            "vcodec": "avc1",
            "acodec": "mp4a",
            "track_mode": "av",
            "estimated_bytes": est,
            "is_size_estimated": bool(is_estimated),
        }
    labels = track_option_labels()
    if mode == "audio":
        return {
            "label": labels["best_audio"],
            "format_id": "bestaudio[ext=m4a]/bestaudio/best",
            "vcodec": "none",
            "acodec": "mp4a",
            "track_mode": "audio",
            "estimated_bytes": 0,
        }
    if mode == "video":
        return {
            "label": labels["best_video"],
            "format_id": "bestvideo/best",
            "vcodec": "avc1",
            "acodec": "none",
            "track_mode": "video",
            "estimated_bytes": 0,
        }
    if strategy in ("ytdlp_mux", "sniffed_hls", "batch", ""):
        return {
            "label": labels["best_av"],
            "format_id": "bestvideo+bestaudio/best",
            "vcodec": "avc1",
            "acodec": "mp4a",
            "track_mode": "av",
            "estimated_bytes": 0,
        }
    return {
        "label": get_localized_text("browser.default_stream", "Default Stream"),
        "format_id": "best",
        "vcodec": "avc1",
        "acodec": "mp4a",
        "track_mode": "av",
        "estimated_bytes": 0,
    }
