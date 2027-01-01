"""Isolated QWebEngineProfile, URL request sniffer interceptor, EME DRM hook, and download blocker."""

import logging
import re
import shutil
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import unquote, urlparse

from PySide6.QtCore import QObject, Signal
from PySide6.QtNetwork import QNetworkCookie, QNetworkProxy
from PySide6.QtWebEngineCore import (
    QWebEnginePage,
    QWebEngineProfile,
    QWebEngineScript,
    QWebEngineSettings,
    QWebEngineUrlRequestInfo,
    QWebEngineUrlRequestInterceptor,
)

from core_app.core import utils

logger = logging.getLogger(__name__)

_DEFAULT_DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
)


def _build_desktop_user_agent(profile: QWebEngineProfile, override_ua: str = "") -> str:
    """Derive a clean desktop UA matching the live Chromium version, stripping QtWebEngine tokens."""
    if override_ua and str(override_ua).strip():
        return str(override_ua).strip()
    raw_ua = str(profile.httpUserAgent() or "").strip()
    if raw_ua:
        cleaned = re.sub(r"\s*QtWebEngine/\S+", "", raw_ua)
        cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
        if cleaned:
            return cleaned
    return _DEFAULT_DESKTOP_UA

_MEDIA_PATH_RE = re.compile(r"\.(?:m3u8|mpd|mp4|m4v|mkv|webm|mp3|m4a)$", re.IGNORECASE)
_MANIFEST_QUERY_RE = re.compile(r"\.(?:m3u8|mpd)(?:$|[&#?])", re.IGNORECASE)
_BLOCKED_EXTS = (
    ".ts", ".m4s", ".m4f", ".cmfv", ".cmfa", ".vtt", ".srt",
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".ico",
    ".css", ".js", ".woff", ".woff2",
)
_IGNORED_SNIFF_HOST_SUFFIXES = ("googlevideo.com",)

_DRM_HOOK_JS = """
(() => {
    if (window.__tdriveEmeHooked) return;
    window.__tdriveEmeHooked = true;
    window.__tdriveDrmDetected = false;
    const emitDrm = (reason) => {
        window.__tdriveDrmDetected = true;
        try {
            if (typeof window.__tdriveMseAbortDrm === 'function') window.__tdriveMseAbortDrm();
        } catch (_e) {}
        try { console.warn('[TDRIVE_DRM]', String(reason || 'eme')); } catch (_e) {}
    };
    if (typeof navigator !== 'undefined' && navigator.requestMediaKeySystemAccess) {
        const origReq = navigator.requestMediaKeySystemAccess.bind(navigator);
        navigator.requestMediaKeySystemAccess = function(keySystem, configs) {
            emitDrm(keySystem || 'eme');
            return origReq(keySystem, configs);
        };
    }
    if (typeof HTMLMediaElement !== 'undefined' && HTMLMediaElement.prototype.setMediaKeys) {
        const origSetKeys = HTMLMediaElement.prototype.setMediaKeys;
        HTMLMediaElement.prototype.setMediaKeys = function(mediaKeys) {
            if (mediaKeys) emitDrm('setMediaKeys');
            return origSetKeys.apply(this, arguments);
        };
    }
    window.addEventListener('encrypted', (ev) => {
        emitDrm(ev && ev.initDataType ? 'encrypted:' + ev.initDataType : 'encrypted');
    }, true);
})();
"""

