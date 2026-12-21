"""Shared aiohttp session and proxy helpers supporting HTTP(S) and SOCKS4/5(h) proxies."""

import logging
from typing import Any, Callable, Dict, Optional, Tuple
from urllib.parse import urlparse, urlunparse

import aiohttp

logger = logging.getLogger(__name__)

_SOCKS_SCHEMES = frozenset({"socks4", "socks4a", "socks5", "socks5h"})


def is_socks_proxy(proxy_url: Optional[str]) -> bool:
    """Return True when proxy_url uses a SOCKS4/SOCKS5 scheme unsupported by aiohttp's proxy= kwarg."""
    raw = str(proxy_url or "").strip()
    if not raw or "://" not in raw:
        return False
    return (urlparse(raw).scheme or "").lower() in _SOCKS_SCHEMES


def normalize_socks_url(proxy_url: str) -> Tuple[str, bool]:
    """Normalize SOCKS proxy URL for python-socks ProxyConnector.

    python-socks rejects ``socks5h://`` and ``socks4a://`` schemes directly;
    rewrite them to ``socks5://`` / ``socks4://`` with ``rdns=True``.
    """
    parsed = urlparse(str(proxy_url or "").strip())
    scheme = (parsed.scheme or "").lower()
    if scheme == "socks5h":
        rewritten = urlunparse(parsed._replace(scheme="socks5"))
        return rewritten, True
    if scheme == "socks4a":
        rewritten = urlunparse(parsed._replace(scheme="socks4"))
        return rewritten, True
    return str(proxy_url or "").strip(), False


def http_proxy_kwargs(proxy: Optional[str]) -> Dict[str, Any]:
    """Return ``{'proxy': url}`` only for non-SOCKS HTTP(S) proxies passed to aiohttp request methods."""
    raw = str(proxy or "").strip()
    if not raw or is_socks_proxy(raw):
        return {}
    return {"proxy": raw}


def create_aiohttp_session(
    proxy: Optional[str] = "",
    *,
    timeout: aiohttp.ClientTimeout,
    session_factory: Optional[Callable[[], aiohttp.ClientSession]] = None,
) -> Tuple[aiohttp.ClientSession, str]:
    """Create an aiohttp ClientSession with SOCKS ProxyConnector when needed.

    Returns ``(session, effective_http_proxy)`` where ``effective_http_proxy`` is empty
    whenever traffic is already routed through a SOCKS ``ProxyConnector``.
    """
    raw_proxy = str(proxy or "").strip()
    if session_factory is not None:
        return session_factory(), ("" if is_socks_proxy(raw_proxy) else raw_proxy)

    if raw_proxy and is_socks_proxy(raw_proxy):
        from aiohttp_socks import ProxyConnector

        norm_url, rdns = normalize_socks_url(raw_proxy)
        connector = ProxyConnector.from_url(norm_url, rdns=rdns)
        return aiohttp.ClientSession(connector=connector, timeout=timeout, trust_env=False), ""

    return aiohttp.ClientSession(timeout=timeout, trust_env=False), raw_proxy
