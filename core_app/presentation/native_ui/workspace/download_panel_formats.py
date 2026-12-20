"""Pure helper utilities for DownloadPanelWidget formatting and strategy inference."""

import re
from typing import Dict
from urllib.parse import urlparse

from core_app.application.ingest.url_router import IngestUrlRouter
from core_app.core.settings_manager import get_localized_text

_HLS_OR_DASH_HINTS = (".m3u8", ".mpd")
_INVALID_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def _sanitize_filename_input(raw: str) -> str:
    """Strip filesystem-invalid characters and clamp custom filenames to 120 chars."""
    cleaned = _INVALID_FILENAME_RE.sub("_", str(raw or "")).strip().strip(".")
    return cleaned[:120]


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


def build_default_format_spec(strategy: str, mode: str) -> Dict[str, object]:
    """Build fallback format specification dict for the requested strategy and track mode."""
    if strategy == "memory_stream":
        return {
            "label": get_localized_text("browser.default_stream", "Default Stream"),
            "format_id": "best",
            "vcodec": "avc1",
            "acodec": "mp4a",
            "track_mode": "av",
            "estimated_bytes": 0,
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