_RESPONSE_SNIFF_HOOK_JS = """
(() => {
    if (window.__tdriveSniffHooked) return;
    window.__tdriveSniffHooked = true;
    const seen = new Set();
    const SKIP_PATH_RE = /\\.(?:ts|m4s|m4f|cmfv|cmfa|vtt|srt|css|js|woff2?)(?:$|[?#])/i;
    const SKIP_HOST_RE = /(?:^|\\.)googlevideo\\.com$/i;
    const CAPTURE_HDRS = new Set(['authorization', 'x-auth-token', 'x-token', 'origin']);

    const extractSafeHeaders = (hdrInit) => {
        const out = {};
        if (!hdrInit) return out;
        try {
            if (typeof Headers !== 'undefined' && hdrInit instanceof Headers) {
                hdrInit.forEach((v, k) => {
                    const kl = String(k || '').toLowerCase();
                    if (CAPTURE_HDRS.has(kl) && v) out[kl] = String(v);
                });
            } else if (Array.isArray(hdrInit)) {
                for (const pair of hdrInit) {
                    if (Array.isArray(pair) && pair.length >= 2) {
                        const kl = String(pair[0] || '').toLowerCase();
                        if (CAPTURE_HDRS.has(kl) && pair[1]) out[kl] = String(pair[1]);
                    }
                }
            } else if (typeof hdrInit === 'object') {
                for (const k of Object.keys(hdrInit)) {
                    const kl = String(k || '').toLowerCase();
                    if (CAPTURE_HDRS.has(kl) && hdrInit[k]) out[kl] = String(hdrInit[k]);
                }
            }
        } catch (_e) {}
        return out;
    };

    const emitSniff = (rawUrl, kind, ct, reqHeaders, clRaw) => {
        try {
            if (!rawUrl) return;
            const u = new URL(rawUrl, location.href);
            if (u.protocol !== 'http:' && u.protocol !== 'https:') return;
            if (SKIP_HOST_RE.test(u.hostname)) return;
            if (SKIP_PATH_RE.test(u.pathname)) return;
            const href = u.href;
            if (seen.has(href) || seen.size >= 128) return;
            seen.add(href);
            const hdrs = Object.assign({}, reqHeaders || {});
            if (!hdrs.origin && location.origin && location.origin !== 'null') {
                hdrs.origin = location.origin;
            }
            console.debug('[TDRIVE_SNIFF]', JSON.stringify({
                url: href,
                kind: kind,
                content_type: ct || '',
                content_length: parseInt(String(clRaw || '0'), 10) || 0,
                referer: location.href,
                origin: location.origin || '',
                headers: hdrs
            }));
        } catch (_e) {}
    };

    const shouldPeekManifest = (ctRaw, clRaw) => {
        const ct = String(ctRaw || '').toLowerCase();
        const cl = parseInt(String(clRaw || '0'), 10) || 0;
        if (cl > 524288) return false;
        if (ct.startsWith('image/')) return cl > 0 && cl <= 65536;
        return ct === '' || ct.startsWith('text/') || ct.includes('octet-stream');
    };

    const peekResponseHead = (resp, clRaw, cb) => {
        if (!resp || typeof cb !== 'function') return;
        const cl = parseInt(String(clRaw || '0'), 10) || 0;
        if (resp.body && typeof resp.body.getReader === 'function') {
            const reader = resp.body.getReader();
            reader.read().then((res) => {
                try {
                    if (res && res.value && res.value.byteLength > 0) {
                        const slice = res.value.subarray(0, 256);
                        const txt = typeof TextDecoder !== 'undefined'
                            ? new TextDecoder('utf-8', { fatal: false }).decode(slice)
                            : String.fromCharCode.apply(null, slice);
                        cb(txt);
                    }
                } catch (_e) {}
                try { reader.cancel().catch(() => {}); } catch (_c) {}
            }).catch(() => {
                try { reader.cancel().catch(() => {}); } catch (_c) {}
            });
            return;
        }
        if (cl > 0 && cl <= 524288 && typeof resp.text === 'function') {
            resp.text().then(cb).catch(() => {});
        }
    };

    const classifyByHeaderAndBody = (rawUrl, ctRaw, clRaw, peekTextFn, reqHeaders) => {
        const ct = String(ctRaw || '').toLowerCase();
        if (ct.includes('mpegurl') || ct.includes('x-mpegurl') || ct.includes('vnd.apple.mpegurl')) {
            emitSniff(rawUrl, 'hls', ct, reqHeaders, clRaw);
            return;
        }
        if (ct.includes('dash+xml')) {
            emitSniff(rawUrl, 'dash', ct, reqHeaders, clRaw);
            return;
        }
        if (ct.startsWith('video/') || ct.startsWith('audio/')) {
            emitSniff(rawUrl, 'direct', ct, reqHeaders, clRaw);
            return;
        }
        if (shouldPeekManifest(ct, clRaw) && typeof peekTextFn === 'function') {
            peekTextFn((txt) => {
                const head = String(txt || '').slice(0, 64).trimStart();
                if (head.startsWith('#EXTM3U')) emitSniff(rawUrl, 'hls', ct, reqHeaders, clRaw);
                else if (head.startsWith('<MPD') || head.includes('<MPD ')) emitSniff(rawUrl, 'dash', ct, reqHeaders, clRaw);
            });
        }
    };

    if (typeof window.fetch === 'function') {
        const origFetch = window.fetch.bind(window);
        window.fetch = function(input, init) {
            let reqUrl = '';
            let reqHeaders = {};
            try {
                if (typeof input === 'string') reqUrl = input;
                else if (input && typeof input.url === 'string') {
                    reqUrl = input.url;
                    Object.assign(reqHeaders, extractSafeHeaders(input.headers));
                }
                if (init && init.headers) Object.assign(reqHeaders, extractSafeHeaders(init.headers));
            } catch (_e) {}
            return origFetch(input, init).then((resp) => {
                try {
                    const finalUrl = (resp && resp.url) || reqUrl;
                    if (resp && resp.ok && resp.headers) {
                        const ct = resp.headers.get('content-type') || '';
                        const cl = resp.headers.get('content-length') || '0';
                        let cloned = null;
                        if (shouldPeekManifest(ct, cl)) {
                            try { cloned = resp.clone(); } catch (_c) {}
                        }
                        classifyByHeaderAndBody(
                            finalUrl,
                            ct,
                            cl,
                            cloned ? (cb) => peekResponseHead(cloned, cl, cb) : null,
                            reqHeaders
                        );
                    }
                } catch (_e) {}
                return resp;
            });
        };
    }

    if (typeof XMLHttpRequest !== 'undefined' && XMLHttpRequest.prototype) {
        const origOpen = XMLHttpRequest.prototype.open;
        const origSetHdr = XMLHttpRequest.prototype.setRequestHeader;
        const origSend = XMLHttpRequest.prototype.send;
        XMLHttpRequest.prototype.open = function(method, url) {
            this.__tdUrl = url ? String(url) : '';
            this.__tdHeaders = {};
            return origOpen.apply(this, arguments);
        };
        XMLHttpRequest.prototype.setRequestHeader = function(k, v) {
            try {
                const kl = String(k || '').toLowerCase();
                if (CAPTURE_HDRS.has(kl) && v && this.__tdHeaders) this.__tdHeaders[kl] = String(v);
            } catch (_e) {}
            return origSetHdr.apply(this, arguments);
        };
        XMLHttpRequest.prototype.send = function() {
            if (!this.__tdListenerAdded) {
                this.__tdListenerAdded = true;
                this.addEventListener('load', function() {
                    try {
                        if (this.status >= 200 && this.status < 400) {
                            const finalUrl = this.responseURL || this.__tdUrl || '';
                            const ct = this.getResponseHeader('content-type') || '';
                            const cl = this.getResponseHeader('content-length') || '0';
                            const canText = (!this.responseType || this.responseType === 'text');
                            classifyByHeaderAndBody(
                                finalUrl,
                                ct,
                                cl,
                                canText ? (cb) => cb(String(this.responseText || '').slice(0, 64)) : null,
                                this.__tdHeaders || {}
                            );
                        }
                    } catch (_e) {}
                });
            }
            return origSend.apply(this, arguments);
        };
    }
})();
"""

