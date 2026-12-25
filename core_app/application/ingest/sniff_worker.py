"""Strategy 3 non-blocking stream sniffing worker and DRM manifest detector."""

import asyncio
import logging
import re
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlparse, urlsplit, urlunsplit

import aiohttp

from core_app.application.ingest.proxy_utils import create_aiohttp_session, http_proxy_kwargs

logger = logging.getLogger(__name__)

_CANDIDATE_MEDIA_RE = re.compile(
    r"\.(?:m3u8|mpd|mp4|webm|m4a|mp3)(?:$|[?#])",
    re.IGNORECASE,
)
_IGNORE_SEGMENT_RE = re.compile(
    r"\.(?:ts|m4s|m4f|cmfv|cmfa|vtt|srt|png|jpg|jpeg|gif|webp|css|js|woff2?)(?:$|[?#])",
    re.IGNORECASE,
)
_DRM_HLS_KEY_RE = re.compile(r"#EXT-X-KEY:[^\r\n]*METHOD\s*=\s*SAMPLE-AES", re.IGNORECASE)
_DRM_HLS_SESSION_KEY_RE = re.compile(r"#EXT-X-SESSION-KEY:", re.IGNORECASE)
_DRM_DASH_PROTECTION_RE = re.compile(r"<ContentProtection\b", re.IGNORECASE)

MAX_MANIFEST_INSPECT_BYTES = 64 * 1024


def _sanitize_url_for_log(url: str) -> str:
    """Strip credentials, query parameters, and fragments before emitting URLs to logs."""
    try:
        parsed = urlsplit(str(url or ""))
        if not parsed.scheme or not parsed.netloc:
            return "<redacted-url>"
        hostname = parsed.hostname
        if not hostname:
            return "<redacted-url>"
        host_display = f"[{hostname}]" if ":" in hostname else hostname
        port = parsed.port
        safe_netloc = f"{host_display}:{port}" if port is not None else host_display
        sanitized = urlunsplit((parsed.scheme, safe_netloc, parsed.path, "", ""))
        return sanitized or "<redacted-url>"
    except ValueError:
        return "<redacted-url>"


