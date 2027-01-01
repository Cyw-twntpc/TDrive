"""Strategy 3 non-blocking stream sniffing worker and DRM manifest detector."""

import asyncio
import logging
import re
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import aiohttp

from core_app.application.ingest.proxy_utils import create_aiohttp_session, http_proxy_kwargs
from core_app.core.utils import sanitize_url_for_log as _sanitize_url_for_log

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
_CONTENT_RANGE_TOTAL_RE = re.compile(r"^bytes\s+\d+-\d+/(\d+)$", re.IGNORECASE)
_HLS_BANDWIDTH_RE = re.compile(r"BANDWIDTH\s*=\s*(\d+)", re.IGNORECASE)
_HLS_EXTINF_RE = re.compile(r"#EXTINF:\s*([\d.]+)", re.IGNORECASE)
_DASH_BANDWIDTH_RE = re.compile(r'bandwidth\s*=\s*"(\d+)"', re.IGNORECASE)
_DASH_DURATION_RE = re.compile(
    r'mediaPresentationDuration\s*=\s*"PT(?:(\d+)H)?(?:(\d+)M)?(?:([\d.]+)S)?"',
    re.IGNORECASE,
)

MAX_MANIFEST_INSPECT_BYTES = 64 * 1024


def _estimate_manifest_bytes(text_head: str, is_hls: bool) -> int:
    """Estimate total media bytes from HLS/DASH bandwidth and duration tags when available."""
    if not text_head:
        return 0
    if is_hls:
        bws = [int(m) for m in _HLS_BANDWIDTH_RE.findall(text_head) if int(m) > 0]
        durs = [float(m) for m in _HLS_EXTINF_RE.findall(text_head) if float(m) > 0]
        if bws and durs:
            return int((max(bws) / 8.0) * sum(durs))
        return 0
    bws = [int(m) for m in _DASH_BANDWIDTH_RE.findall(text_head) if int(m) > 0]
    dur_match = _DASH_DURATION_RE.search(text_head)
    if bws and dur_match:
        hours = int(dur_match.group(1) or 0)
        mins = int(dur_match.group(2) or 0)
        secs = float(dur_match.group(3) or 0.0)
        total_dur = hours * 3600.0 + mins * 60.0 + secs
        if total_dur > 0:
            return int((max(bws) / 8.0) * total_dur)
    return 0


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
            est_bytes = _estimate_manifest_bytes(text_head, is_hls=is_hls)
            return {
                "valid": True,
                "url": url,
                "media_kind": "hls" if is_hls else "dash",
                "content_type": content_type,
                "content_length": content_length,
                "estimated_bytes": est_bytes,
                "is_size_estimated": bool(est_bytes > 0),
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
            "estimated_bytes": content_length,
            "is_size_estimated": False,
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
        """Probe candidate size via HEAD/Range or bounded (<= 64 KB) manifest GET with DRM detection."""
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
        is_manifest_url = any(tok in url.lower() for tok in (".m3u8", ".mpd"))
        try:
            if not is_manifest_url:
                try:
                    async with active.head(url, headers=req_headers, allow_redirects=True, **kwargs) as resp:
                        if resp.status < 400:
                            ct = str(resp.headers.get("Content-Type") or "").lower()
                            cl = int(resp.headers.get("Content-Length") or 0)
                            if "mpegurl" in ct or "dash+xml" in ct:
                                is_manifest_url = True
                            elif cl > 0:
                                return self._classify_candidate_response(url, ct, cl, "", req_headers)
                except Exception:
                    pass

            if not is_manifest_url:
                probe_headers = dict(req_headers)
                probe_headers["Range"] = "bytes=0-0"
                async with active.get(url, headers=probe_headers, allow_redirects=True, **kwargs) as resp:
                    if resp.status >= 400:
                        return {"valid": False, "url": url, "status": resp.status}
                    ct = str(resp.headers.get("Content-Type") or "").lower()
                    cl = int(resp.headers.get("Content-Length") or 0)
                    if resp.status == 206:
                        cr = str(resp.headers.get("Content-Range") or "").strip()
                        m = _CONTENT_RANGE_TOTAL_RE.match(cr)
                        if m:
                            cl = int(m.group(1))
                    if "mpegurl" in ct or "dash+xml" in ct:
                        preview_chunk = await resp.content.read(MAX_MANIFEST_INSPECT_BYTES)
                        text_head = preview_chunk.decode("utf-8", errors="ignore")
                        return self._classify_candidate_response(url, ct, cl, text_head, req_headers)
                    return self._classify_candidate_response(url, ct, cl, "", req_headers)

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