DOM_MEDIA_SCAN_JS = """
(() => {
    const AD_FRAME_RE = /(?:doubleclick|googlesyndication|googletagmanager|google-analytics|recaptcha|hcaptcha|challenges\\.cloudflare\\.com|facebook\\.com\\/plugins|platform\\.twitter\\.com\\/widgets)/i;
    const media = [];
    const iframes = [];
    const seen = new Set();
    let hasBlob = false;

    const addUrl = (list, rawUrl, baseUri, kind, label) => {
        try {
            if (!rawUrl) return;
            const trim = String(rawUrl).trim();
            if (!trim || trim.startsWith('data:') || trim.startsWith('javascript:')) return;
            if (trim.startsWith('blob:')) { hasBlob = true; return; }
            const abs = new URL(trim, baseUri).href;
            if (!/^https?:/i.test(abs) || seen.has(abs)) return;
            seen.add(abs);
            list.push({url: abs, kind: kind || 'direct', label: String(label || '').slice(0, 80)});
        } catch (_e) {}
    };

    const scanDoc = (doc, depth) => {
        if (!doc || depth > 3) return;
        const baseUri = doc.baseURI || location.href;
        doc.querySelectorAll('video, audio').forEach((el) => {
            const label = el.getAttribute('title') || el.getAttribute('aria-label') || doc.title || 'Media';
            addUrl(media, el.currentSrc || el.src || el.getAttribute('src'), baseUri, el.tagName.toLowerCase(), label);
            el.querySelectorAll('source').forEach((s) => {
                addUrl(media, s.src || s.getAttribute('src'), baseUri, s.type || el.tagName.toLowerCase(), label);
            });
        });
        doc.querySelectorAll('source').forEach((s) => {
            addUrl(media, s.src || s.getAttribute('src'), baseUri, s.type || 'direct', doc.title || 'Media');
        });
        doc.querySelectorAll('iframe').forEach((fr) => {
            try {
                const style = window.getComputedStyle ? window.getComputedStyle(fr) : null;
                if (style && style.display === 'none') return;
            } catch (_e) {}
            const src = fr.src || fr.getAttribute('src') || '';
            if (src && !AD_FRAME_RE.test(src)) {
                addUrl(iframes, src, baseUri, 'iframe', fr.title || 'Embedded Player');
            }
            try {
                if (fr.contentDocument) scanDoc(fr.contentDocument, depth + 1);
            } catch (_e) {}
        });
    };

    try { scanDoc(document, 0); } catch (_e) {}
    return JSON.stringify({
        media: media,
        iframes: iframes,
        has_blob_video: hasBlob,
        page_url: location.href,
        origin: location.origin || ''
    });
})();
"""