class SniffWorker:
    """Inspects intercepted browser media candidates asynchronously and flags DRM-protected streams."""

    def __init__(
        self,
        proxy_getter: Optional[Callable[[], str]] = None,
        session_factory: Optional[Callable[[], aiohttp.ClientSession]] = None,
    ):
        self._proxy_getter = proxy_getter
        self._session_factory = session_factory
        self._tab_candidates: Dict[str, List[Dict[str, Any]]] = {}
        self._tab_drm_status: Dict[str, str] = {}
        self._queue: asyncio.Queue = asyncio.Queue(maxsize=256)
        self._worker_task: Optional[asyncio.Task] = None

    @staticmethod
    def is_candidate_url(url: str) -> bool:
        """Fast pre-filter executed inside QWebEngineUrlRequestInterceptor without blocking Chromium."""
        raw = str(url or "").strip()
        if not raw:
            return False
        parsed = urlparse(raw)
        if parsed.scheme.lower() not in ("http", "https"):
            return False
        path = parsed.path or ""
        if _IGNORE_SEGMENT_RE.search(path):
            return False
        return bool(_CANDIDATE_MEDIA_RE.search(raw))

    @staticmethod
    def detect_manifest_drm(manifest_text: str) -> Tuple[bool, str]:
        """Detect Widevine/PlayReady/FairPlay EME DRM markers in HLS or DASH manifests without bypassing."""
        if not manifest_text:
            return False, ""
        if _DRM_HLS_KEY_RE.search(manifest_text):
            return True, "HLS SAMPLE-AES encryption detected (DRM-protected)"
        if _DRM_HLS_SESSION_KEY_RE.search(manifest_text):
            return True, "HLS session key DRM detected"
        if _DRM_DASH_PROTECTION_RE.search(manifest_text):
            return True, "DASH ContentProtection DRM detected"
        return False, ""

    def _create_session(self, proxy: str = "") -> aiohttp.ClientSession:
        timeout = aiohttp.ClientTimeout(total=15, connect=8)
        session, _http_proxy = create_aiohttp_session(
            proxy, timeout=timeout, session_factory=self._session_factory
        )
        return session

    @classmethod
    def _classify_candidate_response(
        cls,
        url: str,
        content_type: str,
        content_length: int,
        text_head: str,
        req_headers: Dict[str, str],
    ) -> Dict[str, Any]:
        """Classify an inspected HTTP response as HLS, DASH, direct media, or non-media."""
        is_hls = ".m3u8" in url.lower() or "mpegurl" in content_type or text_head.lstrip().startswith("#EXTM3U")
        is_dash = ".mpd" in url.lower() or "dash+xml" in content_type or "<MPD" in text_head[:512]
        if is_hls or is_dash:
            is_drm, drm_reason = cls.detect_manifest_drm(text_head)
            return {
                "valid": True,
                "url": url,
                "media_kind": "hls" if is_hls else "dash",
                "content_type": content_type,
                "content_length": content_length,
                "is_drm": is_drm,
                "drm_reason": drm_reason,
                "headers": req_headers,
            }

        is_media = (
            content_type.startswith(("video/", "audio/"))
            or "octet-stream" in content_type
            or bool(_CANDIDATE_MEDIA_RE.search(url))
        )
        return {
            "valid": is_media,
            "url": url,
            "media_kind": "direct",
            "content_type": content_type,
            "content_length": content_length,
            "is_drm": False,
            "drm_reason": "",
            "headers": req_headers,
        }

    async def inspect_candidate(
        self,
        url: str,
        headers: Optional[Dict[str, str]] = None,
        cookies: Optional[List[Dict[str, Any]]] = None,
        first_party_url: str = "",
        session: Optional[aiohttp.ClientSession] = None,
    ) -> Dict[str, Any]:
        """Perform a bounded (<= 64 KB) secondary aiohttp GET to verify media type and DRM flags."""
        req_headers = dict(headers or {})
        if first_party_url and "Referer" not in req_headers:
            req_headers["Referer"] = first_party_url
        if cookies and "Cookie" not in req_headers:
            req_headers["Cookie"] = "; ".join(
                f"{c['name']}={c.get('value', '')}" for c in cookies if isinstance(c, dict) and c.get("name")
            )

        proxy = self._proxy_getter() if self._proxy_getter else ""
        kwargs = http_proxy_kwargs(proxy)
        owns_session = session is None
        active = session if session is not None else self._create_session(proxy=proxy)
        try:
            async with active.get(url, headers=req_headers, allow_redirects=True, **kwargs) as resp:
                if resp.status >= 400:
                    return {"valid": False, "url": url, "status": resp.status}
                content_type = str(resp.headers.get("Content-Type") or "").lower()
                content_length = int(resp.headers.get("Content-Length") or 0)
                preview_chunk = await resp.content.read(MAX_MANIFEST_INSPECT_BYTES)
                text_head = preview_chunk.decode("utf-8", errors="ignore")
                return self._classify_candidate_response(
                    url, content_type, content_length, text_head, req_headers
                )
        except Exception as exc:
            logger.debug("Secondary candidate inspection failed for %s: %s", _sanitize_url_for_log(url), exc)
            return {"valid": False, "url": url, "error": str(exc)}
        finally:
            if owns_session:
                await active.close()

    def enqueue_candidate(
        self,
        tab_id: str,
        url: str,
        headers: Optional[Dict[str, str]] = None,
        first_party_url: str = "",
        cookies: Optional[List[Dict[str, Any]]] = None,
    ) -> bool:
        """Non-blocking enqueue for background verification."""
        if not self.is_candidate_url(url):
            return False
        try:
            self._queue.put_nowait((tab_id, url, dict(headers or {}), first_party_url, list(cookies or [])))
            return True
        except asyncio.QueueFull:
            return False

    def record_verified_candidate(self, tab_id: str, result: Dict[str, Any]) -> None:
        if not result.get("valid"):
            return
        if result.get("is_drm"):
            self.mark_tab_drm(tab_id, result.get("drm_reason") or "DRM-protected (unsupported)")
            return
        bucket = self._tab_candidates.setdefault(tab_id, [])
        if not any(item.get("url") == result.get("url") for item in bucket):
            bucket.append(result)

    def mark_tab_drm(self, tab_id: str, reason: str) -> None:
        self._tab_drm_status[tab_id] = str(reason or "DRM-protected (unsupported)")

    def get_tab_drm_status(self, tab_id: str) -> Optional[str]:
        return self._tab_drm_status.get(tab_id)

    def get_tab_candidates(self, tab_id: str) -> List[Dict[str, Any]]:
        return list(self._tab_candidates.get(tab_id, []))

    def clear_tab(self, tab_id: str) -> None:
        self._tab_candidates.pop(tab_id, None)
        self._tab_drm_status.pop(tab_id, None)
