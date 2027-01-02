"""Fast (<10ms) regex-based smart omnibox URL router and URL normalizer."""

import re
from typing import Any, Dict, List
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from core_app.application.ingest.telegram_browser_service import TelegramBrowserService

def _host_matches(host: str, *domains: str) -> bool:
    """Return True when host equals a domain or is a strict subdomain of it."""
    return any(host == d or host.endswith(f".{d}") for d in domains)


_URL_SCHEME_RE = re.compile(r"^(?:https?|tg)://", re.IGNORECASE)
_BARE_DOMAIN_RE = re.compile(r"^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,}(?::\d+)?(?:/.*)?$", re.IGNORECASE)
_TG_DOMAIN_RE = re.compile(r"^(?:t\.me|telegram\.me|www\.t\.me)$", re.IGNORECASE)

_MEDIA_PLATFORM_HOST_RE = re.compile(
    r"^(?:[a-z0-9-]+\.)*(?:"
    r"youtube\.com|youtu\.be|music\.youtube\.com|"
    r"bilibili\.com|b23\.tv|bilibili\.tv|"
    r"vimeo\.com|player\.vimeo\.com|"
    r"twitch\.tv|clips\.twitch\.tv|"
    r"tiktok\.com|"
    r"dailymotion\.com|dai\.ly|"
    r"soundcloud\.com|mixcloud\.com|bandcamp\.com|"
    r"nicovideo\.jp|nico\.ms|"
    r"twitter\.com|x\.com|"
    r"instagram\.com|threads\.net|threads\.com|"
    r"facebook\.com|fb\.watch|"
    r"reddit\.com|v\.redd\.it|"
    r"kick\.com|rumble\.com|"
    r"douyin\.com|weibo\.com|weibo\.cn|"
    r"ani\.gamer\.com\.tw|ted\.com"
    r")$",
    re.IGNORECASE,
)

_DIRECT_MEDIA_EXT_RE = re.compile(
    r"\.(?:mp4|m4v|mkv|webm|mov|avi|flv|ts|m4a|mp3|flac|ogg|opus|wav|aac)(?:$|[?#])",
    re.IGNORECASE,
)
_STREAM_MANIFEST_EXT_RE = re.compile(r"\.(?:m3u8|mpd)(?:$|[?#])", re.IGNORECASE)

_TWITCH_RESERVED_SEGMENTS = frozenset({
    "directory", "downloads", "jobs", "p", "settings", "subscriptions",
    "inventory", "drops", "wallet", "search", "login", "signup", "turbo",
    "prime", "videos", "moderator",
})
_SOUNDCLOUD_RESERVED_SEGMENTS = frozenset({
    "discover", "you", "charts", "search", "stream", "upload", "pages",
    "terms-of-use", "people", "tags", "popular", "stations", "notifications",
    "messages", "settings", "pro", "signin", "signup",
})
_KICK_RESERVED_SEGMENTS = frozenset({
    "browse", "categories", "following", "search", "settings",
    "transactions", "terms-of-service", "privacy-policy",
})
_MIXCLOUD_RESERVED_SEGMENTS = frozenset({
    "discover", "live", "upload", "dashboard", "settings", "search", "pro", "categories",
})

_TRACKING_QUERY_PREFIXES = ("utm_",)
_TRACKING_QUERY_KEYS = frozenset({
    "fbclid",
    "gclid",
    "dclid",
    "mc_cid",
    "mc_eid",
    "si",
    "spm_id_from",
    "vd_source",
    "from_spmid",
    "pp",
    "feature",
    "start_radio",
    "share_source",
    "share_medium",
    "share_plat",
    "share_session_id",
    "share_tag",
    "buvid",
    "bbid",
    "ab_channel",
    "ref",
    "ref_src",
    "ref_url",
})