_MSE_CAPTURE_HOOK_JS = """
(() => {
    if (window.__tdriveMseHooked) return;
    window.__tdriveMseHooked = true;
    const isTop = (() => { try { return window === window.top; } catch (_e) { return false; } })();
    const MAX_INIT_BYTES = 131072;
    const MAX_QUEUE_BYTES = 32 * 1024 * 1024;
    const state = {
        enabled: false,
        drmBlocked: false,
        sessionId: 0,
        nextTrackNum: 1,
        queue: [],
        queueBytes: 0,
    };

    const u8ToBase64 = (u8) => {
        const parts = [];
        for (let i = 0; i < u8.length; i += 0x8000) {
            parts.push(String.fromCharCode.apply(null, u8.subarray(i, i + 0x8000)));
        }
        return btoa(parts.join(''));
    };

    const enqueueChunk = (trackId, mime, u8) => {
        if (!u8 || u8.byteLength === 0 || state.drmBlocked || window.__tdriveDrmDetected) return;
        if (state.queueBytes + u8.byteLength > MAX_QUEUE_BYTES) return;
        state.queue.push({ trackId: String(trackId), mime: String(mime || ''), buf: u8 });
        state.queueBytes += u8.byteLength;
    };

    const dispatchChunk = (trackId, mime, u8) => {
        if (!state.enabled || state.drmBlocked || window.__tdriveDrmDetected || !u8 || u8.byteLength === 0) return;
        if (isTop) {
            enqueueChunk(trackId, mime, u8);
        } else {
            try {
                const copy = new Uint8Array(u8);
                window.top.postMessage(
                    { __tdriveMseChunk: true, trackId: trackId, mime: mime, buffer: copy.buffer },
                    '*',
                    [copy.buffer]
                );
            } catch (_e) {}
        }
    };

    window.addEventListener('message', (ev) => {
        const d = ev && ev.data;
        if (!d || typeof d !== 'object') return;
        if (d.__tdriveMseControl) {
            state.drmBlocked = !!d.drmBlocked;
            state.sessionId = Number(d.sessionId || 0);
            state.enabled = !!d.enabled && !state.drmBlocked && !window.__tdriveDrmDetected;
            state.queue = [];
            state.queueBytes = 0;
            try {
                for (let i = 0; i < window.frames.length; i++) {
                    window.frames[i].postMessage(d, '*');
                }
            } catch (_e) {}
            return;
        }
        if (isTop && d.__tdriveMseDrmAbort) {
            if (typeof window.__tdriveMseAbortDrm === 'function') {
                window.__tdriveMseAbortDrm();
            }
            return;
        }
        if (isTop && d.__tdriveMseChunk && state.enabled && !state.drmBlocked && !window.__tdriveDrmDetected) {
            if (d.buffer instanceof ArrayBuffer) {
                enqueueChunk(d.trackId || 'iframe_t', d.mime || '', new Uint8Array(d.buffer));
            }
        }
    });

    if (isTop) {
        const broadcastControl = () => {
            const msg = {
                __tdriveMseControl: true,
                enabled: state.enabled,
                sessionId: state.sessionId,
                drmBlocked: state.drmBlocked,
            };
            try {
                for (let i = 0; i < window.frames.length; i++) {
                    window.frames[i].postMessage(msg, '*');
                }
            } catch (_e) {}
        };
        window.__tdriveMseSetEnabled = (flag) => {
            state.sessionId += 1;
            state.queue = [];
            state.queueBytes = 0;
            state.enabled = !!flag && !state.drmBlocked && !window.__tdriveDrmDetected;
            broadcastControl();
            return state.enabled;
        };
        window.__tdriveMseAbortDrm = () => {
            state.drmBlocked = true;
            state.enabled = false;
            state.queue = [];
            state.queueBytes = 0;
            broadcastControl();
        };
        window.__tdriveMseDrain = () => {
            if (window.__tdriveDrmDetected) window.__tdriveMseAbortDrm();
            const items = state.queue.splice(0, state.queue.length);
            state.queueBytes = 0;
            return JSON.stringify({
                drm: !!(state.drmBlocked || window.__tdriveDrmDetected),
                chunks: items.map((it) => ({
                    trackId: it.trackId,
                    mime: it.mime,
                    b64: u8ToBase64(it.buf),
                })),
            });
        };
    } else {
        window.__tdriveMseAbortDrm = () => {
            state.drmBlocked = true;
            state.enabled = false;
            state.queue = [];
            state.queueBytes = 0;
            try {
                window.top.postMessage({ __tdriveMseDrmAbort: true }, '*');
            } catch (_e) {}
        };
    }

    if (typeof MediaSource !== 'undefined' && MediaSource.prototype && typeof SourceBuffer !== 'undefined' && SourceBuffer.prototype) {
        const origAdd = MediaSource.prototype.addSourceBuffer;
        MediaSource.prototype.addSourceBuffer = function(mimeType) {
            const sb = origAdd.apply(this, arguments);
            if (sb && !sb.__tdriveTrackId) {
                sb.__tdriveTrackId = (isTop ? 't_' : 'f_') + (state.nextTrackNum++);
                sb.__tdriveMime = String(mimeType || '');
                sb.__tdriveInitBuf = null;
                sb.__tdriveFlushedSid = -1;
            }
            return sb;
        };
        const origAppend = SourceBuffer.prototype.appendBuffer;
        SourceBuffer.prototype.appendBuffer = function(data) {
            try {
                if (data && !window.__tdriveDrmDetected && !state.drmBlocked) {
                    let view = null;
                    if (data instanceof ArrayBuffer) view = new Uint8Array(data);
                    else if (ArrayBuffer.isView(data)) view = new Uint8Array(data.buffer, data.byteOffset, data.byteLength);
                    if (view && view.byteLength > 0) {
                        const needInit = !this.__tdriveInitBuf && view.byteLength <= MAX_INIT_BYTES;
                        if (state.enabled || needInit) {
                            const tid = this.__tdriveTrackId || 't_0';
                            const mime = this.__tdriveMime || '';
                            const copy = view.slice();
                            if (needInit) {
                                this.__tdriveInitBuf = copy;
                            }
                            if (state.enabled) {
                                if (this.__tdriveFlushedSid !== state.sessionId) {
                                    this.__tdriveFlushedSid = state.sessionId;
                                    if (this.__tdriveInitBuf && this.__tdriveInitBuf !== copy) {
                                        dispatchChunk(tid, mime, this.__tdriveInitBuf);
                                    }
                                }
                                dispatchChunk(tid, mime, copy);
                            }
                        }
                    }
                }
            } catch (_e) {}
            return origAppend.apply(this, arguments);
        };
    }
})();
"""


class BrowserSniffInterceptor(QWebEngineUrlRequestInterceptor):
    """Non-blocking Chromium IO-thread request interceptor blocking file:// and flagging media candidates."""

    candidate_captured = Signal(str, str)

    def __init__(self, parent: Optional[QObject] = None):
        super().__init__(parent)
        self._active = True

    def deactivate(self) -> None:
        self._active = False

    def interceptRequest(self, info: QWebEngineUrlRequestInfo) -> None:
        if not self._active:
            return
        qurl = info.requestUrl()
        scheme = qurl.scheme().lower()
        if scheme in ("file", "tdrive"):
            info.block(True)
            return
        if scheme not in ("http", "https"):
            return

        url_str = qurl.toString()
        parsed = urlparse(url_str)
        hostname = (parsed.hostname or "").lower()
        # Skip raw adaptive media chunks (e.g. YouTube googlevideo streams) that lack merged audio/video
        if any(hostname == sfx or hostname.endswith(f".{sfx}") for sfx in _IGNORED_SNIFF_HOST_SUFFIXES):
            return
        lower_path = (parsed.path or "").lower()
        if lower_path.endswith(_BLOCKED_EXTS):
            return
        if _MEDIA_PATH_RE.search(lower_path) or _MANIFEST_QUERY_RE.search(parsed.query or ""):
            first_party = info.firstPartyUrl().toString() if info.firstPartyUrl().isValid() else ""
            self.candidate_captured.emit(first_party, url_str)