class IngestUrlRouter:
    """Classifies omnibox, clipboard, and protocol inputs in <10ms without network I/O."""

    @staticmethod
    def looks_like_url(raw_input: str) -> bool:
        """Return True if raw_input is a recognized URL or bare domain rather than search keywords."""
        text = str(raw_input or "").strip()
        if not text or any(ch.isspace() for ch in text):
            return False
        if _URL_SCHEME_RE.match(text):
            return True
        if text.lower().startswith(("t.me/", "telegram.me/")):
            return True
        return bool(_BARE_DOMAIN_RE.match(text))

    @staticmethod
    def coerce_url(raw_input: str) -> str:
        """Normalize a URL-like input string by prepending https:// when scheme is omitted."""
        text = str(raw_input or "").strip()
        if _URL_SCHEME_RE.match(text):
            return text
        return f"https://{text}"

    @staticmethod
    def normalize_url(url: str) -> str:
        """Strip tracking parameters and fragments for reliable ingest_history deduplication."""
        coerced = IngestUrlRouter.coerce_url(url)
        parsed = urlparse(coerced)
        scheme = parsed.scheme.lower()
        netloc = parsed.netloc.lower()
        host = (parsed.hostname or "").lower()
        if scheme == "http" and netloc.endswith(":80"):
            netloc = netloc[:-3]
        elif scheme == "https" and netloc.endswith(":443"):
            netloc = netloc[:-4]

        raw_qs = parse_qsl(parsed.query, keep_blank_values=True)
        path_lower = (parsed.path or "/").lower()
        is_yt_watch = (host == "youtube.com" or host.endswith(".youtube.com")) and path_lower.startswith("/watch") and any(
            k == "v" and v for k, v in raw_qs
        )
        is_x_status = (host in ("twitter.com", "x.com") or host.endswith((".twitter.com", ".x.com"))) and "/status/" in path_lower

        filtered_qs = []
        for k, v in raw_qs:
            kl = k.lower()
            if kl.startswith(_TRACKING_QUERY_PREFIXES) or kl in _TRACKING_QUERY_KEYS:
                continue
            if is_yt_watch and (kl == "index" or (kl == "list" and v.startswith("RD"))):
                continue
            if is_x_status and kl in ("s", "t"):
                continue
            filtered_qs.append((k, v))

        query = urlencode(filtered_qs, doseq=True)
        path = parsed.path or "/"
        if len(path) > 1 and path.endswith("/"):
            path = path.rstrip("/")
        return urlunparse((scheme, netloc, path, "", query, ""))

    @staticmethod
    def is_playable_platform_page(url: str) -> bool:
        """Return True when url points to a playable media item/playlist page rather than a bare homepage."""
        coerced = IngestUrlRouter.coerce_url(url)
        parsed = urlparse(coerced)
        host = (parsed.hostname or "").lower()
        if not host or not _MEDIA_PLATFORM_HOST_RE.match(host):
            return False

        path = (parsed.path or "/").lower()
        stripped = path.strip("/")
        parts = [p for p in stripped.split("/") if p]

        if _host_matches(host, "youtu.be"):
            return len(stripped) >= 4
        if _host_matches(host, "youtube.com"):
            return path.startswith(("/watch", "/shorts/", "/live/", "/playlist", "/embed/", "/clip/", "/attribution_link"))
        if _host_matches(host, "bilibili.com"):
            if host == "live.bilibili.com":
                return bool(re.match(r"^/\d+", path))
            return path.startswith(("/video/", "/bangumi/play/", "/festival/", "/cheese/play/", "/list/"))
        if _host_matches(host, "b23.tv"):
            return bool(stripped)
        if _host_matches(host, "bilibili.tv"):
            return "/video/" in path or "/play/" in path
        if _host_matches(host, "vimeo.com"):
            return (
                path.startswith("/video/")
                or bool(re.match(r"^/\d+", path))
                or bool(re.match(r"^/channels/[^/]+/\d+", path))
                or bool(re.match(r"^/groups/[^/]+/videos/\d+", path))
                or path.startswith("/ondemand/")
            )
        if host == "clips.twitch.tv":
            return bool(stripped)
        if _host_matches(host, "twitch.tv"):
            if "/videos/" in path or "/clip/" in path:
                return True
            return len(parts) == 1 and parts[0] not in _TWITCH_RESERVED_SEGMENTS
        if _host_matches(host, "tiktok.com"):
            if host in ("vm.tiktok.com", "vt.tiktok.com"):
                return bool(stripped)
            return "/video/" in path or "/photo/" in path or path.startswith("/v/")
        if _host_matches(host, "dailymotion.com"):
            return path.startswith("/video/")
        if _host_matches(host, "dai.ly"):
            return bool(stripped)
        if _host_matches(host, "soundcloud.com"):
            if host == "on.soundcloud.com":
                return bool(stripped)
            return len(parts) >= 2 and parts[0] not in _SOUNDCLOUD_RESERVED_SEGMENTS
        if _host_matches(host, "nicovideo.jp"):
            return path.startswith("/watch/")
        if _host_matches(host, "nico.ms"):
            return bool(stripped)
        if _host_matches(host, "twitter.com", "x.com"):
            return "/status/" in path or "/i/broadcasts/" in path or "/i/spaces/" in path
        if _host_matches(host, "instagram.com"):
            return path.startswith(("/reel/", "/reels/", "/p/", "/tv/", "/stories/"))
        if _host_matches(host, "fb.watch"):
            return bool(stripped)
        if _host_matches(host, "facebook.com"):
            return path.startswith(("/watch", "/reel/", "/share/v/", "/share/r/")) or "/videos/" in path
        if _host_matches(host, "v.redd.it"):
            return bool(stripped)
        if _host_matches(host, "reddit.com"):
            return "/comments/" in path
        if _host_matches(host, "threads.net", "threads.com"):
            return "/post/" in path
        if _host_matches(host, "kick.com"):
            if "/video/" in path or "/clips/" in path:
                return True
            return len(parts) == 1 and parts[0] not in _KICK_RESERVED_SEGMENTS
        if _host_matches(host, "rumble.com"):
            return bool(re.match(r"^/v[a-z0-9]+", path)) or path.startswith("/embed/")
        if _host_matches(host, "bandcamp.com"):
            return path.startswith(("/track/", "/album/"))
        if _host_matches(host, "mixcloud.com"):
            return len(parts) >= 2 and parts[0] not in _MIXCLOUD_RESERVED_SEGMENTS
        if _host_matches(host, "douyin.com"):
            if host == "v.douyin.com":
                return bool(stripped)
            return path.startswith(("/video/", "/note/"))
        if _host_matches(host, "weibo.com", "weibo.cn"):
            return (
                "/tv/show/" in path
                or "/detail/" in path
                or "/status/" in path
                or (host == "video.weibo.com" and path.startswith("/show"))
            )
        if _host_matches(host, "ani.gamer.com.tw"):
            return path.startswith("/animevideo.php")
        if _host_matches(host, "ted.com"):
            return path.startswith("/talks/")
        return False

    @classmethod
    def classify(cls, raw_input: str) -> Dict[str, Any]:
        """Classify raw input into search / telegram / direct_ingest / web_browse."""
        text = str(raw_input or "").strip()
        if not cls.looks_like_url(text):
            return {
                "route": "search",
                "query": text,
                "url": None,
                "normalized_url": None,
                "tg_target": None,
                "is_direct_file": False,
                "is_stream_manifest": False,
            }

        url = cls.coerce_url(text)
        parsed = urlparse(url)
        scheme = parsed.scheme.lower()
        host = (parsed.hostname or "").lower()

        if scheme == "tg" or _TG_DOMAIN_RE.match(host):
            tg_target = TelegramBrowserService.resolve_tg_link(url)
            if tg_target is not None or scheme == "tg":
                return {
                    "route": "telegram",
                    "query": None,
                    "url": url,
                    "normalized_url": url,
                    "tg_target": tg_target,
                    "is_direct_file": False,
                    "is_stream_manifest": False,
                }

        normalized = cls.normalize_url(url)
        is_direct_file = bool(_DIRECT_MEDIA_EXT_RE.search(parsed.path or ""))
        is_stream_manifest = bool(_STREAM_MANIFEST_EXT_RE.search(parsed.path or ""))
        is_platform = cls.is_playable_platform_page(url)

        if is_direct_file or is_stream_manifest or is_platform:
            return {
                "route": "direct_ingest",
                "query": None,
                "url": url,
                "normalized_url": normalized,
                "tg_target": None,
                "is_direct_file": is_direct_file,
                "is_stream_manifest": is_stream_manifest,
            }

        return {
            "route": "web_browse",
            "query": None,
            "url": url,
            "normalized_url": normalized,
            "tg_target": None,
            "is_direct_file": False,
            "is_stream_manifest": False,
        }

    @classmethod
    def parse_batch_entries(cls, multiline_text: str) -> List[Dict[str, str]]:
        """Parse batch lines (`URL` or `URL | folder | filename`), deduplicating by URL."""
        seen: set[str] = set()
        entries: List[Dict[str, str]] = []
        for raw_line in str(multiline_text or "").splitlines():
            stripped = raw_line.strip()
            if not stripped:
                continue
            parts = stripped.split("|")
            if len(parts) > 3:
                continue
            candidate = parts[0].strip()
            if not candidate or not cls.looks_like_url(candidate):
                continue
            url = cls.coerce_url(candidate)
            scheme = urlparse(url).scheme.lower()
            if scheme not in ("http", "https"):
                continue
            if url in seen:
                continue
            seen.add(url)
            folder = parts[1].strip() if len(parts) >= 2 else ""
            filename = parts[2].strip() if len(parts) >= 3 else ""
            entries.append({"url": url, "folder": folder, "filename": filename})
        return entries

    @classmethod
    def parse_batch_urls(cls, multiline_text: str) -> List[str]:
        """Extract deduplicated valid HTTP/HTTPS URLs from multi-line New Tab paste input."""
        return [entry["url"] for entry in cls.parse_batch_entries(multiline_text)]