def _redact_proxy_url_for_log(raw: str) -> str:
    """Mask optional userinfo credentials in a proxy URL without parsing invalid ports."""
    text = str(raw or "")
    if "://" in text:
        scheme_prefix, rest = text.split("://", 1)
        scheme_prefix = f"{scheme_prefix}://"
    else:
        scheme_prefix, rest = "", text
    slash_idx = rest.find("/")
    if slash_idx >= 0:
        authority, suffix = rest[:slash_idx], rest[slash_idx:]
    else:
        authority, suffix = rest, ""
    at_idx = authority.rfind("@")
    if at_idx >= 0:
        authority = f"***@{authority[at_idx + 1:]}"
    return f"{scheme_prefix}{authority}{suffix}"


def apply_ingest_proxy(proxy_url: Optional[str]) -> QNetworkProxy:
    """Apply the configured ingestProxy (HTTP/HTTPS/SOCKS5) to Qt WebEngine via QNetworkProxy.

    Chromium still bypasses loopback (127.0.0.1) so the local VideoStreamer server is unaffected.
    Empty or invalid proxy values fall back to NoProxy.
    """
    raw = str(proxy_url or "").strip()
    if not raw:
        no_proxy = QNetworkProxy(QNetworkProxy.ProxyType.NoProxy)
        QNetworkProxy.setApplicationProxy(no_proxy)
        return no_proxy

    candidate = raw if "://" in raw else f"http://{raw}"
    parsed = urlparse(candidate)
    scheme = (parsed.scheme or "").lower()
    if scheme in ("http", "https"):
        proxy_type = QNetworkProxy.ProxyType.HttpProxy
        default_port = 8080
    elif scheme in ("socks5", "socks5h"):
        proxy_type = QNetworkProxy.ProxyType.Socks5Proxy
        default_port = 1080
    else:
        logger.warning("Unsupported ingestProxy scheme %r; falling back to NoProxy.", scheme)
        no_proxy = QNetworkProxy(QNetworkProxy.ProxyType.NoProxy)
        QNetworkProxy.setApplicationProxy(no_proxy)
        return no_proxy

    host = (parsed.hostname or "").strip()
    try:
        port = int(parsed.port) if parsed.port is not None else default_port
    except ValueError:
        port = -1
    if not host or not (1 <= port <= 65535):
        logger.warning(
            "Invalid ingestProxy URL %r; falling back to NoProxy.",
            _redact_proxy_url_for_log(raw),
        )
        no_proxy = QNetworkProxy(QNetworkProxy.ProxyType.NoProxy)
        QNetworkProxy.setApplicationProxy(no_proxy)
        return no_proxy

    user = unquote(parsed.username) if parsed.username else ""
    password = unquote(parsed.password) if parsed.password else ""
    proxy = QNetworkProxy(proxy_type, host, port, user, password)
    QNetworkProxy.setApplicationProxy(proxy)
    return proxy


class IsolatedBrowserContext(QObject):
    """Owns the untrusted QWebEngineProfile('tdrive_browser_profile') isolated from TDrive WebChannel."""

    candidate_captured = Signal(str, str)
    download_intercepted = Signal(str, str)

    def __init__(
        self,
        profile_dir: Optional[Path] = None,
        user_agent: str = "",
        proxy_url: Optional[str] = None,
        parent=None,
    ):
        super().__init__(parent)
        root_dir = Path(profile_dir) if profile_dir is not None else (utils.get_user_data_dir() / "browser_profile")
        root_dir.mkdir(parents=True, exist_ok=True)
        self.profile_dir = root_dir

        if proxy_url is None:
            try:
                from core_app.core.settings_manager import SettingsManager

                effective_proxy = str(SettingsManager().get("ingestProxy", "") or "").strip()
            except Exception as exc:
                logger.debug("Could not load ingestProxy from SettingsManager: %s", exc)
                effective_proxy = ""
        else:
            effective_proxy = str(proxy_url or "").strip()
        self._proxy_url = effective_proxy
        apply_ingest_proxy(self._proxy_url)

        self.profile = QWebEngineProfile("tdrive_browser_profile", self)
        self.profile.setPersistentStoragePath(str(root_dir))
        self.profile.setCachePath(str(root_dir / "cache"))
        self._user_agent: str = _build_desktop_user_agent(self.profile, user_agent)
        if self._user_agent:
            self.profile.setHttpUserAgent(self._user_agent)

        settings = self.profile.settings()
        settings.setAttribute(QWebEngineSettings.WebAttribute.LocalContentCanAccessFileUrls, False)
        settings.setAttribute(QWebEngineSettings.WebAttribute.LocalContentCanAccessRemoteUrls, False)
        settings.setAttribute(QWebEngineSettings.WebAttribute.JavascriptCanOpenWindows, True)
        settings.setAttribute(QWebEngineSettings.WebAttribute.FullScreenSupportEnabled, True)

        self.interceptor = BrowserSniffInterceptor(self)
        self.interceptor.candidate_captured.connect(self.candidate_captured.emit)
        self.profile.setUrlRequestInterceptor(self.interceptor)
        self.profile.downloadRequested.connect(self._on_download_requested)

        self._cookie_lock = threading.Lock()
        self._cookie_jar: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
        cookie_store = self.profile.cookieStore()
        if cookie_store is not None:
            cookie_store.cookieAdded.connect(self._on_cookie_added)
            cookie_store.cookieRemoved.connect(self._on_cookie_removed)
            cookie_store.loadAllCookies()

        self._install_page_scripts()
        self._disposed = False

    @staticmethod
    def _cookie_to_dict(cookie: QNetworkCookie) -> Optional[Tuple[Tuple[str, str, str], Dict[str, Any]]]:
        name = bytes(cookie.name().data()).decode("utf-8", errors="ignore").strip()
        domain = str(cookie.domain() or "").strip().lower()
        if not name or not domain:
            return None
        value = bytes(cookie.value().data()).decode("utf-8", errors="ignore")
        path = str(cookie.path() or "/") or "/"
        expiry = 0
        if not cookie.isSessionCookie():
            exp_dt = cookie.expirationDate()
            if exp_dt.isValid():
                expiry = max(0, int(exp_dt.toSecsSinceEpoch()))
        key = (domain, path, name)
        return key, {
            "domain": domain,
            "path": path,
            "name": name,
            "value": value,
            "secure": bool(cookie.isSecure()),
            "http_only": bool(cookie.isHttpOnly()),
            "expiry": expiry,
        }

    def _on_cookie_added(self, cookie: QNetworkCookie) -> None:
        converted = self._cookie_to_dict(cookie)
        if converted is None:
            return
        key, rec = converted
        with self._cookie_lock:
            self._cookie_jar[key] = rec

    def _on_cookie_removed(self, cookie: QNetworkCookie) -> None:
        converted = self._cookie_to_dict(cookie)
        if converted is None:
            return
        key, _rec = converted
        with self._cookie_lock:
            self._cookie_jar.pop(key, None)

    def get_cookies_for_url(self, url: str) -> List[Dict[str, Any]]:
        """Return matching non-expired cookies from the isolated WebEngine cookie store for url (thread-safe)."""
        parsed = urlparse(str(url or "").strip())
        host = (parsed.hostname or "").lower()
        scheme = parsed.scheme.lower()
        if not host:
            return []
        now_ts = int(time.time())
        with self._cookie_lock:
            snapshot = list(self._cookie_jar.values())
        matched: List[Dict[str, Any]] = []
        for rec in snapshot:
            c_domain = str(rec.get("domain") or "").lower()
            bare_domain = c_domain.lstrip(".")
            if not bare_domain:
                continue
            if host != bare_domain and not host.endswith(f".{bare_domain}"):
                continue
            if rec.get("secure") and scheme != "https":
                continue
            exp = int(rec.get("expiry") or 0)
            if exp > 0 and exp < now_ts:
                continue
            matched.append(dict(rec))
        return matched

    def get_user_agent(self) -> str:
        """Return the active desktop HTTP User-Agent configured on the isolated profile (thread-safe)."""
        return self._user_agent or _DEFAULT_DESKTOP_UA

    def set_proxy(self, proxy_url: str) -> QNetworkProxy:
        """Update and apply the ingestProxy configuration to Qt WebEngine immediately."""
        self._proxy_url = str(proxy_url or "").strip()
        return apply_ingest_proxy(self._proxy_url)

    def _install_page_scripts(self) -> None:
        """Install passive DRM detection, response Content-Type sniffer, and opt-in MSE capture hooks."""
        scripts = self.profile.scripts()
        for name, source in (
            ("tdrive_eme_hook", _DRM_HOOK_JS),
            ("tdrive_response_sniff_hook", _RESPONSE_SNIFF_HOOK_JS),
            ("tdrive_mse_capture_hook", _MSE_CAPTURE_HOOK_JS),
        ):
            script = QWebEngineScript()
            script.setName(name)
            script.setSourceCode(source)
            script.setInjectionPoint(QWebEngineScript.InjectionPoint.DocumentCreation)
            script.setWorldId(QWebEngineScript.ScriptWorldId.MainWorld)
            script.setRunsOnSubFrames(True)
            scripts.insert(script)

    def create_page(self, parent=None) -> QWebEnginePage:
        """Create a QWebEnginePage bound to this isolated profile (never installs QWebChannel)."""
        page = QWebEnginePage(self.profile, parent)
        page_settings = page.settings()
        page_settings.setAttribute(QWebEngineSettings.WebAttribute.LocalContentCanAccessFileUrls, False)
        page_settings.setAttribute(QWebEngineSettings.WebAttribute.LocalContentCanAccessRemoteUrls, False)
        page_settings.setAttribute(QWebEngineSettings.WebAttribute.FullScreenSupportEnabled, True)
        return page

    def _on_download_requested(self, download) -> None:
        url = download.url().toString()
        suggested = download.downloadFileName() or ""
        download.cancel()
        if url:
            self.download_intercepted.emit(url, suggested)

    def clear_browser_session(self) -> None:
        """Clear cookies and HTTP cache for this isolated browser profile."""
        with self._cookie_lock:
            self._cookie_jar.clear()
        try:
            cookie_store = self.profile.cookieStore()
            if cookie_store is not None:
                cookie_store.deleteAllCookies()
        except Exception as exc:
            logger.debug("Cookie store cleanup skipped: %s", exc)
        try:
            self.profile.clearHttpCache()
        except Exception as exc:
            logger.debug("HTTP cache cleanup skipped: %s", exc)

    def dispose(self) -> None:
        """Detach interceptor and clean up isolated QWebEngineProfile before widget teardown."""
        if self._disposed:
            return
        self._disposed = True
        try:
            self.interceptor.deactivate()
        except Exception:
            pass
        try:
            cookie_store = self.profile.cookieStore()
            if cookie_store is not None:
                cookie_store.cookieAdded.disconnect(self._on_cookie_added)
                cookie_store.cookieRemoved.disconnect(self._on_cookie_removed)
        except (RuntimeError, TypeError):
            pass
        try:
            self.profile.downloadRequested.disconnect(self._on_download_requested)
        except (RuntimeError, TypeError):
            pass
        try:
            self.profile.setUrlRequestInterceptor(None)  # type: ignore[arg-type]
        except Exception as exc:
            logger.debug("Interceptor detach skipped: %s", exc)
        try:
            self.profile.scripts().clear()
        except Exception:
            pass
        self.profile.deleteLater()

    @staticmethod
    def wipe_profile_dir_on_logout() -> None:
        """Remove persisted browser_profile directory completely during logout cleanup."""
        shutil.rmtree(utils.get_user_data_dir() / "browser_profile", ignore_errors=True)
